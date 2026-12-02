"""AirPlay 开关（每个音箱一个 shairport-sync 实例）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import require_user

router = APIRouter(prefix="/api", tags=["airplay"])


class Toggle(BaseModel):
    enabled: bool


@router.get("/airplay")
async def list_airplay(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    return {"receivers": rt.airplay.status_list()}


@router.post("/speakers/{sid}/airplay")
async def toggle_airplay(sid: str, body: Toggle, request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    sp = rt.db.get_speaker(sid)
    if not sp:
        raise HTTPException(status_code=404, detail="音箱不存在")
    if not body.enabled:
        # 开关状态落库，重启后这个音箱不会自己又冒出来
        rt.db.update_speaker(sid, airplay_enabled=0)
        await rt.airplay.disable(sid)
        return {"ok": True, "running": False}
    if not rt.cfg.airplay_enabled:
        raise HTTPException(status_code=400, detail="AirPlay 总开关已关闭，请先在「设置」里打开")
    if not rt.xiaomi.logged_in:
        raise HTTPException(status_code=400, detail="请先登录小米账号")
    try:
        status = await rt.airplay.enable(sp)
    except RuntimeError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"AirPlay 启动失败: {exc}")
    rt.db.update_speaker(sid, airplay_enabled=1)
    return {"ok": True, "receiver": status}
