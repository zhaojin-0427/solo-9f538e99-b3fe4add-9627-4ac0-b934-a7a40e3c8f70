#!/usr/bin/env python3
"""卷内维护小工具（仅标准库）。

由 scripts/drill.py 调用：
  - 容器后端：`docker compose exec api python /app/scripts/volume_tool.py ...`
    （服务运行中查看 tmp）或 `docker compose run --rm --entrypoint python api ...`
    （服务强停后损坏正文，仍挂载同一命名卷 /data）；
  - 本地后端：直接用本机 Python 运行本脚本，--data-dir 指向演练数据目录。

子命令：
  tmp-list                      列出 tmp/ 下的暂存文件（强杀写到一半的残件）
  corrupt --path <相对路径>     翻转正文 [offset, offset+length) 区间的每个字节
  sha256 --path <相对路径>      计算文件 sha256
  legacy-review --line --part --action [--note]
                                向 WAL 追加一条旧式 review 记录（不含 target_seq），
                                用于验证旧卷重启后“无序号结论归到登记时生效版本”
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path


def crc32_hex(obj: dict) -> str:
    body = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"{zlib.crc32(body.encode('utf-8')) & 0xFFFFFFFF:08x}"


def _resolve_within(data_dir: Path, rel: str) -> Path:
    root = data_dir.resolve()
    target = (data_dir / rel).resolve()
    if target != root and root not in target.parents:
        raise SystemExit(f"拒绝访问数据目录之外的路径: {rel}")
    return target


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_tmp_list(args: argparse.Namespace) -> int:
    tmp = Path(args.data_dir) / "tmp"
    files = []
    if tmp.is_dir():
        for p in sorted(tmp.iterdir()):
            if p.is_file():
                files.append({"name": p.name, "size": p.stat().st_size})
    print(json.dumps({"tmp_dir": str(tmp), "tmp_files": files}, ensure_ascii=False))
    return 0


def cmd_corrupt(args: argparse.Namespace) -> int:
    target = _resolve_within(Path(args.data_dir), args.path)
    if not target.is_file():
        raise SystemExit(f"目标文件不存在: {target}")
    size = target.stat().st_size
    offset = args.offset if args.offset >= 0 else size // 2  # 默认损坏正文中段
    length = min(args.length, size - offset)
    if length <= 0:
        raise SystemExit(f"损坏区间无效: offset={offset} size={size}")
    with open(target, "r+b") as fh:
        fh.seek(offset)
        block = fh.read(length)
        flipped = bytes(b ^ 0xFF for b in block)  # 逐字节取反，必然改变校验和
        fh.seek(offset)
        fh.write(flipped)
        fh.flush()
        os.fsync(fh.fileno())
    print(
        json.dumps(
            {
                "path": args.path,
                "size": size,
                "offset": offset,
                "length": length,
                "sha256_after": sha256_of(target),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_sha256(args: argparse.Namespace) -> int:
    target = _resolve_within(Path(args.data_dir), args.path)
    print(json.dumps({"path": args.path, "sha256": sha256_of(target), "size": target.stat().st_size}))
    return 0


def cmd_legacy_review(args: argparse.Namespace) -> int:
    """追加一条没有 target_seq 字段的旧式 review WAL 记录（模拟旧版本服务的卷）。

    seq 取现有 WAL 最后序号 + 1，crc 按服务端同一规则计算，保证重启重放可被接受。
    """
    wal = Path(args.data_dir) / "wal" / "wal.log"
    if not wal.is_file():
        raise SystemExit(f"WAL 不存在: {wal}")
    last_seq = 0
    with open(wal, "rb") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                last_seq = max(last_seq, int(json.loads(line.decode("utf-8"))["seq"]))
            except (ValueError, KeyError, json.JSONDecodeError):
                continue
    rec = {
        "seq": last_seq + 1,
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "type": "review",
        "line": args.line,
        "part": args.part,
        "action": args.action,
        "note": args.note,
        # 刻意不写 target_seq：这就是旧版本服务留下的记录格式
    }
    rec["crc"] = crc32_hex(rec)
    line = (json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    with open(wal, "ab") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    print(json.dumps({"appended": True, "wal": str(wal), "seq": rec["seq"],
                      "has_target_seq": False, "record": rec}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NDT 归档卷维护工具")
    parser.add_argument("--data-dir", default=os.environ.get("NDT_DATA_DIR", "/data"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("tmp-list", help="列出暂存目录文件")

    p_corrupt = sub.add_parser("corrupt", help="翻转指定正文文件中段字节")
    p_corrupt.add_argument("--path", required=True, help="相对数据根目录的路径，如 blobs/A/A-032/00000033-xxxx.bin")
    p_corrupt.add_argument("--offset", type=int, default=-1, help="字节偏移，-1=文件中段")
    p_corrupt.add_argument("--length", type=int, default=4096, help="损坏长度（默认 4096）")

    p_sha = sub.add_parser("sha256", help="计算文件 sha256")
    p_sha.add_argument("--path", required=True)

    p_legacy = sub.add_parser("legacy-review", help="追加旧式（无 target_seq）review WAL 记录")
    p_legacy.add_argument("--line", required=True)
    p_legacy.add_argument("--part", required=True)
    p_legacy.add_argument("--action", choices=["pending", "approve"], required=True)
    p_legacy.add_argument("--note", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "tmp-list":
        return cmd_tmp_list(args)
    if args.cmd == "corrupt":
        return cmd_corrupt(args)
    if args.cmd == "sha256":
        return cmd_sha256(args)
    if args.cmd == "legacy-review":
        return cmd_legacy_review(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
