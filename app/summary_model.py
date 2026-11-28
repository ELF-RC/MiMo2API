"""摘要模型调用器 — 滚动摘要/上下文压缩时生成摘要。

优先用管理页配置的「摘要模型」（OpenAI 兼容，URL+Key+模型名）；
若未配置（URL 或 model 为空），则回退用 MiMo 本身（client.call_api）。

这样用户可以：想省 MiMo 额度就配一个便宜/免费的对话模型跑摘要；
不配也能用（默认 MiMo）。
"""

from __future__ import annotations
import httpx

from .config import config_manager
from .logging_setup import get_logger

logger = get_logger("summary_model")

_TIMEOUT = 120.0


def _chat_url(base_or_full: str) -> str:
    """兼容「base url」和「完整 /chat/completions url」两种写法。"""
    u = (base_or_full or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        return u
    return u + "/chat/completions"


async def _call_external(cfg, prompt: str) -> str:
    """调用外部 OpenAI 兼容对话模型。"""
    headers = {"Content-Type": "application/json"}
    if cfg.summary_api_key:
        headers["Authorization"] = f"Bearer {cfg.summary_api_key}"
    payload = {
        "model": cfg.summary_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
    }
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.post(_chat_url(cfg.summary_api_url), headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()
    # 兼容 OpenAI 返回结构
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        # 尝试常见变体
        if isinstance(data, dict) and "output_text" in data:
            return data["output_text"]
        raise RuntimeError(f"摘要模型返回结构无法解析: {str(data)[:200]}")


def use_external() -> bool:
    """是否配置了外部摘要模型。"""
    cfg = config_manager.config
    return bool(cfg.summary_api_url and cfg.summary_model)


async def summarize(prompt: str, model: str, client) -> str:
    """生成摘要。配置了外部模型→用它；否则→MiMo（client.call_api）。"""
    cfg = config_manager.config
    if cfg.summary_api_url and cfg.summary_model:
        try:
            return await _call_external(cfg, prompt)
        except Exception as e:
            # 外部模型失败 → 兜底走 MiMo，保证摘要不中断
            logger.warning("[SummaryModel] 外部摘要模型失败(%s)，回退 MiMo", e)
    # MiMo 回退：复用现有 client（MimoClient.call_api 返回 4 元组）
    # internal=True：摘要属内部调用，只串行化、不卡真人节奏
    content, _, _, _, _ = await client.call_api(prompt, False, model, internal=True)
    return content
