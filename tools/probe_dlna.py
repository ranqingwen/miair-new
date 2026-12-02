"""在局域网里做一次 SSDP 探测：谁还在应答 M-SEARCH？

用途：网页上把 DLNA 关了、控制点（Music Assistant / Windows / 手机投屏）里却还在，
用它一秒钟分清是「我们还在广播」还是「控制点缓存了旧设备」。

    python tools/probe_dlna.py                       # 默认网卡，4 秒
    python tools/probe_dlna.py --iface 192.168.23.1  # 指定从哪块网卡发（多网卡/VLAN 必填）
    python tools/probe_dlna.py -t 8 --repeat 2       # 听 8 秒，发两轮

输出里每条设备给出 SERVER / USN / LOCATION：
  · SERVER 里带 miair-new/0.1.0  → 是我们（或我们的旧容器）
  · 换了别的名字                  → 是别的程序在替这台喇叭广播
  · 同一个 UDN 出现多次            → 有多个实例在抢同一个设备名
什么都没打印，就是真的一个都没有 —— 那就是控制点自己的缓存。
"""

from __future__ import annotations

import argparse
import re
import socket
import sys
import time
import urllib.request

GRP = "239.255.255.250"
PORT = 1900


def _search(st: str) -> bytes:
    return (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {GRP}:{PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        f"ST: {st}\r\n"
        "USER-AGENT: miair-new-probe/0.1\r\n"
        "\r\n"
    ).encode()


def _headers(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.split("\r\n")[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip().lower()] = v.strip()
    return out


def probe(iface: str, seconds: float, repeat: int, st: str) -> list[dict]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((iface or "", 0))
    if iface:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
    sock.settimeout(0.5)

    found: dict[str, dict] = {}
    deadline = time.time() + seconds
    next_send = 0.0
    left = max(1, repeat)
    while time.time() < deadline:
        now = time.time()
        if left and now >= next_send:
            try:
                sock.sendto(_search(st), (GRP, PORT))
            except OSError as exc:
                print(f"发送失败: {exc}", file=sys.stderr)
                break
            left -= 1
            next_send = now + 1.5
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            break
        text = data.decode("utf-8", "ignore")
        if not text.upper().startswith("HTTP/1.1 200"):
            continue
        h = _headers(text)
        usn = h.get("usn", "")
        # 同一台设备的 rootdevice / uuid / MediaRenderer 三个目标只留一条
        key = usn.split("::")[0] or h.get("location", addr[0])
        if key in found:
            found[key]["targets"].add(h.get("st", ""))
            continue
        found[key] = {
            "usn": usn, "server": h.get("server", "?"), "location": h.get("location", "?"),
            "ip": addr[0], "targets": {h.get("st", "")},
        }
    sock.close()
    return list(found.values())


def _describe(location: str) -> dict:
    """把 LOCATION 指向的设备描述抓下来 —— 名字、型号、版本、sid 才是认人的关键。

    「同一个名字出现在两台设备上」「版本号对不上你刚部署的」这两种情况，
    只看 SSDP 的 SERVER 头是分不出来的，必须读描述。
    """
    try:
        with urllib.request.urlopen(location, timeout=2) as resp:  # noqa: S310 - 局域网地址
            text = resp.read(64 * 1024).decode("utf-8", "ignore")
    except Exception as exc:
        return {"error": str(exc)}

    def tag(name: str) -> str:
        m = re.search(rf"<{name}>(.*?)</{name}>", text, re.S)
        return m.group(1).strip() if m else ""

    return {
        "name": tag("friendlyName"),
        "manufacturer": tag("manufacturer"),
        "model": tag("modelName"),
        "version": tag("modelNumber"),
        "sid": tag("serialNumber"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SSDP M-SEARCH 探测")
    ap.add_argument("--iface", default="", help="从哪块网卡的 IP 发（多网卡时必填）")
    ap.add_argument("-t", "--timeout", type=float, default=4.0, help="听多久，默认 4 秒")
    ap.add_argument("--repeat", type=int, default=2, help="发几轮 M-SEARCH，默认 2")
    ap.add_argument("--no-desc", action="store_true", help="不抓设备描述（只看 SSDP 应答）")
    ap.add_argument("--st", default="urn:schemas-upnp-org:device:MediaRenderer:1",
                    help="ST，默认只找 MediaRenderer（传 ssdp:all 看全部）")
    args = ap.parse_args(argv)

    t0 = time.time()
    devices = probe(args.iface, args.timeout, args.repeat, args.st)
    print(f"\n{args.timeout:.0f} 秒内应答 {len(devices)} 台（用时 {time.time() - t0:.1f}s）\n")
    if not devices:
        print("没有任何设备应答 → 网络上确实已经没有广播，控制点里的旧记录是它自己的缓存。")
        return 0

    for d in sorted(devices, key=lambda x: x["usn"]):
        udn = d["usn"].split("::")[0]
        print(f"UDN      {udn}")
        print(f"  来自    {d['ip']}")
        print(f"  SERVER  {d['server']}")
        print(f"  LOC     {d['location']}")
        if not args.no_desc:
            info = _describe(d["location"])
            if info.get("error"):
                print(f"  描述    读不到（{info['error']}）—— 设备描述 404 也说明那台已经停了")
            else:
                print(f"  描述    {info['manufacturer']} / {info['model']} · 版本 {info['version']}"
                      f" · sid {info['sid']}")
                print(f"  名字    {info['name']}")
        print(f"  类型    {', '.join(sorted(t for t in d['targets'] if t))}")
        if re.search(r"miair[-_ ]?new", d["server"], re.I):
            print("  ↑ SERVER 头写着 miair-new：这是本项目某个实例在广播（不是你停掉的那份就是别的机器上还有一份）")
        print()
    print("提示：同一套部署里的两台音箱，UDN 不同但 version 相同；"
          "如果 version 和你刚构建的那个对不上，说明跑的是另一个旧容器。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
