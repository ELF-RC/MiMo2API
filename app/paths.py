"""统一数据目录：所有可变数据（配置/会话/用量/响应/上下文记录等）都放 main.py 同级的 data/。"""
from pathlib import Path

# main.py 同级的 data/
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def ensure_data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR
