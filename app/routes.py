"""API路由 — MiMo2API

OpenAI 兼容接口 / 模型发现 / 管理后台 / 账号管理。
"""

import time
import uuid
import json
import asyncio
import hashlib
import re
import threading
import httpx
from typing import Dict, List, Optional, Set, Tuple
from pathlib import Path
from fastapi import APIRouter, HTTPException, Header, Request, Depends
from fastapi.responses import StreamingResponse, Response, JSONResponse
from .auth import verify_admin
from .models import (
    OpenAIRequest, OpenAIResponse, OpenAIChoice, OpenAIMessage,
    OpenAIDelta, OpenAIUsage, ParseCurlRequest, TestAccountRequest
)
from .config import config_manager, MimoAccount
from .mimo_client import MimoClient, MimoApiError, stream_chat
from .humanize import (browser_headers as _browser_headers, cleanup_gap as _cleanup_gap,
                       poll_gap as _poll_gap, guard as _risk_guard, is_cooling as _is_cooling,
                       RiskControlError)
from .utils import (parse_curl, build_query_from_messages, build_chunked_queries,
                    extract_medias_from_messages, upload_media_to_mimo,
                    upload_text_file_to_mimo, claim_delivered, release_delivered,
                    get_delivered, release_if_silent as _release_if_silent,
                    _serialize_tool_calls, _format_tool_result)
from .context_compressor import compress_messages, truncate_messages, should_compress
from .tool_call import (extract_tool_call, normalize_tool_call, normalize_native_tool_call,
                        get_tool_names, clean_tool_text)  # build_tool_prompt unused
from .tool_sieve import StreamSieve
from .usage_store import add_usage as _add_usage, get_usage as _get_usage, clear_usage as _clear_usage
from .session_store import (
    get_or_create_session as _get_or_create_session,
    find_session_across_accounts as _find_session_across_accounts,
    update_tokens as _update_session_tokens,
    update_fingerprint as _update_session_fingerprint,
    get_expired_sessions as _get_expired_sessions,
    remove_session as _remove_session,
)
from .response_store import (
    save_response_record as _save_response_record,
    get_response_record as _get_response_record,
    delete_response_record as _delete_response_record,
    update_response_record as _update_response_record,
)
from .tools import registry as tool_registry, with_contexts_tool
from .logging_setup import get_logger, trunc

logger = get_logger("routes")


def format_tool_results(tool_results: list) -> str:
    """将工具执行结果列表格式化为可读文本，返回给客户端。"""
    if not tool_results:
        return ""
    lines = []
    for item in tool_results:
        name = item.get("name", "unknown")
        res = item.get("result", {})
        lines.append(f"[工具执行: {name}]")
        if isinstance(res, dict):
            if "error" in res:
                lines.append(f"  ❌ {res['error']}")
            elif name == "list_files" and "files" in res and "dirs" in res:
                # 目录列表结果
                lines.append(f"  目录: {res.get('path', '')}")
                lines.append(f"  文件({len(res['files'])}): {', '.join(res['files'][:20])}{'...' if len(res['files']) > 20 else ''}")
                lines.append(f"  文件夹({len(res['dirs'])}): {', '.join(res['dirs'][:20])}{'...' if len(res['dirs']) > 20 else ''}")
            elif name == "shell" and "stdout" in res:
                # shell 命令执行结果
                lines.append(f"  stdout:\n{res.get('stdout', '')[:500]}")
                if res.get("stderr"):
                    lines.append(f"  stderr:\n{res.get('stderr', '')[:200]}")
                lines.append(f"  exit_code: {res.get('exit_code', 'N/A')}")
            elif "result" in res:
                inner = res["result"]
                if isinstance(inner, dict):
                    lines.append(f"  {json.dumps(inner, ensure_ascii=False)[:200]}")
                else:
                    lines.append(f"  {str(inner)[:200]}")
            else:
                lines.append(f"  {str(res)[:200]}")
        else:
            lines.append(f"  {str(res)[:200]}")
        lines.append("")
    return "\n".join(lines)


def _tool_call_name(tc: dict) -> str:
    """取 tool_call 的工具名（兼容 dict / pydantic）。"""
    fn = tc.get("function", {}) if isinstance(tc, dict) else {}
    return (fn.get("name", "") or "") if isinstance(fn, dict) else ""


# ─── 服务端工具结果暂存（跨轮次回灌）─────────────────────────
# 同一轮里模型既调客户端工具又调服务端工具时，服务端工具结果不能塞进
# assistant content（OpenCode 会当正文，且和 tool_calls 混在一起）。
# 先按「对话身份」暂存，下一轮请求构建 query 时作为上下文回灌给模型。
_PENDING_SERVER_RESULTS: Dict[str, dict] = {}
_PENDING_LOCK = threading.Lock()
_PENDING_TTL = 900  # 15 分钟


def _conversation_key(messages) -> Optional[str]:
    """稳定的对话身份：system 全文 + 首条 user。跨 conv 重建仍能对上。"""
    system_text = ""
    first_user = ""
    for m in messages or []:
        role = getattr(m, "role", "")
        content = getattr(m, "content", "")
        if role == "system" and not system_text:
            system_text = str(content or "")
        elif role == "user" and not first_user:
            first_user = str(content or "")
    if not first_user:
        return None
    return hashlib.sha256((system_text + "\x00" + first_user).encode("utf-8")).hexdigest()[:32]


def _remember_server_results(key: Optional[str], results: list) -> None:
    if not key or not results:
        return
    with _PENDING_LOCK:
        now = time.time()
        for k, v in list(_PENDING_SERVER_RESULTS.items()):
            if now - v.get("ts", 0) > _PENDING_TTL:
                _PENDING_SERVER_RESULTS.pop(k, None)
        _PENDING_SERVER_RESULTS[key] = {"ts": now, "results": list(results)}
    logger.info("[工具结果] 暂存 %d 条服务端工具结果 key=%s（下一轮回灌）",
                len(results), key[:8])


def _pop_server_results(key: Optional[str]) -> list:
    if not key:
        return []
    with _PENDING_LOCK:
        item = _PENDING_SERVER_RESULTS.pop(key, None)
    if not item:
        return []
    if time.time() - item.get("ts", 0) > _PENDING_TTL:
        return []
    logger.info("[工具结果] 回灌 %d 条服务端工具结果 key=%s",
                len(item.get("results") or []), key[:8])
    return item.get("results") or []


def _format_server_results_note(results: list) -> str:
    """把暂存的服务端工具结果拼成 query 末尾的上下文（不作为用户提问）。"""
    blocks = []
    for r in results or []:
        try:
            body = json.dumps(r.get("result"), ensure_ascii=False)
        except Exception:
            body = str(r.get("result"))
        blocks.append(_format_tool_result(body, r.get("id", ""), r.get("name", "")))
    if not blocks:
        return ""
    return ("\nuser: [系统自动执行的服务端工具结果，仅作为继续回答的上下文，不用回复本条]\n"
            + "\n".join(blocks))


def _build_server_followup_query(server_results: list, tools: list, passthrough: bool,
                                 base_query: str = "", is_native: bool = False,
                                 native_calls: list = None) -> str:
    """纯服务端工具执行完后，构造回灌给模型的继续查询。

    - text 工具调用：上游 conv 里已有模型自己的文本调用，只发 tool 结果；
    - native 工具调用：上游 conv 已废弃，用「原 query + assistant 调用 + tool 结果」新建。
    """
    result_blocks = []
    for r in server_results or []:
        try:
            body = json.dumps(r.get("result"), ensure_ascii=False)
        except Exception:
            body = str(r.get("result"))
        result_blocks.append(_format_tool_result(body, r.get("id", ""), r.get("name", "")))
    if is_native:
        assistant_text = _serialize_tool_calls(native_calls or [])
        parts = [base_query.rstrip()]
        if assistant_text:
            parts.append("assistant: " + assistant_text)
        parts.extend("tool: " + b for b in result_blocks)
        return "\n".join(parts)
    # 文本调用：system+tools+tool 结果（与正常 continuation 形状一致）
    msgs = []
    for r in server_results or []:
        try:
            content = json.dumps(r.get("result"), ensure_ascii=False)
        except Exception:
            content = str(r.get("result"))
        msgs.append(OpenAIMessage(role="tool", content=content,
                                  tool_call_id=r.get("id", ""),
                                  name=r.get("name", "")))
    return build_query_from_messages(msgs, tools=tools, passthrough=passthrough)


def _execute_tool_calls(tool_calls: list, client_tool_names: set = None) -> tuple:
    """T2/T8 工具归属拆分（chat/completions 与 responses 共用，行为一致）：

    - 客户端自己声明过的工具（client_tool_names）→ 原样返回，交客户端执行；
    - 其余注册在 tool_registry 的服务端工具（contexts_tool / list_files / shell）
      → 本端执行，结果格式化为文本（结果即回复）。

    注意：客户端 tools 里同名工具优先归客户端。否则 OpenCode 的 shell 会被
    服务端 registry 截胡，客户端永远等不到 tool_calls，agent 循环直接断掉。

    Returns:
        (client_tool_calls, server_results_text, server_results)
        - client_tool_calls: 需交客户端执行的调用，None 表示没有
        - server_results_text: 服务端工具结果的展示文本（兼容旧调用）
        - server_results: [{"id","name","result"}]，用于回灌给模型/暂存
    """
    if not tool_calls:
        return None, None, []
    client_tool_names = client_tool_names or set()
    client_calls = []
    tool_results = []
    server_results = []
    for tc in tool_calls:
        fn = tc.get("function", {}) if isinstance(tc, dict) else {}
        name = fn.get("name", "") if isinstance(fn, dict) else ""
        args = fn.get("arguments", "{}") if isinstance(fn, dict) else "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, ValueError):
                args = {"input": args}
        if name and tool_registry.has(name) and name not in client_tool_names:
            import time as _time
            _t0 = _time.monotonic()
            logger.info("[工具执行] %s 参数=%s", name, trunc(args, 300))
            res = tool_registry.execute(name, args)
            logger.info("[工具执行] %s 完成(%.0fms) 结果=%s",
                        name, (_time.monotonic() - _t0) * 1000, trunc(res, 500))
            tool_results.append({"name": name, "result": res})
            server_results.append({
                "id": tc.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "name": name,
                "result": res,
            })
        else:
            client_calls.append(tc)
    server_text = format_tool_results(tool_results) if tool_results else None
    return (client_calls or None), server_text, server_results


router = APIRouter()

# ─── 常量 ─────────────────────────────────────────────────────

THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"

MODELS_CONFIG_URL = "https://aistudio.xiaomimimo.com/open-apis/bot/config"


# ─── 模型上下文参数 ───────────────────────────────────────────
# 官方数据：https://platform.xiaomimimo.com/static/docs/pricing.md

def _model_context(model_id: str) -> dict:
    """返回 (context_length, max_output_tokens) 或 (默认, 默认)。"""
    m = model_id.lower()
    # Pro / v2.5 系列 — 1M 上下文
    if any(prefix in m for prefix in ("v2.5-pro", "v2-pro", "v2.5")):
        return {"context_length": 1048576, "max_output_tokens": 131072}
    # Flash — 256K 上下文, 64K 输出
    if "v2-flash" in m or "v2-flash" in m:
        return {"context_length": 262144, "max_output_tokens": 65536}
    # Omni — 256K 上下文
    if "v2-omni" in m:
        return {"context_length": 262144, "max_output_tokens": 131072}
    # 未知模型 → 不返回上下文信息
    return None

_models_cache = None
_models_lock = asyncio.Lock()


# ─── API Key 验证 ─────────────────────────────────────────────

def validate_api_key(authorization: Optional[str]) -> bool:
    if not authorization:
        return False
    key = authorization.replace("Bearer ", "").strip()
    return config_manager.validate_api_key(key)


# ─── 动态模型发现 ─────────────────────────────────────────────
# 读 bot/config 的 modelConfigListNg；按 chat / tts / asr 各自取「最新版本系列」。
# 例：chat 升到 v3 后只列 v3；TTS 若仍停在 v2.5 则仍列 v2.5。

_MODELS_META: dict = {}  # model -> {"owned_by": "chat"|"tts"|"asr", "kind": ...}


def _append_extra_models(models: list) -> list:
    """兼容旧调用：自定义列表原样返回（不再追加 EXTRA）。"""
    return models


def _model_kind(name: str) -> str:
    n = (name or "").lower()
    if "asr" in n:
        return "asr"
    if any(t in n for t in ("tts", "voiceclone", "voicedesign")):
        return "tts"
    return "chat"


def _parse_model_version(name: str):
    """mimo-v2.5-pro → (2, 5)；无版本号（如 clawm-alpha）→ None。"""
    m = re.search(r"v(\d+)(?:\.(\d+))?", (name or "").lower())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 0)


def _latest_series(names: list) -> list:
    """chat / tts / asr 各自只保留最高版本系列，保持 chat 在前。"""
    groups = {"chat": [], "tts": [], "asr": []}
    for n in names:
        groups[_model_kind(n)].append(n)

    out = []
    for kind in ("chat", "tts", "asr"):
        group = groups[kind]
        ver_map = [(n, _parse_model_version(n)) for n in group]
        versioned = [(n, v) for n, v in ver_map if v]
        if not versioned:
            continue
        latest = max(v for _, v in versioned)
        for n, v in versioned:
            if v == latest:
                out.append(n)
    return out


async def _do_discover() -> list:
    global _models_cache, _MODELS_META
    try:
        from .humanize import proxies_arg as _proxies_arg
        async with httpx.AsyncClient(timeout=10, proxies=_proxies_arg()) as client:
            r = await client.get(MODELS_CONFIG_URL, headers=_browser_headers(None))
            if r.status_code != 200:
                logger.warning("[模型发现] config端点返回 %s", r.status_code)
                async with _models_lock:
                    _models_cache = []
                    _MODELS_META = {}
                return []
            data = r.json()
            model_list = data.get("data", {}).get("modelConfigListNg") or []
            raw = []
            seen = set()
            for m in model_list:
                name = (m or {}).get("model")
                if name and name not in seen:
                    seen.add(name)
                    raw.append(name)
            if not raw:
                logger.warning("[模型发现] modelConfigListNg 为空")
                async with _models_lock:
                    _models_cache = []
                    _MODELS_META = {}
                return []
    except Exception as e:
        logger.error("[模型发现] 请求失败: %s", e)
        async with _models_lock:
            _models_cache = []
            _MODELS_META = {}
        return []

    models = _latest_series(raw)
    # ultra 系（fastchat 网关独占）只在旧表 modelConfigList，由 ext.enableUltraspeed 开关控制
    _d = data.get("data") or {}
    if (_d.get("ext") or {}).get("enableUltraspeed"):
        for m in _d.get("modelConfigList") or []:
            name = (m or {}).get("model") or ""
            if "ultraspeed" in name and name not in models:
                models.append(name)
    # 列表过滤短别名（只露规范名）；请求侧兼容由 TTS_MODEL_ALIASES 归一化负责
    models = [n for n in models if n not in TTS_MODEL_ALIASES]
    meta = {n: {"owned_by": _model_kind(n), "kind": _model_kind(n)} for n in models}
    async with _models_lock:
        _models_cache = models
        _MODELS_META = meta
    logger.info("[模型发现] 最新系列 %d 个: %s", len(models), models)
    return models


def _model_entry(model_id: str) -> dict:
    ctx = _model_context(model_id)
    meta = _MODELS_META.get(model_id) or {}
    obj = {
        "id": model_id,
        "object": "model",
        "created": 1681940951,
        "owned_by": meta.get("owned_by") or "xiaomi",
    }
    if ctx:
        obj.update({
            "context_length": ctx["context_length"],
            "context_window": ctx["context_length"],
            "max_input_tokens": ctx["context_length"],
            "max_output_tokens": ctx["max_output_tokens"],
        })
    return obj


async def discover_models() -> list:
    if config_manager.config.models:
        return _append_extra_models(config_manager.config.models.copy())
    return await _do_discover()


def get_models_list() -> list:
    if config_manager.config.models:
        return _append_extra_models(config_manager.config.models.copy())
    if _models_cache is not None:
        return _models_cache
    return []


async def _background_refresh():
    try:
        await _do_discover()
    except Exception as e:
        logger.error("[模型发现] 后台刷新失败: %s", e)


@router.get("/v1/models")
async def list_models(
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})
    asyncio.create_task(_background_refresh())
    models = get_models_list()
    return {"object": "list", "data": [_model_entry(m) for m in models]}


@router.post("/v1/models/refresh")
async def refresh_models(
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})
    models = await discover_models()
    return {"object": "list", "data": [_model_entry(m) for m in models]}


@router.get("/v1/models/{model_id}")
async def get_model(
    model_id: str,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})
    models = get_models_list()
    if model_id in models:
        return _model_entry(model_id)
    raise HTTPException(status_code=404, detail={"error": {"message": f"Model {model_id} not found"}})


# ─── 文本清洗辅助函数 ────────────────────────────────────────

TOOL_MARKER_SNIPPETS = ("antml:invoke", "MiMoML|tool_calls", "TOOL_CALL:", "<function_call", "调用工具")


def _strip_tool_result_blocks(text: str) -> str:
    """移除模型幻觉输出的 TOOL_RESULT 标签。

    模型看到上下文中 [TOOL_RESULT] 和 <tool_result> 格式后学会复述。
    移除所有已知格式。
    """
    if not text:
        return text
    cleaned = re.sub(r'\[TOOL_RESULT\]\s*', '', text, flags=re.IGNORECASE)
    cleaned = re.sub(r'\[/TOOL_RESULT\]\s*', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\[tool_result\s+id=\S+\]\s*', '', cleaned, flags=re.IGNORECASE)
    # XML 格式: <tool_result>...</tool_result>（模型学会的另一种格式）
    cleaned = re.sub(r'</?tool_result>\s*', '', cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _camel_case(name: str) -> str:
    """snake_case -> camelCase: web_search -> webSearch"""
    parts = name.split('_')
    return parts[0] + ''.join(p.capitalize() for p in parts[1:])


def _strip_tool_name_prefix(text: str, tool_names: list) -> str:
    """去掉模型作为独立 SSE 事件输出的工具名（如 'webSearch'）。

    处理 snake_case 和 camelCase 变体，大小写不敏感。
    """
    if not text or not tool_names:
        return text
    variants = []
    for n in tool_names:
        variants.append(re.escape(n))
        if '_' in n:
            variants.append(re.escape(_camel_case(n)))
    escaped = '|'.join(variants)
    cleaned = re.sub(rf'^({escaped})\s*\n?', '', text.strip(), flags=re.IGNORECASE)
    return cleaned.strip()


def _strip_mimo_prefix(text: str) -> str:
    """通用 MiMo 原生前缀清理（含 IGNORECASE）。

    在 mimo_client 层已过滤 SSE 事件，此处做兜底。
    """
    if not text:
        return text
    prefixes = ['webSearch', 'getTimeInfo', 'getTime', 'sessionSearch',
                'imageSearch', 'fileSearch', 'getLocation', 'webExtract',
                'getWeather', 'calculator']
    escaped = '|'.join(re.escape(p) for p in prefixes)
    cleaned = re.sub(rf'^({escaped})\s*\n?', '', text.strip(), flags=re.IGNORECASE)
    return cleaned.strip()


def _clean_response_text(text: str, tool_names: list = None) -> str:
    """综合文本清理管道：TOOL_RESULT + 工具前缀 + MiMo前缀 + 工具文本残留。"""
    text = _strip_tool_result_blocks(text)
    if tool_names:
        text = _strip_tool_name_prefix(text, tool_names)
    text = _strip_mimo_prefix(text)
    text = clean_tool_text(text)
    return text


# ─── Think 标签处理 ──────────────────────────────────────────

def _safe_flush(text: str) -> Tuple[str, str]:
    """分割文本为 (安全发送, 保留在缓冲区)。

    仅保留可能是 <think> 或 </think> 部分标签的最长后缀。
    其余全部立即刷新，避免 silence gap 导致客户端进入缓冲模式。
    """
    last_lt = text.rfind('<')
    if last_lt == -1:
        return text, ""
    suffix = text[last_lt:]
    if THINK_OPEN.startswith(suffix) or THINK_CLOSE.startswith(suffix):
        return text[:last_lt], suffix
    return text, ""


def _split_think(text: str) -> Tuple[str, str]:
    """从文本中分离 think 块和正文。

    Returns: (main_content, think_content)
    """
    start = text.find(THINK_OPEN)
    if start == -1:
        return text, ""

    end = text.find(THINK_CLOSE, start)
    if end == -1:
        return text[:start].strip(), text[start + len(THINK_OPEN):]

    think_content = text[start + len(THINK_OPEN):end]
    main = text[:start] + text[end + len(THINK_CLOSE):]
    return main.strip(), think_content


# ─── 响应构建 ─────────────────────────────────────────────────

def _build_response(
    msg_id: str, model: str,
    content: str = None, tool_calls: list = None,
    finish_reason: str = "stop", usage: dict = None
) -> OpenAIResponse:
    """统一构建 OpenAI 非流式响应。"""
    message = OpenAIMessage(role="assistant", content=content, tool_calls=tool_calls)
    usage_obj = None
    if usage:
        prompt = usage.get("promptTokens", 0)
        completion = usage.get("completionTokens", 0)
        native = usage.get("nativeUsage") or {}
        ctd = native.get("completion_tokens_details") or {}
        ptd = native.get("prompt_tokens_details") or {}
        reasoning = ctd.get("reasoning_tokens") or native.get("reasoningTokens") or native.get("reasoning_tokens") or 0
        cached = ptd.get("cached_tokens") or native.get("cachedTokens") or 0
        usage_obj = OpenAIUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            prompt_tokens_details={"cached_tokens": cached, "audio_tokens": 0},
            completion_tokens_details={
                "reasoning_tokens": reasoning, "audio_tokens": 0,
                "accepted_prediction_tokens": 0, "rejected_prediction_tokens": 0,
            },
        )
    return OpenAIResponse(
        id=msg_id, object="chat.completion",
        created=int(time.time()), model=model,
        choices=[OpenAIChoice(index=0, message=message, finish_reason=finish_reason)],
        usage=usage_obj or OpenAIUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0),
        system_fingerprint="fp_mimo2api"
    )


def _build_chunk(
    msg_id: str, model: str,
    content: str = None, reasoning: str = None,
    tool_calls: list = None, finish_reason: str = None,
    role: str = None, created: int = None
) -> str:
    """统一构建 SSE chunk 字符串。

    exclude_none=True 去除 null 字段，避免客户端因 message:null
    等非标准字段误判为非流式模式。
    reasoning 同时输出 reasoning 和 reasoning_content（RikkaHub 兼容）。
    """
    delta = OpenAIDelta(
        role=role, content=content,
        reasoning=reasoning, tool_calls=tool_calls
    )
    chunk = OpenAIResponse(
        id=msg_id, object="chat.completion.chunk",
        created=created if created is not None else int(time.time()),
        model=model,
        choices=[OpenAIChoice(index=0, delta=delta, finish_reason=finish_reason)]
    )
    data = chunk.dict(exclude_none=True)
    if reasoning:
        for choice in data.get('choices', []):
            d = choice.get('delta', {})
            if 'reasoning' in d:
                d['reasoning_content'] = reasoning
    return f"data: {json.dumps(data)}\n\n"




def _usage_only_chunk(msg_id: str, model: str, created: int, usage: dict) -> str:
    """stream_options.include_usage：流末发一个 choices 为空、只带 usage 的 chunk。"""
    prompt = (usage or {}).get("promptTokens", 0)
    completion = (usage or {}).get("completionTokens", 0)
    obj = {
        "id": msg_id, "object": "chat.completion.chunk",
        "created": created, "model": model, "choices": [],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }
    return f"data: {json.dumps(obj)}\n\n"

# ─── 聊天接口 ─────────────────────────────────────────────────



# ── /v1/embeddings：MiMo 后端无向量模型，如实回 501 ──
@router.post("/v1/embeddings")
async def embeddings():
    raise HTTPException(status_code=501, detail={"error": {
        "message": "embeddings is not supported: the MiMo backend has no embedding model. "
                   "Wire a real embedding backend (e.g. local bge) or use /v1/chat/completions.",
        "type": "invalid_request_error", "param": None, "code": "not_implemented",
    }})

@router.post("/v1/chat/completions")
async def chat_completions(
    request: OpenAIRequest,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    """OpenAI兼容的聊天接口。"""

    # 请求详录（参数一览，可从日志复原请求形态）
    logger.info("[请求] chat.completions model=%s messages=%d stream=%s tools=%d "
                "tool_choice=%s reasoning_effort=%s passthrough=%s audio=%s",
                request.model, len(request.messages or []), request.stream,
                len(request.tools) if request.tools else 0, request.tool_choice,
                request.reasoning_effort, request.passthrough, bool(request.audio))

    # # 请求日志（发版时关闭）
    # try:
    #     print(f"[REQ] model={request.model} stream={request.stream} "
    #           f"tools={len(request.tools) if request.tools else 0} "
    #           f"tool_choice={request.tool_choice} reasoning_effort={request.reasoning_effort}")
    #     try:
    #         logf = Path.home() / 'mimo_requests.log'
    #         if logf.exists() and logf.stat().st_size > 5 * 1024 * 1024:
    #             logf.write_text('')
    #         with open(str(logf), 'a') as rf:
    #             import datetime as dt2
    #             full = request.model_dump(exclude_none=True)
    #             full['_timestamp'] = dt2.datetime.now().isoformat()
    #             rf.write(json.dumps(full, ensure_ascii=False) + '\n')
    #     except Exception:
    #         pass
    # except Exception:
    #     pass

    # ── T4 对话→账号粘性绑定 ──
    # conv_id 由会话指纹匹配决定，可能在取账号之后才确定；因此先跨账号
    # 识别已有会话（得到 conv 归属），再按对话取账号。新对话绑到当前
    # 负载最低的账号，新建会话后回写绑定。同一对话固定用同一账号。
    _existing = _find_session_across_accounts(request.messages, request.model)
    if _existing:
        _owner_uid, _hint_conv = _existing
        config_manager.bind_conversation(_hint_conv, _owner_uid)
        account = config_manager.get_account_for_conversation(_hint_conv)
    else:
        account = config_manager.get_account_for_conversation(None)
    if not account:
        raise HTTPException(status_code=503, detail={"error": {"message": "no mimo account"}})

    # 转换 tools 为字典列表
    tools_dict = [t.dict() if hasattr(t, 'dict') else t for t in request.tools] if request.tools else None
    # 客户端自己声明的工具名：同名时优先归客户端执行（否则 shell 会被服务端截胡）
    client_tool_names = set(get_tool_names(tools_dict)) if tools_dict else set()
    # tool_choice=none：明确不调用工具 → 不注入工具定义，模型不会产生 tool_calls
    if request.tool_choice == "none":
        tools_dict = None
        client_tool_names = set()
    else:
        # T8：并入 contexts_tool（服务端上下文记录工具），模型可随时调用存取上下文
        tools_dict = with_contexts_tool(tools_dict)

    # 提取媒体和文本文件
    query_text, base64_medias, text_files, processed_msgs = extract_medias_from_messages(request.messages)
    effective_model = request.model

    # TTS via /v1/chat/completions：检测 audio 字段和 TTS 模型名
    if hasattr(request, 'audio') and request.audio and ('-tts' in effective_model or '-voicedesign' in effective_model):
        acct_tts = await _get_tts_account()
        voice_name = request.audio.get("voice", "alloy") if isinstance(request.audio, dict) else "alloy"
        user_content = ""
        synth_text = ""
        for msg in request.messages:
            if msg.role == "user" and isinstance(msg.content, str):
                user_content = msg.content
            elif msg.role == "assistant" and isinstance(msg.content, str):
                synth_text = msg.content
        if not synth_text:
            raise HTTPException(status_code=400, detail={"error": {"message": "assistant message is required for TTS"}})
        audio_bytes = await _tts_generate(effective_model, synth_text, voice_name, user_content, 1.0, acct_tts)
        import base64 as b64_mod
        b64_data = b64_mod.b64encode(audio_bytes).decode()
        now_ts = int(time.time())
        return JSONResponse(content={
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": now_ts,
            "model": effective_model,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "audio": {
                        "id": f"audio-{uuid.uuid4().hex[:12]}",
                        "data": b64_data,
                        "expires_at": now_ts + 3600,
                    },
                },
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    multi_medias = []
    if base64_medias:
        for media in base64_medias:
            media_obj = await upload_media_to_mimo(
                media["base64"], media["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)

    # 上传文本文件到 MiMo（同样走 multiMedias，mediaType="file"）
    if text_files:
        for tf in text_files:
            media_obj = await upload_text_file_to_mimo(
                tf["base64"], tf["filename"], tf["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)

    # 构建查询
    passthrough_mode = request.passthrough or config_manager.config.tools_passthrough

    # 服务端工具结果跨轮回灌：对话身份 + 上一轮暂存结果
    conv_key = _conversation_key(request.messages)
    pending_note = _format_server_results_note(_pop_server_results(conv_key))

    # 思考强度纯透传：客户端传了才开启并写入 modelConfig
    reasoning_effort = (request.reasoning_effort or "").strip().lower() or None
    thinking = bool(reasoning_effort)
    client = MimoClient(account)

    # 会话管理：通过消息指纹续接 MiMo conversationId
    conv_id, conv_is_new = _get_or_create_session(
        account.user_id, request.messages, request.model
    )
    # 新会话/续接后回写对话→账号绑定（同一对话固定同一账号）
    config_manager.bind_conversation(conv_id, account.user_id)
    # 立即用当前消息更新指纹（对新会话：设置初值；对已有会话：更新续接后的指纹）
    _update_session_fingerprint(account.user_id, conv_id, request.messages)

    # ── 投递去重：快照+抢占（无 await 间隙，并发下选择结果一致）──
    # 发送前登记本会话消息指纹，防并发连发/客户端重放重复投递；
    # 任何发送失败路径 release_delivered 还原，允许下一轮重发。
    pre_delivered = get_delivered(conv_id)
    claimed_fps = claim_delivered(conv_id, request.messages)
    # 新会话时构建全量 query，超长则根据模式裁剪或压缩
    needs_compression = conv_is_new and should_compress(request.messages)

    if not needs_compression:
        if conv_is_new:
            chunks = build_chunked_queries(
                request.messages, tools=tools_dict, passthrough=passthrough_mode
            )
            query = chunks[-1]
            for warmup_query in chunks[:-1]:
                try:
                    await client.call_api(warmup_query, False, effective_model, conversation_id=conv_id, internal=True)
                    logger.info("[QueryGuard] Sent warmup chunk (%d chars) to conv %s", len(warmup_query), conv_id[:8])
                except Exception as e:
                    logger.error("[QueryGuard] Warmup chunk failed: %s", e)
        else:
            query = build_query_from_messages(
                request.messages, tools=tools_dict, passthrough=passthrough_mode,
                continuation=True, conv_id=conv_id, delivered=pre_delivered
            )
    else:
        # 新会话且超长：根据 compression_mode 选择处理方式
        mode = config_manager.config.compression_mode
        if mode == "compress":
            # LLM 压缩模式：流式响应内部先提示再压缩
            query = None
        else:
            # 裁剪模式：直接裁剪，不需要 LLM 调用
            request.messages = truncate_messages(request.messages)
            _update_session_fingerprint(account.user_id, conv_id, request.messages)
            chunks = build_chunked_queries(
                request.messages, tools=tools_dict, passthrough=passthrough_mode
            )
            query = chunks[-1]
            for warmup_query in chunks[:-1]:
                try:
                    await client.call_api(warmup_query, False, effective_model, conversation_id=conv_id, internal=True)
                except Exception as e:
                    logger.error("[QueryGuard] Warmup chunk failed: %s", e)
            needs_compression = False  # 已裁剪，不需要流式压缩

    # 流式响应
    if request.stream:
        return StreamingResponse(
            _release_if_silent(
                _stream_response(client, query, thinking, effective_model, tools_dict, multi_medias, passthrough=passthrough_mode,
                             include_usage=bool((request.stream_options or {}).get("include_usage")),
                             conv_id=conv_id, account_id=account.user_id,
                             needs_compression=needs_compression,
                             raw_messages=request.messages if needs_compression else None,
                             raw_tools=tools_dict if needs_compression else None,
                             raw_passthrough=passthrough_mode if needs_compression else None,
                             effective_model=effective_model,
                             client_tool_names=client_tool_names,
                             conv_key=conv_key, pending_note=pending_note,
                             reasoning_effort=reasoning_effort),
                conv_id, claimed_fps),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            }
        )

    # 非流式响应
    if needs_compression:
        # 静默压缩（用户等待中，不额外提示）
        _, request.messages = await compress_messages(request.messages, effective_model, client)
        chunks = build_chunked_queries(
            request.messages, tools=tools_dict, passthrough=passthrough_mode
        )
        query = chunks[-1]
        for warmup_query in chunks[:-1]:
            try:
                await client.call_api(warmup_query, False, effective_model, conversation_id=conv_id, internal=True)
            except Exception as e:
                logger.error("[QueryGuard] Warmup chunk failed: %s", e)
    if pending_note and query:
        query += pending_note
    try:
        content, think_content, usage, citations, native_tool_calls = await client.call_api(
            query, thinking, effective_model, multi_medias, conversation_id=conv_id,
            reasoning_effort=reasoning_effort)

        # 保存用量
        if usage:
            _add_usage(request.model, usage.get("promptTokens", 0), usage.get("completionTokens", 0))
            _update_session_tokens(account.user_id, conv_id, usage.get("promptTokens", 0))

        # 首次消息：记录真实指纹
        _update_session_fingerprint(account.user_id, conv_id, request.messages)

        # 清理模型输出杂质
        content = _strip_tool_result_blocks(content)

        # 额外 think 块合并（与 /v1/responses 一致：_parse_think_tags 只剥第一个）
        remaining_thinks = []
        cleaned_content = re.sub(
            r'<think>(.*?)</think>',
            lambda m: remaining_thinks.append(m.group(1).strip()) or '',
            content,
            flags=re.DOTALL
        )
        remaining_thinks = [t for t in remaining_thinks if t]
        if remaining_thinks:
            content = cleaned_content.strip()
            extra_think = '\n'.join(remaining_thinks)
            think_content = (think_content + '\n' + extra_think).strip() if think_content else extra_think

        msg_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"

        # 提取工具调用
        tool_names = []
        tool_calls = None
        _raw_for_marker = content
        if tools_dict:
            tool_names = get_tool_names(tools_dict)
            # 优先采用上游原生 toolCalls（v2.6 直接按 OpenAI 协议下发）。
            # 上游会自行执行并回失败回执，所以本端拿到调用后立即废弃该会话，
            # 下一轮用完整历史新建会话（避免上游上下文里残留失败回执）。
            if native_tool_calls:
                known = set(tool_names)
                tool_calls = [normalize_native_tool_call(tc) for tc in native_tool_calls]
                tool_calls = [tc for tc in tool_calls if tc and _tool_call_name(tc) in known]
                if tool_calls:
                    logger.info("[工具调用] chat(非流式) 上游原生 toolCalls %d 个: %s，废弃会话 %s",
                                len(tool_calls), [_tool_call_name(tc) for tc in tool_calls],
                                (conv_id or "")[:12])
                    _remove_session(account.user_id, conv_id)
            if not tool_calls:
                result = extract_tool_call(content, tool_names)
                if result:
                    if result[0]:
                        tool_calls = result[0]  # List[Dict]
                    if result[1] is not None:
                        content = result[1]  # 使用清理后的文本（含 MiMoML 残留清理）

        # 清洗工具名前缀
        # 未命中工具调用时兜底清洗标记残留；命中时 extract_tool_call 已返回清洗后文本，不可再 clean（会抹掉标记）
        if not tool_calls:
            content = clean_tool_text(content)
        content = _strip_tool_name_prefix(content, tool_names)

        # 格式失败反馈（非流式）：出现过工具标记但没解析出调用 → 明确告知格式，打断瞎猜循环
        if tools_dict and not tool_calls and _raw_for_marker and any(
            mk in _raw_for_marker for mk in TOOL_MARKER_SNIPPETS
        ):
            logger.warning("[工具调用] chat(非流式) 检测到工具标记但未解析出调用，已回格式提示")
            content = (content or "").rstrip() + "\n\n[工具调用未识别，已跳过；如需调用请改用 ```tool_call JSON 格式重发]"

        # T2/T8 工具归属拆分：服务端工具（registry：contexts_tool / list_files / shell）
        # 由本端执行，结果即回复；其余为客户端工具 → 标准 tool_calls 回传客户端执行
        # （与 /v1/responses 行为一致）
        server_text = None
        if tool_calls:
            _tc_names = [_tool_call_name(tc) for tc in tool_calls]
            logger.info("[工具调用] chat(非流式) 待拆分 %d 个: %s", len(tool_calls), _tc_names)
            tool_calls, server_text, _server_results = _execute_tool_calls(tool_calls, client_tool_names)
            if tool_calls and _server_results:
                # 混合调用：服务端结果暂存，下一轮作为上下文回灌，避免混进正文
                _remember_server_results(conv_key, _server_results)
                server_text = None
            logger.info("[工具调用] chat(非流式) 拆分结果：客户端 %d 个 %s，服务端结果 %s",
                        len(tool_calls or []), [_tool_call_name(tc) for tc in tool_calls or []],
                        "有" if server_text else "无")

        if tool_calls:
            logger.info("[完成] chat.completions 非流式 finish=tool_calls content=%d字 think=%d字 "
                        "client_tools=%s usage=%s",
                        len(server_text or ""), len(think_content or ""),
                        [_tool_call_name(tc) for tc in tool_calls],
                        trunc(usage, 200))
            return _build_response(
                msg_id, request.model,
                content=server_text, tool_calls=tool_calls,
                finish_reason="tool_calls", usage=usage
            )
        else:
            if server_text:
                # 纯服务端工具：执行结果即回复
                content = server_text
            full_content = content
            if think_content:
                full_content = f"{THINK_OPEN}{think_content}{THINK_CLOSE}\n{content}"
            logger.info("[完成] chat.completions 非流式 finish=stop content=%d字 think=%d字 usage=%s",
                        len(content or ""), len(think_content or ""), trunc(usage, 200))
            return _build_response(
                msg_id, request.model,
                content=full_content, finish_reason="stop", usage=usage
            )

    except RiskControlError as e:
        release_delivered(conv_id, claimed_fps)
        logger.warning("[风控] chat.completions 非流式被熔断: %s", e)
        raise HTTPException(status_code=e.status_code or 403, detail={"error": {
            "message": str(e), "type": "risk_control", "code": "risk_control",
        }})
    except MimoApiError as e:
        release_delivered(conv_id, claimed_fps)
        logger.error("[上游错误] chat.completions 非流式 MiMo HTTP %s: %s",
                     e.status_code, trunc(e.response_body, 300))
        raise HTTPException(status_code=e.status_code, detail={"error": {"message": f"MiMo API: {e.response_body[:200]}"}})
    except Exception as e:
        release_delivered(conv_id, claimed_fps)
        logger.exception("[错误] chat.completions 非流式异常: %s", e)
        raise HTTPException(status_code=500, detail={"error": {"message": str(e)}})


async def _stream_response(
    client: MimoClient, query: str, thinking: bool, model: str,
    tools: list = None, multi_medias: list = None,
    passthrough: bool = False,
    conv_id: str = None, account_id: str = None,
    needs_compression: bool = False,
    raw_messages: list = None,
    raw_tools: list = None,
    raw_passthrough: bool = False,
    effective_model: str = None,
    client_tool_names: set = None,
    conv_key: str = None,
    pending_note: str = "",
    reasoning_effort: Optional[str] = None,
    include_usage: bool = False,
    emit_initial: bool = True,
    _depth: int = 0,
    _msg_id: str = None,
    _created_t: int = None,
):
    last_usage = None  # 兜底初始化，避免 include_usage 分支引用未定义变量
    """流式响应生成器。

    行为矩阵：
    | 场景              | reasoning  | content             |
    | 无 tools          | 流式       | 流式                |
    | 有 tools+无工具调用 | 流式      | 流式                |
    | 有 tools+有工具调用 | 流式      | 不发（发 tool_calls）|

    修复 v4.1：
    - 统一使用 full_content 进行工具调用提取（而非 content_buffer）
    - 捕获 httpx.ReadTimeout
    - 无工具调用时也清理工具名前缀
    """
    msg_id = _msg_id or f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created_t = _created_t if _created_t is not None else int(time.time())

    # 初始 role delta（递归续轮不再发）
    if emit_initial:
        yield _build_chunk(msg_id, model, created=created_t, role="assistant")

    # 压缩模式：先提示，再根据模式裁剪/压缩，然后重建 query
    if needs_compression and raw_messages:
        mode = "compress"  # 默认 LLM 压缩（裁剪模式已在 chat_completions 里处理）
        if mode == "compress":
            yield _build_chunk(msg_id, model, created=created_t, content="正在压缩上下文，请稍候...")
            logger.info("[压缩] chat(流式) 开始 LLM 压缩 %d 条消息", len(raw_messages))
            _, compressed_msgs = await compress_messages(raw_messages, effective_model, client)
        else:
            yield _build_chunk(msg_id, model, created=created_t, content="正在裁剪上下文，请稍候...")
            compressed_msgs = truncate_messages(raw_messages)
        chunks = build_chunked_queries(
            compressed_msgs, tools=raw_tools, passthrough=raw_passthrough
        )
        query = chunks[-1]
        for warmup_query in chunks[:-1]:
            try:
                await client.call_api(warmup_query, False, effective_model, conversation_id=conv_id, internal=True)
            except Exception as e:
                logger.error("[QueryGuard] Warmup chunk failed: %s", e)
        yield _build_chunk(msg_id, model, created=created_t, content="处理完成，正在生成回复...")

    # 上一轮混合调用暂存的服务端工具结果：作为上下文回灌
    if pending_note and query:
        query += pending_note

    has_tools = tools is not None

    try:
        if has_tools:
            # ═══════════════════════════════════════════════════
            # 有工具定义：reasoning 流式，正文通过筛分流式
            # sieve 实时分离 TOOL_CALL 文本与普通正文
            # ═══════════════════════════════════════════════════
            tool_names = get_tool_names(tools)
            sieve = StreamSieve(
                mode='tool_call',
                parse_fn=lambda text: extract_tool_call(text, tool_names),
            )
            collected_tool_calls = []
            saw_marker = False  # 是否见过工具标记（格式失败反馈用）
            content_buffer_chunks = []  # 工具调用命中后的正文缓冲（命中前正文实时流出）
            in_think = False
            buffer = ""
            last_usage = None

            pending_text = ""
            native_tool_calls = []  # 上游原生 toolCalls（v2.6）
            async for sse_data in stream_chat(
                client, query, thinking, model, multi_medias,
                conversation_id=conv_id, reasoning_effort=reasoning_effort,
                stop_on_tool_calls=set(tool_names),
            ):
                stype = sse_data.get("type")
                if stype == "usage":
                    last_usage = sse_data
                    continue
                if stype == "tool_results":
                    # 上游自执行工具的回执，本端不要（结果由客户端执行）
                    continue
                if stype == "tool_calls":
                    known = set(tool_names)
                    for _tc in sse_data.get("data") or []:
                        _norm = normalize_native_tool_call(_tc)
                        if _norm and _tool_call_name(_norm) in known:
                            native_tool_calls.append(_norm)
                    continue
                chunk = sse_data.get("content", "")
                if not chunk:
                    continue

                if not saw_marker and any(mk in chunk for mk in TOOL_MARKER_SNIPPETS):
                    saw_marker = True

                buffer += chunk.replace("\x00", "")

                # 处理 think 标签
                while True:
                    if not in_think:
                        idx = buffer.find(THINK_OPEN)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                # Feed through sieve — 工具命中前正文实时流出，命中后缓冲
                                for ev in sieve.feed(safe):
                                    if ev.type == 'text':
                                        clean = _clean_response_text(ev.data, tool_names)
                                        if clean:
                                            if collected_tool_calls:
                                                content_buffer_chunks.append(clean)
                                            else:
                                                yield _build_chunk(msg_id, model, created=created_t, content=clean)
                                    elif ev.type == 'tool_calls':
                                        collected_tool_calls.extend(ev.data)
                            in_think = True
                            buffer = buffer[idx + len(THINK_OPEN):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            for ev in sieve.feed(safe):
                                if ev.type == 'text':
                                    clean = _clean_response_text(ev.data, tool_names)
                                    if clean:
                                        if collected_tool_calls:
                                            content_buffer_chunks.append(clean)
                                        else:
                                            yield _build_chunk(msg_id, model, created=created_t, content=clean)
                                elif ev.type == 'tool_calls':
                                    collected_tool_calls.extend(ev.data)
                        buffer = keep
                        break
                    else:
                        idx = buffer.find(THINK_CLOSE)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                yield _build_chunk(msg_id, model, created=created_t, reasoning=safe)
                            in_think = False
                            buffer = buffer[idx + len(THINK_CLOSE):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            yield _build_chunk(msg_id, model, created=created_t, reasoning=safe)
                        buffer = keep
                        break

            # 正文留在 buffer 中的追加到 sieve
            if buffer and not in_think:
                for ev in sieve.feed(buffer):
                    if ev.type == 'text':
                        clean = _clean_response_text(ev.data, tool_names)
                        if clean:
                            if collected_tool_calls:
                                content_buffer_chunks.append(clean)
                            else:
                                yield _build_chunk(msg_id, model, created=created_t, content=clean)
                    elif ev.type == 'tool_calls':
                        collected_tool_calls.extend(ev.data)

            # 上游原生 toolCalls 优先：客户端工具直接回传，不再走上游自执行。
            # 该轮上游会话已产生失败回执（上游会在我们 return 前先执行），
            # 必须废弃 conv；下一轮按完整历史新建会话。
            if native_tool_calls:
                collected_tool_calls = native_tool_calls + collected_tool_calls
                logger.info("[工具调用] chat(流式) 上游原生 toolCalls %d 个: %s，废弃会话 %s",
                            len(native_tool_calls),
                            [_tool_call_name(tc) for tc in native_tool_calls],
                            (conv_id or "")[:12])
                _remove_session(account_id, conv_id)

            # 刷新 sieve，回收最终残留 text/tool_calls
            for ev in sieve.flush():
                if ev.type == 'text':
                    clean = _clean_response_text(ev.data, tool_names)
                    if clean:
                        if collected_tool_calls:
                            content_buffer_chunks.append(clean)
                        else:
                            yield _build_chunk(msg_id, model, created=created_t, content=clean)
                elif ev.type == 'tool_calls':
                    collected_tool_calls.extend(ev.data)

            # 格式失败反馈（流式）：见过工具标记但没解析出调用 → 明确告知格式，打断瞎猜循环
            if not collected_tool_calls and saw_marker and not native_tool_calls:
                logger.warning("[工具调用] chat(流式) 检测到工具标记但未解析出调用，已回格式提示")
                yield _build_chunk(msg_id, model, created=created_t,
                                   content="\n\n[工具调用未识别，已跳过；如需调用请改用 ```tool_call JSON 格式重发]")

            if collected_tool_calls:
                # T2/T8 工具归属拆分：服务端工具本端执行（结果即正文），
                # 客户端工具 → 只发 tool_calls（不发模型正文，避免同条消息 content+tool_calls）
                logger.info("[工具调用] chat(流式) 待拆分 %d 个: %s",
                            len(collected_tool_calls), [_tool_call_name(tc) for tc in collected_tool_calls])
                client_tc, server_text, server_results = _execute_tool_calls(collected_tool_calls, client_tool_names)
                logger.info("[工具调用] chat(流式) 拆分结果：客户端 %d 个 %s，服务端结果 %s",
                            len(client_tc or []), [_tool_call_name(tc) for tc in client_tc or []],
                            "有" if server_text else "无")
            else:
                client_tc, server_text, server_results = None, None, []

            if client_tc:
                # 混合调用：服务端结果不塞进 assistant content（OpenCode 会当正文），
                # 暂存到下一轮请求构建 query 时回灌。
                if server_results:
                    _remember_server_results(conv_key, server_results)
                streaming_tc = [{**tc, "index": i} for i, tc in enumerate(client_tc)]
                yield _build_chunk(msg_id, model, created=created_t,
                                   tool_calls=streaming_tc, finish_reason="tool_calls")
            elif server_text and server_results and _depth < 3:
                # 纯服务端工具：不结束本轮，把结果回灌给模型继续生成。
                if native_tool_calls:
                    follow_conv = uuid.uuid4().hex[:32]
                    follow_query = _build_server_followup_query(
                        server_results, tools, passthrough,
                        base_query=query or "", is_native=True,
                        native_calls=collected_tool_calls,
                    )
                else:
                    follow_conv = conv_id
                    follow_query = _build_server_followup_query(
                        server_results, tools, passthrough,
                    )
                logger.info("[工具调用] chat(流式) 纯服务端工具 %s，回灌结果继续（depth=%d, conv=%s）",
                            [_tool_call_name(tc) for tc in collected_tool_calls],
                            _depth + 1, (follow_conv or "")[:12])
                async for _chunk in _stream_response(
                    client, follow_query, thinking, model, tools, multi_medias,
                    passthrough=passthrough, conv_id=follow_conv,
                    account_id=account_id, effective_model=effective_model,
                    client_tool_names=client_tool_names, conv_key=conv_key,
                    reasoning_effort=reasoning_effort, include_usage=include_usage,
                    emit_initial=False, _depth=_depth + 1,
                    _msg_id=msg_id, _created_t=created_t,
                ):
                    yield _chunk
                return
            else:
                if server_text:
                    # 纯服务端工具（深度耗尽）：执行结果即回复
                    yield _build_chunk(msg_id, model, created=created_t, content=server_text)
                else:
                    # 无工具调用：补发缓冲正文后再发 stop
                    for _buffered in content_buffer_chunks:
                        yield _build_chunk(msg_id, model, created=created_t, content=_buffered)
                yield _build_chunk(msg_id, model, created=created_t, finish_reason="stop")
            if include_usage and last_usage:
                yield _usage_only_chunk(msg_id, model, created_t, last_usage)
            yield "data: [DONE]\n\n"
            logger.info("[完成] chat(流式) 客户端 tool_calls=%s 服务端执行=%s usage=%s",
                        [_tool_call_name(tc) for tc in client_tc or []],
                        "有" if server_text else "无", trunc(last_usage, 200))
            if last_usage:
                _add_usage(model, last_usage.get("promptTokens", 0), last_usage.get("completionTokens", 0))
                _update_session_tokens(account_id, conv_id, last_usage.get("promptTokens", 0))

        else:
            # ═══════════════════════════════════════════════════
            # 无工具定义：实时流式输出
            # ═══════════════════════════════════════════════════
            buffer = ""
            in_think = False
            last_usage = None

            pending_text = ""
            async for sse_data in stream_chat(
                client, query, thinking, model, multi_medias,
                conversation_id=conv_id, reasoning_effort=reasoning_effort,
            ):
                if sse_data.get("type") == "usage":
                    last_usage = sse_data
                    continue
                chunk = sse_data.get("content", "")
                if not chunk:
                    continue

                buffer += chunk.replace("\x00", "")

                while True:
                    if not in_think:
                        idx = buffer.find(THINK_OPEN)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                clean = _clean_response_text(safe)
                                if clean:
                                    yield _build_chunk(msg_id, model, created=created_t, content=clean)
                            in_think = True
                            buffer = buffer[idx + len(THINK_OPEN):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            clean = _clean_response_text(safe)
                            if clean:
                                yield _build_chunk(msg_id, model, created=created_t, content=clean)
                        buffer = keep
                        break
                    else:
                        idx = buffer.find(THINK_CLOSE)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                yield _build_chunk(msg_id, model, created=created_t, reasoning=safe)
                            in_think = False
                            buffer = buffer[idx + len(THINK_CLOSE):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            yield _build_chunk(msg_id, model, created=created_t, reasoning=safe)
                        buffer = keep
                        break

            # 发送剩余内容
            if buffer:
                clean = _clean_response_text(buffer)
                if clean:
                    if in_think:
                        yield _build_chunk(msg_id, model, created=created_t, reasoning=clean)
                    else:
                        yield _build_chunk(msg_id, model, created=created_t, content=clean)

            yield _build_chunk(msg_id, model, created=created_t, finish_reason="stop")
            if include_usage and last_usage:
                yield _usage_only_chunk(msg_id, model, created_t, last_usage)
            yield "data: [DONE]\n\n"
            logger.info("[完成] chat(流式·无工具) usage=%s", trunc(last_usage, 200))
            if last_usage:
                _add_usage(model, last_usage.get("promptTokens", 0), last_usage.get("completionTokens", 0))
                _update_session_tokens(account_id, conv_id, last_usage.get("promptTokens", 0))

    except httpx.ReadTimeout:
        # 连接读取超时 — 发送优雅结束
        logger.warning("[上游错误] chat(流式) 读取超时，提前结束")
        yield _build_chunk(msg_id, model, created=created_t, finish_reason="length")
        if include_usage and last_usage:
            yield _usage_only_chunk(msg_id, model, created_t, last_usage)
        yield "data: [DONE]\n\n"
    except RiskControlError as e:
        logger.warning("[风控] chat(流式) 被熔断: %s", e)
        error_data = {"error": {"message": str(e), "type": "risk_control",
                                "code": e.status_code or 403}}
        yield f"data: {json.dumps(error_data)}\n\n"
        if include_usage and last_usage:
            yield _usage_only_chunk(msg_id, model, created_t, last_usage)
        yield "data: [DONE]\n\n"
    except MimoApiError as e:
        logger.error("[上游错误] chat(流式) MiMo HTTP %s: %s", e.status_code, trunc(e.response_body, 300))
        error_data = {"error": {"message": f"MiMo API {e.status_code}: {e.response_body[:200]}",
                                "type": "upstream_error", "code": e.status_code}}
        yield f"data: {json.dumps(error_data)}\n\n"
        if include_usage and last_usage:
            yield _usage_only_chunk(msg_id, model, created_t, last_usage)
        yield "data: [DONE]\n\n"
    except Exception as e:
        tb = __import__("traceback").format_exc()
        logger.error("[错误] chat(流式) 异常: %s\n%s", e, tb)
        yield f"data: {json.dumps({'error': {'message': str(e)}})}\n\n"
        if include_usage and last_usage:
            yield _usage_only_chunk(msg_id, model, created_t, last_usage)
        yield "data: [DONE]\n\n"


# ─── TTS (语音合成) ──────────────────────────────────────────
import hashlib as _hashlib

TT_API_BASE = "https://aistudio.xiaomimimo.com"

VOICE_MAP = {
    "alloy": "冰糖", "echo": "茉莉", "fable": "白桦",
    "onyx": "苏打", "nova": "Mia", "shimmer": "Chloe",
}

# 模型发现列表里的短别名：上游 tts/v2/generate 只认规范名，此处归一化
TTS_MODEL_ALIASES = {
    "mimo-v2.5-tts-vd": "mimo-v2.5-tts-voicedesign",
    "mimo-v2.5-tts-vc": "mimo-v2.5-tts-voiceclone",
}


def _generate_style(speed: float, style_hint: str = "") -> str:
    """从 OpenAI speed 参数生成 MiMo 风格描述。"""
    if style_hint:
        return style_hint
    if speed < 0.8:
        return "语速较慢，声音沉稳柔和"
    if speed > 1.2:
        return "语速稍快，声音明亮有活力"
    return "语速正常，声音自然流畅"


async def _get_tts_account():
    """获取有 TTS 凭证的账号（优先未处于风控冷却期的）。"""
    accounts = config_manager.config.mimo_accounts
    if not accounts:
        raise HTTPException(status_code=503, detail={"error": {"message": "no mimo accounts configured"}})
    ready = [a for a in accounts if not _is_cooling(a)] or accounts
    for a in ready:
        if a.xiaomichatbot_ph and a.service_token and a.user_id:
            return a
    raise HTTPException(status_code=503, detail={"error": {"message": "no account with complete TTS credentials"}})


async def _tts_generate(
    model: str, text: str, voice_name: str,
    style_hint: str, speed: float, acct,
) -> bytes:
    """执行 TTS 全流程：创建对话 -> 提交任务 -> 轮询 -> 下载音频。"""
    model = TTS_MODEL_ALIASES.get(model, model)
    if model.endswith("-voicedesign"):
        user_content = style_hint or "生成一个自然流畅的声音"
        audio_config = {"format": "wav"}
    elif model.endswith("-voiceclone"):
        user_content = ""
        if not voice_name or voice_name == "alloy" or "," not in str(voice_name):
            raise HTTPException(status_code=400, detail={"error": {"message": "voiceclone requires voice=data:audio/...;base64,..."}})
        mime_type = "audio/wav"
        if ";" in voice_name:
            mime_part = voice_name.split(";")[0].replace("data:", "", 1)
            if mime_part:
                mime_type = mime_part
        uploaded = await upload_media_to_mimo(voice_name, mime_type, acct, model="mimo-v2.5")
        if not uploaded or not uploaded.get("fileUrl"):
            raise HTTPException(status_code=502, detail={"error": {"message": "voiceclone audio upload failed"}})
        audio_config = {"format": "wav", "voice": uploaded["fileUrl"]}
    else:
        mimo_voice = VOICE_MAP.get(voice_name, voice_name)
        user_content = _generate_style(speed, style_hint)
        audio_config = {"format": "wav", "voice": mimo_voice}

    ph = acct.xiaomichatbot_ph
    _risk_guard.check(acct)  # 风控冷却期内不打上游
    conversation_id = uuid.uuid4().hex[:32]
    msg_id = uuid.uuid4().hex[:32]
    cookies = {"serviceToken": acct.service_token, "userId": acct.user_id, "xiaomichatbot_ph": ph}
    base_headers = _browser_headers(acct)

    async with httpx.AsyncClient(timeout=300) as client:
        sr = await client.post(
            f"{TT_API_BASE}/open-apis/chat/conversation/save",
            params={"xiaomichatbot_ph": ph},
            json={"conversationId": conversation_id, "title": "新对话", "type": "tts"},
            headers=base_headers,
            cookies=cookies,
        )
        if sr.status_code != 200 or sr.json().get("code") != 0:
            raise HTTPException(status_code=502, detail={"error": {"message": "TTS conversation create failed"}})

        r = await client.post(
            f"{TT_API_BASE}/open-apis/tts/v2/generate",
            params={"xiaomichatbot_ph": ph},
            json={
                "conversationId": conversation_id,
                "msgId": msg_id,
                "content": {
                    "messages": [
                        {"role": "user", "content": user_content},
                        {"role": "assistant", "content": text},
                    ],
                    "audio": audio_config,
                },
                "modelConfig": {"modelCode": model, "scene": "BRIEF_DESCRIPTION"},
            },
            headers=base_headers,
            cookies=cookies,
        )
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail={"error": {"message": f"TTS generate failed: {r.status_code}"}})
        rdata = r.json()
        if rdata.get("code") != 0:
            raise HTTPException(status_code=502, detail={"error": {"message": f"TTS generate error: {rdata.get('msg', 'unknown')}"}})
        task_id = rdata["data"]["taskId"]

        for _ in range(180):
            await asyncio.sleep(await _poll_gap())
            sr = await client.get(
                f"{TT_API_BASE}/open-apis/tts/generateStatus",
                params={"xiaomichatbot_ph": ph, "taskId": task_id},
                headers=base_headers,
                cookies=cookies,
            )
            if sr.status_code != 200:
                continue
            sdata = sr.json()
            if sdata.get("code") != 0:
                continue
            status = sdata["data"].get("status")
            if status == "success":
                audio_url = sdata["data"]["audioUrl"]
                break
            elif status == "failed":
                raise HTTPException(status_code=502, detail={"error": {"message": "TTS generation failed"}})
        else:
            raise HTTPException(status_code=504, detail={"error": {"message": "TTS generation timed out"}})

        ar = await client.get(audio_url)
        if ar.status_code not in (200, 206):
            raise HTTPException(status_code=502, detail={"error": {"message": "TTS audio download failed"}})
        return ar.content


@router.post("/v1/audio/speech")
async def tts_speech(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """OpenAI 兼容 TTS 接口 — POST /v1/audio/speech"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    body = await request.json()
    text = body.get("input", "")
    if not text:
        raise HTTPException(status_code=400, detail={"error": {"message": "input is required"}})

    model = body.get("model", "mimo-v2.5-tts")
    voice_name = body.get("voice", "alloy")
    speed = body.get("speed", 1.0)
    resp_format = body.get("response_format", "wav")
    style_hint = body.get("style", "")

    acct = await _get_tts_account()
    try:
        audio_bytes = await _tts_generate(model, text, voice_name, style_hint, speed, acct)
    except RiskControlError as e:
        raise HTTPException(status_code=e.status_code or 403, detail={"error": {
            "message": str(e), "type": "risk_control", "code": "risk_control",
        }})

    content_type = "audio/wav"
    if resp_format in ("wav",):
        content_type = "audio/wav"

    return Response(content=audio_bytes, media_type=content_type)


# ─── ASR (语音识别) ──────────────────────────────────────────


async def _asr_upload_audio(audio_bytes: bytes, filename: str, acct) -> str:
    """上传音频到小米存储，返回 resourceUrl。"""
    md5 = _hashlib.md5(audio_bytes).hexdigest()
    ph = acct.xiaomichatbot_ph
    cookies = {"serviceToken": acct.service_token, "userId": acct.user_id, "xiaomichatbot_ph": ph}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://aistudio.xiaomimimo.com/",
        "Origin": "https://aistudio.xiaomimimo.com",
    }

    async with httpx.AsyncClient(timeout=60) as client:
        info_res = await client.post(
            f"{TT_API_BASE}/open-apis/resource/genUploadInfo",
            params={"xiaomichatbot_ph": ph},
            json={"fileName": filename},
            headers=headers,
            cookies=cookies,
        )
        info_data = info_res.json()
        if info_data.get("code") != 0 or not info_data.get("data"):
            raise HTTPException(status_code=502, detail={"error": {"message": f"ASR upload info failed: {info_data}"}})

        upload_url = info_data["data"]["uploadUrl"]
        resource_url = info_data["data"]["resourceUrl"]

        put_headers = {"Content-Type": "application/octet-stream"}
        put_res = await client.put(upload_url, content=audio_bytes, headers=put_headers)
        if put_res.status_code != 200:
            raise HTTPException(status_code=502, detail={"error": {"message": f"ASR upload PUT failed: {put_res.status_code}"}})

        return resource_url


async def _asr_recognize(audio_url: str, language: str, acct) -> str:
    """调用 MiMo ASR 识别，返回识别文本。"""
    ph = acct.xiaomichatbot_ph
    _risk_guard.check(acct)  # 风控冷却期内不打上游
    conversation_id = uuid.uuid4().hex[:32]
    msg_id = uuid.uuid4().hex[:32]
    cookies = {"serviceToken": acct.service_token, "userId": acct.user_id, "xiaomichatbot_ph": ph}
    base_headers = _browser_headers(acct)

    async with httpx.AsyncClient(timeout=120) as client:
        # 先创建对话
        sr = await client.post(
            f"{TT_API_BASE}/open-apis/chat/conversation/save",
            params={"xiaomichatbot_ph": ph},
            json={"conversationId": conversation_id, "title": "ASR", "type": "asr"},
            headers=base_headers,
            cookies=cookies,
        )
        if sr.status_code != 200 or sr.json().get("code") != 0:
            raise HTTPException(status_code=502, detail={"error": {"message": "ASR conversation create failed"}})

        r = await client.post(
            f"{TT_API_BASE}/open-apis/asr/recognize",
            params={"xiaomichatbot_ph": ph},
            json={
                "conversationId": conversation_id,
                "msgId": msg_id,
                "audioUrl": audio_url,
                "language": language,
                "modelConfig": {"modelCode": "mimo-v2.5-asr"},
            },
            headers=base_headers,
            cookies=cookies,
        )
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail={"error": {"message": f"ASR recognize failed: {r.status_code}"}})
        rdata = r.json()
        if rdata.get("code") != 0:
            raise HTTPException(status_code=502, detail={"error": {"message": f"ASR recognize error: {rdata.get('msg', 'unknown')}"}})
        task_id = rdata["data"]["taskId"]

        for _ in range(60):
            await asyncio.sleep(await _poll_gap())
            sr = await client.get(
                f"{TT_API_BASE}/open-apis/asr/recognizeStatus",
                params={"xiaomichatbot_ph": ph, "taskId": task_id},
                headers=base_headers,
                cookies=cookies,
            )
            if sr.status_code != 200:
                continue
            sdata = sr.json()
            if sdata.get("code") != 0:
                continue
            data = sdata.get("data", {})
            status = data.get("status")
            if status == "success":
                return data.get("text", "")
            elif status == "failed":
                raise HTTPException(status_code=502, detail={"error": {"message": "ASR recognition failed"}})

        raise HTTPException(status_code=504, detail={"error": {"message": "ASR recognition timed out"}})


@router.post("/v1/audio/transcriptions")
async def asr_transcriptions(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """OpenAI Whisper 兼容 ASR 接口 — POST /v1/audio/transcriptions

    multipart/form-data:
      - file: 音频文件 (必需)
      - model: 模型名 (默认 mimo-v2.5-asr，可忽略)
      - language: 语言代码 (默认 auto)
      - response_format: json | text (默认 json)
    """
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    form = await request.form()
    file = form.get("file")
    if not file:
        raise HTTPException(status_code=400, detail={"error": {"message": "file is required"}})

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail={"error": {"message": "empty audio file"}})

    filename = getattr(file, "filename", "audio.mp3") or "audio.mp3"
    language = form.get("language", "auto")
    response_format = form.get("response_format", "json")

    acct = await _get_tts_account()
    try:
        audio_url = await _asr_upload_audio(audio_bytes, filename, acct)
        text = await _asr_recognize(audio_url, language, acct)
    except RiskControlError as e:
        raise HTTPException(status_code=e.status_code or 403, detail={"error": {
            "message": str(e), "type": "risk_control", "code": "risk_control",
        }})

    if response_format == "text":
        return Response(content=text, media_type="text/plain")
    return {"text": text}


# ─── 管理页面 ─────────────────────────────────────────────────

from pathlib import Path as _Path
_ADMIN_HTML = (_Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")


@router.get("/admin")
@router.get("/")
async def admin_page(username: str = Depends(verify_admin)):
    from starlette.responses import HTMLResponse
    return HTMLResponse(_ADMIN_HTML)


# ─── 账号管理 API ─────────────────────────────────────────────

import re as _re
from datetime import datetime as _dt


@router.get("/api/accounts")
async def list_accounts(username: str = Depends(verify_admin)):
    accounts = []
    for acc in config_manager.config.mimo_accounts:
        token = acc.service_token
        masked = token[:16] + "..." + token[-6:] if len(token) > 22 else "***"
        accounts.append({
            "user_id": acc.user_id,
            "token_masked": masked,
            "is_valid": acc.is_valid,
            "login_time": acc.login_time,
            "last_test": acc.last_test,
        })
    return {"accounts": accounts}


@router.post("/api/account/import-cookie")
async def import_cookie(request: Request, username: str = Depends(verify_admin)):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "invalid json")

    st = (data.get("serviceToken") or "").strip()
    uid = (data.get("userId") or "").strip()
    ph = (data.get("xiaomichatbot_ph") or "").strip()

    if not st or not uid or not ph:
        return {"ok": False, "error": "缺少必要字段 (serviceToken, userId, xiaomichatbot_ph)"}

    return await _validate_and_save(st, uid, ph)


@router.post("/api/account/import-curl")
async def import_curl(request: Request, username: str = Depends(verify_admin)):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "invalid json")

    curl = (data.get("curl") or "").strip()
    if not curl:
        return {"ok": False, "error": "请提供 cURL 命令"}

    cookie_match = _re.search(r"(?:-b|--cookie)\s+'([^']+)'", curl)
    if not cookie_match:
        cookie_match = _re.search(r"-H\s+'Cookie:\s*([^']+)'", curl)
    if not cookie_match:
        return {"ok": False, "error": "未从 cURL 中找到 Cookie"}

    cookies = cookie_match.group(1)
    st_m = _re.search(r'serviceToken="?([^";\s]+)', cookies)
    uid_m = _re.search(r'userId=(\d+)', cookies)
    ph_m = _re.search(r'xiaomichatbot_ph="?([^";\s]+)', cookies)

    if not st_m or not uid_m or not ph_m:
        return {"ok": False, "error": "未从 Cookie 中提取到 serviceToken/userId/xiaomichatbot_ph"}

    return await _validate_and_save(st_m.group(1), uid_m.group(1), ph_m.group(1))


async def _probe_account(client) -> str:
    """无残留探活：临时会话发一条最小消息，成功后立刻删掉该会话。"""
    probe_conv = uuid.uuid4().hex[:32]
    content, _, _, _, _ = await client.call_api("hi", False, conversation_id=probe_conv, internal=True)
    try:
        await client.delete_conversations([probe_conv])
    except Exception:
        pass  # 删除失败不影响探活结论
    return content or ""


async def _validate_and_save(service_token: str, user_id: str, xiaomichatbot_ph: str):
    from .mimo_client import MimoClient, MimoApiError, stream_chat

    account = MimoAccount(service_token=service_token, user_id=user_id, xiaomichatbot_ph=xiaomichatbot_ph)
    client = MimoClient(account)

    try:
        content = await _probe_account(client)
        now = _dt.now().strftime("%m-%d %H:%M")

        existing = False
        for i, acc in enumerate(config_manager.config.mimo_accounts):
            if acc.user_id == user_id:
                config_manager.config.mimo_accounts[i] = MimoAccount(
                    service_token=service_token, user_id=user_id,
                    xiaomichatbot_ph=xiaomichatbot_ph,
                    # 重导入 Cookie 不应清掉已有的续期凭证
                    pass_token=acc.pass_token, c_user_id=acc.c_user_id,
                    login_time=now, is_valid=True,
                )
                existing = True
                break
        if not existing:
            config_manager.config.mimo_accounts.append(MimoAccount(
                service_token=service_token, user_id=user_id,
                xiaomichatbot_ph=xiaomichatbot_ph,
                login_time=now, is_valid=True,
            ))
        config_manager.save()
        _risk_guard.clear(account)  # 验证通过 → 解除风控冷却
        logger.info("[账号] %s 导入凭证成功 user_id=%s", "更新" if existing else "新增", user_id)
        return {"ok": True, "user_id": user_id, "response": content[:100]}

    except RiskControlError as e:
        logger.warning("[风控] 账号验证被熔断 user_id=%s: %s", user_id, e)
        return {"ok": False, "error": str(e)}
        logger.warning("[账号] 验证失败 user_id=%s (HTTP %s): %s", user_id, e.status_code, e.response_body[:100])
        return {"ok": False, "error": f"验证失败 (HTTP {e.status_code}): {e.response_body[:100]}"}
    except Exception as e:
        logger.warning("[账号] 验证失败 user_id=%s: %s", user_id, str(e)[:100])
        return {"ok": False, "error": f"验证失败: {str(e)[:100]}"}


@router.delete("/api/accounts/{idx}")
async def delete_account(idx: int, username: str = Depends(verify_admin)):
    accounts = config_manager.config.mimo_accounts
    if idx < 0 or idx >= len(accounts):
        raise HTTPException(404, "account not found")
    removed = accounts.pop(idx)
    config_manager.save()
    return {"ok": True, "removed_user_id": removed.user_id}


@router.post("/api/accounts/{idx}/test")
async def test_account(idx: int, username: str = Depends(verify_admin)):
    accounts = config_manager.config.mimo_accounts
    if idx < 0 or idx >= len(accounts):
        raise HTTPException(404, "account not found")

    from .mimo_client import MimoClient, MimoApiError, stream_chat
    acc = accounts[idx]
    client = MimoClient(acc)

    try:
        content = await _probe_account(client)
        acc.is_valid = True
        acc.last_test = _dt.now().strftime("%m-%d %H:%M")
        config_manager.save()
        _risk_guard.clear(acc)  # 测试通过 → 解除风控冷却
        return {"ok": True, "response": content[:200]}
    except RiskControlError as e:
        acc.is_valid = False
        acc.last_test = _dt.now().strftime("%m-%d %H:%M")
        config_manager.save()
        return {"ok": False, "error": str(e)}
    except MimoApiError as e:
        acc.is_valid = False
        acc.last_test = _dt.now().strftime("%m-%d %H:%M")
        config_manager.save()
        return {"ok": False, "error": f"HTTP {e.status_code}: {e.response_body[:100]}"}
    except Exception as e:
        acc.is_valid = False
        config_manager.save()
        return {"ok": False, "error": str(e)[:200]}


# ─── 旧版管理接口（保留兼容） ────────────────────────────────

@router.get("/api/config")
async def get_config(username: str = Depends(verify_admin)):
    return config_manager.get_config()


@router.post("/api/config")
async def update_config(request: Request, username: str = Depends(verify_admin)):
    try:
        new_config = await request.json()
        config_manager.update_config(new_config)
        return {"status": "ok"}
    except Exception as e:
        logger.error("[Config] 配置更新失败: %s", e)
        raise HTTPException(status_code=400, detail={"error": "invalid"})


@router.post("/api/parse-curl")
async def parse_curl_command(request: ParseCurlRequest, username: str = Depends(verify_admin)):
    account = parse_curl(request.curl)
    if not account:
        raise HTTPException(status_code=400, detail={"error": "parse failed"})
    return account.to_dict()


@router.post("/api/test-account")
async def test_account_endpoint(request: TestAccountRequest, username: str = Depends(verify_admin)):
    try:
        account = MimoAccount(
            service_token=request.service_token,
            user_id=request.user_id,
            xiaomichatbot_ph=request.xiaomichatbot_ph
        )
        client = MimoClient(account)
        content, _, _, _, _ = await client.call_api("hi", False, internal=True)
        return {"success": True, "response": content}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ─── 用量统计 API ─────────────────────────────────────────────

@router.get("/api/usage")
async def usage_stats(username: str = Depends(verify_admin)):
    """返回用量统计：按模型分组 + 全部汇总。"""
    return _get_usage()


@router.delete("/api/usage")
async def clear_usage(username: str = Depends(verify_admin)):
    """清空全部用量统计数据。"""
    _clear_usage()
    return {"ok": True}


@router.post("/api/cleanup")
async def manual_cleanup(username: str = Depends(verify_admin)):
    """手动触发过期会话清理。"""
    try:
        expired = _get_expired_sessions()
        if not expired:
            return {"ok": True, "msg": "没有过期会话", "deleted": 0}

        logger.info("[Cleanup] Found %d expired sessions, deleting...", len(expired))
        deleted = 0
        # 按账号分组
        by_account = {}
        for account_label, conv_id, model, days_ago in expired:
            by_account.setdefault(account_label, []).append(conv_id)

        for account_label, conv_ids in by_account.items():
            # 找到对应账号
            acc = None
            for a in config_manager.config.mimo_accounts:
                if a.user_id == account_label:
                    acc = a
                    break
            if not acc:
                continue
            if _is_cooling(acc):
                logger.warning("[Cleanup] account=%s 处于风控冷却期，跳过删除", account_label)
                continue

            client = MimoClient(acc)
            for conv_id in conv_ids:
                if await client.delete_conversations([conv_id]):
                    _remove_session(account_label, conv_id)
                    deleted += 1
                    logger.info("[Cleanup] Deleted: %s...", conv_id[:12])
                # 拟人化：相邻删除间随机停顿，避免机器式批量删除
                await asyncio.sleep(_cleanup_gap())

        logger.info("[Cleanup] Done: %d/%d deleted", deleted, len(expired))
        return {"ok": True, "msg": f"清理完成: {deleted}/{len(expired)}", "deleted": deleted}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


# ─── 日志查看 API（管理页“设置 → 运行日志”面板用） ─────────

@router.get("/api/logs")
async def get_logs(
    date: Optional[str] = None,
    lines: int = 200,
    username: str = Depends(verify_admin),
):
    """查看运行日志。date=YYYY-MM-DD（默认今天），lines=返回末尾行数（10~2000）。"""
    from .logging_setup import LOG_DIR, LOG_BASENAME, LOG_SUFFIX, KEEP_DAYS
    available = []
    if LOG_DIR.exists():
        available = sorted(
            p.name[len(LOG_BASENAME) + 1: -len(LOG_SUFFIX)]
            for p in LOG_DIR.glob(f"{LOG_BASENAME}-*{LOG_SUFFIX}")
        )
    if date is None:
        date = time.strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(status_code=400, detail={"error": {"message": "invalid date, expect YYYY-MM-DD"}})
    f = LOG_DIR / f"{LOG_BASENAME}-{date}{LOG_SUFFIX}"
    n = max(10, min(int(lines), 2000))
    if not f.exists():
        return {"file": f.name, "date": date, "available": available,
                "keep_days": KEEP_DAYS, "lines": []}
    tail = f.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return {"file": f.name, "date": date, "available": available,
            "keep_days": KEEP_DAYS, "lines": tail}


# ─── 模型列表（免鉴权，供管理页面使用） ───────────────────────

@router.get("/api/models")
async def admin_models():
    """返回可用模型列表（无鉴权，仅供管理页面动态加载）。"""
    return {"models": get_models_list()}
# ═══════════════════════════════════════════════════════════════
# OpenAI Responses API 兼容层
# 追加到 admin_models() 函数之后
# ═══════════════════════════════════════════════════════════════

# ─── 常量 ────────────────────────────────────────────────────

THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"

_RESPONSE_TERMINAL_STATUSES = {"completed", "failed", "incomplete", "cancelled"}

# ─── 辅助函数 ─────────────────────────────────────────────────

def _gen_response_id() -> str:
    """生成响应ID：resp_ + uuid4 hex[:32]"""
    return f"resp_{uuid.uuid4().hex[:32]}"


def _response_text_config(body: dict) -> dict:
    """从 body 中提取 text.format 配置。"""
    text = body.get("text")
    if isinstance(text, dict):
        cfg = dict(text)
        fmt = cfg.get("format")
        if isinstance(fmt, dict):
            cfg["format"] = dict(fmt)
        elif isinstance(fmt, str):
            cfg["format"] = {"type": fmt}
        else:
            cfg["format"] = {"type": "text"}
        return cfg
    return {"format": {"type": "text"}}


def _json_schema_from_text_config(text_config: Optional[dict]) -> Optional[dict]:
    """从 text_config 中提取 JSON Schema 字典。"""
    fmt = text_config.get("format") if isinstance(text_config, dict) else None
    if not isinstance(fmt, dict) or fmt.get("type") != "json_schema":
        return None
    schema = fmt.get("schema")
    if isinstance(schema, dict):
        return schema
    json_schema = fmt.get("json_schema")
    if isinstance(json_schema, dict):
        nested = json_schema.get("schema")
        return nested if isinstance(nested, dict) else json_schema
    return None


def _response_text_item(text: str, item_id: Optional[str] = None) -> dict:
    """构建 OpenAI Responses output_text item。"""
    return {
        "id": item_id or f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{
            "type": "output_text",
            "text": text or "",
            "annotations": [],
        }],
    }


def _response_reasoning_item(summary_text: str, item_id: Optional[str] = None) -> dict:
    """构建 reasoning summary item。"""
    return {
        "id": item_id or f"rs_{uuid.uuid4().hex[:24]}",
        "type": "reasoning",
        "summary": [{
            "type": "summary_text",
            "text": summary_text or "",
        }],
    }


def _response_function_call_item(tool_call: dict, call_id: Optional[str] = None) -> dict:
    """从 tool_call 构建 function_call item。"""
    fn = tool_call.get("function", {}) if isinstance(tool_call, dict) else {}
    return {
        "id": f"fc_{uuid.uuid4().hex[:24]}",
        "type": "function_call",
        "call_id": call_id or tool_call.get("id") or f"call_{uuid.uuid4().hex[:24]}",
        "name": fn.get("name", ""),
        "arguments": fn.get("arguments", "{}"),
        "status": "completed",
    }


def _make_response_object(
    response_id: str, model: str, status: str,
    items: list, usage: Optional[dict],
    incomplete_details: Optional[dict] = None,
) -> dict:
    """构建完整的 Response 对象字典。"""
    text_cfg = {"format": {"type": "text"}}
    output_text = ""
    for item in items or []:
        if item.get("type") == "message":
            for part in item.get("content", []) or []:
                if part.get("type") == "output_text":
                    output_text = part.get("text", "") or ""
    usage_obj = None
    if usage:
        input_tok = usage.get("prompt_tokens") or usage.get("promptTokens") or 0
        output_tok = usage.get("completion_tokens") or usage.get("completionTokens") or 0
        total_tok = usage.get("total_tokens") or (input_tok + output_tok)
        usage_obj = {
            "input_tokens": int(input_tok),
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": int(output_tok),
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": int(total_tok),
        }
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "error": None,
        "incomplete_details": incomplete_details,
        "instructions": None,
        "max_output_tokens": None,
        "model": model,
        "output": items or [],
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {},
        "store": True,
        "temperature": None,
        "text": text_cfg,
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": usage_obj,
        "user": None,
        "metadata": {},
        "output_text": output_text,
    }


def _convert_response_input_to_messages(input_data) -> List[dict]:
    """将 Responses API input 格式转换为 OpenAI Chat 消息列表。"""
    messages: List[dict] = []
    if input_data is None:
        return messages
    items = input_data if isinstance(input_data, list) else [input_data]
    for item in items:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        role = item.get("role")

        if role in ("system", "user", "assistant", "tool"):
            content = item.get("content", "")
            if isinstance(content, list):
                parts = []
                assistant_tool_calls = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype in ("input_text", "output_text", "text"):
                        parts.append({"type": "text", "text": part.get("text", "")})
                    elif ptype == "input_image":
                        image_url = part.get("image_url") or part.get("url") or ""
                        if image_url:
                            parts.append({"type": "image_url", "image_url": {"url": image_url}})
                    elif ptype == "input_file":
                        parts.append({
                            "type": "file",
                            "file": {
                                "filename": part.get("filename") or "file.txt",
                                "file_data": part.get("file_data") or part.get("data") or "",
                            }
                        })
                    elif ptype == "function_call" and role == "assistant":
                        assistant_tool_calls.append({
                            "id": part.get("call_id") or part.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                            "type": "function",
                            "function": {
                                "name": part.get("name", ""),
                                "arguments": part.get("arguments", "{}") if isinstance(part.get("arguments", "{}"), str)
                                else json.dumps(part.get("arguments", {}), ensure_ascii=False),
                            }
                        })
                msg = {"role": role, "content": parts if parts else ""}
                if assistant_tool_calls:
                    msg["tool_calls"] = assistant_tool_calls
                    if not parts:
                        msg["content"] = None
                messages.append(msg)
            else:
                msg = {"role": role, "content": content}
                if role == "assistant" and item_type == "function_call":
                    msg["tool_calls"] = [{
                        "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": item.get("arguments", "{}") if isinstance(item.get("arguments", "{}"), str)
                            else json.dumps(item.get("arguments", {}), ensure_ascii=False),
                        }
                    }]
                    if content in ("", None):
                        msg["content"] = None
                messages.append(msg)
            continue

        if item_type == "message":
            content = item.get("content", [])
            role = item.get("role", "user")
            parts = []
            assistant_tool_calls = []
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype in ("input_text", "output_text", "text"):
                        parts.append({"type": "text", "text": part.get("text", "")})
                    elif ptype == "input_image":
                        image_url = part.get("image_url") or part.get("url") or ""
                        if image_url:
                            parts.append({"type": "image_url", "image_url": {"url": image_url}})
                    elif ptype == "input_file":
                        parts.append({
                            "type": "file",
                            "file": {
                                "filename": part.get("filename") or "file.txt",
                                "file_data": part.get("file_data") or part.get("data") or "",
                            }
                        })
                    elif ptype == "function_call" and role == "assistant":
                        assistant_tool_calls.append({
                            "id": part.get("call_id") or part.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                            "type": "function",
                            "function": {
                                "name": part.get("name", ""),
                                "arguments": part.get("arguments", "{}") if isinstance(part.get("arguments", "{}"), str)
                                else json.dumps(part.get("arguments", {}), ensure_ascii=False),
                            }
                        })
            msg = {"role": role, "content": parts if parts else ""}
            if assistant_tool_calls:
                msg["tool_calls"] = assistant_tool_calls
                if not parts:
                    msg["content"] = None
            messages.append(msg)
            continue

        if item_type == "function_call_output":
            output = item.get("output", "")
            if isinstance(output, dict):
                output = json.dumps(output, ensure_ascii=False)
            elif output is None:
                output = ""
            tool_message = {"role": "tool", "content": str(output)}
            if item.get("call_id"):
                tool_message["tool_call_id"] = item.get("call_id")
            messages.append(tool_message)
            continue

        if item_type in ("input_text", "text"):
            messages.append({"role": "user", "content": item.get("text", "")})

    return messages


def _normalize_structured_output_text(output_text: str, text_config: Optional[dict]) -> str:
    """对 structured output (json_object/json_schema) 规范化输出文本。"""
    if not output_text or not isinstance(text_config, dict):
        return output_text
    fmt = text_config.get("format")
    if not isinstance(fmt, dict):
        return output_text
    fmt_type = fmt.get("type")
    if fmt_type not in ("json_object", "json_schema"):
        return output_text

    # 尝试从文本中提取 JSON
    candidate = output_text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate, flags=re.IGNORECASE)
        candidate = re.sub(r"\s*```$", "", candidate)
    start_candidates = [i for i in (candidate.find("{"), candidate.find("[")) if i != -1]
    if start_candidates:
        start = min(start_candidates)
        end_candidates = [candidate.rfind("}"), candidate.rfind("]")]
        end = max(end_candidates)
        if end > start:
            candidate = candidate[start:end + 1]
    try:
        parsed = json.loads(candidate)
        return json.dumps(parsed, ensure_ascii=False)
    except (json.JSONDecodeError, ValueError, TypeError):
        return output_text


# ─── Token 计数辅助 ──────────────────────────────────────────

def _count_response_input_tokens(
    input_value,
    instructions: Optional[str] = None,
    tools: Optional[List[dict]] = None,
) -> int:
    """估算 input tokens：字符数 / 4 的简单启发式方法。"""
    total_chars = 0
    if isinstance(input_value, list):
        serialized = json.dumps(input_value, ensure_ascii=False)
        total_chars += len(serialized)
    elif isinstance(input_value, str):
        total_chars += len(input_value)
    if instructions:
        total_chars += len(instructions)
    if tools:
        total_chars += len(json.dumps(tools, ensure_ascii=False))
    return max(1, total_chars // 4)


def _count_tokens(text: str) -> int:
    """简单 token 估算：字符数 / 4。"""
    if not text:
        return 0
    return max(1, len(text) // 4)


def _build_response_usage(usage: Optional[dict]) -> dict:
    """将 MiMo usage 转换为 Responses API usage 格式。"""
    usage = usage or {}
    input_tokens = int(usage.get("promptTokens", 0) or usage.get("prompt_tokens", 0) or usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("completionTokens", 0) or usage.get("completion_tokens", 0) or usage.get("output_tokens", 0) or 0)
    total_tokens = int(usage.get("total_tokens", 0) or usage.get("totalTokens", 0) or (input_tokens + output_tokens))
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": total_tokens,
    }


def _extract_output_text(output: List[dict]) -> str:
    """从 output items 列表中提取文本内容。"""
    texts: List[str] = []
    for item in output or []:
        if item.get("type") == "message":
            for content in item.get("content", []) or []:
                if content.get("type") == "output_text":
                    texts.append(content.get("text", "") or "")
    return "".join(texts)


def _response_output_from_message(msg: dict) -> List[dict]:
    """从 OpenAI chat message 构建 Responses output items。"""
    output: List[dict] = []
    reasoning = msg.get("reasoning_content", "")
    if reasoning:
        output.append(_response_reasoning_item(reasoning))
    content = msg.get("content", "")
    if isinstance(content, str) and content:
        output.append(_response_text_item(content))
    tool_calls = msg.get("tool_calls") or []
    for tc in tool_calls:
        output.append(_response_function_call_item(tc))
    if not output:
        output.append(_response_text_item(""))
    return output


def _response_status_from_finish_reason(finish_reason: str) -> str:
    if finish_reason in ("stop", "tool_calls"):
        return "completed"
    if finish_reason in ("length", "content_filter"):
        return "incomplete"
    return "completed"


def _sse_json(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


# ─── 核心函数：非流式 ────────────────────────────────────────

async def _do_response_chat(body: dict, account) -> tuple:
    """非流式 Responses API 聊天。

    Returns:
        (model_used, usage_dict, items_list)
    """
    model = body.get("model", "default")
    input_data = body.get("input", [])
    instructions = body.get("instructions")
    tools = body.get("tools")
    text_config = _response_text_config(body)

    # 转换 input 为消息列表
    messages = _convert_response_input_to_messages(input_data)

    # 处理 instructions：作为 system 消息前置
    if isinstance(instructions, str) and instructions.strip():
        messages.insert(0, {"role": "system", "content": instructions.strip()})

    # structured output 处理
    structured_format = text_config.get("format", {}).get("type")
    if structured_format in ("json_object", "json_schema"):
        has_system = any(m.get("role") == "system" for m in messages)
        if structured_format == "json_schema":
            schema = _json_schema_from_text_config(text_config)
            instruction_text = "Respond with valid JSON matching this schema."
        else:
            schema = None
            instruction_text = "Respond with a valid JSON object."
        sys_instruction = {"role": "system", "content": instruction_text}
        if has_system:
            # 追加到最后一条 system 消息之后
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "system":
                    messages.insert(i + 1, sys_instruction)
                    break
        else:
            messages.insert(0, sys_instruction)

    # 转换 dict 消息为 OpenAIMessage 对象
    openai_messages = []
    for m in messages:
        openai_messages.append(OpenAIMessage(
            role=m.get("role", "user"),
            content=m.get("content"),
            tool_calls=m.get("tool_calls"),
            tool_call_id=m.get("tool_call_id"),
        ))

    # 提取媒体
    query_text, base64_medias, text_files, processed_msgs = extract_medias_from_messages(openai_messages)
    effective_model = model

    multi_medias = []
    if base64_medias:
        for media in base64_medias:
            media_obj = await upload_media_to_mimo(
                media["base64"], media["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)
    if text_files:
        for tf in text_files:
            media_obj = await upload_text_file_to_mimo(
                tf["base64"], tf["filename"], tf["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)

    # 构建 tools dict
    tools_dict = [dict(t) if hasattr(t, 'dict') else t for t in tools] if tools else None
    client_tool_names = set(get_tool_names(tools_dict)) if tools_dict else set()
    _tc_choice = body.get("tool_choice")
    if _tc_choice == "none" or (isinstance(_tc_choice, dict) and _tc_choice.get("type") == "none"):
        tools_dict = None
        client_tool_names = set()
    else:
        # T8：并入 contexts_tool（服务端上下文记录工具），模型可随时调用存取上下文
        tools_dict = with_contexts_tool(tools_dict)

    # 与 /v1/chat/completions 一致：支持 passthrough 档位（请求指定或全局配置）
    _passthrough = bool(body.get("passthrough") or config_manager.config.tools_passthrough)

    # 构建查询（超长则根据模式裁剪/压缩）
    client = MimoClient(account)
    if should_compress(openai_messages):
        mode = config_manager.config.compression_mode
        if mode == "compress":
            _, openai_messages = await compress_messages(openai_messages, effective_model, client)
        else:
            openai_messages = truncate_messages(openai_messages)
    query = build_query_from_messages(openai_messages, tools=tools_dict, passthrough=_passthrough)
    query += _format_server_results_note(
        _pop_server_results(_conversation_key(openai_messages)))

    thinking = False
    try:
        content, think_content, usage, citations, native_tool_calls = await client.call_api(
            query, thinking, effective_model, multi_medias
        )
    except RiskControlError as e:
        logger.warning("[风控] responses 非流式被熔断: %s", e)
        raise HTTPException(
            status_code=e.status_code or 403,
            detail={"error": {"message": str(e), "type": "risk_control",
                              "code": "risk_control"}}
        )
    except MimoApiError as e:
        logger.error("[上游错误] responses 非流式 MiMo HTTP %s: %s",
                     e.status_code, trunc(e.response_body, 300))
        raise HTTPException(
            status_code=e.status_code,
            detail={"error": {"message": f"MiMo API: {e.response_body[:200]}"}}
        )
    except Exception as e:
        logger.exception("[错误] responses 非流式异常: %s", e)
        raise HTTPException(status_code=500, detail={"error": {"message": str(e)}})

    # 清理输出
    content = _strip_tool_result_blocks(content)

    # 额外处理：模型可能输出多个 think 块，_parse_think_tags 只剥除了第一个
    remaining_thinks = []
    cleaned_content = re.sub(
        r'<think>(.*?)</think>',
        lambda m: remaining_thinks.append(m.group(1).strip()) or '',
        content,
        flags=re.DOTALL
    )
    # 过滤空 think 块（模型可能输出 <think></think>）
    remaining_thinks = [t for t in remaining_thinks if t]
    if remaining_thinks:
        content = cleaned_content.strip()
        extra_think = '\n'.join(remaining_thinks)
        think_content = (think_content + '\n' + extra_think).strip() if think_content else extra_think

    # 构建 items
    items = []
    has_thinking = False
    if think_content:
        items.append(_response_reasoning_item(think_content))
        has_thinking = True

    # 工具调用提取
    tool_names = []
    tool_calls = None
    _raw_for_marker = content
    if tools_dict:
        tool_names = get_tool_names(tools_dict)
        if native_tool_calls:
            known = set(tool_names)
            tool_calls = [normalize_native_tool_call(tc) for tc in native_tool_calls]
            tool_calls = [tc for tc in tool_calls if tc and _tool_call_name(tc) in known]
            if tool_calls:
                logger.info("[工具调用] responses(非流式) 上游原生 toolCalls %d 个: %s",
                            len(tool_calls), [_tool_call_name(tc) for tc in tool_calls])
        if not tool_calls:
            result = extract_tool_call(content, tool_names)
            if result:
                if result[0]:
                    tool_calls = result[0]
                if result[1] is not None:
                    content = result[1]  # 使用清理后的文本（含 MiMoML 残留清理）

    # 未命中工具调用时兜底清洗标记残留；命中时 extract_tool_call 已返回清洗后文本，不可再 clean（会抹掉标记）
    if not tool_calls:
        content = clean_tool_text(content)
    content = _strip_tool_name_prefix(content, tool_names)

    # 格式失败反馈（与 /v1/chat/completions 一致）：见过工具标记但没解析出调用 →
    # 明确告知格式，打断瞎猜循环
    if tools_dict and not tool_calls and _raw_for_marker and any(
        mk in _raw_for_marker for mk in TOOL_MARKER_SNIPPETS
    ):
        logger.warning("[工具调用] responses(非流式) 检测到工具标记但未解析出调用，已回格式提示")
        content = (content or "").rstrip() + "\n\n[工具调用未识别，已跳过；如需调用请改用 ```tool_call JSON 格式重发]"

    # T2/T8 工具归属拆分（与 /v1/chat/completions 一致）：
    # 服务端工具（registry：contexts_tool / list_files / shell）本端执行、结果即回复；
    # 其余为客户端工具 → function_call item 回传客户端执行
    server_text = None
    if tool_calls:
        logger.info("[工具调用] responses(非流式) 待拆分 %d 个: %s",
                    len(tool_calls), [_tool_call_name(tc) for tc in tool_calls])
        tool_calls, server_text, _server_results = _execute_tool_calls(tool_calls, client_tool_names)
        if tool_calls and _server_results:
            _remember_server_results(_conversation_key(openai_messages), _server_results)
            server_text = None
        logger.info("[工具调用] responses(非流式) 拆分结果：客户端 %d 个 %s，服务端结果 %s",
                    len(tool_calls or []), [_tool_call_name(tc) for tc in tool_calls or []],
                    "有" if server_text else "无")

    if tool_calls:
        if server_text:
            items.append(_response_text_item(server_text))
        for tc in tool_calls:
            items.append(_response_function_call_item(tc))
    elif server_text:
        items.append(_response_text_item(server_text))
    elif content:
        normalized = _normalize_structured_output_text(content, text_config)
        items.append(_response_text_item(normalized))

    if not items:
        items.append(_response_text_item(""))

    return effective_model, usage, items


# ─── 核心函数：流式 ──────────────────────────────────────────

async def _stream_response_events(body: dict, account):
    """流式 Responses API 事件生成器。

    Yields:
        event dicts (response.created, response.output_text.delta, etc.)
    """
    model = body.get("model", "default")
    input_data = body.get("input", [])
    instructions = body.get("instructions")
    tools = body.get("tools")
    text_config = _response_text_config(body)

    # 转换 input 为消息列表（同非流式）
    messages = _convert_response_input_to_messages(input_data)
    if isinstance(instructions, str) and instructions.strip():
        messages.insert(0, {"role": "system", "content": instructions.strip()})

    structured_format = text_config.get("format", {}).get("type")
    if structured_format in ("json_object", "json_schema"):
        has_system = any(m.get("role") == "system" for m in messages)
        if structured_format == "json_schema":
            instruction_text = "Respond with valid JSON matching this schema."
        else:
            instruction_text = "Respond with a valid JSON object."
        sys_instruction = {"role": "system", "content": instruction_text}
        if has_system:
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "system":
                    messages.insert(i + 1, sys_instruction)
                    break
        else:
            messages.insert(0, sys_instruction)

    openai_messages = []
    for m in messages:
        openai_messages.append(OpenAIMessage(
            role=m.get("role", "user"),
            content=m.get("content"),
            tool_calls=m.get("tool_calls"),
            tool_call_id=m.get("tool_call_id"),
        ))

    query_text, base64_medias, text_files, processed_msgs = extract_medias_from_messages(openai_messages)
    effective_model = model

    multi_medias = []
    if base64_medias:
        for media in base64_medias:
            media_obj = await upload_media_to_mimo(
                media["base64"], media["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)
    if text_files:
        for tf in text_files:
            media_obj = await upload_text_file_to_mimo(
                tf["base64"], tf["filename"], tf["mimeType"], account, effective_model
            )
            if media_obj:
                multi_medias.append(media_obj)

    tools_dict = [dict(t) if hasattr(t, 'dict') else t for t in tools] if tools else None
    client_tool_names = set(get_tool_names(tools_dict)) if tools_dict else set()
    _tc_choice = body.get("tool_choice")
    if _tc_choice == "none" or (isinstance(_tc_choice, dict) and _tc_choice.get("type") == "none"):
        tools_dict = None
        client_tool_names = set()
    else:
        # T8：并入 contexts_tool（服务端上下文记录工具），模型可随时调用存取上下文
        tools_dict = with_contexts_tool(tools_dict)

    # 与 _do_response_chat / chat_completions 一致：支持 passthrough 档位
    _passthrough = bool(body.get("passthrough") or config_manager.config.tools_passthrough)

    # 构建查询（超长则根据模式裁剪/压缩）— 与 _do_response_chat 保持一致
    client = MimoClient(account)
    if should_compress(openai_messages):
        mode = config_manager.config.compression_mode
        if mode == "compress":
            _, openai_messages = await compress_messages(openai_messages, effective_model, client)
        else:
            openai_messages = truncate_messages(openai_messages)
    query = build_query_from_messages(openai_messages, tools=tools_dict, passthrough=_passthrough)
    query += _format_server_results_note(
        _pop_server_results(_conversation_key(openai_messages)))
    thinking = False

    response_id = body.get("_response_id") or _gen_response_id()
    created_t = int(time.time())

    # 初始事件
    init_payload = {
        "id": response_id,
        "object": "response",
        "created_at": created_t,
        "status": "in_progress",
        "model": effective_model,
        "output": [],
        "usage": None,
    }
    yield {"type": "response.created", "response": dict(init_payload)}
    yield {"type": "response.in_progress", "response": dict(init_payload)}

    reasoning_parts: List[str] = []
    api_usage: dict = {}  # 收集API返回的准确usage数据
    text_parts: List[str] = []
    reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"
    message_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    output_started: Set[str] = set()
    output_indices: Dict[str, int] = {}
    content_started = False
    tool_calls_map: Dict[int, dict] = {}

    def _start_output_item(item: dict) -> Optional[Tuple[int, dict]]:
        item_id = item.get("id") or f"out_{len(output_indices)}"
        if item_id not in output_indices:
            output_indices[item_id] = len(output_indices)
        output_index = output_indices[item_id]
        if item_id not in output_started:
            output_started.add(item_id)
            return_event = {
                "type": "response.output_item.added",
                "output_index": output_index,
                "item": item,
            }
            return output_index, return_event
        return output_index, None

    client = MimoClient(account)
    has_tools = tools_dict is not None

    try:
        if has_tools:
            # 有工具定义：与 /v1/chat/completions 一致 —— 筛分实时分离正文与工具调用；
            # 工具调用命中前正文实时流出、命中后缓冲（命中则丢弃）；
            # T2/T8：服务端工具（registry：contexts_tool 等）本端执行、结果即正文，
            # 客户端工具发 function_call item 回传客户端执行。
            tool_names = get_tool_names(tools_dict)
            sieve = StreamSieve(
                mode='tool_call',
                parse_fn=lambda text: extract_tool_call(text, tool_names),
            )
            collected_tool_calls: List[dict] = []
            server_tool_calls: List[str] = []
            buffered_texts: List[str] = []
            saw_marker = False
            in_think = False
            buffer = ""

            def _text_events(clean: str, force: bool = False) -> List[dict]:
                """模型正文事件：工具调用命中前实时流出，命中后缓冲（命中则丢弃）。

                force=True 用于服务端工具结果 / 格式失败反馈（始终作为正文输出）。
                """
                nonlocal content_started
                evs: List[dict] = []
                if not clean:
                    return evs
                if collected_tool_calls and not force:
                    buffered_texts.append(clean)
                    return evs
                text_parts.append(clean)
                if not content_started:
                    content_started = True
                    item = _response_text_item("", message_item_id)
                    oi, start_evt = _start_output_item(item)
                    if start_evt:
                        evs.append(start_evt)
                    evs.append({
                        "type": "response.content_part.added",
                        "item_id": message_item_id,
                        "output_index": oi,
                        "content_index": 0,
                        "part": item["content"][0],
                    })
                evs.append({
                    "type": "response.output_text.delta",
                    "item_id": message_item_id,
                    "output_index": output_indices.get(message_item_id, 0),
                    "content_index": 0,
                    "delta": clean,
                })
                return evs

            def _reasoning_events(safe: str) -> List[dict]:
                evs: List[dict] = []
                if not safe:
                    return evs
                reasoning_parts.append(safe)
                item = _response_reasoning_item("", reasoning_item_id)
                oi, start_evt = _start_output_item(item)
                if start_evt:
                    evs.append(start_evt)
                evs.append({
                    "type": "response.reasoning_text.delta",
                    "item_id": reasoning_item_id,
                    "output_index": output_indices.get(reasoning_item_id, 0),
                    "content_index": 0,
                    "delta": safe,
                })
                return evs

            def _tool_events(tc_list: List[dict]) -> List[dict]:
                """工具调用事件：服务端工具本端执行，客户端工具发 function_call item。"""
                evs: List[dict] = []
                logger.info("[工具调用] responses(流式) 待拆分 %d 个: %s",
                            len(tc_list or []), [_tool_call_name(tc0) for tc0 in tc_list or []])
                client_tcs, server_text, server_results = _execute_tool_calls(tc_list, client_tool_names)
                if client_tcs and server_results:
                    # 混合调用：服务端结果暂存，下一轮请求回灌
                    _remember_server_results(_conversation_key(openai_messages), server_results)
                    server_text = None
                logger.info("[工具调用] responses(流式) 拆分结果：客户端 %d 个 %s，服务端结果 %s",
                            len(client_tcs or []), [_tool_call_name(tc0) for tc0 in client_tcs or []],
                            "有" if server_text else "无")
                if server_text:
                    for tc0 in tc_list or []:
                        server_tool_calls.append(_tool_call_name(tc0))
                    evs.extend(_text_events(server_text, force=True))
                for tc in client_tcs or []:
                    collected_tool_calls.append(tc)
                    fc_item = _response_function_call_item(tc)
                    fc_id = fc_item["id"]
                    tool_calls_map[len(tool_calls_map)] = {
                        "id": fc_id,
                        "call_id": fc_item.get("call_id", fc_id),
                        "name": tc.get("function", {}).get("name", ""),
                        "arguments": tc.get("function", {}).get("arguments", "{}"),
                        "status": "completed",
                    }
                    added_item = {k: v for k, v in fc_item.items() if k != "arguments"}
                    oi, start_evt = _start_output_item(added_item)
                    if start_evt:
                        evs.append(start_evt)
                    evs.append({
                        "type": "response.function_call_arguments.delta",
                        "item_id": fc_id,
                        "output_index": oi,
                        "delta": fc_item.get("arguments", "{}"),
                    })
                return evs

            def _route(ev) -> List[dict]:
                if ev.type == 'text':
                    return _text_events(_clean_response_text(ev.data, tool_names))
                if ev.type == 'tool_calls':
                    return _tool_events(ev.data)
                return []

            native_seen = False
            async for sse_data in stream_chat(
                client, query, thinking, effective_model, multi_medias,
                stop_on_tool_calls=set(tool_names),
            ):
                stype = sse_data.get("type")
                if stype == "usage":
                    api_usage = sse_data
                    continue
                if stype == "tool_results":
                    continue
                if stype == "tool_calls":
                    known = set(tool_names)
                    _calls = [normalize_native_tool_call(tc) for tc in sse_data.get("data") or []]
                    _calls = [tc for tc in _calls if tc and _tool_call_name(tc) in known]
                    if _calls:
                        native_seen = True
                        for e in _tool_events(_calls):
                            yield e
                    continue
                chunk = sse_data.get("content", "")
                if not chunk:
                    continue

                if not saw_marker and any(mk in chunk for mk in TOOL_MARKER_SNIPPETS):
                    saw_marker = True

                buffer += chunk.replace("\x00", "")

                while True:
                    if not in_think:
                        idx = buffer.find(THINK_OPEN)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                for ev in sieve.feed(safe):
                                    for e in _route(ev):
                                        yield e
                            in_think = True
                            buffer = buffer[idx + len(THINK_OPEN):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            for ev in sieve.feed(safe):
                                for e in _route(ev):
                                    yield e
                        buffer = keep
                        break
                    else:
                        idx = buffer.find(THINK_CLOSE)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                for e in _reasoning_events(safe):
                                    yield e
                            in_think = False
                            buffer = buffer[idx + len(THINK_CLOSE):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            for e in _reasoning_events(safe):
                                yield e
                        buffer = keep
                        break

            # 收尾：buffer / sieve 残留
            if buffer and not in_think:
                for ev in sieve.feed(buffer):
                    for e in _route(ev):
                        yield e
            for ev in sieve.flush():
                for e in _route(ev):
                    yield e

            # 格式失败反馈（与 /v1/chat/completions 一致）：
            # 见过工具标记但没解析出调用 → 明确告知格式，打断瞎猜循环
            if not collected_tool_calls and not server_tool_calls and saw_marker and not native_seen:
                logger.warning("[工具调用] responses(流式) 检测到工具标记但未解析出调用，已回格式提示")
                for e in _text_events(
                    "\n\n[工具调用未识别，已跳过；如需调用请改用 ```tool_call JSON 格式重发]",
                    force=True,
                ):
                    yield e

        else:
            # 无工具：简单流式
            in_think = False
            buffer = ""

            async for sse_data in stream_chat(client, query, thinking, effective_model, multi_medias):
                if sse_data.get("type") == "usage":
                    api_usage = sse_data
                    continue
                chunk = sse_data.get("content", "")
                if not chunk:
                    continue

                buffer += chunk.replace("\x00", "")

                while True:
                    if not in_think:
                        idx = buffer.find(THINK_OPEN)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                clean = _clean_response_text(safe)
                                if clean:
                                    text_parts.append(clean)
                                    if not content_started:
                                        content_started = True
                                        item = _response_text_item("", message_item_id)
                                        oi, start_evt = _start_output_item(item)
                                        if start_evt:
                                            yield start_evt
                                        yield {
                                            "type": "response.content_part.added",
                                            "item_id": message_item_id,
                                            "output_index": oi,
                                            "content_index": 0,
                                            "part": item["content"][0],
                                        }
                                    yield {
                                        "type": "response.output_text.delta",
                                        "item_id": message_item_id,
                                        "output_index": output_indices.get(message_item_id, 0),
                                        "content_index": 0,
                                        "delta": clean,
                                    }
                            in_think = True
                            buffer = buffer[idx + len(THINK_OPEN):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            clean = _clean_response_text(safe)
                            if clean:
                                text_parts.append(clean)
                                if not content_started:
                                    content_started = True
                                    item = _response_text_item("", message_item_id)
                                    oi, start_evt = _start_output_item(item)
                                    if start_evt:
                                        yield start_evt
                                    yield {
                                        "type": "response.content_part.added",
                                        "item_id": message_item_id,
                                        "output_index": oi,
                                        "content_index": 0,
                                        "part": item["content"][0],
                                    }
                                yield {
                                    "type": "response.output_text.delta",
                                    "item_id": message_item_id,
                                    "output_index": output_indices.get(message_item_id, 0),
                                    "content_index": 0,
                                    "delta": clean,
                                }
                        buffer = keep
                        break
                    else:
                        idx = buffer.find(THINK_CLOSE)
                        if idx != -1:
                            safe, keep = _safe_flush(buffer[:idx])
                            if safe:
                                reasoning_parts.append(safe)
                                item = _response_reasoning_item("", reasoning_item_id)
                                oi, start_evt = _start_output_item(item)
                                if start_evt:
                                    yield start_evt
                                yield {
                                    "type": "response.reasoning_text.delta",
                                    "item_id": reasoning_item_id,
                                    "output_index": output_indices.get(reasoning_item_id, 0),
                                    "content_index": 0,
                                    "delta": safe,
                                }
                            in_think = False
                            buffer = buffer[idx + len(THINK_CLOSE):]
                            continue

                        safe, keep = _safe_flush(buffer)
                        if safe:
                            reasoning_parts.append(safe)
                            if len(reasoning_parts) == 1:
                                item = _response_reasoning_item("", reasoning_item_id)
                                oi, start_evt = _start_output_item(item)
                                if start_evt:
                                    yield start_evt
                            yield {
                                "type": "response.reasoning_text.delta",
                                "item_id": reasoning_item_id,
                                "output_index": output_indices.get(reasoning_item_id, 0),
                                "content_index": 0,
                                "delta": safe,
                            }
                        buffer = keep
                        break

            # 发送剩余缓冲区内容
            if buffer:
                clean = _clean_response_text(buffer)
                if clean:
                    if in_think:
                        reasoning_parts.append(clean)
                        yield {
                            "type": "response.reasoning_text.delta",
                            "item_id": reasoning_item_id,
                            "output_index": output_indices.get(reasoning_item_id, 0),
                            "content_index": 0,
                            "delta": clean,
                        }
                    else:
                        text_parts.append(clean)
                        if not content_started:
                            content_started = True
                            item = _response_text_item("", message_item_id)
                            oi, start_evt = _start_output_item(item)
                            if start_evt:
                                yield start_evt
                            yield {
                                "type": "response.content_part.added",
                                "item_id": message_item_id,
                                "output_index": oi,
                                "content_index": 0,
                                "part": item["content"][0],
                            }
                        yield {
                            "type": "response.output_text.delta",
                            "item_id": message_item_id,
                            "output_index": output_indices.get(message_item_id, 0),
                            "content_index": 0,
                            "delta": clean,
                        }

        # ─── 完成事件 ─────────────────────────────────────
        # 构建 output items
        output_by_id: Dict[str, dict] = {}
        if reasoning_parts:
            output_by_id[reasoning_item_id] = _response_reasoning_item("".join(reasoning_parts), reasoning_item_id)
        full_text = _normalize_structured_output_text("".join(text_parts), text_config) if text_parts else ""
        if full_text:
            output_by_id[message_item_id] = _response_text_item(full_text, message_item_id)
        for idx in sorted(tool_calls_map.keys()):
            tc = tool_calls_map[idx]
            output_by_id[tc["id"]] = {
                "id": tc["id"],
                "type": "function_call",
                "call_id": tc.get("call_id", tc["id"]),
                "name": tc["name"],
                "arguments": tc["arguments"],
                "status": "completed",
            }

        if not output_by_id:
            output_by_id[message_item_id] = _response_text_item("", message_item_id)
            if message_item_id not in output_indices:
                item = _response_text_item("", message_item_id)
                oi, start_evt = _start_output_item(item)
                if start_evt:
                    yield start_evt

        output = [
            item for _, item in sorted(
                output_by_id.items(),
                key=lambda pair: output_indices.get(pair[0], len(output_indices))
            )
        ]

        # 发出 done 事件
        if reasoning_parts:
            yield {
                "type": "response.reasoning_text.done",
                "item_id": reasoning_item_id,
                "output_index": output_indices.get(reasoning_item_id, 0),
                "content_index": 0,
                "text": "".join(reasoning_parts),
            }
        if full_text:
            yield {
                "type": "response.output_text.done",
                "item_id": message_item_id,
                "output_index": output_indices.get(message_item_id, 0),
                "content_index": 0,
                "text": full_text,
            }
            yield {
                "type": "response.content_part.done",
                "item_id": message_item_id,
                "output_index": output_indices.get(message_item_id, 0),
                "content_index": 0,
                "part": _response_text_item(full_text, message_item_id)["content"][0],
            }
        for idx in sorted(tool_calls_map.keys()):
            tc = tool_calls_map[idx]
            yield {
                "type": "response.function_call_arguments.done",
                "item_id": tc["id"],
                "output_index": output_indices.get(tc["id"], 0),
                "arguments": tc["arguments"],
            }
        for idx, item in enumerate(output):
            if item.get("type") == "reasoning":
                # 由 reasoning_text.done 结束，不发 output_item.done
                # 避免 RikkaHub 重复创建空白思维链卡片
                continue
            yield {
                "type": "response.output_item.done",
                "output_index": idx,
                "item": item,
            }

        # 用量统计 — 优先使用API返回的准确数据，否则估算
        if api_usage:
            completion_record = {
                "input_tokens": api_usage.get("promptTokens", 0),
                "output_tokens": api_usage.get("completionTokens", 0),
                "total_tokens": api_usage.get("totalTokens", 0) or (api_usage.get("promptTokens", 0) + api_usage.get("completionTokens", 0)),
            }
        else:
            total_reasoning = "".join(reasoning_parts)
            total_text = "".join(text_parts)
            approx_completion = _count_tokens(total_reasoning + total_text)
            approx_prompt = _count_tokens(query)
            completion_record = {
                "input_tokens": approx_prompt,
                "output_tokens": approx_completion,
                "total_tokens": approx_prompt + approx_completion,
            }

        # 与 chat 流式一致：落盘用量统计（此前 responses 流式漏记）
        try:
            _add_usage(model, completion_record["input_tokens"], completion_record["output_tokens"])
        except Exception as _e:
            logger.warning("用量统计写入失败: %s", _e)

        logger.info("[完成] responses(流式) text=%d字 reasoning=%d字 tool_calls=%s usage=%s",
                    len(full_text or ""), len("".join(reasoning_parts)),
                    [tc["name"] for tc in tool_calls_map.values()], trunc(completion_record, 200))

        completed_payload = dict(init_payload)
        completed_payload["status"] = "completed"
        completed_payload["completed_at"] = int(time.time())
        completed_payload["output"] = output
        completed_payload["usage"] = _build_response_usage(completion_record)
        if has_tools and tool_calls_map:
            completed_payload["status"] = "completed"
        yield {"type": "response.completed", "response": completed_payload}

    except RiskControlError as e:
        logger.warning("[风控] responses(流式) 被熔断: %s", e)
        failed_payload = dict(init_payload)
        failed_payload["status"] = "failed"
        failed_payload["error"] = {"message": str(e), "type": "risk_control"}
        yield {"type": "response.failed", "response": failed_payload}
    except MimoApiError as e:
        logger.error("[上游错误] responses(流式) MiMo HTTP %s: %s", e.status_code, trunc(e.response_body, 300))
        failed_payload = dict(init_payload)
        failed_payload["status"] = "failed"
        failed_payload["error"] = {"message": f"MiMo API {e.status_code}: {e.response_body[:200]}", "type": "server_error"}
        yield {"type": "response.failed", "response": failed_payload}
    except httpx.ReadTimeout:
        logger.warning("[上游错误] responses(流式) 读取超时")
        failed_payload = dict(init_payload)
        failed_payload["status"] = "incomplete"
        failed_payload["incomplete_details"] = {"reason": "max_output_tokens"}
        yield {"type": "response.incomplete", "response": failed_payload}
    except Exception as e:
        logger.exception("[错误] responses(流式) 异常: %s", e)
        failed_payload = dict(init_payload)
        failed_payload["status"] = "failed"
        failed_payload["error"] = {"message": str(e)[:500], "type": "server_error"}
        yield {"type": "response.failed", "response": failed_payload}


async def _sse_stream_response(body: dict, account):
    """将 _stream_response_events 包装为 SSE 格式。"""
    async for event in _stream_response_events(body, account):
        yield _sse_json(event)


# ─── 路由：8 个 Responses API 端点 ──────────────────────────

@router.post("/v1/responses")
async def create_response(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """创建 Response（非流式/流式）。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    body = await request.json()
    stream = body.get("stream", False)
    body["_response_id"] = _gen_response_id()

    # 请求详录（参数一览）
    _input = body.get("input", [])
    logger.info("[请求] responses model=%s input=%d项 stream=%s tools=%d tool_choice=%s "
                "text.format=%s previous_response_id=%s",
                body.get("model"), len(_input) if isinstance(_input, list) else 1, stream,
                len(body.get("tools") or []), body.get("tool_choice"),
                (_response_text_config(body).get("format") or {}).get("type"),
                body.get("previous_response_id"))

    # T4 对话→账号粘性绑定：同一会话链（conversation / previous_response_id）
    # 固定用同一账号；新链绑到当前负载最低账号。
    _conv_key = body.get("conversation") or body.get("previous_response_id") or None
    account = config_manager.get_account_for_conversation(_conv_key)
    if not account:
        raise HTTPException(status_code=503, detail={"error": {"message": "no mimo account"}})

    if stream:
        return StreamingResponse(
            _sse_stream_response(body, account),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            }
        )

    # 非流式
    try:
        model_used, usage, items = await _do_response_chat(body, account)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail={"error": {"message": str(e)}})

    response_id = body["_response_id"]
    response_obj = _make_response_object(
        response_id=response_id,
        model=model_used,
        status="completed",
        items=items,
        usage=usage,
    )

    # 保存记录
    record = dict(response_obj)
    record["_messages"] = _convert_response_input_to_messages(body.get("input", []))
    record["_input"] = body.get("input", [])
    record["_body"] = body
    try:
        _save_response_record(record)
    except Exception:
        pass

    # 记录用量
    if usage:
        _add_usage(model_used, usage.get("promptTokens", 0) or usage.get("prompt_tokens", 0),
                   usage.get("completionTokens", 0) or usage.get("completion_tokens", 0))

    return response_obj


@router.post("/v1/responses/input_tokens")
async def count_input_tokens(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """估算 input tokens。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    body = await request.json()
    input_value = body.get("input")
    instructions = body.get("instructions") if isinstance(body.get("instructions"), str) else None
    tools = body.get("tools") if isinstance(body.get("tools"), list) else None
    count = _count_response_input_tokens(input_value, instructions, tools)
    return {"object": "response.input_tokens", "input_tokens": count}


def _compact_response_record(source: dict, body: dict) -> dict:
    """创建 compacted response 记录。"""
    response_id = _gen_response_id()
    now = int(time.time())
    source_text = _extract_output_text(source.get("output", []))
    compact_text = body.get("summary") if isinstance(body.get("summary"), str) else source_text
    compact_item = _response_text_item(compact_text or "", response_id)
    compact_messages = [{"role": "assistant", "content": compact_text or ""}]
    compact_body = {
        "_response_id": response_id,
        "input": [compact_item],
        "model": body.get("model") or source.get("model", "default"),
        "previous_response_id": source.get("id"),
        "metadata": dict(source.get("metadata") or {}),
        "store": True,
    }
    compact_body["metadata"].update({
        "compacted": True,
        "source_response_id": source.get("id"),
    })
    record = _make_response_object(
        response_id=response_id,
        model=compact_body["model"],
        status="completed",
        items=[_response_text_item(compact_text or "")],
        usage={
            "prompt_tokens": _count_tokens(json.dumps(source.get("_input", []), ensure_ascii=False)),
            "completion_tokens": _count_tokens(compact_text or ""),
            "total_tokens": _count_tokens(json.dumps(source.get("_input", []), ensure_ascii=False)) + _count_tokens(compact_text or ""),
        },
    )
    record["_messages"] = compact_messages
    record["_input"] = compact_body["input"]
    record["_body"] = compact_body
    record["store"] = True
    return record


@router.post("/v1/responses/compact")
async def compact_response(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """压缩 response。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    body = await request.json()
    response_id = body.get("response_id") or body.get("previous_response_id")
    if not response_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "response_id is required", "type": "invalid_request_error"}})
    source = _get_response_record(response_id)
    if not source:
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})
    record = _compact_response_record(source, body)
    _save_response_record(record)
    return record


@router.post("/v1/responses/{response_id}/compact")
async def compact_response_by_id(
    response_id: str,
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """按 ID 压缩 response。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    body = await request.json()
    source = _get_response_record(response_id)
    if not source:
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})
    record = _compact_response_record(source, body)
    _save_response_record(record)
    return record


@router.post("/v1/responses/{response_id}/cancel")
async def cancel_response(
    response_id: str,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """取消 response。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    record = _get_response_record(response_id)
    if not record:
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})
    if record.get("status") == "cancelled":
        return record
    if record.get("status") in _RESPONSE_TERMINAL_STATUSES:
        return record

    now = int(time.time())
    record["status"] = "cancelled"
    record["completed_at"] = now
    record["error"] = None
    record["incomplete_details"] = None
    _update_response_record(response_id, record)
    return record


@router.get("/v1/responses/{response_id}")
async def get_response(
    response_id: str,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """获取 response 记录。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    record = _get_response_record(response_id)
    if not record:
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})
    return record


@router.get("/v1/responses/{response_id}/input_items")
async def get_response_input_items(
    response_id: str,
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """获取 response 的 input items。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    record = _get_response_record(response_id)
    if not record:
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})

    stored_items = record.get("_input") or record.get("input") or []
    if not isinstance(stored_items, list):
        stored_items = [stored_items] if stored_items else []

    # 统一转换为 dict 格式（input 可能是纯字符串）
    normalized = []
    for item in stored_items:
        if isinstance(item, str):
            normalized.append({"id": f"inp_{uuid.uuid4().hex[:24]}", "type": "input_text", "text": item})
        elif isinstance(item, dict):
            normalized.append(item)
    stored_items = normalized

    limit_raw = request.query_params.get("limit")
    try:
        limit = max(1, min(int(limit_raw), 100)) if limit_raw is not None else 20
    except ValueError:
        raise HTTPException(status_code=400, detail={"error": {"message": "invalid limit", "type": "invalid_request_error"}})

    after = request.query_params.get("after")
    before = request.query_params.get("before")
    order = (request.query_params.get("order") or "desc").lower()
    if order not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail={"error": {"message": "invalid order", "type": "invalid_request_error"}})

    # 简单分页
    ordered = list(stored_items)
    if order == "desc":
        ordered = list(reversed(ordered))
    if after:
        idx = next((i for i, item in enumerate(ordered) if item.get("id") == after), -1)
        ordered = ordered[idx + 1:] if idx != -1 else []
    if before:
        idx = next((i for i, item in enumerate(ordered) if item.get("id") == before), -1)
        ordered = ordered[:idx] if idx != -1 else []

    has_more = len(ordered) > limit
    page_items = ordered[:limit]

    return {
        "object": "list",
        "data": page_items,
        "first_id": page_items[0].get("id") if page_items else None,
        "last_id": page_items[-1].get("id") if page_items else None,
        "has_more": has_more,
    }


@router.delete("/v1/responses/{response_id}")
async def delete_response(
    response_id: str,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
):
    """删除 response 记录。"""
    api_key = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    if not validate_api_key(api_key):
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key"}})

    if not _delete_response_record(response_id):
        raise HTTPException(status_code=404, detail={"error": {"message": f"response {response_id} not found", "type": "invalid_request_error"}})
    return {"id": response_id, "object": "response", "deleted": True}
