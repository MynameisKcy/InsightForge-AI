"""数据分析与报告导出：/api/analysis（ADR-0001 已弃用）、/api/report/export。"""
import os
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse

from api import deps
from api.admission import require_model_access
from api.auth import require_auth
from api.errors import error_response
from api.serialization import _normalize_paths, _sanitize_result
from utils.logger_handler import logger
from utils.report_paths import WEB_REPORTS_PREFIX, is_chart_artifact, owned_artifact

router = APIRouter()

_EXPORT_FORMATS = {"md", "docx", "pdf", "html"}


_ARTIFACT_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


@router.get(WEB_REPORTS_PREFIX + "/{artifact:path}")
def download_artifact(artifact: str, user=Depends(require_auth)):
    path = owned_artifact(f"{WEB_REPORTS_PREFIX}/{artifact}", user["user_id"])
    if path is None:
        return error_response("文件不存在", 404)
    if is_chart_artifact(path):
        headers = dict(_ARTIFACT_HEADERS)
        if path.suffix == ".html":
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob:; "
                "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
                "worker-src blob:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            )
        return FileResponse(path, headers=headers)
    return FileResponse(path, filename=path.name, headers=_ARTIFACT_HEADERS)


@router.post("/api/analysis")
async def api_analysis(request: Request, user=Depends(require_model_access)):
    """数据分析：同步返回 JSON（带记忆管理）。"""
    body = await request.json()
    query = body.get("query", "").strip()
    if not query:
        return error_response("query is required", 400)

    user_id = user["user_id"]
    session_id = body.get("session_id", "").strip()
    # ── 会话管理 + Session Memory（括号入口收口于 deps.begin_memory_turn）──
    turn, err = deps.begin_memory_turn(user_id, session_id, query)
    if turn is None:
        return error_response(err, 404)
    session_id = turn.session_id

    try:
        analyst = deps._get_planner_agent(user_id)
        result = analyst.run({"query": query, "user_id": user_id, "session_id": session_id})

        # 将分析结果摘要存入记忆
        report = result.get("report", {})
        summary_text = report.get("markdown", str(result.get("title", "")))
        if summary_text:
            deps._get_memory_service(user_id).end_turn(
                user_id, session_id, query, f"[分析结果] {summary_text[:500]}",
            )

        # 序列化时处理非 JSON 兼容类型 + 转换图表路径为 Web 可访问
        result = _sanitize_result(result)
        result = _normalize_paths(result)
        return JSONResponse(content=result)
    except Exception as e:
        logger.error("请求处理失败 %s", type(e).__name__)
        return error_response("请求处理失败，请稍后重试", 500)


@router.post("/api/report/export")
async def api_export_report(request: Request, user=Depends(require_auth)):
    """导出报告为 Word/Markdown/PDF/HTML。

    入参 JSON: {"markdown": str, "title": str, "format": "md"|"docx"|"pdf"|"html"}
    返回 FileResponse 触发浏览器下载。
    """
    body = await request.json()
    markdown = body.get("markdown", "")
    title = body.get("title", "数据分析报告") or "数据分析报告"
    fmt = (body.get("format", "") or "").lower().strip()

    if not markdown.strip():
        return error_response("No markdown content", 400)
    if fmt not in _EXPORT_FORMATS:
        return error_response(f"Unsupported format: {fmt}", 400)

    try:
        from agents.export_agent import ExportAgent
        # user_id 必传：Agent 的 LLM 按用户解析（网页设置 > .env），
        # 不传则钉死 .env 默认模型（免费额度耗尽时 403）
        result = ExportAgent(user_id=user["user_id"]).run({
            "markdown": markdown,
            "title": title,
            "formats": [fmt],
        })
        files = result.get("files", [])
        if not files:
            errs = result.get("errors", [])
            msg = errs[0] if errs else f"{fmt} export produced no file"
            return error_response(msg, 502)
        fpath = files[0]["path"]
        if not os.path.exists(fpath):
            return error_response("Export file missing", 502)
        # 浏览器下载文件名（FileResponse 的 filename 参数会自动生成
        # RFC 5987 filename*=UTF-8''... 头，正确处理中文等非 ASCII 文件名；
        # 不手写 Content-Disposition 以免 latin-1 编码失败）
        download_title = re.sub(r"[^\w -]", "", title)[:64].strip() or "报告"
        download_name = f"{download_title}.{fmt}"
        return FileResponse(fpath, filename=download_name, headers=_ARTIFACT_HEADERS)
    except Exception as e:
        logger.error("请求处理失败 %s", type(e).__name__)
        return error_response("请求处理失败，请稍后重试", 500)
