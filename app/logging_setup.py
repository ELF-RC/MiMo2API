"""统一日志系统 — MiMo2API

输出到两个地方：
  1. `data/logs/mimo2api-YYYY-MM-DD.log` — 按日期分文件，每天一份，午夜自动切换；
     文件名保留日期，按日期可查。保留天数由 MIMO_LOG_KEEP_DAYS 控制（默认 30 天）。
  2. 控制台 — StreamHandler（保留终端可见性，替代散落的 print）

用法：
    from .logging_setup import get_logger
    logger = get_logger("routes")
    logger.info("...")

main.py 启动时调用 setup_logging() 完成初始化（幂等，多次调用无副作用）。
日志格式：时间 级别 [模块名] 消息 —— 详录所有操作，日志可复原系统发生了什么：
  - `[请求]` 行：每个 HTTP 请求（端点/模型/消息数/流式/参数/状态/耗时）
  - `[上游]` 行：每次 MiMo 调用（请求概要/响应/耗时/失败原因）
  - `[工具调用]`/`[工具执行]` 行：tool-call 格式/数量/工具名、执行参数与结果（截断）
  - `[账号绑定]` 行：conv → 账号分配与负载
  - `[ContextsTool]` 行：上下文记录增删查/淘汰/上限
  - `[压缩]`/`[滚动摘要]` 行：压缩触发与前后规模
  - `[查询]`/`[QueryGuard]` 行：query 构造长度/分块/硬截断
  - ERROR 行：含 traceback（logger.exception）

敏感信息脱敏：service_token / pass_token / secret 一律不落日志；
user_id / conv_id 属于标识信息，可保留。
"""

import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from .paths import DATA_DIR, ensure_data_dir

LOG_DIR = DATA_DIR / "logs"
LOG_BASENAME = "mimo2api"          # 文件名前缀：mimo2api-YYYY-MM-DD.log
LOG_SUFFIX = ".log"
KEEP_DAYS = int(os.getenv("MIMO_LOG_KEEP_DAYS", "30") or "30")  # 按日期保留天数
DATEFMT = "%Y-%m-%d %H:%M:%S"
FMT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
ROOT_NAME = "mimo2api"

_initialized = False
_init_lock = threading.Lock()


class DailyFileHandler(TimedRotatingFileHandler):
    """按日期分文件的滚动处理器。

    当天写 `mimo2api-YYYY-MM-DD.log`；跨午夜自动切到新日期文件。
    继承 TimedRotatingFileHandler（when='midnight'，suffix='%Y-%m-%d'），
    通过 namer 让轮转出的文件名保持 `mimo2api-YYYY-MM-DD.log` 形态，
    并把「当前活动文件」也命名为当天日期（而不是共享一个 mimo2api.log）。
    """

    def __init__(self, directory, when="midnight", interval=1,
                 backupCount=KEEP_DAYS, encoding="utf-8"):
        self._directory = Path(directory)
        self._date = datetime.now().strftime("%Y-%m-%d")
        base = str(self._directory / (LOG_BASENAME + LOG_SUFFIX))
        TimedRotatingFileHandler.__init__(
            self, base, when=when, interval=interval,
            backupCount=backupCount, encoding=encoding, utc=False, delay=True,
        )
        # 轮转出的旧文件改名为 mimo2api-YYYY-MM-DD.log（suffix 是日期）
        self.suffix = "%Y-%m-%d"
        self.namer = self._namer
        # 活动文件直接用当天日期命名
        self.baseFilename = str(self._file_for_date(self._date))

    @staticmethod
    def _namer(default_name: str) -> str:
        # default_name = .../mimo2api.log.2026-11-27 → .../mimo2api-2026-11-27.log
        m = re.search(r"\.(\d{4}-\d{2}-\d{2})$", default_name)
        if not m:
            return default_name
        date_part = m.group(1)
        stem = default_name[: m.start()]
        if stem.endswith(LOG_SUFFIX):
            stem = stem[: -len(LOG_SUFFIX)]
        return f"{stem}-{date_part}{LOG_SUFFIX}"

    def _file_for_date(self, date_str: str) -> Path:
        return self._directory / f"{LOG_BASENAME}-{date_str}{LOG_SUFFIX}"

    def shouldRollover(self, record) -> int:
        # 日期变了就切文件（比单纯依赖 when='midnight' 更稳：长时间无日志跨天后首个事件也能正确落新文件）
        return 1 if datetime.now().strftime("%Y-%m-%d") != self._date else 0

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        self._date = datetime.now().strftime("%Y-%m-%d")
        self.baseFilename = str(self._file_for_date(self._date))
        self.stream = self._open()
        # 清理超过保留天数的旧日志（按文件名日期）
        self._cleanup_old_files()

    def _cleanup_old_files(self) -> None:
        if KEEP_DAYS <= 0:
            return
        cutoff = datetime.now().strftime("%Y-%m-%d")
        try:
            from datetime import timedelta
            cutoff = (datetime.now() - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
        except Exception:
            pass
        for f in self._directory.glob(f"{LOG_BASENAME}-*{LOG_SUFFIX}"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", f.name)
            if m and m.group(1) < cutoff:
                try:
                    f.unlink()
                except OSError:
                    pass


def current_log_file() -> Path:
    """当天日志文件路径。"""
    return LOG_DIR / f"{LOG_BASENAME}-{datetime.now().strftime('%Y-%m-%d')}{LOG_SUFFIX}"


def setup_logging() -> None:
    """初始化日志（幂等）。按日期文件 + 控制台双通道。"""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        level_name = (os.getenv("MIMO_LOG_LEVEL") or "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)

        root = logging.getLogger(ROOT_NAME)
        root.setLevel(level)
        formatter = logging.Formatter(FMT, datefmt=DATEFMT)

        # 控制台（保持 print 时代的终端可见性）
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        root.addHandler(console)

        # 按日期分文件（data/logs/mimo2api-YYYY-MM-DD.log）
        try:
            ensure_data_dir()
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            file_handler = DailyFileHandler(LOG_DIR)
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
        except OSError as e:
            root.warning("日志文件不可写（%s），仅输出控制台: %s", LOG_DIR, e)

        # 子 logger 不重复输出
        root.propagate = False
        _initialized = True
        root.info("日志系统已初始化: file=%s level=%s 保留=%d 天",
                  current_log_file(), level_name, KEEP_DAYS)


def get_logger(name: str) -> logging.Logger:
    """取模块 logger（自动初始化）。name 如 'routes' / 'config' / 'tool_call'。"""
    setup_logging()
    if not name or name == ROOT_NAME:
        return logging.getLogger(ROOT_NAME)
    return logging.getLogger(f"{ROOT_NAME}.{name}")


def trunc(obj, limit: int = 500) -> str:
    """把任意对象转成截断后的字符串（工具结果/参数详录用，防止日志爆炸）。"""
    try:
        s = obj if isinstance(obj, str) else repr(obj)
    except Exception:
        s = f"<unrepresentable {type(obj).__name__}>"
    if len(s) <= limit:
        return s
    return s[:limit] + f"...(截断,共{len(s)}字)"
