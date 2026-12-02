"""用拦截响应验证「播放中 / 已暂停 / 空闲」三种状态下卡片的渲染与按钮可用性。"""

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8090"
OUT = Path("tests/.shots")


def payload(session):
    return {
        "stream_base": "http://192.168.1.10:8091",
        "speakers": [{
            "id": "sp1", "device_id": "dev-1", "name": "客厅音响",
            "hardware": "L15A", "play_api": "music", "chunk_seconds": 20,
            "session": session,
        }],
    }


PLAYING = {"sid": "a", "kind": "pcm", "state": "playing", "paused": False,
           "position": 12.4, "segments_pushed": 5, "segments_missed": 0,
           "last_error": "", "uptime": 130.0, "pause_reason": "", "paused_at": 0}
PAUSED = {**PLAYING, "state": "paused", "paused": True, "pause_mode": "native",
          "pause_reason": "断流 0.9s", "paused_at": 0, "position": 12.4}
PAUSED_STOP = {**PAUSED, "pause_mode": "stop", "pause_reason": "断流 1.0s"}
IDLE = None


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await b.new_context(viewport={"width": 1100, "height": 620})
        page = await ctx.new_page()
        await page.goto(BASE, wait_until="domcontentloaded")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(OUT / "00-login.png"))
        await page.fill("#login-user", "admin")
        await page.fill("#login-pass", "test1234")
        await page.click("#login-btn")
        await page.wait_for_selector("#shell:not([hidden])", timeout=8000)

        dlna = {"state": "STOPPED"}

        async def dlna_handler(route, request=None):
            body = json.dumps({
                "enabled": True, "port": 8200, "ssdp_port": 1900, "error": "",
                "ssdp": {"ok": True, "searches": 3, "devices": 1, "port": 1900, "error": ""},
                "devices": [{"speaker_id": "sp1", "friendly_name": "客厅音响",
                             "state": dlna["state"], "udn": "uuid:sp1",
                             "desc_url": "http://192.168.1.10:8200/dlna/sp1/desc.xml"}],
            })
            await route.fulfill(status=200, content_type="application/json", body=body)

        await page.route("**/api/dlna", dlna_handler)

        for name, sess in (("playing", PLAYING), ("paused", PAUSED),
                           ("paused-stop", PAUSED_STOP), ("idle", IDLE)):
            dlna["state"] = "STOPPED" if sess is None else ("PAUSED_PLAYBACK" if sess["paused"] else "PLAYING")
            body = json.dumps(payload(sess))

            async def handler(route, request=None, _body=body):
                await route.fulfill(status=200, content_type="application/json", body=_body)

            await page.route("**/api/speakers", handler)
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_selector(".speaker", timeout=8000)
            await page.wait_for_timeout(300)
            await page.screenshot(path=str(OUT / f"08-state-{name}.png"))
            info = await page.evaluate("""() => {
                const c = document.querySelector('.speaker');
                const t = c.querySelector('.tag');
                const btn = (s) => { const b = c.querySelector(s); return b.disabled ? '禁用' : '可点'; };
                return {tag: t.textContent, cls: t.className,
                        pos: c.querySelector('.pos').textContent,
                        seg: c.querySelector('.seg').textContent,
                        dlna: c.querySelector('.dlna').textContent,
                        pause: btn('.act-pause'), resume: btn('.act-resume'), stop: btn('.act-stop')};
            }""")
            print(f"{name:8s}", info)
            await page.unroute("**/api/speakers")

        # 暗色主题下再看一眼（卡片指标改成 2x2 后重点确认对比度）
        dlna["state"] = "PLAYING"
        body = json.dumps(payload(PLAYING))

        async def handler2(route, request=None, _body=body):
            await route.fulfill(status=200, content_type="application/json", body=_body)

        await page.route("**/api/speakers", handler2)
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_selector(".speaker", timeout=8000)
        await page.click("#btn-theme")
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "09-dark.png"))
        print("dark     screenshot ok")

        await b.close()


asyncio.run(main())
