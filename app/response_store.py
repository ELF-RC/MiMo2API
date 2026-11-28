"""Local persistence for Responses API compatibility state."""

from typing import Optional
import json
import threading
from pathlib import Path

from .logging_setup import get_logger
from .paths import DATA_DIR, ensure_data_dir

logger = get_logger("response_store")
ensure_data_dir()
_STORE_FILE = DATA_DIR / "responses.json"
_LOCK = threading.Lock()


def _load() -> dict:
    if not _STORE_FILE.exists():
        return {}
    try:
        with open(_STORE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    tmp = _STORE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(_STORE_FILE)


def save_response_record(record: dict) -> None:
    if not isinstance(record, dict):
        return
    rid = str(record.get("id", "")).strip()
    if not rid:
        return
    with _LOCK:
        data = _load()
        data[rid] = record
        _save(data)


def update_response_record(response_id: str, updater) -> Optional[dict]:
    """更新记录。updater 可为 dict（整体替换）或 callable（拿到副本返回新记录）。"""
    if not response_id:
        return None
    with _LOCK:
        data = _load()
        record = data.get(response_id)
        if not isinstance(record, dict):
            return None
        if isinstance(updater, dict):
            updated = updater
        elif callable(updater):
            updated = updater(dict(record))
        else:
            logger.error("[ResponseStore] update_response_record: 非法 updater 类型 %s", type(updater).__name__)
            return record
        if not isinstance(updated, dict):
            return record
        data[response_id] = updated
        _save(data)
        return updated


def get_response_record(response_id: str) -> Optional[dict]:
    if not response_id:
        return None
    with _LOCK:
        return _load().get(response_id)


def delete_response_record(response_id: str) -> bool:
    if not response_id:
        return False
    with _LOCK:
        data = _load()
        if response_id not in data:
            return False
        del data[response_id]
        _save(data)
        return True
