"""会话管理 — 消息指纹续接 MiMo conversationId

通过 SHA256 指纹检测消息连续性，复用 MiMo 后端会话，
避免每次都生成新 conversationId 导致上下文丢失。

参考实现：
  GoblinHonest/mimo2api_mimoapi — session.ts / session-marker.ts
  (https://github.com/GoblinHonest/mimo2api_mimoapi)
"""

import json
import hashlib
import threading
import time
import uuid
from pathlib import Path

from .logging_setup import get_logger
from .paths import DATA_DIR, ensure_data_dir

logger = get_logger("session_store")
ensure_data_dir()
SESSION_FILE = DATA_DIR / "sessions.json"

# 读-改-写全局锁：多对话/多账号并发时防丢失更新（后台清理线程也写此文件）
_LOCK = threading.RLock()

# token 超限后强制清屏（MiMo 上下文 ~128K，留余量）
TOKEN_THRESHOLD = 150000
# 会话 3 天过期
SESSION_TTL = 3 * 86400
# 每个账号最多保留的会话数
MAX_SESSIONS_PER_ACCOUNT = 20


def _load() -> dict:
    if not SESSION_FILE.exists():
        return {}
    try:
        return json.loads(SESSION_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save(data: dict) -> None:
    """原子写入：先写 .tmp 再替换，避免写一半损坏 sessions.json。"""
    tmp = SESSION_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    try:
        tmp.replace(SESSION_FILE)
    except OSError:
        # Windows 上目标被占用时回退直接写
        SESSION_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def _fingerprint(messages: list) -> str:
    """计算消息列表的 SHA256 指纹。

    只取最后 5 条非 system 消息，每条消息截断到前 200 字符。
    与 GoblinHonest 的 calculateMessageFingerprint 策略一致。
    """
    non_sys = [m for m in messages if getattr(m, 'role', '') != 'system']
    recent = non_sys[-5:]
    if not recent:
        return ''
    content = json.dumps([
        {
            "role": getattr(m, 'role', ''),
            "content": str(getattr(m, 'content', ''))[:200],
        }
        for m in recent
    ], sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()


def _is_continuation(messages: list, stored_fingerprint: str) -> bool:
    """检查当前消息列表是否是存储在 fingerprint 中的会话的延续。

    策略（与 GoblinHonest 的 isMessageContinuation 一致）：
    从最长 slice 开始往前查找，看是否有一段消息的指纹匹配存储的指纹。
    """
    if not stored_fingerprint:
        return False

    non_sys = [m for m in messages if getattr(m, 'role', '') != 'system']
    # 只有 1 条非 system 消息 → 新对话
    if len(non_sys) < 2:
        return False

    for i in range(len(non_sys), 0, -1):
        slice_msgs = (
            [m for m in messages if getattr(m, 'role', '') == 'system']
            + non_sys[:i]
        )
        slice_fp = _fingerprint(slice_msgs)
        if slice_fp == stored_fingerprint:
            return True

    return False


def get_or_create_session(
    account_id: str,
    messages: list,
    model: str = "mimo-v2.5-pro",
) -> tuple:
    """获取或创建会话。

    Args:
        account_id: 账号标识（如 user_id）
        messages: 当前请求的消息列表
        model: 模型名

    Returns:
        (conversation_id: str, is_new: bool)
        - conversation_id: MiMo 会话 ID（复用或新建）
        - is_new: True=新建会话, False=复用了现有会话
    """
    db = _load()
    key = f"account_{account_id}"
    with _LOCK:
        sessions = db.get(key, [])
        current_fp = _fingerprint(messages)

        if not current_fp:
            # 空消息 → 全新的会话
            return _create_new(key, model, sessions, db)

        now = time.time()

        # 清理过期会话
        sessions = [s for s in sessions if now - s.get('last_used', 0) < SESSION_TTL]

        # 尝试匹配现有会话
        for s in sessions:
            if s.get('model') != model:
                continue
            if not s.get('fingerprint'):
                continue

            if _is_continuation(messages, s['fingerprint']):
                # token 超限检查
                if s.get('prompt_tokens', 0) > TOKEN_THRESHOLD:
                    # 超限 → 清屏，跳出匹配创建新会话
                    logger.info("[会话] conv=%s token 峰值 %d 超限(>%d)，强制新建会话",
                                s['conversation_id'][:12], s.get('prompt_tokens', 0), TOKEN_THRESHOLD)
                    continue

                # 复用会话：更新指纹和最后使用时间
                s['fingerprint'] = current_fp
                s['last_used'] = now
                _save({**db, key: sessions})
                logger.info("[会话] account=%s 复用 conv=%s（指纹续接）", account_id, s['conversation_id'][:12])
                return s['conversation_id'], False

        # 没有匹配的会话 → 创建新会话
        return _create_new(key, model, sessions, db)


def find_session_across_accounts(messages: list, model: str = "mimo-v2.5-pro") -> tuple:
    """跨账号按指纹识别已有会话（只读，不改存储）。

    匹配逻辑与 get_or_create_session 一致（model 匹配 + 指纹续接 +
    token 超限跳过 + TTL 过滤），用于在选定账号前先识别对话归属，
    实现「对话→账号」粘性绑定。

    Returns:
        (account_id, conversation_id) 或 None
    """
    db = _load()
    if not _fingerprint(messages):
        return None
    now = time.time()
    for key, sessions in db.items():
        if not key.startswith("account_"):
            continue
        account_id = key[len("account_"):]
        for s in sessions or []:
            if s.get('model') != model:
                continue
            if not s.get('fingerprint'):
                continue
            if now - s.get('last_used', 0) >= SESSION_TTL:
                continue
            if s.get('prompt_tokens', 0) > TOKEN_THRESHOLD:
                continue
            if _is_continuation(messages, s['fingerprint']):
                return account_id, s.get('conversation_id')
    return None


def _create_new(key: str, model: str, sessions: list, db: dict) -> tuple:
    """创建新会话并持久化。"""
    now = time.time()
    conv_id = uuid.uuid4().hex[:32]
    current_fp = ''  # 空指纹，首次使用时由 update_tokens 更新

    sessions.append({
        'conversation_id': conv_id,
        'fingerprint': current_fp,
        'prompt_tokens': 0,
        'model': model,
        'created': now,
        'last_used': now,
    })

    # 限制每个账号的会话数（淘汰最旧的）
    dropped = 0
    if len(sessions) > MAX_SESSIONS_PER_ACCOUNT:
        dropped = len(sessions) - MAX_SESSIONS_PER_ACCOUNT
        sessions = sessions[-MAX_SESSIONS_PER_ACCOUNT:]

    _save({**db, key: sessions})
    logger.info("[会话] account=%s 新建 conv=%s model=%s（淘汰旧会话 %d 个）",
                key[len("account_"):], conv_id[:12], model, dropped)
    return conv_id, True


def update_fingerprint(account_id: str, conversation_id: str, messages: list) -> None:
    """首次响应后用真正的消息指纹更新会话。"""
    with _LOCK:
        db = _load()
        key = f"account_{account_id}"
        sessions = db.get(key, [])
        fp = _fingerprint(messages)
        if not fp:
            return
        for s in sessions:
            if s['conversation_id'] == conversation_id:
                if not s.get('fingerprint'):
                    s['fingerprint'] = fp
                break
        _save({**db, key: sessions})


def update_tokens(account_id: str, conversation_id: str, prompt_tokens: int) -> None:
    """记录会话的上下文 token 峰值。

    上游返回的 prompt_tokens 是「本次请求的完整上下文长度」（已含历史），并非增量；
    累加会随轮次线性放大，导致真实上下文远未达上限就触碰 TOKEN_THRESHOLD 而清屏
    重建会话、丢失多轮上下文。这里取峰值。
    """
    if not prompt_tokens:
        return
    with _LOCK:
        db = _load()
        key = f"account_{account_id}"
        sessions = db.get(key, [])
        for s in sessions:
            if s['conversation_id'] == conversation_id:
                s['prompt_tokens'] = max(s.get('prompt_tokens', 0), prompt_tokens)
                s['last_used'] = time.time()
                break
        _save({**db, key: sessions})


def get_expired_sessions(account_id: str = None, ttl: int = SESSION_TTL) -> list:
    """获取过期的会话列表。

    Args:
        account_id: None=所有账号, str=指定账号
        ttl: 多少秒未使用算过期

    Returns:
        [(account_label, conversation_id, model, days_ago), ...]
    """
    db = _load()
    now = time.time()
    expired = []

    keys = [f"account_{account_id}"] if account_id else list(db.keys())
    for key in keys:
        if not key.startswith("account_"):
            continue
        account_label = key[8:]  # strip "account_" prefix
        for s in db.get(key, []):
            age = now - s.get("last_used", s.get("created", now))
            if age > ttl:
                expired.append((
                    account_label,
                    s["conversation_id"],
                    s.get("model", ""),
                    round(age / 86400, 1),
                ))

    return expired


def remove_session(account_id: str, conversation_id: str) -> None:
    """从存储中移除指定会话。"""
    with _LOCK:
        db = _load()
        key = f"account_{account_id}"
        sessions = db.get(key, [])
        db[key] = [s for s in sessions if s.get("conversation_id") != conversation_id]
        _save(db)
        logger.info("[会话] 移除过期会话 conv=%s account=%s", conversation_id[:12], account_id)
