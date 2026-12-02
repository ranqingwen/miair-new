"""用本机 Chrome 打开管理界面截图，检查亮/暗主题与关键元素是否错位。

用法：python tests/shot_ui.py [base_url]
"""

import asyncio
import sys
from pathlib import Path

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8090"
OUT = Path("tests/.shots")


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome", headless=True)
        ctx = await browser.new_context(viewport={"width": 1280, "height": 900},
                                        device_scale_factor=1)
        page = await ctx.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))

        await page.goto(BASE, wait_until="networkidle")
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "01-login.png"))
        print("login 截图完成")

        await page.fill("#login-user", "admin")
        await page.fill("#login-pass", "test1234")
        await page.click("#login-btn")
        await page.wait_for_selector("#shell:not([hidden])", timeout=8000)
        await page.wait_for_timeout(800)
        await page.screenshot(path=str(OUT / "02-speakers-light.png"))
        print("音箱页(亮)截图完成")

        # 暗色
        await page.click("#btn-theme")
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(OUT / "03-speakers-dark.png"))
        print("音箱页(暗)截图完成")

        for name in ("xiaomi", "account", "system"):
            await page.click(f'#menu button[data-page="{name}"]')
            await page.wait_for_timeout(700)
            await page.screenshot(path=str(OUT / f"04-{name}.png"))
            print(f"{name} 页截图完成")

        # 检查布局：侧边栏宽度、文字颜色与背景对比
        metrics = await page.evaluate("""() => {
            const sider = document.querySelector('.sider');
            const body = getComputedStyle(document.body);
            const card = document.querySelector('.card');
            const btn = document.querySelector('.btn');
            return {
              siderWidth: sider ? Math.round(sider.getBoundingClientRect().width) : -1,
              bodyBg: body.backgroundColor,
              bodyColor: body.color,
              cardBg: card ? getComputedStyle(card).backgroundColor : '',
              btnColor: btn ? getComputedStyle(btn).color : '',
              theme: document.documentElement.dataset.theme,
              scrollX: document.documentElement.scrollWidth > window.innerWidth,
            };
        }""")
        print("布局数据:", metrics)
        if errors:
            print("控制台错误:")
            for e in errors[:12]:
                print("  -", e)
        else:
            print("无控制台错误")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
