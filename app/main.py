"""FastAPI 应用：探伤报告归档服务。

接口总览（交互式文档见 /docs）：
  运维
    GET  /health                                   健康 + RSS 高水位 + WAL 序号
    GET  /                                         中文入口页
  台账/下载
    GET  /api/v1/lines                             产线汇总
    GET  /api/v1/lines/{line}                      产线详情（每件核验/复核状态）
    GET  /api/v1/lines/{line}/parts/{part}         单件签收元数据
    GET  /api/v1/lines/{line}/parts/{part}/versions   同件号全部签收版本
    POST /api/v1/lines/{line}/parts/{part}/reports     提交/补测签收（流式落盘+WAL）
    GET  /api/v1/lines/{line}/parts/{part}/download     按原号下载原始报告（先校验）
  核验流程
    POST /api/v1/lines/{line}/review-gate          暂停/恢复该产线核验
    POST /api/v1/lines/{line}/parts/{part}/review  单件报待核 / 核准
    POST /api/v1/lines/{line}/verify               全量正文校验，产出补测清单
    GET  /api/v1/retest-list                       全局须补测件号清单
    GET  /api/v1/lines/{line}/retest-list          单产线须补测清单
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, Path, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import __version__
from .config import RSS_LIMIT_MIB
from .errors import APIError, api_error_handler
from .runtime import proc_rss_kb
from .storage import Store, StagingUpload

LINE_PATTERN = r"^[A-Za-z0-9_-]{1,16}$"
PART_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"

SUBMIT_OPENAPI_EXTRA: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "description": "原始探伤报告正文（/docs 中选择文件即可）",
                        }
                    },
                    "required": ["file"],
                }
            },
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
                "description": "直接发送报告字节流；产线与件号在 URL 路径中",
            },
        },
    }
}


class GateIn(BaseModel):
    mode: Literal["active", "paused"] = Field(
        ..., description="paused=暂停该产线核验流程；active=恢复"
    )
    reason: str | None = Field(None, description="暂停/恢复原因（可选，记入 WAL）")


class ReviewIn(BaseModel):
    action: Literal["pending", "approve"] = Field(
        ..., description="pending=报待核；approve=单件核准后交付"
    )
    seq: int | None = Field(
        default=None,
        ge=1,
        description=(
            "签收序号（即下载响应头 X-Report-Seq / 版本列表里的 seq）。"
            "带序号时结论登记到该版本，换版后也可登记原版；"
            "省略（旧请求）时结论记在受理时该件的当前生效版本。"
        ),
    )
    note: str | None = Field(None, description="复核备注（可选，记入 WAL）")


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = Store()
    store.init()
    app.state.store = store
    yield


app = FastAPI(
    title="探伤报告归档服务 NDT Archive",
    version=__version__,
    description=(
        "按产线与件号提交/下载原始探伤报告。提交内容流式落盘并写入 WAL（fsync）后才签收；"
        "重启后由 WAL 重放恢复台账；下载与核验均做 sha256 校验，损坏正文拒绝下载并进入补测清单；"
        "补测报告按原件号签收后自动退出清单。交互文档：/docs。"
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)
app.add_exception_handler(APIError, api_error_handler)


def store_of(request: Request) -> Store:
    return request.app.state.store  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- 入口/健康


@app.get("/", include_in_schema=False)
def index() -> HTMLResponse:
    return HTMLResponse(
        """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>探伤报告归档服务</title>
<style>body{font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans CJK SC",sans-serif;
max-width:860px;margin:48px auto;padding:0 24px;color:#1f2937;line-height:1.7}
h1{border-bottom:3px solid #0f766e;padding-bottom:12px}
a{color:#0f766e} code{background:#f1f5f9;padding:2px 6px;border-radius:4px}
.card{background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:16px 20px;margin:14px 0}
</style></head><body>
<h1>探伤报告归档服务 <small>v"""
        + __version__
        + """</small></h1>
<p>产线交件 → WAL 落盘签收 → 重启恢复 → 核验/补测闭环。</p>
<div class="card">
<b>操作入口</b><ul>
<li>Swagger 交互文档（可直接上传/下载）：<a href="/docs">/docs</a></li>
<li>ReDoc 文档：<a href="/redoc">/redoc</a></li>
<li>健康与 RSS 高水位：<a href="/health">/health</a></li>
<li>产线台账：<a href="/api/v1/lines">/api/v1/lines</a></li>
<li>全局须补测清单：<a href="/api/v1/retest-list">/api/v1/retest-list</a></li>
</ul></div>
<div class="card">
<b>典型流程</b>
<ol>
<li><code>POST /api/v1/lines/{line}/parts/{part}/reports</code> 提交报告（multipart 的 <code>file</code> 或 octet-stream）。</li>
<li><code>POST /api/v1/lines/{line}/review-gate</code> 暂停/恢复某产线核验。</li>
<li><code>POST /api/v1/lines/{line}/parts/{part}/review</code> 单件报待核或核准；可带 <code>seq</code>（下载响应头 <code>X-Report-Seq</code>）登记到指定版本，省略则记当前版；正文缺失/损坏时核准被拒且原结论保留。</li>
<li><code>POST /api/v1/lines/{line}/verify</code> 全量校验，损坏件进入补测清单。</li>
<li><code>GET /api/v1/lines/{line}/retest-list</code> 取须补测件号；坏件下载返回 409。</li>
<li>补测报告用同一 <code>{part}</code> 再次提交，即退出清单并以原号取到新报告。</li>
</ol></div>
<p>演练脚本：<code>python3 scripts/drill.py</code>（Docker Compose 全流程）。</p>
</body></html>"""
    )


@app.get("/health", tags=["运维"], summary="健康检查 / RSS 峰值 / WAL 序号")
def health(request: Request) -> JSONResponse:
    s = store_of(request)
    rss_kb, hwm_kb = proc_rss_kb()
    lines = {name: s.line_detail(name)["part_count"] for name in s.line_names()}
    return JSONResponse(
        {
            "status": "ok",
            "service": "ndt-archive",
            "version": __version__,
            "data_dir": str(s.root),
            "wal_last_seq": s.next_seq,
            "line_part_counts": lines,
            "rss_kb": rss_kb,
            "peak_rss_kb": hwm_kb,
            "rss_limit_mib": RSS_LIMIT_MIB,
            "rss_within_limit": (hwm_kb is None) or (hwm_kb <= RSS_LIMIT_MIB * 1024),
        }
    )


# --------------------------------------------------------------------------- 台账查询


@app.get("/api/v1/lines", tags=["台账"], summary="全部产线汇总")
def list_lines(request: Request) -> dict[str, Any]:
    s = store_of(request)
    return {"lines": [s.line_detail(name) for name in s.line_names()], "count": len(s.line_names())}


@app.get("/api/v1/lines/{line}", tags=["台账"], summary="单产线台账（含每件状态）")
def get_line(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN, description="产线代号，如 A / B"),
) -> dict[str, Any]:
    s = store_of(request)
    if line not in s.line_names():
        raise APIError(404, "LINE_NOT_FOUND", f"产线 {line} 尚无任何签收记录")
    return s.line_detail(line)


@app.get(
    "/api/v1/lines/{line}/parts/{part}",
    tags=["台账"],
    summary="单件签收元数据（校验和、版本序号、复核/核验状态）",
)
def get_part(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
    part: str = Path(pattern=PART_PATTERN, description="件号，如 A-032"),
) -> dict[str, Any]:
    s = store_of(request)
    rec = s.current.get((line, part))
    if rec is None:
        raise APIError(404, "REPORT_NOT_FOUND", f"件 {line}/{part} 未签收（台账中无记录）")
    return s.part_view(rec)


@app.get(
    "/api/v1/lines/{line}/parts/{part}/versions",
    tags=["台账"],
    summary="同一件号的全部签收版本（原件 + 历次补测），逐版显示各自的复核结论",
)
def list_versions(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
    part: str = Path(pattern=PART_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    recs = s.versions.get((line, part))
    if not recs:
        raise APIError(404, "REPORT_NOT_FOUND", f"件 {line}/{part} 未签收")
    return {
        "line": line,
        "part": part,
        "current_seq": s.current[(line, part)]["seq"],
        "versions": [s.part_view(r) for r in recs],
    }


# --------------------------------------------------------------------------- 提交签收


@app.post(
    "/api/v1/lines/{line}/parts/{part}/reports",
    tags=["报告签收"],
    summary="提交报告并签收（multipart 字段 file；或 raw octet-stream）",
    openapi_extra=SUBMIT_OPENAPI_EXTRA,
    responses={
        400: {"description": "空正文 / 缺少 file 字段 / 参数非法"},
        413: {"description": "正文超过 NDT_MAX_BYTES"},
        500: {"description": "持久化失败"},
    },
)
async def submit_report(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
    part: str = Path(pattern=PART_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    content_type = request.headers.get("content-type", "").lower()
    staging: StagingUpload | None = None
    try:
        staging = s.new_staging()
        if content_type.startswith("multipart/form-data"):
            # /docs 的文件上传走这里；python-multipart 解析，UploadFile 分块读取
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise APIError(400, "NO_FILE", "multipart/form-data 请求必须包含名为 file 的文件字段")
            while True:
                chunk = await upload.read(262144)
                if not chunk:
                    break
                staging.write(chunk)
        else:
            # 原始字节流：逐块写入暂存，内存占用恒定
            async for chunk in request.stream():
                staging.write(chunk)

        if staging.size == 0:
            raise APIError(400, "EMPTY_REPORT", "报告正文为空，不予签收")

        # 落位 + WAL fsync + 索引更新（在线程池执行同步文件 IO）
        rec = await run_in_threadpool(s.commit_signed, line, part, staging)
    except APIError:
        if staging is not None:
            staging.discard()
        raise
    except Exception as exc:  # 客户端断连、磁盘错误等：清理暂存，不产生签收
        if staging is not None:
            staging.discard()
        if isinstance(exc, (ConnectionError, RuntimeError)):
            raise APIError(400, "UPLOAD_INTERRUPTED", f"报告接收中断，未签收：{exc}") from exc
        raise

    return {
        "accepted": True,
        "message": "报告已写入 WAL 并 fsync 落盘，签收完成",
        "line": line,
        "part": part,
        "seq": rec["seq"],
        "size": rec["size"],
        "sha256": rec["sha256"],
        "blob_relpath": rec["blob"],
        "signed_at": rec["ts"],
    }


# --------------------------------------------------------------------------- 下载


@app.get(
    "/api/v1/lines/{line}/parts/{part}/download",
    tags=["报告下载"],
    summary=(
        "按产线+件号下载当前生效原始报告（下载前校验 sha256，坏件拒绝）；"
        "响应头 X-Report-Seq 即签收序号，可原样填入复核接口的 seq 字段"
    ),
    responses={
        200: {
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                "X-Report-Seq": {
                    "description": "本版本的签收序号；复核登记时作为 review 请求体的 seq 回传",
                    "schema": {"type": "integer"},
                }
            },
        },
        404: {"description": "件号未签收或正文缺失"},
        409: {"description": "REPORT_CORRUPT：正文校验和不一致，拒绝下载，须补测"},
    },
)
def download_report(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
    part: str = Path(pattern=PART_PATTERN),
) -> FileResponse:
    s = store_of(request)
    rec = s.current.get((line, part))
    if rec is None:
        raise APIError(404, "REPORT_NOT_FOUND", f"件 {line}/{part} 未签收（台账中无记录）")
    path = s.verify_blob_for_download(rec)  # 损坏即抛 409
    headers = {
        "X-Report-Sha256": rec["sha256"],
        "X-Report-Seq": str(rec["seq"]),
        "X-Report-Size": str(rec["size"]),
        "Cache-Control": "no-store",
    }
    return FileResponse(
        str(path),
        media_type="application/octet-stream",
        filename=f"{line}-{part}.bin",
        headers=headers,
    )


# --------------------------------------------------------------------------- 核验流程


@app.post(
    "/api/v1/lines/{line}/review-gate",
    tags=["核验流程"],
    summary="暂停 / 恢复某产线的核验流程（不影响签收与下载）",
)
def set_review_gate(
    body: GateIn,
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    rec = s.set_gate(line, body.mode, body.reason)
    return {
        "line": line,
        "gate": body.mode,
        "record_seq": rec["seq"],
        "reason": body.reason,
        "message": "核验已暂停：该产线的复核登记/全量核验被拒绝；提交与下载照常"
        if body.mode == "paused"
        else "核验已恢复",
    }


@app.post(
    "/api/v1/lines/{line}/parts/{part}/review",
    tags=["核验流程"],
    summary="单件复核结论：pending 报待核 / approve 核准（可按下载响应里的签收序号登记到指定版本）",
    responses={
        404: {"description": "件号未签收，或 seq 不匹配该件任何签收版本（REPORT_VERSION_NOT_FOUND）"},
        409: {
            "description": (
                "REVIEW_PAUSED：产线核验暂停；"
                "REPORT_CORRUPT：核准前正文校验与签收时不符，拒绝核准且保留原结论；"
                "BLOB_MISSING：正文文件缺失，拒绝核准"
            )
        },
    },
)
def review_part(
    body: ReviewIn,
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
    part: str = Path(pattern=PART_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    if (line, part) not in s.current:
        raise APIError(404, "REPORT_NOT_FOUND", f"件 {line}/{part} 未签收")
    if s.gate_mode(line) == "paused":
        raise APIError(
            409,
            "REVIEW_PAUSED",
            f"产线 {line} 核验处于暂停状态，不能登记复核结论；请先恢复核验",
        )
    # add_review 内部：解析目标版本（缺省=当前版）；approve 先校验正文，
    # 缺失/损坏直接抛 404/409，不写 WAL、原版本结论保持不变。
    rec = s.add_review(line, part, body.action, body.note, body.seq)
    label = {"pending": "已报待核", "approve": "已单件核准，可交付"}[body.action]
    return {
        "line": line,
        "part": part,
        "review_state": body.action,
        "seq": rec["target_seq"],
        "target_seq": rec["target_seq"],
        "record_seq": rec["seq"],
        "message": f"{label}（签收序号 {rec['target_seq']} 的版本）",
    }


@app.post(
    "/api/v1/lines/{line}/verify",
    tags=["核验流程"],
    summary="全量校验该产线当前报告正文，损坏件进入须补测清单",
)
def verify_line(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    if line not in s.line_names():
        raise APIError(404, "LINE_NOT_FOUND", f"产线 {line} 尚无台账")
    if s.gate_mode(line) == "paused":
        raise APIError(
            409,
            "REVIEW_PAUSED",
            f"产线 {line} 核验处于暂停状态，不能执行全量核验",
        )
    run = s.verify_line(line)
    bad = [r for r in run["results"] if not r["ok"]]
    return {
        "run_id": run["run_id"],
        "record_seq": run["seq"],
        "line": line,
        "checked": len(run["results"]),
        "corrupt_count": len(bad),
        "retest_parts": [r["part"] for r in bad],
        "results": run["results"],
        "message": f"核验完成：{len(run['results'])} 件，{len(bad)} 件正文损坏须补测",
    }


@app.get(
    "/api/v1/retest-list",
    tags=["补测清单"],
    summary="全局须补测件号清单（跨产线）",
)
def retest_list_all(request: Request) -> dict[str, Any]:
    s = store_of(request)
    items = s.retest_items()
    return {"count": len(items), "items": items}


@app.get(
    "/api/v1/lines/{line}/retest-list",
    tags=["补测清单"],
    summary="指定产线须补测件号清单",
)
def retest_list_line(
    request: Request,
    line: str = Path(pattern=LINE_PATTERN),
) -> dict[str, Any]:
    s = store_of(request)
    items = s.retest_items(line)
    return {"line": line, "count": len(items), "parts": [i["part"] for i in items], "items": items}
