"""滚动摘要 + AI 工具上下文压缩适配.

设计依据（调研 Operit / CherryStudio / 业界通用做法）:
- 通用压缩模式: [摘要] + 近期原文（旧消息压成摘要放前，近期原文在后）.
- Operit: 注入结构化"摘要分区"; CherryStudio: token 接近阈值时自动总结历史.
- 二者共同点: 客户端会把旧对话压成一个"摘要块"注入到消息头部.

因此本模块两条原则:
1. 【滚动摘要】需要更长上下文时，把旧段落压成摘要 + 近期原文逐字保留.
2. 【适配/避免双重压缩】若客户端(Operit/CherryStudio)已经注入了摘要块，
   就识别出来、不再重复压缩（否则双重有损，细节丢两次）；仅在仍超限时兜底再压.

摘要生成用 summary_model.summarize（配了外部模型用外部，否则 MiMo）。
"""

from __future__ import annotations
import re
from types import SimpleNamespace
from typing import List, Tuple

from .logging_setup import get_logger
from .summary_model import summarize

logger = get_logger("context_manager")

# ── 可调参数（滚动摘要）──
RECENT_KEEP = 8            # 近期保留的对话条数（逐字保留，不压缩）
TRIGGER_RATIO = 0.72       # 超过估算窗口的这个比例才触发压缩（给输出留余量）
WINDOW_TOKENS = 128000     # 估算的模型上下文窗口（用于判断是否需要压缩）

# 识别"摘要块"的关键词（客户端注入的 / 我们自己注入的都认）
_SUMMARY_MARKERS = (
    "摘要", "总结", "概要", "对话历史", "历史摘要", "之前的对话", "此前", "前面的对话",
    "conversation summary", "summary", "以下是.*对话", "以下是.*之前", "[summary]", "[摘要]",
    "之前提到", "先前", "previous conversation",
)


def _get(obj, key, default=""):
    """兼容 dict / Pydantic / SimpleNamespace 消息对象。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text_of(msg) -> str:
    c = _get(msg, "content", "")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return str(c)


def _rough_tokens(text: str) -> int:
    """粗估 token：中文约 1.6 字/token，英文约 4 字/token，取偏保守。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk / 1.6 + other / 4) + 1


def total_tokens(messages: List[dict]) -> int:
    return sum(_rough_tokens(_text_of(m)) for m in messages)


def detect_client_summary(messages: List[dict]) -> bool:
    """识别消息头部是否已存在客户端/历史注入的摘要块。

    判定：前 2 条里有 system/user 消息、含摘要关键词、且篇幅较长(>80字)——
    这符合 Operit/CherryStudio 注入摘要块的形态，避免把用户随口一句"总结一下"误判。
    """
    for msg in messages[:2]:
        role = _get(msg, "role", "")
        text = _text_of(msg)
        low = text.lower()
        if role in ("system", "user") and len(text) > 80:
            if any(m in low for m in _SUMMARY_MARKERS) or re.search(r"(summary|摘要|总结)", low):
                return True
    return False


def _format_for_summary(messages: List[dict]) -> str:
    """把待压缩的旧消息整理成便于摘要的纯文本。"""
    lines = []
    for m in messages:
        role = _get(m, "role", "?")
        text = _text_of(m).strip()
        if not text:
            continue
        lines.append(f"{role}: {text}")
    return "\n".join(lines)


_SUMMARY_PROMPT = (
    "把下面的对话历史压缩成一份简洁、信息完整的中文摘要（条目式）。\n"
    "必须保留：关键事实与结论、决定与待办、专有名词/数字/代码要点、用户偏好与约束。\n"
    "只输出摘要本身：不寒暄、不评论，不遗漏后续对话可能依赖的细节。\n\n对话历史：\n{body}"
)


async def rolling_compress(messages: List[dict], model: str, client) -> Tuple[List[dict], bool]:
    """滚动摘要：把旧段压成摘要 + 近期原文逐字保留。

    适配：若客户端已注入摘要块且未超限 → 原样返回（避免双重压缩）。
    返回 (压缩后消息, 是否发生了压缩)。
    """
    total = total_tokens(messages)
    limit = int(WINDOW_TOKENS * TRIGGER_RATIO)

    # 未超限：不动
    if total <= limit:
        return messages, False

    # 超限，但客户端已注入摘要块且"摘要 + 近期"够用 → 交给客户端，不重复压
    if detect_client_summary(messages):
        # 客户端已压过一次；若仍超限，只做"合并式"再压：把【已有摘要+旧段】一起压成新摘要
        pass  # 落到下面统一处理，但格式化时会保留已有摘要内容（滚动合并）

    # 拆分：旧段（待压） + 近期（逐字保留）
    if len(messages) <= RECENT_KEEP:
        # 实在太短没法拆，只对整体做一次摘要兜底
        old, recent = messages, []
    else:
        old, recent = messages[:-RECENT_KEEP], messages[-RECENT_KEEP:]

    body = _format_for_summary(old)
    prompt = _SUMMARY_PROMPT.format(body=body)
    try:
        summary_text = (await summarize(prompt, model, client)).strip()
    except Exception as e:
        # 摘要失败 → 兜底退回纯截断（保留近期），绝不让请求崩
        logger.warning("[滚动摘要] 摘要失败(%s)，退回截断（保留近期 %d 条）", e, len(recent))
        return recent, True

    summary_msg = SimpleNamespace(role="system", content="[对话摘要]\n" + summary_text)
    logger.info("[滚动摘要] 原 %d 条/token≈%d → 旧段 %d 条压成摘要 %d 字 + 近期原文 %d 条/token≈%d",
                len(messages), total, len(old), len(summary_text), len(recent),
                total_tokens(recent))
    return [summary_msg] + recent, True
