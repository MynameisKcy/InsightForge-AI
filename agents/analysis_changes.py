"""多轮分析与局部重算：白名单变更解析 + 版本条件复用/重算（C）。

支持变更（自然语言追问与界面操作共用校验）：
- filters: 修改筛选条件（重新查询与后续阶段）
- grain: year/quarter/month（缺少明细时重新查询，同期对齐，缺失桶标无数据、禁止补零）
- chart_type: line/bar/pie/area/scatter（仅图表，零 SQL，检查可用横轴）
- revert_to: 回到上一版/指定历史版本（重新检查读取权限，复用历史快照）
- export_format: 导出指定版本（复用该版本已发布报告与图表）
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import ROUND_HALF_UP, Decimal

from agents.analysis_facts import (
    PASS,
    CheckResult,
    Fact,
    _fmt_num,
    build_facts_and_checks,
    facts_to_models,
    render_fact_summary,
)
from agents.analysis_spec import AnalysisSpec, metric_expr_sql

_GRAINS = {"year", "quarter", "month"}
_CHART_ALIASES = {
    "折线图": "line",
    "折线": "line",
    "line": "line",
    "柱状图": "bar",
    "柱形图": "bar",
    "柱状": "bar",
    "bar": "bar",
    "饼图": "pie",
    "pie": "pie",
    "面积图": "area",
    "area": "area",
    "散点图": "scatter",
    "scatter": "scatter",
}
_CHART_TYPES = set(_CHART_ALIASES.values())
_EXPORT_FORMATS = {"md", "docx", "pdf", "html"}


class ChangeError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _get_db(user_id: str):
    from database.duckdb_manager import init_duckdb

    return init_duckdb(user_id=user_id)


def _lookup_revision(user_id: str, table: str) -> str:
    from agents.analysis_facts import lookup_dataset_revision

    return lookup_dataset_revision(user_id, table)


def _dataset_ok(user_id: str, dataset_id: str, table: str) -> bool:
    if table in ("", "transactions") and dataset_id in ("", "transactions"):
        return True
    try:
        from database.datasources_db import datasources_db

        for cand in (dataset_id, table):
            if cand and datasources_db.get_dataset(cand, owner_user_id=user_id):
                return True
    except Exception:
        return False
    return False


def version_dataset_accessible(user_id: str, version: dict) -> bool:
    """缓存复用/变更前重新检查版本关联数据源的读取权限。"""
    if not version.get("basis_available", True):
        return False
    spec = version.get("spec") or {}
    pairs: list[tuple[str, str]] = []
    t0 = str(spec.get("table") or "")
    d0 = str(spec.get("dataset_id") or t0)
    if t0 or d0:
        pairs.append((d0 or t0, t0 or d0))
    for fact in version.get("facts") or []:
        if not isinstance(fact, dict):
            continue
        ref = fact.get("source_ref") or {}
        if ref.get("basis_available") is False:
            return False
        t1 = str(ref.get("table") or "")
        d1 = str(ref.get("dataset_id") or t1)
        if t1 or d1:
            pairs.append((d1 or t1, t1 or d1))
    if not pairs:
        return True
    return all(_dataset_ok(user_id, d, t) for d, t in pairs)


def request_fingerprint(query: str, changes: list[dict]) -> str:
    """请求内容指纹：绑定原始追问与规范化变更项。"""
    payload = {"query": (query or "").strip(), "changes": changes}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_revision(user_id: str, spec: AnalysisSpec) -> str:
    """读取与发布前各校验一次：版本确定且未变化，否则拒绝跨请求复用。"""
    table = spec.table or spec.dataset_id
    if not spec.revision:
        raise ChangeError("基线版本缺少数据版本信息，禁止跨请求复用", 409)
    if not table or not _dataset_ok(user_id, spec.dataset_id or table, table):
        raise ChangeError("分析版本不可用（数据源不存在或无权访问）", 404)
    current = _lookup_revision(user_id, table)
    if current != spec.revision:
        raise ChangeError("数据版本已变化，请基于当前数据重新分析", 409)
    return current


# ── 变更白名单规范化 ──


def normalize_changes(raw) -> list[dict]:
    """把界面/API 传入的变更项规范化为白名单动作列表；未知项报错。"""
    if raw is None:
        return []
    items: list[dict] = []
    if isinstance(raw, dict):
        if "type" in raw:
            raw_list = [raw]
        else:
            raw_list = []
            for key, val in raw.items():
                raw_list.append({"type": key, "value": val})
    elif isinstance(raw, list):
        raw_list = raw
    else:
        raise ChangeError("变更项格式不正确", 400)

    for item in raw_list:
        if not isinstance(item, dict):
            raise ChangeError("变更项格式不正确", 400)
        typ = str(item.get("type") or "").strip()
        if typ in ("filter", "filters"):
            if "filters" in item:
                val = item.get("filters")
            elif "value" in item:
                val = item.get("value")
            else:
                val = [item]
            if isinstance(val, dict):
                val = [val]
            if not isinstance(val, list) or not val:
                raise ChangeError("filters 变更需要非空筛选列表", 400)
            normalized_filters = []
            for f in val:
                if not isinstance(f, dict):
                    raise ChangeError("filters 变更项格式不正确", 400)
                col = str(f.get("column") or "").strip()
                value = f.get("value")
                if not col or value is None or str(value).strip() == "":
                    raise ChangeError("筛选条件缺少 column 或 value", 400)
                normalized_filters.append({"column": col, "op": "=", "value": value})
            items.append({"type": "filters", "value": normalized_filters})
        elif typ == "grain":
            val = str(item.get("value") or item.get("grain") or "").strip()
            if val not in _GRAINS:
                raise ChangeError(f"不支持的聚合粒度: {val or '(空)'}", 400)
            items.append({"type": "grain", "value": val})
        elif typ in ("chart_type", "chart"):
            raw_val = item.get("value") or item.get("chart_type") or item.get("chart")
            val = _CHART_ALIASES.get(
                str(raw_val or "").strip().lower(), str(raw_val or "").strip().lower()
            )
            if val not in _CHART_TYPES:
                raise ChangeError(f"不支持的图表类型: {raw_val or '(空)'}", 400)
            items.append({"type": "chart_type", "value": val})
        elif typ in ("revert", "revert_to"):
            val = item.get("value") or item.get("to") or item.get("revert_to") or "previous"
            items.append({"type": "revert", "value": str(val)})
        elif typ in ("export", "export_format"):
            raw_val = item.get("value") or item.get("format") or item.get("export_format") or "md"
            val = str(raw_val).strip().lower().lstrip(".")
            if val not in _EXPORT_FORMATS:
                raise ChangeError(f"不支持的导出格式: {val or '(空)'}", 400)
            items.append({"type": "export", "value": val})
        else:
            raise ChangeError(f"不支持的变更项: {typ or '(空)'}", 400)
    return items


def parse_natural_change(query: str, base_version: dict) -> tuple[list[dict], str]:
    """把自然语言追问解析为白名单变更项（与界面操作共用变更校验）。"""
    q = (query or "").strip()
    if not q:
        return [], "缺少追问内容"
    spec = AnalysisSpec.from_dict(base_version.get("spec") or {})
    changes: list[dict] = []

    # 图表样式
    for alias, ctype in _CHART_ALIASES.items():
        if alias in q:
            # 避免 "换成折线图" 被后面的筛选/回退逻辑误判
            changes.append({"type": "chart_type", "value": ctype})
            break
    # 回退 / 导出
    if any(k in q for k in ("回到上一版", "回退", "回到上版")):
        changes.append({"type": "revert", "value": "previous"})
    if "导出" in q:
        fmt = "md"
        low = q.lower()
        for cand in ("docx", "pdf", "html"):
            if cand in low:
                fmt = cand
                break
        if "word" in low:
            fmt = "docx"
        if "markdown" in low or "md" in low.split():
            fmt = "md"
        changes.append({"type": "export", "value": fmt})
    # 聚合粒度
    if any(k in q for k in ("按季度", "各季度", "分季度", "季度")):
        changes.append({"type": "grain", "value": "quarter"})
    elif any(k in q for k in ("按月", "各月", "分月", "月份")):
        changes.append({"type": "grain", "value": "month"})
    elif any(k in q for k in ("按年", "年度")):
        changes.append({"type": "grain", "value": "year"})
    # 筛选条件：只看X / 筛选X / 换成X（非图表）
    m = re.search(r"(?:只看|筛选|只要|改成只(?:看|保留)?)\s*([^\s，。？?]+)", q)
    if not m:
        m = re.search(r"换成([^\s，。？?]+)", q)
    if m:
        val = m.group(1).strip()
        if val not in _CHART_ALIASES:
            col = ""
            for f in spec.filters or []:
                if f.get("column"):
                    col = str(f["column"])
                    break
            if not col:
                # 从维度字段（group）推断
                facts = base_version.get("facts") or []
                for fact in facts:
                    group = fact.get("group") or {}
                    if group:
                        col = next(iter(group.keys()))
                        break
            if not col:
                return [], "无法确定筛选列，请明确要筛选的字段。"
            base_filters = [dict(f) for f in (spec.filters or [])]
            replaced = False
            for f in base_filters:
                if f.get("column") == col:
                    f["value"] = val
                    replaced = True
            if not replaced:
                base_filters.append({"column": col, "op": "=", "value": val})
            changes.append({"type": "filters", "value": base_filters})
    if not changes:
        return (
            [],
            "暂不支持该变更，请尝试：只看某地区 / 按季度看 / 换成折线图 / 导出 / 回到上一版。",
        )
    try:
        return normalize_changes(changes), ""
    except ChangeError as e:
        return [], e.message


# ── 分桶查询与摘要（按季度/按月，缺失桶标无数据，禁止补零）──


def _bucket_bounds(year: int, bucket: int, grain: str) -> tuple[str, str]:
    if grain == "quarter":
        start_month = (bucket - 1) * 3 + 1
        end_month = start_month + 3
    else:
        start_month = bucket
        end_month = bucket + 1
    start = f"{year}-{start_month:02d}-01"
    if end_month > 12:
        end = f"{year + 1}-01-01"
    else:
        end = f"{year}-{end_month:02d}-01"
    return start, end


def _bucket_label(year: int, bucket: int, grain: str) -> str:
    return f"{year} Q{bucket}" if grain == "quarter" else f"{year}-{bucket:02d}"


def _agg_func(aggregation: str, expr: str) -> str:
    if aggregation == "count":
        return "COUNT(*)"
    return f"{aggregation.upper()}({expr})"


def _filter_where(spec: AnalysisSpec, col_names: list[str]) -> str:
    from database.safety import safe_ident

    parts = []
    for f in spec.filters or []:
        col = f.get("column")
        if col not in col_names:
            raise ChangeError(f"筛选列不存在: {col}", 400)
        val = str(f.get("value", "")).replace("'", "''")
        parts.append(f"{safe_ident(col)} = '{val}'")
    return " AND ".join(parts)


def _build_bucket_sql(spec: AnalysisSpec, col_names: list[str], table: str) -> str:
    from database.safety import safe_ident

    date_col = spec.period_column
    if date_col not in col_names:
        raise ChangeError(f"日期列不存在: {date_col}", 400)
    expr = metric_expr_sql(spec, col_names)
    year = spec.year or int(str(spec.period_start)[:4])
    bucket_expr = (
        ("EXTRACT(QUARTER FROM " if spec.grain == "quarter" else "EXTRACT(MONTH FROM ")
        + safe_ident(date_col)
        + ")"
    )
    where = []
    fsql = _filter_where(spec, col_names)
    if fsql:
        where.append(fsql)
    if spec.comparison == "yoy":
        start = f"{year - 1}-01-01"
    else:
        start = spec.period_start
    where.append(
        f"{safe_ident(date_col)} >= '{start}' AND {safe_ident(date_col)} < '{spec.period_end}'"
    )
    return (
        f"SELECT CAST(EXTRACT(YEAR FROM {safe_ident(date_col)}) AS INTEGER) AS year, "
        f"CAST({bucket_expr} AS INTEGER) AS bucket, "
        f"{_agg_func(spec.aggregation, expr)} AS value "
        f"FROM {safe_ident(table)} WHERE " + " AND ".join(where) + " GROUP BY 1, 2 ORDER BY 1, 2"
    )


def _decimal_or_none(v):
    if v is None:
        return None
    import math

    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    try:
        d = Decimal(str(v))
        return None if d.is_nan() else d
    except Exception:
        return None


def _build_bucket_facts_and_summary(
    spec: AnalysisSpec, db, table: str, col_names: list[str]
) -> tuple[list[Fact], list[CheckResult], dict]:
    sql = _build_bucket_sql(spec, col_names, table)
    df = db.query_df(sql)
    values: dict[tuple[int, int], Decimal | None] = {}
    for _, row in df.iterrows():
        try:
            y, b = int(row["year"]), int(row["bucket"])
        except Exception:
            continue
        values[(y, b)] = _decimal_or_none(row["value"])
    year = spec.year or int(str(spec.period_start)[:4])
    years = [year, year - 1] if spec.comparison == "yoy" else [year]
    grain = spec.grain
    bucket_count = 4 if grain == "quarter" else 12
    label = spec.metric_label or spec.metric
    group = {str(f.get("column")): f.get("value") for f in spec.filters or []}
    digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()[:16]
    facts: list[Fact] = []
    for y in years:
        for b in range(1, bucket_count + 1):
            start, end = _bucket_bounds(y, b, grain)
            val = values.get((y, b))
            facts.append(
                Fact(
                    id=f"fact_{y}_{'q' if grain == 'quarter' else 'm'}{b}",
                    metric=label,
                    value=val,
                    unit=spec.unit,
                    period={"start": start, "end": end, "year": y, "bucket": b, "grain": grain},
                    group=group,
                    formula_id=spec.aggregation,
                    input_ids=[],
                    source_ref={
                        "dataset_id": spec.dataset_id,
                        "table": table,
                        "revision": spec.revision,
                        "column": spec.metric if not spec.metric_expr else spec.metric_expr,
                        "metric_label": label,
                        "filters": spec.filters or [],
                        "date_column": spec.period_column,
                        "aggregation": spec.aggregation,
                        "granularity": grain,
                        "query_digest": digest,
                        "formula": f"{spec.aggregation.upper()} BY {grain.upper()}",
                    },
                )
            )
    checks = [
        CheckResult(
            "recompute_pass",
            "recompute",
            PASS,
            [f"fact_{year}_{'q' if grain == 'quarter' else 'm'}1"],
            f"按{'季度' if grain == 'quarter' else '月份'}重新查询并完成同期对齐；"
            "缺失桶标记为无数据（不补零）",
            "",
            0,
        )
    ]
    summary = _render_bucket_summary(spec, facts)
    return facts, checks, summary


def _render_bucket_summary(spec: AnalysisSpec, facts: list[Fact]) -> dict:
    by_id = {f.id: f for f in facts}
    grain = spec.grain
    year = spec.year or int(str(spec.period_start)[:4])
    label = spec.metric_label or spec.metric
    prefix_vals = [str(f.get("value")) for f in spec.filters or []]
    prefix = (" ".join(prefix_vals) + " ") if prefix_vals else ""
    bucket_count = 4 if grain == "quarter" else 12
    unit = spec.unit
    unit_suffix = f" {unit}" if unit and unit != "%" else ""
    prefix_id = "q" if grain == "quarter" else "m"

    def fmt_val(v):
        if v is None:
            return "无数据"
        return f"{_fmt_num(v, unit)}{unit_suffix}"

    segments = []
    displays = []
    for b in range(1, bucket_count + 1):
        cur = by_id.get(f"fact_{year}_{prefix_id}{b}")
        cur_val = (
            None if cur is None else Decimal(str(cur.value)) if cur.value is not None else None
        )
        blabel = f"Q{b}" if grain == "quarter" else f"{b}月"
        if cur is not None:
            displays.append({**_fact_display(cur), "bucket": b})
        if spec.comparison == "yoy":
            prior = by_id.get(f"fact_{year - 1}_{prefix_id}{b}")
            prior_val = None if prior is None or prior.value is None else Decimal(str(prior.value))
            if prior is not None:
                displays.append({**_fact_display(prior), "bucket": b})
            cur_txt = fmt_val(cur_val)
            prior_txt = fmt_val(prior_val)
            if cur_val is None:
                seg = f"{blabel} 无数据（{year - 1} 年同期 {prior_txt}，无法计算同比）"
            elif prior_val is None:
                seg = f"{blabel} 为 {cur_txt}（{year - 1} 年同期 无数据，无法计算同比）"
            elif prior_val == 0:
                seg = f"{blabel} 为 {cur_txt}（{year - 1} 年同期 {prior_txt}，同期为零，无法计算同比）"
            elif prior_val < 0:
                delta = cur_val - prior_val
                delta_txt = f"{_fmt_num(delta, unit)}{unit_suffix}"
                seg = (
                    f"{blabel} 为 {cur_txt}（{year - 1} 年同期 {prior_txt}，"
                    f"同期基数为负，金额差 {delta_txt}，请确认口径）"
                )
            else:
                yoy_val = ((cur_val - prior_val) / prior_val * Decimal(100)).quantize(
                    Decimal("0.1"), rounding=ROUND_HALF_UP
                )
                seg = f"{blabel} 为 {cur_txt}（{year - 1} 年同期 {prior_txt}，同比增长 {yoy_val}%）"
        else:
            seg = f"{blabel} 为 {fmt_val(cur_val)}"
        segments.append(seg)
    grain_word = "季度" if grain == "quarter" else "月份"
    text = f"{prefix}{year} 年{label}按{grain_word}：" + "；".join(segments) + "。"
    # 摘要事实列表：标注 verified；缺失值为 None 仍可展示"无数据"
    summary_facts = []
    for f in facts:
        d = _fact_display(f)
        summary_facts.append(d)
    return {
        "text": text,
        "facts": summary_facts,
        "verified": True,
        "grain": grain,
    }


def _fact_display(fact: Fact) -> dict:
    val = None if fact.value is None else Decimal(str(fact.value))
    if val is None:
        text = "无数据"
    else:
        text = _fmt_num(val, fact.unit)
        if fact.unit and fact.unit != "%":
            text = f"{text} {fact.unit}"
    return {
        "fact_id": fact.id,
        "metric": fact.metric,
        "value": None if val is None else str(val),
        "display": text,
        "unit": fact.unit,
        "period": fact.period,
        "group": fact.group,
        "formula_id": fact.formula_id,
        "verified": True,
    }


# ── 变更应用（纯计算，版本提交由调用方串行校验）──


def _chart_axis_available(spec: AnalysisSpec, facts: list[Fact]) -> tuple[bool, str]:
    if facts:
        if any((f.period or {}).get("start") or (f.period or {}).get("year") for f in facts):
            return True, "period"
        if any(f.group for f in facts):
            return True, "group"
        if len({(f.formula_id, str(f.period)) for f in facts}) >= 2:
            return True, "period"
    return False, ""


def apply_version_changes(user_id: str, base_version: dict, changes: list[dict]) -> dict:
    """计算变更后的新版本内容（不写版本）；返回 {spec,facts,checks,view,summary,recomputed,...}。"""
    types = [c["type"] for c in changes]
    base_spec_dict = base_version.get("spec") or {}
    base_facts = base_version.get("facts") or []
    base_checks = base_version.get("checks") or []
    base_view = dict(base_version.get("view") or {})

    if types == ["revert"]:
        return _apply_revert(user_id, base_version, changes[0]["value"])
    if types == ["export"]:
        markdown = (
            base_view.get("report_markdown")
            or (base_view.get("fact_summary") or {}).get("text")
            or ""
        )
        if not markdown:
            raise ChangeError("该版本没有可导出的报告内容", 409)
        spec = AnalysisSpec.from_dict(base_spec_dict)
        if spec.revision:
            validate_revision(user_id, spec)
        return {
            "no_version": True,
            "version_id": base_version["id"],
            "parent_id": base_version.get("parent_id", ""),
            "summary": base_view.get("fact_summary")
            or {"text": markdown, "facts": [], "verified": False},
            "export": {
                "version_id": base_version["id"],
                "format": changes[0]["value"],
                "title": base_view.get("title") or "分析报告",
                "markdown": markdown,
            },
            "recomputed": {"sql_queries": 0, "report_generated": False},
        }
    if "revert" in types or "export" in types:
        raise ChangeError("回退/导出不能与其他变更混用", 400)

    spec = AnalysisSpec.from_dict(base_spec_dict)
    if not spec.metric or not spec.period:
        raise ChangeError("基线版本缺少有效口径，无法变更", 409)
    table = spec.table or spec.dataset_id

    # 1) 先做读取前校验（数据源权限 + 数据版本）
    validate_revision(user_id, spec)

    new_spec = AnalysisSpec.from_dict(base_spec_dict)
    chart_type = None
    for c in changes:
        if c["type"] == "grain":
            new_spec.grain = c["value"]
        elif c["type"] == "filters":
            new_spec.filters = c["value"]
        elif c["type"] == "chart_type":
            chart_type = c["value"]

    spec_changed = new_spec.grain != spec.grain or new_spec.filters != spec.filters
    if not spec_changed:
        # 仅图表样式变更：零 SQL，不生成报告；检查是否有可用横轴
        available, axis = _chart_axis_available(new_spec, facts_to_models(base_facts))
        if not available:
            raise ChangeError("当前版本缺少可用横轴，无法切换图表", 409)
        view = dict(base_view)
        view["chart"] = {
            "type": chart_type or (base_view.get("chart") or {}).get("type") or "line",
            "x_axis": axis,
            "available": True,
        }
        summary = base_view.get("fact_summary") or render_fact_summary(
            new_spec, facts_to_models(base_facts)
        )
        return {
            "spec": new_spec.to_dict(),
            "facts": base_facts,
            "checks": base_checks,
            "view": view,
            "summary": summary,
            "recomputed": {"sql_queries": 0, "report_generated": False},
            "chart": view["chart"],
        }

    # 2) 需要重算：取数（一次只读查询）→ 对齐/校验 → 渲染
    db = _get_db(user_id)
    from database.safety import safe_ident

    col_names = [r[0] for r in db.execute_fetchall(f"DESCRIBE {safe_ident(table)}")]
    recomputed = {"sql_queries": 1, "report_generated": True}
    if new_spec.grain in ("quarter", "month"):
        facts, checks, summary = _build_bucket_facts_and_summary(new_spec, db, table, col_names)
        checks_dicts = [c.to_dict() for c in checks]
    else:
        verdict = build_facts_and_checks(
            new_spec, db=db, table=table, col_names=col_names, enforce=False
        )
        if verdict.get("blocked"):
            raise ChangeError("新口径校验存在冲突，无法生成版本", 409)
        facts = verdict.get("facts") or []
        checks_dicts = verdict.get("checks") or []
        summary = verdict.get("summary") or {}
        if not summary.get("text"):
            raise ChangeError("新口径未产生可展示结果", 409)
    if not summary.get("verified", True):
        summary = {**summary, "verified": False}
    else:
        summary = {**summary, "verified": True}
    # 3) 内部发布前再校验一次数据版本 / 权限
    validate_revision(user_id, new_spec)
    view = dict(base_view)
    view["report_markdown"] = summary.get("text", "")
    view["fact_summary"] = summary
    view["verified"] = True
    if chart_type or "chart" not in view:
        available, axis = _chart_axis_available(new_spec, facts_to_models(facts))
        view["chart"] = {
            "type": chart_type or (view.get("chart") or {}).get("type") or "line",
            "x_axis": (
                "quarter"
                if new_spec.grain == "quarter"
                else "month"
                if new_spec.grain == "month"
                else axis
            ),
            "available": available,
        }
    elif chart_type:
        view["chart"] = {**(view.get("chart") or {}), "type": chart_type}
    return {
        "spec": new_spec.to_dict(),
        "facts": [f.to_dict() for f in facts],
        "checks": checks_dicts,
        "view": view,
        "summary": summary,
        "recomputed": recomputed,
        "chart": view.get("chart"),
    }


def _apply_revert(user_id: str, base_version: dict, target: str) -> dict:
    from memory import version_store

    base_spec = base_version.get("spec") or {}
    if target in ("previous", "上一版", "上一版本"):
        target_id = base_version.get("parent_id") or ""
        if not target_id:
            raise ChangeError("没有可回退的上一版", 409)
    else:
        target_id = target
    if target_id == base_version.get("id"):
        raise ChangeError("回退目标不能是当前版本", 400)
    target_version = version_store.get_version(user_id, target_id)
    if target_version is None or (
        target_version.get("session_id") != base_version.get("session_id")
    ):
        raise ChangeError("历史版本不存在或无权访问", 404)
    # 回到历史版本：重新检查数据集读取权限（允许旧数据版本快照，但数据源必须仍存在）
    spec = AnalysisSpec.from_dict(target_version.get("spec") or {})
    table = spec.table or spec.dataset_id or (base_spec.get("table") or "")
    dataset_id = spec.dataset_id or table
    if table and not _dataset_ok(user_id, dataset_id, table):
        raise ChangeError("历史版本的数据源已删除或无权访问", 404)
    view = dict(target_version.get("view") or {})
    target_rev = spec.revision or (
        ((target_version.get("facts") or [{}])[0].get("source_ref") or {}).get("revision", "")
    )
    view["reverted_from"] = target_id
    view["data_version"] = target_rev
    summary = view.get("fact_summary") or {"text": "", "facts": [], "verified": False}
    return {
        "spec": target_version.get("spec") or {},
        "facts": target_version.get("facts") or [],
        "checks": target_version.get("checks") or [],
        "view": view,
        "summary": summary,
        "recomputed": {"sql_queries": 0, "report_generated": False},
        "reverted_from": target_id,
        "data_version": target_rev,
    }
