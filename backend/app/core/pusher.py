"""推送调度：把段文件一段一段交给音箱，并确认它真的来拉了。

小米云的 ubus 回执永远是 code=0（代理转发成功），所以「下发成功」不代表出声。
唯一可信的信号是：我们的文件服务器收到了这个段的 GET。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

log = logging.getLogger("miair.pusher")

LEAD_SECONDS = 1.0        # 提前多少秒切下一段
HIT_TIMEOUT = 6.0         # 下发后等多久看它来拉流
INTERRUPT_HIT_TIMEOUT = 4.0   # 打断恢复时等得短一点：还在说话就别耗着


@dataclass
class Chunk:
    name: str
    path: object
    duration: float


class ChainPusher:
    def __init__(self, xiaomi, device_id: str, api: str, server, token: str,
                 base_url: str) -> None:
        self.xiaomi = xiaomi
        self.device_id = device_id
        self.api = api
        self.server = server
        self.token = token
        self.base_url = base_url

        self._queue: asyncio.Queue[Chunk | None] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._stop = False
        self._alias = 0

        self.current: Chunk | None = None
        self.started_at: float = 0.0
        self.frozen_at: float | None = None   # 暂停时冻结住的播放位置（秒）
        self._resumed_at: float | None = None  # 原生续播后要接回的位置
        self.segments_pushed = 0
        self.segments_missed = 0
        self.pushed_secs = 0.0     # 已交给音箱的段总时长（DLNA 报进度用）
        self.last_error = ""
        self.state = "idle"

    # ------------------------------------------------ 外部接口
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def enqueue(self, name: str, path, duration: float) -> None:
        self._queue.put_nowait(Chunk(name=name, path=path, duration=duration))

    async def finish(self) -> None:
        """输入结束：把队列放空后由 worker 自己收尾。"""
        self._queue.put_nowait(None)

    async def _cancel_worker(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def freeze(self) -> float:
        """原生暂停：音箱自己停在原地，我们只把时钟冻住、队列原封不动。

        和 pause() 的区别是这里什么也不丢：正在播的段还在音箱上，
        排队等推的段还在队列里，恢复时直接从 frozen_at 接着往下排。
        """
        pos = self.position
        await self._cancel_worker()
        self.frozen_at = pos
        self.state = "paused"
        return pos

    def resume_native(self, pos: float) -> None:
        """原生续播：接着刚才的段往下数它的剩余时长，到点再推下一段。"""
        if self._stop:
            return
        self.frozen_at = None
        self._resumed_at = max(0.0, pos)
        self.state = "running"
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def pause(self) -> tuple[Chunk | None, list[Chunk], float]:
        """暂停推送，返回 (正在播的段, 还没推的段, 已播秒数)。

        音箱是被我们自己 stop 掉的，所以「正在播的段」并没有播完，
        恢复时要用它裁出续播点。
        """
        pos = self.position
        await self._cancel_worker()
        pending = self.drain_pending()
        cur, self.current = self.current, None
        self.started_at = 0.0
        self.frozen_at = pos
        self._resumed_at = None
        self.state = "paused"
        return cur, pending, pos

    def resume(self) -> None:
        if self._stop:
            return
        self.frozen_at = None
        self._resumed_at = None
        self.state = "running"
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def drain_pending(self) -> list[Chunk]:
        out: list[Chunk] = []
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is not None:
                out.append(item)
        return out

    async def push_one(self, name: str, path, duration: float,
                       hit_timeout: float = INTERRUPT_HIT_TIMEOUT) -> bool:
        """跳过队列立刻下发一段并等音箱来拉，返回音箱是否真的取了。

        打断恢复专用：这时候必须知道「这一推到底成没成」，才能决定要不要再试；
        走队列的话成败被 worker 吞掉，会把后续段推到还在说话的音箱上。
        """
        chunk = Chunk(name=name, path=path, duration=duration)
        if not await self._push(chunk, hit_timeout):
            return False
        self.current = chunk
        self.started_at = time.time()
        self.frozen_at = None
        self._resumed_at = None
        self.state = "playing"
        self.segments_pushed += 1
        self.pushed_secs += max(0.0, duration)
        return True

    def rewind_to(self, old_duration: float, pos: float) -> None:
        """重推前把进度基准退回到裁剪点。

        进度是按「已下发段时长之和 − 当前段时长 + 段内位置」算的。重推的是一个
        裁剪过的段，如果不修正，DLNA 控制点看到的进度会比真实播放提前一整段。
        """
        self.pushed_secs = max(0.0, self.pushed_secs - max(0.0, old_duration) + max(0.0, pos))

    async def stop(self) -> None:
        self._stop = True
        self._queue.put_nowait(None)
        await self._cancel_worker()
        self.frozen_at = None
        self._resumed_at = None
        self.state = "stopped"

    @property
    def position(self) -> float:
        if self.frozen_at is not None:
            return self.frozen_at
        if not self.current or not self.started_at:
            return 0.0
        return max(0.0, min(self.current.duration, time.time() - self.started_at))

    @property
    def media_position(self) -> float:
        """从会话第一段算起的累计播放位置。

        `position` 只是「当前段内播了多久」，每切一段就归零；
        DLNA 控制点要的是整首曲子的进度，所以用已下发段时长反推。
        """
        if not self.current:
            return max(0.0, self.pushed_secs)
        return max(0.0, self.pushed_secs - self.current.duration + self.position)

    # ------------------------------------------------ 主循环
    async def _run(self) -> None:
        while not self._stop:
            # 原生续播：当前段还在音箱上冻着，从冻结的位置接着数它的剩余时长
            if self._resumed_at is not None:
                pos, self._resumed_at = self._resumed_at, None
                cur = self.current
                if cur is not None:
                    self.started_at = time.time() - min(pos, cur.duration)
                    self.state = "playing"
                    if not await self._await_turn(cur):
                        return
                    continue
                self.current, self.started_at = None, 0.0

            try:
                chunk = await self._queue.get()
            except asyncio.CancelledError:
                return
            if chunk is None:
                self.state = "finished"
                return

            ok = await self._push(chunk)
            if not ok:
                self.segments_missed += 1
                continue

            self.current = chunk
            self.started_at = time.time()
            self.state = "playing"
            self.segments_pushed += 1
            self.pushed_secs += max(0.0, chunk.duration)
            if not await self._await_turn(chunk):
                return

    async def _await_turn(self, chunk: Chunk) -> bool:
        """等这一段播到该切下一个的时候。返回 False 表示该收尾了。"""
        wait = max(0.5, chunk.duration - self.position - LEAD_SECONDS)
        try:
            nxt = await asyncio.wait_for(self._queue.get(), timeout=wait)
        except asyncio.TimeoutError:
            return True
        except asyncio.CancelledError:
            raise
        if nxt is None:
            # 输入结束，但当前这段还在音箱上放着：必须等它播完再收尾，
            # 否则调用方一关会话就会把最后一段掐掉（听起来是「歌没放完」）。
            remain = max(0.0, chunk.duration - self.position)
            if remain > 0:
                await asyncio.sleep(remain)
            self.state = "finished"
            return False
        self._queue.put_nowait(nxt)
        return True

    async def _push(self, chunk: Chunk, hit_timeout: float | None = None) -> bool:
        name = chunk.name
        url = self.server.url(self.base_url, self.token, name)
        t_push = time.time()
        try:
            await self.xiaomi.play(self.device_id, url, self.api)
        except Exception as exc:
            self.last_error = f"下发失败: {exc}"
            log.warning("段 %s 下发失败: %s", name, exc)
            return False

        timeout = HIT_TIMEOUT if hit_timeout is None else hit_timeout
        if await self._wait_hit(name, t_push, timeout):
            log.info("段 %s 已开始拉流", name)
            return True

        if hit_timeout is not None:
            # 打断恢复：调用方自己会重试，这里不再换名试第二遍，免得一次尝试耗掉十几秒
            self.last_error = f"段 {name} 下发 {timeout:.0f}s 内音箱未拉流"
            return False

        # 换一个文件名再试一次，规避 ROM 的 URL 缓存
        self._alias += 1
        alias = f"r{self._alias}-{name}"
        self.server.register(self.token, alias, chunk.path, chunk.duration)
        url2 = self.server.url(self.base_url, self.token, alias)
        t_push = time.time()
        try:
            await self.xiaomi.play(self.device_id, url2, self.api)
        except Exception as exc:
            self.last_error = f"重试下发失败: {exc}"
            return False
        if await self._wait_hit(alias, t_push):
            log.info("段 %s 重试后开始拉流", name)
            return True

        self.last_error = f"段 {name} 下发 {HIT_TIMEOUT:.0f}s 内音箱未拉流"
        log.warning(self.last_error)
        return False

    async def _wait_hit(self, name: str, since: float, timeout: float = HIT_TIMEOUT) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.server.hits_since(self.token, name, since):
                return True
            await asyncio.sleep(0.25)
        return False
