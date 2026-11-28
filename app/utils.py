"""工具函数 — MiMo2API

凭证解析、媒体提取/上传、消息构建。
"""

import re
import time
import hashlib
import json as _json
import httpx
from typing import Optional, List, Tuple, Dict, Any
from .config import MimoAccount
from .logging_setup import get_logger

logger = get_logger("utils")


def parse_curl(curl_command: str) -> Optional[MimoAccount]:
    """解析cURL命令提取Mimo账号凭证。"""
    account = {
        'service_token': '',
        'user_id': '',
        'xiaomichatbot_ph': ''
    }

    cookie_match = re.search(r"(?:-b|--cookie)\s+'([^']+)'", curl_command)
    if not cookie_match:
        cookie_match = re.search(r'(?:-b|--cookie)\s+"([^"]+)"', curl_command)
    if not cookie_match:
        cookie_match = re.search(r"-H\s+'[Cc]ookie:\s*([^']+)'", curl_command)
    if not cookie_match:
        cookie_match = re.search(r'-H\s+"[Cc]ookie:\s*([^"]+)"', curl_command)
    if not cookie_match:
        return None

    cookies = cookie_match.group(1)

    service_token_match = re.search(r'serviceToken="([^"]+)"', cookies)
    if service_token_match:
        account['service_token'] = service_token_match.group(1)

    user_id_match = re.search(r'userId=(\d+)', cookies)
    if user_id_match:
        account['user_id'] = user_id_match.group(1)

    ph_match = re.search(r'xiaomichatbot_ph="([^"]+)"', cookies)
    if ph_match:
        account['xiaomichatbot_ph'] = ph_match.group(1)

    if not account['service_token']:
        return None

    return MimoAccount(**account)


def extract_medias_from_messages(messages: list) -> Tuple[str, list, list, list]:
    """从消息列表中提取图片/视频/音频媒体和文本文件。

    Returns:
        (query_text, base64_medias, text_files, processed_messages)
        text_files: [{"base64": ..., "filename": ..., "mimeType": ...}, ...]
    """
    base64_medias = []
    text_files = []
    seen_base64 = set()
    processed_messages = []

    for msg in messages:
        text = ""
        content = msg.content or ""

        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    text += item.get("text", "")
                elif item.get("type") == "image_url":
                    img_url = item.get("image_url", {})
                    url = img_url.get("url", "") if isinstance(img_url, dict) else str(img_url)
                    if url and url.startswith("data:"):
                        base64 = url.split(",", 1)[1] if "," in url else url
                        if base64 and base64 not in seen_base64:
                            mime = url.split(";")[0].split(":")[1] if ";" in url else "image/jpeg"
                            base64_medias.append({
                                "base64": base64,
                                "mimeType": mime,
                                "type": "image"
                            })
                            seen_base64.add(base64)
                elif item.get("type") == "file":
                    # 文本文件：收集 base64 用于 MiMo 上传（mediaType="file"）
                    file_obj = item.get("file", {})
                    if isinstance(file_obj, dict):
                        filename = file_obj.get("filename", "file.txt")
                        file_data = file_obj.get("file_data", "") or file_obj.get("data", "")
                        if file_data and file_data not in seen_base64:
                            ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"
                            text_files.append({
                                "base64": file_data,
                                "filename": filename,
                                "mimeType": "text/plain"
                            })
                            seen_base64.add(file_data)
        else:
            text = str(content) if content else ""

        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            text = _serialize_tool_calls(msg.tool_calls)

        if msg.role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            text = _format_tool_result(text, tool_call_id, getattr(msg, 'name', '') or '')

        processed_messages.append({"role": msg.role, "text": text})

    query_text = processed_messages[-1]["text"] if processed_messages else ""
    return query_text, base64_medias, text_files, processed_messages


def _serialize_tool_calls(tool_calls: list) -> str:
    """工具调用序列化 — 输出模型原生的 antml invoke 方言（兼容 dict 和 pydantic model）。

    历史里保留模型自己发的调用形态（v2.6 说 antml），
    旧的 `TOOL_CALL: name(k=v)` 文本模型对不上号。
    """
    tc_lines = []
    for tc in tool_calls:
        fn = _safe_nested_get(tc, "function")
        if not fn:
            continue
        fname = _safe_nested_get(fn, "name", default="") or ""
        args_str = _safe_nested_get(fn, "arguments", default="{}")

        try:
            args = _json.loads(args_str) if isinstance(args_str, str) else args_str
        except Exception:
            args = None

        params = ""
        if isinstance(args, dict):
            for k, v in args.items():
                if v is not None and not isinstance(v, (str, int, float, bool)):
                    v = _json.dumps(v, ensure_ascii=False)
                v = str(v).replace("]]>", "]]&gt;")
                params += f'  <antml:parameter name="{k}"><![CDATA[{v}]]></antml:parameter>\n'

        tc_lines.append(f'<antml:invoke name="{fname}">\n{params}</antml:invoke>')

    return "\n".join(tc_lines)


def _format_tool_result(content: str, tool_call_id: str = "", name: str = "") -> str:
    """工具结果统一格式 — antml 方言的 <function_results> 块。

    旧格式 `[tool_result id=xxx]` 模型不认识（实测思考链报"结果没传过来"后循环重调）；
    function_results 与 v2.6 的 antml 调用方言同源。
    """
    clean = re.sub(r"\[TOOL_RESULT\]\s*", "", content or "", flags=re.IGNORECASE).strip()
    clean = clean.replace("]]>", "]]&gt;")
    id_attr = f' id="{tool_call_id}"' if tool_call_id else ""
    name_attr = f' name="{name}"' if name else ""
    return f"<function_results>\n<result{id_attr}{name_attr}><![CDATA[{clean}]]></result>\n</function_results>"


def _safe_nested_get(obj, *keys, default=None):
    """安全嵌套取值 — 兼容 dict 和 pydantic model。"""
    for key in keys:
        if obj is None:
            return default
        if isinstance(obj, dict):
            obj = obj.get(key, default)
        else:
            obj = getattr(obj, key, default)
    return obj


async def upload_text_file_to_mimo(
    base64_data: str,
    filename: str,
    mime_type: str,
    account: MimoAccount,
    model: str = "mimo-v2.5-pro"
) -> Optional[Dict[str, Any]]:
    """上传文本文件到小米Mimo服务器。

    三步流程：genUploadInfo -> PUT 上传 -> resource/parse
    返回 multiMedias 格式的 dict，可直接传给 MiMo chat API。
    """
    if "," in base64_data:
        base64_data = base64_data.split(",", 1)[1]

    import base64 as b64
    binary_data = b64.b64decode(base64_data)

    md5 = hashlib.md5(binary_data).hexdigest()

    ph = account.xiaomichatbot_ph
    logger.info("[上传] 文本文件 name=%s size=%d字 mime=%s", filename, len(binary_data), mime_type)
    # 与 upload_media_to_mimo 一致：用 cookies 字典（此前误用未定义的 cookies 导致 NameError，
    # 文本文件上传永远静默失败）
    cookies = {"serviceToken": account.service_token, "userId": account.user_id, "xiaomichatbot_ph": ph}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://aistudio.xiaomimimo.com/",
        "Origin": "https://aistudio.xiaomimimo.com"
    }

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            info_res = await client.post(
                f"https://aistudio.xiaomimimo.com/open-apis/resource/genUploadInfo?xiaomichatbot_ph={ph}",
                json={"fileName": filename, "fileContentMd5": md5},
                headers=headers,
                cookies=cookies
            )
            info_data = info_res.json()
            if info_data.get("code") != 0 or not info_data.get("data"):
                logger.error("[uploadTextFile] genUploadInfo failed: %s", info_data)
                return None

            upload_url = info_data["data"]["uploadUrl"]
            resource_url = info_data["data"]["resourceUrl"]
            object_name = info_data["data"]["objectName"]

            put_headers = {"Content-Type": "application/octet-stream"}
            put_res = await client.put(upload_url, content=binary_data, headers=put_headers)
            if put_res.status_code != 200:
                logger.error("[uploadTextFile] PUT failed: %s", put_res.status_code)
                return None

            from urllib.parse import quote

            parse_params = {
                "fileUrl": resource_url,
                "objectName": object_name,
                "model": model,
                "xiaomichatbot_ph": ph,
            }

            parse_res = None
            for attempt in range(5):
                try:
                    resp = await client.post(
                        "https://aistudio.xiaomimimo.com/open-apis/resource/parse",
                        params=parse_params,
                        json={},
                        headers={
                            "Content-Type": "application/json",
                            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                            "Referer": "https://aistudio.xiaomimimo.com/",
                            "Origin": "https://aistudio.xiaomimimo.com"
                        },
                        cookies=cookies
                    )
                    data = resp.json()
                    if data.get("code") == 0 and data.get("data", {}).get("id"):
                        parse_res = data
                        import asyncio
                        await asyncio.sleep(3)
                        break
                except Exception:
                    pass
                import asyncio
                await asyncio.sleep(2)

            if not parse_res:
                logger.error("[uploadTextFile] Parse failed after retries (filename=%s)", filename)
                return None

            resource_id = parse_res["data"]["id"]
            logger.info("[上传] 文本文件完成 name=%s → resourceId=%s tokenUsage=%s",
                        filename, resource_id, parse_res["data"].get("tokenUsage", 0))
            return {
                "mediaType": "file",
                "fileUrl": resource_url,
                "compressedVideoUrl": "",
                "audioTrackUrl": "",
                "name": filename,
                "size": len(binary_data),
                "status": "completed",
                "objectName": object_name,
                "tokenUsage": parse_res["data"].get("tokenUsage", 0),
                "url": resource_id
            }

        except Exception as e:
            logger.error("[uploadTextFile] Error: %s", e)
            return None


async def upload_media_to_mimo(
    base64_data: str,
    mime_type: str,
    account: MimoAccount,
    model: str = "mimo-v2.5"
) -> Optional[Dict[str, Any]]:
    """上传媒体文件到小米Mimo服务器。

    三步流程：genUploadInfo -> PUT 上传 -> resource/parse
    """
    if "," in base64_data:
        base64_data = base64_data.split(",", 1)[1]

    import base64 as b64
    binary_data = b64.b64decode(base64_data)

    md5 = hashlib.md5(binary_data).hexdigest()
    import uuid
    ext = mime_type.split("/")[-1] if "/" in mime_type else "jpg"
    if ext == "jpeg":
        ext = "jpg"
    file_name = f"{uuid.uuid4().hex}.{ext}"

    ph = account.xiaomichatbot_ph
    cookies = {"serviceToken": account.service_token, "userId": account.user_id, "xiaomichatbot_ph": ph}
    logger.info("[上传] 媒体文件 name=%s size=%d字 mime=%s", file_name, len(binary_data), mime_type)
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://aistudio.xiaomimimo.com/",
        "Origin": "https://aistudio.xiaomimimo.com"
    }

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            info_res = await client.post(
                "https://aistudio.xiaomimimo.com/open-apis/resource/genUploadInfo",
                params={"xiaomichatbot_ph": ph},
                json={"fileName": file_name},
                headers=headers,
                cookies=cookies
            )
            info_data = info_res.json()
            if info_data.get("code") != 0 or not info_data.get("data"):
                logger.error("[uploadMedia] genUploadInfo failed: %s", info_data)
                return None

            upload_url = info_data["data"]["uploadUrl"]
            resource_url = info_data["data"]["resourceUrl"]
            object_name = info_data["data"]["objectName"]

            put_headers = {"Content-Type": "application/octet-stream"}
            put_res = await client.put(upload_url, content=binary_data, headers=put_headers)
            if put_res.status_code != 200:
                logger.error("[uploadMedia] PUT failed: %s", put_res.status_code)
                return None

            from urllib.parse import quote

            parse_params = {
                "fileUrl": resource_url,
                "objectName": object_name,
                "model": model,
                "xiaomichatbot_ph": ph,
            }

            parse_res = None
            for attempt in range(5):
                try:
                    resp = await client.post(
                        "https://aistudio.xiaomimimo.com/open-apis/resource/parse",
                        params=parse_params,
                        json={},
                        headers={
                            "Content-Type": "application/json",
                            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                            "Referer": "https://aistudio.xiaomimimo.com/",
                            "Origin": "https://aistudio.xiaomimimo.com"
                        },
                        cookies=cookies
                    )
                    data = resp.json()
                    if data.get("code") == 0 and data.get("data", {}).get("id"):
                        parse_res = data
                        import asyncio
                        await asyncio.sleep(3)
                        break
                except Exception:
                    pass
                import asyncio
                await asyncio.sleep(2)

            if not parse_res:
                logger.error("[uploadMedia] Parse failed after retries")
                return None

            resource_id = parse_res["data"]["id"]
            is_video = mime_type.startswith("video/")
            is_audio = mime_type.startswith("audio/")
            media_type = "video" if is_video else ("audio" if is_audio else "image")
            logger.info("[上传] 媒体文件完成 name=%s type=%s → resourceId=%s",
                        file_name, media_type, resource_id)

            return {
                "mediaType": media_type,
                "fileUrl": resource_url,
                "compressedVideoUrl": "",
                "audioTrackUrl": resource_url if is_audio else "",
                "name": file_name,
                "size": len(binary_data),
                "status": "completed",
                "objectName": object_name,
                "tokenUsage": parse_res["data"].get("tokenUsage", 106),
                "url": resource_id
            }

        except Exception as e:
            logger.error("[uploadMedia] Error: %s", e)
            return None


# ── 会话增量去重（已投递消息登记，内存态）────────────────────────────
# continuation 模式按「尾部增量」发消息；为防止并发连发/客户端重放导致
# 同一条消息被重复投递（模型会困惑 "the user turn is X again"），
# 按消息指纹登记已投递内容，同一会话内已投递过的消息不再重发。
# 指纹含「同文出现序号」：文本完全相同的两条消息指纹不同，合法重复提问不受影响。

_DELIVERED: Dict[str, Dict[str, float]] = {}   # conv_id -> {fingerprint: 登记时间}
_DELIVERED_TTL = 6 * 3600                       # 登记保留 6 小时
_DELIVERED_MAX = 1000                           # 每会话最多登记条数（超出整体清空）


def _non_system(messages: list) -> list:
    return [m for m in messages if getattr(m, "role", "") != "system"]


def _fingerprints(non_system_msgs: list) -> List[str]:
    """消息指纹列表（与列表位置无关的稳定口径：role+tool_call_id+内容+同文序号）。
    调用方必须传入「完整非 system 消息列表」，保证同一消息在不同请求里指纹一致。"""
    seen: Dict[str, int] = {}
    out = []
    for m in non_system_msgs:
        role = getattr(m, "role", "")
        content = m.content or ""
        if not isinstance(content, str):
            content = str(content)
        tcid = getattr(m, "tool_call_id", "") or ""
        base = f"{role}\x00{tcid}\x00{content}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.append(hashlib.sha256(f"{base}\x00{n}".encode("utf-8", "replace")).hexdigest())
    return out


def get_delivered(conv_id: str) -> set:
    """读取会话已投递指纹集合（只读快照）。"""
    if not conv_id:
        return set()
    return set((_DELIVERED.get(conv_id) or {}).keys())


def claim_delivered(conv_id: str, messages: list) -> List[str]:
    """登记本会话消息指纹（发送前抢占，防并发重复投递）。
    返回本次「新登记」的指纹；发送失败时交 release_delivered 还原。"""
    if not conv_id:
        return []
    non_system_msgs = _non_system(messages)
    if not non_system_msgs:
        return []
    now = time.time()
    store = _DELIVERED.setdefault(conv_id, {})
    if len(store) > _DELIVERED_MAX:
        store.clear()
    claimed = []
    for fp in _fingerprints(non_system_msgs):
        if fp not in store:
            store[fp] = now
            claimed.append(fp)
    return claimed


def release_delivered(conv_id: str, fingerprints: list) -> None:
    """撤销登记（发送失败时调用，允许下一轮重发这些消息）。"""
    if not conv_id or not fingerprints:
        return
    store = _DELIVERED.get(conv_id)
    if not store:
        return
    for fp in fingerprints:
        store.pop(fp, None)


async def release_if_silent(gen, conv_id: str, fps: list):
    """流式守护生成器：上游未产出任何内容就失败时，还原投递登记，允许客户端重发。
    已产出内容（模型已收到消息）则保留登记，避免下一轮重复投递同一问题。"""
    produced = False
    try:
        async for chunk in gen:
            produced = True
            yield chunk
    except Exception:
        if not produced:
            release_delivered(conv_id, fps)
        raise


def _increment_msgs(non_system_msgs: list, delivered: set = None) -> list:
    """continuation 增量 = 最后一条 assistant 之后的全部消息（尾部增量）。

    覆盖三种尾部形态，任何用户提问都不会被丢：
      1) 工具回传轮  … assistant(tool_calls) → tool…   ⇒ 只发 tool 结果
      2) 新提问轮    … assistant(回答) → user…          ⇒ 发全部新 user（可多条）
      3) 回传+新提问 … tool…, user…                     ⇒ 按原顺序全发
    历史中部的旧 tool 结果永远不会被重放。
    """
    cut = 0
    for i in range(len(non_system_msgs) - 1, -1, -1):
        if getattr(non_system_msgs[i], "role", "") == "assistant":
            cut = i + 1
            break
    increment = list(non_system_msgs[cut:])
    if delivered and increment:
        fps = _fingerprints(non_system_msgs)[cut:]
        fresh = [m for m, fp in zip(increment, fps) if fp not in delivered]
        if fresh:
            return fresh
        # 整段增量都已投递过（重复/重试请求）：兜底重发最后一条，避免静默无响应
        return increment[-1:]
    return increment


def build_query_from_messages(
    messages: list,
    tools: list = None,
    passthrough: bool = False,
    continuation: bool = False,
    no_truncate: bool = False,
    conv_id: str = None,
    delivered: set = None,
) -> str:
    """从消息列表构建查询字符串。

    格式：系统消息（含工具提示词）→ 对话历史。
    MiMo API 没有 system/user 角色分离，query 是纯文本拼接。
    工具提示词嵌入 system 消息一次，不再每轮重复注入。
    无 system 消息但有 tools 时自动补 system。
    passthrough=True 时跳过 MiMoML 格式说明书，直接嵌入原始工具定义。

    continuation=True 时只发 system + tools + 尾部增量
    （最后一条 assistant 之后的 user/tool 消息，一条不丢、旧消息不重放；
    MiMo 服务端通过 conversationId 已有完整上下文）。
    conv_id 提供时启用「已投递指纹」去重（见 _increment_msgs）。
    delivered 可传入 claim 前的指纹快照（与 claim_delivered 成对使用，
    并发下选择结果一致）；不传则按 conv_id 实时读取。
    """
    from .tool_call import build_tool_prompt

    query_parts = []
    system_text = ""

    # 分离 system 消息和其他消息
    non_system_msgs = []
    for msg in messages:
        role = msg.role
        content = msg.content or ""

        if role == "system":
            if isinstance(content, list):
                text_parts = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text_parts.append(item.get("text", ""))
                content = " ".join(text_parts)
            system_text = str(content).strip()
            continue

        non_system_msgs.append(msg)

    # continuation 模式：只发「最后一条 assistant 之后的尾部增量」。
    # 修复 2.6.10 遗留缺陷（原项目与旧 v2 逐字一致）：旧实现把「全历史
    # 所有 tool 消息」当增量重放，且 user 提问只留最后一条 ——
    # 工具轮之后的新提问会被整条丢弃（如"查看挂载点"从未送达模型），
    # 数组里有多条新 user 时前面的被吞（下一条顶掉上一条的槽位）。
    # 现规则：尾部增量按序保留 user/tool —— 工具回传轮只发 tool 结果
    # （模型记得自己刚发的调用，重发 user 会被当成"用户重复提问"→
    # 循环重调工具，RikkaHub 实测）；新提问轮一条不丢。
    if continuation and non_system_msgs:
        if delivered is None and conv_id:
            delivered = get_delivered(conv_id)
        increment = _increment_msgs(non_system_msgs, delivered)
        if increment:
            non_system_msgs = increment
        else:
            # 没有增量（末尾就是 assistant，异常形态）：兜底重发最后一条 user
            last_user = None
            for msg in reversed(non_system_msgs):
                if getattr(msg, 'role', '') == "user":
                    last_user = msg
                    break
            if last_user:
                non_system_msgs = [last_user]

    for msg in non_system_msgs:
        role = msg.role
        content = msg.content or ""

        if isinstance(content, list):
            text_parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
            content = " ".join(text_parts)

        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            content = _serialize_tool_calls(msg.tool_calls)

        if role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            content = _format_tool_result(content, tool_call_id, getattr(msg, 'name', '') or '')

        query_parts.append(f"{role}: {content}")

    # 工具提示词嵌入 system 消息（一次，不再每轮重复追加末尾）
    if tools:
        tool_prompt = build_tool_prompt(tools, passthrough=passthrough)
        if tool_prompt:
            if system_text:
                system_text = system_text + "\n\n" + tool_prompt
            else:
                system_text = tool_prompt

    # system 消息插入最前面
    if system_text:
        query_parts.insert(0, f"system: {system_text}")

    full_query = "\n".join(query_parts)

    # === 长度保护：v2.5/v2.5-pro 上下文窗口 1M，实测单条 query 1M 字符仍 200（无 ~100KB 硬限）；
    # 老模型（v2-flash 等）若服务端拒长文本，可调小 MIMO_MAX_QUERY_CHARS 环境变量覆盖。
    # continuation 模式下只发增量，通常远低于限制。
    # 非 continuation 模式下采用滑动窗口：保留 system，从尾部裁剪历史。
    MAX_QUERY_CHARS = int(__import__("os").getenv("MIMO_MAX_QUERY_CHARS", "102000"))
    truncated = False
    if not no_truncate and len(full_query) > MAX_QUERY_CHARS:
        truncated = True
        system_prefix = ""
        history_parts = query_parts
        if system_text:
            system_prefix = f"system: {system_text}\n"
            history_parts = query_parts[1:]  # 去掉 system 行

        kept = []
        used = len(system_prefix)
        for part in reversed(history_parts):
            part_len = len(part) + 1  # +1 是换行符
            if used + part_len > MAX_QUERY_CHARS and kept:
                break
            kept.insert(0, part)
            used += part_len

        full_query = system_prefix + "\n".join(kept)
        logger.warning(
            "[QueryGuard] MiMo query 超限 %d 字，硬截断为 system + 末尾 %d 条历史 "
            "(裁剪后 %d 字)，更早历史已丢弃。可调大 MIMO_MAX_QUERY_CHARS 或开启压缩。",
            MAX_QUERY_CHARS, len(kept), len(full_query)
        )

    # 【校验】发送给模型的总字符数硬上限：无论如何不超额（单条超长、滑窗后残余的兑底）。
    # 注意：no_truncate=True（build_chunked_queries 的探测构建）不在此截断——
    # 否则返回值永远 ≤ MAX，后续按消息边界拆分的逻辑永远不可达，
    # 长对话会被静默切掉尾部（最新提问丢失）。
    if not no_truncate and len(full_query) > MAX_QUERY_CHARS:
        truncated = True
        logger.warning("[QueryGuard] query 仍超限 %d 字（当前 %d 字），强制切尾到 %d 字",
                       MAX_QUERY_CHARS, len(full_query), MAX_QUERY_CHARS)
        full_query = full_query[:MAX_QUERY_CHARS]

    # 每次 query 构造都记一行：长度/构成/是否截断
    logger.info("[查询] 构造 query %d字（system=%d字, 历史=%d条, tools=%d个, "
                "continuation=%s, no_truncate=%s）%s",
                len(full_query), len(system_text), len(non_system_msgs), len(tools or []),
                continuation, no_truncate, "⚠已截断" if truncated else "未截断")

    return full_query


def _split_text_smart(body: str, budget: int) -> List[str]:
    """把超长文本按可读边界拆分：段落 > 换行 > 句读 > 空格 > 硬切。
    边界过于靠前（< 半个预算）时降级到下一级，保证碎片尺寸均衡可读。"""
    if budget <= 0:
        budget = 1
    parts: List[str] = []
    pos = 0
    n = len(body)
    while pos < n:
        if n - pos <= budget:
            parts.append(body[pos:])
            break
        window = body[pos:pos + budget]
        cut = window.rfind("\n\n")
        if cut < budget // 2:
            cut = window.rfind("\n")
        if cut < budget // 2:
            cut = max(window.rfind("。"), window.rfind("！"), window.rfind("？"),
                      window.rfind(". "), window.rfind("! "), window.rfind("? "))
        if cut < budget // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = budget           # 实在无边界才硬切
        else:
            cut += 1               # 分隔符留在前一段
        parts.append(body[pos:pos + cut])
        pos += cut
    return parts


def build_chunked_queries(
    messages: list,
    tools: list = None,
    passthrough: bool = False,
) -> list:
    """当全量 query 超限时，按消息边界拆分成多个 chunk。

    每个 chunk 包含 system + tools + 一部分历史消息，均在限制内。
    调用方按顺序发送 chunk，MiMo 通过 conversationId 累积上下文。
    最后一个 chunk 包含最新的 user 消息（触发模型回复）。

    Returns:
        [query_str, ...] — 如果不需要拆分则返回 [full_query]（单元素列表）
    """
    MAX_QUERY_CHARS = int(__import__("os").getenv("MIMO_MAX_QUERY_CHARS", "102000"))

    from .tool_call import build_tool_prompt

    # 提取 system 和 tool prompt
    system_text = ""
    non_system_msgs = []
    for msg in messages:
        if msg.role == "system":
            content = msg.content or ""
            if isinstance(content, list):
                text_parts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
                content = " ".join(text_parts)
            system_text = str(content).strip()
        else:
            non_system_msgs.append(msg)

    if tools:
        tool_prompt = build_tool_prompt(tools, passthrough=passthrough)
        if tool_prompt:
            system_text = (system_text + "\n\n" + tool_prompt).strip() if system_text else tool_prompt

    system_prefix = f"system: {system_text}\n" if system_text else ""
    sys_len = len(system_prefix)

    # 先试整体构建（不做截断，让 build_chunked_queries 自己拆分）
    full_query = build_query_from_messages(messages, tools=tools, passthrough=passthrough, no_truncate=True)
    if len(full_query) <= MAX_QUERY_CHARS:
        logger.info("[查询] 构造 query %d字（单块，未超限）", len(full_query))
        return [full_query]

    # 需要拆分：把 non_system_msgs 转成 "role: content" 字符串列表
    msg_strs = []
    for msg in non_system_msgs:
        content = msg.content or ""
        if isinstance(content, list):
            text_parts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
            content = " ".join(text_parts)
        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            content = _serialize_tool_calls(msg.tool_calls)
        if msg.role == "tool":
            tool_call_id = getattr(msg, 'tool_call_id', '') or ''
            content = _format_tool_result(content, tool_call_id, getattr(msg, 'name', '') or '')
        msg_strs.append(f"{msg.role}: {content}")

    # 按消息边界拆分 — system prompt 只在第一个 chunk 注入
    available = MAX_QUERY_CHARS - 1  # 后续 chunk 不带 system
    chunks = []
    current_parts = []
    current_len = 0
    first_chunk = True

    for ms in msg_strs:
        part_len = len(ms) + 1  # +1 for \n
        # 第一个 chunk 需要预留 system 空间
        chunk_available = available - (sys_len + 1 if first_chunk else 0)
        if part_len > chunk_available:
            # 单条消息本身就超限 → 按可读边界拆成多段（段落>换行>句读>空格>硬切）
            if current_parts:
                prefix = system_prefix if first_chunk else ""
                chunks.append(prefix + "\n".join(current_parts))
                first_chunk = False
                current_parts = []
                current_len = 0
            # 拆分这条超长消息
            role_prefix = ms.split(": ", 1)[0] + ": " if ": " in ms else ""
            body = ms[len(role_prefix):]
            suffix = "\n\n（内容未完，请不要回复，等待后续内容）"
            # 修复碎片预算：后续碎片块不带 system，应按完整 available 计算。
            # 旧实现沿用「首块扣掉 system 后的余量」且钳到 max(1,…)：system 一大
            # 预算就被挤成个位数 → 一条长消息被切成几千上万个一字碎片
            # （模型看到的正是“一大堆 user: x（内容未完，请不要回复…）”）。
            MIN_BUDGET = 4096
            overhead = len(role_prefix) + len(suffix) + 2
            carry_system = first_chunk and bool(system_prefix)
            first_budget = available - (sys_len if carry_system else 0) - overhead
            later_budget = available - overhead
            if first_budget < MIN_BUDGET:
                # system 大到塞不进首碎片：system 单独成块，碎片用完整预算
                if carry_system:
                    chunks.append(system_prefix.rstrip("\n"))
                first_chunk = False
                carry_system = False
                first_budget = later_budget
            seg_budget = max(MIN_BUDGET, later_budget)
            segs = _split_text_smart(body, seg_budget)
            if segs and len(segs[0]) > max(MIN_BUDGET, first_budget):
                segs = _split_text_smart(segs[0], max(MIN_BUDGET, first_budget)) + segs[1:]
            logger.warning(
                "[QueryGuard] 单条消息 %d 字超限，按边界拆为 %d 段"
                "（段预算 %d/%d，首段带 system=%s）",
                len(body), len(segs), first_budget, later_budget, carry_system)
            for i, segment in enumerate(segs):
                if i < len(segs) - 1:
                    # 非最后一段，加提示让模型不要回复
                    prefix = system_prefix if first_chunk else ""
                    chunks.append(prefix + role_prefix + segment + suffix)
                    first_chunk = False
                else:
                    # 最后一段，正常发送
                    current_parts.append(role_prefix + segment)
                    current_len = len(role_prefix) + len(segment) + 1
        elif current_parts and current_len + part_len > chunk_available:
            # 当前 chunk 满了，保存并开始新 chunk
            prefix = system_prefix if first_chunk else ""
            chunks.append(prefix + "\n".join(current_parts))
            first_chunk = False
            current_parts = [ms]
            current_len = part_len
        else:
            current_parts.append(ms)
            current_len += part_len

    if current_parts:
        prefix = system_prefix if first_chunk else ""
        chunks.append(prefix + "\n".join(current_parts))

    final = [c for c in chunks if c.strip()]
    # 逐块兑底：极端情况下（如 system 本身超限）仍保证单块不超额
    capped = []
    for c in final:
        if len(c) > MAX_QUERY_CHARS:
            logger.warning("[QueryGuard] 单块 %d 字超限 %d，截断到上限（system 过大？）",
                           len(c), MAX_QUERY_CHARS)
            c = c[:MAX_QUERY_CHARS]
        capped.append(c)
    final = capped
    logger.info("[QueryGuard] Query split into %d chunks: %s chars", len(final), [len(c) for c in final])
    return final
