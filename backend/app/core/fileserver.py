"""段文件服务器：给音箱的就是一个普通 HTTP 文件。

三条硬性要求（也是 miair 那边踩的坑）：
  · 一定有精确的 Content-Length，绝不 chunked
  · 支持 HEAD 快速返回、支持 Range
  · 路径里没有 query，只有 /s/<token>/<seq>.mp3
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

log = logging.getLogger("miair.files")


@dataclass
class Segment:
    name: str
    path: Path
    size: int
    duration: float
    created_at: float = field(default_factory=time.time)
    hits: list[dict] = field(default_factory=list)

    @property
    def last_hit_at(self) -> float | None:
        return self.hits[-1]["at"] if self.hits else None


class FileStreamServer:
    def __init__(self, host: str = "0.0.0.0", port: int = 8091) -> None:
        self.host = host
        self.port = port
        self._segments: dict[tuple[str, str], Segment] = {}
        self._runner: web.AppRunner | None = None
        self._on_hit = None

    # ------------------------------------------------ 生命周期
    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
        app.router.add_route("GET", "/s/{token}/{name}", self._handle)
        app.router.add_route("HEAD", "/s/{token}/{name}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        log.info("段文件服务器已在 %s:%s 启动", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------ 段管理
    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(16).replace("_", "").replace("-", "")[:24]

    def register(self, token: str, name: str, path: Path, duration: float) -> Segment:
        seg = Segment(name=name, path=path, size=path.stat().st_size, duration=duration)
        self._segments[(token, name)] = seg
        return seg

    def get(self, token: str, name: str) -> Segment | None:
        return self._segments.get((token, name))

    def drop_token(self, token: str) -> None:
        for key in [k for k in self._segments if k[0] == token]:
            self._segments.pop(key, None)

    def hits_since(self, token: str, name: str, ts: float) -> int:
        seg = self._segments.get((token, name))
        if not seg:
            return 0
        return sum(1 for h in seg.hits if h["at"] >= ts)

    def url(self, base: str, token: str, name: str) -> str:
        return f"{base}/s/{token}/{name}"

    # ------------------------------------------------ 请求处理
    async def _handle(self, request: web.Request) -> web.StreamResponse:
        token, name = request.match_info["token"], request.match_info["name"]
        if not name.endswith(".mp3") or "/" in name or ".." in name:
            raise web.HTTPNotFound()
        seg = self._segments.get((token, name))
        if seg is None or not seg.path.exists():
            log.warning("请求了不存在的段: %s/%s", token, name)
            raise web.HTTPNotFound()

        size = seg.path.stat().st_size
        seg.hits.append({"at": time.time(), "method": request.method,
                         "range": request.headers.get("Range", ""),
                         "peer": request.remote or ""})

        start, end, status = 0, size - 1, 200
        rng = request.headers.get("Range", "")
        if rng.startswith("bytes="):
            part = rng[6:].split(",")[0]
            left, _, right = part.partition("-")
            if left.strip().isdigit():
                start = int(left)
            if right.strip().isdigit():
                end = min(int(right), size - 1)
            if start or right.strip():
                status = 206
        if start >= size:
            raise web.HTTPRequestRangeNotSatisfiable()

        length = max(0, end - start + 1)
        headers = {
            "Content-Type": "audio/mpeg",
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        if request.method == "HEAD":
            return web.Response(status=status, headers=headers)

        resp = web.StreamResponse(status=status, headers=headers)
        await resp.prepare(request)
        sent, chunk = 0, 64 * 1024
        try:
            with open(seg.path, "rb") as fh:
                fh.seek(start)
                while sent < length:
                    data = fh.read(min(chunk, length - sent))
                    if not data:
                        break
                    await resp.write(data)
                    sent += len(data)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp
