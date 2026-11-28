"""一键登录导入 — 受控浏览器登录小米账号，自动抓会话 Cookie 导入 MiMo2API。

解决网页面板读不到跨域 HttpOnly Cookie 的问题：用 Playwright 弹出「真·小米登录页」，
你自己登录后，从浏览器上下文里抓 serviceToken / passToken 等会话 Cookie，写进账号配置。

用法（本地运行，会弹出浏览器窗口）：
    python -m app.login_capture

集成到 web 面板：可在管理后台加一个「一键登录导入」按钮，后端调用 capture_and_import()。
（注意：headed 浏览器需要本机有显示环境，远程服务器请在本地跑或用 X11/VNC。）

⚠️ 仅用于「自己的账号、自用」。这里打开的是真·小米登录页（非钓鱼假页），
   登录后抓的是你自己会话的 Cookie；不要用于获取他人凭证或转售，风险自负。
"""

from __future__ import annotations
import asyncio
import time
from typing import Optional

# 从这里进入会自动跳转小米统一登录，登录后回到 aistudio，两个域的 Cookie 都会种下
LOGIN_ENTRY = "https://aistudio.xiaomimimo.com/"
WAIT_LOGIN_SEC = 180          # 等你登录的最长时间（秒）
POLL_INTERVAL = 2             # 轮询间隔

_NEED = ("serviceToken", "userId", "xiaomichatbot_ph", "passToken", "cUserId")


def _pick(cookies: list) -> dict:
    """把 Playwright cookie 列表压成 {name: value}。"""
    return {c.get("name"): c.get("value", "") for c in cookies}


async def capture_and_import(config_manager) -> bool:
    """弹出浏览器登录小米 → 抓 Cookie → 写入 config_manager。成功 True。"""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("缺少 playwright：请先 `pip install playwright && playwright install chromium`")
        return False

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)   # 必须有头，才能手动登录
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(LOGIN_ENTRY)
        print("[LoginCapture] 请在弹出的浏览器里登录你的小米账号……")

        deadline = time.time() + WAIT_LOGIN_SEC
        captured = {}
        while time.time() < deadline:
            cookies = _pick(await ctx.cookies())
            if "serviceToken" in cookies:
                captured = cookies
                break
            await asyncio.sleep(POLL_INTERVAL)

        # 再抓一次全量（含 account.xiaomi.com 的 passToken / cUserId）
        if not captured:
            captured = _pick(await ctx.cookies())
        await browser.close()

    if "serviceToken" not in captured:
        print("[LoginCapture] 未检测到 serviceToken（可能未登录成功/超时），未导入")
        return False

    from .config import MimoAccount
    acc = MimoAccount(
        service_token=captured.get("serviceToken", ""),
        user_id=captured.get("userId", ""),
        xiaomichatbot_ph=captured.get("xiaomichatbot_ph", ""),
        pass_token=captured.get("passToken", ""),
        c_user_id=captured.get("cUserId", ""),
        login_time=time.strftime("%Y-%m-%d %H:%M:%S"),
        is_valid=True,
    )
    if not acc.service_token:
        print("[LoginCapture] serviceToken 为空，导入失败")
        return False

    # 按 user_id 去重 upsert
    cfg = config_manager.config
    replaced = False
    for i, old in enumerate(cfg.mimo_accounts):
        if old.user_id and old.user_id == acc.user_id:
            cfg.mimo_accounts[i] = acc
            replaced = True
            break
    if not replaced:
        cfg.mimo_accounts.append(acc)

    try:
        config_manager.save()
    except Exception as e:
        print(f"[LoginCapture] 保存配置失败: {e}")
        return False

    got = [n for n in _NEED if captured.get(n)]
    print(f"[LoginCapture] ✅ 导入成功 user_id={acc.user_id}；已捕获: {', '.join(got)}")
    return True


if __name__ == "__main__":
    from .config import config_manager
    asyncio.run(capture_and_import(config_manager))
