"""分析口径（AnalysisSpec）与受支持问题的确定性解析。

首期只支持单个已授权表上的计数/求和（含 averge/max/min）、可选单值筛选、
按自然年期间与同比对比；多个日期列或金额口径都合理时返回澄清，禁止静默选择。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from database.safety import safe_ident

DATE_TYPES = ("DATE", "TIMESTAMP", "DATETIME")
NUMERIC_TYPES = ("INT", "BIGINT", "SMALLINT", "TINYINT", "HUGEINT", "DOUBLE",
                 "FLOAT", "REAL", "DECIMAL", "NUMERIC")

_SALES_KEYWORDS = ("销售额", "销售收入", "销售金额", "营收", "收入", "成交额", "gmv", "GMV")
_SALES_ALIASES = ("销售额", "销售金额", "金额", "收入", "成交额", "GMV")
_COST_KEYWORDS = ("成本", "成本额")
_COST_ALIASES = ("成本", "成本额")
_PRICE_KEYWORDS = ("单价", "价格")
_PRICE_ALIASES = ("单价", "价格")
_QTY_KEYWORDS = ("销量", "数量", "销售量")
_QTY_ALIASES = ("销量", "数量", "销售量")
_SALARY_KEYWORDS = ("月薪", "薪资", "工资")
_SALARY_ALIASES = ("月薪", "薪资", "工资")
_SCORE_KEYWORDS = ("成绩", "分数", "得分")
_SCORE_ALIASES = ("成绩", "分数", "得分")
_TEMP_KEYWORDS = ("温度", "气温")
_TEMP_ALIASES = ("温度", "气温")


@dataclass
class AnalysisSpec:
    """本轮问题口径（最小字段 + 表/展示辅助字段）。日期区间左闭右开。"""
    dataset_id: str = ""
    revision: str = ""
    metric: str = ""
    aggregation: str = ""
    dimensions: list[str] = field(default_factory=list)
    filters: list[dict] = field(default_factory=list)
    period: dict = field(default_factory=dict)
    comparison: str = ""
    grain: str = ""
    unit: str = ""
    # 可选辅助：派生指标表达式（如 "数量 * 单价"）、展示名、物理表名
    metric_expr: str = ""
    metric_label: str = ""
    table: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> AnalysisSpec:
        data = data or {}
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    @property
    def period_start(self) -> str:
        return str((self.period or {}).get("start", ""))

    @property
    def period_end(self) -> str:
        return str((self.period or {}).get("end", ""))

    @property
    def period_column(self) -> str:
        return str((self.period or {}).get("column", ""))

    @property
    def year(self) -> int | None:
        m = re.match(r"(\d{4})", self.period_start)
        return int(m.group(1)) if m else None


def _col_name(c) -> str:
    return c.get("name", "") if isinstance(c, dict) else str(c)


def _col_type(c) -> str:
    if isinstance(c, dict):
        return str(c.get("type", "")).upper()
    return ""


def is_date_column(c) -> bool:
    name, typ = _col_name(c), _col_type(c)
    if any(t in typ for t in DATE_TYPES):
        return True
    low = name.lower()
    return any(k in low for k in ("日期", "时间", "date", "time", "month", "day"))


def is_numeric_column(c) -> bool:
    typ = _col_type(c)
    if typ:
        return any(t in typ for t in NUMERIC_TYPES)
    name = _col_name(c)
    return name not in ("",) and not is_date_column(c)


def _mentioned_columns(query: str, columns: list) -> list[str]:
    return [c for c in columns if len(c) >= 2 and c in query]


def _match_alias_columns(query: str, keywords, aliases, numeric_cols) -> list[str]:
    if not any(k in query for k in keywords):
        return []
    return [c for c in numeric_cols if c in aliases]


def _year_bounds(year: int) -> tuple[str, str]:
    return f"{year}-01-01", f"{year + 1}-01-01"


def _infer_unit(label: str, aggregation: str) -> str:
    if aggregation == "count":
        return "条"
    if any(k in label for k in ("销售额", "金额", "收入", "成本", "月薪", "单价", "工资", "价格")):
        return "元"
    if "成绩" in label or "分数" in label or "得分" in label:
        return "分"
    if "温度" in label or "气温" in label:
        return "℃"
    return ""


def parse_analysis_spec(
    query: str,
    columns: list,
    *,
    dataset_id: str = "",
    revision: str = "",
    table: str = "",
    sample_values: dict[str, list] | None = None,
) -> tuple[AnalysisSpec | None, str]:
    """解析受支持问题的口径。返回 (spec, clarification)。

    - 不支持的问题：返回 (None, "")，上层走原流程并标未核验；
    - 口径歧义：返回 (None, 澄清提示)，禁止静默选择。
    """
    q = (query or "").strip()
    if not q:
        return None, ""
    col_names = [_col_name(c) for c in columns if _col_name(c)]
    if not col_names:
        return None, ""
    # 首期不支持维度分组 / 环比 / 分钟级窗口
    if "环比" in q:
        return None, ""
    if re.search(r"(?:按|各|分)(?:地区|区域|产品|类别|部门|班级|科目|设备|学生)", q):
        return None, ""
    # 首期只支持按自然年的期间口径：问题未提及年份直接判不支持，避免无关查询进入澄清
    year_hits = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})\s*年", q)]
    if not year_hits:
        return None, ""

    # ── 日期列 ──
    date_cols = [_col_name(c) for c in columns if is_date_column(c)]
    if not date_cols:
        return None, ""
    date_col = None
    if len(date_cols) == 1:
        date_col = date_cols[0]
    else:
        named = [c for c in date_cols if c in q]
        if len(named) == 1:
            date_col = named[0]
        else:
            return None, f"存在多个日期列（{'、'.join(date_cols)}），请明确使用哪一列。"

    # ── 指标候选 ──
    numeric_cols = [_col_name(c) for c in columns if is_numeric_column(c) and not is_date_column(c)]
    numeric_cols = [c for c in numeric_cols if c not in date_cols]
    current_year = max(year_hits)
    other_years = sorted({y for y in year_hits if y != current_year})

    aggregation = "sum"
    if "多少条" in q or "记录数" in q or "多少行" in q or "条数" in q:
        aggregation = "count"
    elif any(k in q for k in ("平均", "均值")):
        aggregation = "avg"
    elif any(k in q for k in ("最大", "最高", "最多")):
        aggregation = "max"
    elif any(k in q for k in ("最小", "最低", "最少")):
        aggregation = "min"

    if aggregation == "count":
        metric = "*"
        metric_label = "记录数"
        metric_expr = ""
    else:
        cands: list[tuple[str, str, str]] = []  # (metric, label, expr)
        direct = _mentioned_columns(q, numeric_cols)
        for col in direct:
            cands.append((col, col, ""))
        groups = [
            (_SALES_KEYWORDS, _SALES_ALIASES, "销售额"),
            (_COST_KEYWORDS, _COST_ALIASES, "成本"),
            (_PRICE_KEYWORDS, _PRICE_ALIASES, "单价"),
            (_QTY_KEYWORDS, _QTY_ALIASES, "数量"),
            (_SALARY_KEYWORDS, _SALARY_ALIASES, "月薪"),
            (_SCORE_KEYWORDS, _SCORE_ALIASES, "成绩"),
            (_TEMP_KEYWORDS, _TEMP_ALIASES, "温度"),
        ]
        for keywords, aliases, label in groups:
            if not any(k in q for k in keywords):
                continue
            matched = [c for c in numeric_cols if c in aliases]
            for c in matched:
                cands.append((c, label if label == "销售额" else c, ""))
            # 派生销售额（数量 × 单价）
            if label == "销售额" and "数量" in numeric_cols and "单价" in numeric_cols:
                cands.append(("销售额", "销售额", "数量 * 单价"))
        # 去重（metric, expr）
        uniq = []
        seen = set()
        for m, label, expr in cands:
            key = (m, expr)
            if key not in seen:
                seen.add(key)
                uniq.append((m, label, expr))
        if not uniq:
            if len(numeric_cols) == 1:
                c = numeric_cols[0]
                uniq = [(c, c, "")]
            else:
                return None, ""
        if len(uniq) > 1:
            desc = "、".join(f"{label}" + (f"(={expr})" if expr else "") for _, label, expr in uniq)
            return None, f"存在多个可能的指标口径（{desc}），请明确要统计的指标。"
        metric, metric_label, metric_expr = uniq[0]

    # ── 同比 / 期间 ──
    comparison = ""
    if "同比" in q or (any(k in q for k in ("增长", "下降", "对比", "比较")) and year_hits):
        comparison = "yoy"
        if other_years:
            if len(other_years) > 1 or other_years[0] != current_year - 1:
                return None, f"暂仅支持相邻自然年同比（当前期 {current_year} 年）。"
        current_start, current_end = _year_bounds(current_year)
    else:
        if other_years:
            # 多年度但非对比问题，不静默选一年
            return None, "问题包含多个年份，请明确分析哪一年或是否做同比对比。"
        current_start, current_end = _year_bounds(current_year)

    # ── 筛选（列值匹配，需样本值；歧义时澄清）──
    filters = []
    if sample_values:
        dim_cols = [c for c in col_names if c != date_col and c not in numeric_cols]
        matches = []
        for col in dim_cols:
            vals = sample_values.get(col) or []
            for val in sorted({str(v) for v in vals if v is not None and str(v) != ""}, key=len, reverse=True):
                if val in q:
                    matches.append((col, val))
        # 同列多值歧义 / 跨列命中
        by_val: dict[str, list[str]] = {}
        for col, val in matches:
            by_val.setdefault(val, []).append(col)
        ambiguous_vals = [v for v, cs in by_val.items() if len(cs) > 1]
        if ambiguous_vals:
            return None, f"筛选值 {'、'.join(ambiguous_vals)} 可匹配多个列，请明确筛选列。"
        by_col: dict[str, list[str]] = {}
        for col, val in matches:
            by_col.setdefault(col, []).append(val)
        for col, vals in by_col.items():
            # 值互相包含时取最长，避免 "华东" 与 "华东区" 同时命中
            vals_sorted = sorted(vals, key=len, reverse=True)
            chosen = vals_sorted[0]
            if any(v != chosen and v in chosen for v in vals_sorted[1:]):
                vals_sorted = [chosen] + [v for v in vals_sorted[1:] if v not in chosen]
            if len(vals_sorted) > 1:
                return None, f"列 {col} 同时命中多个筛选值（{'、'.join(vals_sorted)}），请明确单个值。"
            filters.append({"column": col, "op": "=", "value": chosen})

    grain = "year"
    if any(k in q for k in ("按季度", "各季度", "分季度", "季度")):
        grain = "quarter"
    elif any(k in q for k in ("按月", "各月", "分月", "月份")):
        grain = "month"

    spec = AnalysisSpec(
        dataset_id=dataset_id or table,
        revision=revision,
        metric=metric,
        aggregation=aggregation,
        dimensions=[],
        filters=filters,
        period={"column": date_col, "start": current_start, "end": current_end},
        comparison=comparison,
        grain=grain,
        unit=_infer_unit(metric_label, aggregation),
        metric_expr=metric_expr,
        metric_label=metric_label,
        table=table,
    )
    return spec, ""


# ── SQL 模板（独立复算 / 口径指令）──

def metric_expr_sql(spec: AnalysisSpec, col_names: list[str]) -> str:
    if spec.aggregation == "count":
        return "*"
    if spec.metric_expr:
        parts = [p.strip() for p in spec.metric_expr.split("*")]
        for p in parts:
            if p not in col_names:
                raise ValueError(f"指标表达式列不存在: {p}")
        return " * ".join(safe_ident(p) for p in parts)
    if spec.metric not in col_names:
        raise ValueError(f"指标列不存在: {spec.metric}")
    return safe_ident(spec.metric)


def _agg_sql(aggregation: str, expr_sql: str, condition: str | None = None) -> str:
    if condition:
        if aggregation == "count":
            return f"COUNT(CASE WHEN {condition} THEN 1 END)"
        return (f"{aggregation.upper()}(CASE WHEN {condition} "
                f"THEN {expr_sql} ELSE NULL END)")
    if aggregation == "count":
        return "COUNT(*)"
    return f"{aggregation.upper()}({expr_sql})"


def _filter_sql(spec: AnalysisSpec, col_names: list[str]) -> str:
    parts = []
    for f in spec.filters:
        col, val = f.get("column", ""), f.get("value", "")
        if col not in col_names:
            raise ValueError(f"筛选列不存在: {col}")
        if f.get("op", "=") != "=":
            raise ValueError(f"不支持的筛选操作符: {f.get('op')}")
        safe_val = str(val).replace("'", "''")
        parts.append(f"{safe_ident(col)} = '{safe_val}'")
    return " AND ".join(parts)


def build_spec_query(spec: AnalysisSpec, col_names: list[str], table: str | None = None) -> str:
    """按口径生成独立复算 SQL（两期聚合并列保留；日期左闭右开）。"""
    tname = table or spec.table
    if not tname:
        raise ValueError("缺少表名")
    date_col = spec.period_column
    if date_col not in col_names:
        raise ValueError(f"日期列不存在: {date_col}")
    expr = metric_expr_sql(spec, col_names)
    where = []
    fsql = _filter_sql(spec, col_names)
    if fsql:
        where.append(fsql)
    cur_cond = (f"{safe_ident(date_col)} >= '{spec.period_start}' "
                f"AND {safe_ident(date_col)} < '{spec.period_end}'")
    if spec.comparison == "yoy":
        year = spec.year or int(spec.period_start[:4])
        p_start, p_end = _year_bounds(year - 1)
        prev_cond = (f"{safe_ident(date_col)} >= '{p_start}' "
                     f"AND {safe_ident(date_col)} < '{p_end}'")
        select = (f"SELECT {_agg_sql(spec.aggregation, expr, cur_cond)} AS \"current_value\", "
                  f"{_agg_sql(spec.aggregation, expr, prev_cond)} AS \"prior_value\"")
        where.append(f"({cur_cond} OR {prev_cond})")
    else:
        select = f"SELECT {_agg_sql(spec.aggregation, expr)} AS \"current_value\""
        where.append(cur_cond)
    qname = safe_ident(tname)
    return f"{select} FROM {qname} WHERE " + " AND ".join(where)


def format_spec_directive(spec: AnalysisSpec) -> str:
    """给 SQLAgent 的口径硬指令（要求保留两期聚合值，禁止只返回百分比）。"""
    conds = "；".join(f"{f['column']}={f['value']}" for f in spec.filters)
    period = f"[{spec.period_start}, {spec.period_end})"
    if spec.comparison == "yoy":
        comp = ("对比口径：同比（当前期与上一自然年同期）。必须返回两期聚合值"
                "（当前期与同期分别成列），禁止只返回最终百分比。")
    else:
        comp = "口径：单期间聚合。"
    return (f"\n\n## 已确认分析口径（必须严格遵守，列名必须存在）\n"
            f"- 指标：{spec.metric_label or spec.metric}；聚合方式：{spec.aggregation}"
            + (f"；表达式：{spec.metric_expr}" if spec.metric_expr else "") + "\n"
            f"- 筛选条件：{conds or '无'}\n"
            f"- 日期列：{spec.period_column}；期间：{period}\n"
            f"- {comp}\n")
