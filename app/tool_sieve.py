"""
StreamSieve — 流式筛分引擎
逐字符喂入，实时分离正文与工具调用，不缓冲全文。

模式：
  - 'tool_call': 检测 TOOL_CALL: name(args) / <tool_call> / <function_call> / [调用工具:]
  - 'mimoml':   检测 <|MiMoML|tool_calls> / <tool_calls>

参考: https://github.com/CJackHwang/ds2api (internal/toolstream/)
"""

from dataclasses import dataclass, field
from typing import List, Callable, Optional, Any, Tuple
import re


@dataclass
class SieveEvent:
    type: str  # 'text' | 'tool_calls'
    data: Any  # str for text, List[dict] for tool_calls


class StreamSieve:
    """流式筛分器 — 实时分离正文与工具调用文本"""

    # 工具调用起始标记（按优先级）
    _TOOL_STARTS = [
        "```tool_call",
        # 模型偶尔把标签写到围栏下一行（```\ntool_call），与 ```tool_call 等价
        "```\ntool_call",
        "```\r\ntool_call",
        "``` tool_call",
        "```\ttool_call",
        "TOOL_CALL:",
        "<tool_call",
        "<function_call",
        "<function=",
        "[调用工具:",
        "<|MiMoML|tool_calls>",
        "<｜MiMoML｜tool_calls>",
        "<|MiMoML|function_calls>",
        "<｜MiMoML｜function_calls>",
        "<tool_calls>",
        "<function_calls>",
        "<antml:invoke",
        "<invoke ",
        "<invoke\n",
    ]

    def __init__(
        self,
        mode: str = "tool_call",
        parse_fn: Optional[Callable[[str], Tuple]] = None,
        max_capture_chars: int = 8000,
    ):
        self.mode = mode
        self.parse_fn = parse_fn  # (text, tool_names) -> (tool_calls, cleaned_text)
        self.max_capture_chars = max_capture_chars  # 捕获上限：防模型复述格式/格式漂移时整段不闭合把流卡死
        self._pending = ""         # 正常模式下的缓冲（最多保留尾部可疑字符）
        self._capture_buf = ""     # 捕获模式下的缓冲
        self._capturing = False    # 是否在捕获模式
        self._tool_start_idx = -1  # 捕获模式起始位置（在 _capture_buf 中的索引）

    def feed(self, chunk: str) -> List[SieveEvent]:
        """喂入一块文本，返回筛分事件列表"""
        events: List[SieveEvent] = []

        if self._capturing:
            self._capture_buf += chunk
            # 捕获上限：超限仍未闭合 → 降级为正文释放，不让整个流哑掉
            if len(self._capture_buf) > self.max_capture_chars and not self._is_capture_complete():
                if self._capture_buf:
                    events.append(SieveEvent("text", self._capture_buf))
                self._capture_buf = ""
                self._capturing = False
                self._tool_start_idx = -1
                return events
            result = self._try_finish_capture()
            if result is not None:
                prefix_text, tool_calls, suffix = result
                if prefix_text:
                    events.append(SieveEvent("text", prefix_text))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                if suffix:
                    self._pending = suffix
                self._capture_buf = ""
                self._capturing = False
                self._tool_start_idx = -1
                # 继续处理 suffix 可能含的新内容
                if suffix:
                    events.extend(self.feed(""))
            return events

        # 正常模式：检查 chunk 是否触发了工具调用检测
        self._pending += chunk
        start_idx = self._find_tool_start(self._pending)

        if start_idx >= 0:
            # 找到工具调用起始标记
            prefix = self._pending[:start_idx]
            rest = self._pending[start_idx:]
            self._pending = ""

            if prefix:
                events.append(SieveEvent("text", prefix))

            # 进入捕获模式
            self._capture_buf = rest
            self._capturing = True
            self._tool_start_idx = 0

            # 立即尝试完成捕获
            result = self._try_finish_capture()
            if result is not None:
                prefix_text, tool_calls, suffix = result
                if prefix_text:
                    events.append(SieveEvent("text", prefix_text))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                if suffix:
                    self._pending = suffix
                self._capture_buf = ""
                self._capturing = False
                self._tool_start_idx = -1
        else:
            # 没有工具调用，安全释放
            safe, hold = self._split_safe(self._pending)
            if safe:
                events.append(SieveEvent("text", safe))
            self._pending = hold

        return events

    def flush(self) -> List[SieveEvent]:
        """流结束时调用，释放所有缓冲"""
        events: List[SieveEvent] = []

        if self._capturing:
            # 尾部疑似未完成的新标记前缀（如 ```tool_ca）→ 暂摘，
            # 解析主体后再当正文释放，避免整块工具调用丢失；
            # 闭合 ``` 本身不算块后缀，不摘
            trimmed = ""
            complete, after = self._fence_state(self._capture_buf)
            if complete:
                tailp = self._marker_prefix_suffix(after)
                if tailp:
                    trimmed = tailp
                    self._capture_buf = self._capture_buf[:-len(tailp)]
            # 捕获模式下未完成 → 先尝试解析，失败则释放为正文
            result = self._try_finish_capture()
            if result is not None:
                prefix_text, tool_calls, suffix = result
                if prefix_text:
                    events.append(SieveEvent("text", prefix_text))
                if tool_calls:
                    events.append(SieveEvent("tool_calls", tool_calls))
                tail_out = (suffix or "") + trimmed
                if tail_out:
                    events.append(SieveEvent("text", tail_out))
            else:
                # 无法完成 → 全部释放为正文
                if self._capture_buf or trimmed:
                    events.append(SieveEvent("text", self._capture_buf + trimmed))
            self._capture_buf = ""
            self._capturing = False
            self._tool_start_idx = -1

        if self._pending:
            events.append(SieveEvent("text", self._pending))
            self._pending = ""

        return events

    # ── 内部方法 ──────────────────────────────────────────

    def _find_tool_start(self, text: str) -> int:
        """查找工具调用起始标记的位置，大小写不敏感（模型可能输出小写）"""
        text_lower = text.lower()
        idx = -1
        for tag in self._TOOL_STARTS:
            pos = text_lower.find(tag.lower())
            if pos >= 0 and (idx < 0 or pos < idx):
                idx = pos
        return idx

    def _split_safe(self, text: str) -> Tuple[str, str]:
        """分离安全文本和可能触发工具调用的尾部"""
        # 不应该扣留的安全标签前缀（含闭合标签）
        _SAFE_TAGS = ("<think", "<thinking", "<th", "<thi", "<thin", "<thinki",
                      "</think", "</thinking", "</th", "</thi", "</thin", "</thinki")
        # 注意：同一尾部可能同时是多个标记的前缀（如 ```tool_c 与 tool_c），
        # 必须从最早可能开始标记的位置扣留，否则会把 ```tool_call 劈成两段漏检
        hold_from = None
        for i in range(len(text) - 1, max(len(text) - 20, -1), -1):
            ch = text[i]
            if ch not in ("T", "t", "<", "[", "O", "o", "F", "f", "C", "c", "|", "`"):
                continue
            tail = text[i:]
            tail_lower = tail.lower()
            # 跳过 think/thinking 相关前缀
            if any(t.startswith(tail_lower) for t in _SAFE_TAGS):
                return text, ""
            # 检查是否可能是工具调用标记前缀
            for tag in self._TOOL_STARTS:
                # 大小写不敏感：标记为大写常量，模型可能输出小写
                tag_lower = tag.lower()
                if tag_lower.startswith(tail_lower) or tail_lower == tag_lower[:len(tail_lower)]:
                    hold_from = i
                    break
        if hold_from is not None:
            return text[:hold_from], text[hold_from:]
        return text, ""

    def _try_finish_capture(self):
        """尝试从捕获缓冲中完成工具调用解析。
        成功返回 (prefix_text, tool_calls, suffix)，失败返回 None。
        tool_calls 列表可为空（表示有工具标记但未匹配到工具）。
        """
        if not self._capture_buf or not self.parse_fn:
            return None

        # 检查是否已包含完整的工具调用块
        # 对 TOOL_CALL 文本格式：检测换行或双换行作为结束
        # 对 XML 格式：检测闭合标签
        if not self._is_capture_complete():
            return None

        # 解析
        result = self.parse_fn(self._capture_buf)
        if result is None:
            return None

        # 兼容不同 parse_fn 的返回格式
        if isinstance(result, tuple):
            tool_calls = result[0]
            cleaned = result[1] if len(result) > 1 else ""
        elif isinstance(result, list):
            tool_calls = result
            cleaned = ""
        else:
            return None

        # 分离 prefix 和 suffix
        if re.match(r"```[ \t]*\r?\n?[ \t]*tool_call",
                    self._capture_buf.lstrip().lower()):
            # ```tool_call 围栏格式：parse_fn 返回的 cleaned 已剔除全部工具块，
            # 整体作为正文返回，避免多块重复解析 / 块间文本丢失
            prefix, suffix = (cleaned or ""), ""
        else:
            prefix, suffix = self._extract_non_tool_parts(self._capture_buf)

        if tool_calls:
            return (prefix or "", tool_calls, suffix or "")
        else:
            # 有工具标记但解析出来没有调用 → 释放清理后的正文
            text_to_emit = cleaned if cleaned else self._capture_buf
            return (text_to_emit, None, "")

    @staticmethod
    def _marker_prefix_suffix(text: str) -> str:
        """若 text 以某个工具标记的前缀结尾，返回最长该后缀，否则空串。"""
        if not text:
            return ""
        low = text.lower()
        for k in range(min(20, len(text)), 0, -1):
            suf = low[-k:]
            for tag in StreamSieve._TOOL_STARTS:
                if tag.lower().startswith(suf):
                    return text[-k:]
        return ""

    def _fence_state(self, buf: str) -> tuple:
        """```tool_call 围栏块的闭合状态。

        Returns:
            (complete, after)：
            - 非围栏内容 → (None, "")（不适用）
            - 围栏内容 → 最后一个开栏后是否已出现闭合 ```，
              after = 闭合 ``` 之后的剩余文本
        """
        low = buf.lower()
        if not low.lstrip().startswith("```"):
            return None, ""
        # 开栏允许 ```tool_call / ```\ntool_call / ``` tool_call（模型格式漂移）
        matches = list(re.finditer(r"```[ \t]*\r?\n?[ \t]*tool_call", low))
        if not matches:
            return None, ""
        tail = buf[matches[-1].end():]
        m = re.search(r"(?:^|\n)[ \t]*```[ \t]*(?:\n|$)", tail)
        if m:
            return True, tail[m.end():]
        if tail.endswith("```"):
            # 行内闭合（块后无更多内容）
            return True, ""
        return False, ""

    def _is_capture_complete(self) -> bool:
        """判断捕获缓冲是否包含完整的工具调用块"""
        buf = self._capture_buf

        # TOOL_CALL: 文本格式 — 以换行结束
        if buf.lstrip().upper().startswith("TOOL_CALL:"):
            return ")" in buf or "\n" in buf  # 等括号闭合或换行才完整

        # ```tool_call 围栏 JSON（注入的首选格式）— 闭合 ``` 后若又出现
        # 疑似新块开头（如 ```tool_ca），等更多输入再判，避免新块被劈开漏检
        complete, after = self._fence_state(buf)
        if complete is not None:
            return complete and not self._marker_prefix_suffix(after)

        # [调用工具:] 中文格式
        if "[调用工具:" in buf:
            return "\n" in buf or "]" in buf

        # XML 格式 — 需要闭合标签
        if buf.lstrip().startswith("<"):
            # MiMo 原生格式: <function=NAME>...</function>
            # 注意：如果还有 <tool_call 未闭合，等 </tool_call> 而不仅是 </function>
            if "<function=" in buf:
                if "<tool_call" in buf and "</tool_call>" not in buf:
                    return False  # tool_call 还没闭合，继续等
                if "</function>" in buf:
                    return True
            # 标准格式
            if "<tool_call" in buf and "</tool_call>" in buf:
                return True
            if "<function_call" in buf and "</function_call>" in buf:
                return True
            if "<tool_calls>" in buf and "</tool_calls>" in buf:
                return True
            if "<|MiMoML|tool_calls>" in buf and "</|MiMoML|tool_calls>" in buf:
                return True
            # antml:invoke（v2.6 上游内置工具）— 开闭标签数相等才算完整
            if "<antml:invoke" in buf or "<invoke" in buf:
                opens = buf.count("<invoke") + buf.count("<antml:invoke")
                closes = buf.count("</invoke>") + buf.count("</antml:invoke>")
                return opens == closes and opens > 0
            return False

        return False

    def _extract_non_tool_parts(self, text: str) -> Tuple[str, str]:
        """提取工具调用前后的非工具文本"""
        # 找到工具调用的起始和结束位置
        start = -1
        end = -1

        for tag in self._TOOL_STARTS:
            pos = text.find(tag)
            if pos >= 0 and (start < 0 or pos < start):
                start = pos

        if start < 0:
            return text, ""

        prefix = text[:start]
        rest = text[start:]

        # 找到结束位置
        if rest.lstrip().upper().startswith("TOOL_CALL:"):
            nl = rest.find("\n")
            if nl >= 0:
                end = start + nl + 1
        elif "[调用工具:" in rest:
            end_pair = rest.find("]")
            if end_pair >= 0:
                end = start + end_pair + 1
        elif "<tool_call" in rest:
            close_pos = rest.find("</tool_call>")
            if close_pos >= 0:
                end = start + close_pos + len("</tool_call>")
        elif "<function=" in rest:
            close_pos = rest.find("</function>")
            if close_pos >= 0:
                end = start + close_pos + len("</function>")
        elif "<function_call" in rest:
            close_pos = rest.find("</function_call>")
            if close_pos >= 0:
                end = start + close_pos + len("</function_call>")
        elif "<tool_calls>" in rest:
            close_pos = rest.find("</tool_calls>")
            if close_pos >= 0:
                end = start + close_pos + len("</tool_calls>")
        elif "<|MiMoML|tool_calls>" in rest:
            close_pos = rest.find("</|MiMoML|tool_calls>")
            if close_pos >= 0:
                end = start + close_pos + len("</|MiMoML|tool_calls>")

        if end < 0:
            return prefix, ""

        suffix = text[end:]
        return prefix, suffix
