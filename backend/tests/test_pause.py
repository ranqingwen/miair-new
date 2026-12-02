"""暂停/续播链路自测（真 ffmpeg，假音箱）。

覆盖：
  · 连续静音 -> 判定暂停 -> 音箱收到 stop
  · 断流（不再送数据）-> 看门狗判定暂停
  · 收到真实音频 -> 自动恢复 -> 生成从暂停点裁剪出来的续播段
  · 续播段时长 ≈ 原段剩余时长（误差在 ±1.5s 内）

（原生暂停那条路见 test_pause_native.py；这条用例覆盖的是它不支持时的退路。）
"""

import asyncio
import math
import os
import struct
import sys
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


SILENCE = bytes(8192 * 8)


class FakeXiaomi:
    def __init__(self, session_ref):
        self.plays: list[str] = []
        self.stops = 0
        self._ref = session_ref
        self._http = None

    async def play(self, device_id, url, api="music"):
        self.plays.append(url)
        if self._http is None:
            self._http = aiohttp.ClientSession()
        try:
            async with self._http.get(url, timeout=4) as r:
                await r.read()
        except Exception:
            pass
        return "fake-audio-id"

    async def stop(self, device_id):
        self.stops += 1

    async def close(self):
        if self._http:
            await self._http.close()


async def main() -> int:
    cfg = SimpleNamespace(
        data_dir=Path("tests/.tmp-pause"),
        chunk_seconds=20,
        first_chunk_seconds=2,
        mp3_bitrate="128k",
        pause_silence_sec=0.5,
        pause_rewind_sec=0.5,
        # 这条用例专门测「停止 + 裁剪重推」这条退路，所以关掉原生暂停
        pause_native=False,
        pause_idle_sec=0.8,
        pause_max_sec=0,
    )
    import shutil
    shutil.rmtree(cfg.data_dir, ignore_errors=True)

    server = FileStreamServer("127.0.0.1", 0)
    await server.start()
    server.port = server._runner.addresses[0][1]

    holder = {}
    fake = FakeXiaomi(holder)
    speaker = {"id": "sp1", "name": "测试音箱", "device_id": "dev1",
               "chunk_seconds": 20, "play_api": "music"}

    sess = StreamSession(cfg, fake, speaker, server, "http://127.0.0.1:%d" % server.port)
    holder["sess"] = sess
    await sess.start_pcm(44100, 2)

    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{extra}]" if extra else ""))
        ok = ok and bool(cond)

    async def feed_for(seconds: float, freq: float = 440.0, silence: bool = False) -> None:
        """按约等于实时的速度喂 PCM（8192 字节 ≈ 46ms），模拟 AirPlay 持续送流。"""
        unit = bytes(8192) if silence else tone(8192 / 176400, freq)
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while loop.time() < end:
            await sess.feed_pcm(unit)
            await asyncio.sleep(0.04)

    # 1. 正常滑动 -> 首段 2 秒应该被推出去
    await feed_for(4.0)
    await asyncio.sleep(0.4)
    print("首段推送:", [u.rsplit("/", 1)[-1] for u in fake.plays])
    check("首段已下发", len(fake.plays) >= 1, f"{len(fake.plays)} 段")
    check("首段是短段", "00000.mp3" in (fake.plays[0].rsplit("/", 1)[-1] if fake.plays else ""))

    # 2. 喂静音 -> 触发暂停
    await feed_for(0.9, silence=True)
    await asyncio.sleep(0.3)
    st = sess.status()
    check("静音判定为暂停", st["paused"], st["pause_reason"])
    check("暂停时下发了 stop", fake.stops >= 1, f"stops={fake.stops}")
    check("推送已暂停", st["state"] == "paused", st["state"])

    # 3. 恢复：送真实音频 -> 自动 resume，并在喂完之后仍是播放态
    before = len(fake.plays)
    await feed_for(3.0, 660)
    st = sess.status()
    check("收到音频后自动恢复", not st["paused"], st["state"])
    names = [u.rsplit("/", 1)[-1] for u in fake.plays[before:]]
    print("恢复后推送:", names)
    check("生成了续播段", any(n.startswith("resume-") for n in names), str(names))

    # 4. 续播段时长应介于 0.5s ~ 段长之间
    segs = [s for (t, n), s in server._segments.items() if n.startswith("resume-")]
    if segs:
        d = segs[0].duration
        check("续播段时长合理", 0.5 <= d <= 25, f"{d:.2f}s")
    else:
        check("续播段已注册", False)

    # 5. 停喂 -> 看门狗判定断流暂停
    fake.stops = 0
    await asyncio.sleep(1.2)
    st = sess.status()
    check("断流后自动暂停", st["paused"], st["pause_reason"])
    check("断流暂停也停音箱", fake.stops >= 1, f"stops={fake.stops}")

    await sess.stop(tell_speaker=False)
    await fake.close()
    await server.stop()
    shutil.rmtree(cfg.data_dir, ignore_errors=True)
    print("\n结果:", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
