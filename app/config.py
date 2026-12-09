"""运行配置：全部可通过环境变量覆盖，便于容器与本地演练。"""
from __future__ import annotations

import os
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# 持久化根目录：容器内为挂载卷 /data；本地演练指向独立临时目录
DATA_DIR = Path(os.environ.get("NDT_DATA_DIR", "/data"))

# 单份报告正文大小上限（演练报文为 4 MiB，默认上限 64 MiB）
MAX_REPORT_BYTES = _int_env("NDT_MAX_BYTES", 64 * 1024 * 1024)

# RSS 考核上限（MiB），仅用于 /health 输出与演练脚本断言
RSS_LIMIT_MIB = _int_env("NDT_RSS_LIMIT_MIB", 128)

SERVICE_NAME = "ndt-archive"
