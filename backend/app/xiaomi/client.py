"""小米账号与 MiNA 播放控制。

协议层（小米登录 / ubus 转发）用 miservice-fork，URL、播放语义、错误判定在本层。
这样以后想换实现，只改这一个文件。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from pathlib import Path
from typing import Any

import aiohttp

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
            ok = await account.login("micoapi")
            if not ok:
                raise XiaomiError("小米登录失败：账号或密码不正确，或触发了安全验证")
            self._account = account
            self.mina = self._service(account)
            await self._after_login()

    async def _service(self, account: Any) -> Any:
        from miservice import MiNAService

        return MiNAService(account)

    async def login_from_token(self) -> bool:
        """服务重启后复用 /data/mi.token 里的 passToken 换 serviceToken。"""
        if not self.token_path.exists():
            return False
        async with self._lock:
            account = await self._build_account()
            ok = await account.login("micoapi")
            if not ok:
                log.warning("缓存的登录态已失效，需要重新登录")
                return False
            self._account = account
            self.mina = self._service(account)
            try:
                await self._after_login()
            except XiaomiError:
                return False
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
        try:
            raw = await asyncio.wait_for(self.mina.device_list(), timeout=20)
        except asyncio.TimeoutError:
            raise XiaomiError("获取设备列表超时，请检查网络能否访问 api2.mina.mi.com")
        except Exception as exc:
            raise XiaomiError(f"获取设备列表失败: {exc}")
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
