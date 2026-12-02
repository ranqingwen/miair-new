"""不依赖 ffmpeg 与真机的管线自测：文件服务器 + 帧切分 + 推送调度。

    python tests/test_pipeline.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from app.core.encoder import Mp3Framer
from app.core.fileserver import FileStreamServer
from app.core.pusher import ChainPusher


def make_frames(count: int) -> bytes:
    """构造 count 个合法的 MPEG1 Layer3 128k/44.1k 帧（每帧 417 字节）。"""
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    return b"".join(header + b"\x00" * 413 for _ in range(count))


class FakeSpeaker:
    """冒充小米音箱：收到推流指令就去 GET 那个 URL。"""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.played: list[str] = []
        self.payloads: list[int] = []

    async def play(self, device_id: str, url: str, api: str = "music", audio_id=None) -> str:
        self.played.append(url)
        asyncio.create_task(self._fetch(url))
        return "1"

    async def _fetch(self, url: str) -> None:
        try:
            async with self.session.get(url) as resp:
                body = await resp.read()
                self.payloads.append(len(body))
                self.last_status = resp.status
                self.last_headers = dict(resp.headers)
        except Exception as exc:
            print("  拉流失败:", exc)


async def main() -> int:
    ok = True

    print("[1] MP3 帧切分")
    data = make_frames(100)
    framer = Mp3Framer()
    frames = framer.feed(data)
    good = len(frames) == 100 and all(len(f) == 417 for f in frames)
    print(f"    切出 {len(frames)} 帧，帧长 {framer.frame_bytes}，采样率 {framer.sample_rate}")
    ok &= good
    # 半包 + 脏字节
    f2 = Mp3Framer()
    got = f2.feed(b"\x00junk" + data[:5000])
    rest = f2.feed(data[5000:])
    print(f"    脏字节后共 {len(got) + len(rest)} 帧")
    ok &= len(got) + len(rest) == 100

    server = FileStreamServer("127.0.0.1", 8093)
    await server.start()
    token = server.new_token()
    tmpdir = Path("tests/.tmp")
    tmpdir.mkdir(parents=True, exist_ok=True)

    async with aiohttp.ClientSession() as session:
        print("[2] 文件服务器 HEAD / Range / 404")
        seg_path = tmpdir / "00000.mp3"
        seg_path.write_bytes(make_frames(50))
        server.register(token, "00000.mp3", seg_path, 1.3)
        base = "http://127.0.0.1:8093"
        async with session.head(f"{base}/s/{token}/00000.mp3") as resp:
            size = int(resp.headers["Content-Length"])
            print(f"    HEAD {resp.status} length={size} ranges={resp.headers.get('Accept-Ranges')}")
            ok &= resp.status == 200 and size == 50 * 417
        async with session.get(f"{base}/s/{token}/00000.mp3",
                               headers={"Range": "bytes=417-833"}) as resp:
            body = await resp.read()
            print(f"    RANGE {resp.status} {resp.headers.get('Content-Range')} got={len(body)}")
            ok &= resp.status == 206 and len(body) == 417
        async with session.get(f"{base}/s/{token}/nope.mp3") as resp:
            print(f"    缺失段 -> {resp.status}")
            ok &= resp.status == 404

        print("[3] 推送调度（两段连续）")
        speaker = FakeSpeaker(session)
        pusher = ChainPusher(speaker, "dev1", "music", server, token, base)
        pusher.start()
        p1 = tmpdir / "00001.mp3"
        p2 = tmpdir / "00002.mp3"
        p1.write_bytes(make_frames(50))
        p2.write_bytes(make_frames(50))
        server.register(token, "00001.mp3", p1, 1.2)
        server.register(token, "00002.mp3", p2, 1.2)
        pusher.enqueue("00001.mp3", p1, 1.2)
        pusher.enqueue("00002.mp3", p2, 1.2)
        await asyncio.sleep(3.0)
        await pusher.stop()
        print(f"    下发 {len(speaker.played)} 次，实收 {len(speaker.payloads)} 段，"
              f"缺失 {pusher.segments_missed}")
        ok &= len(speaker.played) == 2 and len(speaker.payloads) == 2
        ok &= pusher.segments_missed == 0
        ok &= all(n == 50 * 417 for n in speaker.payloads)

    await server.stop()
    print("\n结果:", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
