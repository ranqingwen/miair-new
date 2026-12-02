"""界面自查：音箱卡片上的两个服务开关 + 设置页 + 系统页日志。

    python tests/shot_settings.py

需要先在 8095 端口起一份服务（数据目录随便，DLNA 关掉避免抢 1900）：
    MIAIR_DATA=/tmp/miair-shot MIAIR_ADMIN_USER=admin MIAIR_ADMIN_PASSWORD=test1234 \
    MIAIR_PORT=8095 MIAIR_STREAM_PORT=8096 MIAIR_DLNA=0 python -m app.main
"""

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8095"
OUT = Path("tests/.shots")

SPEAKER = {
    "id": "sp1", "device_id": "dev-1", "name": "客厅音响", "hardware": "L15A",
    "play_api": "music", "chunk_seconds": 20,
    "airplay_enabled": 1, "dlna_enabled": 1,
    "session": {"sid": "a", "kind": "dlna", "state": "playing", "paused": False,
                "position": 12.4, "segments_pushed": 5, "segments_missed": 0,
                "last_error": "", "uptime": 130.0, "pause_reason": "", "paused_at": 0},
}
DLNA = {
    "enabled": True, "port": 8200, "ssdp_port": 1900, "error": "",
    "ssdp": {"ok": True, "searches": 3, "devices": 1, "port": 1900, "error": ""},
    "devices": [{"speaker_id": "sp1", "friendly_name": "客厅音响 (DLNA)",
                 "state": "PLAYING", "udn": "uuid:sp1",
                 "desc_url": "http://192.168.23.250:8200/dlna/sp1/desc.xml"}],
}


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await b.new_context(viewport={"width": 1180, "height": 900})
        page = await ctx.new_page()
        await page.goto(BASE, wait_until="domcontentloaded")
        await page.fill("#login-user", "admin")
        await page.fill("#login-pass", "test1234")
        await page.click("#login-btn")
        await page.wait_for_selector("#shell:not([hidden])", timeout=10000)

        async def spk(route, request=None):
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"stream_base": "http://192.168.23.250:8096",
                                                 "speakers": [SPEAKER]}))

        async def dlna(route, request=None):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(DLNA))

        async def air(route, request=None):
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"receivers": [{"speaker_id": "sp1", "running": True}]}))

        await page.route("**/api/speakers", spk)
        await page.route("**/api/dlna", dlna)
        await page.route("**/api/airplay", air)
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_selector(".speaker", timeout=10000)
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "10-services-on.png"), full_page=True)

        info = await page.evaluate("""() => {
            const c = document.querySelector('.speaker');
            return {
                ap: c.querySelector('.ap').textContent,
                apOn: c.querySelector('.ap-switch').getAttribute('aria-checked'),
                dlna: c.querySelector('.dlna').textContent,
                dlnaOn: c.querySelector('.dlna-switch').getAttribute('aria-checked'),
                desc: c.querySelector('.desc-url').value,
                buttons: [...c.querySelectorAll('.row .btn')].map(b => b.textContent),
            };
        }""")
        print("card:", info)

        # 关掉 DLNA 的视觉状态
        DLNA["devices"] = []
        SPEAKER["dlna_enabled"] = 0
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_selector(".speaker", timeout=10000)
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(OUT / "11-services-off.png"), full_page=True)
        print("off:", await page.evaluate(
            "() => document.querySelector('.speaker .svc').innerText.replace(/\\n/g,' | ')"))

        # 设置页
        await page.click('#menu button[data-page="settings"]')
        await page.wait_for_selector("#settings-groups .card", timeout=10000)
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "12-settings.png"), full_page=True)
        print("settings groups:", await page.evaluate(
            "() => [...document.querySelectorAll('#settings-groups h3')].map(h => h.textContent)"))
        print("settings fields:", await page.evaluate(
            "() => document.querySelectorAll('#settings-groups [data-key]').length"))

        # 系统页 + 日志
        await page.click('#menu button[data-page="system"]')
        await page.wait_for_selector("#sys-kv .k", timeout=10000)
        await page.wait_for_timeout(900)
        await page.screenshot(path=str(OUT / "13-system-log.png"), full_page=True)
        print("log lines:", await page.evaluate(
            "() => document.querySelector('#sys-log').textContent.split('\\n').length"))

        await page.click("#btn-theme")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(OUT / "14-system-dark.png"))
        await b.close()


asyncio.run(main())
