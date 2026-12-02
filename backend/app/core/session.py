"""一次投流会话：输入(PCM / 媒体 URL) -> 分段 -> 推送。

AirPlay 走 start_pcm()/feed_pcm()，DLNA 也是 start_pcm()/feed_pcm()（区别只是
PCM 来自 ffmpeg 拉流而不是 shairport-sync），「播放测试」与直链走 play_media()。
三种输入最终都落到同一个文件服务器 + 同一个 ChainPusher 上，
所以音箱看到的东西完全一致。

kind 决定暂停由谁说了算：
  · pcm（AirPlay）：播放器按暂停不会通知我们，只能靠断流 / 静音去猜；
  · dlna：控制点发的是显式 SOAP Pause，所以不猜，也不让静音段误触发。

暂停是怎么做的：音箱端是「播一个文件」，播放器按暂停它不会知道，所以分两级。

  一级（默认，和 trackferry 一致）：发 player_play_operation pause，
    让音箱自己停在原地。位置由它记住，恢复时发 play 原样接上，
    不丢缓冲、不重新下载、不重编码，听起来就是「按了暂停」。
  二级（它不认 pause 时才用）：立刻停掉推送 worker、让音箱 stop，
    记住「正在播的那一段」和已播秒数；恢复时把该段按 MP3 帧边界裁掉已播部分、
    往前退一点生成一个续播段先推，再推没推完的段。

判定播放器是否按了暂停：连续 N 秒完全没有新 PCM（断流），或送来的全是静音。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import socket
import time
from pathlib import Path

from .encoder import (ChunkWriter, PcmEncoder, probe_duration, split_frames,
                      transcode_to_mp3, write_frames)
from .fileserver import FileStreamServer
from .pusher import ChainPusher, Chunk

log = logging.getLogger("miair.session")

SILENCE_RATIO = 0.995     # 一个 PCM 包里 99.5% 以上是 0 字节就算静音
WATCH_INTERVAL = 0.4      # 看门狗轮询间隔
NATIVE_VERIFY_DELAY = 0.35  # 下发暂停/播放后等多久再问音箱「你到底动没动」


def detect_host() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("114.114.114.114", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def is_silent(pcm: bytes) -> bool:
    if not pcm:
        return True
    return pcm.count(0) >= len(pcm) * SILENCE_RATIO


class StreamSession:
    def __init__(self, cfg, xiaomi, speaker: dict, server: FileStreamServer,
                 base_url: str) -> None:
        self.cfg = cfg
        self.xiaomi = xiaomi
        self.speaker = speaker
        self.server = server
        self.base_url = base_url
        self.sid = secrets.token_hex(8)
        self.work_dir = Path(cfg.data_dir) / "tmp" / self.sid
        self.token = server.new_token()
        self.encoder: PcmEncoder | None = None
        self.writer: ChunkWriter | None = None
        self.pusher: ChainPusher | None = None
        self.kind = "idle"
        self.started_at = time.time()
        self.consumed_secs = 0.0        # 已喂进编码器的音频总时长（DLNA 续拉用）
        self._closed = False

        # 暂停相关
        self._paused = False
        self._paused_at = 0.0
        self._pause_reason = ""
        self._pause_mode = ""            # "" | "native" | "stop"
        self._frozen_pos = 0.0           # 原生暂停时冻住的位置（秒）
        self._silent_secs = 0.0          # 连续静音累计
        self._last_data_at = time.time()
        self._sample_rate = 44100
        self._channels = 2
        self._pause_lock = asyncio.Lock()
        self._resume_plan: tuple[Chunk | None, list[Chunk], float] | None = None
        self._resume_seq = 0
        self._resume_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None

        # 被打断后续播（小爱播报 / 整点报时 / 闹钟抢走播放器）
        self._speaker_task: asyncio.Task | None = None
        self._interrupt_task: asyncio.Task | None = None
        self._interrupt_hits = 0
        self._last_interrupt_at = 0.0
        self._interrupt_count = 0          # 本会话被打断过几次（状态页显示）
        self._user_paused = False          # 用户明确按的暂停：别再被「有声音」拉回去
        self._interrupt_waiting = False    # 正在等「它说完」
        self._gate = asyncio.Event()       # DLNA 反压闸门：清掉就卡住拉流进程
        self._gate.set()
        # 打断续播的阈值在这里取一次快照：老测试里的 cfg 是 SimpleNamespace，
        # 没有这些字段，缺省就当关闭，不去改它们的桩。
        self._ir_on = bool(getattr(cfg, "interrupt_resume", False))
        self._ir_poll = float(getattr(cfg, "interrupt_poll_sec", 1.5))
        self._ir_confirm = int(getattr(cfg, "interrupt_confirm", 2))
        self._ir_wait = float(getattr(cfg, "interrupt_wait_sec", 5.0))
        self._ir_gap = float(getattr(cfg, "interrupt_retry_gap", 5.0))
        self._ir_retries = int(getattr(cfg, "interrupt_retries", 6))
        self._ir_cooldown = float(getattr(cfg, "interrupt_cooldown", 8.0))
        self._ir_max_wait = float(getattr(cfg, "interrupt_max_wait", 180.0))

    # ------------------------------------------------ AirPlay / 实时 PCM
    async def start_pcm(self, sample_rate: int = 44100, channels: int = 2,
                        kind: str = "pcm") -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.kind = kind
        self._sample_rate, self._channels = sample_rate, channels
        self._last_data_at = time.time()
        chunk_seconds = int(self.speaker.get("chunk_seconds") or self.cfg.chunk_seconds)
        frames = max(40, round(chunk_seconds * sample_rate / 1152))
        first = max(16, round(max(1, self.cfg.first_chunk_seconds) * sample_rate / 1152))
        self.writer = ChunkWriter(self.work_dir, frames, on_ready=self._on_chunk, first_frames=first)
        self.encoder = PcmEncoder(self.writer, sample_rate, channels, self.cfg.mp3_bitrate)
        self.pusher = ChainPusher(
            self.xiaomi, self.speaker["device_id"],
            self.speaker.get("play_api") or "music",
            self.server, self.token, self.base_url,
        )
        self.pusher.start()
        await self.encoder.start()
        # DLNA 的暂停由控制点显式下发，不需要看门狗猜
        if kind == "pcm" and self._watch_task is None:
            self._watch_task = asyncio.create_task(self._watch_pause())
        if self._ir_on and self._speaker_task is None:
            self._speaker_task = asyncio.create_task(self._watch_speaker())
        log.info("会话 %s 开始接收 PCM (%s Hz / %s ch, 来源 %s)", self.sid, sample_rate, channels, kind)
        # 把「输出的是什么」也打出来：本机只给完整 MP3 文件，不存在 wav/mp3 直播流分支
        log.info("会话 %s 输出: 完整 MP3 分片（每段最多 %ss，%s，带 Content-Length/Range/HEAD）",
                 self.sid, chunk_seconds, self.cfg.mp3_bitrate)

    async def feed_pcm(self, pcm: bytes) -> None:
        if self._closed or self.kind not in ("pcm", "dlna"):
            return
        self._last_data_at = time.time()
        secs = len(pcm) / (2 * self._channels * max(1, self._sample_rate))
        self.consumed_secs += secs

        if self.kind == "dlna":
            # DLNA 的暂停是显式指令，暂停期间拉流进程已经被停掉；
            # 这里既不猜静音，也不做「有声音就自动续播」。
            if self._paused:
                if self._interrupt_waiting:
                    # 反压而不是丢弃：卡住这里，ffmpeg 的 stdout 写满就会自己停下，
                    # 恢复后从同一个字节继续 —— 文件时间轴不会跳，进度也不会和声音脱节。
                    await self._gate.wait()
                return
            if self.encoder:
                await self.encoder.write(pcm)
            return

        silent = is_silent(pcm)

        if self._paused:
            # 被打断等它说完的这段时间，输入是「正常音乐」而不是静音：
            # AirPlay 是直播源，只能丢掉 —— 否则会越积越多、永远落后于手机。
            if self._interrupt_waiting or self._user_paused:
                return
            # 暂停还在进行中（锁被占着）：这时候的「有声音」不能算数，
            # 否则 pause() 里几个 await 的窗口就足以把刚按下的暂停顶回去。
            if self._pause_lock.locked():
                return
            # 暂停期间来的数据（通常是静音）丢掉；一旦有真实声音就自动续上。
            # 续播要等 0.35s 确认，不能在这里阻塞 —— shairport 的管道缓冲只有 60KB 左右，
            # 卡住 0.35s 就够把它灌满了。所以扔到后台去做，PCM 照常进编码器。
            if silent:
                return
            if self._resume_task is None or self._resume_task.done():
                self._resume_task = asyncio.create_task(
                    self.resume(reason="收到音频数据"))
            silent = False

        if silent:
            self._silent_secs += secs
            if (self.cfg.pause_silence_sec > 0 and self._silent_secs >= self.cfg.pause_silence_sec
                    and self._can_pause()):
                await self.pause(reason=f"连续静音 {self._silent_secs:.1f}s", by_user=False)
                return
        else:
            self._silent_secs = 0.0

        if self.encoder:
            await self.encoder.write(pcm)

    def _can_pause(self) -> bool:
        """还没推出任何段时不判暂停：投屏刚建立的几百毫秒里本来就是静音。"""
        return bool(self.pusher and self.pusher.segments_pushed > 0)

    async def _watch_pause(self) -> None:
        """断流检测：播放器暂停后 shairport-sync 干脆不输出，光靠静音判不出来。"""
        try:
            while not self._closed:
                await asyncio.sleep(WATCH_INTERVAL)
                if self._paused:
                    # 原生暂停挂太久就松手，别让音箱一直吊着一个停住的连接
                    if (self._pause_mode == "native" and self.cfg.pause_max_sec > 0
                            and time.time() - self._paused_at > self.cfg.pause_max_sec):
                        await self._park_paused()
                    continue
                if self.kind != "pcm":
                    continue
                limit = self.cfg.pause_silence_sec
                if limit <= 0 or not self._can_pause():
                    continue
                # 一个字节都不来，比「持续送静音」更确定是暂停，可以判得更早；
                # 原生暂停下误判几乎无代价（停一下再原样接着放），所以放心用短阈值。
                if self.cfg.pause_native:
                    limit = min(limit, max(0.3, self.cfg.pause_idle_sec))
                idle = time.time() - self._last_data_at
                if idle >= limit:
                    await self.pause(reason=f"断流 {idle:.1f}s", by_user=False)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # 看门狗自己不能把会话带崩
            log.warning("暂停看门狗异常: %s", exc)

    # ------------------------------------------------ 被打断后续播
    async def _watch_speaker(self) -> None:
        """盯着音箱自己怎么说，而不是盯我们的输入。

        AirPlay 那边播放器就算被小爱抢走了，手机还是在照常送 PCM——输入侧
        一切正常，只有问音箱才知道它已经不在放我们的歌了（播报天气、整点
        报时、闹钟都会这样）。所以这里轮询 player_get_play_status。
        """
        hits = 0
        try:
            while not self._closed:
                await asyncio.sleep(max(0.3, self._ir_poll))
                if self._closed:
                    return
                if self._paused or not self.pusher or self.pusher.state != "playing":
                    hits = 0
                    continue
                if self.pusher.segments_pushed <= 0:
                    hits = 0
                    continue
                if time.time() - self._last_interrupt_at < self._ir_cooldown:
                    continue
                st = await self._safe_status()
                if st is None:
                    continue
                if st.get("playing"):
                    hits = 0
                    continue
                hits += 1
                if hits < max(1, self._ir_confirm):
                    continue
                hits = 0
                await self._on_interrupted(st)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("音箱看护异常: %s", exc)

    async def _on_interrupted(self, st: dict) -> None:
        """音箱没在放我们的歌了：把位置记下来，等它说完再续上。"""
        if self._closed or self._paused or not self.pusher:
            return
        name = self.speaker.get("name", "")
        # 必须抢在 _paused 之前置位：下面几步都有 await，中间只要有一包 PCM
        # 进来，feed_pcm 就会当成「有声音」自动恢复，和这里抢同一条路。
        self._interrupt_waiting = True
        self._gate.clear()
        async with self._pause_lock:
            if self._closed or self._paused or not self.pusher:
                return
            self._user_paused = False
            self._paused = True
            self._paused_at = time.time()
            self._pause_reason = "被小爱打断"
            self._pause_mode = "stop"
            cur, pending, pos = await self.pusher.pause()
            if self.encoder:
                await self.encoder.flush_tail()
            pending += self.pusher.drain_pending()
            self._resume_plan = (cur, pending, pos)
            self._frozen_pos = pos
        self._interrupt_hits = 0
        self._last_interrupt_at = time.time()
        self._interrupt_count += 1
        log.warning("[%s] 播放被打断（音箱报 status=%s position=%s），在 %.1fs 处挂起，"
                    "等它说完再续", name, st.get("status"), st.get("position"), pos)
        if self._interrupt_task and not self._interrupt_task.done():
            self._interrupt_task.cancel()
        # 放后台：这里如果同步等，会把 PCM 管道堵住（shairport 的缓冲只有几百毫秒）
        self._interrupt_task = asyncio.create_task(self._resume_after_interrupt())

    async def _resume_after_interrupt(self) -> None:
        """从断点重新推一段接上。推不成（它还在说话）就隔一会儿再来。

        和用户手动「继续」的区别：那条路优先让音箱原生续播，因为没有别人占着
        播放器；被打断时播放器已经易主，只能老老实实重推。
        """
        name = self.speaker.get("name", "")
        cfg = self.cfg
        started = time.time()
        try:
            await asyncio.sleep(max(0.0, self._ir_wait))
            attempts = max(1, self._ir_retries)
            for attempt in range(1, attempts + 1):
                if self._closed or not self._paused:
                    return
                if time.time() - started > self._ir_max_wait:
                    break
                plan = self._resume_plan
                if not plan:
                    return
                cur, pending, pos = plan
                head = await self._make_resume_segment(cur, pos)
                if head is None:
                    # 没有可裁的段（比如整段已经播完），只能把待推的直接接上
                    if not pending:
                        break
                    first = pending.pop(0)
                    ok = await self.pusher.push_one(first.name, first.path, first.duration)
                else:
                    if cur is not None:
                        self.pusher.rewind_to(cur.duration, max(0.0, pos - cfg.pause_rewind_sec))
                    ok = await self.pusher.push_one(*head)
                if ok:
                    for c in pending:
                        self.pusher.enqueue(c.name, c.path, c.duration)
                    if self.writer:
                        self.writer.bump_generation()
                    self.pusher.resume_native(0.0)
                    self._last_interrupt_at = time.time()
                    self._interrupt_waiting = False
                    self._gate.set()          # 放开反压，拉流/编码接着走
                    self._finish_resume()
                    log.info("[%s] 打断结束，从 %.1fs 续上（第 %d 次尝试）%s",
                             name, pos, attempt, f"，续播段 {head[0]}" if head else "")
                    return
                log.info("[%s] 第 %d 次续播没被拉流，可能还在说话，%.0fs 后再试",
                         name, attempt, self._ir_gap)
                await asyncio.sleep(max(0.5, self._ir_gap))
            # 试到头了：保持暂停，让用户决定（网页上仍能看到「已暂停 · 被小爱打断」）
            log.warning("[%s] 打断后没能自动续上，停在 %.1fs，"
                        "可以在网页点「继续」或重新投屏", name, self._frozen_pos)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("[%s] 自动续播异常: %s", name, exc)

    async def _park_paused(self) -> None:
        """暂停太久：让音箱松手，位置仍然记着，恢复时走裁剪重推。"""
        async with self._pause_lock:
            if not self._paused or self._pause_mode != "native" or not self.pusher:
                return
            cur, pending, pos = await self.pusher.pause()
            self._resume_plan = (cur, pending, pos)
            self._pause_mode = "stop"
            self._frozen_pos = pos
        try:
            await self.xiaomi.stop(self.speaker["device_id"])
        except Exception as exc:
            log.debug("暂停超时后停止音箱失败(忽略): %s", exc)
        log.info("[%s] 暂停已超过 %.0f 分钟，先让音箱松手（恢复时从 %.1fs 重推）",
                 self.speaker.get("name", ""), self.cfg.pause_max_sec / 60, pos)

    async def _on_chunk(self, name: str, path: Path, duration: float) -> None:
        self.server.register(self.token, name, path, duration)
        if self.pusher:
            self.pusher.enqueue(name, path, duration)

    async def flush_pending(self) -> None:
        """把编码器里不足一段的帧封段并排队。

        DLNA 暂停时用：拉流进程马上要停，这些已经编码好的声音必须留成段，
        否则恢复时会丢掉最多一个段长的音频，或者和新拉的流重复。
        """
        if self.encoder:
            await self.encoder.flush_tail()

    # ------------------------------------------------ 暂停 / 恢复
    async def _safe_status(self) -> dict | None:
        try:
            return await self.xiaomi.status(self.speaker["device_id"])
        except Exception as exc:
            log.debug("查询播放状态失败(忽略): %s", exc)
            return None

    async def _native_pause(self) -> float | None:
        """让音箱自己暂停。成功返回冻结位置（秒），它不认这条指令则返回 None。

        为什么要问两遍：小米音箱存在「应了暂停但照放」的固件，所以下发后
        必须回头看 status，确认它真的不在播了才算数（trackferry 同样这么做）。
        """
        if not self.cfg.pause_native or not self.pusher:
            return None
        dev = self.speaker["device_id"]
        for _ in range(2):
            try:
                await self.xiaomi.pause(dev)
            except Exception as exc:
                log.debug("原生暂停指令失败: %s", exc)
                return None
            await asyncio.sleep(NATIVE_VERIFY_DELAY)
            st = await self._safe_status()
            if st is None:
                return None
            if st.get("playing"):
                continue          # 应了没做，再喊一次
            await self.pusher.freeze()
            # 音箱自己报的位置更准，但要防止它报 0 或者乱报：
            # 只在与我们自己算的时钟相差 2 秒以内时才采信，否则用我们的。
            pos = st.get("position")
            cur = self.pusher.current
            ours = self.pusher.position
            if isinstance(pos, (int, float)) and pos >= 0 and cur is not None:
                spoken = min(max(0.0, float(pos)), cur.duration)
                self.pusher.frozen_at = spoken if abs(spoken - ours) <= 2.0 else ours
            return self.pusher.position
        log.info("[%s] 音箱没理会暂停指令，改用停止 + 重推", self.speaker.get("name", ""))
        return None

    async def _native_resume(self, pos: float) -> bool:
        """发 play 让音箱从原位置接着放。确认它真的动起来了才返回 True。"""
        dev = self.speaker["device_id"]
        for _ in range(2):
            try:
                await self.xiaomi.resume(dev)
            except Exception as exc:
                log.warning("原生续播指令失败: %s", exc)
                return False
            await asyncio.sleep(NATIVE_VERIFY_DELAY)
            st = await self._safe_status()
            if st is None:
                return False
            if st.get("playing"):
                self.pusher.resume_native(pos)
                return True
        log.info("[%s] 音箱没有接着放，改用重推", self.speaker.get("name", ""))
        return False

    async def pause(self, reason: str = "", by_user: bool = True) -> bool:
        """暂停。by_user=False 表示是看门狗自己判出来的（静音 / 断流）。

        两种暂停的恢复条件不一样：看门狗判的，音频一回来就该接上；
        用户按的，得等用户自己按「继续」或重新投屏，不然网页那个按钮形同虚设
        （手机并不知道我们停了，它会一直送音乐）。
        """
        async with self._pause_lock:
            if self._paused or self._closed or self.kind not in ("pcm", "dlna") or not self.pusher:
                return False
            # 用户主动暂停优先于自动续播：把还在等的那只手撤回来
            self._cancel_interrupt()
            self._user_paused = by_user
            self._paused = True
            self._paused_at = time.time()
            self._pause_reason = reason

            # 一级：让音箱自己暂停，位置由它记着，恢复时原样接上
            pos = await self._native_pause()
            if pos is not None:
                self._pause_mode = "native"
                self._frozen_pos = pos
                log.info("[%s] 已暂停 (%s)，音箱原生暂停在 %.1fs",
                         self.speaker.get("name", ""), reason or "手动", pos)
                return True

            # 二级：停止 + 记住段位置，恢复时裁剪重推
            self._pause_mode = "stop"
            cur, pending, pos = await self.pusher.pause()
            tail = None
            if self.encoder:
                tail = await self.encoder.flush_tail()
            # flush 出来的尾段直接进队列，然后一起收进「待推」清单
            pending += self.pusher.drain_pending()
            self._resume_plan = (cur, pending, pos)
            self._frozen_pos = pos

            try:
                await self.xiaomi.stop(self.speaker["device_id"])
            except Exception as exc:
                log.debug("暂停时停止音箱失败(忽略): %s", exc)

            log.info("[%s] 已暂停 (%s)，当前段 %s 播到 %.1fs，待推 %d 段%s",
                     self.speaker.get("name", ""), reason or "手动",
                     cur.name if cur else "-", pos, len(pending),
                     f"，尾段 {tail[0]}" if tail else "")
            return True

    async def resume(self, reason: str = "") -> bool:
        async with self._pause_lock:
            if not self._paused or self._closed or not self.pusher:
                return False
            # 手动恢复：撤掉自动续播，放开反压闸门
            self._cancel_interrupt()
            self._interrupt_waiting = False
            self._gate.set()

            # 一级：原生暂停的直接发 play，从原位置接着放
            if self._pause_mode == "native" and await self._native_resume(self._frozen_pos):
                self._finish_resume()
                log.info("[%s] 恢复播放 (%s)，音箱从 %.1fs 原位继续",
                         self.speaker.get("name", ""), reason or "手动", self._frozen_pos)
                return True

            # 二级：裁剪重推。原生续播失败时这里补一份重推计划（段和队列都还在）
            plan = self._resume_plan
            if plan is None and self.pusher.current is not None:
                plan = await self.pusher.pause()
            head = None
            if plan:
                cur, pending, pos = plan
                head = await self._make_resume_segment(cur, pos)
                if head:
                    self.pusher.enqueue(*head)
                for c in pending:
                    self.pusher.enqueue(c.name, c.path, c.duration)
            if self.writer:
                self.writer.bump_generation()
            self.pusher.resume()
            self._finish_resume()
            log.info("[%s] 恢复播放 (%s)%s",
                     self.speaker.get("name", ""), reason or "手动",
                     f"，续播段 {head[0]} 起" if head else "")
            return True

    def _finish_resume(self) -> None:
        self._paused = False
        self._paused_at = 0.0
        self._pause_mode = ""
        self._frozen_pos = 0.0
        self._resume_plan = None
        self._silent_secs = 0.0
        self._last_data_at = time.time()
        self._interrupt_hits = 0
        self._user_paused = False

    def _cancel_interrupt(self) -> None:
        self._interrupt_waiting = False
        if self._interrupt_task and not self._interrupt_task.done():
            self._interrupt_task.cancel()
        self._interrupt_task = None

    async def _make_resume_segment(self, cur: Chunk | None, pos: float) -> tuple[str, Path, float] | None:
        """把「正在播但被打断」的段裁掉已播部分，做成从暂停点开始的新段。"""
        if cur is None:
            return None
        path = Path(cur.path)
        if not path.exists():
            return None
        try:
            frames, spf, rate = split_frames(path.read_bytes())
        except Exception as exc:
            log.warning("裁剪续播段失败: %s", exc)
            return None
        if not frames:
            return None
        skip_secs = max(0.0, pos - max(0.0, self.cfg.pause_rewind_sec))
        skip = int(skip_secs * rate / max(1, spf))
        skip = min(skip, len(frames) - 1)
        tail = frames[skip:]
        if len(tail) < 2:
            return None
        self._resume_seq += 1
        name = f"resume-{self._resume_seq:02d}.mp3"
        out = self.work_dir / name
        await write_frames(out, tail)
        duration = len(tail) * spf / max(1, rate)
        self.server.register(self.token, name, out, duration)
        return name, out, duration

    # ------------------------------------------------ 媒体文件 / URL
    async def play_media(self, src: str, media_id: str | None = None) -> dict:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.kind = "media"
        media_id = media_id or secrets.token_hex(8)
        dst = self.work_dir / f"{media_id}.mp3"
        duration = await transcode_to_mp3(src, dst, self.cfg.mp3_bitrate)
        name = f"{media_id}.mp3"
        self.server.register(self.token, name, dst, duration)
        self.pusher = ChainPusher(
            self.xiaomi, self.speaker["device_id"],
            self.speaker.get("play_api") or "music",
            self.server, self.token, self.base_url,
        )
        self.pusher.start()
        self.pusher.enqueue(name, dst, duration)
        await self.pusher.finish()
        return {"segment": name, "duration": duration, "url": self.server.url(self.base_url, self.token, name)}

    # ------------------------------------------------ 收尾
    async def stop(self, tell_speaker: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        self._paused = False
        self._cancel_interrupt()
        self._gate.set()          # 放开可能还在等的拉流进程，好让它自己结束
        if self._resume_task:
            self._resume_task.cancel()
            self._resume_task = None
        if self._watch_task:
            self._watch_task.cancel()
            self._watch_task = None
        if self._speaker_task:
            self._speaker_task.cancel()
            self._speaker_task = None
        if self.pusher:
            await self.pusher.stop()
        if self.encoder:
            await self.encoder.stop()
        if tell_speaker:
            try:
                await self.xiaomi.stop(self.speaker["device_id"])
            except Exception as exc:
                log.debug("停止指令发送失败(忽略): %s", exc)
        self.server.drop_token(self.token)
        await asyncio.sleep(0.5)
        shutil.rmtree(self.work_dir, ignore_errors=True)
        log.info("会话 %s 已结束", self.sid)

    @property
    def closed(self) -> bool:
        return self._closed

    def status(self) -> dict:
        pusher = self.pusher
        return {
            "sid": self.sid,
            "kind": self.kind,
            "state": pusher.state if pusher else "idle",
            "paused": self._paused,
            "pause_mode": self._pause_mode,
            "pause_reason": self._pause_reason if self._paused else "",
            "paused_at": round(self._paused_at, 3) if self._paused else 0,
            "position": round(self._frozen_pos if self._paused and self._pause_mode == "native"
                              else (pusher.position if pusher else 0.0), 2),
            "segments_pushed": pusher.segments_pushed if pusher else 0,
            "segments_missed": pusher.segments_missed if pusher else 0,
            "last_error": pusher.last_error if pusher else "",
            "interrupts": self._interrupt_count,
            "interrupting": self._interrupt_waiting,
            "uptime": round(time.time() - self.started_at, 1),
        }


class SessionManager:
    def __init__(self, cfg, server: FileStreamServer, base_url: str) -> None:
        self.cfg = cfg
        self.server = server
        self.base_url = base_url
        self._sessions: dict[str, StreamSession] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(self, xiaomi, speaker: dict) -> StreamSession:
        async with self._lock:
            old = self._sessions.get(speaker["id"])
            if old and not old._closed:
                return old
            sess = StreamSession(self.cfg, xiaomi, speaker, self.server, self.base_url)
            self._sessions[speaker["id"]] = sess
            return sess

    async def take(self, xiaomi, speaker: dict, kind: str) -> StreamSession:
        """按输入类型接管同一台音箱。

        AirPlay 与 DLNA 是两条独立的 PCM 时间轴，混进同一个会话会串音：
        所以新来源开始时，把来源不同的旧会话关掉再建新的。
        """
        stale: StreamSession | None = None
        async with self._lock:
            old = self._sessions.get(speaker["id"])
            if old and not old._closed and old.kind not in ("idle", kind):
                self._sessions.pop(speaker["id"], None)
                stale = old
            elif old and not old._closed:
                return old
        if stale is not None:
            log.info("[%s] 输入来源切换为 %s，关闭旧的 %s 会话",
                     speaker.get("name", ""), kind, stale.kind)
            await stale.stop(tell_speaker=True)
        async with self._lock:
            sess = StreamSession(self.cfg, xiaomi, speaker, self.server, self.base_url)
            self._sessions[speaker["id"]] = sess
            return sess

    def get(self, speaker_id: str) -> StreamSession | None:
        s = self._sessions.get(speaker_id)
        return s if s and not s._closed else None

    async def close(self, speaker_id: str, tell_speaker: bool = True) -> None:
        s = self._sessions.pop(speaker_id, None)
        if s:
            await s.stop(tell_speaker=tell_speaker)

    async def close_all(self) -> None:
        for sid in list(self._sessions):
            await self.close(sid)
