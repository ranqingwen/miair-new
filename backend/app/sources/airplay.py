"""AirPlay 接收：用 shairport-sync 收流，PCM 从 stdout 进本项目的输出层。

为什么不自研 RAOP：FairPlay、ALAC、RTP 抖动缓冲、校时这几块是长期的坑，
shairport-sync 已经稳定跑了很多年。我们只做它后面那段「PCM -> 段文件 -> 小米音箱」。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger("miair.airplay")


class AirPlayReceiver:
    def __init__(self, cfg, sessions, xiaomi, speaker: dict, port: int) -> None:
        self.cfg = cfg
        self.sessions = sessions
        self.xiaomi = xiaomi
        self.speaker = speaker
        self.port = port
        self.proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._session = None
        self._closing = False
        self._restarts = 0
        self.error = ""

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def _binary(self) -> str:
        path = shutil.which(self.cfg.shairport_bin)
        if not path:
            raise RuntimeError(
                f"找不到 {self.cfg.shairport_bin}，Docker 镜像内已预装；本机调试需自行安装"
            )
        return path

    _backend_ok: bool | None = None

    async def _verify_backend(self, binary: str) -> None:
        """stdout 后端是可选编译项，先确认二进制里真有它，否则提前给出明确提示。"""
        if AirPlayReceiver._backend_ok is not None:
            if not AirPlayReceiver._backend_ok:
                raise RuntimeError(self._backend_hint())
            return
        proc = await asyncio.create_subprocess_exec(
            binary, "-h",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        text = out.decode("utf-8", "ignore").lower()
        AirPlayReceiver._backend_ok = "stdout" in text
        if not AirPlayReceiver._backend_ok:
            raise RuntimeError(self._backend_hint())

    @staticmethod
    def _backend_hint() -> str:
        return ("当前 shairport-sync 未编译 stdout 后端，AirPlay 不可用。"
                "用 BUILD_SHAIRPORT=1 重建镜像：docker compose build --build-arg BUILD_SHAIRPORT=1")

    async def start(self) -> None:
        binary = self._binary()
        await self._verify_backend(binary)
        self._closing = False
        await self._spawn(binary)

    async def _spawn(self, binary: str | None = None) -> None:
        binary = binary or self._binary()
        args = self._args(binary)

        log.info("启动 AirPlay 接收器: %s", " ".join(args))
        self.proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
        )
        self._task = asyncio.create_task(self._pump())
        asyncio.create_task(self._drain_stderr())

    def _args(self, binary: str | None = None) -> list[str]:
        args = [
            binary or self._binary(), "-o", "stdout",
            "-a", self.speaker["name"],
            "--port", str(self.port),
        ]
        extra = (Path(self.cfg.data_dir) / "shairport.args")
        if extra.exists():
            args.extend(x for x in extra.read_text(encoding="utf-8").split() if x)
        return args

    def model(self) -> str:
        """AirPlay 广播里报的型号，控制点（Music Assistant 等）显示成「厂商 / 型号」。

        shairport-sync 把 am= 和 /info 的 model 都取自编译进二进制的 config.model
        （默认 "ShairportSync"），上游没给配置项，所以镜像构建时打了一行补丁让它读
        环境变量；没打上补丁的镜像会忽略这个变量，只是继续显示默认值。
        """
        hw = str(self.speaker.get("hardware") or "").strip()
        return f"Xiaomi {hw}" if hw else "Xiaomi Speaker"

    def _env(self) -> dict[str, str]:
        return {**os.environ, "SHAIRPORT_MODEL": self.model()}

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "ignore").strip()
            if text:
                log.debug("[shairport] %s", text)

    async def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                data = await self.proc.stdout.read(8192)
                if not data:
                    break
                if self._session is None or self._session.closed:
                    self._session = await self.sessions.take(self.xiaomi, self.speaker, "pcm")
                    await self._session.start_pcm(44100, 2, kind="pcm")
                    log.info("AirPlay 开始接收: %s", self.speaker["name"])
                await self._session.feed_pcm(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)
            log.warning("AirPlay 接收异常: %s", exc)
        finally:
            await self._finish_session()
            if not self._closing:
                asyncio.create_task(self._restart_later())

    async def _restart_later(self) -> None:
        """stdout 管道结束通常意味着 shairport 退出或换了个连接。

        stdout 后端不是为长驻设计的，管道一断下一次投屏就没人接了，
        所以这里自己把进程拉起来（退避到 10 秒，避免疯狂重启）。
        """
        if self._closing:
            return
        self._restarts += 1
        delay = min(10.0, 1.0 * self._restarts)
        log.warning("shairport-sync 输出已结束，%.0fs 后重启接收器（第 %d 次）",
                    delay, self._restarts)
        await asyncio.sleep(delay)
        if self._closing:
            return
        try:
            await self._spawn()
            log.info("AirPlay 接收器已重启: %s", self.speaker["name"])
        except Exception as exc:
            self.error = f"重启失败: {exc}"
            log.error("AirPlay 接收器重启失败: %s", exc)

    async def _finish_session(self) -> None:
        if self._session is not None:
            try:
                await self._session.stop(tell_speaker=True)
            except Exception:
                pass
            self._session = None
            log.info("AirPlay 会话结束: %s", self.speaker["name"])

    async def stop(self) -> None:
        self._closing = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
        await self._finish_session()

    def status(self) -> dict:
        return {
            "speaker_id": self.speaker["id"],
            "name": self.speaker["name"],
            "port": self.port,
            "running": self.running,
            "playing": self._session is not None,
            "restarts": self._restarts,
            "error": self.error,
        }


class AirPlayManager:
    def __init__(self, cfg, sessions, xiaomi) -> None:
        self.cfg = cfg
        self.sessions = sessions
        self.xiaomi = xiaomi
        self._receivers: dict[str, AirPlayReceiver] = {}
        self._next_port = 7100

    def _alloc_port(self) -> int:
        used = {r.port for r in self._receivers.values()}
        while self._next_port in used:
            self._next_port += 1
        return self._next_port

    async def enable(self, speaker: dict) -> dict:
        rec = self._receivers.get(speaker["id"])
        if rec and rec.running:
            return rec.status()
        rec = AirPlayReceiver(self.cfg, self.sessions, self.xiaomi, speaker, self._alloc_port())
        await rec.start()
        self._receivers[speaker["id"]] = rec
        return rec.status()

    async def disable(self, speaker_id: str) -> None:
        rec = self._receivers.pop(speaker_id, None)
        if rec:
            await rec.stop()

    def status_list(self) -> list[dict]:
        return [r.status() for r in self._receivers.values()]

    def get(self, speaker_id: str) -> AirPlayReceiver | None:
        return self._receivers.get(speaker_id)

    async def close_all(self) -> None:
        for sid in list(self._receivers):
            await self.disable(sid)
