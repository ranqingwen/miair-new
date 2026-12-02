"""PCM -> 定长 MP3 段。

不用 ffmpeg 的 segment muxer（它要等下一段开始才封上一段，白等一个段长），
而是自己按 MP3 帧边界切：常驻一个 ffmpeg，输出流在内存里按帧切块，
每凑满 N 帧就原子落盘（.part -> rename），字节数与时长都是精确已知的。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("miair.encoder")

FFMPEG = os.getenv("MIAIR_FFMPEG", "ffmpeg")
FFPROBE = os.getenv("MIAIR_FFPROBE", "ffprobe")

_BITRATES = {
    (1, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (1, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (2, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_SAMPLE_RATES = {1: [44100, 48000, 32000, 0], 2: [22050, 24000, 16000, 0],
                 0: [11025, 12000, 8000, 0]}


class Mp3Framer:
    """把任意字节流切成完整的 MP3 帧。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.sample_rate = 44100
        self.samples_per_frame = 1152
        self.frame_bytes = 417

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        out: list[bytes] = []
        buf = self._buf
        while True:
            if len(buf) < 4:
                break
            idx = buf.find(b"\xff")
            while idx != -1 and (idx + 1 >= len(buf) or (buf[idx + 1] & 0xE0) != 0xE0):
                idx = buf.find(b"\xff", idx + 1)
            if idx == -1:
                buf.clear()
                break
            if idx:
                del buf[:idx]
            if len(buf) < 4:
                break
            info = self._parse(bytes(buf[:4]))
            if info is None:
                del buf[:1]
                continue
            size, spf, rate = info
            if len(buf) < size:
                break
            out.append(bytes(buf[:size]))
            self.frame_bytes, self.samples_per_frame, self.sample_rate = size, spf, rate
            del buf[:size]
        return out

    @staticmethod
    def _parse(h: bytes) -> tuple[int, int, int] | None:
        if h[0] != 0xFF or (h[1] & 0xE0) != 0xE0:
            return None
        ver_bits = (h[1] >> 3) & 0x03
        layer_bits = (h[1] >> 1) & 0x03
        if ver_bits == 1 or layer_bits == 0:
            return None
        version = {3: 1, 2: 2, 0: 0}[ver_bits]
        layer = {3: 1, 2: 2, 1: 3}[layer_bits]
        br_idx = (h[2] >> 4) & 0x0F
        sr_idx = (h[2] >> 2) & 0x03
        pad = (h[2] >> 1) & 0x01
        if br_idx in (0, 15):
            return None
        table = _BITRATES.get((1 if version == 1 else 2, layer))
        if not table:
            return None
        bitrate = table[br_idx] * 1000
        rate = _SAMPLE_RATES[version][sr_idx]
        if not rate:
            return None
        if layer == 1:
            size = (12 * bitrate // rate + pad) * 4
            spf = 384
        elif layer == 3 and version != 1:
            size = 72 * bitrate // rate + pad
            spf = 576
        else:
            size = 144 * bitrate // rate + pad
            spf = 1152
        return size, spf, rate


class ChunkWriter:
    """按帧数切段并原子发布。

    first_frames / 一次性短段：第一段（以及每次暂停恢复后的第一段）做短一点，
    否则音箱要等满一整段才拿到第一个文件，起播和续播都会白等十几秒。
    """

    def __init__(self, out_dir: Path, frames_per_chunk: int, on_ready: Callable[[str, Path, float], Awaitable[None]] | None = None,
                 first_frames: int = 0) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.frames_per_chunk = max(10, frames_per_chunk)
        self.first_frames = max(8, first_frames or 0)
        self.on_ready = on_ready
        self._frames: list[bytes] = []
        self._seq = 0
        self._generation = 0
        self._short_next = 0
        self._framers_rate = 44100
        self._spf = 1152

    def reset(self) -> None:
        self._frames.clear()
        self._seq = 0

    def bump_generation(self) -> int:
        """开启新一代段：文件名换前缀，旧的同名段不会被 ROM 当缓存复用。"""
        self._generation += 1
        self._seq = 0
        self._short_next = self.first_frames
        return self._generation

    def short_next(self) -> None:
        """让下一段用短段收尾（恢复播放时用，尽快出声）。"""
        self._short_next = self.first_frames or self.frames_per_chunk

    def next_name(self) -> str:
        prefix = f"g{self._generation}-" if self._generation else ""
        return f"{prefix}{self._seq:05d}.mp3"

    def pending_frames(self) -> int:
        return len(self._frames)

    def pending_seconds(self) -> float:
        return len(self._frames) * self._spf / max(1, self._framers_rate)

    def _target(self) -> int:
        if self._short_next:
            target, self._short_next = self._short_next, 0
            return target
        if self._seq == 0 and self.first_frames:
            return self.first_frames
        return self.frames_per_chunk

    async def push(self, frames: list[bytes], rate: int, spf: int) -> None:
        self._framers_rate, self._spf = rate, spf
        for fr in frames:
            self._frames.append(fr)
            if len(self._frames) >= self._target():
                await self._flush()

    async def flush(self) -> None:
        """把缓冲里的帧封成一段；不足 8 帧就当尾部碎片丢掉。"""
        if len(self._frames) >= 8:
            await self._flush()

    async def flush_tail(self, min_frames: int = 2) -> tuple[str, Path, float] | None:
        """暂停/收尾专用：哪怕只有几帧也封段，避免丢掉暂停点前的声音。"""
        if len(self._frames) < min_frames:
            self._frames.clear()
            return None
        return await self._flush()

    async def _flush(self) -> tuple[str, Path, float] | None:
        if not self._frames:
            return None
        frames, self._frames = self._frames, []
        name = self.next_name()
        final = self.out_dir / name
        part = self.out_dir / f".{name}.part"
        with open(part, "wb") as fh:
            for fr in frames:
                fh.write(fr)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, final)
        duration = len(frames) * self._spf / self._framers_rate
        self._seq += 1
        if self.on_ready:
            await self.on_ready(name, final, duration)
        return name, final, duration


def split_frames(data: bytes) -> tuple[list[bytes], int, int]:
    """把一个完整 mp3 切成帧列表，返回 (帧, 每帧采样数, 采样率)。"""
    framer = Mp3Framer()
    frames = framer.feed(data)
    return frames, framer.samples_per_frame, framer.sample_rate


async def write_frames(path: Path, frames: list[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.part")
    with open(part, "wb") as fh:
        for fr in frames:
            fh.write(fr)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(part, path)


class PcmEncoder:
    """常驻 ffmpeg：stdin 吃 s16le，stdout 出 mp3 帧流。"""

    def __init__(self, writer: ChunkWriter, sample_rate: int = 44100, channels: int = 2,
                 bitrate: str = "160k") -> None:
        self.writer = writer
        self.sample_rate = sample_rate
        self.channels = channels
        self.bitrate = bitrate
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._framer = Mp3Framer()
        self._stopping = False
        self.on_exit: Callable[[int], None] | None = None

    async def start(self) -> None:
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "s16le", "-ar", str(self.sample_rate), "-ac", str(self.channels), "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", self.bitrate,
            "-write_xing", "0", "-id3v2_version", "0",
            "-f", "mp3", "pipe:1",
        ]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader = asyncio.create_task(self._read_loop())
        log.info("编码器已启动 (pcm %sHz/%sch -> mp3 %s)", self.sample_rate, self.channels, self.bitrate)

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                data = await self.proc.stdout.read(65536)
                if not data:
                    break
                frames = self._framer.feed(data)
                if frames:
                    await self.writer.push(frames, self._framer.sample_rate, self._framer.samples_per_frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("编码读取异常: %s", exc)
        finally:
            await self.writer.flush()

    async def write(self, pcm: bytes) -> None:
        if not self.proc or not self.proc.stdin or self.proc.returncode is not None:
            return
        try:
            self.proc.stdin.write(pcm)
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            log.warning("编码器管道已断开")

    async def flush_tail(self) -> tuple[str, Path, float] | None:
        """把已经编码完但还没凑满一段的帧封段（暂停点前的声音靠它保住）。

        ffmpeg 收到暂停判定的这段时间（默认 2 秒）没有新输入，
        内部缓冲早已吐干净，所以这里直接问 writer 要剩余帧即可。
        """
        return await self.writer.flush_tail()

    async def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self.proc and self.proc.stdin:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self._reader:
            try:
                await asyncio.wait_for(self._reader, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._reader.cancel()
        if self.proc:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.proc.kill()
        log.info("编码器已停止")


async def transcode_to_mp3(src: str, dst: Path, bitrate: str = "160k") -> float:
    """把 URL / 本地文件转成完整的 mp3，返回时长（秒）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_suffix(".part.mp3")
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-i", src,
        "-vn", "-c:a", "libmp3lame", "-b:a", bitrate,
        "-id3v2_version", "0", "-f", "mp3", str(part),
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"转码失败: {err.decode('utf-8', 'ignore')[-300:]}")
    os.replace(part, dst)
    return await probe_duration(dst)


def _binary(name: str) -> str | None:
    if os.path.isabs(name) and Path(name).exists():
        return name
    return shutil.which(name)


async def probe_duration(path, timeout: float = 10.0) -> float:
    """探测时长。支持本地路径与 URL；网络流探不出来就返回 0，不要卡住调用方。

    优先 ffprobe；精简镜像里可能只有 ffmpeg，那就退回解析 `ffmpeg -i` 的 stderr。
    """
    probe = _binary(FFPROBE)
    if probe:
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                probe, "-v", "error", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            value = float((out or b"0").decode().strip() or 0)
            if value > 0:
                return value
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            return 0.0
        except Exception:
            pass

    ffmpeg = _binary(FFMPEG)
    if not ffmpeg:
        return 0.0
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-nostdin", "-i", str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        m = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err or b"")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
    except Exception:
        pass
    return 0.0
