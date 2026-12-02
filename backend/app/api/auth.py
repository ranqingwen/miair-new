"""登录、账号密码修改。"""

from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..security import COOKIE_NAME, SESSION_MAX_AGE, password_stamp, verify_password
from .deps import current_user, require_user

router = APIRouter(prefix="/api/auth", tags=["auth"])

LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 120


class _Throttle:
    """同一个来源连续输错密码就歇一会儿。

    只放在内存里：重启即清空，够用且不引入额外状态文件。
    公网暴露后台时，这道闸比什么密码强度都实在。
    """

    def __init__(self, limit: int = LOGIN_MAX_FAILS, window: float = LOGIN_LOCK_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked_for(self, key: str) -> float:
        """还要等几秒才允许再试。0 = 没被锁。"""
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if hits:
                self._hits[key] = hits
            else:
                self._hits.pop(key, None)
            if len(hits) >= self.limit:
                return max(1.0, self.window - (now - hits[0]))
            return 0.0

    def fail(self, key: str) -> None:
        with self._lock:
            self._hits.setdefault(key, []).append(time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


_login_throttle = _Throttle()


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class AccountBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


def _issue(rt, response: Response, user) -> None:
    token = rt.signer.dumps({"u": user["username"], "s": password_stamp(user["pwd_hash"])})
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_MAX_AGE,
        httponly=True, samesite="lax", path="/",
    )


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response):
    rt = request.app.state.rt
    ip = (request.client.host if request.client else "") or "unknown"
    wait = _login_throttle.blocked_for(ip)
    if wait > 0:
        raise HTTPException(status_code=429,
                            detail=f"密码错误次数过多，请 {int(wait)} 秒后再试")
    user = rt.db.get_user(body.username)
    if not user or not verify_password(body.password, user["pwd_hash"]):
        _login_throttle.fail(ip)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    _login_throttle.reset(ip)
    _issue(rt, response, user)
    return {"ok": True, "username": user["username"]}


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
async def me(request: Request, user: dict | None = Depends(current_user)):
    return {"authenticated": user is not None, "username": (user or {}).get("username")}


@router.post("/account")
async def change_account(body: AccountBody, request: Request, response: Response, user: dict = Depends(require_user)):
    rt = request.app.state.rt
    row = rt.db.get_user(user["username"])
    if not row or not verify_password(body.old_password, row["pwd_hash"]):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同")

    if body.username != row["username"]:
        if rt.db.get_user(body.username):
            raise HTTPException(status_code=400, detail="该用户名已被占用")
        rt.db.rename_user(row["username"], body.username)
    if body.new_password:
        rt.db.set_password(body.username, body.new_password)

    fresh = rt.db.get_user(body.username)
    _issue(rt, response, fresh)
    return {"ok": True, "username": body.username, "changed_at": int(time.time())}
