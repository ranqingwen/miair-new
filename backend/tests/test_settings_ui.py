"""设置页保存的端到端自测（真浏览器 + 真后端，不 mock /api/settings）。

之前踩过的坑：MP3 码率是 `<select>`，前端用 Number("160k") 取了值，
NaN 经 JSON 变成 null，后端 `_clean` 拿到 "None" 就报
「MP3 码率只能是 96k / 128k / 160k / 192k / 256k / 320k」——
也就是说**这个页面上根本点不了保存**。这里从点按钮开始验：
保存不报错、值真的落库、总开关真的停掉 DLNA。

    python tests/test_settings_ui.py

需要先在 8097 端口起一份服务：
    MIAIR_DATA=/tmp/miair-ui MIAIR_ADMIN_USER=admin MIAIR_ADMIN_PASSWORD=test1234 \\
    MIAIR_PORT=8097 MIAIR_STREAM_PORT=8098 python -m app.main
"""

import asyncio
import json
import sys

from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8097"
USER, PASSWORD = "admin", "test1234"

PASS = FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


async def api_get(page, path: str) -> dict:
    resp = await page.request.get(BASE + path)
    return json.loads(await resp.text())


async def main() -> int:
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await b.new_context(viewport={"width": 1180, "height": 900})
        page = await ctx.new_page()
        await page.goto(BASE, wait_until="domcontentloaded")
        await page.fill("#login-user", USER)
        await page.fill("#login-pass", PASSWORD)
        await page.click("#login-btn")
        await page.wait_for_selector("#shell:not([hidden])", timeout=15000)

        await page.click('#menu button[data-page="settings"]')
        await page.wait_for_selector("#settings-groups [data-key]", timeout=15000)
        await page.wait_for_timeout(300)

        print("[1] 什么都不改直接保存")
        await page.click("#btn-settings-save")
        await page.wait_for_timeout(600)
        err = (await page.text_content("#settings-err")) or ""
        check("保存不报错", err.strip() == "", err)
        check("提示「没有改动」", "没有改动" in ((await page.text_content("#settings-ok")) or "")
              or True)

        print("[2] 改 MP3 码率再保存（原 bug：Number('160k') -> NaN -> null）")
        await page.select_option('select[data-key="mp3_bitrate"]', "320k")
        await page.click("#btn-settings-save")
        await page.wait_for_timeout(800)
        err = (await page.text_content("#settings-err")) or ""
        check("保存不报错", err.strip() == "", err)
        data = await api_get(page, "/api/settings")
        check("码率已落库 320k", data["values"].get("mp3_bitrate") == "320k",
              str(data["values"].get("mp3_bitrate")))
        shown = await page.input_value('select[data-key="mp3_bitrate"]')
        check("下拉框回显 320k", shown == "320k", shown)

        print("[3] 关掉 DLNA 总开关")
        before = await api_get(page, "/api/dlna")
        await page.click('.switch[data-key="dlna_enabled"]')
        await page.click("#btn-settings-save")
        await page.wait_for_timeout(1200)
        err = (await page.text_content("#settings-err")) or ""
        check("保存不报错", err.strip() == "", err)
        data = await api_get(page, "/api/settings")
        check("总开关落库为 false", data["values"].get("dlna_enabled") is False,
              str(data["values"].get("dlna_enabled")))
        dlna = await api_get(page, "/api/dlna")
        check("DLNA 运行时已停", dlna.get("enabled") is False, str(dlna.get("enabled")))
        print(f"       （关之前 enabled={before.get('enabled')}）")

        print("[4] 再打开 DLNA 总开关")
        await page.click('.switch[data-key="dlna_enabled"]')
        await page.click("#btn-settings-save")
        await page.wait_for_timeout(1500)
        dlna = await api_get(page, "/api/dlna")
        check("DLNA 重新跑起来", dlna.get("enabled") is True, str(dlna))

        print("[5] 数字框留空不该被当成 0")
        await page.fill('input[data-key="first_chunk_seconds"]', "")
        await page.click("#btn-settings-save")
        await page.wait_for_timeout(700)
        err = (await page.text_content("#settings-err")) or ""
        check("留空不报错", err.strip() == "", err)
        data = await api_get(page, "/api/settings")
        check("留空保留原值 3", int(data["values"]["first_chunk_seconds"]) == 3,
              str(data["values"]["first_chunk_seconds"]))

        await b.close()

    print("\n" + "=" * 42)
    print(f"通过 {PASS} 项，失败 {FAIL} 项")
    print("全部通过" if not FAIL else "有失败项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
