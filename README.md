# 探伤归档服务（NDT Archive）

产线探伤报告的**签收 / 下载 / 核验 / 补测闭环**服务。FastAPI + WAL（预写日志）+ 不可变正文库，
Docker Compose 一键启动，在 `/docs` 即可手工操作；附纯标准库 Python 演练脚本，
完整复现“交错签收 → 写一半强停 → 卷上损坏中段件 → 原卷重启 → 单线暂停不影响他线 →
核验出补测清单 → 原件号补测 → 再重启持久化”的全过程，并考核服务进程峰值 RSS ≤ 128 MiB。

## 一分钟启动（Docker Compose）

```bash
docker compose up -d --build          # 构建并启动；数据落在命名卷 ndt_data
docker compose ps                     # 健康检查通过后
# 浏览器打开 http://localhost:8000/docs  （Swagger，可直接上传/下载）
```

运行端到端演练（会自动 `down -v` 重建全新环境，约 10 秒，需本机有 docker compose）：

```bash
python3 scripts/drill.py              # 自动选择 docker 后端，目标 http://127.0.0.1:8000
```

演练结束后容器保持运行，可继续在 <http://localhost:8000/docs> 操作；
加 `--teardown` 则在结束后 `docker compose down -v` 清理。

## 无 Docker 时的本机实跑方式

演练脚本本身只用 Python 标准库；服务依赖见 `requirements.txt`。在有 FastAPI 的环境中：

```bash
pip install -r requirements.txt
python3 scripts/drill.py --backend local \
    --server-python python3 \
    --data-dir /tmp/ndt-drill-data
# 服务起在 http://127.0.0.1:18080 ，演练结束默认保留进程；加 --teardown 自动杀进程
```

本仓库的实测就是在一个**没有 Docker 守护进程**的沙箱中用 local 后端完成的
（另用 fake-docker 垫片验证了 `DockerBackend` 的全部编排代码），详见
[`docs/DRILL_REPORT.md`](docs/DRILL_REPORT.md)。

## 接口速览（完整 schema 见 `/docs`）

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET` | `/health` | 健康、WAL 序号、`VmRSS/VmHWM`（KiB） |
| `POST` | `/api/v1/lines/{line}/parts/{part}/reports` | 提交/补测签收：multipart 字段 `file`（/docs）或 `application/octet-stream` 原始流 |
| `GET` | `/api/v1/lines/{line}/parts/{part}/download` | 按原号下载当前生效正文；下载前 sha256 校验，损坏返回 `409 REPORT_CORRUPT` |
| `GET` | `/api/v1/lines/{line}/parts/{part}` | 单件元数据（sha、版本序号、复核/核验状态、卷内路径） |
| `GET` | `/api/v1/lines/{line}/parts/{part}/versions` | 同件号全部签收版本（原件 + 历次补测） |
| `GET` | `/api/v1/lines` / `/api/v1/lines/{line}` | 产线汇总 / 产线台账（每件状态与计数） |
| `POST` | `/api/v1/lines/{line}/review-gate` | `{"mode":"paused"\|"active"}` 暂停/恢复该线核验（不影响签收下载） |
| `POST` | `/api/v1/lines/{line}/parts/{part}/review` | `{"action":"pending"\|"approve", "seq":<可选签收序号>}` 按版登记复核；approve 前校验正文，缺失/不符拒绝并保留原结论 |
| `POST` | `/api/v1/lines/{line}/verify` | 全量正文校验，返回每件结果与损坏件号 |
| `GET` | `/api/v1/lines/{line}/retest-list` | 该线须补测件号清单 |
| `GET` | `/api/v1/retest-list` | 全局须补测清单 |

错误响应统一为 `{"error":{"code":...,"message":...,"details":{...}}}`。

## 关键可靠性设计

- **签收协议**：请求体分块流式写入 `tmp/upload-<uuid>.part`（增量 sha256，内存占用恒定）
  → `flush+fsync` → 同卷 `os.replace` 到 `blobs/<line>/<part>/<seq>-<sha16>.bin` 并 fsync 目录
  → 追加 WAL 记录（JSONL，带全局 `seq` 与 crc32）并 `flush+fsync` → 更新内存索引 → 才返回签收凭证。
- **崩溃恢复**：重启重放 WAL（校验 crc/序号，截断尾部残行）；清空 `tmp/`（写一半的件无 WAL 记录，
  天然不入账）；GC 无 WAL 引用的孤儿 blob。
- **损坏检测与补测闭环**：核验/下载均比对 sha256；`verify_run` 入 WAL；补测清单只认
  “最近核验针对**当前生效版本**且损坏”的件。原件号补测签收后当前版本 seq 前进，该件自动退出清单，
  原号下载即取新报告；状态全部来自 WAL 重放，重启不变。
- **复核结论按签收版本隔离**：复核结论（报待核/核准）带 `target_seq` 挂在具体签收版本上。
  复核员从下载响应头 `X-Report-Seq` 取签收序号、在 `review` 请求体回传 `seq` 即可登记到指定版本，
  换版后也能给原版补登记；旧请求省略 `seq` 时结论记在受理时的当前版。**核准前强制 sha256 校验**：
  正文缺失（`404 BLOB_MISSING`）或与签收时不符（`409 REPORT_CORRUPT`）一律拒绝且不写 WAL，
  该版本既有结论原样保留。版本列表逐版显示各自结论；产线台账只显示当前版结论。
  旧 WAL 中无 `target_seq` 的历史记录在重放时自动归到登记时生效的版本。
- **RSS 约束**：全程流式分块（256 KiB 写 / 1 MiB 哈希与发送），单 uvicorn worker，
  不缓存正文；核准的正文哈希在全局锁外执行，两份 64 MiB 报告并发核准也不阻塞其他件签收；
  `/health` 暴露 `/proc/self/status` 的 `VmHWM`；Compose 另设 `mem_limit: 128m`。
  实测峰值约 48–50 MiB（见演练报告）。

## 目录

```
app/                 FastAPI 应用（main 路由 / storage WAL+Blob 引擎 / config / errors / runtime）
scripts/drill.py     端到端演练脚本（标准库，docker|local 双后端，136 项断言 + RSS 断言）
scripts/volume_tool.py  卷内工具（tmp-list / corrupt / sha256，演练损坏正文用）
docker-compose.yml   服务 + 命名卷 ndt_data + 128m 内存上限 + 健康检查
Dockerfile           python:3.11-slim，单 uvicorn worker
requirements.txt     钉版本依赖
docs/IMPLEMENTATION.md  实现说明（架构、协议、恢复、API、考核映射）
docs/DRILL_REPORT.md    实测结果与待补项
docs/drill-result.json  最近一次规范演练的机器可读结果（136/136）
```

## 文档

- [实现说明 `docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md)
- [实测结果与待补项 `docs/DRILL_REPORT.md`](docs/DRILL_REPORT.md)
