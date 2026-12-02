"""DLNA 端到端自测：真 ffmpeg、真文件服务器、假音箱。

链路：本地音频 -> ffmpeg 拉流 -> 编码器切段 -> 段文件服务器
      -> 假音箱按下发 URL 真去 GET（这一步才让推送调度认定成功）

需要一个可用的 ffmpeg；没有时：
    MIAIR_FFMPEG=$(python -c "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())") \
    MIAIR_FFPROBE=$MIAIR_FFMPEG python tests/test_dlna_e2e.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.fileserver import FileStreamServer  # noqa: E402
from app.core.session import SessionManager  # noqa: E402
from app.sources.dlna.renderer import PAUSED, PLAYING, STOPPED, DlnaRenderer  # noqa: E402

FFMPEG = os.getenv("MIAIR_FFMPEG", "ffmpeg")
PORT = 18099
PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))


class FakeXiaomi:
    """只回执不发声的音箱：pause/stop 后状态就不再是 playing。"""

    def __init__(self) -> None:
        self.playing = False
        self.urls: list[str] = []
        self.pauses = 0
        self.stops = 0
        self.volume = 30

    async def play(self, device_id: str, url: str, api: str = "music") -> str:
        self.urls.append(url)
        self.playing = True
        return "1" + "0" * 18

    async def pause(self, device_id: str) -> None:
        self.pauses += 1
        self.playing = False

    async def resume(self, device_id: str) -> None:
        self.playing = True

    async def stop(self, device_id: str) -> None:
        self.stops += 1
        self.playing = False

    async def status(self, device_id: str) -> dict:
        return {"playing": self.playing, "paused": not self.playing,
                "position": None, "duration": 0, "volume": self.volume, "idle": False}

    async def set_volume(self, device_id: str, volume: int) -> None:
        self.volume = volume

    async def get_volume(self, device_id: str) -> int:
        return self.volume


class FakeManager:
    base_url = f"http://127.0.0.1:{PORT}"

    def __init__(self) -> None:
        self.notes: list[tuple[str, str]] = []

    def notify(self, sid: str, service: str) -> None:
        self.notes.append((sid, service))


def make_silence_mp3(path: Path, seconds: float = 8.0) -> None:
    """用 ffmpeg 生成一段带正弦音的 mp3（比纯静音更容易看出有没有声音）。"""
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}:sample_rate=44100",
           "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", str(path)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


class Speaker:
    """模拟音箱：收到下发就真的去 GET 那个 URL。"""

    def __init__(self, xiaomi: FakeXiaomi, session: aiohttp.ClientSession) -> None:
        self.xiaomi = xiaomi
        self.http = session
        self.fetched: set[str] = set()

    async def tick(self) -> None:
        for url in self.xiaomi.urls:
            if url in self.fetched:
                continue
            self.fetched.add(url)
            try:
                async with self.http.get(url) as resp:
                    await resp.read()
            except Exception as exc:
                print("    拉流失败:", exc)


async def wait_for(fn, timeout: float = 20.0, step: float = 0.2) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if fn():
            return True
        await asyncio.sleep(step)
    return False


async def main() -> int:
    if not shutil.which(FFMPEG) and not os.path.isabs(FFMPEG):
        print("找不到 ffmpeg，跳过 e2e（见文件头注释）")
        return 0

    work = Path(tempfile.mkdtemp(prefix="miair-dlna-e2e-"))
    media = work / "song.mp3"
    make_silence_mp3(media, 30.0)

    cfg = SimpleNamespace(
        data_dir=work, chunk_seconds=4, first_chunk_seconds=3,
        mp3_bitrate="128k", max_storage_mb=64,
        pause_silence_sec=2.0, pause_idle_sec=0.8, pause_native=True,
        pause_rewind_sec=1.0, pause_max_sec=1800,
        dlna_name_suffix="", dlna_port=8200, dlna_ssdp_port=1900,
    )
    server = FileStreamServer("127.0.0.1", PORT)
    await server.start()
    sessions = SessionManager(cfg, server, FakeManager.base_url)
    xiaomi = FakeXiaomi()
    speaker = {"id": "sp-e2e", "name": "测试音箱", "device_id": "dev-1",
               "play_api": "music", "chunk_seconds": 4}
    ren = DlnaRenderer(cfg, xiaomi, sessions, speaker, FakeManager())

    try:
        async with aiohttp.ClientSession() as http:
            spk = Speaker(xiaomi, http)
            print("[1] SetAVTransportURI + Play")
            await ren.set_uri(str(media))
            await asyncio.sleep(0.3)
            check("探到时长约 30s", 28.0 < ren.duration < 32.0, f"{ren.duration:.1f}s")
            await ren.play()
            check("状态是 PLAYING", ren.state == PLAYING)

            async def pushed() -> bool:
                await spk.tick()
                sess = ren.session
                return bool(sess and sess.pusher and sess.pusher.segments_pushed >= 1)

            deadline = asyncio.get_running_loop().time() + 25
            while asyncio.get_running_loop().time() < deadline:
                await spk.tick()
                sess = ren.session
                if sess and sess.pusher and sess.pusher.segments_pushed >= 1:
                    break
                await asyncio.sleep(0.2)
            sess = ren.session
            pushed_n = sess.pusher.segments_pushed if sess and sess.pusher else 0
            check("音箱真的拉到了段", pushed_n >= 1, f"{pushed_n} 段")
            # 段刚下发那一刻进度还在 0 附近，等一两秒再看时钟有没有走
            for _ in range(20):
                if ren.position > 1.0:
                    break
                await asyncio.sleep(0.2)
            check("播放在推进", ren.position > 1.0, f"{ren.position:.1f}s")
            check("段是合法 mp3", _first_segment_ok(sess), )

            print("[2] Pause / Play（原生暂停优先）")
            await ren.pause()
            check("状态是 PAUSED", ren.state == PAUSED)
            check("给音箱发了 pause", xiaomi.pauses >= 1, f"{xiaomi.pauses} 次")
            check("暂停后会话还在", ren.session is not None and not ren.session.closed)
            pos_before = ren.position
            await asyncio.sleep(0.6)
            check("暂停后进度不再走", abs(ren.position - pos_before) < 0.6,
                  f"{pos_before:.1f} -> {ren.position:.1f}")

            await ren.play()
            check("恢复后是 PLAYING", ren.state == PLAYING)
            check("恢复后从暂停处继续", ren.position >= pos_before - 1.0,
                  f"{pos_before:.1f} -> {ren.position:.1f}")

            print("[3] Seek")
            await ren.seek("REL_TIME", "00:00:05")
            check("Seek 后进度跳到 5s", ren.position >= 4.5, f"{ren.position:.1f}s")
            check("Seek 后仍在播", ren.state == PLAYING)

            print("[4] Stop")
            await ren.stop()
            check("状态是 STOPPED", ren.state == STOPPED)
            check("给音箱发了 stop", xiaomi.stops >= 1)
            check("会话已关闭", ren.session is None)
            check("推了状态事件", any(s == "avt" for _, s in ren.manager.notes))
    finally:
        try:
            await ren.close()
        except Exception:
            pass
        await sessions.close_all()
        await server.stop()
        shutil.rmtree(work, ignore_errors=True)

    print(f"\n{'=' * 46}")
    if FAIL:
        print(f"失败 {len(FAIL)} 项：")
        for name in FAIL:
            print("  -", name)
        return 1
    print(f"全部通过（{len(PASS)} 项）")
    return 0


def _first_segment_ok(sess) -> bool:
    """段文件必须是完整 mp3 帧：首字节 0xFF，长度大于一帧。"""
    if not sess or not sess.pusher or not sess.pusher.current:
        return False
    path = Path(sess.pusher.current.path)
    if not path.exists():
        return False
    data = path.read_bytes()[:4]
    if len(data) < 4 or data[0] != 0xFF or (data[1] & 0xE0) != 0xE0:
        return False
    size = path.stat().st_size
    # 2 秒 128kbps 约 32KB；只要不是空文件或半截文件
    return size > 8000


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
