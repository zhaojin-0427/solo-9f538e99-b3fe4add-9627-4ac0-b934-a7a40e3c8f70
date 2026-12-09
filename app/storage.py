"""存储引擎：WAL（JSONL 事件日志）+ 不可变 Blob 正文库 + 内存索引。

目录布局（根目录由 NDT_DATA_DIR 指定，容器内为卷 /data）::

    /data
    ├── wal/wal.log                 # 追加式 WAL，每条记录一行 JSON，带 seq 与 crc32
    ├── tmp/upload-<uuid>.part     # 正在写入的报告暂存（崩溃后启动即清理）
    └── blobs/<line>/<part>/<seq>-<sha256前16>.bin   # 每次签收的不可变正文

提交协议（签收前必须全部完成）：
  1. 请求体流式写入 tmp 暂存文件，增量计算 sha256，结束后 flush+fsync；
  2. 同文件系统内 os.replace 到 blobs 最终路径，并 fsync 父目录；
  3. 追加 signed 记录到 WAL，flush+fsync WAL；
  4. 更新内存索引，随后接口才返回签收凭证。

崩溃恢复：
  - 重放 WAL，校验 crc 与连续性；尾部残行（写 WAL 途中被强杀）截断修复；
  - 清空 tmp（写到一半的件从未进入 WAL，天然不入账）；
  - GC 没有任何 WAL 记录引用的孤儿 blob（rename 后、WAL 前崩溃等窗口）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import uuid
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import DATA_DIR, MAX_REPORT_BYTES
from .errors import APIError


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def crc32_hex(obj: dict[str, Any]) -> str:
    """对去掉 crc 字段的记录做规范化 JSON 的 crc32，用于发现残行/损坏。"""
    body = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"{zlib.crc32(body.encode('utf-8')) & 0xFFFFFFFF:08x}"


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def fsync_dir(path: Path) -> None:
    """fsync 目录，保证目录项（新建/重命名）落盘。"""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class StagingUpload:
    """流式接收一份报告到暂存文件，全程不把正文读进内存。"""

    def __init__(self, tmp_dir: Path, max_bytes: int) -> None:
        self.path = tmp_dir / f"upload-{uuid.uuid4().hex}.part"
        self._fh = open(self.path, "wb")
        self._hasher = hashlib.sha256()
        self.size = 0
        self.max_bytes = max_bytes
        self._closed = False

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._fh.write(chunk)
        self._hasher.update(chunk)
        self.size += len(chunk)
        if self.size > self.max_bytes:
            raise APIError(
                413,
                "REPORT_TOO_LARGE",
                f"报告正文超过上限 {self.max_bytes} 字节（已收到 {self.size} 字节）",
                {"max_bytes": self.max_bytes, "received": self.size},
            )

    def finish(self) -> tuple[int, str]:
        """正文接收完毕：刷盘并返回 (字节数, sha256)。"""
        if not self._closed:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._closed = True
        return self.size, self._hasher.hexdigest()

    def discard(self) -> None:
        """请求失败/中止时关闭并删除暂存文件。"""
        if not self._closed:
            try:
                self._fh.close()
            except OSError:
                pass
            self._closed = True
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


class Store:
    """WAL + Blob 存储与内存查询索引。"""

    def __init__(self, root: Path | str | None = None, max_bytes: int | None = None) -> None:
        self.root = Path(root) if root is not None else DATA_DIR
        self.max_bytes = max_bytes if max_bytes is not None else MAX_REPORT_BYTES
        self.wal_dir = self.root / "wal"
        self.wal_path = self.wal_dir / "wal.log"
        self.tmp_dir = self.root / "tmp"
        self.blob_dir = self.root / "blobs"

        self._lock = threading.RLock()
        self.next_seq = 0

        # key = (line, part)
        self.current: dict[tuple[str, str], dict[str, Any]] = {}
        self.versions: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        # 复核结论按“签收版本”隔离：review_state[(line,part)][target_seq] = 最新 review 记录。
        # 换版后旧版结论保留、新版不继承，版本列表逐版展示，台账只取当前版。
        self.review_state: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
        self.gate_state: dict[str, dict[str, Any]] = {}
        self.verify_latest: dict[tuple[str, str], dict[str, Any]] = {}
        self.verify_runs: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ 启动恢复

    def init(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.wal_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        if not self.wal_path.exists():
            self.wal_path.touch()
            fsync_dir(self.wal_dir)
        self._replay_wal()
        self._cleanup_tmp()
        self._gc_orphan_blobs()

    def _replay_wal(self) -> None:
        records: list[dict[str, Any]] = []
        bad_offset: int | None = None
        with open(self.wal_path, "rb") as fh:
            while True:
                line_start = fh.tell()
                line = fh.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line.decode("utf-8"))
                    stored_crc = rec.pop("crc", None)
                    if not isinstance(stored_crc, str) or crc32_hex(rec) != stored_crc:
                        raise ValueError("crc mismatch")
                    rec["crc"] = stored_crc
                    seq = int(rec["seq"])
                    if seq != len(records) + 1:
                        raise ValueError(f"seq gap: expected {len(records) + 1}, got {seq}")
                except Exception:
                    # 最后一行残损（强杀发生在 WAL 追加期间）：截断到该行起点
                    bad_offset = line_start
                    break
                records.append(rec)

        if bad_offset is not None:
            with open(self.wal_path, "r+b") as fh:
                fh.truncate(bad_offset)
                fh.flush()
                os.fsync(fh.fileno())

        for rec in records:
            self._apply(rec)
        if records:
            self.next_seq = max(int(r["seq"]) for r in records)

    def _cleanup_tmp(self) -> None:
        """启动时清空暂存目录：写到一半的上传没有 WAL 记录，绝不能入账。"""
        if not self.tmp_dir.exists():
            return
        for child in self.tmp_dir.iterdir():
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink()
            except OSError:
                pass

    def _gc_orphan_blobs(self) -> None:
        """删除不被任何 WAL signed 记录引用的正文文件（崩溃窗口残留）。"""
        referenced: set[str] = set()
        for recs in self.versions.values():
            for rec in recs:
                referenced.add(rec["blob"])
        if not self.blob_dir.exists():
            return
        for path in self.blob_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if rel not in referenced:
                try:
                    path.unlink()
                except OSError:
                    pass
        # 清理空目录
        for dirpath, dirnames, filenames in os.walk(self.blob_dir, topdown=False):
            try:
                if not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass

    def _apply(self, rec: dict[str, Any]) -> None:
        rtype = rec.get("type")
        if rtype == "signed":
            key = (rec["line"], rec["part"])
            self.versions[key].append(rec)
            self.current[key] = rec
        elif rtype == "review":
            key = (rec["line"], rec["part"])
            # 旧卷里的 review 记录没有 target_seq（旧请求省略序号）：
            # 按重放顺序，此时 self.current 正是该结论登记时生效的版本。
            target_seq = rec.get("target_seq")
            if target_seq is None:
                cur = self.current.get(key)
                target_seq = int(cur["seq"]) if cur is not None else 0
                rec = dict(rec)
                rec["target_seq"] = target_seq
            self.review_state[key][int(target_seq)] = rec
        elif rtype == "gate":
            self.gate_state[rec["line"]] = rec
        elif rtype == "verify_run":
            self.verify_runs.append(rec)
            for result in rec.get("results", []):
                self.verify_latest[(result["line"], result["part"])] = result

    # ------------------------------------------------------------------ WAL 追加

    def _append_wal(self, rec: dict[str, Any]) -> None:
        line = (json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        with open(self.wal_path, "ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def _next_seq_locked(self) -> int:
        self.next_seq += 1
        return self.next_seq

    def new_staging(self) -> StagingUpload:
        # 自愈：正常由 init() 建目录；若数据目录子结构被外部清理，这里确保可写
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return StagingUpload(self.tmp_dir, self.max_bytes)

    # ------------------------------------------------------------------ 写操作

    def commit_signed(
        self, line: str, part: str, staging: StagingUpload
    ) -> dict[str, Any]:
        """把已接收完的暂存正文原子落位并写入 WAL；成功后才构成签收。"""
        with self._lock:
            size, sha = staging.finish()
            seq = self._next_seq_locked()
            rel_blob = f"blobs/{line}/{part}/{seq:08d}-{sha[:16]}.bin"
            dest = self.root / rel_blob
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging.path, dest)  # 同一 /data 文件系统，原子改名
            fsync_dir(dest.parent)

            rec: dict[str, Any] = {
                "seq": seq,
                "ts": utc_now_iso(),
                "type": "signed",
                "line": line,
                "part": part,
                "size": size,
                "sha256": sha,
                "blob": rel_blob,
                "media_type": "application/octet-stream",
            }
            rec["crc"] = crc32_hex(rec)
            self._append_wal(rec)  # fsync 完成
            self._apply(rec)
            fsync_dir(self.wal_dir)
            return rec

    def find_version(self, line: str, part: str, target_seq: int) -> dict[str, Any] | None:
        """按签收序号定位某件的历史版本 signed 记录；不存在返回 None。"""
        for rec in self.versions.get((line, part), ()):  # type: ignore[arg-type]
            if int(rec["seq"]) == int(target_seq):
                return rec
        return None

    def add_review(
        self,
        line: str,
        part: str,
        action: str,
        note: str | None,
        target_seq: int | None = None,
    ) -> dict[str, Any]:
        """登记单件复核结论（pending=报待核 / approve=核准）。

        - target_seq 为空（旧请求）：结论记在受理时该件的当前生效版本；
        - target_seq 非空：必须命中该件的某个签收版本（换版后仍可登记原版）；
        - approve 前对该版本正文做 sha256 校验：正文缺失或与签收时不符一律拒绝，
          不写 WAL、不动该版本既有结论（“须拒绝核准并保留原结论”）。

        正文哈希在全局锁外完成（固定 1 MiB 分块、内存恒定），避免 64 MiB 件
        核准时长时间挡住其他件的签收。
        """
        key = (line, part)
        with self._lock:
            cur = self.current.get(key)
            if cur is None:
                raise APIError(404, "REPORT_NOT_FOUND", f"件 {line}/{part} 未签收")
            if target_seq is None:
                version_rec = cur
            else:
                version_rec = self.find_version(line, part, target_seq)
                if version_rec is None:
                    raise APIError(
                        404,
                        "REPORT_VERSION_NOT_FOUND",
                        f"件 {line}/{part} 不存在签收序号 {target_seq} 的版本",
                        {"line": line, "part": part, "requested_seq": target_seq,
                         "current_seq": int(cur["seq"])},
                    )

        if action == "approve":
            # 与下载同一套校验：缺失 404 BLOB_MISSING，损坏 409 REPORT_CORRUPT；
            # 抛错即直接返回，WAL 不追加、原结论保留。
            self.verify_blob_for_download(version_rec)

        with self._lock:
            seq = self._next_seq_locked()
            rec: dict[str, Any] = {
                "seq": seq,
                "ts": utc_now_iso(),
                "type": "review",
                "line": line,
                "part": part,
                "target_seq": int(version_rec["seq"]),
                "action": action,  # pending=报待核 / approve=单件核准
                "note": note,
            }
            rec["crc"] = crc32_hex(rec)
            self._append_wal(rec)
            self._apply(rec)
            return rec

    def set_gate(self, line: str, mode: str, reason: str | None) -> dict[str, Any]:
        with self._lock:
            seq = self._next_seq_locked()
            rec: dict[str, Any] = {
                "seq": seq,
                "ts": utc_now_iso(),
                "type": "gate",
                "line": line,
                "mode": mode,  # active=核验进行 / paused=核验暂停
                "reason": reason,
            }
            rec["crc"] = crc32_hex(rec)
            self._append_wal(rec)
            self._apply(rec)
            return rec

    def verify_line(self, line: str) -> dict[str, Any]:
        """对该产线当前所有已签收件做正文 sha256 核验，结果作为 verify_run 入 WAL。"""
        with self._lock:
            keys = sorted((k for k in self.current if k[0] == line), key=lambda k: k[1])
            results: list[dict[str, Any]] = []
            for ln, part in keys:
                rec = self.current[(ln, part)]
                blob_path = self.root / rec["blob"]
                actual = sha256_file(blob_path) if blob_path.is_file() else None
                ok = actual == rec["sha256"]
                results.append(
                    {
                        "line": ln,
                        "part": part,
                        "seq": rec["seq"],
                        "ok": ok,
                        "expected_sha256": rec["sha256"],
                        "actual_sha256": actual,
                        "size": rec["size"],
                    }
                )
            run: dict[str, Any] = {
                "seq": self._next_seq_locked(),
                "ts": utc_now_iso(),
                "type": "verify_run",
                "line": line,
                "run_id": uuid.uuid4().hex,
                "results": results,
            }
            run["crc"] = crc32_hex(run)
            self._append_wal(run)
            self._apply(run)
            return run

    # ------------------------------------------------------------------ 读/校验

    def gate_mode(self, line: str) -> str:
        rec = self.gate_state.get(line)
        return str(rec["mode"]) if rec else "active"

    def verify_blob_for_download(self, rec: dict[str, Any]) -> Path:
        """下载前校验正文；不一致（盘损/被改写）即拒绝。"""
        path = self.root / rec["blob"]
        if not path.is_file():
            raise APIError(
                404,
                "BLOB_MISSING",
                f"件 {rec['line']}/{rec['part']} 的报告正文文件缺失",
                {"blob": rec["blob"]},
            )
        actual = sha256_file(path)
        if actual != rec["sha256"]:
            raise APIError(
                409,
                "REPORT_CORRUPT",
                f"件 {rec['line']}/{rec['part']} 正文校验和与签收记录不一致，拒绝下载，须补测",
                {
                    "line": rec["line"],
                    "part": rec["part"],
                    "expected_sha256": rec["sha256"],
                    "actual_sha256": actual,
                    "blob": rec["blob"],
                },
            )
        return path

    def part_view(self, rec: dict[str, Any]) -> dict[str, Any]:
        key = (rec["line"], rec["part"])
        # 结论按版取：版本列表里每个版本只显示登记在本版 seq 上的结论；
        # 产线台账传入当前版记录，自然只显示当前版结论。
        review = self.review_state.get(key, {}).get(int(rec["seq"]))
        latest_verify = self.verify_latest.get(key)
        current_seq = rec["seq"]
        verify_state: str | None = None
        retest_required = False
        if latest_verify is not None and latest_verify["seq"] == current_seq:
            verify_state = "ok" if latest_verify["ok"] else "corrupt"
            retest_required = not latest_verify["ok"]
        return {
            "line": rec["line"],
            "part": rec["part"],
            "seq": rec["seq"],
            "size": rec["size"],
            "sha256": rec["sha256"],
            "blob_relpath": rec["blob"],
            "signed_at": rec["ts"],
            "review_target_seq": int(rec["seq"]),
            "review_state": review["action"] if review else None,
            "review_record_seq": review["seq"] if review else None,
            "review_note": review.get("note") if review else None,
            "verify_state": verify_state,
            "retest_required": retest_required,
        }

    def line_names(self) -> list[str]:
        names = {key[0] for key in self.current} | set(self.gate_state.keys())
        return sorted(names)

    def line_detail(self, line: str) -> dict[str, Any]:
        keys = sorted((k for k in self.current if k[0] == line), key=lambda k: k[1])
        parts = [self.part_view(self.current[k]) for k in keys]
        review_counts = {"pending": 0, "approve": 0, "unreviewed": 0}
        verify_counts = {"ok": 0, "corrupt": 0, "unchecked": 0}
        retest_parts: list[str] = []
        version_count = 0
        for view in parts:
            if view["review_state"] == "pending":
                review_counts["pending"] += 1
            elif view["review_state"] == "approve":
                review_counts["approve"] += 1
            else:
                review_counts["unreviewed"] += 1
            if view["verify_state"] == "ok":
                verify_counts["ok"] += 1
            elif view["verify_state"] == "corrupt":
                verify_counts["corrupt"] += 1
                retest_parts.append(view["part"])
            else:
                verify_counts["unchecked"] += 1
            version_count += len(self.versions[(line, view["part"])])
        gate_rec = self.gate_state.get(line)
        return {
            "line": line,
            "gate": self.gate_mode(line),
            "gate_reason": gate_rec.get("reason") if gate_rec else None,
            "gate_record_seq": gate_rec["seq"] if gate_rec else None,
            "part_count": len(parts),
            "signed_version_count": version_count,
            "review_counts": review_counts,
            "verify_counts": verify_counts,
            "retest_parts": retest_parts,
            "parts": parts,
        }

    def retest_items(self, line: str | None = None) -> list[dict[str, Any]]:
        """须补测清单：最近一次核验针对“当前生效版本”且结果为损坏的件。

        补测报告以原件号签收后，当前版本 seq 前进，旧核验结果不再匹配，
        该件立即退出清单（无需额外删除动作，且重启后由 WAL 重放保持）。
        """
        items: list[dict[str, Any]] = []
        for key, rec in self.current.items():
            ln, part = key
            if line is not None and ln != line:
                continue
            latest_verify = self.verify_latest.get(key)
            if latest_verify is None:
                continue
            if not latest_verify["ok"] and latest_verify["seq"] == rec["seq"]:
                items.append(
                    {
                        "line": ln,
                        "part": part,
                        "current_seq": rec["seq"],
                        "expected_sha256": rec["sha256"],
                        "actual_sha256": latest_verify.get("actual_sha256"),
                        "verified_run_seq": latest_verify["seq"],
                        "reason": "报告正文校验和不一致（正文损坏/被改写）",
                    }
                )
        items.sort(key=lambda x: (x["line"], x["part"]))
        return items
