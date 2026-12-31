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
from memory.version_store import (
    create_version,
    current_version,
    get_change_request,
    get_version,
    invalidate_dataset,
    record_version_from_result,
    save_change_request,
    session_lock,
)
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
    """数据分析：同步返回 JSON（带记忆管理 + 可选版本引用）。"""
    body = await request.json()
    query = body.get("query", "").strip()
    if not query:
        return error_response("query is required", 400)

    user_id = user["user_id"]
    session_id = body.get("session_id", "").strip()
    base_version_id = (body.get("version_id") or "").strip()
    if base_version_id:
        base_version = get_version(user_id, base_version_id)
        # 越权与不存在统一 404；若指定会话则必须与版本会话一致
        if base_version is None:
            return error_response("分析版本不存在", 404)
        if session_id and session_id != base_version.get("session_id"):
            return error_response("分析版本不存在", 404)
        if not session_id:
            session_id = base_version.get("session_id", "")
    # ── 会话管理 + Session Memory（括号入口收口于 deps.begin_memory_turn）──
    turn, err = deps.begin_memory_turn(user_id, session_id, query)
    if turn is None:
        return error_response(err, 404)
    session_id = turn.session_id

    try:
        analyst = deps._get_planner_agent(user_id)
        result = analyst.run(
            {
                "query": query,
                "user_id": user_id,
                "session_id": session_id,
                "base_version_id": base_version_id,
            }
        )

        # 检查最终输出后再发布版本（失败任务沿用原错误与恢复流程，不发布版本）
        if result.get("success"):
            try:
                version = record_version_from_result(
                    user_id, session_id, result, parent_id=base_version_id
                )
                result["version_id"] = version["id"]
                result["version"] = {
                    "id": version["id"],
                    "parent_id": version["parent_id"],
                    "created_at": version["created_at"],
                    "basis_available": True,
                }
            except Exception as e:
                logger.warning("分析版本保存失败: %s", type(e).__name__)

        # 将分析结果摘要存入记忆
        report = result.get("report", {})
        summary_text = report.get("markdown", str(result.get("title", "")))
        if summary_text:
            deps._get_memory_service(user_id).end_turn(
                user_id,
                session_id,
                query,
                f"[分析结果] {summary_text[:500]}",
            )

        # 序列化时处理非 JSON 兼容类型 + 转换图表路径为 Web 可访问
        result = _sanitize_result(result)
        result = _normalize_paths(result)
        return JSONResponse(content=result)
    except Exception as e:
        logger.error("请求处理失败 %s", type(e).__name__)
        return error_response("请求处理失败，请稍后重试", 500)


@router.post("/api/analysis/versions/{version_id}/changes")
async def api_version_changes(version_id: str, request: Request, user=Depends(require_auth)):
    """多轮变更：白名单变更项 + request_id 幂等 + 基线过期 409 + 迟到结果不推进版本。"""
    from agents.analysis_changes import (
        ChangeError,
        apply_version_changes,
        normalize_changes,
        parse_natural_change,
        request_fingerprint,
        validate_revision,
        version_dataset_accessible,
    )
    from agents.analysis_spec import AnalysisSpec

    body = await request.json()
    user_id = user["user_id"]
    request_id = str(body.get("request_id") or "").strip()
    if not request_id:
        return error_response("request_id is required", 400)
    if len(request_id) > 128:
        return error_response("request_id 过长", 400)

    # 先加载并校验基线版本/会话/数据权限，再允许命中幂等缓存
    base = get_version(user_id, version_id)
    if base is None:
        return error_response("分析版本不存在", 404)
    session_id = str(body.get("session_id") or "").strip()
    if session_id and session_id != base.get("session_id"):
        return error_response("分析版本不存在", 404)
    session_id = base.get("session_id") or session_id
    base_version_id = str(body.get("base_version_id") or version_id).strip()
    if base_version_id != base["id"]:
        return error_response("基线版本不匹配", 409)
    if not version_dataset_accessible(user_id, base):
        return error_response("分析版本不存在或不可用", 404)

    raw_query = str(body.get("query") or "")
    raw_changes = body.get("changes")
    if raw_changes is None and body.get("query"):
        changes, clarification = parse_natural_change(raw_query, base)
        if clarification:
            return error_response(clarification, 400)
    else:
        try:
            changes = normalize_changes(raw_changes)
        except ChangeError as e:
            return error_response(e.message, e.status_code)
        if not changes:
            return error_response("缺少变更项", 400)
    fingerprint = request_fingerprint(raw_query, changes)

    # 重复 request_id 返回已有结果：绑定 用户/会话/基线版本/请求内容
    existing = get_change_request(
        user_id,
        request_id,
        session_id=session_id,
        base_version_id=base["id"],
        request_fingerprint=fingerprint,
    )
    if existing is not None:
        resp = dict(existing)
        resp["reused"] = True
        return JSONResponse(content=resp)

    # 基线过期：会话当前版本已推进 → 409，提示选当前版本或从历史版本另开分支
    latest = current_version(user_id, session_id)
    if latest is None or latest["id"] != base["id"]:
        return error_response("基线已过期，请选择当前版本或从历史版本另开分支", 409)

    try:
        outcome = apply_version_changes(user_id, base, changes)
    except ChangeError as e:
        return error_response(e.message, e.status_code)
    except Exception as e:
        logger.error("变更处理失败 %s", type(e).__name__)
        return error_response("变更处理失败，请稍后重试", 500)

    if outcome.get("no_version"):
        resp = {
            "success": True,
            "request_id": request_id,
            "reused": False,
            "version_id": outcome["version_id"],
            "parent_id": outcome.get("parent_id", ""),
            "session_id": session_id,
            "export": outcome["export"],
            "summary": outcome["summary"],
            "recomputed": outcome["recomputed"],
        }
        with session_lock(user_id, session_id):
            base_now = get_version(user_id, base["id"])
            if base_now is None:
                return error_response("基线版本已删除，拒绝发布", 409)
            if not version_dataset_accessible(user_id, base_now):
                return error_response("分析版本不存在或不可用", 404)
            save_change_request(
                user_id,
                request_id,
                resp,
                session_id=session_id,
                base_version_id=base["id"],
                request_fingerprint=fingerprint,
            )
        return JSONResponse(content=resp)

    # 删除与发布共用会话锁；基线版本消失或会话被删除时拒绝发布
    with session_lock(user_id, session_id):
        base_now = get_version(user_id, base["id"])
        if base_now is None:
            return error_response("基线版本已删除，拒绝发布", 409)
        if not version_dataset_accessible(user_id, base_now):
            return error_response("分析版本不存在或不可用", 404)
        # 迟到结果：计算期间其他请求已推进当前版本 → 不创建、不覆盖
        latest2 = current_version(user_id, session_id)
        if latest2 is None or latest2["id"] != base["id"]:
            return error_response("基线已过期，请选择当前版本或从历史版本另开分支", 409)
        # 发布前再次校验数据版本（读取前校验已在 apply 内完成）
        try:
            validate_revision(user_id, AnalysisSpec.from_dict(outcome["spec"]))
        except ChangeError as e:
            return error_response(e.message, e.status_code)
        version = create_version(
            owner=user_id,
            session_id=session_id,
            task_id=base.get("task_id", ""),
            spec=outcome["spec"],
            facts=outcome["facts"],
            checks=outcome["checks"],
            view=outcome["view"],
            parent_id=base["id"],
        )
        resp = {
            "success": True,
            "request_id": request_id,
            "reused": False,
            "version_id": version["id"],
            "parent_id": base["id"],
            "session_id": session_id,
            "spec": outcome["spec"],
            "facts": outcome["facts"],
            "checks": outcome["checks"],
            "view": outcome["view"],
            "summary": outcome["summary"],
            "fact_summary": outcome["summary"],
            "recomputed": outcome["recomputed"],
        }
        if outcome.get("chart"):
            resp["chart"] = outcome["chart"]
        if outcome.get("reverted_from"):
            resp["reverted_from"] = outcome["reverted_from"]
            resp["data_version"] = outcome.get("data_version", "")
        save_change_request(
            user_id,
            request_id,
            resp,
            session_id=session_id,
            base_version_id=base["id"],
            request_fingerprint=fingerprint,
        )
        return JSONResponse(content=resp)


@router.get("/api/analysis/versions/{version_id}/facts/{fact_id}")
def api_fact_basis(version_id: str, fact_id: str, request: Request, user=Depends(require_auth)):
    """查看依据：按当前用户/会话/版本/数据集权限联合读取；越权与不存在统一 404。"""
    user_id = user["user_id"]
    version = get_version(user_id, version_id)
    if version is None:
        return error_response("依据不存在", 404)
    if not version.get("basis_available", True):
        return error_response("依据不存在", 404)
    session_id = request.query_params.get("session_id", "")
    if session_id and session_id != version.get("session_id"):
        return error_response("依据不存在", 404)
    facts = version.get("facts") or []
    fact = next((f for f in facts if isinstance(f, dict) and f.get("id") == fact_id), None)
    if fact is None:
        return error_response("依据不存在", 404)
    source_ref = fact.get("source_ref") or {}
    if source_ref.get("basis_available") is False:
        return error_response("依据不存在", 404)

    spec = version.get("spec") or {}
    table = (
        source_ref.get("table")
        or spec.get("table")
        or source_ref.get("dataset_id")
        or spec.get("dataset_id")
        or ""
    )
    dataset_id = source_ref.get("dataset_id") or spec.get("dataset_id") or table
    ds = None
    try:
        from database.datasources_db import datasources_db

        for cand in (dataset_id, table):
            if cand:
                ds = datasources_db.get_dataset(cand, owner_user_id=user_id)
                if ds is not None:
                    break
    except Exception:
        ds = None
    # 数据源已删除或越权：清除关联依据并统一 404（静态内置 transactions 无需元数据）
    static_builtin = table in ("", "transactions") and dataset_id in ("", "transactions")
    if ds is None and not static_builtin:
        try:
            invalidate_dataset(user_id, dataset_id, table)
        except Exception:
            pass
        return error_response("依据不存在", 404)

    from agents.analysis_facts import render_fact_basis

    basis = render_fact_basis(spec, facts, fact_id)
    if basis is None:
        return error_response("依据不存在", 404)
    return JSONResponse(
        content={
            "success": True,
            "version_id": version["id"],
            "fact_id": fact_id,
            "basis_text": basis["basis_text"],
            "formula": basis["formula"],
            "fact": basis["fact"],
            "inputs": basis["inputs"],
            "spec": spec,
            "checks": version.get("checks") or [],
            "data_version": source_ref.get("revision") or spec.get("revision") or "",
            "query_time": version.get("created_at") or "",
            "dataset": {
                "name": (ds or {}).get("name") or table,
                "display_name": (ds or {}).get("display_name") or table,
                "revision": (ds or {}).get("revision") or source_ref.get("revision") or "",
            },
        }
    )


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
        result = ExportAgent(user_id=user["user_id"]).run(
            {
                "markdown": markdown,
                "title": title,
                "formats": [fmt],
            }
        )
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
