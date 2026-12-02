"""网页「设置」页：读写 Web 可改参数，外加一份运行日志。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..settings import SettingsError
from .deps import require_user

router = APIRouter(prefix="/api/settings", tags=["settings"])


class SettingsBody(BaseModel):
    values: dict


def _rt(request: Request):
    return request.app.state.rt


def _readonly(rt, version: str) -> dict:
    """只能看不能改的一组值：改它们要么会把自己关在门外，要么得换镜像。"""
    return {
        "version": version,
        "public_host_running": rt.public_host,
        "stream_base": rt.stream_base,
        "web_port": rt.cfg.port,
        "stream_port": rt.cfg.stream_port,
        "dlna_port": rt.cfg.dlna_port,
        "ssdp_port": rt.cfg.dlna_ssdp_port,
        "admin_user_hint": "账号密码在「账号安全」里改",
    }


@router.get("")
async def get_settings(request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    if not rt.settings:
        raise HTTPException(status_code=503, detail="设置尚未加载")
    data = rt.settings.describe()
    data["readonly"] = _readonly(rt, request.app.version)
    return data


@router.put("")
async def put_settings(body: SettingsBody, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    if not rt.settings:
        raise HTTPException(status_code=503, detail="设置尚未加载")
    try:
        changed = rt.settings.update(body.values)
    except SettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await rt.apply_settings(changed)
    data = rt.settings.describe()
    data["readonly"] = _readonly(rt, request.app.version)
    data["changed"] = changed
    return data


@router.delete("")
async def reset_settings(request: Request, user: dict = Depends(require_user)):
    """恢复成环境变量 / 默认值（不是重启，改完立刻按默认跑）。"""
    rt = _rt(request)
    if not rt.settings:
        raise HTTPException(status_code=503, detail="设置尚未加载")
    changed = rt.settings.reset()
    await rt.apply_settings(changed)
    data = rt.settings.describe()
    data["readonly"] = _readonly(rt, request.app.version)
    data["changed"] = changed
    return data
