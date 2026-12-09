# 实现说明：探伤归档服务 + 演练

> 对应题目：探伤归档服务重启后继续交件，复核员须知道哪些已签收件要补测。
> 本文说明架构、持久化协议、崩溃/损坏/补测闭环、RSS 控制、API 与需求逐条映射。
> 实测数据见 [`DRILL_REPORT.md`](DRILL_REPORT.md)，机器结果见 [`drill-result.json`](drill-result.json)。

## 1. 总体架构

```
浏览器 / 复核员 ──► Swagger /docs（FastAPI 0.115 + Uvicorn 0.34，单 worker）
演练脚本 drill.py ──► HTTP（raw octet-stream / multipart / JSON）
                            │
                            ▼
                   app/main.py（路由、参数校验、错误码、流式收发）
                            │
                            ▼
                   app/storage.py（Store：WAL 追加 + Blob 落位 + 内存索引/恢复）
                            │
                            ▼
              /data  （Docker 命名卷 ndt_data；本地演练为独立目录）
                ├── wal/wal.log          事件日志（JSONL，seq 连续 + crc32）
                ├── tmp/upload-*.part    上传暂存（崩溃残留，启动清空）
                └── blobs/<line>/<part>/<seq>-<sha16>.bin   不可变正文版本
```

- 服务无外部数据库、无消息队列：**WAL 本身就是台账的事实来源**，内存索引只是重放产物，
  重启后从 WAL 完整重建。这样“提交记入 WAL 并落盘才签收”可以用最少的组件严格保证。
- 所有文件 IO 分块进行：上传写块 256 KiB；sha256 哈希块 1 MiB；下载由 `FileResponse`
  流式发送。服务进程任何时刻都不持有整份 4 MiB 报告（更不用说 64 份）。
- 依赖仅 `fastapi==0.115.6`、`uvicorn==0.34.0`（不带 `[standard]`，无 httptools/watchfiles）、
  `python-multipart==0.0.20`（仅 `/docs` 的 multipart 上传需要）。演练脚本与卷工具零第三方依赖。

## 2. 数据模型与 WAL 记录

WAL 每行一条 JSON 记录，全局单调 `seq` 从 1 开始；每条记录带 `crc`
（对去掉 `crc` 的规范化 JSON 取 crc32）。记录类型：

| type | 关键字段 | 含义 |
|---|---|---|
| `signed` | `line, part, size, sha256, blob` | 一次报告签收（原件或补测）；`blob` 为相对 `/data` 的不可变正文路径 |
| `review` | `line, part, action=pending\|approve, note` | 复核结论：报待核 / 单件核准 |
| `gate` | `line, mode=active\|paused, reason` | 产线核验开关（暂停只拦核验类操作，不拦签收/下载） |
| `verify_run` | `line, run_id, results[]{line,part,seq,ok,expected_sha256,actual_sha256,size}` | 一次全量正文核验的逐件结果 |

内存索引（`app/storage.py::Store`）：

- `current[(line,part)]`：该件号**当前生效**的最新 `signed` 记录；
- `versions[(line,part)]`：同件号全部签收版本（原件 + 历次补测），用于版本接口与审计；
- `review_state[(line,part)]`：最新复核结论；
- `gate_state[line]`：最新核验开关（缺省 `active`）；
- `verify_latest[(line,part)]`：最近一次核验中针对该件的结果（含其核验时的 `seq`）。

件号路径参数限定 `^[A-Za-z0-9._-]{1,64}$`，产线限定 `^[A-Za-z0-9_-]{1,16}$`；
blob 路径全部由服务端用 seq 与 sha 前缀生成，不接受客户端路径，杜绝路径穿越。

## 3. 签收协议（WAL + 落盘的顺序与崩溃窗口）

`POST /api/v1/lines/{line}/parts/{part}/reports` 同时接受：

- `multipart/form-data`，字段名 `file`（`/docs` 的 “Choose File” 走这条，
  经 `request.form()` 得到 `UploadFile` 后仍按 256 KiB 分块拷贝）；
- `application/octet-stream` 原始字节流（演练的慢速半发崩溃注入走这条，`request.stream()`）。

一次签收的严格顺序（`Store.commit_signed`，在 `threadpool` 中执行同步 IO，锁内串行分配 seq）：

1. 请求体逐块写入 `/data/tmp/upload-<uuid>.part`，增量 sha256 与字节计数；
   超过 `NDT_MAX_BYTES`（默认 64 MiB）立即 `413 REPORT_TOO_LARGE` 并丢弃暂存；
2. 正文接收完：`flush()` + `os.fsync()` 暂存文件；
3. 分配全局 `seq`，目标路径 `blobs/<line>/<part>/<seq:08d>-<sha256[:16]>.bin`，
   `os.replace` 同卷原子改名（tmp 与 blobs 同在 `/data` 文件系统），并 `fsync` 父目录；
4. 构造 `signed` 记录（含 crc），以 `ab` 打开 WAL 写入一行，`flush()` + `os.fsync()`；
5. 更新内存索引、fsync WAL 目录；
6. 接口返回 `200 {accepted:true, seq, sha256, size, blob_relpath, signed_at}` —— 此时才算签收。

关键不变量：**客户端拿到签收凭证时，正文与 WAL 都已 fsync**。

崩溃窗口与恢复行为（`Store.init()`）：

| 崩溃时机 | 磁盘残留 | 重启恢复 |
|---|---|---|
| 正文写到一半被 SIGKILL（题目 A-065） | `tmp/upload-*.part` 半截文件；无 WAL 记录 | 启动清空 `tmp/`；台账无该件，查询 `404 REPORT_NOT_FOUND` |
| rename 后、WAL 追加前崩溃 | blobs 中有孤儿正文，WAL 无引用 | WAL 重放后 GC 删除无引用 blob |
| WAL 追加写了半行崩溃 | `wal.log` 尾部残行 | 重放时 crc/JSON/seq 校验失败，截断到该行起点并 fsync |
| 已签收后正文被外部损坏（题目 A-032） | blob 字节与 WAL  sha 不符 | 台账与清单仍在；核验/下载按 sha 检出损坏 |

WAL 重放逐条校验 crc32 与 `seq == 期望序号`；演练终态 WAL 共 112 条、seq 1..112 连续
（67 条 signed = 甲 64 + 乙 B-001/B-002 + A-032 补测 1；40 条 review；2 条 gate；3 条 verify_run）。

## 4. 损坏检测、补测清单与原件号补测闭环

- **下载前校验**：`GET .../download` 先分块重算当前 blob 的 sha256，与 WAL `signed.sha256`
  比对；不一致返回 `409 REPORT_CORRUPT`（响应 details 带 expected/actual/路径），
  **绝不把坏正文发给复核员**。校验通过才用 `FileResponse` 流式发送，并附
  `X-Report-Sha256 / X-Report-Seq / X-Report-Size` 响应头。
- **全量核验**：`POST /lines/{line}/verify` 对该线每个当前件重算 sha，生成一条
  `verify_run` WAL 记录；返回 `checked / corrupt_count / retest_parts / results`。
- **补测清单的派生规则**（`Store.retest_items`，无独立易失状态）：
  某件在“最近一次核验结果”中 `ok=false`，**且该结果记录的 `seq` 等于当前生效 signed 版本 seq**
  时，才进入清单。这样：
  - 核验发现 A-032（seq 33）损坏 → 清单 `[A-032]`；
  - 用**同一元件号**提交补测报告 → 新增 signed 记录 seq 111 成为 current；
    旧损坏结果的 seq=33 与当前 seq=111 不匹配 → A-032 **立即退出清单**，无需额外“销项”操作；
  - 再跑一次 verify（seq 112 的 run）确认新正文完好；
  - 所有状态都在 WAL 里，两次强停重启后清单与“原号取新报告”的行为保持一致。
- 历史版本保留：`GET .../versions` 可看到 seq 33（被损坏的原件，仍在卷上但不再被下载）
  与 seq 111（补测件）。

## 5. 核验暂停（产线隔离）语义

`POST /api/v1/lines/{line}/review-gate {"mode":"paused"}` 写 `gate` WAL 记录。
暂停期间：

- 该线的 `review`（报待核/核准）与 `verify`（全量核验）返回 `409 REVIEW_PAUSED`；
- **提交签收、下载、元数据查询不受影响**（数据面与核验面解耦）；
- 其他产线的 gate 状态独立，乙线在甲线暂停期间照常取 B-001、签 B-002、跑 verify。

`mode:"active"` 恢复后，单件复核与全量核验继续。复核动作本身也是 WAL 事件，
重启后 `/api/v1/lines/A` 的 `review_counts` 与每件 `review_state` 仍在
（演练中 20 件 pending、20 件 approve、24 件未复核的计数在重启后可查）。

## 6. RSS ≤ 128 MiB 的工程措施与度量

- 流式上传/下载/哈希，固定小块缓冲；不在内存累积报告；
- 单 uvicorn worker（`--workers 1`），不启用 `[standard]` 的额外事件循环实现；
- 无 pandas/NumPy 等重型依赖；WAL 按行流式重放（verify_run 结果数组仅几十 KB）；
- `/health` 解析 `/proc/self/status` 的 `VmRSS`（当前）与 `VmHWM`（进程生命周期峰值，KiB）；
  演练脚本以 0.25 s 间隔采样 `/health`，并记录每个进程 boot 的 `VmHWM`，
  最终断言 `max_peak <= 128*1024 KiB`；
- `docker-compose.yml` 同时设置 `mem_limit: 128m` 与 `memswap_limit: 128m` 作为 cgroup 硬上限。

实测（Python 3.11、同版本钉死依赖）：完整 112 项演练期间服务进程 `VmHWM` 峰值
**约 48–51 MiB**（三次运行分别 50.2 / 50.1（垫片编排）/ 48.2 MiB），距上限有充足余量。
容器内 `python:3.11-slim` 的基线与本机 `/usr/bin/python3 + --target` 依赖目录一致
（同一批 wheel、同一版本），预期容器内数值同量级。

## 7. Docker Compose 部署

- `Dockerfile`：`python:3.11-slim-bookworm`，先拷 `requirements.txt` 装依赖（可利用层缓存），
  再拷 `app/`、`scripts/`；`ENTRYPOINT []` 显式清空继承入口；`CMD` 为单 worker uvicorn；
  声明 `VOLUME ["/data"]`；暴露 8000；自带 `python -c urllib` 健康检查。
- `docker-compose.yml`：服务 `api`，宿主 `8000:8000`；环境 `NDT_DATA_DIR=/data`、
  `NDT_MAX_BYTES=67108864`；挂载**命名卷 `ndt_data`（显式 `name: ndt_data`）**；
  `restart: "no"`（演练要由脚本控制 SIGKILL/启动，避免重启策略干扰停机窗口）；
  `mem_limit/memswap_limit: 128m`；healthcheck 每 2 s。
- “用原卷重启”在演练中体现为：`docker compose kill -s KILL api` → 用一次性
  `docker compose run --rm ... api python /app/scripts/volume_tool.py corrupt ...`
  在**同一 `ndt_data` 卷**上损坏正文 → `docker compose up -d api`（不 `down -v`）。

## 8. 在 /docs 手工操作的步骤（复核员视角）

1. `docker compose up -d --build`，打开 <http://localhost:8000/docs>；
2. 找到 **报告签收 / `POST /api/v1/lines/{line}/parts/{part}/reports`**，
   填 `line=A`、`part=A-001`，在 `file` 选择 4 MiB 报告文件，Execute；
   返回体含 `accepted:true` 与 sha256 即签收完成；
3. **核验流程 / `POST .../review-gate`** 可暂停某线（body `{"mode":"paused"}`）；
4. 对单件调用 **`POST .../parts/{part}/review`**，body `{"action":"pending"}` 报待核，
   或 `{"action":"approve"}` 核准交付；
5. 交件完成后调用 **`POST /api/v1/lines/A/verify`**；
6. 打开 **`GET /api/v1/lines/A/retest-list`**（或全局 `/api/v1/retest-list`）得到须补测件号；
7. 对坏件调用 **`GET .../download`** 会看到 `409 REPORT_CORRUPT`；
8. 补测报告仍提交到同一 `A-032` 件号，再查清单已空，再调 download 得到新报告；
9. `GET /health` 可看 RSS 峰值与 WAL 序号。

## 9. 配置项

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `NDT_DATA_DIR` | `/data`（本地脚本默认 `/tmp/ndt-drill-data`） | 数据根目录（WAL/tmp/blobs） |
| `NDT_MAX_BYTES` | `67108864`（64 MiB） | 单份报告上限 |
| `NDT_RSS_LIMIT_MIB` | `128` | `/health` 与演练断言的 RSS 上限 |

## 10. 需求 → 实现/演练映射

| 题目要求 | 实现位置 | 演练断言 |
|---|---|---|
| FastAPI 按产线+件号提交/下载原始报告 | `app/main.py` 提交/下载路由 | 65+ 次提交、63+ 次下载逐件 sha 比对 |
| 提交记 WAL 并落盘才签收 | `storage.py::commit_signed`（fsync 顺序） | 签收响应均带 sha/seq；崩溃件无记录 |
| Python 演练脚本、两线交错、4 MiB、甲 64 乙 1 | `scripts/drill.py` | 112 项检查全过；WAL seq 顺序 A-001,B-001,A-002… |
| 甲再交一份写到一半强停 | `drill.open_half_upload` + `backend.kill` | 卷上残件 2,097,152 B；服务不可达 |
| 停机后损坏甲中段已签收正文 | `scripts/volume_tool.py corrupt`（A-032，offset=2 MiB，翻转 4096 B） | 损坏后 sha 变化；重启后核验检出 |
| 原卷重启；甲暂停时乙取旧签新 | 命名卷/同数据目录；gate 语义 | B-001 一致、B-002 multipart 签收并一致、B verify 全 ok |
| 未核准件可报待核或单件核准 | `POST .../review` | 20 pending + 20 approve，计数正确；暂停期被 409 拒绝 |
| 核完甲列出须补测件号 | `POST /verify` + `GET .../retest-list` | 清单恰为 `['A-032']` |
| 坏件拒绝下载 | 下载前 sha 校验 | `409 REPORT_CORRUPT` |
| 未提交件不入账 | WAL 只在完整提交后追加；启动清 tmp | A-065 `404 REPORT_NOT_FOUND`；件数仍 64/1 |
| 其余件按原号取回且正文一致 | 流式 FileResponse + 客户端 sha 比对 | 63/63 一致，含响应头 sha |
| 补测按原件号签收后退出清单、原号取新、重启依旧 | 同 key 新 signed 版本 + 清单 seq 匹配规则 + WAL 重放 | 清单清空、新 sha 命中、二次重启后仍命中、再核验全 ok |
| 全程峰值 RSS ≤ 128 MiB | 流式/单 worker/VmHWM 采样/`mem_limit` | 实测峰值 48.2 MiB（最终规范跑） |
| Docker Compose 启动、/docs 操作 | `Dockerfile`、`docker-compose.yml` | /docs 200 且 OpenAPI 含双上传类型（本地实跑验证；Compose 编排代码经垫片验证，见报告待补项） |
