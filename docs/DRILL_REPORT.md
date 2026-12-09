# 演练实测报告

- 演练对象：`app/` FastAPI 服务 + `scripts/drill.py` 端到端脚本
- 报告时间：2026-12-08（UTC 见 `drill-result.json`）
- 结论：**题目场景全链路实跑通过，最终规范跑 112/112 项断言，服务进程 VmHWM 峰值 48.2 MiB（限 128 MiB）**

## 1. 执行环境（如实记录）

| 项 | 本沙箱实际情况 |
|---|---|
| 操作系统 | Linux 7.0.0-44-generic（容器内），Python 3.11.2（`/usr/bin/python3`） |
| Docker | **未安装 docker CLI / 无守护进程，无 `/var/run/docker.sock`；非特权 user namespace 被禁（`unshare -U` Operation not permitted），无法在本沙箱内真正 `docker compose build/up`** |
| 依赖 | 系统无 pip/venv（ensurepip 缺失、无 sudo），经 get-pip 引导后把钉版本依赖装到 `/tmp/ndt-pylibs`：fastapi 0.115.6、uvicorn 0.34.0、starlette 0.41.3、pydantic 2.14.4、python-multipart 0.0.20（与 `requirements.txt` 一致） |
| 实跑方式 | 以 `--backend local` 由演练脚本直接拉起 `python -m uvicorn app.main:app`（与 Dockerfile CMD 完全相同的命令参数，仅 host/port/数据目录不同），数据目录 `/tmp/ndt-drill-data` 充当“原卷” |

为覆盖 Docker 后端编排代码，另在 `/tmp/fakedocker/docker` 写了一个**仓库外的测试垫片**：
它把 `docker compose ...` 翻译为本机 uvicorn 进程与对同一数据目录的 `volume_tool` 调用
（`exec`/`run`/`inspect`/`kill` 语义齐全），然后用 `python3 scripts/drill.py --backend docker`
跑了同一套 112 项场景，同样 **112/112 通过、RSS 峰值 50.1 MiB**。该垫片不在交付物内，
只用于在无 Docker 沙箱中验证 `scripts/drill.py::DockerBackend` 的命令构造与解析。

## 2. 复现命令

```bash
# A. 评分/交付环境（有 Docker，题目指定方式）
docker compose up -d --build
python3 scripts/drill.py            # 自动检测 docker；脚本开头会 down -v 重建全新环境

# B. 本仓库本次实测使用的无 Docker 方式
python3 scripts/drill.py \
  --backend local \
  --server-python /usr/bin/python3 \
  --server-pythonpath /tmp/ndt-pylibs \
  --teardown
# 结果写入 docs/drill-result.json（本次随仓库保存的即该次成功跑的结果）
```

静态核对：

```bash
python3 -m py_compile app/*.py scripts/*.py     # OK
PYTHONPATH=/tmp/ndt-pylibs python3 -c "from app.main import app; print(len(app.openapi()['paths']))"  # 12 个路径
python3 -c "import yaml; yaml.safe_load(open('docker-compose.yml'))"  # YAML 合法，name=ndt-archive，mem_limit=128m
```

## 3. 最终规范跑的实测数据（`docs/drill-result.json`）

- 时间：2026-12-08T23:15:32Z → 23:15:40Z，总耗时 **8.1 s**；检查 **112 通过 / 0 失败**，无致命错误。
- 报文：每份精确 4 MiB（4,194,304 B），确定性内容（按 产线+件号+版本 生成，可离线再生比对）。
- 阶段耗时（秒）：启动 0.53｜交错签收 2.68｜半发强停 0.77｜损坏 0.05｜原卷重启恢复 0.56｜
  乙线隔离 0.27｜甲线复核+核验+全量下载 2.30｜补测签收 0.08｜二次重启 0.86。

### 3.1 场景关键证据

| 环节 | 实测值 |
|---|---|
| 交错签收顺序 | WAL seq 1=A-001，seq 2=B-001，seq 3=A-002 … seq 65=A-064（两线交错） |
| 甲/乙签收件数 | A=64（A-001…A-064），B=1（B-001）；重启后台账计数不变 |
| 半发强停 | A-065（4 MiB）只发送 2 MiB（`half=size//2`，分块 256 KiB、块间 20 ms）；强停前卷上残件 `tmp/upload-1f0552c8….part` 大小恰为 **2,097,152 B**；`docker`/本地 SIGKILL 后健康检查不可达 |
| A-065 入账情况 | 原卷重启后 `GET /api/v1/lines/A/parts/A-065` → **404 `REPORT_NOT_FOUND`**；启动恢复清空 `tmp/`（`tmp_files=[]`） |
| 损坏目标 | 甲线第 32 件（64 件的中段）`A-032`，卷内路径 `blobs/A/A-032/00000033-8c962c15c117cf45.bin`（seq 33） |
| 损坏方式 | 停机状态下 `volume_tool corrupt --offset -1 --length 4096`：在偏移 2,097,152（正文中点）翻转 4096 字节；损坏后 sha256=`5be4ce77…b33edd`，与 WAL 记录的 `8c962c15…`（文件名前缀同源）不同 |
| 重启恢复 | `/health` 正常；`wal_last_seq=65`（恰为 64+1 条签收）；WAL 重放 seq 连续 |
| 甲暂停/乙独立 | `POST /lines/A/review-gate {"mode":"paused"}` 200；暂停期 A 复核 → **409 `REVIEW_PAUSED`**；乙 `B-001` 下载 200 且 sha 与签收一致；乙 `B-002` 以 **multipart（/docs 同款）** 签收 200 并下载一致；`POST /lines/B/verify` checked=2 corrupt=0；暂停期 A-001 数据面下载仍一致 |
| 甲线复核动作 | A-001…A-020 逐件 `pending`（20）；A-021…A-040 逐件 `approve`（20，含事后查出损坏的 A-032）；台账计数 `pending=20 approve=20 unreviewed=24` |
| 甲线核验 | `POST /lines/A/verify` checked=64；恰 1 件 `ok=false` = **A-032**（expected 与 WAL 一致、actual 为损坏后哈希） |
| 补测清单 | `GET /lines/A/retest-list` → `parts=["A-032"]`；`GET /api/v1/retest-list` → `[["A","A-032"]]` |
| 坏件下载 | `GET .../A-032/download` → **409 `REPORT_CORRUPT`**（拒绝下发） |
| 其余件一致性 | A 线除 A-032 外 **63 件全部实际下载**（共约 252 MiB 回环传输），HTTP 200、长度 4 MiB、sha256 全部等于签收时哈希；`X-Report-Sha256` 响应头一致 |
| 原件号补测 | 新 4 MiB 补测正文（tag `retest-v2`，sha `cb304681…`）提交到同一 `A-032` → 签收 **seq 111**（>原 seq 33）；清单立即清空（线/全局均 count=0）；原号下载得到新 sha 且不同于原件；`/versions` 显示 2 个版本 |
| 二次强停重启 | 再次 SIGKILL + 同卷重启：A-032 下载仍为补测新报告；清单仍空；`POST /lines/A/verify` checked=64 corrupt=0；台账 A=64/B=2；抽查 A-001、B-001、B-002 正文一致 |
| 终态卷/WAL | `blobs/` 共 **67 个不可变正文文件**（67 条 signed：65 首轮 + B-002 + A-032 补测）；`tmp/` 0 文件；`wal/wal.log` **112 行、seq 1..112 连续**，类型计数 signed=67 / review=40 / gate=2 / verify_run=3；数据目录 269 MiB（≈67×4 MiB） |

### 3.2 RSS 实测（题目硬指标 ≤ 128 MiB）

演练脚本以 0.25 s 间隔采样 `/health` 的 `VmRSS/VmHWM`（内核维护的进程峰值高水位，
不会因采样间隔漏掉峰值），并对每次进程 boot 的 `peak_rss_kb` 取最大值：

| 运行 | 后端 | 采样数 | 观测到的 VmHWM 峰值 | 折合 MiB | 结论 |
|---|---|---|---|---|---|
| 首次完整跑（代码加固前） | local uvicorn | 24 | 51,408 KiB | 50.2 | ≤128 ✅ |
| DockerBackend 垫片编排跑 | fake-docker→同应用 | — | 51,264 KiB | 50.1 | ≤128 ✅ |
| **最终规范跑（交付代码）** | **local uvicorn + `--teardown`** | 28 | **49,308 KiB** | **48.2** | **≤128 ✅（余量 79.8 MiB）** |

最终跑结束时第三个 boot（二次重启后的进程）`/health` 自报 `rss_kb=46388 / peak_rss_kb=46388`；
全程最大值来自承担 63 件下载与两轮核验的中间 boot，被采样器记录为 49,308 KiB。
Compose 另设 `mem_limit=128m`/`memswap_limit=128m` 作为 cgroup 硬上限；
容器内 `python:3.11-slim` 与本次本机 Python 3.11 + 同版本 wheel 的基线同量级。

## 4. 核对改动（完工自检）

- 新增交付文件（`git status` 均为未跟踪，未执行 commit——按要求仅在用户明确要求时提交）：
  `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、`requirements.txt`、
  `README.md`、`app/`（`__init__.py, config.py, errors.py, runtime.py, storage.py, main.py`）、
  `scripts/drill.py`（约 1000 行，纯标准库）、`scripts/volume_tool.py`、
  `docs/IMPLEMENTATION.md`、`docs/DRILL_REPORT.md`、`docs/drill-result.json`。
- 自检命令与结果：全部 Python 文件 `py_compile` 通过；应用导入成功，OpenAPI 12 个路径齐全；
  Compose YAML 解析通过（项目名 `ndt-archive`、卷名 `ndt_data`、`mem_limit: 128m`）；
  演练脚本三次实跑（含一次垫片 Docker 编排）全部 112/112。
- 迭代中发现并修复的两个健壮性问题（修复后已由最终规范跑重新验证）：
  1. 本地复跑时若旧服务仍占用 18080 而 pidfile 被手动删除，新进程端口冲突退出、
     演练会误打旧服务并在其数据目录被清空后触发 `tmp/` 缺失。据此给服务端
     `Store.new_staging()` 增加 `tmp_dir.mkdir(parents=True, exist_ok=True)` 自愈，
     并把暂存创建纳入提交接口的异常清理；给演练两个后端增加 `check_alive()`，
     等待健康时若新进程已早退（如端口冲突）立即带服务日志失败。
  2. Docker 后端停机损坏步骤最初误用 `run --entrypoint python ... python /app/...`
     （会拼成 `python python ...`），已改为不带 entrypoint 直接把
     `python /app/scripts/volume_tool.py ...` 作为 run 命令，并在 Dockerfile 显式
     `ENTRYPOINT []`；该修正路径已由垫片跑通。

## 5. 待补项 / 局限（如实列出）

1. **未在本沙箱执行真实 `docker compose build/up`**：环境无 Docker 且禁止 user namespace，
   无法启动真守护进程。已完成的替代验证：Compose YAML 静态校验、Dockerfile/Compose 逐项人工核对、
   用仓库外 fake-docker 垫片执行了 `DockerBackend` 的全部编排分支（含
   `compose exec` 轮询 tmp、`compose run` 停机损坏、`docker inspect` 停服轮询、两次重启），
   垫片背后是**真实的 FastAPI/uvicorn 应用与真实文件卷操作**，112/112 通过。
   到带 Docker 的评分/交付环境后，应执行 `docker compose up -d --build && python3 scripts/drill.py`
   做一次真机构建与命名卷演练（预期结果与本报告一致；若宿主机 8000 端口被占，
   改 `docker-compose.yml` 端口映射或用 `--base-url` 配合）。
2. 服务当前**无认证、授权与 TLS**，监听容器内 0.0.0.0:8000；题目未要求多用户，
   生产部署需在前置网关加鉴权/审计与 HTTPS。
3. WAL 为单文件 JSONL、无快照与轮转（演练规模 112 条/约百余 KB；长期运行需加
   snapshot + 段轮转或迁移到 SQLite）。旧 blob 永久保留（审计需要），暂无 GC 策略，
   仅清理“无 WAL 引用”的崩溃孤儿；容量需按 份数×4 MiB 规划（本次演练卷约 269 MiB）。
4. 损坏检测由 `POST /verify` 或下载触发（按需 sha256），没有后台定时巡检/告警；
   复核员通过清单接口获取待补测件号，尚未做 Web 界面（/docs 即操作面）。
5. 演练脚本的慢速半发依赖本机回环与固定时序（块间 20 ms、发送后半秒 drain、
   轮询 tmp ≥1 MiB 同步）；在极慢/高负载 CI 上可用 `--slow-delay`、`--slow-chunk` 调整，
   或直接信任“残件大小 >1 MiB 且 <4 MiB”的宽松断言。
6. RSS 考核以单进程 `VmHWM` 为准（题目所指“服务进程 RSS”）；Compose 的 128m cgroup
   限制同时约束页缓存记账，但报告正文均为可回收缓存且写入后立即 fsync，演练中未触发回收压力问题。
