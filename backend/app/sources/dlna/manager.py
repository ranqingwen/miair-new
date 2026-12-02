"""DLNA 设备宿主：一个 HTTP 端口承载所有音箱的描述 / 控制 / 事件，一个 SSDP 负责被发现。

为什么不是「一台音箱一个端口」：控制点只看 UDN 和 LOCATION，路径不同就能区分设备，
共用一个端口省掉了端口分配、清理和 Docker 端口映射的一堆麻烦。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any

from aiohttp import ClientTimeout, web

from .descriptions import (SINK_PROTOCOL, SOAPError, SCPD, SERVICE_TYPES, fmt_time,
                           last_change_avt, last_change_cm, last_change_rc, parse_soap,
                           soap_fault, soap_ok)
from .renderer import DlnaRenderer, identity
from .ssdp import SsdpServer

log = logging.getLogger("miair.dlna")

SUB_TIMEOUT = 1800
XML_HEADERS = {"Content-Type": 'text/xml; charset="utf-8"'}


@dataclass
class Subscription:
    speaker_id: str
    sid: str
    callback: str
    service: str
    seq: int = 0
    expires: float = 0.0
    errors: int = 0


class DlnaManager:
    def __init__(self, cfg, db, xiaomi, sessions, host: str) -> None:
        self.cfg = cfg
        self.db = db
        self.xiaomi = xiaomi
        self.sessions = sessions
        self.host = host
        self.base_url = f"http://{host}:{cfg.dlna_port}"
        self.renderers: dict[str, DlnaRenderer] = {}
        self.ssdp = SsdpServer(cfg.dlna_ssdp_port, bind_ip=host)
        self.started = False
        self.http_ok = False
        self.error = ""
        self._runner: web.AppRunner | None = None
        self._client: Any = None
        self._subs: dict[tuple[str, str], list[Subscription]] = {}
        self._tick: asyncio.Task | None = None
        # 最近下线过的设备。控制点如果没收到 byebye（UDP 丢包、组播出不了网卡、
        # 对方的 SSDP 监听当时没开），就会一直把它留在列表里；留着这条记录，
        # 用户可以点「清空旧设备」再补喊一遍。
        # 落库是为了重启后按钮还有用（不然一重启这份记忆就没了）。
        self.retired: list[dict] = self._load_retired()

    # ------------------------------------------------ 生命周期
    async def start(self) -> None:
        from aiohttp import ClientSession

        if self.started:
            return
        self.error = ""
        self.http_ok = False
        self._client = ClientSession(timeout=ClientTimeout(total=5))
        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/dlna/{sid}/desc.xml", self._desc)
        app.router.add_get("/dlna/{sid}/{svc}.xml", self._scpd)
        app.router.add_post("/dlna/{sid}/ctl/{svc}", self._control)
        app.router.add_route("SUBSCRIBE", "/dlna/{sid}/evt/{svc}", self._subscribe)
        app.router.add_route("UNSUBSCRIBE", "/dlna/{sid}/evt/{svc}", self._unsubscribe)
        app.router.add_get("/dlna/{sid}/state.json", self._state)
        app.router.add_get("/dlna", lambda r: web.json_response(
            {"devices": [x.status() for x in self.renderers.values()]}))

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self.cfg.dlna_port)
        try:
            await site.start()
            self.http_ok = True
            log.info("DLNA HTTP 已在 %s 启动（%s）", self.cfg.dlna_port, self.base_url)
        except OSError as exc:
            self.error = f"DLNA HTTP 端口 {self.cfg.dlna_port} 启动失败: {exc}"
            log.error(self.error)

        try:
            self.ssdp.error = ""
            await self.ssdp.start()
        except Exception as exc:
            self.ssdp.error = str(exc)
            self.error = self.error or f"SSDP 启动失败: {exc}"
            log.error("SSDP 启动失败，控制点将无法自动发现（可手动添加描述 URL）: %s", exc)
        self.started = True
        await self.refresh()
        self._tick = asyncio.create_task(self._ticker())

    async def stop(self) -> None:
        if not self.started and self._runner is None:
            return
        self.started = False
        self.http_ok = False
        if self._tick:
            self._tick.cancel()
            self._tick = None
        for r in list(self.renderers.values()):
            with contextlib.suppress(Exception):
                await r.close()
        self.renderers.clear()
        await self.ssdp.stop()
        self._subs.clear()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._client:
            await self._client.close()
            self._client = None

    # ------------------------------------------------ 设备表
    async def refresh(self, rebuild: bool = False) -> None:
        """按数据库里的音箱列表增删 renderer（新增/删除/开关音箱后调用）。

        rebuild=True 时把所有 renderer 重建一遍 —— 只有改名（含 DLNA 后缀）才需要，
        因为 friendly_name 是构造时算好、写进设备描述里的。
        """
        if not self.started:
            return
        rows = [row for row in self.db.list_speakers() if self._is_on(row)]
        alive = {row["id"] for row in rows}
        for sid in list(self.renderers):
            if sid not in alive or rebuild:
                r = self.renderers.pop(sid)
                with contextlib.suppress(Exception):
                    await r.close()
                for key in [k for k in self._subs if k[0] == sid]:
                    self._subs.pop(key, None)
        for row in rows:
            if row["id"] not in self.renderers:
                self.renderers[row["id"]] = DlnaRenderer(self.cfg, self.xiaomi, self.sessions, row, self)
        devices = [{"udn": r.udn, "location": r.desc_url, "name": r.friendly_name}
                   for r in self.renderers.values()]
        # 重新打开的这台不再是「已下线」，别让「清空旧设备」把它也喊下去
        alive_udns = {x["udn"] for x in devices}
        if any(d["udn"] in alive_udns for d in self.retired):
            self.retired = [d for d in self.retired if d["udn"] not in alive_udns]
            self._save_retired()
        # 先 byebye 掉已经下线的那几个（旧设备表还在），再换表、报 alive，
        # 否则控制点要等 max-age 过期才肯把它从列表里去掉。
        gone = [d for d in self.ssdp.devices if d["udn"] not in alive_udns]
        self.ssdp.set_devices(devices)
        if gone:
            await self._byebye(gone)
        self.ssdp.notify(alive=True)

    async def _byebye(self, devices: list[dict], rounds: int = 3) -> None:
        """对已下线的设备连喊几遍 ssdp:byebye。

        控制点只在收到这一包时才立刻删设备，而 UDP 单播到组播是不可靠的：
        发一次大概有概率丢（网卡多、组播走错出口时更是必丢）。
        连发三遍、间隔 0.2s，成本可以忽略，换来「关了就是关了」。
        """
        if not devices:
            return
        for dev in devices:
            if dev not in self.retired:
                self.retired.append(dev)
        del self.retired[:-20]          # 只留最近 20 台，别无限长
        self._save_retired()
        for i in range(max(1, rounds)):
            self.ssdp.notify_devices(devices, alive=False)
            if i + 1 < rounds:
                await asyncio.sleep(0.2)
        log.info("已下发 ssdp:byebye（%d 台 × %d 次）", len(devices), rounds)

    # ------------------------------------------------ 下线名单持久化
    def _load_retired(self) -> list[dict]:
        try:
            rows = self.db.get("dlna_retired", []) or []
        except Exception:               # 测试里的假 db 没实现 kv 也照常跑
            return []
        return [r for r in rows if isinstance(r, dict) and r.get("udn")][:20]

    def _save_retired(self) -> None:
        try:
            self.db.put("dlna_retired", self.retired)
        except Exception:
            pass

    async def byebye_all(self) -> dict:
        """给「清空控制点里的旧设备」用：只对**已经下线**的再喊一遍。

        注意不能对还在广播的设备发 byebye —— 那会让它从控制点里消失，
        要等下一轮 alive（最长 4 分钟）才会回来。

        UDN 是按「音箱 id + 后缀」算出来的固定值，所以哪怕容器重启过、
        `retired` 名单是空的，也能把「现在关着的那几台」重新拼出来再喊一遍。
        """
        if not self.started:
            return {"ok": False, "retired": 0, "alive": 0, "note": "DLNA 未在运行"}
        targets: dict[str, dict] = {d["udn"]: d for d in self.retired}
        for row in self.db.list_speakers():
            if self._is_on(row):
                continue
            name, udn = identity(self.cfg, row["id"], row["name"])
            targets.setdefault(udn, {
                "udn": udn, "name": name,
                "location": f"{self.base_url}/dlna/{row['id']}/desc.xml",
            })
        if targets:
            await self._byebye(list(targets.values()), rounds=3)
        alive = [{"udn": r.udn, "location": r.desc_url, "name": r.friendly_name}
                 for r in self.renderers.values()]
        if alive:
            self.ssdp.notify(alive=True)
        return {"ok": True, "retired": len(targets), "alive": len(alive)}

    @staticmethod
    def _is_on(row: dict) -> bool:
        return bool(row.get("dlna_enabled", 1))

    async def set_speaker_enabled(self, sid: str, enabled: bool) -> None:
        """单台音箱的 DLNA 开关：关掉就从控制点里彻底消失（byebye + 停渲染器）。"""
        if enabled:
            await self.refresh()
            return
        r = self.renderers.pop(sid, None)
        if r is not None:
            self.ssdp.set_devices([d for d in self.ssdp.devices if d["udn"] != r.udn])
            await self._byebye([{"udn": r.udn, "location": r.desc_url,
                                 "name": r.friendly_name}])
            with contextlib.suppress(Exception):
                await r.close()
        for key in [k for k in self._subs if k[0] == sid]:
            self._subs.pop(key, None)
        await self.refresh()

    def get(self, sid: str) -> DlnaRenderer | None:
        return self.renderers.get(sid)

    def status(self) -> dict:
        return {
            "enabled": self.started,
            "port": self.cfg.dlna_port,
            "ssdp_port": self.cfg.dlna_ssdp_port,
            "base_url": self.base_url,
            "http_ok": self.http_ok,
            "error": self.error,
            "ssdp": self.ssdp.status(),
            "retired": len(self.retired),
            "devices": [r.status() for r in self.renderers.values()],
        }

    def summary(self, sid: str) -> dict | None:
        r = self.renderers.get(sid)
        if not r:
            return None
        return {"friendly_name": r.friendly_name, "state": r.state,
                "udn": r.udn, "desc_url": r.desc_url}

    # ------------------------------------------------ HTTP：描述
    async def _desc(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        r = self.renderers.get(sid)
        if not r:
            raise web.HTTPNotFound()
        from .descriptions import device_xml

        return web.Response(
            text=device_xml(r.friendly_name, r.udn, sid, model=r.speaker.get("hardware", "")),
            content_type="text/xml", charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def _scpd(self, request: web.Request) -> web.Response:
        svc = request.match_info["svc"]
        if request.match_info["sid"] not in self.renderers or svc not in SCPD:
            raise web.HTTPNotFound()
        return web.Response(text=SCPD[svc], content_type="text/xml", charset="utf-8")

    async def _state(self, request: web.Request) -> web.Response:
        r = self.renderers.get(request.match_info["sid"])
        if not r:
            raise web.HTTPNotFound()
        return web.json_response(r.status())

    # ------------------------------------------------ HTTP：SOAP 控制
    async def _control(self, request: web.Request) -> web.Response:
        sid, svc = request.match_info["sid"], request.match_info["svc"]
        r = self.renderers.get(sid)
        if not r or svc not in SERVICE_TYPES:
            raise web.HTTPNotFound()
        body = await request.read()
        try:
            skey, action, args = parse_soap(request.headers.get("SOAPAction", ""), body)
            if skey != svc:
                raise SOAPError(401, "Invalid Action")
            out = await self._dispatch(r, skey, action, args)
        except SOAPError as exc:
            log.info("[%s] SOAP %s 失败 %s: %s", sid, svc, exc.code, exc.description)
            return web.Response(status=500, text=soap_fault(exc.code, exc.description),
                                headers=XML_HEADERS)
        except Exception as exc:
            log.exception("[%s] SOAP %s 处理异常", sid, svc)
            return web.Response(status=500, text=soap_fault(501, f"Action Failed: {exc}"),
                                headers=XML_HEADERS)
        return web.Response(status=200, text=soap_ok(skey, action, out or {}),
                            headers={**XML_HEADERS, "EXT": ""})

    async def _dispatch(self, r: DlnaRenderer, svc: str, action: str, args: dict) -> dict:
        if svc == "avt":
            return await self._avt(r, action, args)
        if svc == "rc":
            return await self._rc(r, action, args)
        return self._cm(action, args)

    async def _avt(self, r: DlnaRenderer, action: str, args: dict) -> dict:
        if action == "SetAVTransportURI":
            await r.set_uri(args.get("CurrentURI", ""), args.get("CurrentURIMetaData", ""))
            return {}
        if action == "SetNextAVTransportURI":
            return {}
        if action == "Play":
            await r.play(args.get("Speed", "1"))
            return {}
        if action == "Pause":
            await r.pause()
            return {}
        if action == "Stop":
            await r.stop()
            return {}
        if action == "Seek":
            await r.seek(args.get("Unit", "REL_TIME"), args.get("Target", ""))
            return {}
        if action == "GetTransportInfo":
            return r.transport_info()
        if action == "GetPositionInfo":
            return r.position_info()
        if action == "GetMediaInfo":
            return r.media_info()
        if action == "GetDeviceCapabilities":
            return {"PlayMedia": "NETWORK", "RecMedia": "NOT_IMPLEMENTED",
                    "RecQualityModes": "NOT_IMPLEMENTED"}
        if action == "GetTransportSettings":
            return {"PlayMode": "NORMAL", "RecQualityMode": "NOT_IMPLEMENTED"}
        if action == "GetCurrentTransportActions":
            return {"Actions": "Play,Stop,Pause,Seek"}
        raise SOAPError(401, f"Invalid Action: {action}")

    async def _rc(self, r: DlnaRenderer, action: str, args: dict) -> dict:
        if action == "GetVolume":
            volume = await r.get_volume()
            return {"CurrentVolume": str(volume)}
        if action == "SetVolume":
            raw = args.get("DesiredVolume", "0")
            try:
                volume = int(float(raw))
            except ValueError:
                raise SOAPError(402, "Invalid Args")
            await r.set_volume(volume)
            return {}
        if action == "GetMute":
            return {"CurrentMute": "0"}
        if action == "SetMute":
            return {}
        if action == "ListPresets":
            return {"CurrentPresetNameList": "FactoryDefaults"}
        if action == "SelectPreset":
            return {}
        raise SOAPError(401, f"Invalid Action: {action}")

    @staticmethod
    def _cm(action: str, args: dict) -> dict:
        if action == "GetProtocolInfo":
            return {"Source": "", "Sink": SINK_PROTOCOL}
        if action == "GetCurrentConnectionIDs":
            return {"ConnectionIDs": "0"}
        if action == "GetCurrentConnectionInfo":
            return {"RcsID": "0", "AVTransportID": "0", "ProtocolInfo": "",
                    "PeerConnectionManager": "", "PeerConnectionID": "-1",
                    "Direction": "Input", "Status": "OK"}
        raise SOAPError(401, f"Invalid Action: {action}")

    # ------------------------------------------------ HTTP：GENA 事件
    async def _subscribe(self, request: web.Request) -> web.Response:
        sid, svc = request.match_info["sid"], request.match_info["svc"]
        if sid not in self.renderers or svc not in SERVICE_TYPES:
            raise web.HTTPNotFound()
        box = self._subs.setdefault((sid, svc), [])
        existing = request.headers.get("SID", "").strip()
        if existing:
            # 续订只带 SID，不带 NT/CALLBACK
            for sub in box:
                if sub.sid == existing:
                    sub.expires = _now() + SUB_TIMEOUT
                    return _sub_response(sub)
            raise web.HTTPPreconditionFailed(text="SID 不存在")
        if not request.headers.get("NT"):
            raise web.HTTPPreconditionFailed(text="缺少 NT 头")
        callback = _callback_url(request.headers.get("CALLBACK", ""))
        if not callback:
            raise web.HTTPPreconditionFailed(text="CALLBACK 无效")
        sub = Subscription(speaker_id=sid, sid=f"uuid:{secrets.token_hex(12)}",
                           callback=callback, service=svc, expires=_now() + SUB_TIMEOUT)
        box.append(sub)
        log.info("[%s] %s 事件订阅 %s", sid, svc, callback)
        # 规范要求订阅成功后先推一次当前状态
        asyncio.create_task(self._push(sub))
        return _sub_response(sub)

    async def _unsubscribe(self, request: web.Request) -> web.Response:
        sid, svc = request.match_info["sid"], request.match_info["svc"]
        box = self._subs.get((sid, svc), [])
        target = request.headers.get("SID", "").strip()
        self._subs[(sid, svc)] = [s for s in box if s.sid != target]
        return web.Response(status=200)

    def notify(self, sid: str, service: str) -> None:
        box = self._subs.get((sid, service))
        if not box:
            return
        for sub in list(box):
            asyncio.create_task(self._push(sub))

    async def _push(self, sub: Subscription) -> None:
        r = self.renderers.get(sub.speaker_id)
        if r is None:
            return
        if sub.service == "rc":
            payload = last_change_rc(await r.get_volume())
        else:
            payload = self._event_body(r, sub.service)
        sub.seq = (sub.seq + 1) % 2 ** 32
        headers = {
            "CONTENT-TYPE": 'text/xml; charset="utf-8"',
            "NT": "upnp:event",
            "NTS": "upnp:propchange",
            "SID": sub.sid,
            "SEQ": str(sub.seq),
        }
        try:
            assert self._client is not None
            async with self._client.request("NOTIFY", sub.callback, headers=headers,
                                            data=payload) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
            sub.errors = 0
        except Exception as exc:
            sub.errors += 1
            log.debug("推送事件失败 %s (%s)", sub.callback, exc)
            if sub.errors >= 3:
                for box in self._subs.values():
                    if sub in box:
                        box.remove(sub)

    @staticmethod
    def _event_body(r: DlnaRenderer, service: str) -> str:
        if service == "rc":
            return last_change_rc(0)
        if service == "cm":
            return last_change_cm()
        return last_change_avt({
            "TransportState": r.state,
            "TransportStatus": "OK" if not r.error else "ERROR_OCCURRED",
            "CurrentTrackURI": r.uri,
            "CurrentTrackDuration": fmt_time(r.duration),
            "CurrentMediaDuration": fmt_time(r.duration),
            "CurrentTrackMetaData": r.metadata,
            "AVTransportURI": r.uri,
            "AVTransportURIMetaData": r.metadata,
            "RelativeTimePosition": fmt_time(r.position),
            "AbsoluteTimePosition": fmt_time(r.position),
            "CurrentTransportActions": "Play,Stop,Pause,Seek",
            "PlaybackStorageMedium": "NETWORK" if r.uri else "NONE",
            "NumberOfTracks": "1" if r.uri else "0",
            "CurrentTrack": "1" if r.uri else "0",
        })

    async def _ticker(self) -> None:
        """每 2 秒把播放位置推给订阅者，并顺手校正状态机。

        进度用事件推比让控制点不停轮询 GetPositionInfo 省事，
        但只在有人订阅时才发，避免空转。
        """
        try:
            while True:
                await asyncio.sleep(2)
                for sid, r in list(self.renderers.items()):
                    with contextlib.suppress(Exception):
                        await r.check()
                    if r.state == "PLAYING" and self._subs.get((sid, "avt")):
                        self.notify(sid, "avt")
                for key, box in list(self._subs.items()):
                    box[:] = [s for s in box if s.expires > _now()]
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("DLNA 事件循环异常: %s", exc)


def _now() -> float:
    import time

    return time.time()


def _callback_url(header: str) -> str:
    """CALLBACK 头形如 <http://192.168.1.5:1234/notify>。"""
    start, end = header.find("<"), header.find(">")
    if start == -1 or end <= start:
        return ""
    url = header[start + 1:end].strip()
    return url if url.startswith("http://") else ""


def _sub_response(sub: Subscription) -> web.Response:
    return web.Response(status=200, headers={
        "SID": sub.sid,
        "TIMEOUT": f"Second-{SUB_TIMEOUT}",
        "SERVER": "Linux/5.0 UPnP/1.0 miair-new/0.1.0",
    })
