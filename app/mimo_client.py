"""Mimo API客户端"""

import json
import os
import random
import time
import uuid
import httpx
import asyncio
import traceback
from typing import Optional, Tuple, AsyncIterator
from .config import MimoAccount, config_manager
from .logging_setup import get_logger, trunc
from .token_manager import refresh_account, is_expired
from .humanize import (browser_headers, proxies_arg, paced, think,
                       guard as risk_guard, RiskControlError)

logger = get_logger("mimo_client")

# ─── 重试配置 ─────────────────────────────────────────────
MAX_RETRIES = 3
RETRY_BASE_DELAY = 1.0
RETRY_MAX_DELAY = 10.0


THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"


async def stream_chat(client, query, thinking, model, multi_medias=None,
                      conversation_id=None, reasoning_effort=None,
                      stop_on_tool_calls=None):
    """stream_api 的兼容层：把 v3 的 reasoning 增量折成 </think> 标签。

    routes / anthropic_routes 各端点仍按标签解析思考块，这里只做协议形状转换，
    正文、usage、citations 原样透传。

    stop_on_tool_calls: 工具名集合。上游原生 toolCalls 命中其中任一名字时，
    产出该事件后立即结束生成器（关闭上游 SSE），避免上游继续自执行工具并
    把「工具调用失败，请重新判断」注入上下文。
    """
    in_think = False
    stopped_on_tool = False
    async for item in client.stream_api(
        query, thinking, model, multi_medias,
        conversation_id=conversation_id, reasoning_effort=reasoning_effort,
        stop_on_tool_calls=stop_on_tool_calls,
    ):
        kind = item.get("type")
        if kind == "tool_calls":
            stopped_on_tool = True
            yield item
            continue
        if kind == "reasoning":
            piece = item.get("content") or ""
            if not piece:
                continue
            if not in_think:
                in_think = True
                piece = THINK_OPEN + piece
            yield {"type": "text", "content": piece}
            continue
        if kind == "text":
            piece = item.get("content") or ""
            if not piece:
                continue
            if in_think:
                in_think = False
                piece = THINK_CLOSE + piece
            yield {"type": "text", "content": piece}
            continue
        yield item
    if in_think and not stopped_on_tool:
        yield {"type": "text", "content": THINK_CLOSE}


class MimoApiError(Exception):
    """MiMo API上游错误，携带HTTP状态码和响应体"""
    def __init__(self, status_code: int, response_body: str):
        self.status_code = status_code
        self.response_body = response_body
        super().__init__(f"MiMo API error {status_code}: {response_body[:200]}")


def _use_fastchat(model: str) -> bool:
    """ultra 系模型只在 fastchat 网关可用（react/chat 对其回「模型名称错误」）。"""
    return "ultraspeed" in (model or "").lower()


class FastchatSplitter:
    """fastchat bot/chat 的 message.content 拆分器。

    实测协议（3 次采样一致）：``<think>\x00思考文本</think>\x00正文``。
    - NUL 前是 <think>（无斜杠）→ 其后进入思考段
    - NUL 前是 </think>（带斜杠）→ 其后进入正文段
    上游忽略 enableThinking，思考段总是下发；是否对外暴露由调用方按 thinking 旗标过滤。
    标记与 NUL 可能跨 chunk：尾部按分隔符前缀持有，输出时剥净残留标记。
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self):
        self.mode = "text"
        self._buf = ""

    def feed(self, chunk: str) -> list:
        """喂入增量内容，返回 [(mode, text), ...]，mode ∈ {"reasoning","text"}。"""
        self._buf += chunk or ""
        out = []
        while True:
            i = self._buf.find("\x00")
            if i < 0:
                break
            head, self._buf = self._buf[:i], self._buf[i + 1:]
            prev_mode = self.mode
            if head.endswith(self._CLOSE):
                self.mode = "text"
                head = head[: -len(self._CLOSE)]
            elif head.endswith(self._OPEN):
                self.mode = "reasoning"
                head = head[: -len(self._OPEN)]
            head = self._clean(head)
            if head:
                out.append((prev_mode, head))
        # 无 NUL：持有尾部可能的分隔符前缀（标记或 NUL 跨 chunk）
        hold = 0
        for tag in (self._OPEN, self._CLOSE):
            for k in range(len(tag), 0, -1):
                if self._buf.endswith(tag[:k]):
                    hold = max(hold, k)
                    break
        if hold:
            text, self._buf = self._buf[:-hold], self._buf[-hold:]
        else:
            text, self._buf = self._buf, ""
        text = self._clean(text)
        if text:
            out.append((self.mode, text))
        return out

    def flush(self) -> list:
        """流结束：吐出持有缓冲（剥标记后）。"""
        out = []
        if self._buf:
            text = self._clean(self._buf)
            self._buf = ""
            if text:
                out.append((self.mode, text))
        return out

    @classmethod
    def _clean(cls, text: str) -> str:
        return text.replace(cls._OPEN, "").replace(cls._CLOSE, "").replace("\x00", "")




async def _refresh_account(account) -> bool:
    """用 pass_token 续期 serviceToken 并落盘。"""
    try:
        return await refresh_account(account, config_manager)
    except Exception as e:
        logger.error("[Auth] 续期异常: %s", e)
        return False

class MimoClient:
    """Mimo API客户端"""

    # v3 协议（2026-10 起唯一可用）。旧 /open-apis/bot/chat 固定回 event:error
    # {"type":"text","content":"平台升级啦，请「刷新页面」畅享更好的体验！"}，不再产生任何回答。
    API_URL = "https://aistudio.xiaomimimo.com/open-apis/react/chat"
    LEGACY_API_URL = "https://aistudio.xiaomimimo.com/open-apis/bot/chat"
    # fastchat 网关（2026-11 起）：ultra 系模型独占，react/chat 对其回 event:error「模型名称错误」。
    # 请求体是老 bot/chat 形态（query + modelConfig + isEditedQuery），SSE 事件名与 react 相同。
    FASTCHAT_API_URL = "https://aistudio.xiaomimimo.com/fastchat/open-apis/bot/chat"
    # 主对话 HTTP 超时（秒）。默认 0 = 不限：思考+输出整条流纯透传，不设代理侧时限。
    # 需要保护时显式设 MIMO_CLIENT_TIMEOUT=600 等。
    _t = float(os.getenv("MIMO_CLIENT_TIMEOUT", "0") or "0")
    TIMEOUT = None if _t <= 0 else _t

    # MiMo API 原生 SSE 事件前缀（始终在 SSE #2 输出，独立于我们的工具定义）
    _MIMO_SSE_PREFIXES = {'webSearch', 'getTime', 'getTimeInfo', 'sessionSearch',
                          'imageSearch', 'fileSearch', 'getLocation', 'webExtract',
                          'getWeather', 'calculator'}

    def __init__(self, account: MimoAccount):
        self.account = account

    def _create_headers(self) -> dict:
        """创建请求头（拟人化：真实浏览器指纹，UA/语言可用环境变量覆盖）"""
        return browser_headers(self.account)

    def _create_cookies(self) -> dict:
        """创建Cookies"""
        return {
            "serviceToken": self.account.service_token,
            "userId": self.account.user_id,
            "xiaomichatbot_ph": self.account.xiaomichatbot_ph,
        }

    def _create_request_body(self, query: str, thinking: bool, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, temperature: float = None, top_p: float = None, reasoning_effort: str = None, fastchat: bool = False) -> dict:
        """创建请求体。temperature/topP/reasoning_effort 仅在显式传入时带上；仅 thinking 且无档位时默认 high。
        fastchat=True 时按老 bot/chat 形态补 isEditedQuery 字段。"""
        model_config = {
            "enableThinking": thinking,
            "webSearchStatus": "disabled",
            "model": model,
        }
        if temperature is not None:
            model_config["temperature"] = temperature
        if top_p is not None:
            model_config["topP"] = top_p
        if reasoning_effort:
            model_config["reasoning_effort"] = reasoning_effort
        elif thinking:
            model_config["reasoning_effort"] = "high"
        body = {
            "msgId": uuid.uuid4().hex[:32],
            "conversationId": conversation_id or uuid.uuid4().hex[:32],
            "query": query,
            "modelConfig": model_config,
            "multiMedias": multi_medias or [],
            "attachments": attachments or []
        }
        if fastchat:
            body["isEditedQuery"] = False
        return body

    async def call_api(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None, internal: bool = False) -> Tuple[str, str, dict, list, list]:
        """调用Mimo API（非流式），带重试。

        返回 (content, think_content, usage, citations, native_tool_calls)。

        internal=True 表示预热块/摘要/探活等内部调用：只串行化，不卡真人节奏
        （避免长文档分块预热时整体耗时被逐块放大）。
        """
        # 风控冷却期内 fail fast，不再打上游（越打越黑）
        risk_guard.check(self.account)

        last_error = None
        async with paced(self.account, internal=internal):
            await think(self.account, len(query or ""), internal=internal)
            for attempt in range(MAX_RETRIES):
                try:
                    return await self._call_api_once(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort)
                except RiskControlError:
                    raise
                except MimoApiError as e:
                    last_error = e
                    if e.status_code == 404:
                        raise
                    if e.status_code in (401, 403):
                        # 会话过期 → 用 pass_token 续期 serviceToken 后重试
                        # （续期本身有冷却，401 风暴不会反复重放 serviceLogin）
                        logger.warning("[Auth] %s，尝试续期 serviceToken...", e.status_code)
                        if await _refresh_account(self.account):
                            continue
                        raise
                    if e.status_code in (400, 402, 405, 410, 422):
                        # 客户端形态错误：重试无意义，直接报错
                        raise
                    if attempt < MAX_RETRIES - 1:
                        delay = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY) * random.uniform(0.6, 1.4)
                        logger.warning("[Retry] %d/%d failed (HTTP %s), retry in %.1fs...", attempt+1, MAX_RETRIES, e.status_code, delay)
                        await asyncio.sleep(delay)
                except Exception as e:
                    last_error = e
                    if attempt < MAX_RETRIES - 1:
                        delay = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY) * random.uniform(0.6, 1.4)
                        logger.exception("[Retry] %d/%d failed (%s), retry in %.1fs...", attempt+1, MAX_RETRIES, e, delay)
                        await asyncio.sleep(delay)
            raise last_error

    async def _call_api_once(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None) -> Tuple[str, str, dict, list, list]:
        """
        调用Mimo API（非流式）单次执行

        Args:
            conversation_id: 复用现有 MiMo 会话 ID（None=新建）

        Returns:
            (content, think_content, usage, citations, native_tool_calls)
            native_tool_calls 为上游原生 toolCalls（v2.6 模型可能直接下发），
            由路由层决定转交客户端还是本端执行。
        """
        fastchat = _use_fastchat(model)
        body = self._create_request_body(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort=reasoning_effort, fastchat=fastchat)
        t0 = time.monotonic()
        logger.info("[上游] 非流式调用 MiMo model=%s conv=%s query=%d字 thinking=%s "
                    "medias=%d reasoning=%s fastchat=%s",
                    model, (conversation_id or "(新)")[:12], len(query or ""), thinking,
                    len(multi_medias or []), reasoning_effort, fastchat)

        async with httpx.AsyncClient(timeout=self.TIMEOUT, proxies=proxies_arg()) as client:
            response = await client.post(
                self.FASTCHAT_API_URL if fastchat else self.API_URL,
                params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                headers=self._create_headers(),
                cookies=self._create_cookies(),
                json=body
            )

            if response.status_code != 200:
                logger.error("[上游] 非流式 HTTP %s 耗时=%.1fs 响应=%s",
                             response.status_code, time.monotonic() - t0, trunc(response.text, 300))
                # 疑似人机验证/风控 → 记录冷却并熔断（不再重试/续期）
                if risk_guard.report(self.account, response.status_code, response.text):
                    raise RiskControlError(response.status_code, response.text)
                raise MimoApiError(response.status_code, response.text)

            content_parts = []
            think_parts = []
            citations = []
            native_tool_calls = []
            usage = {"promptTokens": 0, "completionTokens": 0}
            splitter = FastchatSplitter() if fastchat else None

            async for event, payload in self._iter_events(response):
                if event == "error":
                    err_txt = json.dumps(payload, ensure_ascii=False)
                    if payload.get("verify_page"):
                        # 上游直接回了验证页/HTML：视为风控，冷却熔断
                        risk_guard.report(self.account, 403,
                                          "[疑似返回人机验证页] " + err_txt)
                        raise RiskControlError(403, err_txt)
                    if risk_guard.report(self.account, 403, err_txt):
                        raise RiskControlError(403, err_txt)
                    raise MimoApiError(502, err_txt)
                if event == "message" and isinstance(payload, dict):
                    if fastchat:
                        for mode, text in self._fastchat_message(payload, splitter):
                            (think_parts if mode == "reasoning" else content_parts).append(text)
                    else:
                        # 上游工具执行回执：不是正文，忽略
                        if payload.get("messageType") == "tool":
                            continue
                        think_parts.append(payload.get("reasoningContent") or "")
                        content_parts.append(payload.get("content") or "")
                        if payload.get("toolCalls"):
                            native_tool_calls.extend(payload["toolCalls"])
                elif event in ("search", "web_search"):
                    citations = self._search_results(payload) or citations
                elif isinstance(payload, dict) and "promptTokens" in payload:
                    usage = {
                        "promptTokens": payload.get("promptTokens", 0),
                        "completionTokens": payload.get("completionTokens", 0),
                        "totalTokens": payload.get("totalTokens", 0),
                        "nativeUsage": payload.get("nativeUsage", {}),
                    }

            if fastchat:
                for mode, text in self._fastchat_flush(splitter):
                    (think_parts if mode == "reasoning" else content_parts).append(text)

            # v3 把思考与正文分成两个字段；老式 <think> 标签仅作兜底
            full_content = "".join(content_parts).replace("\x00", "")
            think_content = "".join(think_parts).replace("\x00", "")
            if not think_content:
                full_content, think_content = self._parse_think_tags(full_content)

            logger.info("[上游] 非流式完成 耗时=%.1fs content=%d字 think=%d字 citations=%d "
                        "native_tool_calls=%d usage(p/c)=%s/%s",
                        time.monotonic() - t0, len(full_content), len(think_content),
                        len(citations), len(native_tool_calls),
                        usage.get("promptTokens", 0), usage.get("completionTokens", 0))
            return full_content, think_content, usage, citations, native_tool_calls

    @staticmethod
    def _fastchat_message(payload: dict, splitter: "FastchatSplitter"):
        """fastchat message → (mode, text) 序列。上游忽略 enableThinking 总会思考，思考段照常下发。"""
        ptype = payload.get("type")
        if ptype in ("thinking", "reasoning") or payload.get("reasoningContent"):
            yield "reasoning", payload.get("reasoningContent") or payload.get("content") or ""
            return
        for mode, text in splitter.feed(payload.get("content") or ""):
            if text:
                yield mode, text

    @staticmethod
    def _fastchat_flush(splitter: "FastchatSplitter"):
        """fastchat 流结束：吐出拆分器持有的尾部缓冲。"""
        for mode, text in splitter.flush():
            if text:
                yield mode, text

    @staticmethod
    def _search_results(payload) -> list:
        """从 web_search 事件里取检索结果列表（事件形状随上游而变，缺字段返回空）。

        上游形状：{"toolCalls":[{name,arguments}], "responses":[{id,name,responseData:"<json str>"}]}
        responseData 是 JSON 字符串，解析后为 [{url,title,summary,datePublished,...}]。
        """
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return []
        for item in payload.get("responses") or []:
            raw = item.get("responseData") if isinstance(item, dict) else None
            if isinstance(raw, str) and raw.strip().startswith("["):
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, list):
                    return data
        return []

    async def _iter_events(self, response):
        """解析 v3 SSE：`id:` / `event:` / `data:` 三段式，按事件名逐个产出。

        事件名：dialogId / message / usage / finish / search / error。
        `data:[DONE]` 直接结束；解析失败的行丢弃；
        若上游返回的是 HTML 验证页（非 JSON），产出 event:error 携带 verify_page 标记。
        """
        event = None
        async for line in response.aiter_lines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            if raw == "[DONE]":
                return
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                # 非 JSON 且像 HTML → 大概率是上游的人机验证页
                low = raw.lower()
                if "<html" in low or "<!doctype" in low:
                    yield "error", {"verify_page": True, "line": raw[:300]}
                    return
                continue
            yield (event or "message"), payload
            event = None

    async def stream_api(self, query: str, thinking: bool = False, model: str = "mimo-v2.5-pro", multi_medias: list = None, attachments: list = None, conversation_id: str = None, reasoning_effort: str = None, stop_on_tool_calls: set = None, internal: bool = False) -> AsyncIterator[dict]:
        """
        调用Mimo API（流式，v3 协议）

        Yields:
            {"type":"text","content":...}      正文增量
            {"type":"reasoning","content":...} 思考增量（上游 reasoningContent）
            {"type":"tool_calls","data":[...]} 上游原生 toolCalls（v2.6）
            {"type":"tool_results","data":[...]} 上游自执行工具回执（调用方忽略）
            {"type":"usage", ...}              用量
            {"type":"citations","data":[...]}  搜索结果（webSearch 开启时）

        stop_on_tool_calls: 原生 toolCalls 命中集合中的工具名时，产出事件后
        立即 return，关闭上游 SSE，阻止上游继续执行未知工具并注入失败回执。

        internal: 内部调用（预热/摘要等）只串行化、不卡真人节奏。
        """
        # 风控冷却期内 fail fast
        risk_guard.check(self.account)

        fastchat = _use_fastchat(model)
        body = self._create_request_body(query, thinking, model, multi_medias, attachments, conversation_id, reasoning_effort=reasoning_effort, fastchat=fastchat)
        t0 = time.monotonic()
        logger.info("[上游] 流式调用 MiMo model=%s conv=%s query=%d字 thinking=%s "
                    "medias=%d reasoning=%s fastchat=%s",
                    model, (conversation_id or "(新)")[:12], len(query or ""), thinking,
                    len(multi_medias or []), reasoning_effort, fastchat)

        # 主动续期：serviceToken 临近过期就先换新，避免流式中途 401
        if is_expired(self.account):
            await _refresh_account(self.account)

        async with paced(self.account, internal=internal):
            await think(self.account, len(query or ""), internal=internal)

            async with httpx.AsyncClient(timeout=self.TIMEOUT, proxies=proxies_arg()) as client:
                async with client.stream(
                    "POST",
                    self.FASTCHAT_API_URL if fastchat else self.API_URL,
                    params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                    headers=self._create_headers(),
                    cookies=self._create_cookies(),
                    json=body
                ) as response:
                    if response.status_code != 200:
                        error_body = await response.aread()
                        error_text = error_body.decode(errors="replace")
                        logger.error("[上游] 流式 HTTP %s 耗时=%.1fs 响应=%s",
                                     response.status_code, time.monotonic() - t0,
                                     trunc(error_text, 300))
                        if risk_guard.report(self.account, response.status_code, error_text):
                            raise RiskControlError(response.status_code, error_text)
                        raise MimoApiError(response.status_code, error_text)

                    splitter = FastchatSplitter() if fastchat else None
                    text_chars = 0
                    think_chars = 0
                    usage_info = None

                    async for event, payload in self._iter_events(response):
                        if event == "error":
                            err_txt = json.dumps(payload, ensure_ascii=False)
                            logger.error("[上游] 流式 event:error 耗时=%.1fs payload=%s",
                                         time.monotonic() - t0, trunc(err_txt, 300))
                            if payload.get("verify_page"):
                                risk_guard.report(self.account, 403,
                                                  "[疑似返回人机验证页] " + err_txt)
                                raise RiskControlError(403, err_txt)
                            if risk_guard.report(self.account, 403, err_txt):
                                raise RiskControlError(403, err_txt)
                            raise MimoApiError(502, err_txt)
                        if event == "message" and isinstance(payload, dict):
                            if fastchat:
                                for mode, text in self._fastchat_message(payload, splitter):
                                    if mode == "reasoning":
                                        think_chars += len(text)
                                    else:
                                        text_chars += len(text)
                                    yield {"type": mode, "content": text}
                            else:
                                # messageType=tool：上游自己执行工具后的结果（内置 webSearch 等，
                                # 或对客户端工具的失败回执）。不能当正文，单独产出交给路由层忽略。
                                if payload.get("messageType") == "tool":
                                    yield {"type": "tool_results",
                                           "data": payload.get("responses") or []}
                                    continue
                                reasoning = payload.get("reasoningContent")
                                if reasoning:
                                    think_chars += len(reasoning)
                                    yield {"type": "reasoning", "content": reasoning}
                                text = payload.get("content")
                                if text:
                                    text_chars += len(text)
                                    yield {"type": "text", "content": text}
                                # 上游原生 toolCalls（v2.6 模型按 OpenAI 协议直接下发）：
                                # 上游随后会自行执行并回 messageType=tool；客户端工具必须
                                # 由调用方拦截并转交客户端，否则只会看到失败回执。
                                native_calls = payload.get("toolCalls")
                                if native_calls:
                                    yield {"type": "tool_calls", "data": native_calls}
                                    if stop_on_tool_calls:
                                        names = {c.get("name") for c in native_calls
                                                 if isinstance(c, dict)}
                                        if names & stop_on_tool_calls:
                                            return
                        elif event in ("search", "web_search"):
                            results = self._search_results(payload)
                            if results:
                                yield {"type": "citations", "data": results}
                        elif isinstance(payload, dict) and "promptTokens" in payload:
                            usage_info = {
                                "promptTokens": payload.get("promptTokens", 0),
                                "completionTokens": payload.get("completionTokens", 0),
                            }
                            yield {"type": "usage", "promptTokens": payload.get("promptTokens", 0),
                                   "completionTokens": payload.get("completionTokens", 0),
                                   "totalTokens": payload.get("totalTokens", 0),
                                   "nativeUsage": payload.get("nativeUsage", {})}

                    if fastchat:
                        for mode, text in self._fastchat_flush(splitter):
                            if mode == "reasoning":
                                think_chars += len(text)
                            else:
                                text_chars += len(text)
                            yield {"type": mode, "content": text}

                    logger.info("[上游] 流式完成 耗时=%.1fs text=%d字 think=%d字 usage(p/c)=%s/%s",
                                time.monotonic() - t0, text_chars, think_chars,
                                (usage_info or {}).get("promptTokens", 0),
                                (usage_info or {}).get("completionTokens", 0))

    @staticmethod
    def _parse_think_tags(text: str) -> Tuple[str, str]:
        """
        解析think标签

        Returns:
            (content, think_content)
        """
        start = text.find("<think>")
        if start == -1:
            return text, ""

        end = text.find("</think>")
        if end == -1:
            return text, ""

        think_content = text[start + 7:end]
        content = text[end + 8:]
        return content, think_content

    async def delete_conversations(self, conversation_ids: list) -> bool:
        """删除 MiMo 服务端对话记录。

        Args:
            conversation_ids: 要删除的 conversation_id 列表

        Returns:
            True 表示全部删除成功
        """
        if not conversation_ids:
            return True
        # 冷却期内不删（删除本身也是上游动作）
        risk_guard.check(self.account)
        url = "https://aistudio.xiaomimimo.com/open-apis/chat/conversation/delete"
        try:
            # 拟人化：删除前小停顿（真人不会秒删）
            await think(self.account, 0, internal=True)
            async with httpx.AsyncClient(timeout=30.0, proxies=proxies_arg()) as client:
                resp = await client.post(
                    url,
                    params={"xiaomichatbot_ph": self.account.xiaomichatbot_ph},
                    headers=self._create_headers(),
                    cookies=self._create_cookies(),
                    json=conversation_ids,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("code") == 0
                if risk_guard.report(self.account, resp.status_code, resp.text):
                    raise RiskControlError(resp.status_code, resp.text)
                logger.warning("[Cleanup] MiMo delete failed: HTTP %s", resp.status_code)
                return False
        except RiskControlError:
            raise
        except Exception as e:
            logger.warning("[Cleanup] MiMo delete error: %s", e)
            return False
