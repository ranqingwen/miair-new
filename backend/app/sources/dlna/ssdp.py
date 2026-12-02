"""SSDP：让手机 / 电脑上的 DLNA 控制点能「看见」这些音箱。

只做 DMR 需要的那一小部分：
  · 监听 239.255.255.250:1900 的 M-SEARCH，按 ST 回应
  · 定时发 ssdp:alive，退出时发 ssdp:byebye
  · 每台音箱三个通告目标：rootdevice / uuid / MediaRenderer:1

为什么不用现成的 UPnP 库：整个项目对 DLNA 的需求就是「被发现 + 收 SOAP」，
引一个通用 UPnP 栈反而要迁就它的设备树、异步模型和事件实现，代码量更不可控。
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import socket
import struct
from typing import Any

log = logging.getLogger("miair.dlna.ssdp")

MCAST_GRP = "239.255.255.250"
DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVER = "Linux/5.0 UPnP/1.0 DLNADOC/1.50 miair-new/0.1.0"
# 关掉 DLNA 时，控制点里那条旧记录要多久自己消失。
# 规范允许 1800，但很多控制点（Music Assistant、Windows）只在 max-age 到期或收到
# ssdp:byebye 时才删；byebye 是 UDP 单包，丢了就得等满 30 分钟。
# 折中成 10 分钟 + 每 4 分钟续一次 alive，代价是多几个包，换来「关了就是关了」。
MAX_AGE = 600
ALIVE_INTERVAL = 240


def _targets(udn: str) -> list[tuple[str, str]]:
    return [
        ("upnp:rootdevice", f"{udn}::upnp:rootdevice"),
        (udn, udn),
        (DEVICE_TYPE, f"{udn}::{DEVICE_TYPE}"),
    ]


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, server: "SsdpServer") -> None:
        self.server = server

    def datagram_received(self, data: bytes, addr) -> None:
        self.server.handle(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.debug("SSDP socket 错误: %s", exc)


class SsdpServer:
    def __init__(self, port: int = 1900, bind_ip: str = "") -> None:
        self.port = port
        self.bind_ip = bind_ip
        self.devices: list[dict] = []     # {udn, location, name}
        self._transport: asyncio.DatagramTransport | None = None
        self._alive_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.error = ""
        self.searches = 0

    # ------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("", self.port))

        joined = 0
        candidates = ["0.0.0.0"]
        if self.bind_ip:
            candidates.insert(0, self.bind_ip)
        for ip in candidates:
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(MCAST_GRP), socket.inet_aton(ip))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                joined += 1
            except OSError as exc:
                log.debug("加入组播 %s 失败: %s", ip, exc)
        if not joined:
            sock.close()
            raise RuntimeError(f"无法加入 SSDP 组播组 {MCAST_GRP}:{self.port}")

        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
        except OSError:
            pass
        sock.setblocking(False)

        self._transport, _ = await self._loop.create_datagram_endpoint(
            lambda: _Protocol(self), sock=sock
        )
        self._alive_task = asyncio.create_task(self._alive_loop())
        log.info("SSDP 已在 %s:%s 监听（组播组 %s）", self.bind_ip or "0.0.0.0", self.port, MCAST_GRP)

    async def stop(self) -> None:
        if self._alive_task:
            self._alive_task.cancel()
            self._alive_task = None
        if self._transport:
            # 连喊三遍再关 socket：byebye 是单包 UDP，丢一次控制点就要多等 max-age
            for i in range(3):
                self.notify(alive=False)
                if i < 2:
                    await asyncio.sleep(0.15)
            self._transport.close()
            self._transport = None

    # ------------------------------------------------ 设备表
    def set_devices(self, devices: list[dict]) -> None:
        """devices: [{udn, location, name}]，由 DlnaManager 在增删音箱时更新。"""
        self.devices = devices

    def notify_devices(self, devices: list[dict], alive: bool = True) -> None:
        """只对指定的几台发通告，不动整张设备表。

        下线（byebye）要用它：先把这几台从表里摘掉，单独再喊几遍「我走了」，
        免得表一换、发送时已经没有它们的 UDN 了。
        """
        saved = self.devices
        try:
            self.devices = devices
            self.notify(alive=alive)
        finally:
            self.devices = saved

    async def _alive_loop(self) -> None:
        # 启动时先播一次 alive，之后每 5 分钟续命（max-age 1800，留足余量）
        await asyncio.sleep(0.5)
        while True:
            try:
                self.notify(alive=True)
                await asyncio.sleep(ALIVE_INTERVAL)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("发送 ssdp:alive 失败: %s", exc)
                await asyncio.sleep(30)

    # ------------------------------------------------ 收包
    def handle(self, data: bytes, addr) -> None:
        try:
            text = data.decode("utf-8", "ignore")
        except Exception:
            return
        if not text.upper().startswith("M-SEARCH"):
            return
        headers = _parse_headers(text)
        if "ssdp:discover" not in headers.get("man", "").lower():
            return
        st = headers.get("st", "").strip()
        if not st:
            return
        self.searches += 1
        try:
            mx = max(1, min(3, int(headers.get("mx", "1") or 1)))
        except ValueError:
            mx = 1
        # 规范要求随机延迟回应，避免多设备同时刷屏；控制点一般等 MX 秒
        delay = random.uniform(0.02, 0.05 + 0.12 * mx)
        assert self._loop is not None
        self._loop.call_later(delay, self._respond, st, addr)

    def _respond(self, st: str, addr) -> None:
        if not self._transport:
            return
        for dev in self.devices:
            for nt, usn in _targets(dev["udn"]):
                if not _match(st, nt):
                    continue
                payload = (
                    "HTTP/1.1 200 OK\r\n"
                    f"CACHE-CONTROL: max-age={MAX_AGE}\r\n"
                    f"DATE: {email.utils.formatdate(usegmt=True)}\r\n"
                    "EXT:\r\n"
                    f"LOCATION: {dev['location']}\r\n"
                    f"SERVER: {SERVER}\r\n"
                    f"ST: {nt}\r\n"
                    f"USN: {usn}\r\n"
                    "BOOTID.UPNP.ORG: 1\r\n"
                    "CONFIGID.UPNP.ORG: 1\r\n"
                    "\r\n"
                ).encode()
                try:
                    self._transport.sendto(payload, addr)
                except OSError as exc:
                    log.debug("回应 M-SEARCH 失败(%s): %s", addr, exc)

    def notify(self, alive: bool = True) -> None:
        if not self._transport:
            return
        nts = "ssdp:alive" if alive else "ssdp:byebye"
        for dev in self.devices:
            for nt, usn in _targets(dev["udn"]):
                lines = [
                    "NOTIFY * HTTP/1.1",
                    f"HOST: {MCAST_GRP}:{self.port}",
                ]
                if alive:
                    lines += [
                        f"CACHE-CONTROL: max-age={MAX_AGE}",
                        f"LOCATION: {dev['location']}",
                        f"SERVER: {SERVER}",
                    ]
                lines += [f"NT: {nt}", f"NTS: {nts}", f"USN: {usn}", "BOOTID.UPNP.ORG: 1", "", ""]
                try:
                    self._transport.sendto("\r\n".join(lines).encode(), (MCAST_GRP, self.port))
                except OSError as exc:
                    log.debug("发送 NOTIFY 失败: %s", exc)

    def status(self) -> dict:
        return {
            "port": self.port,
            "devices": len(self.devices),
            "searches": self.searches,
            "ok": bool(self._transport),
            "error": self.error,
        }


def _match(st: str, nt: str) -> bool:
    st = st.strip().lower()
    if st in ("ssdp:all", "*"):
        return True
    return st == nt.lower()


def _parse_headers(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.split("\r\n")[1:]:
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip().lower()] = value.strip()
    return out


def make_device(udn: str, location: str, name: str) -> dict[str, Any]:
    return {"udn": udn, "location": location, "name": name}
