"""账号会话续期 — 让 serviceToken 不再 24h 就失效。

原理（浏览器同款）：
  serviceToken 是短期凭证（约 24h）；浏览器靠 account.xiaomi.com 上的长期
  passToken 在过期前自动重登续期。本模块复刻该续期：当 serviceToken 过期或
  上游返回 401/403 时，用 pass_token 重放小米 serviceLogin，取回新 serviceToken。

⚠️ 仅用于「自己的账号、自用、不转售」场景。程序化访问网页服务可能违反服务方 ToS，风险自负。

续期请求细节（URL / sid / 响应解析）因小米接口而异，做了可配置：
  - 默认走 account.xiaomi.com 的 serviceLogin 形态；
  - 若默认不生效，请从浏览器 DevTools 抓一次「你账号的续期请求」，把 URL/参数填到环境变量。
"""

from __future__ import annotations
import os
import re
import time
import json
from typing import Optional

import httpx

from .logging_setup import get_logger
from .humanize import browser_headers, refresh_ok, refresh_delay, refresh_done

logger = get_logger("token_manager")

# 续期端点（可被环境变量覆盖）。默认小米账号 serviceLogin 形态。
REFRESH_URL = os.getenv(
    "MIMO_REFRESH_URL",
    "https://account.xiaomi.com/pass/serviceLogin",
)
# 服务 sid（aistudio.xiaomimimo.com 对应的 service id），可用环境变量覆盖。
REFRESH_SID = os.getenv("MIMO_REFRESH_SID", "mimo_ai_studio")
# 提前多久刷新（秒）：默认 serviceToken 用了 20h 就主动换新，留足余量。
REFRESH_BEFORE_SEC = int(os.getenv("MIMO_REFRESH_BEFORE_SEC", str(20 * 3600)))


def _headers() -> dict:
    """续期请求头：浏览器同款指纹；GET 请求不带 Content-Type。"""
    h = browser_headers(None)
    h.pop("Content-Type", None)
    return h


def _now() -> int:
    return int(time.time())


def is_expired(account) -> bool:
    """按 login_time 判断 serviceToken 是否临近过期（缺 login_time 视为不过期，交给 401 兜底）。"""
    lt = getattr(account, "login_time", "") or ""
    if not lt:
        return False
    try:
        # login_time 存 ISO 或时间戳都兼容
        if lt.isdigit():
            ts = int(lt)
        else:
            ts = int(time.mktime(time.strptime(lt[:19], "%Y-%m-%d %H:%M:%S")))
    except Exception:
        return False
    return (_now() - ts) >= REFRESH_BEFORE_SEC


def _extract_service_token(resp: httpx.Response) -> Optional[str]:
    """从续期响应里抠出新 serviceToken：依次尝试 Set-Cookie / Location / JSON 字段。"""
    # 1) Set-Cookie: serviceToken=...
    for k, v in resp.headers.items():
        if k.lower() == "set-cookie" and "servicetoken=" in v.lower():
            m = re.search(r"serviceToken=([^;]+)", v, re.I)
            if m:
                return m.group(1)
    # 2) Location 头里带 serviceToken=（重定向续期）
    loc = resp.headers.get("location") or resp.headers.get("Location") or ""
    m = re.search(r"serviceToken=([^&;]+)", loc, re.I)
    if m:
        return m.group(1)
    # 3) JSON body：常见 data.serviceToken / serviceToken
    try:
        d = resp.json()
        for path in (("data", "serviceToken"), ("serviceToken",), ("data", "ssecurity")):
            cur = d
            ok = True
            for key in path:
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, str) and len(cur) > 16 and "ssecurity" not in path:
                return cur
    except Exception:
        pass
    return None


async def refresh_account(account, config_manager=None) -> bool:
    """用 pass_token 续期 serviceToken。成功返回 True 并原地更新 account。

    account 需有：pass_token / c_user_id / user_id / xiaomichatbot_ph / service_token。

    拟人化：续期带冷却（防 401 风暴反复重放 serviceLogin）+ 请求前随机停顿。
    """
    pass_token = getattr(account, "pass_token", "") or ""
    if not pass_token:
        logger.warning("[TokenRefresh] 无 pass_token，无法自动续期；请补填长期续期凭证")
        return False

    if not refresh_ok(account):
        logger.warning("[TokenRefresh] 续期冷却中，跳过本次续期（防 401 风暴）")
        return False

    cookies = {
        "passToken": pass_token,
        "userId": getattr(account, "user_id", "") or "",
    }
    c_uid = getattr(account, "c_user_id", "") or ""
    if c_uid:
        cookies["cUserId"] = c_uid

    params = {"sid": REFRESH_SID, "_json": "true"}
    try:
        await refresh_delay()
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            resp = await client.get(
                REFRESH_URL, params=params, headers=_headers(), cookies=cookies
            )
            # serviceLogin 可能 302 跳到 location 再种 serviceToken
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location") or ""
                if loc:
                    resp = await client.get(loc, headers=_headers(), cookies=cookies)
            new_token = _extract_service_token(resp)
    except Exception as e:
        logger.error("[TokenRefresh] 续期请求失败: %s", e)
        return False

    if not new_token:
        logger.error("[TokenRefresh] 未能从续期响应取到 serviceToken（status=%s）；"
                     "请从浏览器 DevTools 抓你账号的续期请求，用 MIMO_REFRESH_URL/MIMO_REFRESH_SID 覆盖", resp.status_code)
        return False

    account.service_token = new_token
    account.login_time = time.strftime("%Y-%m-%d %H:%M:%S")
    refresh_done(account)
    if config_manager is not None:
        try:
            config_manager.save()
        except Exception:
            pass
    logger.info("[TokenRefresh] serviceToken 已续期")
    return True
