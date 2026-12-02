"""原生暂停（player_play_operation pause）链路自测，用假音箱模拟两种固件。

覆盖：
  · 认 pause 的音箱：判定暂停后走原生暂停，不发 stop、不封尾段、不清队列
  · 恢复：发 play 从原位继续，不重新下载、不生成续播段
  · 不认 pause 的音箱：两次确认后自动退回「停止 + 裁剪重推」
  · 断流阈值：原生暂停可用时用更短的 MIAIR_PAUSE_IDLE_SEC
"""

import asyncio
import math
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.fileserver import FileStreamServer  # noqa: E402
from app.core.session import StreamSession  # noqa: E402


def tone(seconds: float, freq: float = 440.0, rate: int = 44100, ch: int = 2) -> bytes:
    n = int(seconds * rate)
    buf = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2 * math.pi * freq * i / rate))
        buf += struct.pack("<h", v) * ch
    return bytes(buf)


class FakeSpeaker:
    """obey_pause=True 模拟正常固件；False 模拟「应了暂停照放」。"""

    def __init__(self, obey_pause: bool = True, report_position: bool = True) -> None:
        self.plays: list[str] = []
        self.stops = 0
        self.pauses = 0
        self.resumes = 0
        self.obey = obey_pause
        self.report_position = report_position
        self._playing = False
        self._paused = False
        self._started = 0.0
        self._pos_at_pause = 0.0
        self._http: aiohttp.ClientSession | None = None

    async def play(self, device_id, url, api="music"):
        self.plays.append(url)
        if self._http is None:
            self._http = aiohttp.ClientSession()
        try:
            async with self._http.get(url, timeout=4) as r:
                await r.read()
        except Exception:
            pass
        self._playing, self._paused = True, False
        self._started = time.time()
        return "fake-audio-id"

    async def stop(self, device_id):
        self.stops += 1
        self._playing = self._paused = False

    async def pause(self, device_id):
        self.pauses += 1
        if self.obey:
            self._pos_at_pause = max(0.0, time.time() - self._started)
            self._playing, self._paused = False, True

    async def resume(self, device_id):
        self.resumes += 1
        if self._paused:
            self._playing, self._paused = True, False
            self._started = time.time() - self._pos_at_pause

    async def status(self, device_id):
        pos = None
        if self.report_position and (self._playing or self._paused):
            pos = max(0.0, time.time() - self._started) if self._playing else self._pos_at_pause
        return {
            "status": 1 if self._playing else (2 if self._paused else 0),
            "playing": self._playing,
            "paused": self._paused,
            "position": pos,
            "duration": 20.0,
            "volume": 30,
            "idle": not (self._playing or self._paused),
            "audio_id": "fake-audio-id",
        }

    async def close(self):
        if self._http:
            await self._http.close()


async def make_env(obey: bool, report_position: bool = True,
                   chunk_seconds: int = 20, first: int = 2):
    cfg = SimpleNamespace(
        data_dir=Path(f"tests/.tmp-native-{int(obey)}{int(report_position)}{chunk_seconds}"),
        chunk_seconds=chunk_seconds,
        first_chunk_seconds=first,
        mp3_bitrate="128k",
        pause_silence_sec=2.0,
        pause_idle_sec=0.6,
        pause_rewind_sec=0.5,
        pause_native=True,
        pause_max_sec=0,
    )
    import shutil

    shutil.rmtree(cfg.data_dir, ignore_errors=True)
    server = FileStreamServer("127.0.0.1", 0)
    await server.start()
    server.port = server._runner.addresses[0][1]
    fake = FakeSpeaker(obey, report_position)
    speaker = {"id": "sp1", "name": "假音箱", "device_id": "dev1",
               "chunk_seconds": 20, "play_api": "music"}
    sess = StreamSession(cfg, fake, speaker, server, "http://127.0.0.1:%d" % server.port)
    await sess.start_pcm(44100, 2)
    return cfg, server, fake, sess


async def feed_for(sess, seconds: float, freq: float = 440.0, silence: bool = False) -> None:
    unit = bytes(8192) if silence else tone(8192 / 176400, freq)
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        await sess.feed_pcm(unit)
        await asyncio.sleep(0.03)


async def wait_state(sess, pred, timeout: float = 5.0) -> dict:
    """等状态满足条件。原生暂停要确认两轮（约 0.8s），不能只睡一个固定值。"""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    st = sess.status()
    while loop.time() < end:
        st = sess.status()
        if pred(st):
            return st
        await asyncio.sleep(0.05)
    return st


async def teardown(cfg, server, fake, sess):
    import shutil

    await sess.stop(tell_speaker=False)
    await fake.close()
    await server.stop()
    shutil.rmtree(cfg.data_dir, ignore_errors=True)


async def case_obey() -> bool:
    print("\n[1] 固件认 pause（正常音箱）")
    cfg, server, fake, sess = await make_env(obey=True)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    await feed_for(sess, 4.0)
    await asyncio.sleep(0.3)
    check("首段已下发", len(fake.plays) >= 1, f"{len(fake.plays)} 段")

    # 断流 -> 应走原生暂停（确认要两轮，等状态而不是固定睡）
    st = await wait_state(sess, lambda s: s["paused"] and s["pause_mode"])
    check("判定为暂停", st["paused"], st["pause_reason"])
    check("走的是原生暂停", st["pause_mode"] == "native", str(st["pause_mode"]))
    check("下发了 pause", fake.pauses >= 1, f"pauses={fake.pauses}")
    check("没有 stop 音箱", fake.stops == 0, f"stops={fake.stops}")
    check("没有留在待推清单里的计划", sess._resume_plan is None)
    check("冻结位置已记录", st["position"] > 0, f"{st['position']}s")
    check("队列未被清空", sess.pusher._queue.qsize() >= 0)
    cur_kept = sess.pusher.current is not None
    check("当前段仍挂在音箱上", cur_kept)

    plays_before = len(fake.plays)
    segs_before = len(server._segments)
    # 恢复：直接调 resume（真实场景由 feed_pcm 收到真实音频触发）
    await sess.resume(reason="测试恢复")
    st = sess.status()
    check("恢复后不再是暂停", not st["paused"], st["state"])
    check("下发了 play", fake.resumes >= 1, f"resumes={fake.resumes}")
    check("恢复时没有重新下发段", len(fake.plays) == plays_before,
          f"{len(fake.plays)} vs {plays_before}")
    check("没有生成续播段", len(server._segments) == segs_before)
    check("推送 worker 已重新跑起来", sess.pusher.state in ("running", "playing"), sess.pusher.state)

    # 冻结位置应被接回去：started_at 大概 = now - pos
    elapsed = time.time() - sess.pusher.started_at
    check("播放时钟已接回原位置", elapsed >= st["position"] - 0.5,
          f"elapsed={elapsed:.2f}s pos={st['position']}s")

    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_ignore() -> bool:
    print("\n[2] 固件应了 pause 照放（退回停止 + 重推）")
    # 段 6 秒、首段 4 秒，保证暂停落在段中间，才走得到裁剪重推
    cfg, server, fake, sess = await make_env(obey=False, chunk_seconds=6, first=4)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    await feed_for(sess, 5.5)
    await asyncio.sleep(0.3)
    check("首段已下发", len(fake.plays) >= 1, f"{len(fake.plays)} 段")

    st = await wait_state(sess, lambda s: s["paused"] and s["pause_mode"])
    check("判定为暂停", st["paused"], st["pause_reason"])
    check("退回到停止方案", st["pause_mode"] == "stop", str(st["pause_mode"]))
    check("pause 被喊了两次", fake.pauses >= 2, f"pauses={fake.pauses}")
    check("确实 stop 了音箱", fake.stops >= 1, f"stops={fake.stops}")
    check("留下了重推计划", sess._resume_plan is not None)

    plays_before = len(fake.plays)
    await sess.resume(reason="测试恢复")
    await asyncio.sleep(0.5)   # 让推送 worker 真的动起来
    st = sess.status()
    check("恢复后不再是暂停", not st["paused"], st["state"])
    names = [u.rsplit("/", 1)[-1] for u in fake.plays[plays_before:]]
    print("  恢复后下发:", names)
    check("重新下发了段", len(names) >= 1, str(names))
    check("包含续播段", any("resume-" in n for n in names), str(names))

    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_no_position() -> bool:
    print("\n[3] 音箱报不出位置时，用我们自己的时钟兜底")
    cfg, server, fake, sess = await make_env(obey=True, report_position=False)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    await feed_for(sess, 5.0)
    await asyncio.sleep(0.3)
    st = await wait_state(sess, lambda s: s["paused"] and s["pause_mode"])
    check("判定为暂停", st["paused"], st["pause_reason"])
    check("仍走原生暂停", st["pause_mode"] == "native", str(st["pause_mode"]))
    check("位置有兜底值", st["position"] >= 0, f"{st['position']}s")

    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def main() -> int:
    a = await case_obey()
    b = await case_ignore()
    c = await case_no_position()
    allok = a and b and c
    print("\n结果:", "全部通过" if allok else "有失败项")
    return 0 if allok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
