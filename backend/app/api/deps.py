"""公共依赖：会话校验。"""

from __future__ import annotations

from fastapi import HTTPException, Request

from ..security import COOKIE_NAME, password_stamp


def current_user(request: Request) -> dict | None:
    rt = getattr(request.app.state, "rt", None)
    if not rt or not rt.signer:
        return None
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    payload = rt.signer.loads(raw)
    if not payload:
        return None
    row = rt.db.get_user(payload.get("u", ""))
    if not row:
        return None
    if password_stamp(row["pwd_hash"]) != payload.get("s"):
        return None
    return {"id": row["id"], "username": row["username"]}


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return user
