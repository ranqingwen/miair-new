"""一台音箱 = 一个 DLNA MediaRenderer。

职责只有三件事：
  1. 维护 UPnP 的传输状态机（NO_MEDIA / STOPPED / PLAYING / PAUSED / TRANSITIONING）
  2. 把控制点给的 URI 用 ffmpeg 拉成 PCM，喂进已有的 StreamSession
  3. 把暂停/继续/停止/拖动翻译成对小米音箱的指令

播放本身仍然走「定长 mp3 段 + 文件服务器 + 音箱来拉」那条链路，
DLNA 只是多了一个「音频从哪里来」的入口，和 AirPlay 完全对称。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid

from ...core.encoder import probe_duration
from .descriptions import (SOAPError, fmt_time, parse_time)

log = logging.getLogger("miair.dlna")

FFMPEG = os.getenv("MIAIR_FFMPEG", "ffmpeg")

NO_MEDIA = "NO_MEDIA_PRESENT"
STOPPED = "STOPPED"
PLAYING = "PLAYING"
PAUSED = "PAUSED_PLAYBACK"
TRANSITIONING = "TRANSITIONING"

SAMPLE_RATE = 44100
CHANNELS = 2
_NAMESPACE = uuid.UUID("6f1a4f8e-2b6d-5e3a-9c1d-0a7b8c9d0e1f")
# 后缀和名字之间自动补的间隔符。用户填「DLNA」，显示成「客厅音响 DLNA」；
# 自己带括号/横线（「(DLNA)」「-DLNA」）就不再补。
_SEP_OK = " -_·([/|"


def identity(cfg, sid: str, name: str) -> tuple[str, str]:
    """算出这台音箱在 DLNA 控制点上的显示名和 UDN。

    为什么 UDN 要跟着后缀走：控制点（Music Assistant、Windows、BubbleUPnP）
    是**按 UDN 缓存设备信息**的 —— UDN 不变，它就永远用第一次读到的名字和型号，
    后面在网页上改名、加后缀，对方一概不刷新。所以「填了后缀还是跟 AirPlay 合成一台」
    不是后缀没生效，而是控制点还在用旧记录。
    让 UDN 带上后缀：填了就变成一台全新设备（控制点重新读描述），
    清空就退回基准 UDN，又可以合回一台。
    """
    raw = (cfg.dlna_name_suffix or "").rstrip()
    label = raw.strip()
    if not label:
        # 基准 UDN：和最早那版一致，老用户清空后缀后能认回原来的那台
        return name, f"uuid:{uuid.uuid5(_NAMESPACE, sid)}"
    if raw[:1].isspace():
        suffix = raw                      # 设置页存的就是「 DLNA」，原样接
    elif label[:1] in _SEP_OK:
        suffix = label                    # 「(DLNA)」「-DLNA」这类自带标点
    else:
        suffix = f" {label}"              # 环境变量手写的「DLNA」补个空格
    return (f"{name}{suffix}",
            f"uuid:{uuid.uuid5(_NAMESPACE, f'{sid}|{label}')}")


class DlnaRenderer:
    def __init__(self, cfg, xiaomi, sessions, speaker: dict, manager) -> None:
        self.cfg = cfg
        self.xiaomi = xiaomi
        self.sessions = sessions
        self.speaker = speaker
        self.manager = manager
        self.sid: str = speaker["id"]
        self.friendly_name, self.udn = identity(cfg, self.sid, speaker["name"])

        self.uri = ""
        self.metadata = ""
        self.duration = 0.0
        self.state = NO_MEDIA
        self.error = ""
        self.session = None
        self._proc: asyncio.subprocess.Process | None = None
        self._pull_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._closing = False
        self._media_base = 0.0     # 当前会话对应的媒体起点（seek 后不为 0）
        self._fed = 0.0            # 已经喂进编码器的绝对媒体位置，暂停后从这里续拉
        self._pending_seek: float | None = None
        self._sourcedone = False   # 整首已读完并切成段（不再需要 ffmpeg）
        self._drain_task: asyncio.Task | None = None
        self._last_error_at = 0.0

    # ------------------------------------------------ 对外状态
    @property
    def desc_url(self) -> str:
        return f"{self.manager.base_url}/dlna/{self.sid}/desc.xml"

    @property
    def position(self) -> float:
        base = self._media_base
        if self.session is None or self.session.pusher is None:
            return 0.0 if self.state != PAUSED else min(self._fed, self.duration or self._fed)
        pos = base + self.session.pusher.media_position
        if self.duration > 0:
            pos = min(pos, self.duration)
        return max(0.0, pos)

    def status(self) -> dict:
        return {
            "speaker_id": self.sid,
            "name": self.speaker["name"],
            "friendly_name": self.friendly_name,
            "udn": self.udn,
            "desc_url": self.desc_url,
            "state": self.state,
            "uri": self.uri,
            "position": round(self.position, 1),
            "duration": round(self.duration, 1),
            "error": self.error,
        }

    def _set_state(self, state: str, notify: bool = True) -> None:
        if state == self.state:
            return
        self.state = state
        log.info("[%s] DLNA 状态 -> %s", self.speaker.get("name", ""), state)
        if notify:
            self.manager.notify(self.sid, "avt")

    async def _fail(self, message: str) -> None:
        self.error = message
        self._last_error_at = time.time()
        log.warning("[%s] %s", self.speaker.get("name", ""), message)
        self._set_state(STOPPED)
        # 失败就不要再吊着音箱和临时目录
        if self.session is not None:
            with contextlib.suppress(Exception):
                await self.sessions.close(self.sid, tell_speaker=True)
            self.session = None

    # ------------------------------------------------ AVTransport 动作
    async def set_uri(self, uri: str, metadata: str = "") -> None:
        uri = (uri or "").strip()
        if not uri:
            raise SOAPError(402, "Invalid Args")
        await self._teardown_playback()
        self.uri = uri
        self.metadata = metadata or ""
        self.duration = 0.0
        self._media_base = 0.0
        self._fed = 0.0
        self.error = ""
        self._set_state(STOPPED)
        asyncio.create_task(self._probe())

    async def play(self, speed: str = "1") -> None:
        if not self.uri:
            raise SOAPError(701, "Transition not available")
        if self.state == PLAYING:
            return
        if self.state == PAUSED and self.session and not self.session.closed:
            await self.session.resume(reason="DLNA 继续")
            self._set_state(PLAYING)
            # 源已经读完（整首都编码成段了）就不要再重拉：队列里还有没放完的段，
            # 重新 ffmpeg -ss 到末尾只会立刻 EOF，把播放打断。
            if not self._sourcedone:
                await self._start_pull(self._fed)
            return
        if self._sourcedone:
            # 上一首已经放完，再按播放从头来
            self._sourcedone = False
            self._media_base = 0.0
            self._fed = 0.0
        await self._start_pull(self._fed)
        self._set_state(PLAYING)

    async def pause(self) -> None:
        if self.state != PLAYING:
            raise SOAPError(701, "Transition not available")
        # 先断源：DLNA 暂停期间不该继续转码，也不该让静音段干扰判定
        await self._stop_pull()
        if self.session and not self.session.closed:
            await self.session.pause(reason="DLNA 暂停")
            # 把编码器里不足一段的帧封成段排队：恢复后先放它，再放后面新拉的，
            # 这样既不会丢一秒多钟，也不会和重新拉流的内容重复。
            await self.session.flush_pending()
        self._set_state(PAUSED)

    async def stop(self, release: bool = True) -> None:
        await self._teardown_playback(tell_speaker=release)
        self._media_base = 0.0
        self._fed = 0.0
        self._set_state(STOPPED if self.uri else NO_MEDIA)

    async def seek(self, unit: str, target: str) -> None:
        if not self.uri:
            raise SOAPError(701, "Transition not available")
        unit = (unit or "REL_TIME").upper()
        if unit == "TRACK_NR":
            nr = (target or "1").strip()
            if nr not in ("0", "1"):
                raise SOAPError(711, "Illegal seek target")
            pos = 0.0
        elif unit in ("REL_TIME", "ABS_TIME"):
            parsed = parse_time(target)
            if parsed is None:
                raise SOAPError(711, "Illegal seek target")
            pos = parsed
        else:
            raise SOAPError(710, "Seek mode not supported")
        if self.duration > 0:
            if pos >= self.duration:
                raise SOAPError(711, "Illegal seek target")
        was_playing = self.state == PLAYING
        await self._teardown_playback(tell_speaker=True)
        self._media_base = pos
        self._fed = pos
        if was_playing:
            await self._start_pull(pos)
            self._set_state(PLAYING)
        else:
            self._pending_seek = pos
            self._set_state(STOPPED if self.uri else NO_MEDIA)

    async def set_volume(self, volume: int) -> None:
        volume = max(0, min(100, int(volume)))
        await self.xiaomi.set_volume(self.speaker["device_id"], volume)
        self.manager.notify(self.sid, "rc")

    async def get_volume(self) -> int:
        try:
            return int(await self.xiaomi.get_volume(self.speaker["device_id"]))
        except Exception as exc:
            log.debug("读取音量失败: %s", exc)
            return 0

    # ------------------------------------------------ 拉流
    async def _ensure_session(self):
        sess = await self.sessions.take(self.xiaomi, self.speaker, "dlna")
        if sess.kind != "dlna" or sess.encoder is None:
            await sess.start_pcm(SAMPLE_RATE, CHANNELS, kind="dlna")
        return sess

    async def _start_pull(self, pos: float) -> None:
        await self._stop_pull()
        self._cancel_drain()
        self.session = await self._ensure_session()
        self._fed = pos
        self._sourcedone = False
        self._pending_seek = None
        self.error = ""
        self._pull_task = asyncio.create_task(self._pull(pos))

    async def _pull(self, pos: float) -> None:
        uri = self.uri
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        # -ss 放在 -i 前面是输入 seek，对本地文件与 http 点播都够快
        if pos > 0.2:
            cmd += ["-ss", f"{pos:.3f}"]
        if uri.lower().startswith(("http://", "https://")):
            # 这两个是协议/HTTP 选项，喂给本地文件会让 ffmpeg 直接报
            # "Option user_agent not found" 并拒绝打开，所以只对网络源加。
            cmd += ["-rw_timeout", "15000000", "-user_agent", "miair-new/0.1 (DLNA)"]
        cmd += [
            "-i", uri,
            "-vn", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
            "pipe:1",
        ]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            await self._fail(f"启动拉流失败: {exc}")
            return
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        chunk_secs = 1 / (SAMPLE_RATE * CHANNELS * 2)
        try:
            assert self._proc.stdout is not None
            while True:
                data = await self._proc.stdout.read(16384)
                if not data:
                    break
                self._fed += len(data) * chunk_secs
                sess = self.session
                if sess is not None and not sess.closed:
                    await sess.feed_pcm(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                await self._fail(f"拉流中断: {exc}")
            return
        finally:
            proc = self._proc
            if proc and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()

        if self._closing:
            self._proc = None
            return
        proc = self._proc
        if proc:
            with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=3)
        code = proc.returncode if proc else None
        if self.state != PLAYING:
            self._proc = None
            return
        if code not in (0, -15, None):
            await self._fail(f"拉流进程退出码 {code}")
        else:
            # 正常读完：整首已经切成段了。收尾交给独立任务，
            # 这样中途暂停也不会把它连坐取消。
            log.info("[%s] DLNA 媒体读完，等待队列放空", self.speaker.get("name", ""))
            self._sourcedone = True
            self._drain_task = asyncio.create_task(self._finish_media())
        self._proc = None

    async def _finish_media(self) -> None:
        """把编码器尾段封口、让推送队列收尾，等音箱真正放完再关会话。"""
        sess = self.session
        if sess and not sess.closed:
            with contextlib.suppress(Exception):
                await sess.flush_pending()
            if sess.pusher:
                await sess.pusher.finish()
        # 一直等到队列放空（暂停时自然停在这里，恢复后继续）
        while True:
            cur = self.session
            if cur is None or cur is not sess or cur.closed:
                return
            if sess.pusher and sess.pusher.state in ("finished", "stopped"):
                break
            await asyncio.sleep(0.5)
        if self.session is sess:
            with contextlib.suppress(Exception):
                await self.sessions.close(self.sid, tell_speaker=False)
            self.session = None
        self._set_state(STOPPED)

    def _cancel_drain(self) -> None:
        task, self._drain_task = self._drain_task, None
        if task:
            task.cancel()

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", "ignore").strip()
                if text:
                    log.debug("[ffmpeg/dlna] %s", text)
                    if "error" in text.lower() or "failed" in text.lower():
                        self.error = text[:200]
        except asyncio.CancelledError:
            return

    async def _probe(self) -> None:
        uri = self.uri
        try:
            duration = await probe_duration(uri, timeout=10)
        except Exception:
            duration = 0.0
        if uri == self.uri and duration > 0:
            self.duration = duration
            self.manager.notify(self.sid, "avt")

    async def _stop_pull(self) -> None:
        task, self._pull_task = self._pull_task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._stderr_task:
            self._stderr_task.cancel()
            self._stderr_task = None
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=3)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()

    async def _teardown_playback(self, tell_speaker: bool = True) -> None:
        self._closing = True
        try:
            self._cancel_drain()
            await self._stop_pull()
            if self.session is not None:
                with contextlib.suppress(Exception):
                    await self.sessions.close(self.sid, tell_speaker=tell_speaker)
                self.session = None
        finally:
            self._closing = False
            self._sourcedone = False

    async def close(self) -> None:
        await self._teardown_playback(tell_speaker=True)
        self.uri = ""
        self.state = NO_MEDIA

    # ------------------------------------------------ 给 SOAP 用的快照
    def transport_info(self) -> dict:
        self._sync()
        return {
            "CurrentTransportState": self.state,
            "CurrentTransportStatus": "OK" if not self.error else "ERROR_OCCURRED",
            "CurrentSpeed": "1",
        }

    def position_info(self) -> dict:
        self._sync()
        pos = self.position
        return {
            "Track": "1" if self.uri else "0",
            "TrackDuration": fmt_time(self.duration),
            "TrackMetaData": self.metadata,
            "TrackURI": self.uri,
            "RelTime": fmt_time(pos),
            "AbsTime": fmt_time(pos),
            "RelCount": "2147483647",
            "AbsCount": "2147483647",
        }

    def media_info(self) -> dict:
        return {
            "NrTracks": "1" if self.uri else "0",
            "MediaDuration": fmt_time(self.duration),
            "CurrentURI": self.uri,
            "CurrentURIMetaData": self.metadata,
            "NextURI": "",
            "NextURIMetaData": "",
            "PlayMedium": "NETWORK" if self.uri else "NONE",
            "RecordMedium": "NOT_IMPLEMENTED",
            "WriteStatus": "NOT_IMPLEMENTED",
        }

    def _sync(self) -> None:
        """会话已经结束（推失败 / 音箱拒绝）时把状态机拉回来，别一直显示在播。"""
        if self.state != PLAYING:
            return
        sess = self.session
        if sess is None or sess.closed:
            self._set_state(STOPPED)
            return
        if sess.pusher and sess.pusher.state == "stopped":
            self._set_state(STOPPED)

    async def check(self) -> None:
        """后台巡检：会话没了就顺手把拉流进程停掉，别让 ffmpeg 空转。"""
        if self.state != PLAYING:
            return
        sess = self.session
        dead = (sess is None or sess.closed
                or (sess.pusher is not None and sess.pusher.state == "stopped"))
        if not dead:
            return
        await self._stop_pull()
        self.session = None
        self._set_state(STOPPED)
