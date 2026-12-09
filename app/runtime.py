"""进程 RSS 采集：直接读 /proc/self/status，零第三方依赖。

VmRSS  = 当前常驻内存（KB）
VmHWM  = 进程生命周期内常驻内存峰值（KB，高水位）
"""
from __future__ import annotations

from pathlib import Path


def proc_rss_kb() -> tuple[int | None, int | None]:
    rss_kb: int | None = None
    hwm_kb: int | None = None
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None, None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            try:
                rss_kb = int(line.split()[1])
            except (IndexError, ValueError):
                pass
        elif line.startswith("VmHWM:"):
            try:
                hwm_kb = int(line.split()[1])
            except (IndexError, ValueError):
                pass
    return rss_kb, hwm_kb
