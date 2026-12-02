"""DLNA 状态与手动刷新（调试用：确认 SSDP 是否真的收到过 M-SEARCH）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from .deps import require_user

router = APIRouter(prefix="/api/dlna", tags=["dlna"])


@router.get("")
async def info(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    if not rt.dlna:
        return {"enabled": False, "config_enabled": rt.cfg.dlna_enabled, "devices": [],
                "error": "DLNA 已关闭（「设置」里的总开关或 MIAIR_DLNA=0）"}
    data = rt.dlna.status()
    data["config_enabled"] = rt.cfg.dlna_enabled
    return data


@router.post("/refresh")
async def refresh(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    if not rt.dlna:
        raise HTTPException(status_code=409, detail="DLNA 未启用")
    await rt.dlna.refresh()
    return rt.dlna.status()


@router.post("/byebye")
async def byebye(request: Request, user: dict = Depends(require_user)):
    """再喊一遍「我下线了」。

    关闭 DLNA 后控制点里还留着旧设备时用：byebye 是单包 UDP，丢一次
    Music Assistant 之类的控制点就会一直显示到 max-age 到期。
    这里对最近下线的那几台重发三遍，不用重启控制点。
    """
    rt = request.app.state.rt
    if not rt.dlna:
        raise HTTPException(status_code=409, detail="DLNA 未启用")
    return await rt.dlna.byebye_all()
