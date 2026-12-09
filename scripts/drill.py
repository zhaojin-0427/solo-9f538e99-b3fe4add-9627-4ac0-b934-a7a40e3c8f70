#!/usr/bin/env python3
"""探伤归档服务 —— 端到端演练脚本（仅依赖 Python 标准库）。

完整复现题目场景：
  1. Docker Compose 启动 FastAPI 服务（或 --backend local 直接拉起 uvicorn）；
  2. 两线交错签收：每份报告 4 MiB，甲线 A 签收 64 份、乙线 B 签收 1 份；
  3. 甲线再交 A-065，只发一半时 SIGKILL 强停服务；
  4. 停机后在原卷上翻转甲线中段已签收件 A-032 的正文；
  5. 用原卷重启：甲线核验暂停期间，乙线仍能取旧件 B-001、签收新件 B-002；
  6. 甲线单件“报待核 / 核准”两种操作都走一遍，再全量核验；
  7. 须补测清单恰为 A-032；坏件下载被拒(409)；A-065 未入账(404)；
     其余 63 件全部按原号下载，正文与签收时 sha256 一致；
  8. A-032 用原件号签收补测报告 → 退出清单、原号取到新报告；再次重启后依旧；
  9. 全程采样 /health 的 VmHWM 峰值 RSS，断言 <= 128 MiB。

用法：
  python3 scripts/drill.py                     # 自动选择 docker（优先）或 local
  python3 scripts/drill.py --backend docker    # 显式 Docker Compose 全流程
  python3 scripts/drill.py --backend local \
      --server-python /usr/bin/python3 \
      --server-pythonpath /tmp/ndt-pylibs      # 无 Docker 时的本机实跑方式

退出码：0 全部断言通过；1 存在失败检查或致命错误。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_OK = "PASS"
CHECK_FAIL = "FAIL"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make_payload(line: str, part: str, tag: str, size: int) -> bytes:
    """生成确定性的 size 字节报告正文（同 key+tag 任意时刻再生结果一致）。"""
    material = f"NDT-FLAW-REPORT|line={line}|part={part}|tag={tag}|".encode("utf-8")
    seed_digest = hashlib.sha256(material).digest()
    seed = int.from_bytes(seed_digest[:8], "little") or 1
    block_len = 65536
    block = bytearray(block_len)
    x = seed & 0xFFFFFFFF or 1
    for off in range(0, block_len, 4):
        # xorshift32
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        x &= 0xFFFFFFFF
        block[off:off + 4] = x.to_bytes(4, "little")
    pattern = bytes(block)
    data = (pattern * (size // block_len + 1))[:size]
    header = material + f"size={size} sha256-seed={seed_digest.hex()}\n".encode("utf-8")
    if len(header) >= size:
        header = header[:size]
    return header + data[len(header):]


def build_multipart(field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----ndtdrill" + uuid.uuid4().hex
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    return body, f"multipart/form-data; boundary={boundary}"


class DrillError(RuntimeError):
    pass


# --------------------------------------------------------------------------- 后端抽象


class DockerBackend:
    """通过 docker compose 操作真实 Compose 栈；数据在命名卷 ndt_data。"""

    name = "docker"

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.running = False
        self.container = "ndt-archive-api"

    def _compose(self, comp_args: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
        cmd = ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), *comp_args]
        proc = subprocess.run(
            cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=timeout
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-3000:]
            raise DrillError(f"命令失败({proc.returncode}): {' '.join(cmd)}\n{tail}")
        return proc

    def reset(self) -> None:
        if not shutil.which("docker"):
            raise DrillError("未找到 docker 可执行文件")
        ver = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
        if ver.returncode != 0:
            raise DrillError("docker compose 不可用")
        self._compose(["down", "-v", "--remove-orphans"], timeout=180)
        up_args = ["up", "-d"] + ([] if self.args.no_build else ["--build"])
        self._compose(up_args, timeout=900)
        self.running = True

    def kill(self) -> None:
        self._compose(["kill", "-s", "KILL", "api"], timeout=120)
        deadline = time.time() + 20
        while time.time() < deadline:
            p = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                capture_output=True, text=True,
            )
            if p.stdout.strip() == "false":
                self.running = False
                return
            time.sleep(0.2)
        self.running = False

    def start(self) -> None:
        self._compose(["up", "-d", "api"], timeout=180)
        self.running = True

    def tool(self, tool_args: list[str]) -> dict[str, Any]:
        base = ["python", "/app/scripts/volume_tool.py", "--data-dir", "/data"]
        if self.running:
            p = self._compose(["exec", "-T", "api", *base, *tool_args], timeout=90)
        else:
            # 镜像未设 ENTRYPOINT（Dockerfile 显式 ENTRYPOINT []），
            # 这里直接把 `python /app/scripts/volume_tool.py ...` 作为 run 的命令，
            # 不能再加 --entrypoint python，否则会拼成 `python python ...`。
            p = self._compose(
                ["run", "--rm", "-T", "api", *base, *tool_args],
                timeout=180,
            )
        lines = [ln for ln in p.stdout.strip().splitlines() if ln.strip()]
        if not lines:
            raise DrillError(f"volume_tool 无输出: {p.stderr[-1000:]}")
        return json.loads(lines[-1])

    def logs_tail(self, n: int = 60) -> str:
        try:
            p = self._compose(["logs", "--tail", str(n), "api"], timeout=60)
            return (p.stdout or "")[-4000:] + (p.stderr or "")[-2000:]
        except Exception as exc:  # noqa: BLE001
            return f"(取日志失败: {exc})"

    def check_alive(self) -> None:
        try:
            p = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                capture_output=True, text=True, timeout=15,
            )
            if p.stdout.strip() != "true":
                raise DrillError(f"容器 {self.container} 未在运行\n{self.logs_tail()}")
        except DrillError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DrillError(f"检查容器状态失败: {exc}") from exc

    def teardown(self) -> None:
        self._compose(["down", "-v", "--remove-orphans"], timeout=180)
        self.running = False


class LocalBackend:
    """无 Docker 时在本机直接拉起 uvicorn，数据目录即“原卷”。"""

    name = "local"

    def __init__(self, args: argparse.Namespace, port: int) -> None:
        self.args = args
        self.data_dir = Path(args.data_dir)
        self.server_python = args.server_python
        self.pythonpath = args.server_pythonpath
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.pidfile = self.data_dir.parent / f"ndt-drill-local-{port}.pid"
        self.log_path = REPO_ROOT / "var" / "local-server.log"
        self.running = False

    def _kill_pidfile(self) -> None:
        try:
            pid = int(self.pidfile.read_text().strip())
        except (FileNotFoundError, ValueError):
            return
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
        try:
            self.pidfile.unlink()
        except OSError:
            pass

    def reset(self) -> None:
        self._kill_pidfile()
        shutil.rmtree(self.data_dir, ignore_errors=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._spawn()

    def _spawn(self) -> None:
        env = os.environ.copy()
        env["NDT_DATA_DIR"] = str(self.data_dir)
        pp = [str(REPO_ROOT)]
        if self.pythonpath:
            pp.append(self.pythonpath)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(pp) + (
            os.pathsep + existing if existing else ""
        )
        log_fh = open(self.log_path, "ab")  # noqa: SIM115
        log_fh.write(
            f"\n===== boot {now_iso()} python={self.server_python} "
            f"port={self.port} data={self.data_dir} =====\n".encode()
        )
        log_fh.flush()
        cmd = [
            self.server_python, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(self.port),
            "--workers", "1", "--no-access-log",
        ]
        self.proc = subprocess.Popen(
            cmd, cwd=str(REPO_ROOT), env=env,
            stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True,
        )
        self.pidfile.write_text(str(self.proc.pid))
        self.running = True

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.running = False

    def start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self._spawn()

    def tool(self, tool_args: list[str]) -> dict[str, Any]:
        cmd = [
            sys.executable, str(REPO_ROOT / "scripts" / "volume_tool.py"),
            "--data-dir", str(self.data_dir), *tool_args,
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            raise DrillError(f"volume_tool 失败: {p.stderr[-1000:]}")
        lines = [ln for ln in p.stdout.strip().splitlines() if ln.strip()]
        return json.loads(lines[-1])

    def logs_tail(self, n: int = 60) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            return "(无本地日志)"

    def check_alive(self) -> None:
        if self.proc is not None and self.proc.poll() is not None:
            raise DrillError(
                f"本地服务进程已提前退出 code={self.proc.returncode}\n{self.logs_tail()}"
            )

    def teardown(self) -> None:
        self.kill()
        try:
            self.pidfile.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- RSS 采样


class RssSampler(threading.Thread):
    def __init__(self, drill: "Drill") -> None:
        super().__init__(daemon=True)
        self.drill = drill
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.samples = 0
        self.max_current_rss_kb = 0
        self.max_peak_rss_kb = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                status, _headers, body = self.drill.http_call("GET", "/health", timeout=3)
                if status == 200:
                    data = json.loads(body)
                    with self.lock:
                        self.samples += 1
                        self.max_current_rss_kb = max(
                            self.max_current_rss_kb, int(data.get("rss_kb") or 0)
                        )
                        self.max_peak_rss_kb = max(
                            self.max_peak_rss_kb, int(data.get("peak_rss_kb") or 0)
                        )
            except Exception:  # noqa: BLE001 服务停机窗口属正常
                pass
            self.stop_event.wait(0.25)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=5)

    def stats(self) -> dict[str, int]:
        with self.lock:
            return {
                "samples": self.samples,
                "max_current_rss_kb": self.max_current_rss_kb,
                "max_peak_rss_kb": self.max_peak_rss_kb,
            }


# --------------------------------------------------------------------------- 演练主程序


class Drill:
    def __init__(self, args: argparse.Namespace, backend: Any, base_url: str) -> None:
        self.args = args
        self.backend = backend
        self.base_url = base_url.rstrip("/")
        self.size = args.report_mib * 1024 * 1024
        self.la = args.line_a
        self.lb = args.line_b
        self.target_part = f"{self.la}-{args.corrupt_index:03d}"
        self.crash_part = f"{self.la}-{args.a_count + 1:03d}"
        self.expected_sha: dict[tuple[str, str], str] = {}
        self.checks: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.phase_timings: dict[str, float] = {}
        self.boot_peaks: list[int] = []
        self.corruption: dict[str, Any] = {}
        self.partial_evidence: dict[str, Any] | None = None
        self.target_blob = ""
        self.target_orig_sha = ""
        self.retest_sha = ""
        self.sampler: RssSampler | None = None
        self.t_start = time.time()
        self.result: dict[str, Any] = {
            "drill": "ndt-archive-drill",
            "started_at": now_iso(),
            "backend": backend.name,
            "base_url": self.base_url,
            "config": {
                "report_mib": args.report_mib,
                "line_a": self.la,
                "line_b": self.lb,
                "a_count": args.a_count,
                "b_count": args.b_count,
                "corrupt_part": self.target_part,
                "crash_part": self.crash_part,
                "rss_limit_mib": args.rss_limit_mib,
            },
            "checks": self.checks,
            "events": self.events,
        }

    # -- 输出与断言 ---------------------------------------------------------

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        self.events.append({"t": now_iso(), "msg": msg})

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        record = {"name": name, "ok": bool(ok), "detail": detail[:1200]}
        self.checks.append(record)
        print(f"  {CHECK_OK if ok else CHECK_FAIL}  {name}" + (f" — {detail}" if detail and not ok else ""),
              flush=True)
        if not ok and detail and len(detail) <= 300:
            print(f"        详情: {detail}", flush=True)
        return bool(ok)

    def phase(self, name: str) -> None:
        self.log(f"===== 阶段：{name} =====")

    def phase_done(self, name: str, t0: float) -> None:
        self.phase_timings[name] = round(time.time() - t0, 2)

    # -- HTTP ---------------------------------------------------------------

    def http_call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 240,
    ) -> tuple[int, dict[str, str], bytes]:
        url = self.base_url + path
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read()

    def api_json(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        status, _hdr, raw = self.http_call(method, path, body=body, headers=headers)
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return status, {"_raw": raw.decode("utf-8", errors="replace")[:1000]}

    def wait_health(self, timeout: float = 150) -> dict[str, Any]:
        deadline = time.time() + timeout
        last_err = ""
        while time.time() < deadline:
            try:
                status, _h, raw = self.http_call("GET", "/health", timeout=5)
                if status == 200:
                    return json.loads(raw)
                last_err = f"status={status}"
            except Exception as exc:  # noqa: BLE001
                last_err = repr(exc)
            # 新拉起的进程若已早退（如端口冲突），立即带着日志失败，
            # 避免误打到同端口上的旧服务
            check_alive = getattr(self.backend, "check_alive", None)
            if callable(check_alive):
                check_alive()
            time.sleep(0.5)
        raise DrillError(f"服务在 {timeout}s 内未就绪: {last_err}\n{self.backend.logs_tail()}")

    def health(self) -> dict[str, Any]:
        status, _h, raw = self.http_call("GET", "/health", timeout=10)
        if status != 200:
            raise DrillError(f"health 失败 status={status}")
        return json.loads(raw)

    # -- 业务动作 -----------------------------------------------------------

    def submit_raw(self, line: str, part: str, payload: bytes) -> tuple[int, dict[str, Any]]:
        status, _h, raw = self.http_call(
            "POST",
            f"/api/v1/lines/{line}/parts/{part}/reports",
            body=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        try:
            return status, json.loads(raw)
        except Exception:  # noqa: BLE001
            return status, {"_raw": raw.decode("utf-8", errors="replace")[:500]}

    def submit_multipart(self, line: str, part: str, payload: bytes) -> tuple[int, dict[str, Any]]:
        body, ctype = build_multipart("file", f"{line}-{part}.bin", payload)
        status, _h, raw = self.http_call(
            "POST",
            f"/api/v1/lines/{line}/parts/{part}/reports",
            body=body,
            headers={"Content-Type": ctype},
        )
        try:
            return status, json.loads(raw)
        except Exception:  # noqa: BLE001
            return status, {"_raw": raw.decode("utf-8", errors="replace")[:500]}

    def download(self, line: str, part: str) -> tuple[int, dict[str, str], bytes]:
        return self.http_call(
            "GET", f"/api/v1/lines/{line}/parts/{part}/download", timeout=300
        )

    def review(self, line: str, part: str, action: str,
               seq: int | None = None, note: str | None = None) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"action": action}
        if seq is not None:
            payload["seq"] = seq
        if note is not None:
            payload["note"] = note
        return self.api_json("POST", f"/api/v1/lines/{line}/parts/{part}/review", payload)

    def open_half_upload(
        self, line: str, part: str, payload: bytes, send_bytes: int
    ) -> http.client.HTTPConnection:
        u = urllib.parse.urlparse(self.base_url)
        conn = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port or 80, timeout=30)
        path = f"/api/v1/lines/{line}/parts/{part}/reports"
        conn.putrequest("POST", path, skip_accept_encoding=True)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(len(payload)))
        conn.endheaders()
        sent = 0
        while sent < send_bytes:
            chunk = min(self.args.slow_chunk, send_bytes - sent)
            conn.send(payload[sent:sent + chunk])
            sent += chunk
            time.sleep(self.args.slow_delay)
        time.sleep(0.5)  # 给服务端留出把已收块写入暂存文件的时间
        return conn

    def wait_partial_tmp(self, min_size: int, timeout: float = 20) -> dict[str, Any] | None:
        deadline = time.time() + timeout
        best: dict[str, Any] | None = None
        while time.time() < deadline:
            try:
                info = self.backend.tool(["tmp-list"])
                files = info.get("tmp_files", [])
                if files:
                    best = max(files, key=lambda f: int(f["size"]))
                    if int(best["size"]) >= min_size:
                        return best
            except Exception as exc:  # noqa: BLE001
                self.log(f"  轮询暂存目录失败（可忽略）: {exc}")
            time.sleep(0.25)
        return best

    def wait_backend_stopped(self, timeout: float = 25) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.http_call("GET", "/health", timeout=2)
            except Exception:  # noqa: BLE001
                return
            time.sleep(0.3)
        # 健康检查仍通说明没停掉
        raise DrillError("强停后服务仍可访问")

    # -- 主流程 -------------------------------------------------------------

    def run(self) -> int:
        fatal: str | None = None
        self.sampler = RssSampler(self)
        self.sampler.start()
        try:
            self._run_phases()
        except Exception as exc:  # noqa: BLE001
            import traceback
            fatal = f"{type(exc).__name__}: {exc}"
            self.log(f"演练致命错误: {fatal}")
            print(traceback.format_exc(), flush=True)
            self.check("演练流程未发生致命异常", False, fatal)
            try:
                self.log("服务端日志尾部:\n" + self.backend.logs_tail())
            except Exception:  # noqa: BLE001
                pass
        finally:
            if self.sampler is not None:
                self.sampler.stop()
            rss_stats = self.sampler.stats() if self.sampler else {}
            try:
                h = self.health()
                rss_stats["final_health"] = {
                    "rss_kb": h.get("rss_kb"),
                    "peak_rss_kb": h.get("peak_rss_kb"),
                    "wal_last_seq": h.get("wal_last_seq"),
                }
                if h.get("peak_rss_kb"):
                    self.boot_peaks.append(int(h["peak_rss_kb"]))
            except Exception:  # noqa: BLE001
                pass
            limit_kb = self.args.rss_limit_mib * 1024
            max_peak = max([rss_stats.get("max_peak_rss_kb", 0), *self.boot_peaks])
            rss_stats["limit_kb"] = limit_kb
            rss_stats["max_peak_rss_kb_overall"] = max_peak
            rss_stats["within_limit_128mib"] = max_peak <= limit_kb
            self.result["rss"] = rss_stats
            self.check(
                f"服务进程全程峰值 RSS <= {self.args.rss_limit_mib} MiB",
                max_peak > 0 and max_peak <= limit_kb,
                f"实测 VmHWM 峰值 {max_peak} KiB = {max_peak / 1024:.1f} MiB，上限 {limit_kb} KiB",
            )
            self.result["finished_at"] = now_iso()
            self.result["duration_s"] = round(time.time() - self.t_start, 1)
            failed = [c for c in self.checks if not c["ok"]]
            self.result["summary"] = {
                "total": len(self.checks),
                "passed": len(self.checks) - len(failed),
                "failed": len(failed),
                "fatal": fatal,
            }
            result_path = Path(self.args.result_file)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(self.result, ensure_ascii=False, indent=2), encoding="utf-8")
            print("\n" + "=" * 78, flush=True)
            print(f"演练检查：{self.result['summary']['passed']}/{self.result['summary']['total']} 通过", flush=True)
            print(f"RSS 峰值：{max_peak / 1024:.1f} MiB（限 {self.args.rss_limit_mib} MiB）", flush=True)
            print(f"须补测清单（核验后）：{self.result.get('retest_list_after_verify')}", flush=True)
            print(f"结果 JSON：{result_path}", flush=True)
            print("=" * 78, flush=True)
            if self.args.teardown:
                self.log("按 --teardown 销毁后端环境")
                self.backend.teardown()
            else:
                self.log(f"后端保持运行，可在浏览器打开 {self.base_url}/docs 继续操作")
            return 1 if failed or fatal else 0

    def _run_phases(self) -> None:
        # 阶段 0：启动
        t0 = time.time()
        self.phase("0 启动 Docker Compose / 本地服务（全新卷）")
        self.backend.reset()
        health = self.wait_health()
        self.boot_peaks.append(int(health.get("peak_rss_kb") or 0))
        self.check("GET /health 返回 200 且 status=ok", health.get("status") == "ok", json.dumps(health, ensure_ascii=False)[:300])
        st, _h, body = self.http_call("GET", "/docs")
        self.check("/docs Swagger 页面可访问", st == 200 and b"swagger" in body.lower(), f"status={st}")
        st, _h, body = self.http_call("GET", "/openapi.json")
        spec = json.loads(body)
        required_paths = [
            "/api/v1/lines/{line}/parts/{part}/reports",
            "/api/v1/lines/{line}/parts/{part}/download",
            "/api/v1/lines/{line}/review-gate",
            "/api/v1/lines/{line}/parts/{part}/review",
            "/api/v1/lines/{line}/verify",
            "/api/v1/lines/{line}/retest-list",
            "/api/v1/retest-list",
        ]
        missing = [p for p in required_paths if p not in spec.get("paths", {})]
        self.check("OpenAPI 覆盖提交/下载/核验/补测全部路径", not missing, f"missing={missing}")
        submit_op = spec["paths"][required_paths[0]]["post"]
        ct_types = set(submit_op.get("requestBody", {}).get("content", {}).keys())
        self.check("提交接口同时支持 multipart(/docs 上传) 与 octet-stream",
                   {"multipart/form-data", "application/octet-stream"} <= ct_types, str(sorted(ct_types)))
        self.phase_done("0_start", t0)

        # 阶段 1：两线交错签收 64 + 1
        t0 = time.time()
        self.phase(f"1 两线交错签收：{self.la}×{self.args.a_count}（每份 {self.args.report_mib} MiB）、{self.lb}×{self.args.b_count}")
        for i in range(1, self.args.a_count + 1):
            apart = f"{self.la}-{i:03d}"
            payload = make_payload(self.la, apart, "v1", self.size)
            sha = hashlib.sha256(payload).hexdigest()
            st, data = self.submit_raw(self.la, apart, payload)
            ok = st == 200 and data.get("accepted") is True and data.get("sha256") == sha and data.get("size") == self.size
            self.check(f"签收 {self.la}/{apart}（4 MiB，WAL 落盘）", ok,
                       f"status={st} resp={json.dumps(data, ensure_ascii=False)[:220]}")
            self.expected_sha[(self.la, apart)] = sha

            if i == 1 and self.args.b_count >= 1:
                # 甲线第 1 件之后交错插入乙线唯一一件，WAL 顺序：A-001, B-001, A-002...
                bpart = f"{self.lb}-001"
                bpayload = make_payload(self.lb, bpart, "v1", self.size)
                bsha = hashlib.sha256(bpayload).hexdigest()
                st, data = self.submit_raw(self.lb, bpart, bpayload)
                ok = st == 200 and data.get("accepted") is True and data.get("sha256") == bsha
                self.check(f"交错签收 {self.lb}/{bpart}", ok,
                           f"status={st} resp={json.dumps(data, ensure_ascii=False)[:220]}")
                self.expected_sha[(self.lb, bpart)] = bsha

            if apart == self.target_part:
                st, meta = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{self.target_part}")
                self.target_blob = meta.get("blob_relpath", "")
                self.target_orig_sha = meta.get("sha256", "")
                self.target_seq = meta.get("seq")
                self.check(f"定位中段目标件 {self.target_part} 的卷内路径",
                           st == 200 and bool(self.target_blob) and self.target_orig_sha == sha,
                           json.dumps(meta, ensure_ascii=False)[:300])

        st, data = self.api_json("GET", "/api/v1/lines")
        lines = {ln["line"]: ln for ln in data.get("lines", [])}
        self.check(f"台账：{self.la} 签收 {self.args.a_count} 件",
                   lines.get(self.la, {}).get("part_count") == self.args.a_count,
                   f"line={lines.get(self.la)}")
        self.check(f"台账：{self.lb} 签收 {self.args.b_count} 件",
                   lines.get(self.lb, {}).get("part_count") == self.args.b_count,
                   f"line={lines.get(self.lb)}")
        self.phase_done("1_sign_interleaved", t0)

        # 阶段 2：A-065 写到一半强停
        t0 = time.time()
        self.phase(f"2 甲线再交 {self.crash_part}，发送一半时 SIGKILL 强停服务")
        crash_payload = make_payload(self.la, self.crash_part, "v1-crash", self.size)
        half = self.size // 2
        conn = self.open_half_upload(self.la, self.crash_part, crash_payload, half)
        self.partial_evidence = self.wait_partial_tmp(min_size=1 << 20, timeout=20)
        self.check("强停前卷上 tmp 暂存已有半截正文（>1 MiB 且 < 4 MiB）",
                   self.partial_evidence is not None
                   and (1 << 20) <= int(self.partial_evidence["size"]) < self.size,
                   json.dumps(self.partial_evidence, ensure_ascii=False))
        self.backend.kill()
        self.wait_backend_stopped()
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        self.check("服务已被强停（健康检查不可达）", True)
        # 停机状态下再看一眼残件（docker 走一次性 run 容器挂同一卷；local 直接读）
        try:
            leftover = self.backend.tool(["tmp-list"])
            self.events.append({"t": now_iso(), "phase": "crash", "leftover_tmp": leftover})
        except Exception as exc:  # noqa: BLE001
            self.log(f"停机后查看 tmp 失败（不影响主流程）: {exc}")
        self.phase_done("2_crash_half_upload", t0)

        # 阶段 3：损坏甲线中段已签收报告正文
        t0 = time.time()
        self.phase(f"3 停机后损坏原卷上 {self.target_part} 中段正文（翻转 4096 字节）")
        self.corruption = self.backend.tool(
            ["corrupt", "--path", self.target_blob, "--offset", "-1", "--length", "4096"]
        )
        self.result["corruption"] = self.corruption
        self.check("损坏操作改变了目标正文 sha256",
                   self.corruption.get("sha256_after") != self.target_orig_sha,
                   json.dumps(self.corruption, ensure_ascii=False))
        self.phase_done("3_corrupt_blob", t0)

        # 阶段 4：原卷重启 + 恢复核验
        t0 = time.time()
        self.phase("4 用原卷重启服务，校验 WAL 恢复与未提交件不入账")
        self.backend.start()
        health = self.wait_health()
        self.boot_peaks.append(int(health.get("peak_rss_kb") or 0))
        self.check("重启后 /health 正常", health.get("status") == "ok", json.dumps(health, ensure_ascii=False)[:300])
        self.check(f"WAL 重放后最后序号=65（{self.args.a_count}+{self.args.b_count} 条签收）",
                   health.get("wal_last_seq") == self.args.a_count + self.args.b_count,
                   f"wal_last_seq={health.get('wal_last_seq')}")

        st, data = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{self.crash_part}")
        code = data.get("error", {}).get("code")
        self.check(f"写到一半的 {self.crash_part} 未入账（404 REPORT_NOT_FOUND）",
                   st == 404 and code == "REPORT_NOT_FOUND", f"status={st} body={json.dumps(data, ensure_ascii=False)[:200]}")

        st, data = self.api_json("GET", "/api/v1/lines")
        lines = {ln["line"]: ln for ln in data.get("lines", [])}
        self.check(f"重启后台账仍为 {self.la}×{self.args.a_count} / {self.lb}×{self.args.b_count}",
                   lines.get(self.la, {}).get("part_count") == self.args.a_count
                   and lines.get(self.lb, {}).get("part_count") == self.args.b_count,
                   json.dumps({k: v.get("part_count") for k, v in lines.items()}, ensure_ascii=False))

        tmp_info = self.backend.tool(["tmp-list"])
        self.check("启动恢复已清空 tmp 半截残件", tmp_info.get("tmp_files") == [],
                    json.dumps(tmp_info, ensure_ascii=False)[:300])
        self.phase_done("4_restart_recovery", t0)

        # 阶段 5：甲线核验暂停，乙线独立取旧件/签新件
        t0 = time.time()
        self.phase("5 暂停甲线核验；乙线仍取旧件 B-001、签收新件 B-002（multipart）")
        st, data = self.api_json("POST", f"/api/v1/lines/{self.la}/review-gate",
                                 {"mode": "paused", "reason": "演练：重启后甲线核验暂停，观察乙线不受影响"})
        self.check("甲线核验开关置为 paused", st == 200 and data.get("gate") == "paused",
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:200]}")

        st, data = self.api_json("POST", f"/api/v1/lines/{self.la}/parts/{self.la}-001/review",
                                 {"action": "pending"})
        self.check("暂停期间甲线复核登记被拒绝（409 REVIEW_PAUSED）",
                   st == 409 and data.get("error", {}).get("code") == "REVIEW_PAUSED",
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:200]}")

        st, _h, raw = self.download(self.lb, "B-001")
        sha = hashlib.sha256(raw).hexdigest()
        self.check("乙线旧件 B-001 可下载且正文与签收时一致",
                   st == 200 and len(raw) == self.size and sha == self.expected_sha[(self.lb, "B-001")],
                   f"status={st} len={len(raw)} sha={sha[:16]}")

        b2 = make_payload(self.lb, "B-002", "v1-multipart", self.size)
        b2_sha = hashlib.sha256(b2).hexdigest()
        st, data = self.submit_multipart(self.lb, "B-002", b2)
        self.check("乙线签收新件 B-002（/docs 同款 multipart 上传）",
                   st == 200 and data.get("accepted") is True and data.get("sha256") == b2_sha,
                   f"status={st} resp={json.dumps(data, ensure_ascii=False)[:220]}")
        self.expected_sha[(self.lb, "B-002")] = b2_sha

        st, _h, raw = self.download(self.lb, "B-002")
        self.check("乙线新件 B-002 按原号取回且一致",
                   st == 200 and hashlib.sha256(raw).hexdigest() == b2_sha,
                   f"status={st} len={len(raw)}")

        st, data = self.api_json("POST", f"/api/v1/lines/{self.lb}/verify")
        self.check("乙线全量核验通过（2 件均完好）",
                   st == 200 and data.get("checked") == 2 and data.get("corrupt_count") == 0,
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:300]}")

        st, _h, raw = self.download(self.la, f"{self.la}-001")
        self.check("暂停核验不影响甲线数据面：A-001 仍可下载且一致",
                   st == 200 and hashlib.sha256(raw).hexdigest() == self.expected_sha[(self.la, f"{self.la}-001")],
                   f"status={st}")
        self.phase_done("5_b_line_isolation", t0)

        # 阶段 6：甲线单件待核/核准 + 全量核验 + 补测清单
        t0 = time.time()
        self.phase("6 恢复甲线核验：20 件报待核、19 件核准 + 损坏件 A-032 核准被拒且保留原结论，随后全量核验")
        st, data = self.api_json("POST", f"/api/v1/lines/{self.la}/review-gate", {"mode": "active"})
        self.check("甲线核验恢复 active", st == 200 and data.get("gate") == "active", f"status={st}")

        pending_parts = [f"{self.la}-{i:03d}" for i in range(1, 21)]
        approve_parts = [f"{self.la}-{i:03d}" for i in range(21, 41)]  # A-021..A-040，含 A-032
        review_fail = []
        for p in pending_parts:
            st, data = self.api_json("POST", f"/api/v1/lines/{self.la}/parts/{p}/review",
                                     {"action": "pending", "note": "演练报待核"})
            if not (st == 200 and data.get("review_state") == "pending"):
                review_fail.append((p, st))
        self.check("甲线 20 件逐件报待核成功", not review_fail, f"failures={review_fail[:5]}")
        # 先给 A-032 报待核，制造“原结论”：随后核准被拒时该结论必须保留
        st, data = self.api_json(
            "POST", f"/api/v1/lines/{self.la}/parts/{self.target_part}/review",
            {"action": "pending", "note": "损坏件先报待核，用于验证拒核准后原结论保留"},
        )
        self.check(f"损坏件 {self.target_part} 报待核成功（pending 不校验正文）",
                   st == 200 and data.get("review_state") == "pending",
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:200]}")
        approve_fail = []
        for p in approve_parts:
            st, data = self.api_json("POST", f"/api/v1/lines/{self.la}/parts/{p}/review",
                                     {"action": "approve", "note": "演练单件核准交付"})
            if not (st == 200 and data.get("review_state") == "approve"):
                approve_fail.append((p, st, data.get("error", {}).get("code")))
        # A-032 正文已在阶段 3 损坏：核准必须 409 REPORT_CORRUPT，其余 19 件成功
        bad_entry = [x for x in approve_fail if x[0] == self.target_part]
        self.check(
            f"损坏件 {self.target_part} 核准被拒：409 REPORT_CORRUPT（正文与签收时不符）",
            len(bad_entry) == 1 and bad_entry[0][1] == 409 and bad_entry[0][2] == "REPORT_CORRUPT",
            f"approve_fail={approve_fail[:5]}",
        )
        other_fail = [x for x in approve_fail if x[0] != self.target_part]
        self.check("其余 19 件逐件核准成功", not other_fail, f"failures={other_fail[:5]}")

        st, meta = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{self.target_part}")
        self.check(f"拒核准后 {self.target_part} 原结论保留（仍 pending，未被改写/核准）",
                   st == 200 and meta.get("review_state") == "pending",
                   json.dumps(meta, ensure_ascii=False)[:300])

        st, detail = self.api_json("GET", f"/api/v1/lines/{self.la}")
        rc = detail.get("review_counts", {})
        # 20 件 pending（A-001..A-020）+ A-032 的 pending = 21；核准 19（A-021..A-040 去掉 A-032）
        self.check("甲线复核计数 待核21/核准19/未复核24",
                   rc.get("pending") == 21 and rc.get("approve") == 19 and rc.get("unreviewed") == 24,
                   json.dumps(rc, ensure_ascii=False))

        st, run = self.api_json("POST", f"/api/v1/lines/{self.la}/verify")
        bad = [r for r in run.get("results", []) if not r["ok"]]
        self.check(f"甲线全量核验覆盖 {self.args.a_count} 件", run.get("checked") == self.args.a_count,
                   f"checked={run.get('checked')}")
        self.check("核验发现恰有 1 件正文损坏，件号为中段目标 " + self.target_part,
                   len(bad) == 1 and bad[0]["part"] == self.target_part
                   and bad[0]["expected_sha256"] == self.target_orig_sha,
                   json.dumps(bad, ensure_ascii=False)[:500])

        st, data = self.api_json("GET", f"/api/v1/lines/{self.la}/retest-list")
        self.result["retest_list_after_verify"] = data.get("parts")
        self.check(f"甲线须补测清单 == [{self.target_part}]", data.get("parts") == [self.target_part],
                   json.dumps(data, ensure_ascii=False)[:400])
        st, data = self.api_json("GET", "/api/v1/retest-list")
        global_parts = [(i["line"], i["part"]) for i in data.get("items", [])]
        self.check("全局须补测清单仅含 (A, A-032)", global_parts == [(self.la, self.target_part)],
                   json.dumps(global_parts, ensure_ascii=False))

        st, _h, raw = self.download(self.la, self.target_part)
        try:
            err = json.loads(raw)
            err_code = err.get("error", {}).get("code")
        except Exception:  # noqa: BLE001
            err_code = None
        self.check(f"坏件 {self.target_part} 下载被拒绝：409 REPORT_CORRUPT",
                   st == 409 and err_code == "REPORT_CORRUPT", f"status={st} code={err_code}")

        mismatches: list[tuple[str, int, str]] = []
        downloaded = 0
        for i in range(1, self.args.a_count + 1):
            p = f"{self.la}-{i:03d}"
            if p == self.target_part:
                continue
            st, headers, raw = self.download(self.la, p)
            sha = hashlib.sha256(raw).hexdigest()
            downloaded += 1
            if st != 200 or len(raw) != self.size or sha != self.expected_sha[(self.la, p)]:
                mismatches.append((p, st, sha[:16]))
            if p == f"{self.la}-001":
                xsha = headers.get("X-Report-Sha256") or headers.get("x-report-sha256")
                self.check("下载响应头 X-Report-Sha256 与签收记录一致", xsha == self.expected_sha[(self.la, p)],
                           f"header={xsha}")
        self.check(f"其余 {self.args.a_count - 1} 件甲线报告全部按原号取回且正文与签收时一致",
                   not mismatches and downloaded == self.args.a_count - 1,
                   f"downloaded={downloaded} mismatches={mismatches[:5]}")
        self.phase_done("6_review_verify_retest_list", t0)

        # 阶段 7：原件号补测签收 → 退出清单 → 新报告可取
        t0 = time.time()
        self.phase(f"7 以原件号 {self.target_part} 签收补测报告（新 4 MiB 正文）")
        retest_payload = make_payload(self.la, self.target_part, "retest-v2", self.size)
        self.retest_sha = hashlib.sha256(retest_payload).hexdigest()
        st, data = self.submit_raw(self.la, self.target_part, retest_payload)
        new_seq = data.get("seq")
        self.check("补测报告按原件号签收成功（产生新版本 seq 前进）",
                   st == 200 and data.get("accepted") is True and data.get("sha256") == self.retest_sha
                   and isinstance(new_seq, int) and new_seq > getattr(self, "target_seq", 0),
                   f"status={st} resp={json.dumps(data, ensure_ascii=False)[:220]}")

        st, data = self.api_json("GET", f"/api/v1/lines/{self.la}/retest-list")
        self.check("补测签收后甲线补测清单清空（该件退出）", data.get("count") == 0 and data.get("parts") == [],
                   json.dumps(data, ensure_ascii=False)[:300])
        st, data = self.api_json("GET", "/api/v1/retest-list")
        self.check("全局补测清单清空", data.get("count") == 0, json.dumps(data, ensure_ascii=False)[:300])

        st, _h, raw = self.download(self.la, self.target_part)
        sha = hashlib.sha256(raw).hexdigest()
        self.check(f"按原号 {self.target_part} 下载到的是补测新报告",
                   st == 200 and len(raw) == self.size and sha == self.retest_sha and sha != self.target_orig_sha,
                   f"status={st} sha={sha[:16]}")

        st, versions = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{self.target_part}/versions")
        self.check("件号保留全部版本（原件 + 补测件，共 2 个签收版本）",
                   st == 200 and len(versions.get("versions", [])) == 2
                   and versions.get("current_seq") == new_seq,
                   json.dumps(versions, ensure_ascii=False)[:400])

        # ---- 复核结论按版隔离 ----
        v_old, v_new = versions["versions"]
        old_seq, new_seq_val = v_old["seq"], v_new["seq"]
        self.check("换版后新版不带旧版核准结论（补测新版 review_state 为空）",
                   v_new.get("review_state") is None, json.dumps(v_new, ensure_ascii=False)[:300])
        self.check("旧版结论保留在旧版上（A-032 原件仍为阶段 6 登记的 pending）",
                   v_old.get("review_state") == "pending", json.dumps(v_old, ensure_ascii=False)[:300])

        # 产线台账只显示当前版结论：当前新版无结论 -> 该件不计入 pending/approve
        st, detail = self.api_json("GET", f"/api/v1/lines/{self.la}")
        target_row = next((p for p in detail.get("parts", []) if p.get("part") == self.target_part), None)
        self.check("产线台账只显示当前版结论（A-032 当前补测版为未复核）",
                   target_row is not None and target_row.get("review_state") is None
                   and target_row.get("seq") == new_seq_val,
                   json.dumps(target_row, ensure_ascii=False)[:300])

        # 复核员凭下载响应里的签收序号登记新版
        st, headers, _raw = self.download(self.la, self.target_part)
        dl_seq = int(headers.get("X-Report-Seq") or headers.get("x-report-seq") or 0)
        self.check("下载响应头 X-Report-Seq 即补测新版签收序号", dl_seq == new_seq_val,
                   f"header={dl_seq} want={new_seq_val}")
        st, data = self.api_json(
            "POST", f"/api/v1/lines/{self.la}/parts/{self.target_part}/review",
            {"action": "approve", "seq": dl_seq, "note": "复核员凭下载签收序号核准补测新版"},
        )
        self.check("带签收序号核准补测新版成功",
                   st == 200 and data.get("review_state") == "approve"
                   and data.get("target_seq") == new_seq_val,
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:220]}")

        # 换版后仍可给原版登记（原版正文损坏：approve 必须被拒，pending 可登记）
        st, data = self.api_json(
            "POST", f"/api/v1/lines/{self.la}/parts/{self.target_part}/review",
            {"action": "approve", "seq": old_seq, "note": "尝试核准损坏的原版"},
        )
        self.check("换版后给损坏原版登记核准被拒 409 REPORT_CORRUPT",
                   st == 409 and data.get("error", {}).get("code") == "REPORT_CORRUPT",
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:220]}")
        st, data = self.api_json(
            "POST", f"/api/v1/lines/{self.la}/parts/{self.target_part}/review",
            {"action": "pending", "seq": old_seq, "note": "原版保留待核"},
        )
        self.check("换版后仍可给原版登记 pending（按版隔离，不影响新版核准）",
                   st == 200 and data.get("target_seq") == old_seq,
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:220]}")

        st, versions = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{self.target_part}/versions")
        v_old, v_new = versions["versions"]
        self.check("版本列表逐版结论：原版 pending / 补测新版 approve，互不串改",
                   v_old.get("review_state") == "pending" and v_new.get("review_state") == "approve",
                   json.dumps(versions, ensure_ascii=False)[:400])

        # 未知序号必须 404
        st, data = self.api_json(
            "POST", f"/api/v1/lines/{self.la}/parts/{self.target_part}/review",
            {"action": "pending", "seq": 99_999_999},
        )
        self.check("复核请求带不存在的签收序号 -> 404 REPORT_VERSION_NOT_FOUND",
                   st == 404 and data.get("error", {}).get("code") == "REPORT_VERSION_NOT_FOUND",
                   f"status={st} body={json.dumps(data, ensure_ascii=False)[:200]}")
        self.phase_done("7_retest_sign", t0)

        # 阶段 8：再次重启，验证持久化
        t0 = time.time()
        self.phase("8 再次强停并用原卷重启，验证补测结果与清单状态持久化")
        self.backend.kill()
        self.wait_backend_stopped()
        self.backend.start()
        health = self.wait_health()
        self.boot_peaks.append(int(health.get("peak_rss_kb") or 0))
        self.check("第二次重启后 /health 正常", health.get("status") == "ok")

        st, _h, raw = self.download(self.la, self.target_part)
        sha = hashlib.sha256(raw).hexdigest()
        self.check(f"重启后按原号 {self.target_part} 仍取到补测新报告",
                   st == 200 and sha == self.retest_sha, f"status={st} sha={sha[:16]}")

        st, data = self.api_json("GET", f"/api/v1/lines/{self.la}/retest-list")
        self.check("重启后补测清单仍为空", data.get("count") == 0, json.dumps(data, ensure_ascii=False)[:200])

        st, run = self.api_json("POST", f"/api/v1/lines/{self.la}/verify")
        self.check("重启后甲线全量核验全部完好（含补测件新正文）",
                   st == 200 and run.get("checked") == self.args.a_count and run.get("corrupt_count") == 0,
                   json.dumps({k: run.get(k) for k in ("checked", "corrupt_count", "retest_parts")}, ensure_ascii=False))

        st, data = self.api_json("GET", "/api/v1/lines")
        lines = {ln["line"]: ln for ln in data.get("lines", [])}
        self.check("重启后台账件数不变：甲 64 / 乙 2",
                   lines.get(self.la, {}).get("part_count") == self.args.a_count
                   and lines.get(self.lb, {}).get("part_count") == self.args.b_count + 1,
                   json.dumps({k: v.get("part_count") for k, v in lines.items()}, ensure_ascii=False))
        for ln, p, want in [(self.la, f"{self.la}-001", self.expected_sha[(self.la, f"{self.la}-001")]),
                            (self.lb, "B-001", self.expected_sha[(self.lb, "B-001")]),
                            (self.lb, "B-002", self.expected_sha[(self.lb, "B-002")])]:
            st, _h, raw = self.download(ln, p)
            self.check(f"重启后抽查 {ln}/{p} 正文一致",
                       st == 200 and hashlib.sha256(raw).hexdigest() == want, f"status={st}")
        self.phase_done("8_final_restart", t0)

        # 阶段 9：旧卷兼容——无 target_seq 的旧式 review 记录，重启后归到登记时生效版本
        t0 = time.time()
        self.phase("9 旧卷兼容：注入无签收序号的旧式复核记录，原卷重启后逐版查结论")
        legacy_part = f"{self.la}-LEG"
        legacy_v1 = make_payload(self.la, legacy_part, "legacy-v1", self.size)
        legacy_v1_sha = hashlib.sha256(legacy_v1).hexdigest()
        st, data = self.submit_raw(self.la, legacy_part, legacy_v1)
        legacy_seq_v1 = data.get("seq")
        self.check("旧卷件 v1 签收", st == 200 and data.get("sha256") == legacy_v1_sha,
                   f"status={st}")
        # 停机，由卷工具直接往 WAL 追加一条旧版本服务格式的 review（无 target_seq）
        self.backend.kill()
        self.wait_backend_stopped()
        inj = self.backend.tool(
            ["legacy-review", "--line", self.la, "--part", legacy_part,
             "--action", "approve", "--note", "old-client record without seq"]
        )
        self.check("卷工具注入旧式 review 记录（无 target_seq、crc 合法）",
                   inj.get("appended") is True and inj.get("has_target_seq") is False
                   and isinstance(inj.get("seq"), int),
                   json.dumps(inj, ensure_ascii=False)[:300])
        self.backend.start()
        health = self.wait_health()
        self.boot_peaks.append(int(health.get("peak_rss_kb") or 0))
        st, meta = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{legacy_part}")
        self.check("重启后旧式结论归到登记时生效版本（v1=approve）",
                   st == 200 and meta.get("seq") == legacy_seq_v1
                   and meta.get("review_state") == "approve",
                   json.dumps(meta, ensure_ascii=False)[:300])
        # 再交补测 v2：旧结论必须留在 v1，当前 v2 无结论
        legacy_v2 = make_payload(self.la, legacy_part, "legacy-v2", self.size)
        legacy_v2_sha = hashlib.sha256(legacy_v2).hexdigest()
        st, data = self.submit_raw(self.la, legacy_part, legacy_v2)
        legacy_seq_v2 = data.get("seq")
        self.check("旧卷件 v2 补测签收（当前版前进）",
                   st == 200 and data.get("sha256") == legacy_v2_sha
                   and legacy_seq_v2 > legacy_seq_v1, f"status={st}")
        st, versions = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{legacy_part}/versions")
        lv = {v["seq"]: v for v in versions.get("versions", [])}
        self.check("版本列表逐版：v1 保留旧式 approve / v2 无结论",
                   lv.get(legacy_seq_v1, {}).get("review_state") == "approve"
                   and lv.get(legacy_seq_v2, {}).get("review_state") is None,
                   json.dumps(versions, ensure_ascii=False)[:400])
        # 再来一次重启，逐版结论仍可查（WAL 重放幂等）
        self.backend.kill()
        self.wait_backend_stopped()
        self.backend.start()
        self.wait_health()
        st, versions = self.api_json("GET", f"/api/v1/lines/{self.la}/parts/{legacy_part}/versions")
        lv = {v["seq"]: v for v in versions.get("versions", [])}
        self.check("再次原卷重启后逐版结论仍可查（v1 approve / v2 空）",
                   lv.get(legacy_seq_v1, {}).get("review_state") == "approve"
                   and lv.get(legacy_seq_v2, {}).get("review_state") is None,
                   json.dumps(versions, ensure_ascii=False)[:400])
        self.phase_done("9_legacy_wal_compat", t0)

        # 阶段 10：两份 64 MiB 报告并发核准期间，其他件仍可签收；峰值 RSS <= 128 MiB
        t0 = time.time()
        self.phase("10 两份 64 MiB 大报告并发核准，并发交错签收其他件，核对 RSS")
        big_size = 64 * 1024 * 1024
        big_parts = [f"{self.la}-BIG1", f"{self.la}-BIG2"]
        big_seqs: dict[str, int] = {}
        for bp in big_parts:
            payload = make_payload(self.la, bp, "big-64mib", big_size)
            st, data = self.submit_raw(self.la, bp, payload)
            ok = st == 200 and data.get("size") == big_size
            self.check(f"64 MiB 大报告签收 {bp}", ok, f"status={st} size={data.get('size')}")
            big_seqs[bp] = int(data["seq"])
            self.expected_sha[(self.la, bp)] = hashlib.sha256(payload).hexdigest()

        approve_results: dict[str, tuple[int, dict[str, Any]]] = {}

        def approve_big(bp: str) -> None:
            approve_results[bp] = self.review(self.la, bp, "approve",
                                              seq=big_seqs[bp], note="64MiB 并发核准")

        t_approve = [threading.Thread(target=approve_big, args=(bp,)) for bp in big_parts]
        for th in t_approve:
            th.start()
        # 核准进行中（服务端正在分块 sha256 两份 64 MiB），交错签收两件其他报告
        small_ok = True
        small_detail = []
        for i, sp in enumerate(["C-001", "C-002"], start=1):
            payload = make_payload("C", sp, "concurrent-small", self.size)
            st, data = self.submit_raw("C", sp, payload)
            ok = st == 200 and data.get("sha256") == hashlib.sha256(payload).hexdigest()
            small_ok = small_ok and ok
            small_detail.append((sp, st))
            self.expected_sha[("C", sp)] = hashlib.sha256(payload).hexdigest()
        for th in t_approve:
            th.join(timeout=300)
        self.check("两份 64 MiB 核准期间其他件仍能签收（新产线 C 两件）",
                   small_ok, f"detail={small_detail}")
        self.check("两份 64 MiB 报告均核准成功（流式 sha256，未读入整份正文）",
                   all(v[0] == 200 and v[1].get("review_state") == "approve"
                       for v in approve_results.values()),
                   json.dumps({k: [v[0], v[1]] for k, v in approve_results.items()}, ensure_ascii=False)[:400])
        # 新产线台账独立可见
        st, data = self.api_json("GET", "/api/v1/lines")
        lines = {ln["line"] for ln in data.get("lines", [])}
        self.check("并发期间签收的 C 线进入台账", "C" in lines, f"lines={sorted(lines)}")
        h = self.health()
        peak_kb = int(h.get("peak_rss_kb") or 0)
        self.check("并发核准后 /health 自报峰值 RSS 仍 <= 128 MiB",
                   0 < peak_kb <= self.args.rss_limit_mib * 1024,
                   f"peak_rss_kb={peak_kb} ({peak_kb / 1024:.1f} MiB)")
        self.phase_done("10_concurrent_big_review_rss", t0)

        self.result["phase_timings"] = self.phase_timings
        self.result["corruption"] = self.corruption
        self.result["partial_evidence"] = self.partial_evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="探伤归档服务端到端演练")
    parser.add_argument("--backend", choices=["auto", "docker", "local"], default="auto")
    parser.add_argument("--base-url", default=None, help="默认 docker=http://127.0.0.1:8000, local=http://127.0.0.1:18080")
    parser.add_argument("--port", type=int, default=None, help="local 后端监听端口（默认 18080）")
    parser.add_argument("--data-dir", default="/tmp/ndt-drill-data", help="local 后端数据目录（原卷）")
    parser.add_argument("--server-python", default=sys.executable, help="local 后端启动 uvicorn 的 Python")
    parser.add_argument("--server-pythonpath", default=os.environ.get("NDT_SERVER_PYTHONPATH", ""),
                        help="追加给服务进程的 PYTHONPATH（如依赖装在 /tmp/ndt-pylibs）")
    parser.add_argument("--report-mib", type=int, default=4)
    parser.add_argument("--line-a", default="A")
    parser.add_argument("--line-b", default="B")
    parser.add_argument("--a-count", type=int, default=64)
    parser.add_argument("--b-count", type=int, default=1)
    parser.add_argument("--corrupt-index", type=int, default=32, help="损坏甲线第几件（1 基，默认 32=中段）")
    parser.add_argument("--rss-limit-mib", type=int, default=128)
    parser.add_argument("--slow-chunk", type=int, default=262144)
    parser.add_argument("--slow-delay", type=float, default=0.02)
    parser.add_argument("--result-file", default=str(REPO_ROOT / "docs" / "drill-result.json"))
    parser.add_argument("--no-build", action="store_true", help="docker 模式不重新构建镜像")
    parser.add_argument("--teardown", action="store_true", help="结束后销毁环境（docker down -v / 杀本地进程）")
    args = parser.parse_args(argv)

    backend_name = args.backend
    if backend_name == "auto":
        if shutil.which("docker") is not None:
            ver = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
            backend_name = "docker" if ver.returncode == 0 else "local"
        else:
            backend_name = "local"
        print(f"[drill] 自动选择后端: {backend_name}", flush=True)

    if backend_name == "docker":
        base_url = args.base_url or "http://127.0.0.1:8000"
        backend = DockerBackend(args)
    else:
        port = args.port or 18080
        base_url = args.base_url or f"http://127.0.0.1:{port}"
        backend = LocalBackend(args, port)

    drill = Drill(args, backend, base_url)
    try:
        return drill.run()
    except KeyboardInterrupt:
        print("\n[drill] 中断", flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
