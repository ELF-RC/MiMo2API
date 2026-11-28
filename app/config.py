"""配置管理模块

敏感字段（serviceToken / userId / xiaomichatbot_ph / admin_password）落盘时
用 Fernet 加密，前缀 enc:v1:。密钥在同目录 .secret_key（已 gitignore）。
旧明文配置可直接加载，下次 save 自动升级为密文。
"""

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from .logging_setup import get_logger
from .pure_crypto import Fernet, InvalidToken

logger = get_logger("config")

DEFAULT_API_KEYS = "sk-mimo"
DEFAULT_ADMIN_PASSWORD = "admin"
# 默认非透传：两档都是轻量注入（tools JSON + 最小 MiMoML 规则），非透传额外附可用工具清单，
# 实测工具调用遵守率 5/5（透传 3/5）——工具场景以非透传为默认档
DEFAULT_TOOLS_PASSTHROUGH = False
DEFAULT_COMPRESSION_MODE = "compress"

ENC_PREFIX = "enc:v1:"
_SENSITIVE_ACCOUNT_FIELDS = ("service_token", "user_id", "xiaomichatbot_ph", "pass_token", "c_user_id")


class SecretBox:
    """本地密钥 + Fernet 加解密。密钥文件与 config.json 同目录。"""

    def __init__(self, config_path: Path):
        self.key_path = config_path.parent / ".secret_key"
        self._fernet: Optional[Fernet] = None
        self._lock = threading.RLock()

    def _load_or_create(self) -> Fernet:
        with self._lock:
            if self._fernet is not None:
                return self._fernet
            if self.key_path.exists():
                raw = self.key_path.read_bytes().strip()
                self._fernet = Fernet(raw)
                return self._fernet
            key = Fernet.generate_key()
            self.key_path.write_bytes(key)
            try:
                os.chmod(self.key_path, 0o600)
            except OSError:
                pass  # Windows
            self._fernet = Fernet(key)
            return self._fernet

    def encrypt(self, plaintext: str) -> str:
        if plaintext is None or plaintext == "":
            return ""
        if isinstance(plaintext, str) and plaintext.startswith(ENC_PREFIX):
            return plaintext  # already encrypted
        token = self._load_or_create().encrypt(plaintext.encode("utf-8")).decode("ascii")
        return ENC_PREFIX + token

    def decrypt(self, value: str) -> str:
        if value is None or value == "":
            return ""
        if not isinstance(value, str) or not value.startswith(ENC_PREFIX):
            return value  # legacy plaintext
        blob = value[len(ENC_PREFIX):].encode("ascii")
        try:
            return self._load_or_create().decrypt(blob).decode("utf-8")
        except (InvalidToken, Exception) as e:
            logger.error("[Config] decrypt failed (%s); check .secret_key", e)
            return ""


@dataclass
class MimoAccount:
    """Mimo账号配置（内存中为明文）"""
    service_token: str
    user_id: str
    xiaomichatbot_ph: str
    pass_token: str = ""
    c_user_id: str = ""
    login_time: str = ""
    last_test: str = ""
    is_valid: bool = False

    def to_masked_dict(self) -> dict:
        """API / UI 用：不回传完整 token。"""
        d = asdict(self)
        st = self.service_token or ""
        d["token_masked"] = (st[:16] + "..." + st[-6:]) if len(st) > 22 else ("***" if st else "")
        d.pop("service_token", None)
        d.pop("xiaomichatbot_ph", None)
        d.pop("pass_token", None)
        d.pop("c_user_id", None)
        return d

    def to_storage_dict(self, box: SecretBox) -> dict:
        """落盘用：敏感字段加密。"""
        return {
            "service_token": box.encrypt(self.service_token),
            "user_id": box.encrypt(self.user_id),
            "xiaomichatbot_ph": box.encrypt(self.xiaomichatbot_ph),
            "pass_token": box.encrypt(self.pass_token),
            "c_user_id": box.encrypt(self.c_user_id),
            "login_time": self.login_time,
            "last_test": self.last_test,
            "is_valid": self.is_valid,
        }


@dataclass
class Config:
    """应用配置（内存明文）"""
    api_keys: str = DEFAULT_API_KEYS
    admin_password: str = DEFAULT_ADMIN_PASSWORD
    mimo_accounts: List[MimoAccount] = None
    models: List[str] = None
    tools_passthrough: bool = DEFAULT_TOOLS_PASSTHROUGH
    compression_mode: str = DEFAULT_COMPRESSION_MODE
    # 滚动摘要用的对话模型（OpenAI 兼容）。留空则默认用 MiMo 本身。
    summary_api_url: str = ""
    summary_api_key: str = ""
    summary_model: str = ""

    def __post_init__(self):
        if self.mimo_accounts is None:
            self.mimo_accounts = []
        if self.models is None:
            self.models = []

    def to_dict(self):
        """管理 API 用：密码与 token 掩码。"""
        return {
            "api_keys": self.api_keys,
            "admin_password": "***" if self.admin_password else "",
            "mimo_accounts": [acc.to_masked_dict() for acc in self.mimo_accounts],
            "tools_passthrough": self.tools_passthrough,
            "compression_mode": self.compression_mode,
            "models": self.models,
            "summary_api_url": self.summary_api_url,
            "summary_model": self.summary_model,
            "summary_api_key": "***" if self.summary_api_key else "",
        }

    def to_save_dict(self, box: SecretBox) -> dict:
        return {
            "api_keys": self.api_keys,
            "admin_password": box.encrypt(self.admin_password),
            "mimo_accounts": [acc.to_storage_dict(box) for acc in self.mimo_accounts],
            "tools_passthrough": self.tools_passthrough,
            "compression_mode": self.compression_mode,
            "models": self.models,
            "summary_api_url": self.summary_api_url,
            "summary_model": self.summary_model,
            "summary_api_key": box.encrypt(self.summary_api_key),
        }


def _decrypt_account(raw: dict, box: SecretBox) -> MimoAccount:
    return MimoAccount(
        service_token=box.decrypt(raw.get("service_token", "")),
        user_id=box.decrypt(raw.get("user_id", "")),
        xiaomichatbot_ph=box.decrypt(raw.get("xiaomichatbot_ph", "")),
        pass_token=box.decrypt(raw.get("pass_token", "")),
        c_user_id=box.decrypt(raw.get("c_user_id", "")),
        login_time=raw.get("login_time", ""),
        last_test=raw.get("last_test", ""),
        is_valid=bool(raw.get("is_valid", False)),
    )


class ConfigManager:
    """配置管理器 - 线程安全"""

    def __init__(self, config_file: str = None):
        from .paths import DATA_DIR, ensure_data_dir
        ensure_data_dir()
        self.config_file = Path(config_file) if config_file else DATA_DIR / "config.json"
        self.box = SecretBox(self.config_file)
        self.config = Config()
        self.lock = threading.RLock()
        self.account_idx = 0
        self.conv_account_map = {}   # conv_id -> user_id：对话↔账号 粘性绑定（避免限速）
        self.load()

    def load(self):
        if not self.config_file.exists():
            self.save()
            return
        try:
            data = json.loads(self.config_file.read_text(encoding="utf-8"))
            accounts = [
                _decrypt_account(acc, self.box)
                for acc in data.get("mimo_accounts", [])
            ]
            self.config = Config(
                api_keys=data.get("api_keys", DEFAULT_API_KEYS),
                admin_password=self.box.decrypt(data.get("admin_password", DEFAULT_ADMIN_PASSWORD)),
                mimo_accounts=accounts,
                models=data.get("models", []),
                tools_passthrough=data.get("tools_passthrough", DEFAULT_TOOLS_PASSTHROUGH),
                compression_mode=data.get("compression_mode", DEFAULT_COMPRESSION_MODE),
                summary_api_url=data.get("summary_api_url", ""),
                summary_model=data.get("summary_model", ""),
                summary_api_key=self.box.decrypt(data.get("summary_api_key", "")),
            )
            # 一次性默认值对齐：旧公开默认 '***' → 'admin'（只影响出厂默认值，
            # 用户自设密码不受影响；保证“默认用户名/密码都是 admin”的预期）
            if self.config.admin_password == "***":
                self.config.admin_password = DEFAULT_ADMIN_PASSWORD
                logger.info("[Config] 旧默认密码 '***' 已对齐为 'admin'（仅影响出厂默认值）")
                self.save()
            # 明文 → 密文迁移
            if self._has_legacy_plaintext(data):
                logger.info("[Config] migrating plaintext secrets to encrypted storage")
                self.save()
        except Exception as e:
            logger.error("[Config] 加载配置失败: %s", e)
            self.config = Config()
            self.save()

    @staticmethod
    def _has_legacy_plaintext(data: dict) -> bool:
        pw = data.get("admin_password")
        if isinstance(pw, str) and pw and not pw.startswith(ENC_PREFIX):
            return True
        for acc in data.get("mimo_accounts", []):
            for k in _SENSITIVE_ACCOUNT_FIELDS:
                v = acc.get(k)
                if isinstance(v, str) and v and not v.startswith(ENC_PREFIX):
                    return True
        return False

    def save(self):
        with self.lock:
            try:
                payload = self.config.to_save_dict(self.box)
                # 原子写：先写临时文件再替换，避免写一半损坏 config.json（含密文凭证）
                tmp = self.config_file.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(str(tmp), str(self.config_file))
                try:
                    os.chmod(self.config_file, 0o600)
                except OSError:
                    pass
            except Exception as e:
                logger.error("[Config] 保存配置失败: %s", e)

    def validate_api_key(self, key: str) -> bool:
        with self.lock:
            keys = [k.strip() for k in self.config.api_keys.split(",")]
            return key in keys

    def get_next_account(self) -> Optional[MimoAccount]:
        with self.lock:
            if not self.config.mimo_accounts:
                return None
            from . import humanize as _humanize
            # 优先用未处于风控冷却期的账号（冷却账号 fail fast 只会报错）
            accounts = ([a for a in self.config.mimo_accounts
                         if not _humanize.is_cooling(a)]
                        or self.config.mimo_accounts)
            account = accounts[self.account_idx % len(accounts)]
            self.account_idx += 1
            return account

    def get_account_for_conversation(self, conv_id: str = None) -> Optional[MimoAccount]:
        """【多账号绑定】对话→账号 粘性分配。

        同一 conv 固定用同一账号；新对话绑到当前负载最低的账号。
        效果：2账号2对话→1对1；3对话2账号→1账号2对话；3账号2对话→1账号闲置。
        降低多对话并发时的限速风险。
        """
        with self.lock:
            accounts = self.config.mimo_accounts
            if not accounts:
                return None
            from . import humanize as _humanize
            # 风控冷却中的账号只在「全部冷却」时兜底使用（fail fast 给出明确提示）
            ready = [a for a in accounts if not _humanize.is_cooling(a)] or accounts
            if conv_id and conv_id in self.conv_account_map:
                uid = self.conv_account_map[conv_id]
                for acc in ready:
                    if acc.user_id == uid:
                        load = {a.user_id: sum(1 for v in self.conv_account_map.values() if v == a.user_id)
                                for a in ready}
                        logger.info("[账号绑定] conv=%s → user_id=%s（复用绑定）各账号负载=%s",
                                    conv_id[:12], uid, load)
                        return acc
                # 绑定的账号已移除 → 重新分配
            # 新对话：绑到当前活跃对话数最少的账号
            counts = {acc.user_id: 0 for acc in ready}
            for uid in self.conv_account_map.values():
                if uid in counts:
                    counts[uid] += 1
            best = min(ready, key=lambda a: counts.get(a.user_id, 0))
            if conv_id:
                self.conv_account_map[conv_id] = best.user_id
            load = {uid: counts.get(uid, 0) for uid in counts}
            logger.info("[账号绑定] conv=%s → user_id=%s（%s）各账号负载=%s",
                        conv_id[:12] if conv_id else "(未定)", best.user_id,
                        "新绑定" if conv_id else "预选(未绑定)", load)
            return best

    def bind_conversation(self, conv_id: str, user_id: str) -> None:
        """显式绑定对话→账号（会话续接/新建后校正绑定）。"""
        with self.lock:
            if conv_id and user_id:
                self.conv_account_map[conv_id] = user_id

    def update_config(self, new_config: dict):
        """局部更新。敏感字段传入 *** / enc: / 空 时保留原值；未传入的键也保留。"""
        with self.lock:
            if "mimo_accounts" in new_config:
                old_by_uid = {a.user_id: a for a in self.config.mimo_accounts}
                accounts = []
                for acc in new_config.get("mimo_accounts") or []:
                    fields = {k: v for k, v in acc.items() if k in MimoAccount.__dataclass_fields__}
                    st = fields.get("service_token", "")
                    uid = fields.get("user_id", "")
                    ph = fields.get("xiaomichatbot_ph", "")
                    prev = old_by_uid.get(uid)
                    if prev:
                        if st in ("***", "", None) or (isinstance(st, str) and st.startswith(ENC_PREFIX)):
                            fields["service_token"] = prev.service_token
                        if ph in ("***", "", None) or (isinstance(ph, str) and ph.startswith(ENC_PREFIX)):
                            fields["xiaomichatbot_ph"] = prev.xiaomichatbot_ph
                        # 续期凭证未随表单回传时保留，避免被误清空（pass_token/c_user_id）
                        for k in ("pass_token", "c_user_id"):
                            v = fields.get(k)
                            if v in ("***", "", None) or (isinstance(v, str) and v.startswith(ENC_PREFIX)):
                                fields[k] = getattr(prev, k)
                    accounts.append(MimoAccount(**fields))
            else:
                accounts = self.config.mimo_accounts

            pw = new_config.get("admin_password", self.config.admin_password)
            if pw in ("***", "", None) or (isinstance(pw, str) and pw.startswith(ENC_PREFIX)):
                pw = self.config.admin_password

            self.config = Config(
                api_keys=new_config.get("api_keys", self.config.api_keys),
                admin_password=pw,
                mimo_accounts=accounts,
                models=new_config.get("models", self.config.models),
                tools_passthrough=new_config.get("tools_passthrough", self.config.tools_passthrough),
                compression_mode=new_config.get("compression_mode", self.config.compression_mode),
                summary_api_url=new_config.get("summary_api_url", self.config.summary_api_url),
                summary_model=new_config.get("summary_model", self.config.summary_model),
                summary_api_key=new_config.get("summary_api_key", self.config.summary_api_key) if new_config.get("summary_api_key", "") not in ("", "***") else self.config.summary_api_key,
            )
            self.save()

    def get_config(self) -> dict:
        with self.lock:
            return self.config.to_dict()


config_manager = ConfigManager()
