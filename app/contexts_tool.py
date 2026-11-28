"""contexts_tool — 上下文记录工具（运行在 MiMo2API 服务端）

模型通过 tool call 调用，把重要信息写入 data/contexts.json（跨轮次持久保留），
在有限上下文之外扩展“记忆”。约束：
  - 最多 MAX_RECORDS（25）条记录；超出按「重要度 + 新旧」淘汰：
    不重要且最旧的先删（重要记录优先保留）。
  - 正文 ≤ MAX_BODY_CHARS（15000）字，超出直接报错（校验）。

用法（action 默认 add）：
  add    : title（精炼标题） + body（正文，详细，≤15000 字） + importance（布尔或等级）
  list   : 列出全部记录的 id/标题/重要度
  get    : 按 id 或 title 读取一条记录（含正文）
  delete : 按 id 或 title 删除一条记录
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .logging_setup import get_logger

logger = get_logger("contexts_tool")

MAX_RECORDS = 25
MAX_BODY_CHARS = 15000
MAX_TITLE_CHARS = 200


def _store_path() -> Path:
    from .paths import DATA_DIR, ensure_data_dir
    ensure_data_dir()
    return DATA_DIR / "contexts.json"


def _now() -> float:
    return time.time()


def _normalize_importance(value: Any) -> int:
    """归一化重要度：布尔 → 0/1；等级 → 夹到 0..5；缺省 0。"""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return max(0, min(5, int(value)))
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "yes", "high", "important"):
            return 1
        if s in ("false", "no", "low", ""):
            return 0
        try:
            return max(0, min(5, int(float(s))))
        except ValueError:
            return 0
    return 0


class ContextStore:
    """上下文记录存储：data/contexts.json，线程安全。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else _store_path()
        self.lock = threading.RLock()
        self._records: List[Dict[str, Any]] = []
        self._load()

    # ── 持久化 ──────────────────────────────────────────────

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                records = data.get("records", []) if isinstance(data, dict) else []
                self._records = [r for r in records if isinstance(r, dict)]
        except Exception as e:
            logger.error("[ContextsTool] 加载失败: %s", e)
            self._records = []

    def _save(self) -> None:
        try:
            # 原子写：先写 .tmp 再替换，避免写一半损坏 contexts.json
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"records": self._records}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except Exception as e:
            logger.error("[ContextsTool] 保存失败: %s", e)

    def _evict_locked(self) -> int:
        """超出上限时淘汰：重要度低且最旧的先删。返回淘汰条数。"""
        if len(self._records) <= MAX_RECORDS:
            return 0
        self._records.sort(key=lambda r: (r.get("importance", 0), r.get("created_at", 0)))
        drop = len(self._records) - MAX_RECORDS
        dropped = [
            (r.get("id", ""), r.get("title", ""), r.get("importance", 0))
            for r in self._records[:drop]
        ]
        del self._records[:drop]
        logger.info("[ContextsTool] 超过 %d 条上限，淘汰 %d 条（不重要且最旧优先）: %s",
                    MAX_RECORDS, drop, dropped)
        return drop

    # ── 操作 ────────────────────────────────────────────────

    def add(self, title: Any, body: Any, importance: Any = 0) -> Dict[str, Any]:
        if not isinstance(title, str) or not title.strip():
            logger.warning("[ContextsTool] add 失败：缺少 title")
            return {"error": "缺少 title（精炼标题）"}
        if not isinstance(body, str) or not body.strip():
            logger.warning("[ContextsTool] add 失败：缺少 body（title=%r）", title.strip()[:50])
            return {"error": "缺少 body（正文）"}
        if len(body) > MAX_BODY_CHARS:
            logger.warning("[ContextsTool] add 超限拒绝：body %d 字 > %d 字上限（title=%r）",
                           len(body), MAX_BODY_CHARS, title.strip()[:50])
            return {"error": "body 超过 %d 字上限（当前 %d 字），请精简后重试" % (MAX_BODY_CHARS, len(body))}
        record = {
            "id": "ctx_" + uuid.uuid4().hex[:16],
            "title": title.strip()[:MAX_TITLE_CHARS],
            "body": body,
            "importance": _normalize_importance(importance),
            "created_at": _now(),
        }
        with self.lock:
            self._records.append(record)
            evicted = self._evict_locked()
            self._save()
            total = len(self._records)
        logger.info("[ContextsTool] 写入记录 id=%s title=%r importance=%d body=%d 字；"
                    "当前 %d/%d 条%s",
                    record["id"], record["title"], record["importance"], len(body),
                    total, MAX_RECORDS, f"；触发淘汰 {evicted} 条" if evicted else "")
        return {
            "ok": True,
            "id": record["id"],
            "title": record["title"],
            "importance": record["importance"],
            "total": len(self._records),
        }

    def list(self) -> Dict[str, Any]:
        with self.lock:
            items = [
                {
                    "id": r.get("id"),
                    "title": r.get("title", ""),
                    "importance": r.get("importance", 0),
                    "created_at": r.get("created_at", 0),
                }
                for r in self._records
            ]
        logger.info("[ContextsTool] list → %d 条: %s", len(items),
                    [(i["title"], i["importance"]) for i in items])
        return {"total": len(items), "records": items}

    def _find_locked(self, rid: Any, title: Any) -> Optional[Dict[str, Any]]:
        if isinstance(rid, str) and rid.strip():
            for r in self._records:
                if r.get("id") == rid.strip():
                    return r
        if isinstance(title, str) and title.strip():
            t = title.strip()
            for r in reversed(self._records):
                if r.get("title") == t:
                    return r
        return None

    def get(self, rid: Any = None, title: Any = None) -> Dict[str, Any]:
        with self.lock:
            rec = self._find_locked(rid, title)
            if rec is None:
                logger.info("[ContextsTool] get 未找到（id=%r title=%r）", rid, title)
                return {"error": "未找到记录（用 id 或 title 指定）"}
            logger.info("[ContextsTool] get id=%s title=%r importance=%d body=%d字",
                        rec.get("id"), rec.get("title", ""),
                        rec.get("importance", 0), len(rec.get("body", "") or ""))
            return dict(rec)

    def delete(self, rid: Any = None, title: Any = None) -> Dict[str, Any]:
        with self.lock:
            rec = self._find_locked(rid, title)
            if rec is None:
                logger.warning("[ContextsTool] delete 未找到记录（id=%r title=%r）", rid, title)
                return {"error": "未找到记录（用 id 或 title 指定）"}
            self._records = [r for r in self._records if r.get("id") != rec.get("id")]
            self._save()
            logger.info("[ContextsTool] 删除记录 id=%s title=%r；当前 %d 条",
                        rec.get("id"), rec.get("title", ""), len(self._records))
            return {"ok": True, "deleted": rec.get("id"), "total": len(self._records)}


# ── 单例 ────────────────────────────────────────────────────

_store: Optional[ContextStore] = None
_store_lock = threading.Lock()


def get_store() -> ContextStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ContextStore()
        return _store


# ── 工具定义（注入提示词 / 注册执行共用一份） ───────────────

CONTEXTS_TOOL_DEF: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "contexts_tool",
        "description": (
            "上下文记录：把重要信息存到服务端（跨轮次保留），也可查询/删除已有记录。"
            "最多 25 条，正文 ≤15000 字；满员时不重要且最旧的记录先被淘汰。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "list", "get", "delete"],
                    "description": "操作：add=新增记录（默认）；list=列出记录；get=读取记录；delete=删除记录",
                },
                "title": {"type": "string", "description": "记录标题（精炼）；get/delete 也可用标题定位"},
                "body": {"type": "string", "description": "记录正文（详细，≤15000 字）"},
                "importance": {
                    "type": ["boolean", "integer"],
                    "description": "是否重要：布尔，或等级 0-5（越高越优先保留）",
                },
                "id": {"type": "string", "description": "记录 id（get/delete 用）"},
            },
            "required": [],
        },
    },
}

CONTEXTS_TOOL_NOTE = (
    "Note: `contexts_tool` runs on this server — use it to save important context for later turns "
    "and to read it back (action: add/list/get/delete; title+body for add; body <= 15000 chars; "
    "max 25 records, least-important & oldest dropped first). Call it like any other tool "
    "with a ```tool_call block."
)


def contexts_tool_impl(args: Dict[str, Any]) -> Dict[str, Any]:
    """工具执行入口（由 tools.registry 调用）。"""
    store = get_store()
    action = str(args.get("action", "add") or "add").strip().lower()
    if action in ("add", "save", "write", "create"):
        return store.add(args.get("title"), args.get("body"), args.get("importance"))
    if action in ("list", "ls"):
        return store.list()
    if action in ("get", "read", "view"):
        return store.get(args.get("id"), args.get("title"))
    if action in ("delete", "remove", "rm"):
        return store.delete(args.get("id"), args.get("title"))
    logger.warning("[ContextsTool] 未知 action: %s", action)
    return {"error": "未知 action: %s（可用：add/list/get/delete）" % action}
