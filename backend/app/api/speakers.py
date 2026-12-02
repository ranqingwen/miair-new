"""音箱管理：添加、改名、播放策略、播放/停止、音量。"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..sources.dlna.renderer import NO_MEDIA as DLNA_NO_MEDIA
from ..sources.dlna.renderer import PAUSED as DLNA_PAUSED
from ..sources.dlna.renderer import PLAYING as DLNA_PLAYING
from ..sources.dlna.renderer import STOPPED as DLNA_STOPPED
from ..xiaomi.client import XiaomiError
from .deps import require_user

log = logging.getLogger("miair.api.speakers")
router = APIRouter(prefix="/api/speakers", tags=["speakers"])


class AddBody(BaseModel):
    device_id: str = Field(min_length=1)
    name: str = ""
    play_api: str = "music"
    chunk_seconds: int = 0


class PatchBody(BaseModel):
    name: str | None = None
    play_api: str | None = None
    chunk_seconds: int | None = None
    airplay_enabled: bool | None = None
    dlna_enabled: bool | None = None


class PlayBody(BaseModel):
    url: str = Field(min_length=1)


class VolumeBody(BaseModel):
    volume: int = Field(ge=0, le=100)


class Toggle(BaseModel):
    enabled: bool


def _rt(request: Request):
    return request.app.state.rt


def _speaker(rt, sid: str) -> dict:
    sp = rt.db.get_speaker(sid)
    if not sp:
        raise HTTPException(status_code=404, detail="音箱不存在")
    return sp


def _dlna_state(rt, sid: str):
    """取这台音箱的 DLNA 渲染器与「同步过」的传输状态。

    先问 transport_info 而不是直接读 state：会话可能已经在后台结束了
    （音箱拒绝、推送失败），renderer 的 state 还停在 PLAYING，
    不先 _sync 一下就会对着一个死会话发指令。
    """
    ren = rt.dlna.get(sid) if rt.dlna else None
    if ren is None:
        return None, ""
    return ren, ren.transport_info()["CurrentTransportState"]


@router.get("")
async def list_speakers(request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    out = []
    for sp in rt.db.list_speakers():
        sess = rt.sessions.get(sp["id"])
        item = dict(sp)
        item["session"] = sess.status() if sess else None
        item["dlna"] = rt.dlna.summary(sp["id"]) if rt.dlna else None
        out.append(item)
    return {"speakers": out, "stream_base": rt.stream_base}


@router.post("")
async def add_speaker(body: AddBody, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    device = None
    try:
        for d in await rt.xiaomi.devices():
            if d["device_id"] == body.device_id:
                device = d
                break
    except XiaomiError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not device:
        raise HTTPException(status_code=404, detail="该设备不在当前小米账号下")

    for existing in rt.db.list_speakers():
        if existing["device_id"] == body.device_id:
            raise HTTPException(status_code=409, detail="这个音箱已经添加过了")

    sid = uuid.uuid4().hex[:12]
    rt.db.add_speaker(
        sid=sid,
        device_id=body.device_id,
        name=body.name or device["name"],
        hardware=device.get("hardware", ""),
        play_api=body.play_api,
        chunk_seconds=body.chunk_seconds or rt.cfg.chunk_seconds,
    )
    if rt.dlna:
        await rt.dlna.refresh()          # 新音箱立刻出现在 DLNA 控制点里
    return {"ok": True, "speaker": rt.db.get_speaker(sid)}


@router.patch("/{sid}")
async def patch_speaker(sid: str, body: PatchBody, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    _speaker(rt, sid)
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if "play_api" in fields and fields["play_api"] not in ("music", "url"):
        raise HTTPException(status_code=400, detail="play_api 只能是 music 或 url")
    if "chunk_seconds" in fields and not 5 <= fields["chunk_seconds"] <= 60:
        raise HTTPException(status_code=400, detail="每段时长要在 5~60 秒之间")
    if "name" in fields:
        fields["name"] = fields["name"].strip()[:40]
        if not fields["name"]:
            raise HTTPException(status_code=400, detail="名称不能为空")
    if "airplay_enabled" in fields:
        fields["airplay_enabled"] = int(fields["airplay_enabled"])
    if "dlna_enabled" in fields:
        fields["dlna_enabled"] = int(fields["dlna_enabled"])

    # 开关要落到运行时，不能只改数据库：AirPlay 得停/起 shairport 实例，
    # DLNA 得改 SSDP 设备表并重建 renderer。
    # 先动运行时再落库：启动失败就直接报错，别留下「库里开着、实际没跑」的假状态。
    if "airplay_enabled" in fields:
        await _apply_airplay(rt, sid, bool(fields["airplay_enabled"]))
    rt.db.update_speaker(sid, **fields)
    if "dlna_enabled" in fields:
        if rt.dlna:
            await rt.dlna.refresh()
    elif "name" in fields and rt.dlna:
        await rt.dlna.refresh(rebuild=True)
    return {"ok": True, "speaker": rt.db.get_speaker(sid)}


async def _apply_airplay(rt, sid: str, enabled: bool) -> None:
    """按数据库里的开关启动/停止一台音箱的 AirPlay 接收器。

    启动失败不算致命（型号老、shairport 缺失都会失败），只记日志，
    让卡片上的状态自己显示「启动失败」，不要连累其它开关的保存。
    """
    if not enabled:
        await rt.airplay.disable(sid)
        return
    if not rt.cfg.airplay_enabled:
        raise HTTPException(status_code=400, detail="AirPlay 总开关已关闭，请先在「设置」里打开")
    if not rt.xiaomi.logged_in:
        raise HTTPException(status_code=400, detail="请先登录小米账号")
    sp = rt.db.get_speaker(sid)
    if not sp:
        return
    try:
        await rt.airplay.enable(sp)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"AirPlay 启动失败: {exc}")


@router.post("/{sid}/dlna")
async def toggle_dlna(sid: str, body: Toggle, request: Request, user: dict = Depends(require_user)):
    """单台音箱的 DLNA 开关（不动全局）。"""
    rt = _rt(request)
    _speaker(rt, sid)
    if body.enabled and not rt.cfg.dlna_enabled:
        raise HTTPException(status_code=400, detail="DLNA 总开关已关闭，请先在「设置」里打开")
    rt.db.update_speaker(sid, dlna_enabled=int(body.enabled))
    if rt.dlna:
        await rt.dlna.refresh()
    return {"ok": True, "speaker": rt.db.get_speaker(sid)}


@router.delete("/{sid}")
async def delete_speaker(sid: str, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    _speaker(rt, sid)
    await rt.sessions.close(sid, tell_speaker=True)
    rt.db.delete_speaker(sid)
    if rt.dlna:
        await rt.dlna.refresh()
    return {"ok": True}


@router.post("/{sid}/play")
async def play(sid: str, body: PlayBody, request: Request, user: dict = Depends(require_user)):
    """把任意 URL / 本地路径转成完整 mp3 后推给音箱（DLNA 与调试都走这里）。"""
    rt = _rt(request)
    sp = _speaker(rt, sid)
    if not rt.xiaomi.logged_in:
        raise HTTPException(status_code=400, detail="请先登录小米账号")
    await rt.sessions.close(sid, tell_speaker=False)
    sess = await rt.sessions.get_or_create(rt.xiaomi, sp)
    try:
        info = await asyncio.wait_for(sess.play_media(body.url), timeout=180)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="媒体获取或转码超时")
    except Exception as exc:
        await rt.sessions.close(sid, tell_speaker=False)
        raise HTTPException(status_code=400, detail=f"播放失败: {exc}")
    return {"ok": True, "info": info, "session": sess.status()}


@router.post("/{sid}/test")
async def play_test_tone(sid: str, request: Request, user: dict = Depends(require_user)):
    """本地生成 10 秒正弦音，用来验证「文件式推送」链路是否通。"""
    rt = _rt(request)
    sp = _speaker(rt, sid)
    if not rt.xiaomi.logged_in:
        raise HTTPException(status_code=400, detail="请先登录小米账号")
    tmp = Path(tempfile.gettempdir()) / f"miair-tone-{sid}.mp3"
    proc = await asyncio.create_subprocess_exec(
        os.getenv("MIAIR_FFMPEG", "ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=10:sample_rate=44100",
        "-ac", "2", "-c:a", "libmp3lame", "-b:a", rt.cfg.mp3_bitrate, str(tmp),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise HTTPException(status_code=500, detail=f"生成测试音失败: {err.decode(errors='ignore')[-200:]}")

    await rt.sessions.close(sid, tell_speaker=False)
    sess = await rt.sessions.get_or_create(rt.xiaomi, sp)
    info = await sess.play_media(str(tmp))
    return {"ok": True, "info": info, "session": sess.status()}


@router.post("/{sid}/stop")
async def stop(sid: str, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    _speaker(rt, sid)
    ren, state = _dlna_state(rt, sid)
    if ren is not None and state not in (DLNA_NO_MEDIA, DLNA_STOPPED):
        # 交给 renderer：停 ffmpeg、切状态机、通知控制点，再放掉音箱
        await ren.stop()
        return {"ok": True}
    await rt.sessions.close(sid, tell_speaker=True)
    return {"ok": True}


@router.post("/{sid}/pause")
async def pause(sid: str, request: Request, user: dict = Depends(require_user)):
    """暂停当前投流。

    DLNA 会话必须顺着 renderer 走：它会停掉 ffmpeg 拉流、把传输状态切到
    PAUSED_PLAYBACK 并通知控制点。只暂停会话的话，拉流进程还在空转，
    控制点上也仍然显示「正在播放」，两边状态会打架。
    AirPlay 会话没有 renderer，直接暂停会话即可。
    """
    rt = _rt(request)
    _speaker(rt, sid)
    ren, state = _dlna_state(rt, sid)
    if ren is not None and state == DLNA_PLAYING:
        await ren.pause()
        sess = rt.sessions.get(sid)
        return {"ok": True, "session": sess.status() if sess else None}
    sess = rt.sessions.get(sid)
    if not sess or sess.kind not in ("pcm", "dlna"):
        raise HTTPException(status_code=409, detail="当前没有正在投流的会话")
    ok = await sess.pause(reason="网页手动暂停")
    return {"ok": ok, "session": sess.status()}


@router.post("/{sid}/resume")
async def resume(sid: str, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    _speaker(rt, sid)
    ren, state = _dlna_state(rt, sid)
    if ren is not None and state == DLNA_PAUSED:
        # 走 SOAP Play 的同一条路径：原位续播 + 从断点重新拉流
        await ren.play()
        sess = rt.sessions.get(sid)
        return {"ok": True, "session": sess.status() if sess else None}
    sess = rt.sessions.get(sid)
    if not sess:
        raise HTTPException(status_code=409, detail="当前没有可恢复的会话")
    ok = await sess.resume(reason="网页手动恢复")
    return {"ok": ok, "session": sess.status()}


@router.get("/{sid}/session")
async def session_status(sid: str, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    _speaker(rt, sid)
    sess = rt.sessions.get(sid)
    return {"session": sess.status() if sess else None}


@router.get("/{sid}/volume")
async def get_volume(sid: str, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    sp = _speaker(rt, sid)
    try:
        return {"volume": await rt.xiaomi.get_volume(sp["device_id"])}
    except XiaomiError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{sid}/volume")
async def set_volume(sid: str, body: VolumeBody, request: Request, user: dict = Depends(require_user)):
    rt = _rt(request)
    sp = _speaker(rt, sid)
    try:
        await rt.xiaomi.set_volume(sp["device_id"], body.volume)
    except XiaomiError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "volume": body.volume}
