"""DLNA 自测：不依赖真机、不依赖 ffmpeg、不真的监听 1900。

覆盖：
  · 设备描述 / SCPD 的关键字段（控制点就靠这些认设备、出按钮）
  · SOAP 请求解析与错误码（401/402/701/710/711）
  · 传输状态机：SetURI -> Play -> Pause -> Play -> Seek -> Stop
  · SSDP：M-SEARCH 匹配、响应里的 LOCATION/ST/USN
  · ConnectionManager 的 Sink 协议串
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources.dlna.descriptions import (  # noqa: E402
    SCPD, SOAPError, device_xml, fmt_time, parse_soap, parse_time, soap_fault, soap_ok,
)
from app.sources.dlna.manager import DlnaManager  # noqa: E402
from app.sources.dlna.renderer import PAUSED, PLAYING, STOPPED, DlnaRenderer  # noqa: E402
from app.sources.dlna.ssdp import DEVICE_TYPE, SsdpServer  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  <- {detail}" if detail and not cond else ""))


def cfg() -> SimpleNamespace:
    return SimpleNamespace(dlna_name_suffix=" · DLNA", dlna_port=8200, dlna_ssdp_port=1900)


class FakeXiaomi:
    def __init__(self) -> None:
        self.volume = 35

    async def set_volume(self, device_id: str, volume: int) -> None:
        self.volume = volume

    async def get_volume(self, device_id: str) -> int:
        return self.volume


class FakePusher:
    def __init__(self) -> None:
        self.media_position = 0.0
        self.state = "playing"


class FakeSession:
    def __init__(self) -> None:
        self.kind = "idle"
        self.encoder = None
        self.pusher = None
        self._closed = False
        self.paused = False
        self.flushed = 0
        self.fed = 0

    @property
    def closed(self) -> bool:
        return self._closed

    async def start_pcm(self, rate: int = 44100, ch: int = 2, kind: str = "pcm") -> None:
        self.kind = kind
        self.encoder = object()
        self.pusher = FakePusher()

    async def feed_pcm(self, pcm: bytes) -> None:
        self.fed += len(pcm)

    async def pause(self, reason: str = "") -> bool:
        self.paused = True
        return True

    async def resume(self, reason: str = "") -> bool:
        self.paused = False
        return True

    async def flush_pending(self) -> None:
        self.flushed += 1

    async def stop(self, tell_speaker: bool = True) -> None:
        self._closed = True


class FakeSessions:
    def __init__(self) -> None:
        self.session = FakeSession()
        self.closed = 0

    async def take(self, xiaomi, speaker, kind: str):
        if self.session.closed:
            self.session = FakeSession()
        return self.session

    async def close(self, sid: str, tell_speaker: bool = True) -> None:
        await self.session.stop(tell_speaker)
        self.closed += 1


class FakeManager:
    base_url = "http://127.0.0.1:8200"

    def __init__(self) -> None:
        self.notes = []

    def notify(self, sid: str, service: str) -> None:
        self.notes.append((sid, service))


class TestRenderer(DlnaRenderer):
    """把会真的起进程的两步换掉：探时长、拉流。"""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.pull_at: float | None = None
        self.pull_stops = 0

    async def _probe(self) -> None:
        self.duration = 180.0

    async def _start_pull(self, pos: float) -> None:
        self.pull_at = pos
        if self.session is None:
            self.session = await self._ensure_session()
        self._fed = pos

    async def _stop_pull(self) -> None:
        self.pull_stops += 1


def make_renderer():
    mgr = FakeManager()
    ren = TestRenderer(cfg(), FakeXiaomi(), FakeSessions(),
                       {"id": "abc123", "name": "客厅音箱", "device_id": "dev1"}, mgr)
    return ren, mgr


# ---------------------------------------------------------------- 描述与 SOAP
def test_desc() -> None:
    print("\n[1] 设备描述 / SCPD")
    xml = device_xml("客厅音箱 · DLNA", "uuid:1111", "abc123")
    check("deviceType 是 MediaRenderer:1",
          "urn:schemas-upnp-org:device:MediaRenderer:1" in xml)
    check("包含 AVTransport 服务", "urn:schemas-upnp-org:service:AVTransport:1" in xml)
    check("控制地址指向本设备路径", "/dlna/abc123/ctl/avt" in xml)
    check("包含 DMR-1.50 标记", "DMR-1.50" in xml)
    check("friendlyName 已转义", "客厅音箱 · DLNA" in xml)

    avt = SCPD["avt"]
    for action in ("SetAVTransportURI", "Play", "Pause", "Stop", "Seek",
                   "GetTransportInfo", "GetPositionInfo"):
        check(f"AVT SCPD 声明 {action}", f"<name>{action}</name>" in avt)
    for state in ("PAUSED_PLAYBACK", "TRANSITIONING", "NO_MEDIA_PRESENT"):
        check(f"AVT 状态枚举含 {state}", state in avt)
    check("RC 支持 SetVolume", "<name>SetVolume</name>" in SCPD["rc"])

    print("\n[2] 时间格式")
    check("fmt_time(0) == 00:00:00", fmt_time(0) == "00:00:00")
    check("fmt_time(3725) == 01:02:05", fmt_time(3725) == "01:02:05")
    check("parse_time('01:02:05') == 3725", parse_time("01:02:05") == 3725)
    check("parse_time('02:03') == 123", parse_time("02:03") == 123)
    check("parse_time('junk') is None", parse_time("junk") is None)


def test_soap_parse() -> None:
    print("\n[3] SOAP 解析")
    body = (b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            b'<s:Body><u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
            b"<InstanceID>0</InstanceID><CurrentURI>http://x/a.mp3</CurrentURI>"
            b"<CurrentURIMetaData></CurrentURIMetaData></u:SetAVTransportURI></s:Body></s:Envelope>")
    skey, action, args = parse_soap('"urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"', body)
    check("识别出 avt 服务", skey == "avt")
    check("识别出动作名", action == "SetAVTransportURI")
    check("取出 CurrentURI", args.get("CurrentURI") == "http://x/a.mp3")

    try:
        parse_soap("", b"<not-xml")
        check("坏 XML 抛 401", False)
    except SOAPError as exc:
        check("坏 XML 抛 401", exc.code == 401)

    ok = soap_ok("avt", "GetTransportInfo", {"CurrentTransportState": "PLAYING"})
    check("成功响应带服务命名空间", "urn:schemas-upnp-org:service:AVTransport:1" in ok)
    check("成功响应带返回值", "PLAYING" in ok)
    fault = soap_fault(701, "Transition not available")
    check("错误响应含 errorCode", "<errorCode>701</errorCode>" in fault)


# ---------------------------------------------------------------- 状态机
async def test_state_machine() -> None:
    print("\n[4] 传输状态机")
    ren, mgr = make_renderer()

    try:
        await ren.play()
        check("没有 URI 时 Play 报 701", False)
    except SOAPError as exc:
        check("没有 URI 时 Play 报 701", exc.code == 701)

    try:
        await ren.set_uri("")
        check("空 URI 报 402", False)
    except SOAPError as exc:
        check("空 URI 报 402", exc.code == 402)

    await ren.set_uri("http://192.168.1.2:9999/song.mp3", "<DIDL/>")
    await asyncio.sleep(0)
    check("SetAVTransportURI 后是 STOPPED", ren.state == STOPPED)
    check("时长已探测", ren.duration == 180.0)

    await ren.play()
    check("Play 后是 PLAYING", ren.state == PLAYING)
    check("从 0 开始拉流", ren.pull_at == 0)
    check("会话类型是 dlna", ren.session.kind == "dlna")

    ren.session.pusher.media_position = 12.5
    check("进度来自推送时钟", abs(ren.position - 12.5) < 0.01)

    ren._fed = 42.0           # 模拟真实拉流已经喂到 42s
    await ren.pause()
    check("Pause 后是 PAUSED", ren.state == PAUSED)
    check("暂停时停了拉流", ren.pull_stops >= 1)
    check("暂停时封了尾段", ren.session.flushed == 1)

    await ren.play()
    check("再次 Play 回到 PLAYING", ren.state == PLAYING)
    check("从暂停处续拉", abs(ren.pull_at - 42.0) < 0.01)

    await ren.seek("REL_TIME", "00:01:00")
    check("Seek 后从 60s 拉流", abs(ren.pull_at - 60) < 0.01)
    check("Seek 后进度基准是 60s", abs(ren._media_base - 60) < 0.01)

    for unit, target, code in (("REL_TIME", "99:99:99", 711), ("MAGIC", "1", 710)):
        try:
            await ren.seek(unit, target)
            check(f"非法 Seek {unit}/{target} 报 {code}", False)
        except SOAPError as exc:
            check(f"非法 Seek {unit}/{target} 报 {code}", exc.code == code)

    sess = ren.session
    await ren.stop()
    check("Stop 后是 STOPPED", ren.state == STOPPED)
    check("Stop 会关会话", sess.closed)
    check("状态变化推了事件", any(s == "avt" for _, s in mgr.notes))


async def test_dispatch() -> None:
    print("\n[5] SOAP 动作分发")
    mgr = DlnaManager(cfg(), None, FakeXiaomi(), FakeSessions(), "127.0.0.1")
    ren, _ = make_renderer()
    mgr.renderers["abc123"] = ren
    await ren.set_uri("http://x/a.mp3")
    await asyncio.sleep(0)      # 让探时长的后台任务跑完

    out = await mgr._dispatch(ren, "cm", "GetProtocolInfo", {})
    check("Sink 接受 audio/mpeg", "audio/mpeg" in out["Sink"])
    check("Sink 接受 flac", "audio/flac" in out["Sink"])

    info = await mgr._dispatch(ren, "avt", "GetTransportInfo", {})
    check("GetTransportInfo 有状态字段", info["CurrentTransportState"] == STOPPED)

    pos = await mgr._dispatch(ren, "avt", "GetPositionInfo", {})
    check("GetPositionInfo 带 TrackURI", pos["TrackURI"] == "http://x/a.mp3")
    check("GetPositionInfo 时长为 00:03:00", pos["TrackDuration"] == "00:03:00")

    await mgr._dispatch(ren, "avt", "SetAVTransportURI", {"CurrentURI": "http://x/b.mp3"})
    await mgr._dispatch(ren, "avt", "Play", {"Speed": "1"})
    check("通过分发也能起播", ren.state == PLAYING)

    await mgr._dispatch(ren, "rc", "SetVolume", {"DesiredVolume": "61"})
    vol = await mgr._dispatch(ren, "rc", "GetVolume", {})
    check("音量下发到音箱", vol["CurrentVolume"] == "61")

    try:
        await mgr._dispatch(ren, "avt", "Next", {})
        check("未实现的动作报 401", False)
    except SOAPError as exc:
        check("未实现的动作报 401", exc.code == 401)


# ---------------------------------------------------------------- SSDP
class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple]] = []

    def sendto(self, data: bytes, addr) -> None:
        self.sent.append((data, addr))


async def test_ssdp() -> None:
    print("\n[6] SSDP")
    srv = SsdpServer(1900)
    srv.set_devices([{"udn": "uuid:abc", "location": "http://10.0.0.2:8200/dlna/abc/desc.xml",
                      "name": "客厅"}])
    srv._transport = FakeTransport()
    srv._respond(DEVICE_TYPE, ("10.0.0.9", 5000))
    check("只回应匹配的 ST", len(srv._transport.sent) == 1)
    text = srv._transport.sent[0][0].decode()
    check("响应是 200 OK", text.startswith("HTTP/1.1 200 OK"))
    check("带 LOCATION", "LOCATION: http://10.0.0.2:8200/dlna/abc/desc.xml" in text)
    check("ST 是设备类型", f"ST: {DEVICE_TYPE}" in text)
    check("USN 带设备类型后缀", "USN: uuid:abc::" in text)
    check("EXT 头存在", "\r\nEXT:\r\n" in text)

    srv._transport.sent.clear()
    srv._respond("ssdp:all", ("10.0.0.9", 5000))
    check("ssdp:all 回三条通告", len(srv._transport.sent) == 3)

    srv._transport.sent.clear()
    srv._respond("urn:schemas-upnp-org:service:AVTransport:1", ("10.0.0.9", 5000))
    check("不支持的服务类型不回应", len(srv._transport.sent) == 0)

    # M-SEARCH 全流程（真的走 handle，只把 socket 换成假的）
    srv._transport.sent.clear()
    srv._loop = asyncio.get_running_loop()
    msg = (b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           b'MAN: "ssdp:discover"\r\nMX: 1\r\nST: ssdp:all\r\n\r\n')
    srv.handle(msg, ("10.0.0.9", 5000))
    await asyncio.sleep(0.6)
    check("M-SEARCH 被识别并回应", len(srv._transport.sent) >= 3)
    check("收到过搜索计数", srv.searches == 1)

    srv._transport.sent.clear()
    srv.handle(b"NOTIFY * HTTP/1.1\r\n\r\n", ("10.0.0.9", 5000))
    check("NOTIFY 不回应", len(srv._transport.sent) == 0)


class FakeDb:
    def __init__(self, speakers) -> None:
        self.speakers = speakers

    def list_speakers(self):
        return self.speakers


async def test_http() -> None:
    """真的把 HTTP 端点拉起来打一遍：路由、SOAP 响应码、订阅头都要对。"""
    print("\n[7] HTTP 端点")
    import aiohttp

    c = SimpleNamespace(dlna_name_suffix="", dlna_port=0, dlna_ssdp_port=18299)
    db = FakeDb([{"id": "abc123", "name": "客厅音箱", "device_id": "dev1"}])
    mgr = DlnaManager(c, db, FakeXiaomi(), FakeSessions(), "127.0.0.1")

    async def _noop(*a, **kw):
        return None

    mgr.ssdp.start = _noop
    mgr.ssdp.stop = _noop
    mgr.ssdp.set_devices = lambda devices: None
    mgr.ssdp.status = lambda: {"ok": False, "devices": 0, "port": 18299, "searches": 0, "error": ""}
    await mgr.start()
    port = mgr._runner.addresses[0][1]  # type: ignore[union-attr]
    base = f"http://127.0.0.1:{port}"

    try:
        async with aiohttp.ClientSession() as cs:
            async with cs.get(f"{base}/dlna/abc123/desc.xml") as resp:
                body = await resp.text()
                check("GET 描述返回 200", resp.status == 200)
                check("描述里是 MediaRenderer", "MediaRenderer:1" in body)
                check("描述里带 controlURL", "/dlna/abc123/ctl/avt" in body)

            async with cs.get(f"{base}/dlna/abc123/avt.xml") as resp:
                check("GET SCPD 返回 200", resp.status == 200)
                check("SCPD 声明 Pause", "<name>Pause</name>" in await resp.text())

            async with cs.get(f"{base}/dlna/nope/desc.xml") as resp:
                check("未知设备返回 404", resp.status == 404)

            soap = ('<?xml version="1.0"?><s:Envelope '
                    'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                    '<u:GetProtocolInfo xmlns:u="urn:schemas-upnp-org:service:ConnectionManager:1">'
                    "</u:GetProtocolInfo></s:Body></s:Envelope>")
            async with cs.post(f"{base}/dlna/abc123/ctl/cm", data=soap, headers={
                "SOAPAction": '"urn:schemas-upnp-org:service:ConnectionManager:1#GetProtocolInfo"',
                "Content-Type": 'text/xml; charset="utf-8"',
            }) as resp:
                text = await resp.text()
                check("SOAP GetProtocolInfo 200", resp.status == 200)
                check("Sink 协议串返回", "audio/mpeg" in text)

            bad = soap.replace("GetProtocolInfo", "Explode")
            async with cs.post(f"{base}/dlna/abc123/ctl/cm", data=bad, headers={
                "SOAPAction": '"urn:schemas-upnp-org:service:ConnectionManager:1#Explode"',
                "Content-Type": 'text/xml; charset="utf-8"',
            }) as resp:
                text = await resp.text()
                check("未知动作返回 500", resp.status == 500)
                check("错误体是 UPnPError 401", "<errorCode>401</errorCode>" in text)

            async with cs.request("SUBSCRIBE", f"{base}/dlna/abc123/evt/avt", headers={
                "CALLBACK": "<http://127.0.0.1:1/evt>",
                "NT": "upnp:event",
                "TIMEOUT": "Second-300",
            }) as resp:
                check("SUBSCRIBE 返回 200", resp.status == 200)
                check("返回 SID", resp.headers.get("SID", "").startswith("uuid:"))
                check("返回 TIMEOUT", "Second-" in resp.headers.get("TIMEOUT", ""))
                sub_sid = resp.headers.get("SID", "")

            async with cs.request("UNSUBSCRIBE", f"{base}/dlna/abc123/evt/avt",
                                  headers={"SID": sub_sid}) as resp:
                check("UNSUBSCRIBE 返回 200", resp.status == 200)
    finally:
        await mgr.stop()


class _FakePusher:
    def __init__(self) -> None:
        self.state = "running"


class _FakeSession:
    def __init__(self, kind: str = "dlna") -> None:
        self.kind = kind
        self.paused = False
        self.calls: list[str] = []

    async def pause(self, reason: str = "") -> bool:
        self.calls.append("session.pause")
        self.paused = True
        return True

    async def resume(self, reason: str = "") -> bool:
        self.calls.append("session.resume")
        self.paused = False
        return True

    def status(self) -> dict:
        return {"kind": self.kind, "paused": self.paused, "state": "running"}


class _FakeRenderer:
    def __init__(self, state: str) -> None:
        self.state = state
        self.calls: list[str] = []
        self.session = _FakeSession()

    def transport_info(self) -> dict:
        return {"CurrentTransportState": self.state, "CurrentTransportStatus": "OK"}

    async def pause(self) -> None:
        self.calls.append("renderer.pause")
        self.state = PAUSED
        self.session.paused = True

    async def play(self, speed: str = "1") -> None:
        self.calls.append("renderer.play")
        self.state = PLAYING
        self.session.paused = False

    async def stop(self, release: bool = True) -> None:
        self.calls.append("renderer.stop")
        self.state = STOPPED


class _FakeDlna:
    def __init__(self, ren) -> None:
        self._ren = ren

    def get(self, sid: str):
        return self._ren


class _FakeSessions:
    def __init__(self, sess) -> None:
        self._sess = sess
        self.closed: list[str] = []

    def get(self, sid: str):
        return self._sess

    async def close(self, sid: str, tell_speaker: bool = True) -> None:
        self.closed.append(sid)
        self._sess = None


class _FakeDb:
    def get_speaker(self, sid: str):
        return {"id": sid, "name": "客厅音箱", "device_id": "dev1"}


async def test_web_buttons() -> None:
    """网页上的暂停 / 继续 / 停止，必须和控制点走同一条路径。

    只暂停会话不通知 renderer 的话，ffmpeg 会继续拉流、控制点上还显示
    「正在播放」，两条入口的状态就对不上了。
    """
    print("\n[8] 网页按钮与 DLNA 渲染器的衔接")
    from app.api import speakers as api

    def req(rt):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rt=rt)))

    ren = _FakeRenderer(PLAYING)
    rt = SimpleNamespace(db=_FakeDb(), dlna=_FakeDlna(ren), sessions=_FakeSessions(ren.session))
    r = await api.pause("s1", req(rt), user={})
    check("播放中暂停 -> 走 renderer.pause", ren.calls == ["renderer.pause"], str(ren.calls))
    check("没去动会话（避免 ffmpeg 空转）", ren.session.calls == [], str(ren.session.calls))
    check("返回 paused 状态", bool(r["session"]["paused"]))

    r = await api.resume("s1", req(rt), user={})
    check("暂停中继续 -> 走 renderer.play", ren.calls == ["renderer.pause", "renderer.play"],
          str(ren.calls))
    check("返回未暂停状态", not r["session"]["paused"])

    r = await api.stop("s1", req(rt), user={})
    check("停止 -> 走 renderer.stop", ren.calls[-1] == "renderer.stop", str(ren.calls))
    check("停止时不再重复关会话", rt.sessions.closed == [], str(rt.sessions.closed))

    # 已经停住了：再点停止只关会话，不要对已经不存在的传输发指令
    ren.state = STOPPED
    ren.session = _FakeSession()
    rt.sessions = _FakeSessions(ren.session)
    await api.stop("s1", req(rt), user={})
    check("已停止时点停止只关会话", rt.sessions.closed == ["s1"], str(rt.sessions.closed))

    # 没有 renderer（AirPlay 会话）：回到会话自己的暂停
    pcm = _FakeSession("pcm")
    rt2 = SimpleNamespace(db=_FakeDb(), dlna=None, sessions=_FakeSessions(pcm))
    r = await api.pause("s1", req(rt2), user={})
    check("AirPlay 会话走 session.pause", pcm.calls == ["session.pause"], str(pcm.calls))
    check("AirPlay 暂停也返回 ok", r["ok"] is True)


def main() -> int:
    test_desc()
    test_soap_parse()
    asyncio.run(test_state_machine())
    asyncio.run(test_dispatch())
    asyncio.run(test_ssdp())
    asyncio.run(test_http())
    asyncio.run(test_web_buttons())

    print(f"\n{'=' * 46}")
    if FAIL:
        print(f"失败 {len(FAIL)} 项：")
        for name in FAIL:
            print("  -", name)
        return 1
    print(f"全部通过（{len(PASS)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
