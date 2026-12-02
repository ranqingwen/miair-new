"""生成 README 用的截图（docs/screenshots）。

    # 先起一份服务（数据目录随便，DLNA 关掉避免抢 1900）
    MIAIR_DATA=/tmp/miair-shot MIAIR_ADMIN_USER=admin MIAIR_ADMIN_PASSWORD=test1234 \
    MIAIR_PUBLIC_HOST=192.168.23.250 MIAIR_DLNA=0 python -m app.main
    # 再截
    python tests/shot_readme.py

截图里的对外地址统一是 192.168.23.250（README 的示例 IP），
音箱 / DLNA / 设备列表都用 route 拦截伪造，不需要真音箱、不需要小米账号。
"""

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8090"
OUT = Path(__file__).resolve().parents[2] / "docs" / "screenshots"
HOST = "192.168.23.250"

SPEAKERS = {
    "stream_base": f"http://{HOST}:8091",
    "speakers": [
        {
            "id": "sp1", "device_id": "dev-1", "name": "客厅音响", "hardware": "L15A",
            "play_api": "music", "chunk_seconds": 20,
            "airplay_enabled": 1, "dlna_enabled": 1,
            "session": {"sid": "a", "kind": "dlna", "state": "playing", "paused": False,
                        "position": 12.4, "segments_pushed": 5, "segments_missed": 0,
                        "last_error": "", "uptime": 130.0, "pause_reason": "", "paused_at": 0,
                        "interrupts": 1},
        },
        {
            "id": "sp2", "device_id": "dev-2", "name": "卧室音箱", "hardware": "X08C",
            "play_api": "music", "chunk_seconds": 30,
            "airplay_enabled": 1, "dlna_enabled": 1,
            "session": {"sid": "b", "kind": "pcm", "state": "paused", "paused": True,
                        "pause_mode": "native", "position": 48.0, "segments_pushed": 3,
                        "segments_missed": 0, "last_error": "", "uptime": 320.0,
                        "pause_reason": "断流 0.9s", "paused_at": 0, "interrupts": 0},
        },
    ],
}

AIRPLAY = {"receivers": [{"speaker_id": "sp1", "running": True},
                         {"speaker_id": "sp2", "running": True}]}

DLNA = {
    "enabled": True, "port": 8200, "ssdp_port": 1900, "error": "",
    "ssdp": {"ok": True, "searches": 7, "devices": 2, "port": 1900, "error": ""},
    "devices": [
        {"speaker_id": "sp1", "friendly_name": f"客厅音响 (DLNA)", "state": "PLAYING",
         "udn": "uuid:sp1", "desc_url": f"http://{HOST}:8200/dlna/sp1/desc.xml"},
        {"speaker_id": "sp2", "friendly_name": f"卧室音箱 (DLNA)", "state": "PAUSED_PLAYBACK",
         "udn": "uuid:sp2", "desc_url": f"http://{HOST}:8200/dlna/sp2/desc.xml"},
    ],
}

DEVICES = {"devices": [
    {"device_id": "dev-3", "name": "书房音箱", "hardware": "X10A", "model": "xiaomi.wifispeaker.x10a"},
    {"device_id": "dev-4", "name": "小爱触屏音箱", "hardware": "LX04", "model": "xiaomi.wifispeaker.lx04"},
]}

MI_STATUS = {"logged_in": True, "user_id": "1234567890"}

SYSTEM = {
    "version": "0.2.0", "public_host": HOST, "stream_base": f"http://{HOST}:8091",
    "ports": {"web": 8090, "stream": 8091}, "dlna_ssdp_port": 1900,
    "ffmpeg": {"found": True, "path": "/usr/bin/ffmpeg"},
    "airplay_enabled": True,
    "dlna": {"enabled": True, "port": 8200, "ssdp_port": 1900, "error": "",
             "ssdp": {"ok": True, "searches": 7, "devices": 2},
             "devices": [{"speaker_id": "sp1"}, {"speaker_id": "sp2"}]},
    "airplay": {"found": True, "binary": "/usr/bin/shairport-sync", "stdout_backend": True,
                "running": 2, "hint": ""},
    "xiaomi": {"logged_in": True, "has_token": True},
    "interrupt": {"enabled": True, "poll_sec": 1.5, "wait_sec": 5.0, "retries": 6},
    "speakers": 2,
    "settings": {"restart_needed": False},
}

LOGS = {"lines": [
    "14:56:00 INFO miair: 音频输出模型: 完整 MP3 文件（每段 ≤20s / 160k），不是 wav/mp3 直播流",
    "14:56:01 INFO miair.dlna: SSDP 已监听 1900（2 台设备）",
    "14:56:01 INFO miair: miair-new 已就绪，网页端口 8090，段文件端口 8091，DLNA 端口 8200",
    "14:57:12 INFO miair.airplay: 客厅音响 的接收器已启动（shairport-sync :7100）",
    "14:57:40 INFO miair.session: 会话 3f2a 输出: 完整 MP3 分片（每段最多 20s，160k）",
    "14:57:41 INFO miair.push: 段 g1-00000.mp3 已下发，等待音箱拉取",
    "14:57:41 INFO miair.files: 段 g1-00000.mp3 已开始拉流（Range: bytes=0-）",
    "14:58:00 INFO miair.push: 段 g1-00001.mp3 已下发，等待音箱拉取",
    "14:58:01 INFO miair.files: 段 g1-00001.mp3 已开始拉流",
    "14:59:30 INFO miair.dlna: 客厅音响 收到 SOAP Pause → PAUSED_PLAYBACK",
    "14:59:47 INFO miair.dlna: 客厅音响 收到 SOAP Play → PLAYING（从 78.4s 继续）",
    "15:00:02 WARNING miair.session: 音箱连续 2 次未在播放，判定被打断（等 5s 后从 96.2s 续播）",
    "15:00:08 INFO miair.push: 段 resume-01.mp3 已开始拉流 —— 续播成功",
]}

SETTINGS_EXTRA = {
    "readonly": {
        "version": "0.2.0",
        "public_host_running": HOST,
        "stream_base": f"http://{HOST}:8091",
        "web_port": 8090,
        "stream_port": 8091,
        "dlna_port": 8200,
        "ssdp_port": 1900,
        "admin_user_hint": "账号密码在「账号安全」里改",
    },
}


def mock(obj):
    async def handler(route, request=None):
        await route.fulfill(status=200, content_type="application/json",
                            body=json.dumps(obj, ensure_ascii=False))
    return handler


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await b.new_context(viewport={"width": 1180, "height": 800},
                                  device_scale_factor=2, locale="zh-CN")
        page = await ctx.new_page()
        await page.goto(BASE, wait_until="domcontentloaded")
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "login.png"))
        print("login ok")

        await page.fill("#login-user", "home")
        await page.fill("#login-pass", "test1234")
        await page.click("#login-btn")
        await page.wait_for_selector("#shell:not([hidden])", timeout=10000)

        await page.route("**/api/speakers", mock(SPEAKERS))
        await page.route("**/api/airplay", mock(AIRPLAY))
        await page.route("**/api/dlna", mock(DLNA))
        await page.route("**/api/devices", mock(DEVICES))
        await page.route("**/api/xiaomi/status", mock(MI_STATUS))
        await page.route("**/api/xiaomi/devices", mock(DEVICES))
        await page.route("**/api/speakers/*/volume", mock({"volume": 35}))
        await page.route("**/api/system/logs*", mock(LOGS))
        await page.route("**/api/system", mock(SYSTEM))
        await page.route("**/api/settings", mock({
            "values": {"public_host": HOST, "airplay_enabled": True, "dlna_enabled": True,
                       "dlna_name_suffix": " (DLNA)", "chunk_seconds": 20,
                       "first_chunk_seconds": 3, "mp3_bitrate": "160k", "pause_native": True,
                       "pause_silence_sec": 2.0, "pause_max_sec": 1800,
                       "interrupt_resume": True, "interrupt_wait_sec": 5.0,
                       "interrupt_retries": 6},
            "fields": [
                {"key": "public_host", "group": "网络", "label": "对外地址", "type": "text",
                 "scope": "restart", "placeholder": HOST,
                 "help": "音箱和控制点必须能直连这个地址。填宿主机的局域网 IP。"},
                {"key": "airplay_enabled", "group": "服务开关", "label": "AirPlay 总开关",
                 "type": "bool", "scope": "live", "help": "关掉后所有音箱的 AirPlay 接收器都会停止。"},
                {"key": "dlna_enabled", "group": "服务开关", "label": "DLNA 总开关",
                 "type": "bool", "scope": "live", "help": "关掉后所有 DLNA 控制点都看不到设备。"},
                {"key": "dlna_name_suffix", "group": "服务开关", "label": "DLNA 名称后缀",
                 "type": "text", "scope": "live", "placeholder": "（留空则与音箱同名）",
                 "help": "加在 DLNA 名称后面，方便和 AirPlay 那一份区分。"},
                {"key": "chunk_seconds", "group": "输出", "label": "默认每段时长（秒）",
                 "type": "int", "scope": "session", "min": 5, "max": 60,
                 "help": "只影响之后新添加的音箱。"},
                {"key": "first_chunk_seconds", "group": "输出", "label": "首段时长（秒）",
                 "type": "int", "scope": "session", "min": 1, "max": 15,
                 "help": "第一段故意做短，按下播放到出声的等待更短。"},
                {"key": "mp3_bitrate", "group": "输出", "label": "MP3 码率", "type": "select",
                 "scope": "session", "options": ["96k", "128k", "160k", "192k", "256k", "320k"],
                 "help": "160k 在这类小音箱上已经听不出差别。"},
                {"key": "pause_native", "group": "播放与暂停", "label": "优先用音箱原生暂停",
                 "type": "bool", "scope": "live", "help": "位置由音箱自己记住，恢复时原位接上。"},
                {"key": "pause_silence_sec", "group": "播放与暂停", "label": "静音判定秒数",
                 "type": "float", "scope": "live", "min": 0, "max": 15, "step": 0.5,
                 "help": "连续这么多秒没声音就让音箱停住。0 = 关闭自动暂停。"},
                {"key": "pause_max_sec", "group": "播放与暂停", "label": "暂停最长挂起（秒）",
                 "type": "int", "scope": "live", "min": 0, "max": 86400,
                 "help": "暂停超过这么久就放掉音箱（位置仍记着）。"},
                {"key": "interrupt_resume", "group": "打断续播", "label": "被打断后自动接上",
                 "type": "bool", "scope": "session",
                 "help": "小爱播天气、整点报时、闹钟会抢走播放器，说完自动从断点续上。"},
                {"key": "interrupt_wait_sec", "group": "打断续播", "label": "等它说完（秒）",
                 "type": "float", "scope": "session", "min": 1, "max": 60, "step": 0.5,
                 "help": "判定被打断后先等这么久再尝试续播。"},
                {"key": "interrupt_retries", "group": "打断续播", "label": "最多重试次数",
                 "type": "int", "scope": "session", "min": 0, "max": 20,
                 "help": "没接上就隔几秒再试。"},
            ],
            "groups": ["网络", "服务开关", "输出", "播放与暂停", "打断续播"],
            "restart_needed": False,
            **SETTINGS_EXTRA,
        }))

        # ---------------- 音箱页（亮）
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_selector(".speaker", timeout=10000)
        await page.wait_for_timeout(600)
        await page.screenshot(path=str(OUT / "speakers-light.png"))
        print("speakers-light ok")
        print("card:", await page.evaluate("""() => {
            const c = document.querySelector('.speaker');
            return {ap: c.querySelector('.ap').textContent,
                    dlna: c.querySelector('.dlna').textContent,
                    desc: c.querySelector('.desc-url').value,
                    foot: document.querySelector('#foot-host').textContent};
        }"""))

        # ---------------- 音箱页（暗）
        await page.click("#btn-theme")
        await page.wait_for_timeout(500)
        await page.screenshot(path=str(OUT / "speakers-dark.png"))
        print("speakers-dark ok")
        await page.click("#btn-theme")
        await page.wait_for_timeout(300)

        # ---------------- 暂停状态（只看第一张卡）
        paused = json.loads(json.dumps(SPEAKERS))
        paused["speakers"] = [paused["speakers"][1]]
        await page.unroute("**/api/speakers")
        await page.route("**/api/speakers", mock(paused))
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_selector(".speaker", timeout=10000)
        await page.wait_for_timeout(500)
        await page.screenshot(path=str(OUT / "state-paused.png"))
        print("state-paused ok")

        # ---------------- 设置页
        await page.click('#menu button[data-page="settings"]')
        await page.wait_for_selector("#settings-groups .card", timeout=10000)
        await page.wait_for_timeout(600)
        await page.screenshot(path=str(OUT / "settings.png"))
        print("settings ok")

        # ---------------- 系统状态 + 实时日志
        await page.click('#menu button[data-page="system"]')
        await page.wait_for_selector("#sys-kv .k", timeout=10000)
        await page.wait_for_timeout(1200)
        await page.screenshot(path=str(OUT / "system.png"))
        print("system ok")

        await b.close()


asyncio.run(main())
