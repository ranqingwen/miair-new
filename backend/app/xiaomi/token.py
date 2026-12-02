"""passToken → serviceToken：小米账号的「免密换票」。

miservice 里也有这一步，但它把 sid 写死成自己的流程、失败时还会把 token 文件删掉，
出了问题只剩一句 `login()` 返回 False，网页上根本看不出是哪一步断的。
这里单独实现一次，只用它换票、只用 miservice 的 MiNAService 发 ubus，职责分开。

协议（与米家 App 一致，sdkVersion 3.8.6）：
  1. GET /pass/serviceLogin?sid=micoapi&_json=true
     Cookie 带 passToken / userId / deviceId → 返回 location / nonce / ssecurity
  2. GET location&clientSign=base64(sha1("nonce=<nonce>&<ssecurity>"))
     从 Set-Cookie 里拿 serviceToken
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from urllib.parse import quote

log = logging.getLogger("miair.xiaomi.token")

ACCOUNT = "https://account.xiaomi.com"
SDK_VERSION = "3.8.6"
UA_TMPL = "Android-7.1.1-1.0.0-ONEPLUS A3010-136-%s APP/xiaomi.smarthome APPV/62830"


class TokenError(Exception):
    """换票失败，message 直接给用户看。"""


def _strip(body: str) -> str:
    return body.replace("&&&START&&&", "").strip()


def _clip(text: str, n: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n] + "…"


def client_sign(nonce: str, ssecurity: str) -> str:
    return base64.b64encode(
        hashlib.sha1(f"nonce={nonce}&{ssecurity}".encode()).digest()
    ).decode()


async def exchange_service_token(
    session,
    *,
    pass_token: str,
    user_id: str,
    device_id: str,
    c_user_id: str = "",
    sid: str = "micoapi",
    timeout: float = 20.0,
) -> dict:
    """用 passToken 换一张 serviceToken，返回 {ssecurity, serviceToken, userId}。"""
    if not (pass_token and user_id):
        raise TokenError("缺少 passToken 或 userId")

    headers = {"User-Agent": UA_TMPL % device_id}
    cookies = {
        "passToken": pass_token,
        "userId": user_id,
        "deviceId": device_id,
        "sdkVersion": SDK_VERSION,
    }
    if c_user_id:
        cookies["cUserId"] = c_user_id

    url = f"{ACCOUNT}/pass/serviceLogin?sid={sid}&_json=true"
    new_pass_token = ""
    try:
        async with session.get(url, headers=headers, cookies=cookies,
                               timeout=timeout) as r:
            status, body = r.status, await r.text()
            new_pass_token = _cookie(r, "passToken")
    except Exception as exc:  # 网络/DNS/证书
        raise TokenError(f"请求 account.xiaomi.com 失败：{_clip(exc)}")

    if status >= 400:
        raise TokenError(f"serviceLogin HTTP {status}：{_clip(body)}")
    try:
        data = json.loads(_strip(body))
    except ValueError:
        raise TokenError(f"serviceLogin 返回的不是 JSON：{_clip(body)}")

    code = int(data.get("code", 0) or 0)
    if code != 0:
        desc = data.get("desc") or data.get("description") or data.get("message") or ""
        raise TokenError(f"serviceLogin 被拒（code={code}{'，' + _clip(desc) if desc else ''}）")

    location = str(data.get("location") or "")
    ssecurity = str(data.get("ssecurity") or "")
    if not location or not ssecurity:
        raise TokenError("serviceLogin 没返回 location / ssecurity（passToken 可能已失效）")

    sign = client_sign(str(data.get("nonce", "")), ssecurity)
    sep = "&" if "?" in location else "?"
    try:
        async with session.get(
            f"{location}{sep}clientSign={quote(sign)}", headers=headers, timeout=timeout
        ) as r:
            status = r.status
            await r.read()
            cookie = _cookie(r, "serviceToken")
            new_pass_token = new_pass_token or _cookie(r, "passToken")
    except Exception as exc:
        raise TokenError(f"换取 serviceToken 失败：{_clip(exc)}")

    token = cookie
    if not token:
        raise TokenError(f"小米没有下发 serviceToken（HTTP {status}），登录态可能已过期")

    out = {
        "ssecurity": ssecurity,
        "serviceToken": str(token),
        "userId": str(data.get("userId") or user_id),
    }
    if new_pass_token:
        # 小米有时会轮换 passToken，落盘新的，下次重启还能用
        out["passToken"] = new_pass_token
    return out


def _cookie(resp, name: str) -> str:
    """从 Set-Cookie 取一个值；aiohttp 的 Morsel 和字符串都兼容。"""
    try:
        ck = resp.cookies.get(name)
    except Exception:
        return ""
    value = getattr(ck, "value", ck)
    return "" if not value or value == "EXPIRED" else str(value)
