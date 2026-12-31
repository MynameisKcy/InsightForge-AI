"""事实（Fact）、校验结果（CheckResult）、版本（AnalysisVersion）与有限纠错。

核心规则：
- 原始精度用 Decimal 保存，展示时才按口径舍入；
- 独立复算模板最多一次只读查询，只验证已选口径下的计算；
- 校验状态区分 pass / conflict / unverifiable，跳过不算通过；
- 冲突默认旁路记录（enforce=False），启用拦截时阻止对应事实发布。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_UP, Decimal

import sqlglot
from sqlglot import exp

from agents.analysis_spec import (
    AnalysisSpec,
    build_spec_query,
)

PASS = "pass"
CONFLICT = "conflict"
UNVERIFIABLE = "unverifiable"


@dataclass
class Fact:
    id: str
    metric: str
    value: Decimal | str | None
    unit: str = ""
    period: dict = field(default_factory=dict)
    group: dict = field(default_factory=dict)
    formula_id: str = ""
    input_ids: list[str] = field(default_factory=list)
    source_ref: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["value"] = None if self.value is None else str(self.value)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> Fact:
        data = dict(data)
        v = data.get("value")
        if v is not None:
            try:
                data["value"] = Decimal(str(v))
            except Exception:
                data["value"] = v
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class CheckResult:
    code: str
    scope: str
    status: str
    fact_ids: list[str] = field(default_factory=list)
    reason: str = ""
    repair_target: str = ""
    attempt: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AnalysisVersion:
    id: str
    parent_id: str = ""
    session_id: str = ""
    task_id: str = ""
    spec: dict = field(default_factory=dict)
    facts: list[dict] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    view: dict = field(default_factory=dict)
    created_at: str = ""
    # 存储层归属（最小字段之外的持久化需要）
    user_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> AnalysisVersion:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


# ── 数值工具 ──

def _to_decimal(v) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        if v.is_nan() or v.is_infinite():
            return None
        return v
    if isinstance(v, float):
        import math
        if math.isnan(v) or math.isinf(v):
            return None
    try:
        d = Decimal(str(v))
        if d.is_nan() or d.is_infinite():
            return None
        return d
    except Exception:
        return None


def _num_close(a: float, b: float, *, abs_tol: float = 0.005) -> bool:
    return abs(float(a) - float(b)) <= max(abs_tol, abs(float(b)) * 1e-6) + 1e-9


def _lit_value(node):
    """从字面量 / CAST 字面量提取字符串值。"""
    if node is None:
        return None
    if isinstance(node, exp.Literal):
        return str(node.this)
    if isinstance(node, exp.Cast):
        return _lit_value(node.this)
    if isinstance(node, exp.Paren):
        return _lit_value(node.this)
    return None


def _collect_eq_pairs(node) -> list[tuple[str, str]]:
    pairs = []
    for eq in node.find_all(exp.EQ):
        left, right = eq.left, eq.right
        if isinstance(left, (exp.Column, exp.Identifier)) and _lit_value(right) is not None:
            name = left.name if hasattr(left, "name") else left.this
            pairs.append((str(name), str(_lit_value(right))))
        elif isinstance(right, (exp.Column, exp.Identifier)) and _lit_value(left) is not None:
            name = right.name if hasattr(right, "name") else right.this
            pairs.append((str(name), str(_lit_value(left))))
    return pairs


# ── SQL 语义校验（AST + 日期边界/粒度检查）──

def verify_sql_with_spec(sql: str, spec: AnalysisSpec, col_names: list[str] | None = None,
                         attempt: int = 0) -> list[CheckResult]:
    """将受支持的 SQL AST 与已确认口径逐项比对；无法判等时标 unverifiable。"""
    checks: list[CheckResult] = []
    sql = (sql or "").strip()
    if not sql:
        return [CheckResult("sql_empty", "sql", CONFLICT, [], "SQL 为空", "sql", attempt)]
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except Exception as e:
        return [CheckResult("sql_parse_error", "sql", UNVERIFIABLE, [],
                            f"SQL 无法解析，不能判等: {type(e).__name__}", "", attempt)]
    where = tree.find(exp.Where)
    where_node = where.this if where is not None else None
    eq_pairs = _collect_eq_pairs(where_node) if where_node is not None else []

    # 1) 筛选条件（漏地区 / 值不一致）
    for f in spec.filters:
        col, val = f.get("column"), str(f.get("value"))
        same_col = [(c, v) for c, v in eq_pairs if c == col]
        if not same_col:
            # 字面量无法解析但 SQL 文本明显带列名时仍标冲突（漏条件）
            checks.append(CheckResult(
                "missing_filter", "sql", CONFLICT, [],
                f"漏筛选条件: {col}={val}", "sql", attempt))
        elif not any(v == val for _, v in same_col):
            checks.append(CheckResult(
                "filter_mismatch", "sql", CONFLICT, [],
                f"筛选条件值不一致: {col} 应为 {val}，实际为 "
                f"{'、'.join(v for _, v in same_col)}", "sql", attempt))

    # 2) 日期边界 / 同期期间
    sql_upper = sql.upper()
    year = spec.year
    years_in_sql = {int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?!\d)", sql)}
    if year is not None:
        if spec.comparison == "yoy":
            needed = {year, year - 1}
            missing_years = sorted(y for y in needed if y not in years_in_sql)
            if missing_years:
                checks.append(CheckResult(
                    "missing_comparison_period", "sql", CONFLICT, [],
                    f"同比口径缺少同期数据（仅查询本期？缺少 {missing_years[0]} 年），"
                    "应保留两期聚合值而非只返回最终百分比", "sql", attempt))
        elif year not in years_in_sql:
            checks.append(CheckResult(
                "date_boundary_mismatch", "sql", CONFLICT, [],
                f"日期边界与口径不一致：期间应为 [{spec.period_start}, {spec.period_end})",
                "sql", attempt))
        # 左闭右开边界常见错法：< 'YYYY-12-31' 会漏掉 12-31
        for m in re.finditer(r"<\s*'(20\d{2})-12-31'", sql):
            if int(m.group(1)) in (year, year - 1):
                checks.append(CheckResult(
                    "date_boundary_mismatch", "sql", CONFLICT, [],
                    f"日期上界应使用左闭右开 < '{int(m.group(1)) + 1}-01-01'，"
                    f"当前 < '{m.group(1)}-12-31' 会漏掉年末当天", "sql", attempt))
        for m in re.finditer(r"<=\s*'(20\d{2})-12-31'", sql):
            if int(m.group(1)) in (year, year - 1) and "12-31" in sql:
                # 仅有日期列（无时分秒）时 <= 12-31 通常等价，这里不判错，避免误报
                pass

    # 3) 聚合粒度
    if spec.grain == "year":
        bad_month = ("STRFTIME" in sql_upper and "%Y-%M" in sql_upper) or \
                    ("EXTRACT(MONTH" in sql_upper) or ("DATE_TRUNC('MONTH'" in sql_upper)
        bad_quarter = "QUARTER" in sql_upper or "DATE_TRUNC('QUARTER'" in sql_upper
        if bad_month or bad_quarter:
            checks.append(CheckResult(
                "aggregation_grain_mismatch", "sql", CONFLICT, [],
                "聚合粒度与口径不一致：口径为按年聚合，SQL 却按更细粒度分组",
                "sql", attempt))
    elif spec.grain == "quarter":
        if "QUARTER" not in sql_upper and "DATE_TRUNC('QUARTER'" not in sql_upper:
            checks.append(CheckResult(
                "aggregation_grain_mismatch", "sql", CONFLICT, [],
                "聚合粒度与口径不一致：口径为按季度聚合", "sql", attempt))
    elif spec.grain == "month":
        if ("%Y-%M" not in sql_upper and "EXTRACT(MONTH" not in sql_upper
                and "DATE_TRUNC('MONTH'" not in sql_upper):
            checks.append(CheckResult(
                "aggregation_grain_mismatch", "sql", CONFLICT, [],
                "聚合粒度与口径不一致：口径为按月聚合", "sql", attempt))

    # 4) 可执行但结构复杂无法判等（例如窗口函数/多 CTE 聚合）时标未知
    if checks == [] and (tree.find(exp.Window) is not None
                         and spec.comparison == "yoy"):
        checks.append(CheckResult(
            "complex_expression", "sql", UNVERIFIABLE, [],
            "含窗口函数等复杂表达式，无法逐项判等", "", attempt))
    return checks


# ── 独立复算（最多一次只读查询）──

def recompute_period_values(spec: AnalysisSpec, db, table: str | None = None) -> dict:
    """用独立模板在同一数据版本上复算两期聚合（一次只读查询）。"""
    col_names = _table_col_names(db, table or spec.table)
    sql = build_spec_query(spec, col_names, table=table)
    df = db.query_df(sql)
    if df.empty:
        values = {"current": None, "prior": None}
    else:
        row = df.iloc[0]
        values = {"current": _to_decimal(row.get("current_value")),
                  "prior": _to_decimal(row.get("prior_value")) if "prior_value" in df.columns else None}
    digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()[:16]
    return {"values": values, "query_digest": digest}


def _table_col_names(db, table: str) -> list[str]:
    if not table:
        table = getattr(db, "table_name", "transactions")
    from database.safety import safe_ident
    rows = db.execute_fetchall(f"DESCRIBE {safe_ident(table)}")
    return [r[0] for r in rows]


def _collect_numbers(obj) -> list[float]:
    out = []
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float, Decimal)):
        out.append(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_collect_numbers(v))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out.extend(_collect_numbers(v))
    return out


def _sql_result_numbers(sql_result: dict | None) -> list[float]:
    if not sql_result:
        return []
    raw = sql_result.get("dataframe_json")
    if isinstance(raw, str):
        try:
            data = json.loads(raw) if raw.strip() else []
        except Exception:
            data = []
    elif isinstance(raw, list):
        data = raw
    else:
        data = []
    return _collect_numbers(data)


def _contains_value(nums: list[float], target: Decimal | None) -> bool:
    if target is None:
        return False
    t = float(target)
    return any(_num_close(n, t) for n in nums)


# ── 事实构造与校验 ──

def _fmt_num(value: Decimal | None, unit: str, *, percent: bool = False) -> str:
    if value is None:
        return "无数据"
    if percent:
        q = value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{q}%"
    if unit in ("条", "个", "件", "名", "单") and value == value.to_integral_value():
        return str(int(value))
    if value == value.to_integral_value() and unit not in ("元", "分", "℃"):
        return str(int(value))
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _fact_display(fact: Fact, *, percent: bool = False) -> dict:
    val = _to_decimal(fact.value)
    text = _fmt_num(val, fact.unit, percent=percent)
    if not percent and fact.unit and not text.endswith(fact.unit) and val is not None:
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


def render_fact_summary(spec: AnalysisSpec, facts: list[Fact]) -> dict:
    """由程序渲染核验摘要（金额/单位/百分比不在 LLM 文本里计算）。"""
    by_formula = {f.formula_id: f for f in facts}
    cur = by_formula.get(spec.aggregation)
    prior = by_formula.get(f"prior_{spec.aggregation}")
    yoy = by_formula.get("yoy")
    delta = by_formula.get("delta")
    if cur is None:
        return {"text": "", "facts": [], "verified": False}
    label = spec.metric_label or spec.metric
    prefix_vals = [str(f.get("value")) for f in spec.filters]
    prefix = (" ".join(prefix_vals) + " ") if prefix_vals else ""
    year = spec.year
    unit_suffix = f" {cur.unit}" if cur.unit and cur.unit != "%" else ""
    cur_disp = _fmt_num(_to_decimal(cur.value), cur.unit)
    displays = [_fact_display(cur)]
    if spec.comparison == "yoy" and prior is not None:
        prior_disp = _fmt_num(_to_decimal(prior.value), prior.unit)
        displays.append(_fact_display(prior))
        if yoy is not None and _to_decimal(yoy.value) is not None:
            yoy_disp = _fmt_num(_to_decimal(yoy.value), "%", percent=True)
            text = (f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}，"
                    f"{year - 1} 年为 {prior_disp}{unit_suffix}，同比增长 {yoy_disp}。")
            displays.append(_fact_display(yoy, percent=True))
        elif delta is not None and _to_decimal(delta.value) is not None:
            delta_disp = _fmt_num(_to_decimal(delta.value), delta.unit)
            text = (f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}，"
                    f"{year - 1} 年为 {prior_disp}{unit_suffix}，同期基数为负，"
                    f"金额差为 {delta_disp}{unit_suffix}，请确认口径。")
            displays.append(_fact_display(delta))
        elif prior.value is None:
            text = (f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}，"
                    f"缺少 {year - 1} 年同期数据，无法计算同比增长。")
        elif _to_decimal(prior.value) == 0:
            text = (f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}，"
                    f"{year - 1} 年为 {prior_disp}{unit_suffix}，无法计算同比增长（同期为零）。")
        else:
            text = (f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}，"
                    f"无法计算同比增长。")
    else:
        text = f"{prefix}{year} 年{label}为 {cur_disp}{unit_suffix}。"
    return {"text": text, "facts": displays, "verified": True}


def build_facts_and_checks(
    spec: AnalysisSpec,
    *,
    sql: str = "",
    sql_result: dict | None = None,
    db=None,
    table: str | None = None,
    col_names: list[str] | None = None,
    recompute_values: dict | None = None,
    current_revision: str | None = None,
    attempt: int = 0,
    enforce: bool = False,
) -> dict:
    """校验并构造事实。

    返回 {facts, checks, summary, published, blocked, blocking_conflicts, recompute}。
    enforce=True 且有确定性冲突时阻止事实发布（facts 置空、published=False）。
    """
    table = table or spec.table
    checks: list[CheckResult] = []
    if col_names is None and db is not None:
        col_names = _table_col_names(db, table)
    col_names = col_names or []

    # 口径列必须存在
    missing_cols = []
    if spec.period_column and col_names and spec.period_column not in col_names:
        missing_cols.append(spec.period_column)
    if spec.metric not in ("*", "") and not spec.metric_expr and col_names and spec.metric not in col_names:
        missing_cols.append(spec.metric)
    for f in spec.filters:
        if col_names and f.get("column") not in col_names:
            missing_cols.append(str(f.get("column")))
    if missing_cols:
        checks.append(CheckResult("spec_column_missing", "spec", CONFLICT, [],
                                  f"口径列不存在: {'、'.join(missing_cols)}", "spec", attempt))
        blocking = [c for c in checks if c.status == CONFLICT]
        return {"facts": [], "checks": [c.to_dict() for c in checks],
                "summary": {"text": "", "facts": [], "verified": False},
                "published": False, "blocked": True,
                "blocking_conflicts": [c.to_dict() for c in blocking], "recompute": None}

    # 语义校验（AST 逐项比对）
    if sql:
        checks.extend(verify_sql_with_spec(sql, spec, col_names=col_names, attempt=attempt))

    # 数据版本校验
    if current_revision is not None and spec.revision and current_revision != spec.revision:
        checks.append(CheckResult("revision_changed", "revision", CONFLICT, [],
                                  f"数据版本已变化（期望 {spec.revision[:8]}，当前 {current_revision[:8]}），"
                                  "废弃本次比较", "recompute", attempt))

    # 独立复算
    rec = None
    if recompute_values is not None:
        rec = {"values": {"current": _to_decimal(recompute_values.get("current")),
                          "prior": _to_decimal(recompute_values.get("prior"))},
               "query_digest": ""}
    elif db is not None:
        try:
            rec = recompute_period_values(spec, db, table=table)
        except Exception as e:
            checks.append(CheckResult("recompute_failed", "recompute", UNVERIFIABLE, [],
                                      f"独立复算无法执行: {type(e).__name__}: {e}", "", attempt))
    else:
        checks.append(CheckResult("recompute_unavailable", "recompute", UNVERIFIABLE, [],
                                  "无可用数据连接，无法独立复算", "", attempt))

    # SQL 结果与独立复算比对 + 同比计算错误纠正
    if rec is not None and sql_result is not None and not sql_result.get("error"):
        nums = _sql_result_numbers(sql_result)
        cur_val = rec["values"]["current"]
        prior_val = rec["values"]["prior"]
        sql_text = sql or ""
        if spec.comparison == "yoy":
            has_cur = _contains_value(nums, cur_val)
            has_prior = _contains_value(nums, prior_val)
            if not (has_cur and has_prior):
                if len(nums) == 1 and not has_cur:
                    reason = "SQL 仅返回单一结果，未保留两期聚合值（禁止只返回最终百分比）"
                    code = "missing_period_values"
                else:
                    reason = ("独立复算不一致: 期望两期聚合值 "
                              f"{_fmt_num(cur_val, spec.unit)} / {_fmt_num(prior_val, spec.unit)}")
                    code = "recompute_mismatch"
                checks.append(CheckResult(code, "fact", CONFLICT, ["fact_current", "fact_prior"],
                                          reason, "sql", attempt))
            # 检查 SQL 自带的同比派生值（若存在）是否与十进制定点复算一致
            if "/" in sql_text and cur_val is not None and prior_val is not None and prior_val > 0:
                expected_yoy = (cur_val - prior_val) / prior_val * Decimal(100)
                extra = [n for n in nums if not _contains_value([cur_val], Decimal(str(n)))
                         and not _contains_value([prior_val], Decimal(str(n)))]
                if extra:
                    ok_any = any(_num_close(n, float(expected_yoy), abs_tol=0.05) for n in extra)
                    if not ok_any:
                        checks.append(CheckResult(
                            "yoy_formula_mismatch", "derived", CONFLICT, ["fact_yoy"],
                            f"SQL 返回的同比派生值与复算值 {_fmt_num(expected_yoy, '%', percent=True)} "
                            f"不一致（疑似环比/分子分母颠倒），已替换为复算值",
                            "derived", attempt))
        else:
            if not _contains_value(nums, cur_val):
                checks.append(CheckResult(
                    "recompute_mismatch", "fact", CONFLICT, ["fact_current"],
                    f"独立复算不一致: 期望 {_fmt_num(cur_val, spec.unit)}", "sql", attempt))

    # 构造事实
    facts: list[Fact] = []
    if rec is not None:
        cur_val = rec["values"]["current"]
        prior_val = rec["values"]["prior"]
        group = {str(f.get("column")): f.get("value") for f in spec.filters}
        base_ref = {
            "dataset_id": spec.dataset_id or table or "",
            "table": table or "",
            "revision": spec.revision,
            "column": spec.metric if not spec.metric_expr else spec.metric_expr,
            "metric_label": spec.metric_label or spec.metric,
            "filters": spec.filters,
            "date_column": spec.period_column,
            "aggregation": spec.aggregation,
            "query_digest": rec.get("query_digest", ""),
            "formula": spec.aggregation.upper(),
        }
        if spec.comparison == "yoy":
            base_ref["formula"] = f"{spec.aggregation.upper()} + YOY"
        cur_fact = Fact(
            id="fact_current", metric=spec.metric_label or spec.metric, value=cur_val,
            unit=spec.unit,
            period={"start": spec.period_start, "end": spec.period_end},
            group=group, formula_id=spec.aggregation, input_ids=[],
            source_ref=dict(base_ref),
        )
        facts.append(cur_fact)
        if spec.comparison == "yoy":
            year = spec.year or int(str(spec.period_start)[:4])
            p_start, p_end = f"{year - 1}-01-01", f"{year}-01-01"
            prior_fact = Fact(
                id="fact_prior", metric=spec.metric_label or spec.metric, value=prior_val,
                unit=spec.unit, period={"start": p_start, "end": p_end},
                group=group, formula_id=f"prior_{spec.aggregation}", input_ids=[],
                source_ref=dict(base_ref),
            )
            facts.append(prior_fact)
            yoy_ref = dict(base_ref)
            yoy_ref["formula"] = "(current - prior) / prior * 100"
            if cur_val is None or prior_val is None:
                facts.append(Fact(id="fact_yoy", metric="同比增长", value=None, unit="%",
                                  period={"start": p_start, "end": p_end}, group=group,
                                  formula_id="yoy", input_ids=["fact_current", "fact_prior"],
                                  source_ref=yoy_ref))
                checks.append(CheckResult(
                    "yoy_base_missing", "comparison", UNVERIFIABLE, ["fact_yoy"],
                    "缺少同期或本期数据，无法计算同比", "derived", attempt))
            elif prior_val == 0:
                facts.append(Fact(id="fact_yoy", metric="同比增长", value=None, unit="%",
                                  period={"start": p_start, "end": p_end}, group=group,
                                  formula_id="yoy", input_ids=["fact_current", "fact_prior"],
                                  source_ref=yoy_ref))
                checks.append(CheckResult(
                    "yoy_base_zero", "comparison", UNVERIFIABLE, ["fact_yoy"],
                    "同期基数为零，无法计算同比", "derived", attempt))
            elif prior_val < 0:
                delta_val = cur_val - prior_val
                facts.append(Fact(
                    id="fact_delta", metric="金额差", value=delta_val, unit=spec.unit,
                    period={"start": p_start, "end": p_end}, group=group,
                    formula_id="delta", input_ids=["fact_current", "fact_prior"],
                    source_ref={**yoy_ref, "formula": "current - prior"}))
                checks.append(CheckResult(
                    "yoy_base_negative", "comparison", UNVERIFIABLE,
                    ["fact_current", "fact_prior", "fact_delta"],
                    "同期基数为负，默认展示金额差并提示确认口径", "derived", attempt))
            else:
                yoy_val = ((cur_val - prior_val) / prior_val * Decimal(100)).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP)
                facts.append(Fact(id="fact_yoy", metric="同比增长", value=yoy_val, unit="%",
                                  period={"start": p_start, "end": p_end}, group=group,
                                  formula_id="yoy", input_ids=["fact_current", "fact_prior"],
                                  source_ref=yoy_ref))

    # 独立复算确实执行且无确定性冲突时记录"通过"（跳过/无法验证不算通过）
    if rec is not None and not any(
            c.status == CONFLICT and c.scope in ("fact", "sql", "recompute", "revision")
            for c in checks):
        checks.append(CheckResult(
            "recompute_pass", "recompute", PASS,
            ["fact_current", "fact_prior"] if spec.comparison == "yoy" else ["fact_current"],
            "独立复算与口径校验通过", "", attempt))

    blocking = [c for c in checks if c.status == CONFLICT and c.repair_target != "derived"]
    blocked = len(blocking) > 0
    published = (not blocked) if enforce else True
    if enforce and blocked:
        facts_for_return: list[Fact] = []
    else:
        facts_for_return = facts
    summary = render_fact_summary(spec, facts) if facts else {"text": "", "facts": [], "verified": False}
    return {
        "facts": facts_for_return,
        "all_facts": facts,
        "checks": [c.to_dict() for c in checks],
        "summary": summary,
        "published": published,
        "blocked": blocked,
        "blocking_conflicts": [c.to_dict() for c in blocking],
        "recompute": rec,
    }


# ── 报告数字与因果校验 ──

_CAUSAL_RE = re.compile(r"(因为|由于|导致|原因是|归因于|是因为|造成的|引起了)")
_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?\s*(?:%|％|万|亿|元|条|个|件|名)?")


def _parse_text_numbers(text: str) -> list[dict]:
    out = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(0).strip()
        core = raw
        unit = ""
        for suf in ("%", "％", "万", "亿", "元", "条", "个", "件", "名"):
            if core.endswith(suf):
                unit = "%" if suf in ("%", "％") else suf
                core = core[:-len(suf)].strip()
                break
        try:
            v = float(core.replace(",", ""))
        except ValueError:
            continue
        if unit == "万":
            v *= 1e4
        elif unit == "亿":
            v *= 1e8
        if v.is_integer() and 1900 <= v <= 2100 and not unit:
            continue
        out.append({"raw": raw, "value": v, "unit": unit})
    return out


def check_report_facts(markdown: str, spec: AnalysisSpec, facts: list[Fact],
                       attempt: int = 0) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if not facts or not (markdown or "").strip():
        return checks
    by_formula = {f.formula_id: f for f in facts}
    nums = _parse_text_numbers(markdown)
    yoy = by_formula.get("yoy")
    fact_vals = [float(f.value) for f in facts if f.value is not None]

    # 1) 百分比改写（同比值与报告内百分比不一致）
    if yoy is not None and yoy.value is not None:
        yoy_v = float(yoy.value)
        for n in nums:
            if n["unit"] == "%" and not _num_close(n["value"], yoy_v, abs_tol=0.05):
                checks.append(CheckResult(
                    "report_number_mismatch", "report", CONFLICT, [yoy.id],
                    f"报告百分比 {n['raw']} 与核验事实 {_fmt_num(_to_decimal(yoy.value), '%', percent=True)} 不一致",
                    "report", attempt))
                break

    # 2) 指标口径句改写（指标名后紧跟数字但不在事实值集合）
    label = spec.metric_label or spec.metric
    if label and fact_vals:
        for m in re.finditer(re.escape(label) + r"[^\d%]{0,12}(-?\d[\d,]*(?:\.\d+)?)", markdown):
            val = float(m.group(1).replace(",", ""))
            if val.is_integer() and 1900 <= val <= 2100:
                continue
            if not any(_num_close(val, fv, abs_tol=0.05) for fv in fact_vals):
                checks.append(CheckResult(
                    "report_number_mismatch", "report", CONFLICT,
                    [f.id for f in facts if f.formula_id in (spec.aggregation, f"prior_{spec.aggregation}")],
                    f"报告中的{label}数值 {m.group(1)} 与核验事实不一致",
                    "report", attempt))
                break

    # 3) 缺少必答事实（报告被截断/改写导致任一核验数值缺失）
    missing_ids = []
    for fact in facts:
        if fact.value is None:
            continue
        fv = float(fact.value)
        if not any(_num_close(n["value"], fv, abs_tol=0.05) for n in nums):
            missing_ids.append(fact.id)
    if missing_ids:
        checks.append(CheckResult(
            "report_missing_facts", "report", CONFLICT, missing_ids,
            f"报告缺少核验事实数值: {'、'.join(missing_ids)}", "report", attempt))

    # 4) 无证据的因果表述
    sentences = [s.strip() for s in re.split(r"[。！？\n]", markdown) if s.strip()]
    causal = [s for s in sentences if _CAUSAL_RE.search(s)]
    if causal:
        checks.append(CheckResult(
            "unsupported_causality", "report", CONFLICT,
            [f.id for f in facts],
            "无证据的因果表述: " + "；".join(causal[:3]), "report", attempt))
    return checks


def finalize_report(markdown: str, spec: AnalysisSpec, facts: list[Fact],
                    attempt: int = 0) -> dict:
    """检查报告；冲突时回退到程序渲染的核验摘要，原因仅列作待验证假设。"""
    summary = render_fact_summary(spec, facts)
    report_checks = check_report_facts(markdown, spec, facts, attempt=attempt)
    conflicts = [c for c in report_checks if c.status == CONFLICT]
    hypotheses: list[str] = []
    for s in re.split(r"[。！？\n]", markdown or ""):
        s = s.strip()
        if s and _CAUSAL_RE.search(s):
            hypotheses.append(s)
    if conflicts:
        final = summary["text"]
        if hypotheses:
            final += "\n\n待验证假设（未获数据证实）：\n" + "\n".join(f"- {h}" for h in hypotheses)
        return {"markdown": final, "checks": [c.to_dict() for c in report_checks],
                "fallback": True, "summary": summary}
    if not summary["text"]:
        return {"markdown": markdown, "checks": [c.to_dict() for c in report_checks],
                "fallback": False, "summary": summary}
    final = summary["text"]
    if markdown and summary["text"] not in markdown:
        final = f"{summary['text']}\n\n{markdown}"
    elif markdown:
        final = markdown
    return {"markdown": final, "checks": [c.to_dict() for c in report_checks],
            "fallback": False, "summary": summary}


def facts_to_models(facts: list) -> list[Fact]:
    return [f if isinstance(f, Fact) else Fact.from_dict(f) for f in facts]


_AGG_WORDS = {"sum": "求和", "avg": "平均", "count": "计数", "max": "最大", "min": "最小"}


def _compact_num(value: Decimal | None) -> str:
    if value is None:
        return "无数据"
    d = value.normalize()
    if d == d.to_integral_value():
        return str(int(d))
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def render_fact_basis(spec_dict: dict | None, facts_input: list, fact_id: str) -> dict | None:
    """生成「查看依据」展示文本：口径 · 聚合 · 两期数值 · 计算公式。"""
    facts = facts_to_models(facts_input)
    by_id = {f.id: f for f in facts}
    fact = by_id.get(fact_id)
    if fact is None:
        return None
    spec = AnalysisSpec.from_dict(spec_dict or {})
    label = spec.metric_label or spec.metric or fact.metric
    group = fact.group or {}
    prefix = " · ".join(str(v) for v in group.values() if v is not None) if group else ""
    if not prefix:
        prefix = " ".join(str(f.get("value")) for f in spec.filters if f.get("value") is not None)
    agg_word = _AGG_WORDS.get(spec.aggregation, spec.aggregation or "聚合")

    def _with_unit(display_without_unit: str, unit: str) -> str:
        if fact.unit and fact.unit != "%":
            return f"{display_without_unit} {unit}"
        return display_without_unit

    if fact.formula_id in ("yoy", "delta") or spec.comparison == "yoy":
        cur = by_id.get("fact_current")
        prior = by_id.get("fact_prior")
        yoy_fact = by_id.get("fact_yoy")
        delta = by_id.get("fact_delta")
        cur_val = _to_decimal(cur.value) if cur else None
        prior_val = _to_decimal(prior.value) if prior else None
        unit = (cur.unit if cur else fact.unit) or ""
        year = spec.year or (int(str((cur.period or {}).get("start", ""))[:4])
                             if cur and (cur.period or {}).get("start") else None)
        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(f"{label}{agg_word if fact.formula_id not in ('yoy','delta') else _AGG_WORDS.get(spec.aggregation, '求和')}")
        def _basis_num(v: Decimal | None) -> str:
            if v is None:
                return "无数据"
            if v == v.to_integral_value() and unit not in ("元",):
                return str(int(v))
            if v == v.to_integral_value():
                return str(int(v))
            return _fmt_num(v, unit)

        if cur is not None and cur_val is not None:
            parts.append(f"{year} 年 {_basis_num(cur_val)}"
                         f"{(' ' + unit) if unit and unit != '%' else ''}")
        if prior is not None and prior_val is not None:
            parts.append(f"{year - 1 if year else ''} 年 {_basis_num(prior_val)}"
                         f"{(' ' + unit) if unit and unit != '%' else ''}")
        if (yoy_fact is not None and _to_decimal(yoy_fact.value) is not None
                and cur_val is not None and prior_val is not None and prior_val > 0):
            c_txt = _fmt_num(cur_val, unit)
            p_txt = _compact_num(prior_val)
            yoy_disp = _fmt_num(_to_decimal(yoy_fact.value), "%", percent=True)
            parts.append(f"({c_txt}−{p_txt})/{p_txt} = {yoy_disp}")
        elif delta is not None and _to_decimal(delta.value) is not None:
            parts.append("同期基数为负，默认展示金额差 "
                         f"{_fmt_num(_to_decimal(delta.value), unit)}"
                         f"{(' ' + unit) if unit and unit != '%' else ''}，请确认口径")
        elif prior_val is None:
            parts.append("缺少同期数据，无法计算同比")
        elif prior_val == 0:
            parts.append("同期为零，无法计算同比")
        basis_text = " · ".join(parts) if parts else label
    else:
        val = _to_decimal(fact.value)
        start = str((fact.period or {}).get("start", ""))
        year = start[:4]
        value_disp = _fmt_num(val, fact.unit)
        if fact.unit and fact.unit != "%":
            value_disp = f"{value_disp} {fact.unit}"
        segments = [s for s in (prefix, f"{label}{agg_word}",
                                f"{year} 年 {value_disp}" if year else value_disp) if s]
        basis_text = " · ".join(segments)
    inputs = [by_id[i].to_dict() for i in fact.input_ids if i in by_id]
    return {
        "fact_id": fact.id,
        "basis_text": basis_text,
        "formula": (fact.source_ref or {}).get("formula", ""),
        "inputs": inputs,
        "fact": fact.to_dict(),
    }


# ── 请求级接入辅助（DataResolver 表 / 语义列 / 数据版本）──

def fact_blocking_enabled() -> bool:
    """确定性的取数/口径冲突拦截开关；首期默认旁路记录（0），确认误报后再开启。"""
    import os
    return os.getenv("ANALYSIS_FACT_BLOCKING", "0").strip().lower() in ("1", "true", "yes", "on")


def lookup_dataset_revision(user_id: str, table: str) -> str:
    try:
        from database.datasources_db import datasources_db
        ds = datasources_db.get_dataset(table, owner_user_id=user_id)
        if ds:
            return str(ds.get("revision") or "")
    except Exception:
        pass
    return ""


def table_columns_and_samples(db, table: str, *, max_values: int = 30
                              ) -> tuple[list[dict], dict[str, list]]:
    """读表结构（名称/类型）与维度列样本值（只读 DESCRIBE / DISTINCT LIMIT）。"""
    from database.safety import safe_ident
    qname = safe_ident(table)
    raw_cols = db.execute_fetchall(f"DESCRIBE {qname}")
    columns = [{"name": r[0], "type": str(r[1])} for r in raw_cols]
    samples: dict[str, list] = {}
    for c in columns:
        typ = c["type"].upper()
        if any(t in typ for t in ("DATE", "TIMESTAMP")):
            continue
        if any(t in typ for t in ("INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "BOOL")):
            continue
        try:
            rows = db.execute_fetchall(
                f"SELECT DISTINCT {safe_ident(c['name'])} FROM {qname} "
                f"LIMIT {int(max_values)}")
            samples[c["name"]] = [r[0] for r in rows if r[0] is not None]
        except Exception:
            continue
    return columns, samples


def build_spec_for_query(query: str, user_id: str, primary_table: str = "",
                         dataset_id: str = "") -> tuple[AnalysisSpec | None, str]:
    """结合原话 + 当前授权表语义生成 AnalysisSpec（歧义时返回澄清）。"""
    from agents.analysis_spec import parse_analysis_spec
    from database.duckdb_manager import init_duckdb
    try:
        db = init_duckdb(user_id=user_id)
        table = primary_table or getattr(db, "table_name", "") or "transactions"
        columns, samples = table_columns_and_samples(db, table)
        revision = lookup_dataset_revision(user_id, table)
        return parse_analysis_spec(
            query, columns, dataset_id=dataset_id or table, revision=revision,
            table=table, sample_values=samples,
        )
    except Exception:
        return None, ""
