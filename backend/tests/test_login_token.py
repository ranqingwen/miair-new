"""扫码登录换票链路的自测：不联网、不需要真小米账号、不需要装 miservice。

覆盖：
  · exchange_service_token：正常换票（clientSign 拼对、从 Set-Cookie 拿 serviceToken）
  · 小米返回 code!=0 / 没有 location / 没有 serviceToken 时的报错文案
  · login_from_token：没有 micoapi 时先换票再取设备；成功后把票写回 mi.token
  · login_from_token：换票失败时返回 False、last_error 说清原因、token 文件不被删
  · adopt_token：扫码确认后落盘 + 换票 + 验设备，一步到位

    python tests/test_login_token.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.xiaomi.client import XiaomiClient, XiaomiError  # noqa: E402
from app.xiaomi.token import (  # noqa: E402
    TokenError,
    client_sign,
    exchange_service_token,
)

PASS = FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {extra}")


class FakeCookie:
    def __init__(self, value):
        self.value = value


class FakeResp:
    def __init__(self, status=200, body="", cookies=None):
        self.status = status
        self._body = body
        self.cookies = cookies or {}

    async def text(self):
        return self._body

    async def read(self):
        return self._body.encode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return self.responses.pop(0)


class FakeAccount:
    def __init__(self, token=None):
        self.token = token or {}


class FakeMina:
    def __init__(self, devices=None, fail_times=0):
        self.devices = devices if devices is not None else [
            {"deviceID": "123456", "name": "客厅音响", "hardware": "L15A", "model": "x"}
        ]
        self.fail_times = fail_times
        self.calls = 0

    async def device_list(self):
        self.calls += 1
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("401 unauthorized")
        return self.devices


def login_body(**kw):
    data = {"code": 0, "location": "https://account.xiaomi.com/pass/sts?ticket=abc",
            "nonce": 123456, "ssecurity": "SSEC", "userId": 42}
    data.update(kw)
    return "&&&START&&&" + json.dumps(data)


def make_client(tmp: Path) -> XiaomiClient:
    c = XiaomiClient(tmp)
    # 不装 miservice 也能跑：把这两层换成假的
    async def fake_account(username: str = "", password: str = ""):
        return FakeAccount({"userId": "42", "micoapi": ["SSEC", "TOK"]})

    c._build_account = fake_account          # type: ignore[assignment]
    c._service = lambda account: FakeMina()  # type: ignore[assignment]
    return c


def test_exchange_ok():
    print("[1] exchange_service_token 正常换票")
    s = FakeSession(
        FakeResp(body=login_body()),
        FakeResp(status=200, body="", cookies={"serviceToken": FakeCookie("SVC-TOKEN")}),
    )
    info = asyncio.run(exchange_service_token(
        s, pass_token="PT", user_id="42", device_id="a" * 32, c_user_id="C1"))
    check("拿到 serviceToken", info["serviceToken"] == "SVC-TOKEN")
    check("拿到 ssecurity", info["ssecurity"] == "SSEC")
    check("userId 归一成字符串", info["userId"] == "42")
    url, kw = s.calls[0]
    check("sid=micoapi", "sid=micoapi" in url, url)
    check("带 passToken cookie", kw["cookies"]["passToken"] == "PT")
    check("带 cUserId cookie", kw["cookies"]["cUserId"] == "C1")
    check("sdkVersion=3.8.6", kw["cookies"]["sdkVersion"] == "3.8.6")
    step2, kw2 = s.calls[1]
    check("第二步带 clientSign", "clientSign=" + quote(client_sign("123456", "SSEC")) in step2, step2)


def test_exchange_errors():
    print("[2] 换票失败时的文案")
    s = FakeSession(FakeResp(body="&&&START&&&" + json.dumps({"code": 70016, "desc": "登录验证失败"})))
    try:
        asyncio.run(exchange_service_token(
            s, pass_token="PT", user_id="42", device_id="a" * 32))
        check("code!=0 应抛错", False)
    except TokenError as exc:
        check("code!=0 抛 TokenError", True)
        check("带上 code 与 desc", "70016" in str(exc) and "登录验证失败" in str(exc), str(exc))

    s = FakeSession(FakeResp(body=login_body(location="")))
    try:
        asyncio.run(exchange_service_token(
            s, pass_token="PT", user_id="42", device_id="a" * 32))
        check("缺 location 应抛错", False)
    except TokenError as exc:
        check("缺 location 抛 TokenError", "location" in str(exc), str(exc))

    s = FakeSession(FakeResp(body=login_body()), FakeResp(body="", cookies={}))
    try:
        asyncio.run(exchange_service_token(
            s, pass_token="PT", user_id="42", device_id="a" * 32))
        check("没下发 serviceToken 应抛错", False)
    except TokenError as exc:
        check("没 serviceToken 抛 TokenError", "serviceToken" in str(exc), str(exc))


def test_login_from_token():
    print("[3] login_from_token：先换票再取设备")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "mi.token").write_text(json.dumps(
            {"deviceId": "b" * 32, "userId": "42", "passToken": "PT"}), encoding="utf-8")
        c = make_client(tmp)
        c._session = FakeSession(
            FakeResp(body=login_body()),
            FakeResp(body="", cookies={"serviceToken": FakeCookie("SVC")}),
        )
        ok = asyncio.run(c.login_from_token())
        check("登录成功", ok is True)
        check("mina 已就绪", c.mina is not None)
        check("user_id 取到", c.user_id == "42")
        blob = json.loads((tmp / "mi.token").read_text(encoding="utf-8"))
        check("票写回 mi.token", blob.get("micoapi") == ["SSEC", "SVC"], str(blob))
        check("passToken 没丢", blob.get("passToken") == "PT")
        check("没建临时文件", not (tmp / "mi.token.tmp").exists())


def test_login_failure_keeps_token():
    print("[4] 换票失败：保留 token、说明原因")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "mi.token").write_text(json.dumps(
            {"deviceId": "b" * 32, "userId": "42", "passToken": "PT"}), encoding="utf-8")
        c = make_client(tmp)
        c._session = FakeSession(
            FakeResp(body="&&&START&&&" + json.dumps({"code": 70016, "desc": "登录验证失败"})))
        ok = asyncio.run(c.login_from_token())
        check("返回 False", ok is False)
        check("last_error 有具体原因", "70016" in c.last_error, c.last_error)
        check("token 文件还在", (tmp / "mi.token").exists())
        check("没有误判为已登录", c.mina is None)

    print("[5] 缓存票过期：自动刷新一次再取设备")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "mi.token").write_text(json.dumps(
            {"deviceId": "b" * 32, "userId": "42", "passToken": "PT",
             "micoapi": ["OLD", "OLDTOK"]}), encoding="utf-8")
        c = make_client(tmp)
        c._session = FakeSession(
            FakeResp(body=login_body()),
            FakeResp(body="", cookies={"serviceToken": FakeCookie("NEW")}),
        )
        mina = FakeMina(fail_times=1)          # 第一次 401，刷新后成功
        c._service = lambda account: mina      # type: ignore[assignment]
        ok = asyncio.run(c.login_from_token())
        check("刷新后登录成功", ok is True)
        blob = json.loads((tmp / "mi.token").read_text(encoding="utf-8"))
        check("serviceToken 已更新", blob["micoapi"][1] == "NEW", str(blob))
        check("设备列表读了两次", mina.calls == 2, str(mina.calls))


def test_adopt_token():
    print("[6] adopt_token：扫码后的落盘 + 换票")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        c = make_client(tmp)
        c._session = FakeSession(
            FakeResp(body=login_body()),
            FakeResp(body="", cookies={"serviceToken": FakeCookie("SVC")}),
        )
        asyncio.run(c.adopt_token({"deviceId": "c" * 32, "userId": "42",
                                   "passToken": "PT", "cUserId": "C9"}))
        blob = json.loads((tmp / "mi.token").read_text(encoding="utf-8"))
        check("cUserId 落盘", blob.get("cUserId") == "C9")
        check("micoapi 落盘", blob.get("micoapi") == ["SSEC", "SVC"])

    print("[7] adopt_token：换票失败抛 XiaomiError（界面能显示原因）")
    with tempfile.TemporaryDirectory() as d:
        c = make_client(Path(d))
        c._session = FakeSession(FakeResp(body="&&&START&&&" + json.dumps({"code": 1})))
        try:
            asyncio.run(c.adopt_token({"deviceId": "c" * 32, "userId": "42",
                                       "passToken": "PT"}))
            check("应抛 XiaomiError", False)
        except XiaomiError as exc:
            check("抛 XiaomiError 且带原因", "serviceToken" in str(exc), str(exc))


if __name__ == "__main__":
    test_exchange_ok()
    test_exchange_errors()
    test_login_from_token()
    test_login_failure_keeps_token()
    test_adopt_token()
    print("\n" + "=" * 42)
    print(f"通过 {PASS} 项，失败 {FAIL} 项")
    print("全部通过" if not FAIL else "有失败项")
    raise SystemExit(1 if FAIL else 0)
