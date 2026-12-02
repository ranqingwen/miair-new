"""被打断后自动续播自测（小爱播报 / 整点报时 / 闹钟抢走播放器）。

关键差别：AirPlay 这一侧播放器被抢走时，手机照样在送 PCM，输入侧一切正常。
所以判定必须问音箱（player_get_play_status），不能靠静音/断流。这里覆盖：

  [1] 音箱报「没在播」→ 挂起 → 等它说完 → 从断点重推续播段
  [2] 续播第一次没被拉流（还在说话）→ 隔一会儿重试，成功后才算恢复
  [3] 一直没被拉流 → 试到头就保持暂停，不无限重推
  [4] 用户主动暂停时不触发自动续播（别跟用户抢）
  [5] 连续读到「没在播」才动手，单次中间态不误判
  [6] DLNA 打断时用反压而不是丢数据（拉流进程停在管道上）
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


class InterruptibleSpeaker:
    """能模拟「小爱抢走播放器」的假音箱。

    interrupt()  小爱开口：播放器被夺走，之后一段时间怎么推都不拉流
    calm()       小爱说完：新推的段正常拉
    """

    def __init__(self, fetch: bool = True) -> None:
        self.plays: list[str] = []
        self.stops = 0
        self.pauses = 0
        self.resumes = 0
        self.fetch = fetch              # False = 推了也不来拉（在说话）
        self.playing = False            # 音箱自己的状态
        self._http: aiohttp.ClientSession | None = None
        self.stolen = False

    async def play(self, device_id, url, api="music"):
        self.plays.append(url)
        if self.stolen or not self.fetch:
            # 小爱还在说：指令收下了（code 0），但没人去拉流
            return "fake-audio-id"
        if self._http is None:
            self._http = aiohttp.ClientSession()
        try:
            async with self._http.get(url, timeout=4) as r:
                await r.read()
        except Exception:
            pass
        self.playing = True
        return "fake-audio-id"

    async def stop(self, device_id):
        self.stops += 1
        self.playing = False

    async def pause(self, device_id):
        self.pauses += 1
        self.playing = False

    async def resume(self, device_id):
        self.resumes += 1

    async def status(self, device_id):
        return {
            "status": 1 if self.playing else 0,
            "playing": self.playing,
            "paused": False,
            "position": 3.0 if self.playing else None,
            "duration": 20.0,
            "volume": 30,
            "idle": not self.playing,
            "audio_id": "fake-audio-id",
        }

    def interrupt(self):
        """小爱开口：抢走播放器，并且之后一段时间推送都拉不到。"""
        self.stolen = True
        self.fetch = False
        self.playing = False

    def calm(self):
        """小爱说完。"""
        self.stolen = False
        self.fetch = True

    async def close(self):
        if self._http:
            await self._http.close()


def make_cfg(tag: str, **over) -> SimpleNamespace:
    base = dict(
        data_dir=Path(f"tests/.tmp-ir-{tag}"),
        chunk_seconds=6,
        first_chunk_seconds=3,
        mp3_bitrate="128k",
        pause_silence_sec=2.0,
        pause_idle_sec=0.6,
        pause_rewind_sec=0.5,
        pause_native=True,
        pause_max_sec=0,
        # 打断续播：把等待/间隔调小，测试才跑得快
        interrupt_resume=True,
        interrupt_poll_sec=0.3,
        interrupt_confirm=2,
        interrupt_wait_sec=0.6,
        interrupt_retry_gap=0.6,
        interrupt_retries=3,
        interrupt_cooldown=0.5,
        interrupt_max_wait=20.0,
    )
    base.update(over)
    return SimpleNamespace(**base)


async def make_env(tag: str, fetch: bool = True, **over):
    import shutil

    cfg = make_cfg(tag, **over)
    shutil.rmtree(cfg.data_dir, ignore_errors=True)
    server = FileStreamServer("127.0.0.1", 0)
    await server.start()
    server.port = server._runner.addresses[0][1]
    fake = InterruptibleSpeaker(fetch)
    speaker = {"id": "sp1", "name": "假音箱", "device_id": "dev1",
               "chunk_seconds": cfg.chunk_seconds, "play_api": "music"}
    sess = StreamSession(cfg, fake, speaker, server, "http://127.0.0.1:%d" % server.port)
    await sess.start_pcm(44100, 2)
    return cfg, server, fake, sess


async def feed_for(sess, seconds: float) -> None:
    unit = tone(8192 / 176400)
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        await sess.feed_pcm(unit)
        await asyncio.sleep(0.02)


def start_feed(sess, silent: bool = False) -> asyncio.Task:
    """持续送音频，模拟「手机一直在放」。

    真实场景里小爱播报时手机是不会停的——断流反而说明用户按了暂停，
    那是另一条判定（MIAIR_PAUSE_IDLE_SEC），所以这里必须一直喂。
    silent=True 模拟「用户按了暂停，AirPlay 送全静音」。
    """
    unit = bytes(8192) if silent else tone(8192 / 176400)

    async def loop() -> None:
        while True:
            await sess.feed_pcm(unit)
            await asyncio.sleep(0.02)

    return asyncio.create_task(loop())


async def stop_feed(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def wait_for(pred, timeout: float = 8.0, tick: float = 0.05):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(tick)
    return False


async def teardown(cfg, server, fake, sess):
    import shutil

    await sess.stop(tell_speaker=False)
    await fake.close()
    await server.stop()
    shutil.rmtree(cfg.data_dir, ignore_errors=True)


async def case_resume() -> bool:
    print("\n[1] 被打断 → 等它说完 → 从断点续上")
    cfg, server, fake, sess = await make_env("resume")
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    feeder = start_feed(sess)
    await asyncio.sleep(4.0)
    check("首段已下发", len(fake.plays) >= 1, f"{len(fake.plays)} 段")
    check("音箱在放", fake.playing)

    fake.interrupt()
    hit = await wait_for(lambda: sess.status()["interrupting"], timeout=5)
    check("识别出被打断", hit, f"status={sess.status()['state']}")
    st = sess.status()
    check("会话转为暂停", st["paused"], st["pause_reason"])
    check("原因写的是被小爱打断", "打断" in (st["pause_reason"] or ""), st["pause_reason"])
    check("计数 +1", st["interrupts"] == 1, str(st["interrupts"]))
    pos = st["position"]
    check("记下了断点位置", pos > 0, f"{pos}s")

    plays_before = len(fake.plays)
    await asyncio.sleep(0.2)
    check("等待期间没有硬推", len(fake.plays) == plays_before,
          f"{len(fake.plays)} vs {plays_before}")

    fake.calm()
    resumed = await wait_for(lambda: not sess.status()["paused"], timeout=8)
    check("自动恢复了播放", resumed, str(sess.status()))
    names = [u.rsplit("/", 1)[-1] for u in fake.plays[plays_before:]]
    print("  恢复后下发:", names)
    check("重推了续播段", any("resume-" in n for n in names), str(names))
    check("音箱重新在放", fake.playing)
    check("状态里不再标记 interrupting", not sess.status()["interrupting"])
    check("看护还在跑（可以再被打断）", sess._speaker_task is not None
          and not sess._speaker_task.done())

    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_retry() -> bool:
    print("\n[2] 第一次推不成（还在说话）→ 重试后成功")
    cfg, server, fake, sess = await make_env("retry")
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    feeder = start_feed(sess)
    await asyncio.sleep(4.0)
    fake.interrupt()
    await wait_for(lambda: sess.status()["interrupting"], timeout=5)
    plays_before = len(fake.plays)

    # 先说很久：前两次尝试都推不成
    await asyncio.sleep(2.0)
    tries = len(fake.plays) - plays_before
    check("等待期间尝试过推送", tries >= 1, f"{tries} 次")
    check("仍处于暂停（没被误判成已恢复）", sess.status()["paused"], sess.status()["state"])

    fake.calm()
    resumed = await wait_for(lambda: not sess.status()["paused"], timeout=10)
    check("说完了才续上", resumed, str(sess.status()))
    check("最终真的在放", fake.playing)

    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_giveup() -> bool:
    print("\n[3] 一直推不成 → 试到头就停手，保持暂停")
    cfg, server, fake, sess = await make_env("giveup", retries=2)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    feeder = start_feed(sess)
    await asyncio.sleep(4.0)
    fake.interrupt()
    await wait_for(lambda: sess.status()["interrupting"], timeout=5)
    plays_before = len(fake.plays)

    await asyncio.sleep(4.5)     # 2 次 × 0.6s 间隔，之后不再重试
    tries = len(fake.plays) - plays_before
    check("重试次数有上限", tries <= 4, f"{tries} 次")
    check("仍然保持暂停", sess.status()["paused"], sess.status()["state"])
    check("位置还留着（用户能手动继续）", sess.status()["position"] > 0,
          f"{sess.status()['position']}s")

    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_user_pause() -> bool:
    print("\n[4] 用户主动暂停时不触发自动续播")
    cfg, server, fake, sess = await make_env("userpause")
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    feeder = start_feed(sess)
    await asyncio.sleep(4.0)
    await sess.pause(reason="网页手动暂停")
    check("已暂停", sess.status()["paused"])
    # 用户暂停后 AirPlay 送的是静音：换成静音源再观察
    await stop_feed(feeder)
    feeder = start_feed(sess, silent=True)
    fake.interrupt()             # 暂停期间音箱本来就没在放，看护不该动手
    await asyncio.sleep(2.0)
    check("没有触发自动续播", sess.status()["interrupts"] == 0,
          str(sess.status()["interrupts"]))
    check("暂停原因还是用户那个", sess.status()["pause_reason"] == "网页手动暂停",
          sess.status()["pause_reason"])

    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_single_blip() -> bool:
    print("\n[5] 只读到一次「没在播」不误判")
    cfg, server, fake, sess = await make_env("blip", interrupt_confirm=3)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    feeder = start_feed(sess)
    await asyncio.sleep(4.0)

    # 闪一下：音箱报没在播一次，随后立刻又说在放
    orig = fake.status
    state = {"n": 0}

    async def flaky(device_id):
        st = await orig(device_id)
        state["n"] += 1
        if state["n"] == 3:          # 只看错这一次
            st = dict(st, playing=False, status=0)
        return st

    fake.status = flaky          # type: ignore[method-assign]
    await asyncio.sleep(2.0)
    check("没有因为一次抖动就挂起", sess.status()["interrupts"] == 0,
          str(sess.status()["interrupts"]))
    check("还在正常播放", not sess.status()["paused"])

    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def case_dlna_gate() -> bool:
    print("\n[6] DLNA 被打断：反压卡住拉流，不丢数据")
    cfg, server, fake, sess = await make_env("dlna", chunk_seconds=6, first_chunk_seconds=3)
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    sess.kind = "dlna"
    feeder = start_feed(sess)
    await asyncio.sleep(3.0)
    check("DLNA 会话已在推", len(fake.plays) >= 1, f"{len(fake.plays)}")

    fake.interrupt()
    hit = await wait_for(lambda: sess.status()["interrupting"], timeout=5)
    check("识别出被打断", hit)
    check("闸门已关闭（拉流会被挡住）", not sess._gate.is_set())

    # 再喂数据：应该卡住而不是丢弃，靠 asyncio 记一笔「有没有阻塞」
    blocked = {"v": False}

    async def feed_once():
        await sess.feed_pcm(tone(8192 / 176400))
        blocked["v"] = True

    task = asyncio.create_task(feed_once())
    await asyncio.sleep(0.5)
    check("数据没有被丢进编码器（调用方被挡住）", not blocked["v"])
    check("数据仍挂在等待里（没被消费）", not task.done())

    fake.calm()
    resumed = await wait_for(lambda: not sess.status()["paused"], timeout=8)
    check("恢复播放", resumed, str(sess.status()))
    check("闸门已放开", sess._gate.is_set())
    done = await wait_for(lambda: blocked["v"], timeout=3)
    check("被挡住的那一块数据接着写了进去", done)

    task.cancel()
    await stop_feed(feeder)
    await teardown(cfg, server, fake, sess)
    print("  小计:", "通过" if ok else "有失败项")
    return ok


async def main() -> int:
    results = [
        await case_resume(),
        await case_retry(),
        await case_giveup(),
        await case_user_pause(),
        await case_single_blip(),
        await case_dlna_gate(),
    ]
    allok = all(results)
    print("\n结果:", "全部通过" if allok else "有失败项")
    return 0 if allok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
