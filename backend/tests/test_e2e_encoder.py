"""端到端：PCM -> 帧切分 -> 段文件 -> 推送 -> 音箱拉走（用假音箱）。

需要 ffmpeg。找不到时可用 MIAIR_FFMPEG 指定，或 pip install imageio-ffmpeg：

    MIAIR_FFMPEG=$(python -c "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())") \
        python tests/test_e2e_encoder.py
"""

from __future__ import annotations

import asyncio
import math
import os
import struct
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from app.core.encoder import Mp3Framer
from app.core.fileserver import FileStreamServer
from app.core.session import StreamSession


def sine_pcm(seconds: float, rate: int = 44100, channels: int = 2) -> bytes:
    total = int(seconds * rate)
    buf = bytearray()
    for i in range(total):
        v = int(12000 * math.sin(2 * math.pi * 440 * i / rate))
        for _ in range(channels):
            buf += struct.pack("<h", v)
    return bytes(buf)


class FakeSpeaker:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.payloads: list[bytes] = []
        self.urls: list[str] = []

    async def play(self, device_id, url, api="music", audio_id=None):
        self.urls.append(url)
        asyncio.create_task(self._fetch(url))
        return "1"

    async def _fetch(self, url: str) -> None:
        async with self.session.get(url) as resp:
            self.payloads.append(await resp.read())

    async def stop(self, device_id: str) -> None:
        pass


async def main() -> int:
    server = FileStreamServer("127.0.0.1", 8094)
    await server.start()
    cfg = types.SimpleNamespace(
        data_dir=Path("tests/.tmp-e2e"),
        chunk_seconds=2,
        first_chunk_seconds=2,
        mp3_bitrate="128k",
        pause_silence_sec=0,
        pause_rewind_sec=0.5,
    )
    speaker = {"id": "sp1", "device_id": "dev1", "name": "测试音箱",
               "play_api": "music", "chunk_seconds": 2}

    async with aiohttp.ClientSession() as http:
        fake = FakeSpeaker(http)
        sess = StreamSession(cfg, fake, speaker, server, "http://127.0.0.1:8094")
        await sess.start_pcm(44100, 2)

        pcm = sine_pcm(6.0)
        step = 8192
        for i in range(0, len(pcm), step):
            await sess.feed_pcm(pcm[i:i + step])
        await asyncio.sleep(0.4)
        await sess.encoder.stop()
        await asyncio.sleep(2.5)

        print(f"下发 {len(fake.urls)} 次，实收 {len(fake.payloads)} 段，"
              f"缺失 {sess.pusher.segments_missed}")
        total_frames, bad = 0, 0
        for body in fake.payloads:
            framer = Mp3Framer()
            frames = framer.feed(body)
            total_frames += len(frames)
            # CBR 帧长会因 padding 位在 417/418 之间摆动，用「拼回去是否等长」判断
            if not frames or sum(len(f) for f in frames) != len(body):
                bad += 1
        audio_seconds = total_frames * 1152 / 44100
        print(f"收到音频 {audio_seconds:.2f}s（喂入 6.00s），非法段 {bad} 个")
        await sess.stop(tell_speaker=False)

    await server.stop()
    ok = len(fake.payloads) >= 2 and bad == 0 and 5.0 <= audio_seconds <= 6.6
    print("结果:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
