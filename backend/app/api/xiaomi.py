"""小米账号：密码登录 / 扫码登录 / 设备列表。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..xiaomi.client import XiaomiError
from .deps import require_user

log = logging.getLogger("miair.api.xiaomi")
router = APIRouter(prefix="/api/xiaomi", tags=["xiaomi"])


class PasswordLogin(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class QRPoll(BaseModel):
    sid: str


@router.get("/status")
async def status(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    x = rt.xiaomi
    return {
        "logged_in": x.logged_in,
        "user_id": x.user_id,
        "has_token": x.token_path.exists(),
    }


@router.post("/login")
async def login_password(body: PasswordLogin, request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    try:
        await rt.xiaomi.login_password(body.username.strip(), body.password)
    except XiaomiError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.exception("小米密码登录异常")
        raise HTTPException(status_code=500, detail=f"登录异常: {exc}")
    rt.db.put("xiaomi.user", {"username": body.username, "at": int(__import__("time").time())})
    return {"ok": True, "user_id": rt.xiaomi.user_id}


@router.post("/qr/start")
async def qr_start(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    session = rt.qr.start()
    try:
        info = await asyncio.wait_for(session.fetch_code(), timeout=20)
    except asyncio.TimeoutError:
        await rt.qr.finish(session.sid)
        raise HTTPException(status_code=504, detail="获取二维码超时，检查能否访问 account.xiaomi.com")
    if not info:
        await rt.qr.finish(session.sid)
        raise HTTPException(status_code=502, detail="小米未返回二维码")
    return info


@router.get("/qr/image")
async def qr_image(sid: str, request: Request, user: dict = Depends(require_user)):
    """代理二维码图片：小米的图直连容易裂，统一从服务端转发。"""
    rt = request.app.state.rt
    session = rt.qr.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="二维码已过期，请刷新")
    try:
        data, ctype = await asyncio.wait_for(session.fetch_image(), timeout=15)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="取二维码图片超时")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"取二维码图片失败: {exc}")
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "no-store"})


@router.post("/qr/poll")
async def qr_poll(body: QRPoll, request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    session = rt.qr.get(body.sid)
    if session is None:
        raise HTTPException(status_code=404, detail="二维码已过期，请刷新")
    result = await session.poll()
    if result.get("state") == "confirmed":
        blob = session.token_blob()
        await rt.qr.finish(body.sid)
        try:
            await rt.xiaomi.adopt_token(blob)
        except XiaomiError as exc:
            log.warning("扫码成功但换取播放凭据失败: %s", exc)
            raise HTTPException(status_code=400, detail=f"扫码成功，但换取播放凭据失败：{exc}")
        except Exception as exc:
            log.exception("扫码后登录异常")
            raise HTTPException(status_code=500, detail=f"扫码后登录异常：{exc}")
    elif result.get("state") in ("expired", "failed"):
        await rt.qr.finish(body.sid)
    return result


@router.post("/logout")
async def logout(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    await rt.sessions.close_all()
    rt.xiaomi.logout()
    rt.db.delete("xiaomi.user")
    return {"ok": True}


@router.get("/devices")
async def devices(request: Request, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    try:
        return {"devices": await rt.xiaomi.devices()}
    except XiaomiError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
