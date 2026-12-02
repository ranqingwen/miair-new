#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小米音箱「文件式推送」行为探针 (Xiaomi Speaker File-Push Probe)

用途：在写自己的播桥库之前，先用真机回答 4 个决定架构的问题：

  1. fast      —— 给一个完整 MP3（Content-Length 正确）时，音箱多久开始出声？
  2. pseudo    —— 声明 Content-Length = 整个文件大小，但按实时速率慢喂（伪有限长直播），
                  音箱会不会提前开始播放？预读多少字节？
  3. enqueue   —— player_play_music 的 play_behavior 支持 REPLACE_ENQUEUE / APPEND 吗？
                  支持的话就能做到「无缝分段链」，这是最理想的分段方案。
  4. gap       —— 只能 REPLACE_ALL 时，在上一段快播完时切到下一段，静音窗口有多长？

依赖：aiohttp、miservice（与 miair / xiaogpt 同一个环境即可）

环境变量：
  MI_USER / MI_PASS          小米账号（首次需要）
  MI_TOKEN_STORE             可选，默认 ~/.mi.token

示例：
  export MI_USER=xxx MI_PASS=yyy
  python probe_xiaomi_player.py --device 次卧 --a a.mp3 --b b.mp3 --dur-a 180 --dur-b 180
  python probe_xiaomi_player.py --device 次卧 --a a.mp3 --test pseudo --url-host 192.168.23.250
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------- 本地文件服务器


class _FileState:
    def __init__(self, path: Path, rate: int | None):
        self.path = path
        self.size = path.stat().st_size
        self.rate = rate  # bytes/s，None = 不限速
        self.first_request_at: float | None = None
        self.first_byte_at: float | None = None
        self.sent = 0
        self.requests: list[dict] = []
        self.lock = threading.Lock()


FILES: dict[str, _FileState] = {}
T0 = time.time()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 静音默认日志
        pass

    def _state(self) -> _FileState | None:
        key = self.path.split("?")[0].lstrip("/")
        return FILES.get(key)

    def _begin(self) -> None:
        st = self._state()
        if st is None:
            return
        with st.lock:
            if st.first_request_at is None:
                st.first_request_at = time.time()
            st.requests.append(
                {
                    "t": round(time.time() - T0, 2),
                    "method": self.command,
                    "range": self.headers.get("Range"),
                    "ua": (self.headers.get("User-Agent") or "")[:60],
                }
            )

    def do_HEAD(self):
        st = self._state()
        if st is None:
            self.send_error(404)
            return
        self._begin()
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(st.size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        st = self._state()
        if st is None:
            self.send_error(404)
            return
        self._begin()

        start, end, status = 0, st.size - 1, 200
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes="):
            part = rng[6:].split(",")[0]
            a, _, b = part.partition("-")
            if a.strip().isdigit():
                start = int(a)
            if b.strip().isdigit():
                end = min(int(b), st.size - 1)
            status = 206 if (start or b.strip()) else 200

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{st.size}")
        self.end_headers()

        chunk = 8192
        pace_start = time.time()
        sent_here = 0
        try:
            with open(st.path, "rb") as f:
                f.seek(start)
                while sent_here < length:
                    n = min(chunk, length - sent_here)
                    data = f.read(n)
                    if not data:
                        break
                    self.wfile.write(data)
                    self.wfile.flush()
                    sent_here += len(data)
                    with st.lock:
                        if st.first_byte_at is None:
                            st.first_byte_at = time.time()
                        st.sent += len(data)
                    if st.rate:
                        # 按实时速率节流：使「已发出字节 / 速率」落后于真实时间
                        ahead = sent_here / st.rate - (time.time() - pace_start)
                        if ahead > 0:
                            time.sleep(min(ahead, 0.5))
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_server(host: str, port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.23.1", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------- MiNA 调用


def music_payload(url: str, audio_id: str, behavior: str) -> dict:
    music = {
        "payload": {
            "audio_type": "",
            "audio_items": [
                {
                    "item_id": {
                        "audio_id": audio_id,
                        "cp": {
                            "album_id": "-1",
                            "episode_index": 0,
                            "id": "355454500",
                            "name": "probe",
                        },
                    },
                    "stream": {"url": url},
                }
            ],
            "list_params": {
                "listId": "-1",
                "loadmore_offset": 0,
                "origin": "xiaowei",
                "type": "MUSIC",
            },
        },
        "play_behavior": behavior,
    }
    return {"startaudioid": audio_id, "music": json.dumps(music)}


async def play(mina, dev: str, url: str, audio_id: str, behavior: str = "REPLACE_ALL"):
    r = await mina.ubus_request(
        dev, "player_play_music", "mediaplayer", music_payload(url, audio_id, behavior)
    )
    return r


async def play_url(mina, dev: str, url: str, typ: int = 2):
    return await mina.ubus_request(
        dev, "player_play_url", "mediaplayer", {"url": url, "type": typ, "media": "app_ios"}
    )


async def status(mina, dev: str) -> dict:
    r = await mina.ubus_request(dev, "player_get_play_status", "mediaplayer", {"media": "app_ios"})
    data = (r or {}).get("data") or {}
    raw = data.get("info")
    if not raw:
        return {"status": 0, "volume": 0, "raw": None}
    try:
        info = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {"status": 0, "volume": 0, "raw": raw}
    out = {
        "status": info.get("status", 0),
        "volume": info.get("volume", 0),
        "raw": info,
    }
    detail = info.get("play_song_detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except Exception:
            detail = None
    if isinstance(detail, dict):
        for k in ("audio_id", "position", "duration", "track_id"):
            if k in detail:
                out[k] = detail[k]
    return out


class Watch:
    """后台轮询播放状态，记录每次状态变化，用于算「出声延迟」「静音窗口」。"""

    def __init__(self, mina, dev: str, interval: float = 0.25):
        self.mina, self.dev, self.interval = mina, dev, interval
        self.events: list[tuple[float, int, dict]] = []
        self.task: asyncio.Task | None = None
        self._stop = False

    async def _run(self):
        last = None
        while not self._stop:
            try:
                st = await status(self.mina, self.dev)
            except Exception as e:  # 云接口偶发 3012，跳过
                st = {"status": -1, "err": str(e)[:40]}
            key = st.get("status")
            if key != last:
                self.events.append((time.time(), key, st))
                last = key
            await asyncio.sleep(self.interval)

    def start(self):
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        self._stop = True
        if self.task:
            await self.task

    def first(self, pred) -> tuple[float, dict] | None:
        for t, s, st in self.events:
            if pred(s, st):
                return t, st
        return None


# ---------------------------------------------------------------- 各测试


def _t() -> str:
    return time.strftime("%H:%M:%S")


async def test_fast(mina, dev, url_a, dur_a):
    print(f"\n=== [1] fast 对照：完整 MP3，不限速 ===")
    w = Watch(mina, dev)
    w.start()
    t0 = time.time()
    await play(mina, dev, url_a, "1111111111111111111")
    await asyncio.sleep(min(dur_a, 15) if dur_a else 12)
    await w.stop()
    st = FILES.get("a.mp3")
    print(f"  下发后首次 HTTP 请求: {(st.first_request_at - t0):.2f}s" if st and st.first_request_at else "  未收到 HTTP 请求")
    hit = w.first(lambda s, st: s == 1)
    print(f"  状态变为 playing: {(hit[0] - t0):.2f}s" if hit else "  状态未变为 playing")
    print(f"  日志: {[(round(t - t0, 2), s) for t, s, _ in w.events]}")


async def test_pseudo(mina, dev, url_a, dur_a, rate):
    print(f"\n=== [2] pseudo：声明 Content-Length={FILES['a.mp3'].size}，按 {rate} B/s 慢喂 ===")
    FILES["a.mp3"].rate = rate
    FILES["a.mp3"].first_request_at = None
    FILES["a.mp3"].first_byte_at = None
    FILES["a.mp3"].sent = 0
    w = Watch(mina, dev)
    w.start()
    t0 = time.time()
    await play(mina, dev, url_a, "1111111111111111111")
    for _ in range(6):
        await asyncio.sleep(2)
        st = FILES["a.mp3"]
        print(
            f"  +{time.time() - t0:5.1f}s 已发 {st.sent / 1024:8.1f} KB "
            f"(实时的 {st.sent / max(rate, 1):5.1f}s)  状态={w.events[-1][1] if w.events else '?'}"
        )
    await w.stop()
    FILES["a.mp3"].rate = None
    st = FILES["a.mp3"]
    hit = w.first(lambda s, st: s == 1)
    if hit:
        print(f"  >>> 出声延迟 {(hit[0] - t0):.2f}s（若 <3s，说明伪有限长方案可行）")
    else:
        print("  >>> 12s 内未开始播放：ROM 在等整个文件下完，伪有限长方案不可用")
    if st.first_request_at:
        print(f"  >>> 首请求延迟 {st.first_request_at - t0:.2f}s，预读 {st.sent / 1024:.0f} KB")


async def test_behavior(mina, dev, url_a, url_b, behavior, dur_a):
    print(f"\n=== play_behavior={behavior} ===")
    w = Watch(mina, dev)
    w.start()
    await play(mina, dev, url_a, "1111111111111111111")
    await asyncio.sleep(3)
    before = await status(mina, dev)
    r = await play(mina, dev, url_b, "2222222222222222222", behavior)
    print(f"  入队回执: code={(r or {}).get('code')} msg={str((r or {}).get('message'))[:50]}")
    await asyncio.sleep(1.0)
    after = await status(mina, dev)
    print(
        f"  入队前 status={before.get('status')} audio_id={before.get('audio_id')} -> "
        f"入队后 status={after.get('status')} audio_id={after.get('audio_id')}"
    )
    await asyncio.sleep(min(dur_a, 20) if dur_a else 15)
    await w.stop()
    print(f"  状态时间线: {[(round(t - w.events[0][0], 1), s) for t, s, _ in w.events]}")


async def test_gap(mina, dev, url_a, url_b, dur_a):
    print(f"\n=== [4] gap：A 播到 {dur_a - 1.0:.1f}s 时 REPLACE_ALL 切 B，测静音窗口 ===")
    w = Watch(mina, dev, interval=0.15)
    w.start()
    t0 = time.time()
    await play(mina, dev, url_a, "1111111111111111111")
    await asyncio.sleep(max(1.0, dur_a - 1.0))
    t_switch = time.time()
    await play(mina, dev, url_b, "2222222222222222222")
    await asyncio.sleep(6)
    await w.stop()
    st = FILES.get("b.mp3")
    resume = st.first_byte_at if st else None
    print(f"  切换到下一段后首次收到 HTTP 请求: {(st.first_request_at - t_switch):.2f}s" if st and st.first_request_at else "  下一段未被请求")
    print(f"  从切换到实际开始发字节: {(resume - t_switch):.2f}s" if resume else "  ")
    print(f"  状态时间线: {[(round(t - t0, 1), s) for t, s, _ in w.events]}")


# ---------------------------------------------------------------- main


async def amain(args):
    import aiohttp
    from miservice import MiAccount, MiNAService

    user = os.getenv("MI_USER") or args.user
    pwd = os.getenv("MI_PASS") or args.password
    if not user or not pwd:
        sys.exit("缺少小米账号：export MI_USER=... MI_PASS=...")

    a = Path(args.a).resolve()
    b = Path(args.b).resolve() if args.b else a
    if not a.exists():
        sys.exit(f"找不到文件: {a}")

    host = args.url_host or lan_ip()
    rate = args.rate or 16000

    FILES["a.mp3"] = _FileState(a, None)
    FILES["b.mp3"] = _FileState(b, None)
    srv = start_server("0.0.0.0", args.port)
    url_a = f"http://{host}:{args.port}/a.mp3"
    url_b = f"http://{host}:{args.port}/b.mp3"
    print(f"本地文件服务器: {url_a}  ({FILES['a.mp3'].size} bytes)")
    print(f"                {url_b}  ({FILES['b.mp3'].size} bytes)")

    token = os.getenv("MI_TOKEN_STORE") or str(Path.home() / ".mi.token")
    async with aiohttp.ClientSession() as session:
        account = MiAccount(session, user, pwd, token)
        await account.login("micoapi")
        mina = MiNAService(account)

        dev = args.device_id
        if not dev:
            devices = await mina.device_list() or []
            cands = [
                d for d in devices
                if args.device in (d.get("name") or "") or args.device in (d.get("alias") or "")
            ]
            if not cands:
                print("设备列表:", [(d.get("name"), d.get("hardware")) for d in devices])
                sys.exit(f"没匹配到设备: {args.device}")
            dev = cands[0]["deviceID"]
            print(f"目标设备: {cands[0].get('name')}  hardware={cands[0].get('hardware')}")

        tests = args.test or ["fast", "pseudo", "enqueue", "append", "gap"]
        if "fast" in tests:
            await test_fast(mina, dev, url_a, args.dur_a)
        if "pseudo" in tests:
            await test_pseudo(mina, dev, url_a, args.dur_a, rate)
        if "enqueue" in tests:
            await test_behavior(mina, dev, url_a, url_b, "REPLACE_ENQUEUE", args.dur_a)
        if "append" in tests:
            await test_behavior(mina, dev, url_a, url_b, "APPEND", args.dur_a)
        if "gap" in tests and args.dur_a > 2:
            await test_gap(mina, dev, url_a, url_b, args.dur_a)

        print("\n=== 请求记录 ===")
        for k, st in FILES.items():
            print(f"  {k}: {st.requests}")

    srv.shutdown()
    print("\n结论怎么读：")
    print("  · fast 出声 <2s → 完整文件直链是可行基线")
    print("  · pseudo 出声 <3s 且预读有限 → 伪有限长直播可行（低延迟 + 极少边界）")
    print("  · REPLACE_ENQUEUE 回执 code=0 且状态不中断 → 分段链可无缝，首选")
    print("  · gap >0.4s 且只支持 REPLACE_ALL → 段长必须拉长（≥30s），延迟不可压")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--device", default="", help="设备名关键字")
    p.add_argument("--device-id", default="", help="直接指定 deviceID")
    p.add_argument("--a", required=True, help="第一个 mp3 文件")
    p.add_argument("--b", default="", help="第二个 mp3 文件")
    p.add_argument("--dur-a", type=float, default=0, help="A 的时长（秒），用于 gap 测试")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--url-host", default="", help="音箱能访问到的本机 IP")
    p.add_argument("--rate", type=int, default=0, help="pseudo 测试的喂流速率 B/s，默认 16000")
    p.add_argument("--test", nargs="*", choices=["fast", "pseudo", "enqueue", "append", "gap"])
    p.add_argument("--user", default="")
    p.add_argument("--password", default="")
    args = p.parse_args()
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
