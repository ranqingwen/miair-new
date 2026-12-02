"""系统自检：部署后第一件事就看这里，能省掉一半排障时间。"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request

from ..logbuf import CAPACITY, tail
from .deps import require_user

router = APIRouter(prefix="/api/system", tags=["system"])


async def _probe(binary: str, args: list[str]) -> dict:
    # MIAIR_FFMPEG 可能是绝对路径（本地调试用 imageio 自带的二进制），shutil.which 认不出
    path = binary if os.path.isabs(binary) and Path(binary).exists() else shutil.which(binary)
    if not path:
        return {"found": False, "path": ""}
    try:
        proc = await asyncio.create_subprocess_exec(
            path, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        text = out.decode("utf-8", "ignore")
        return {"found": True, "path": path, "output": text.splitlines()[:1], "raw": text[:4000]}
    except Exception as exc:
        return {"found": True, "path": path, "error": str(exc)}


@router.get("")
async def system_info(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    ffmpeg = await _probe(os.getenv("MIAIR_FFMPEG", "ffmpeg"), ["-version"])
    sps = await _probe(rt.cfg.shairport_bin, ["-h"])
    has_stdout = "stdout" in (sps.get("raw") or "").lower()
    return {
        "version": request.app.version,
        "public_host": rt.public_host,
        "stream_base": rt.stream_base,
        "ports": {"web": rt.cfg.port, "stream": rt.cfg.stream_port},
        "ffmpeg": {"found": ffmpeg["found"], "path": ffmpeg.get("path", "")},
        "airplay": {
            "binary": sps.get("path", ""),
            "found": sps["found"],
            "stdout_backend": has_stdout,
            "hint": "" if has_stdout else (
                "未安装 shairport-sync" if not sps["found"]
                else "shairport-sync 缺少 stdout 后端，用 BUILD_SHAIRPORT=1 重建镜像"
            ),
            "running": len(rt.airplay.status_list()),
            "receivers": rt.airplay.status_list(),
        },
        "xiaomi": {"logged_in": rt.xiaomi.logged_in, "has_token": rt.xiaomi.token_path.exists()},
        "dlna": (rt.dlna.status() if rt.dlna else {
            "enabled": False, "devices": [], "error": "DLNA 已关闭（总开关）"}),
        "airplay_enabled": rt.cfg.airplay_enabled,
        "interrupt": {
            "enabled": rt.cfg.interrupt_resume,
            "poll_sec": rt.cfg.interrupt_poll_sec,
            "wait_sec": rt.cfg.interrupt_wait_sec,
            "retries": rt.cfg.interrupt_retries,
            "note": "" if rt.cfg.interrupt_resume else "已关闭：被打断后不会自动接上",
        },
        "settings": {"restart_needed": bool(rt.settings and rt.settings.restart_needed)},
        "speakers": len(rt.db.list_speakers()),
    }


@router.get("/logs")
async def logs(limit: int = Query(200, ge=1, le=CAPACITY), level: str = ""):
    """最近的服务端日志（内存环形缓冲，重启清空）。排障看这个比翻容器日志快。"""
    return {"lines": tail(limit, level), "capacity": CAPACITY}
