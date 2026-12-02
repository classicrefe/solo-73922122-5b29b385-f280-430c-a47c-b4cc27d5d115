"""运行配置（全部可用环境变量覆盖，便于 Docker Compose 与自测）。"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


# SQLite 数据库文件路径（容器内挂载卷 /data/dome.db）
DB_PATH: str = os.environ.get("DOME_DB_PATH", str(_REPO_ROOT / "data" / "dome.db"))

# 允许 POST /api/admin/reset 清空全场数据（演示与自测用；生产可关闭）
ENABLE_RESET: bool = _bool("DOME_ENABLE_RESET", False)

# 首次启动且库为空时，载入「环形接缝 + 领单后更正被退回」演示场景
SEED_DEMO: bool = _bool("DOME_SEED_DEMO", False)

# 后台更正重算的人为延时（秒），仅用于验证「领单/完工不等待更正算完」
RECOMPUTE_DELAY_SECONDS: float = float(os.environ.get("DOME_RECOMPUTE_DELAY_SECONDS", "0") or "0")

# 投影机录入上限
MAX_PROJECTORS: int = 32

# SQLite 写锁等待（毫秒）
BUSY_TIMEOUT_MS: int = 30_000

APP_NAME = "球幕调光发单服务"
APP_VERSION = "1.0.0"
