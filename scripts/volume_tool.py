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
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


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

    args = parser.parse_args(argv)
    if args.cmd == "tmp-list":
        return cmd_tmp_list(args)
    if args.cmd == "corrupt":
        return cmd_corrupt(args)
    if args.cmd == "sha256":
        return cmd_sha256(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
