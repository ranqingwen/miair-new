"""密码哈希与签名 Cookie 会话。不引入 passlib / jose，够用且少依赖。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

COOKIE_NAME = "miair_session"
_ITER = 200_000
SESSION_MAX_AGE = 7 * 24 * 3600


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITER)
    return "pbkdf2_sha256${}${}${}".format(
        _ITER, base64.b64encode(salt).decode(), base64.b64encode(digest).decode()
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(digest_b64)
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, int(iters))
    return hmac.compare_digest(got, expected)


def password_stamp(stored: str) -> str:
    """把密码哈希折叠成短标识，用于「改密码后踢掉旧会话」。"""
    return hashlib.sha256(stored.encode()).hexdigest()[:16]


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


class Signer:
    def __init__(self, key: bytes) -> None:
        self.key = key

    def dumps(self, payload: dict) -> str:
        body = dict(payload)
        body["iat"] = int(time.time())
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        sig = hmac.new(self.key, raw, hashlib.sha256).digest()
        return f"{_b64e(raw)}.{_b64e(sig)}"

    def loads(self, token: str, max_age: int = SESSION_MAX_AGE) -> dict | None:
        try:
            raw_b64, sig_b64 = token.split(".")
            raw = _b64d(raw_b64)
            sig = _b64d(sig_b64)
        except Exception:
            return None
        expected = hmac.new(self.key, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        if int(payload.get("iat", 0)) + max_age < time.time():
            return None
        return payload
