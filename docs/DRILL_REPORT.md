# 演练实测报告

- 演练对象：`app/` FastAPI 服务 + `scripts/drill.py` 端到端脚本
- 报告时间：2026-12-09（UTC 见 `drill-result.json`）
- 结论：**复核接口修复后全链路实跑通过，规范跑 136/136 项断言（原 112 项 + 复核按版/拒核准/旧卷/并发 24 项新增），服务进程 VmHWM 峰值 48.8 MiB（限 128 MiB，含两份 64 MiB 报告并发核准）**

## 0. 本次修复对应的问题与方案（复核接口）

| 题目暴露的问题 | 修复 |
|---|---|
| 原件号交补测后，新版显示旧版核准结论 | 复核结论改按签收版本隔离：WAL `review` 记录新增 `target_seq`，内存索引 `review_state[(line,part)][target_seq]`；换版不继承、不覆盖 |
| 复核员能核准正文损坏、无法下载的报告 | `approve` 前强制 sha256 校验（与下载同一函数）：缺失 `404 BLOB_MISSING`、不符 `409 REPORT_CORRUPT`，失败不写 WAL、原结论保留 |
| 复核员需要稳定的版本定位凭据 | 下载响应头 `X-Report-Seq` 即签收序号；`review` 请求体新增可选 `seq`，换版后可登记原版；未知序号 `404 REPORT_VERSION_NOT_FOUND` |
| 旧请求/旧卷兼容 | 请求省略 `seq` → 记受理时当前版；旧 WAL 无 `target_seq` 的记录重放时归到登记时生效版本（卷工具 `legacy-review` 实写验证） |
| 版本列表/台账口径 | 版本列表逐版显示各自结论；产线台账只取当前版条目 |
| 两份 64 MiB 并发核准不阻塞签收、RSS ≤ 128 MiB | 核准哈希移到全局锁外、1 MiB 分块流式；新增演练阶段 10 实测 |

## 1. 执行环境（如实记录）

| 项 | 本沙箱实际情况 |
|---|---|
| 操作系统 | Linux 7.0.0-44-generic（容器内），Python 3.11.2（`/usr/bin/python3`） |
| Docker | **未安装 docker CLI / 无守护进程，无 `/var/run/docker.sock`；非特权 user namespace 被禁（`unshare -U` Operation not permitted），无法在本沙箱内真正 `docker compose build/up`** |
| 依赖 | 系统无 pip/venv（ensurepip 缺失、无 sudo），经 get-pip 引导后把钉版本依赖装到 `/tmp/ndt-pylibs`：fastapi 0.115.6、uvicorn 0.34.0、starlette 0.41.3、pydantic 2.14.4、python-multipart 0.0.20（与 `requirements.txt` 一致） |
| 实跑方式 | 以 `--backend local` 由演练脚本直接拉起 `python -m uvicorn app.main:app`（与 Dockerfile CMD 完全相同的命令参数，仅 host/port/数据目录不同），数据目录 `/tmp/ndt-drill-data` 充当“原卷” |

历史版本（修复前，112 项场景）曾用仓库外 fake-docker 垫片把 `docker compose ...` 翻译为本机
uvicorn 进程与同数据目录的 `volume_tool` 调用，验证过 `DockerBackend` 的命令构造与解析；
该垫片不在交付物内。本次修复未改动 Compose/Dockerfile，编排路径与之前一致。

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

## 3. 本次规范跑的实测数据（`docs/drill-result.json`）

- 检查 **136 通过 / 0 失败**，无致命错误；阶段 0–8 为原闭环场景（按新复核语义调整断言），
  阶段 9 为旧卷兼容，阶段 10 为 64 MiB 并发核准 + RSS 考核。
- 报文：常规报告每份精确 4 MiB（4,194,304 B），阶段 10 两份大报告各 64 MiB（67,108,864 B），
  均为确定性内容（按 产线+件号+版本 生成，可离线再生比对）。

### 3.1 场景关键证据（仅列与复核修复相关的变化项，原闭环证据见 git 历史版本）

| 环节 | 实测值 |
|---|---|
| 损坏件核准（阶段 6，语义反转点） | A-032 正文已损坏：先 `pending` 成功；随后 `approve` 返回 **409 `REPORT_CORRUPT`**；同批其余 19 件核准 200；拒核准后查单件元数据仍为 `pending`（原结论保留，未写新 WAL） |
| 甲线复核计数（新口径） | 待核 21（A-001..A-020 共 20 + A-032 的 pending）/ 核准 19 / 未复核 24 |
| 补测换版后的结论隔离（阶段 7） | A-032 补测新版 `review_state=null`、原件（损坏版）仍 `pending`；台账中 A-032 行显示当前补测版且无结论 |
| 签收序号登记（阶段 7） | 下载响应头 `X-Report-Seq` == 补测新版 seq；`review` 带该 seq 核准成功（`target_seq` 回显一致）；带旧版 seq 对损坏原件 `approve` → 409、`pending` → 200；版本列表最终为 原版 `pending` / 新版 `approve`；伪造 seq `99999999` → 404 `REPORT_VERSION_NOT_FOUND` |
| 旧卷兼容（阶段 9） | 停机后卷工具 `legacy-review` 向 WAL 实写一条**无 `target_seq`** 的 review（crc 合法、seq 接续）；原卷重启后结论落在登记时生效的 A-LEG v1（approve）；补测 v2 后 v1 结论保留、v2 无结论；再次重启逐版结论不变 |
| 并发与 RSS（阶段 10） | 两份 64 MiB 报告（A-BIG1/A-BIG2）并发 `approve` 期间，新产线 C 的 C-001/C-002（各 4 MiB）正常签收并入台账；两件大报告均核准 200；服务端全程流式 sha256，未读入整份正文 |
| 终态 WAL | `wal_last_seq=123`，seq 1..123 连续；signed=70（首轮 65 + B-002 + A-032 补测 + A-LEG×2 + A-BIG×2 + C×2）；含 1 条旧式无序号 review，重放后归属正确 |

### 3.2 RSS 实测（题目硬指标 ≤ 128 MiB）

演练脚本以 0.25 s 间隔采样 `/health` 的 `VmRSS/VmHWM`（内核维护的进程峰值高水位，
不会因采样间隔漏掉峰值），并对每次进程 boot 的 `peak_rss_kb` 取最大值：

| 运行 | 场景 | 观测到的 VmHWM 峰值 | 折合 MiB | 结论 |
|---|---|---|---|---|
| **本次规范跑（136 项，含两份 64 MiB 并发核准）** | local uvicorn，多次 SIGKILL/原卷重启 | **50,016 KiB** | **48.8** | **≤128 ✅（余量 79.2 MiB）** |
| 修复前历史基线（112 项，仅 4 MiB 报文） | local uvicorn | 49,308 KiB | 48.2 | ≤128 ✅ |

另以仓库外独立 HTTP 用例（17 项）验证：删除 blob 后下载与核准均返回 `404 BLOB_MISSING`、
被拒后无结论写入、`pending` 仍可登记、暂停态带 seq 仍被 `REVIEW_PAUSED` 拦截、
`seq=0/负数` 请求校验 422、重启后逐版结论保持。

## 4. 核对改动（完工自检）

- 本次复核修复改动文件：`app/storage.py`（按版复核索引、`add_review` 版本解析与核准前校验、
  旧 WAL 兼容重放、`part_view` 按版取结论、`find_version`）、`app/main.py`（`ReviewIn.seq`、
  复核路由错误语义、下载头/版本接口文档、入口页说明）、`app/__init__.py`（版本号 1.1.0）、
  `scripts/volume_tool.py`（新增 `legacy-review` 子命令）、`scripts/drill.py`（阶段 6 语义反转、
  阶段 7 按版断言、新增阶段 9/10）、三份文档与 `docs/drill-result.json`。
- 自检命令与结果：全部 Python 文件 `py_compile` 通过；应用导入成功，OpenAPI 12 个路径齐全；
  Compose YAML 解析通过（项目名 `ndt-archive`、卷名 `ndt_data`、`mem_limit: 128m`）；
  本地后端完整演练 **136/136 通过、VmHWM 峰值 48.8 MiB**；Store 级功能用例 26/26、
  HTTP 边界用例 17/17 全部通过。

## 5. 待补项 / 局限（如实列出）

1. **未在本沙箱执行真实 `docker compose build/up`**：环境无 Docker 守护进程，
   无法启动真容器。已完成的替代验证：Compose YAML 静态校验、Dockerfile/Compose 逐项人工核对、
   以 local 后端运行与容器内相同的 uvicorn 启动命令完成全部 136 项演练
   （`docker-compose.yml`/`Dockerfile` 本次未改，原有编排路径不受影响）。
   到带 Docker 的评分/交付环境后，应执行 `docker compose up -d --build && python3 scripts/drill.py`
   做一次真机构建与命名卷演练（预期结果与本报告一致；若宿主机 8000 端口被占，
   改 `docker-compose.yml` 端口映射或用 `--base-url` 配合）。
2. 服务当前**无认证、授权与 TLS**，监听容器内 0.0.0.0:8000；题目未要求多用户，
   生产部署需在前置网关加鉴权/审计与 HTTPS。
3. WAL 为单文件 JSONL、无快照与轮转（本次演练规模 123 条/约百余 KB；长期运行需加
   snapshot + 段轮转或迁移到 SQLite）。旧 blob 永久保留（审计需要），暂无 GC 策略，
   仅清理“无 WAL 引用”的崩溃孤儿；容量需按 份数×报告大小 规划。
4. 损坏检测由 `POST /verify` 或下载触发（按需 sha256），没有后台定时巡检/告警；
   复核员通过清单接口获取待补测件号，尚未做 Web 界面（/docs 即操作面）。
5. 演练脚本的慢速半发依赖本机回环与固定时序（块间 20 ms、发送后半秒 drain、
   轮询 tmp ≥1 MiB 同步）；在极慢/高负载 CI 上可用 `--slow-delay`、`--slow-chunk` 调整，
   或直接信任“残件大小 >1 MiB 且 <4 MiB”的宽松断言。
6. RSS 考核以单进程 `VmHWM` 为准（题目所指“服务进程 RSS”）；Compose 的 128m cgroup
   限制同时约束页缓存记账，但报告正文均为可回收缓存且写入后立即 fsync，演练中未触发回收压力问题。
