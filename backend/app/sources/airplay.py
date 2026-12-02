"""AirPlay 接收：用 shairport-sync 收流，PCM 从 stdout 进本项目的输出层。

为什么不自研 RAOP：FairPlay、ALAC、RTP 抖动缓冲、校时这几块是长期的坑，
shairport-sync 已经稳定跑了很多年。我们只做它后面那段「PCM -> 段文件 -> 小米音箱」。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("miair.airplay")

# shairport-sync 出错时把话说在 stderr 上，但平时都是 debug 级，容器日志里看不到。
# 这里认几个关键字，命中就提到 warning —— 起不来时不用再猜。
_BAD_WORDS = ("error", "fail", "fatal", "cannot", "could not", "unable", "invalid",
              "not found", "already in use", "denied", "refused", "no such")


def _looks_bad(line: str) -> bool:
    low = line.lower()
    return any(w in low for w in _BAD_WORDS)


def _explain(lines: list[str]) -> str:
    """把 shairport 的报错翻成「该去改什么」，认不出来就返回空串。"""
    text = " ".join(lines).lower()
    if ("address already in use" in text or "already in use" in text
            or "could not bind" in text or "failed to bind" in text):
        return ("端口被别的进程占着：多半还有另一份 miair-new 在跑（docker ps -a 看有没有两个容器，"
                "旧目录起的那个也要停）")
    if "avahi" in text or "dbus" in text or "mdns" in text:
        return ("mDNS 没起来：容器里的 dbus / avahi 没跑（MIAIR_MDNS=1），"
                "或者宿主已经有 avahi 占用 5353（这时用 BUILD_SHAIRPORT=1 重建，内置 mDNS 兜底）")
    if ("invalid" in text or "unknown" in text or "not available" in text) and "output" in text:
        return "这个 shairport-sync 没编译 stdout 后端：用 BUILD_SHAIRPORT=1 重建镜像"
    if "permission" in text:
        return "权限不足：host 网络下 7100 起的端口需要容器以 root 运行（默认就是）"
    return ""


class AirPlayReceiver:
    def __init__(self, cfg, sessions, xiaomi, speaker: dict, port: int) -> None:
        self.cfg = cfg
        self.sessions = sessions
        self.xiaomi = xiaomi
        self.speaker = speaker
        self.port = port
        self.proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._restart_task: asyncio.Task | None = None
        self._stderr: deque[str] = deque(maxlen=6)
        self._spawned_at = 0.0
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
        text = out.decode("utf-8", "ignore")
        AirPlayReceiver._backend_ok = "stdout" in text.lower()
        if not AirPlayReceiver._backend_ok:
            # 二进制本身跑不起来（缺库、架构不对）时 -h 也是一片空白，
            # 这种别报成「缺 stdout 后端」，否则会往完全错的方向查。
            if not text.strip() or (proc.returncode not in (0, 1) and "usage" not in text.lower()):
                first = (text.strip().splitlines() or ["没有任何输出"])[0]
                raise RuntimeError(
                    f"shairport-sync 无法运行（退出码 {proc.returncode}）：{first}"
                )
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
        self._stderr.clear()
        self.proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
        )
        self._spawned_at = time.monotonic()
        self._task = asyncio.create_task(self._pump(self.proc))
        asyncio.create_task(self._drain_stderr(self.proc))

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

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """把 stderr 收进环形缓冲，顺手把报错提到 warning。

        以前这里全是 debug 级，容器日志里只剩一行「输出已结束」，
        avahi 没起来、端口被占、缺 stdout 后端看起来一模一样。现在原因会直接打出来。
        """
        if not proc.stderr:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "ignore").strip()
            if not text:
                continue
            self._stderr.append(text)
            if _looks_bad(text):
                log.warning("[shairport] %s", text)
            else:
                log.debug("[shairport] %s", text)

    def _note_exit(self, proc: asyncio.subprocess.Process) -> None:
        """进程退出时把「活了多久 + 最后几句话 + 该去改什么」写进日志和状态。"""
        rc = proc.returncode
        lived = max(0.0, time.monotonic() - self._spawned_at) if self._spawned_at else 0.0
        if lived >= 60:
            # 稳定跑过一分钟，说明配置没问题（比如一次投屏结束后退出），退避计数归零
            self._restarts = 0
            return
        lines = list(self._stderr)
        tail = lines[-1] if lines else ""
        self.error = (f"shairport-sync 启动后 {lived:.1f}s 就退出（退出码 {rc}）"
                      + (f"：{tail}" if tail else "，没有任何输出"))
        log.warning("shairport-sync 启动后 %.1fs 就退出（退出码 %s）", lived, rc)
        if lines:
            log.warning("shairport-sync 最后的输出：%s", " | ".join(lines[-3:]))
        tip = _explain(lines)
        if tip:
            log.warning("可能的原因：%s", tip)
            self.error = f"{self.error}（{tip}）"

    async def _pump(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            while True:
                data = await proc.stdout.read(8192)
                if not data:
                    break
                if self._session is None or self._session.closed:
                    self._session = await self.sessions.take(self.xiaomi, self.speaker, "pcm")
                    await self._session.start_pcm(44100, 2, kind="pcm")
                    self._restarts = 0        # 真的接到流了，之前的失败不算数
                    self.error = ""
                    log.info("AirPlay 开始接收: %s", self.speaker["name"])
                await self._session.feed_pcm(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)
            log.warning("AirPlay 接收异常: %s", exc)
        finally:
            # 先等进程真正退完，否则 returncode 还是 None，日志里会打出「退出码 None」
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except Exception:
                    pass
            await self._finish_session()
            if not self._closing:
                self._note_exit(proc)
                self._schedule_restart()

    def _backoff(self) -> float:
        """1s → 2s → 4s … 封顶 60s。以前封顶 10s，起不来时每分钟刷 6 行日志。"""
        return min(60.0, float(2 ** max(0, self._restarts - 1)))

    def _schedule_restart(self) -> None:
        """只留一条重启链：旧的 _pump 还在收尾时不要并发再拉一个进程。"""
        if self._restart_task and not self._restart_task.done():
            return
        self._restart_task = asyncio.create_task(self._restart_later())

    async def _restart_later(self) -> None:
        """stdout 管道结束通常意味着 shairport 退出或换了个连接。

        stdout 后端不是为长驻设计的，管道一断下一次投屏就没人接了，
        所以这里自己把进程拉起来（退避到 60 秒，避免疯狂重启）。
        """
        if self._closing:
            return
        self._restarts += 1
        delay = self._backoff()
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
            self._schedule_restart()      # 起不来（端口被占等）也要继续退避重试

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
        for task in (self._restart_task,):
            if task and not task.done():
                task.cancel()
        self._restart_task = None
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
        if rec:
            # 上一份进程已经退出了，但重启链可能还挂着；不掐掉会两个进程抢同一个端口
            await rec.stop()
            self._receivers.pop(speaker["id"], None)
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
