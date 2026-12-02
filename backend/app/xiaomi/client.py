"""小米账号与 MiNA 播放控制。

协议层（小米登录 / ubus 转发）用 miservice-fork，URL、播放语义、错误判定在本层。
这样以后想换实现，只改这一个文件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import secrets
import time
from pathlib import Path
from typing import Any

import aiohttp

from .token import TokenError, exchange_service_token

log = logging.getLogger("miair.xiaomi")


class XiaomiError(Exception):
    pass


def new_audio_id() -> str:
    """伪装的曲目 id，1 开头的 19 位数字，与小米自己的 id 同形。"""
    return "1" + "".join(random.choice("0123456789") for _ in range(18))


class XiaomiClient:
    def __init__(self, data_dir: Path) -> None:
        self.token_path = data_dir / "mi.token"
        self._session: aiohttp.ClientSession | None = None
        self._account: Any = None
        self.mina: Any = None
        self.user_id: str = ""
        self.nickname: str = ""
        self.last_error: str = ""
        self._lock = asyncio.Lock()

    # ------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._session = aiohttp.ClientSession()

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    @property
    def logged_in(self) -> bool:
        return self.mina is not None

    # ------------------------------------------------ 登录
    async def _build_account(self, username: str = "", password: str = "") -> Any:
        from miservice import MiAccount

        assert self._session is not None
        account = MiAccount(self._session, username, password, str(self.token_path))
        return account

    async def login_password(self, username: str, password: str) -> None:
        async with self._lock:
            account = await self._build_account(username, password)
            try:
                ok = await account.login("micoapi")
            except Exception as exc:
                raise XiaomiError(f"小米登录异常：{exc}")
            if not ok:
                raise XiaomiError("小米登录失败：账号或密码不正确，或触发了安全验证")
            self._account = account
            self.mina = self._service(account)
            await self._after_login()

    def _service(self, account: Any) -> Any:
        """MiNAService 的构造函数是同步的。

        这里曾经写成 `async def`，于是拿到的是 coroutine 而不是服务对象，
        第一次 `await self.mina.device_list()` 就会炸成
        `'coroutine' object has no attribute 'device_list'`。
        """
        from miservice import MiNAService

        return MiNAService(account)

    # ------------------------------------------------ token 文件
    def _read_token(self) -> dict:
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:
            log.warning("读取 %s 失败: %s", self.token_path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def _write_token(self, blob: dict) -> None:
        """先写临时文件再 rename：容错半截 JSON，也避开并发读到写了一半的文件。"""
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(blob, indent=2), encoding="utf-8")
        tmp.replace(self.token_path)

    async def adopt_token(self, blob: dict) -> None:
        """网页扫码确认后调用：落盘 → 换 serviceToken → 立刻验一次设备列表。"""
        token = self._read_token()
        token.update({k: v for k, v in blob.items() if v})
        token.setdefault("deviceId", secrets.token_hex(16))
        self._write_token(token)
        if not await self.login_from_token():
            raise XiaomiError(self.last_error or "登录态无效")

    async def _ensure_service_token(self, token: dict, force: bool = False) -> dict:
        """token 里没有 micoapi（或强制刷新）时，用 passToken 换一张。"""
        if token.get("micoapi") and not force:
            return token
        assert self._session is not None
        info = await exchange_service_token(
            self._session,
            pass_token=str(token.get("passToken") or ""),
            user_id=str(token.get("userId") or ""),
            device_id=str(token.get("deviceId") or ""),
            c_user_id=str(token.get("cUserId") or ""),
        )
        token["micoapi"] = [info["ssecurity"], info["serviceToken"]]
        if info.get("userId"):
            token["userId"] = info["userId"]
        if info.get("passToken"):
            # 小米可能轮换 passToken，跟上，不然下次重启就废了
            token["passToken"] = info["passToken"]
        self._write_token(token)
        return token

    async def login_from_token(self) -> bool:
        """服务重启 / 扫码确认后复用 /data/mi.token。

        不再走 miservice 的 login()：它失败时会把 token 文件删掉，而且只回一个
        False，网页上只能看到「换取凭据失败」。改成自己换票（见 token.py），
        miservice 只负责发 MiNA 请求。
        """
        self.last_error = ""
        token = self._read_token()
        if not token:
            self.last_error = "没有登录凭据（data/mi.token 不存在）"
            return False
        if not token.get("passToken"):
            self.last_error = "登录凭据不完整：缺少 passToken"
            return False
        if not token.get("deviceId"):
            token["deviceId"] = secrets.token_hex(16)
            self._write_token(token)

        async with self._lock:
            try:
                token = await self._ensure_service_token(token)
            except TokenError as exc:
                self.last_error = f"passToken 换 serviceToken 失败：{exc}"
                log.warning(self.last_error)
                return False

            self._account = await self._build_account()
            self.mina = self._service(self._account)
            try:
                await self._after_login()
            except Exception as exc:
                # serviceToken 有有效期，过期时 device_list 会 401：再换一次票重试
                log.info("用缓存 token 取设备失败（%s），刷新 serviceToken 后重试", exc)
                try:
                    token = await self._ensure_service_token(token, force=True)
                    self._account = await self._build_account()
                    self.mina = self._service(self._account)
                    await self._after_login()
                except Exception as exc2:
                    self.last_error = f"{exc}；刷新 serviceToken 后仍失败：{exc2}"
                    self.mina = None
                    log.warning(self.last_error)
                    return False
            self.user_id = str(token.get("userId") or self.user_id)
            return True

    async def _after_login(self) -> None:
        devices = await self.devices()
        if not devices:
            raise XiaomiError("登录成功，但该账号下没有可用的小爱音箱")
        token = self._account.token or {}
        self.user_id = str(token.get("userId", ""))

    def logout(self) -> None:
        self.mina = None
        self._account = None
        self.user_id = ""
        try:
            self.token_path.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------ 设备
    async def devices(self) -> list[dict]:
        if self.mina is None:
            raise XiaomiError("尚未登录小米账号")
        raw = await self._device_list(0)
        if not raw:
            # 不同账号在 master=0 / master=1 下的列表不一样（trackferry 也是这么兜的）
            raw = await self._device_list(1)
        if not raw:
            raise XiaomiError("设备列表为空，账号可能未绑定音箱")
        out = []
        for d in raw:
            if str(d.get("deviceID", "")).startswith("wifi") or not d.get("name"):
                continue
            out.append(
                {
                    "device_id": d.get("deviceID", ""),
                    "name": d.get("name") or d.get("alias") or "未命名音箱",
                    "hardware": d.get("hardware", ""),
                    "model": d.get("model", ""),
                }
            )
        return out

    async def _device_list(self, master: int) -> list[dict]:
        try:
            raw = await asyncio.wait_for(self.mina.device_list(master), timeout=20)
        except asyncio.TimeoutError:
            raise XiaomiError("获取设备列表超时，请检查网络能否访问 api2.mina.mi.com")
        except Exception as exc:
            raise XiaomiError(f"获取设备列表失败: {exc}")
        return raw or []

    # ------------------------------------------------ 播放控制
    async def _ubus(self, device_id: str, method: str, payload: dict) -> dict:
        if self.mina is None:
            raise XiaomiError("尚未登录小米账号")
        try:
            return await asyncio.wait_for(
                self.mina.ubus_request(device_id, method, "mediaplayer", payload), timeout=20
            )
        except asyncio.TimeoutError:
            raise XiaomiError("下发指令超时（小米云到音箱不通）")

    async def play(self, device_id: str, url: str, api: str = "music",
                   audio_id: str | None = None) -> str:
        """api=music 走 player_play_music；api=url 走 player_play_url（兼容模式）。"""
        audio_id = audio_id or new_audio_id()
        if api == "url":
            await self._ubus(device_id, "player_play_url",
                             {"url": url, "type": 2, "media": "app_ios"})
        else:
            music = {
                "payload": {
                    "audio_type": "",
                    "audio_items": [
                        {
                            "item_id": {
                                "audio_id": audio_id,
                                "cp": {"album_id": "-1", "episode_index": 0,
                                       "id": "355454500", "name": "miair"},
                            },
                            "stream": {"url": url},
                        }
                    ],
                    "list_params": {"listId": "-1", "loadmore_offset": 0,
                                    "origin": "xiaowei", "type": "MUSIC"},
                },
                "play_behavior": "REPLACE_ALL",
            }
            import json as _json

            await self._ubus(device_id, "player_play_music",
                             {"startaudioid": audio_id, "music": _json.dumps(music)})
        return audio_id

    async def stop(self, device_id: str) -> None:
        await self._ubus(device_id, "player_play_operation",
                         {"action": "stop", "media": "app_ios"})

    async def pause(self, device_id: str) -> None:
        await self._ubus(device_id, "player_play_operation",
                         {"action": "pause", "media": "app_ios"})

    async def resume(self, device_id: str) -> None:
        await self._ubus(device_id, "player_play_operation",
                         {"action": "play", "media": "app_ios"})

    async def status(self, device_id: str) -> dict:
        r = await self._ubus(device_id, "player_get_play_status", {"media": "app_ios"})
        data = (r or {}).get("data") or {}
        if (r or {}).get("code") != 0:
            raise XiaomiError(f"查询状态失败: {(r or {}).get('message')}")
        info_raw = data.get("info")
        if not info_raw:
            return {"status": 0, "volume": 0, "idle": True,
                    "playing": False, "paused": False, "position": None,
                    "duration": 0, "audio_id": ""}
        import json as _json

        info = _json.loads(info_raw) if isinstance(info_raw, str) else info_raw
        detail = info.get("play_song_detail") or {}
        code = int(info.get("status", 0) or 0)
        pos = detail.get("position")
        return {
            "status": code,
            # 0 停止 / 1 播放 / 2 暂停 / 3 部分型号在流被打断后报的中间态
            "playing": code == 1,
            "paused": code == 2,
            "volume": int(info.get("volume", 0) or 0),
            "idle": code == 0,
            "position": None if pos is None else int(pos) / 1000.0,   # 秒
            "duration": int(detail.get("duration") or 0) / 1000.0,     # 秒
            "audio_id": str(detail.get("audio_id") or ""),
        }

    async def set_volume(self, device_id: str, volume: int) -> None:
        volume = max(0, min(100, int(volume)))
        await self._ubus(device_id, "player_set_volume", {"volume": volume, "media": "app_ios"})

    async def get_volume(self, device_id: str) -> int:
        st = await self.status(device_id)
        return int(st.get("volume", 0))
