import asyncio, sys
from pathlib import Path
from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8090"
OUT = Path("tests/.shots")

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await b.new_context(viewport={"width": 1280, "height": 900})
        pg = await ctx.new_page()
        await pg.goto(BASE, wait_until="networkidle")
        await pg.fill("#login-user", "admin"); await pg.fill("#login-pass", "test1234")
        await pg.click("#login-btn")
        await pg.wait_for_selector("#shell:not([hidden])", timeout=8000)
        await pg.wait_for_timeout(1200)
        await pg.screenshot(path=str(OUT / "05-cards-light.png"))
        # 展开一个「更多设置」
        await pg.evaluate("document.querySelector('.speaker details.more').open = true")
        await pg.wait_for_timeout(300)
        await pg.screenshot(path=str(OUT / "06-cards-open.png"))
        # 移动端宽度
        await pg.set_viewport_size({"width": 420, "height": 820})
        await pg.wait_for_timeout(400)
        await pg.screenshot(path=str(OUT / "07-mobile.png"))
        print("done")
        await b.close()

asyncio.run(main())
