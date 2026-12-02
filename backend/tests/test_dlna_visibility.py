"""真的发一次 SSDP M-SEARCH，验证「关掉 DLNA 后控制点就搜不到」。

这是用户实际遇到的场景：网页上把 DLNA 关了，Music Assistant / TrackFerry
里那台设备还在。到底是「后端还在应答」还是「控制点自己缓存」，
只能靠真收发包来判断——用假的 SsdpServer 桩测不出来。

    python tests/test_dlna_visibility.py

不需要外网、不需要控制点；本机组播回环（IP_MULTICAST_LOOP）能通就行。
通不了会自动跳过（打印原因，退出码 0）。
"""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources.dlna.ssdp import MCAST_GRP, SsdpServer  # noqa: E402

PORT = 19101          # 不用 1900，避免和宿主上真在跑的 UPnP 抢
PASS = FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def msearch(timeout: float = 1.0) -> list[dict]:
    """发一条 M-SEARCH，收集这段时间里收到的 200 OK。

    注意：这个函数是阻塞的，必须用 asyncio.to_thread 跑 ——
    直接在事件循环里调用会把 SsdpServer 的回应（loop.call_later）也堵死，
    结果就是「一个应答都收不到」，误判成本机组播不通。
    """
    out: list[dict] = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    # 本机自测靠组播回环：Windows 上不显式 bind + 打开 LOOP 时包发出去就没了
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    s.bind(("", 0))
    # 超时用 settimeout，别用 SO_RCVTIMEO（Windows 上它要 struct，不是 float）
    s.settimeout(0.2)
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {MCAST_GRP}:{PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: ssdp:all\r\n\r\n"
    ).encode()
    s.sendto(msg, (MCAST_GRP, PORT))
    import time

    end = time.time() + timeout
    while time.time() < end:
        try:
            data, _ = s.recvfrom(4096)
        except (socket.timeout, TimeoutError):
            continue
        except OSError:
            break
        text = data.decode("utf-8", "ignore")
        if not text.startswith("HTTP/1.1 200"):
            continue
        head = {}
        for line in text.split("\r\n")[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                head[k.strip().upper()] = v.strip()
        out.append(head)
    s.close()
    return out


async def main() -> int:
    srv = SsdpServer(PORT, bind_ip="")
    a = {"udn": "uuid:aaaa-0001", "location": f"http://127.0.0.1:8299/dlna/a/desc.xml", "name": "客厅"}
    b = {"udn": "uuid:bbbb-0002", "location": f"http://127.0.0.1:8299/dlna/b/desc.xml", "name": "次卧"}
    srv.set_devices([a, b])
    try:
        await srv.start()
    except Exception as exc:
        print(f"跳过：本机无法加入 SSDP 组播（{exc}）")
        return 0

    try:
        print("[1] 两台都在广播时，M-SEARCH 应该两台都应答")
        hits = await asyncio.to_thread(msearch)
        usns = {h.get("USN", "") for h in hits}
        if not hits:
            print("跳过：本机组播回环不通（收到 0 个应答），换台机器/关掉防火墙再试")
            return 0
        check("收到应答", bool(hits), str(len(hits)))
        check("客厅有应答", any("aaaa-0001" in u for u in usns), str(usns))
        check("次卧有应答", any("bbbb-0002" in u for u in usns), str(usns))
        check("一台设备三个通告目标",
              len([u for u in usns if "aaaa-0001" in u]) == 3,
              str(len([u for u in usns if "aaaa-0001" in u])))
        check("LOCATION 指向描述地址",
              any(h.get("LOCATION", "").endswith("/dlna/a/desc.xml") for h in hits))

        print("[2] 关掉次卧后：只剩客厅应答，且至少发了 3 个 byebye")
        srv.set_devices([a])
        for _ in range(3):
            srv.notify_devices([b], alive=False)
            await asyncio.sleep(0.2)
        hits = await asyncio.to_thread(msearch)
        usns = {h.get("USN", "") for h in hits}
        check("客厅仍然应答", any("aaaa-0001" in u for u in usns), str(usns))
        check("次卧不再应答", not any("bbbb-0002" in u for u in usns), str(usns))

        print("[3] 全关后：一条应答都没有（这才是「关了就是关了」）")
        srv.set_devices([])
        for _ in range(3):
            srv.notify_devices([a, b], alive=False)
            await asyncio.sleep(0.2)
        hits = await asyncio.to_thread(msearch)
        check("完全没有应答", not hits, str({h.get('USN') for h in hits}))
    finally:
        srv.set_devices([a, b])
        await srv.stop()

    print("\n" + "=" * 42)
    print(f"通过 {PASS} 项，失败 {FAIL} 项")
    print("全部通过" if not FAIL else "有失败项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
