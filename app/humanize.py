"""拟人化模块 — 让对 MiMo 上游的请求尽量像真人浏览器操作，降低触发人机验证的概率。

⚠️ 仅供「自己的账号、自用、不外发」场景使用。

思路（按风控常见触发点排序）：
1. **浏览器指纹一致** — 请求头补齐真实浏览器才有的字段（sec-ch-ua / sec-fetch-* /
   Accept-Language / Priority 等）；同一份指纹对所有请求保持一致（UA 可用环境变量覆盖，
   默认沿用项目原有 Mac Chrome 指纹，避免与账号历史流量特征突变）。
2. **真人节奏** — 同一账号的上游对话请求串行化：一次只发一条；相邻两条之间保留
   随机间隔；发送前有随机「思考」延迟。消掉机器人式的秒连秒发（agent 循环尤其明显）。
3. **风控熔断** — 一旦响应里出现人机验证 / 风控 / 限流迹象，账号立刻进入冷却期，
   冷却期内不再打上游（继续打只会越打越黑），日志与接口都提示去网页端完成验证。
4. **杂项拟人** — 会话清理、凭证续期等「机器味重」的批量动作加随机停顿与冷却。

所有节奏参数都可用环境变量调整，整体可用 `MIMO_HUMANIZE=0` 关闭。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import threading
import time
from contextlib import asynccontextmanager

from .logging_setup import get_logger, trunc
from .paths import DATA_DIR, ensure_data_dir

logger = get_logger("humanize")

# ─── 环境变量配置（启动时读一次）─────────────────────────────

def _fenv(name: str, default: float) -> float:
    v = (os.getenv(name) or "").strip()
    try:
        return float(v) if v else default
    except ValueError:
        return default


def _benv(name: str, default: bool = True) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


# 默认 UA 与项目历史保持一致（Mac Chrome 143）；想完全对齐自己真实浏览器时用 MIMO_UA 覆盖
_DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")


class _Cfg:
    enabled: bool = _benv("MIMO_HUMANIZE", True)
    # 同账号相邻两次上游请求的最小/最大间隔（秒）。间隔 = 补齐最小间隔 + 随机抖动。
    min_gap: float = _fenv("MIMO_MIN_GAP", 1.2)
    max_gap: float = _fenv("MIMO_MAX_GAP", 3.5)
    # 发送前「思考」延迟范围（秒）；长问题会再加一点（上限 1.2s）。
    think_min: float = _fenv("MIMO_THINK_MIN", 0.25)
    think_max: float = _fenv("MIMO_THINK_MAX", 0.9)
    # 同账号最大并发上游请求数。真人一次只发一条，默认 1。
    max_concurrent: int = max(1, int(_fenv("MIMO_MAX_CONCURRENT", 1)))
    # 疑似人机验证/风控后的冷却时长（秒）
    cooldown_risk: float = _fenv("MIMO_COOLDOWN", 7200)
    # 429 限流后的冷却时长（秒）
    cooldown_rate: float = _fenv("MIMO_COOLDOWN_RATE", 900)
    # serviceToken 续期的最小间隔（秒），防 401 风暴式续期
    refresh_cooldown: float = _fenv("MIMO_REFRESH_COOLDOWN", 300)
    # 清理过期会话时相邻两次删除的间隔范围（秒）
    cleanup_gap_min: float = _fenv("MIMO_CLEANUP_GAP_MIN", 15)
    cleanup_gap_max: float = _fenv("MIMO_CLEANUP_GAP_MAX", 50)
    # 浏览器指纹覆盖项
    ua: str = (os.getenv("MIMO_UA") or _DEFAULT_UA).strip()
    accept_language: str = (os.getenv("MIMO_LANG") or "zh-CN,zh;q=0.9,en;q=0.8").strip()
    timezone: str = (os.getenv("MIMO_TIMEZONE") or "Asia/Shanghai").strip()
    # 上游代理（例 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080）。服务器与
    # 浏览器 IP 不一致是风控头号诱因；部署在服务器上时强烈建议指到自己常用的出口。
    proxy: str = (os.getenv("MIMO_PROXY") or "").strip()


_cfg = _Cfg()
_rng = random.Random()

# ─── 浏览器指纹（请求头）─────────────────────────────────────

_ORIGIN = "https://aistudio.xiaomimimo.com"
_REFERER = "https://aistudio.xiaomimimo.com/"


def _chrome_version(ua: str) -> str:
    m = re.search(r"Chrome/(\d+)", ua or "")
    return m.group(1) if m else "143"


def _platform_hint(ua: str) -> str:
    if "Windows" in (ua or ""):
        return '"Windows"'
    if "Linux" in (ua or "") or "X11" in (ua or ""):
        return '"Linux"'
    return '"macOS"'


def browser_headers(account=None) -> dict:
    """真实浏览器 fetch/XHR 风格的请求头。

    同一份 UA 对所有请求保持一致；sec-ch-ua 与 UA 的 Chrome 版本自动对齐。
    account 参数预留（暂不影响指纹），保证调用方签名统一。
    """
    v = _chrome_version(_cfg.ua)
    return {
        "Accept": "*/*",
        "Accept-Language": _cfg.accept_language,
        "Content-Type": "application/json",
        "Origin": _ORIGIN,
        "Referer": _REFERER,
        "User-Agent": _cfg.ua,
        "sec-ch-ua": f'"Google Chrome";v="{v}", "Chromium";v="{v}", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": _platform_hint(_cfg.ua),
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "Priority": "u=1, i",
        "x-timezone": _cfg.timezone,
    }


def proxies_arg():
    """httpx.AsyncClient 的 proxies 参数；未配置 MIMO_PROXY 返回 None。"""
    if not _cfg.proxy:
        return None
    return {"http://": _cfg.proxy, "https://": _cfg.proxy}


# ─── 真人节奏（串行化 + 间隔 + 思考延迟）───────────────────────

_pace_lock = threading.Lock()
_pace_locks: dict = {}      # uid -> asyncio.Lock（只负责“间隔”计算）
_last_start: dict = {}      # uid -> 上一次上游请求开始的 monotonic 时间
_sems: dict = {}            # uid -> asyncio.Semaphore（负责“并发上限”）


def _uid(account) -> str:
    return ((getattr(account, "user_id", "") or "")
            or (getattr(account, "xiaomichatbot_ph", "") or "")
            or "default")


@asynccontextmanager
async def paced(account, internal: bool = False):
    """同账号请求节奏闸门。

    - 并发名额（默认 1）在整个上游调用期间持有：真人一次只聊一条；
    - 相邻请求开始时间保持 min_gap 以上，并叠加随机抖动；
    - internal=True（预热块/摘要/探活等内部调用）只做串行化，不卡最小间隔。
    """
    if not _cfg.enabled:
        yield
        return
    uid = _uid(account)
    with _pace_lock:
        sem = _sems.get(uid)
        if sem is None:
            sem = _sems[uid] = asyncio.Semaphore(_cfg.max_concurrent)
        lock = _pace_locks.setdefault(uid, asyncio.Lock())
    async with sem:
        async with lock:
            if internal:
                wait = _rng.uniform(0.05, 0.3)
            else:
                since = time.monotonic() - _last_start.get(uid, 0.0)
                wait = max(0.0, _cfg.min_gap - since)
                if _cfg.max_gap > _cfg.min_gap:
                    wait += _rng.uniform(0.0, _cfg.max_gap - _cfg.min_gap)
            if wait > 0:
                await asyncio.sleep(wait)
            _last_start[uid] = time.monotonic()
        yield


async def think(account, nchars: int = 0, internal: bool = False):
    """发送前的随机「思考」延迟：真人看完上下文再发，不会 0 秒连发。"""
    if not _cfg.enabled:
        return
    if internal:
        await asyncio.sleep(_rng.uniform(0.03, 0.15))
        return
    base = _rng.uniform(_cfg.think_min, _cfg.think_max)
    extra = min(1.2, max(0.0, (nchars or 0)) / 1500.0 * 0.9)  # 长问题多想一会儿
    await asyncio.sleep(base + extra)


def cleanup_gap() -> float:
    """清理会话时相邻删除之间的随机停顿（真人不会一秒删十条）。"""
    if not _cfg.enabled:
        return 10.0
    return _rng.uniform(_cfg.cleanup_gap_min, _cfg.cleanup_gap_max)


async def poll_gap() -> float:
    """TTS/ASR 轮询间隔加抖动（原固定 1s 太机械）。"""
    if not _cfg.enabled:
        return 1.0
    return _rng.uniform(1.0, 1.8)


# ─── 凭证续期冷却 ────────────────────────────────────────────

_refresh_lock = threading.Lock()
_last_refresh: dict = {}    # uid -> monotonic


def refresh_ok(account) -> bool:
    """续期是否被允许（防 401 风暴式重放 serviceLogin）。"""
    uid = _uid(account)
    with _refresh_lock:
        last = _last_refresh.get(uid, 0.0)
        return (time.monotonic() - last) >= _cfg.refresh_cooldown


async def refresh_delay():
    """续期请求前的随机停顿（浏览器重登前也有用户操作间隙）。"""
    if _cfg.enabled:
        await asyncio.sleep(_rng.uniform(0.8, 2.5))


def refresh_done(account):
    with _refresh_lock:
        _last_refresh[_uid(account)] = time.monotonic()


# ─── 风控熔断 ────────────────────────────────────────────────

class RiskControlError(Exception):
    """疑似触发上游人机验证/风控/限流：账号已进入冷却，冷却期内不再打上游。"""

    def __init__(self, status_code: int, response_body: str = "",
                 kind: str = "risk", cooldown_seconds: int = 0):
        self.status_code = int(status_code or 403)
        self.response_body = response_body or ""
        self.kind = kind
        self.cooldown_seconds = int(cooldown_seconds)
        super().__init__(
            f"MiMo risk control ({kind}) HTTP {self.status_code}: {(response_body or '')[:200]}"
        )


# 只在「错误路径」做文本匹配（非 200 响应体 / SSE event:error），不会碰到模型正文。
_RISK_PATTERNS = (
    r"人机验证", r"验证码", r"安全验证", r"身份验证", r"风控", r"滑块验证",
    r"captcha", r"verify", r"verification", r"risk\s?control",
    r"请完成验证", r"行为异常", r"操作异常", r"安全拦截",
)


def detect_risk(status_code: int, body: str):
    """识别风控迹象。返回 None / 'rate' / 'risk'。"""
    status_code = int(status_code or 0)
    text = body or ""
    if status_code == 429:
        return "rate"
    if text and re.search("|".join(_RISK_PATTERNS), text, re.I):
        return "risk"
    return None


RISK_FILE = DATA_DIR / "risk_control.json"


class RiskGuard:
    """按账号记录冷却期（持久化到 data/risk_control.json，重启不丢）。"""

    def __init__(self):
        ensure_data_dir()
        self._lock = threading.RLock()
        self._store: dict = {}
        self._load()

    def _load(self):
        try:
            if RISK_FILE.exists():
                data = json.loads(RISK_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._store = data
        except Exception as e:
            logger.warning("[风控] 读取冷却记录失败: %s", e)
        self._prune()

    def _prune(self):
        now = time.time()
        for uid in list(self._store):
            v = self._store.get(uid) or {}
            if now >= float(v.get("until", 0) or 0):
                self._store.pop(uid, None)

    def _save(self):
        try:
            tmp = RISK_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._store, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(RISK_FILE)
        except Exception as e:
            logger.warning("[风控] 保存冷却记录失败: %s", e)

    def info(self, account) -> dict | None:
        with self._lock:
            self._prune()
            v = self._store.get(_uid(account))
            if not v or time.time() >= float(v.get("until", 0) or 0):
                return None
            return dict(v)

    def is_cooling(self, account) -> bool:
        return self.info(account) is not None

    def check(self, account):
        """冷却期内抛 RiskControlError（fail fast，不再打上游）。"""
        info = self.info(account)
        if not info:
            return
        remain = max(0, float(info.get("until", 0) or 0) - time.time())
        label = "限流(429)" if info.get("kind") == "rate" else "人机验证/风控"
        raise RiskControlError(
            403,
            f"账号疑似触发{label}，已暂停使用 {info.get('cooldown_seconds', 0)} 秒"
            f"（剩余 {int(remain)} 秒）。请打开 https://aistudio.xiaomimimo.com 完成验证"
            f"（必要时退出重新登录），再到管理面板重新测试/导入该账号。",
            kind=info.get("kind", "risk"),
            cooldown_seconds=info.get("cooldown_seconds", 0),
        )

    def report(self, account, status_code: int, body: str) -> bool:
        """检测风控迹象；命中则记录冷却并返回 True。调用方据此熔断。"""
        kind = detect_risk(status_code, body)
        if not kind:
            return False
        cooldown = _cfg.cooldown_rate if kind == "rate" else _cfg.cooldown_risk
        uid = _uid(account)
        with self._lock:
            self._store[uid] = {
                "until": time.time() + cooldown,
                "cooldown_seconds": int(cooldown),
                "kind": kind,
                "reason": trunc(body or "", 200),
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._save()
        label = "限流(429/频率)" if kind == "rate" else "人机验证/风控"
        logger.warning("[风控] 账号 user_id=%s 疑似触发%s，冷却 %.0f 分钟。响应: %s",
                       uid, label, cooldown / 60.0, trunc(body or "", 200))
        return True

    def clear(self, account):
        """验证通过/重新导入后解除冷却。"""
        uid = _uid(account)
        with self._lock:
            if self._store.pop(uid, None) is not None:
                self._save()
                logger.info("[风控] 账号 user_id=%s 冷却已解除", uid)


guard = RiskGuard()


def is_cooling(account) -> bool:
    return guard.is_cooling(account)
