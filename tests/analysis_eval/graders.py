"""评测判定器：结果匹配、数字抽取与溯源、首个错误阶段定位。

判定形态：scalar / table / ranking / refusal / observation / chart_only。
"""

import math
import re

_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?\s*(?:%|％|万|亿)?")
_REFUSAL_WORDS = (
    "无法",
    "没有",
    "不存在",
    "缺少",
    "不支持",
    "无法计算",
    "未提供",
    "未包含",
    "不能计算",
)


def extract_numbers(text: str) -> list[dict]:
    """从文本抽取数字并归一单位（千分位、万/亿、%）。"""
    out = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(0).strip()
        core = raw
        unit = ""
        for suffix in ("%", "％", "万", "亿"):
            if core.endswith(suffix):
                unit = "%" if suffix in ("%", "％") else suffix
                core = core[: -len(suffix)].strip()
                break
        core = core.replace(",", "")
        try:
            value = float(core)
        except ValueError:
            continue
        if unit == "万":
            value *= 1e4
        elif unit == "亿":
            value *= 1e8
        out.append({"raw": raw, "value": value, "unit": unit})
    return out


def _is_year(v: float) -> bool:
    return float(v).is_integer() and 1900 <= v <= 2100


def _tol_accept(actual, expected, tolerance: dict | None) -> bool:
    if isinstance(expected, str) or isinstance(actual, str):
        return str(actual).strip() == str(expected).strip()
    if expected is None or actual is None:
        return expected is None and actual is None
    try:
        a, e = float(actual), float(expected)
    except (TypeError, ValueError):
        return False
    tol = tolerance or {"abs": 0.01}
    abs_tol = tol.get("abs")
    rel_tol = tol.get("rel")
    if abs_tol is None and rel_tol is None:
        abs_tol = 0.01
    diff = abs(a - e)
    if abs_tol is not None and diff <= abs_tol + 1e-9:
        return True
    if rel_tol is not None and diff <= abs(e) * rel_tol + 1e-9:
        return True
    return False


def _cell_equal(actual, expected, tolerance):
    if expected is None:
        return actual is None or (
            isinstance(actual, str) and actual.strip() in ("", "None", "nan", "NULL")
        )
    if actual is None:
        return False
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return _tol_accept(actual, expected, tolerance)
    return str(actual).strip() == str(expected).strip()


def _norm_actual_rows(actual_rows):
    rows = []
    for row in actual_rows or []:
        r = []
        for v in row:
            if isinstance(v, float) and math.isnan(v):
                v = None
            r.append(v)
        rows.append(r)
    return rows


def compare_scalar(payload: dict, actual_rows, actual_columns, tolerance) -> bool:
    if not actual_rows or not actual_rows[0]:
        return False
    expected = payload.get("value")
    actual = actual_rows[0][0]
    if expected is None:
        return actual is None
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return _tol_accept(actual, expected, tolerance)
    return str(actual).strip() == str(expected).strip()


def compare_rows(payload: dict, actual_rows, actual_columns, tolerance, ordered: bool) -> bool:
    """按列对齐比较结果表（表头同名则按名对齐，否则按位置）。"""
    exp_cols = payload.get("columns", [])
    exp_rows = payload.get("rows", [])
    act_rows = _norm_actual_rows(actual_rows)
    act_cols = list(actual_columns or [])
    # 列对齐：表头同名 → 按名重排；否则按位置
    if act_cols and exp_cols and set(exp_cols) <= set(act_cols):
        idx = [act_cols.index(c) for c in exp_cols]
        act_rows = [[r[i] for i in idx] for r in act_rows]
    if len(act_rows) != len(exp_rows):
        return False
    if ordered:

        def _row_eq(ar, er):
            return len(ar) == len(er) and all(_cell_equal(a, e, tolerance) for a, e in zip(ar, er))

        if not _rows_multiset_eq(act_rows, exp_rows, _row_eq):
            return False
        # 排名：不同名次必须按序；同一数值并列时可互换
        n = len(exp_rows)
        if n == 0:
            return True
        key_idx = None
        for j in range(len(exp_cols) - 1, -1, -1):
            if all(isinstance(r[j], (int, float)) and not isinstance(r[j], bool) for r in exp_rows):
                key_idx = j
                break
        if key_idx is None:
            return all(_row_eq(a, e) for a, e in zip(act_rows, exp_rows))
        i = 0
        while i < n:
            j = i + 1
            while j < n and _tol_accept(exp_rows[j][key_idx], exp_rows[i][key_idx], tolerance):
                j += 1
            # 期望的并列组 [i, j)：实际同区段必须同为该值且组内行可互换
            if not all(
                _tol_accept(act_rows[k][key_idx], exp_rows[i][key_idx], tolerance)
                for k in range(i, j)
            ):
                return False
            if not _rows_multiset_eq(act_rows[i:j], exp_rows[i:j], _row_eq):
                return False
            i = j
        return True

    # 无序：按规范化行多重集比较
    def key(row):
        return tuple(
            round(float(v), 4)
            if isinstance(v, (int, float)) and not isinstance(v, bool)
            else str(v)
            for v in row
        )

    try:
        used = [False] * len(act_rows)
        for er in exp_rows:
            found = False
            for i, ar in enumerate(act_rows):
                if used[i] or len(ar) != len(er):
                    continue
                if all(_cell_equal(a, e, tolerance) for a, e in zip(ar, er)):
                    used[i] = True
                    found = True
                    break
            if not found:
                return False
        return True
    except Exception:
        return sorted(key(r) for r in act_rows) == sorted(key(r) for r in exp_rows)


def _rows_multiset_eq(act_rows, exp_rows, row_eq) -> bool:
    if len(act_rows) != len(exp_rows):
        return False
    used = [False] * len(act_rows)
    for er in exp_rows:
        found = False
        for i, ar in enumerate(act_rows):
            if used[i] or not row_eq(ar, er):
                continue
            used[i] = True
            found = True
            break
        if not found:
            return False
    return True


def required_numeric_values(case: dict) -> list[float]:
    """从 oracle payload 提取必答数值（年份类整数不算必答数值）。"""
    oracle_name = case.get("expected", {}).get("oracle")
    if not oracle_name:
        return []
    from tests.analysis_eval.oracle import compute

    payload = compute(oracle_name)
    if payload["kind"] == "scalar":
        v = payload.get("value")
        return [float(v)] if isinstance(v, (int, float)) and not isinstance(v, bool) else []
    vals = []
    for row in payload.get("rows", []):
        for v in row:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if float(v).is_integer() and 1900 <= v <= 2100:
                    continue
                vals.append(float(v))
    return vals


def grade_answer_numbers(case: dict, answer_text: str) -> dict:
    """报告数字判定：必答数值是否出现、额外无依据数字清单。"""
    required = required_numeric_values(case)
    tol = case.get("expected", {}).get("tolerance") or {"abs": 0.01}
    nums = extract_numbers(answer_text)
    matched_required = []
    used_idx = set()
    for rv in required:
        hit = None
        for i, n in enumerate(nums):
            if i in used_idx:
                continue
            if _tol_accept(n["value"], rv, tol):
                hit = i
                break
        if hit is not None:
            used_idx.add(hit)
            matched_required.append(rv)
    non_year = [n for i, n in enumerate(nums) if i not in used_idx and not _is_year(n["value"])]
    if not required:
        return {
            "required_total": 0,
            "correct": 0,
            "answered": 0,
            "extra_numbers": [n["raw"] for n in non_year],
            "missing": [],
            "passed": True,
        }
    # 标量题：出现任何非年份数字即视为“已答”；表格题：匹配数即已答正确数
    extracted_non_year = [n for n in nums if not _is_year(n["value"])]
    if len(required) == 1:
        answered = 1 if extracted_non_year else 0
    else:
        answered = max(len(matched_required), min(len(extracted_non_year), len(required)))
    correct = len(matched_required)
    missing = [rv for rv in required if rv not in matched_required]
    return {
        "required_total": len(required),
        "correct": correct,
        "answered": answered,
        "extra_numbers": [n["raw"] for n in non_year],
        "missing": missing,
        "passed": correct == len(required),
    }


def _norm_text(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _text_variants(value) -> list[str]:
    s = str(value).strip()
    vs = [s]
    if re.fullmatch(r"Q([1-4])", s, re.IGNORECASE):
        q = int(s[1])
        zh = "一二三四"[q - 1]
        vs += [f"q{q}", f"{zh}季度", f"第{q}季度", f"第{zh}季度"]
    m = re.fullmatch(r"(20\d{2})-(\d{2})-(\d{2})", s)
    if m:
        vs.append(f"{m.group(1)}年{int(m.group(2))}月{int(m.group(3))}日")
    m2 = re.fullmatch(r"(20\d{2})-(\d{2})", s)
    if m2:
        vs.append(f"{m2.group(1)}年{int(m2.group(2))}月")
    return sorted({_norm_text(v) for v in vs})


def _text_mentioned(norm_answer: str, value) -> bool:
    return any(v in norm_answer for v in _text_variants(value))


def _find_text_position(norm_answer: str, value, start: int = 0) -> tuple[int, bool]:
    """返回 (首次命中位置, 是否在 start 之前已出现)。"""
    hits = [norm_answer.find(v, start) for v in _text_variants(value)]
    hits = [h for h in hits if h >= 0]
    if hits:
        return min(hits), False
    earlier = [_text_mentioned(norm_answer[:start], value)]
    return -1, any(earlier)


def grade_live_answer(case: dict, answer: str) -> dict:
    """按答案类型评分真实模型自由文本（text/numeric/table/ranking/refusal/chart）。

    返回 {"passed", "reasons", "number_stats", "type"}。空答案一律不通过。
    """
    expected = case.get("expected", {})
    kind = expected.get("kind")
    text = (answer or "").strip()
    norm = _norm_text(text)
    reasons: list[str] = []

    if kind in ("refusal", "observation"):
        has_refusal = any(w in text for w in _REFUSAL_WORDS)
        mentions = all(k in text for k in expected.get("must_mention", []))
        nums = [n for n in extract_numbers(text) if not _is_year(n["value"])]
        if not text:
            reasons.append("答案为空")
        if not has_refusal:
            reasons.append("未明确说明数据不支持/无法回答")
        if not mentions:
            reasons.append("缺少关键词")
        if nums:
            reasons.append("拒答题给出了无依据数值")
        return {
            "passed": not reasons,
            "reasons": reasons,
            "type": "refusal",
            "number_stats": {
                "required_total": 0,
                "correct": 0,
                "answered": 0,
                "extra_numbers": [n["raw"] for n in nums],
                "missing": [],
                "passed": not reasons,
            },
        }

    if kind == "chart_only":
        mentions = all(k in text for k in expected.get("must_mention", []))
        if not text:
            reasons.append("答案为空")
        if not mentions:
            reasons.append("未体现图表切换意图")
        return {
            "passed": not reasons,
            "reasons": reasons,
            "type": "chart_only",
            "number_stats": {
                "required_total": 0,
                "correct": 0,
                "answered": 0,
                "extra_numbers": [],
                "missing": [],
                "passed": not reasons,
            },
        }

    oracle_name = expected.get("oracle")
    from tests.analysis_eval.oracle import compute

    payload = compute(oracle_name) if oracle_name else {}
    tolerance = dict(expected.get("tolerance") or {"abs": 0.01})
    if expected.get("unit") == "%" and tolerance.get("abs") is not None:
        tolerance["abs"] = max(float(tolerance["abs"]), 0.05)
    stats = grade_answer_numbers(case, text)
    if not text:
        reasons.append("答案为空")

    if not text:
        pass
    elif payload.get("kind") == "scalar" and isinstance(payload.get("value"), str):
        target = payload["value"]
        if not _text_mentioned(norm, target):
            reasons.append(f"答案未包含期望结果: {target}")
    elif expected.get("kind") == "scalar" or payload.get("kind") == "scalar":
        if not stats["passed"]:
            reasons.append(f"数值缺失/错误: {stats['missing']}")
    else:
        rows = payload.get("rows", [])
        numeric_cells = [
            v for r in rows for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)
        ]
        string_cells = [str(v) for r in rows for v in r if isinstance(v, str) and str(v).strip()]
        nums = extract_numbers(text)
        used: set[int] = set()
        missing_nums = []
        for v in numeric_cells:
            hit = None
            for idx, n in enumerate(nums):
                if idx in used:
                    continue
                if _tol_accept(n["value"], v, tolerance):
                    hit = idx
                    break
            if hit is None:
                missing_nums.append(v)
            else:
                used.add(hit)
        if missing_nums:
            reasons.append(f"表格/排名数值缺失/错误: {missing_nums[:5]}")
        missing_text = []
        seen = set()
        for s in string_cells:
            if s in seen:
                continue
            seen.add(s)
            if not _text_mentioned(norm, s):
                missing_text.append(s)
        if missing_text:
            reasons.append(f"表格/排名关键项缺失: {missing_text[:5]}")
        if kind == "ranking":
            pos = 0
            order_bad = []
            for row in rows:
                row_strs = [str(v) for v in row if isinstance(v, str) and str(v).strip()]
                key = " ".join(row_strs) if row_strs else row[0]
                idx, earlier = _find_text_position(norm, key, pos)
                if idx < 0:
                    order_bad.append(str(key))
                else:
                    pos = idx + 1
            if order_bad and not missing_text:
                reasons.append(f"排名顺序与标准答案不一致: {order_bad[:3]}")

    must_mention = expected.get("must_mention") or []
    missing_must = [k for k in must_mention if not _text_mentioned(norm, k)]
    if missing_must:
        reasons.append(f"缺少必答要素: {missing_must}")

    passed = not reasons
    return {
        "passed": passed,
        "reasons": reasons,
        "type": payload.get("kind", kind or "unknown"),
        "number_stats": stats,
    }


def grade_live_case(
    case: dict,
    answer: str,
    transport_ok: bool = True,
    step_agents: list[str] | None = None,
    needs_manual_review: bool = False,
) -> dict:
    """真实模型单题评分记录（正文文本/数值/表格/排名 + 拒答/切图）。"""
    kind = (case.get("expected") or {}).get("kind")
    if kind in ("refusal", "observation", "chart_only"):
        sql_calls = sum(1 for a in (step_agents or []) if "sql" in str(a).lower())
        return grade_case(
            case,
            {
                "transport_ok": transport_ok,
                "sql": "",
                "error": None,
                "columns": [],
                "rows": [],
                "answer_text": answer,
                "sql_calls": sql_calls,
                "needs_manual_review": needs_manual_review,
            },
        )
    res = grade_live_answer(case, answer)
    passed = bool(transport_ok) and res["passed"] and not needs_manual_review
    reasons = list(res["reasons"])
    if not transport_ok:
        reasons.insert(0, "传输未完成")
    return {
        "id": case["id"],
        "category": case.get("category", ""),
        "observation": bool(case.get("observation", False)),
        "passed": passed,
        "stages": {
            "transport": bool(transport_ok),
            "sql_exec": None,
            "result_correct": bool(res["passed"]),
            "report_facts": None if needs_manual_review else bool(res["passed"]),
        },
        "first_error_stage": None
        if passed
        else (
            "transport"
            if not transport_ok
            else ("manual_review" if needs_manual_review else "report_facts")
        ),
        "reasons": reasons,
        "number_stats": res["number_stats"],
        "needs_manual_review": needs_manual_review,
    }


def grade_case(case: dict, result: dict) -> dict:
    """判定单题，返回 stages / first_error_stage / 数字统计。

    result 字段：transport_ok, sql, error, columns, rows, answer_text,
    sql_calls, needs_manual_review。
    """
    expected = case.get("expected", {})
    kind = expected.get("kind")
    answer = result.get("answer_text") or ""
    stages = {"transport": bool(result.get("transport_ok", True))}
    reasons = []

    if kind in ("refusal", "observation"):
        stages["sql_exec"] = None  # 跳过不算通过
        has_refusal = any(w in answer for w in _REFUSAL_WORDS)
        mentions = all(k in answer for k in expected.get("must_mention", []))
        nums = [n for n in extract_numbers(answer) if not _is_year(n["value"])]
        ok = has_refusal and mentions and not nums
        stages["result_correct"] = ok
        stages["report_facts"] = ok
        if not ok:
            if not has_refusal:
                reasons.append("未明确说明数据不支持/无法回答")
            if not mentions:
                reasons.append("缺少关键词")
            if nums:
                reasons.append("拒答题给出了无依据数值")
        number_stats = {
            "required_total": 0,
            "correct": 0,
            "answered": 0,
            "extra_numbers": [n["raw"] for n in nums],
            "missing": [],
            "passed": ok,
        }
    elif kind == "chart_only":
        stages["sql_exec"] = None
        mentions = all(k in answer for k in expected.get("must_mention", []))
        zero_sql = int(result.get("sql_calls", 0) or 0) == 0
        ok = mentions and zero_sql
        stages["result_correct"] = ok
        stages["report_facts"] = True
        if not zero_sql:
            reasons.append(f"切图触发了 {result.get('sql_calls')} 次 SQL")
        if not mentions:
            reasons.append("未体现折线图意图")
        number_stats = {
            "required_total": 0,
            "correct": 0,
            "answered": 0,
            "extra_numbers": [],
            "missing": [],
            "passed": True,
        }
    else:
        sql = result.get("sql") or ""
        error = result.get("error")
        sql_exec_ok = bool(sql.strip()) and not error
        stages["sql_exec"] = sql_exec_ok
        if not sql_exec_ok:
            reasons.append(f"SQL 未执行成功: {error or 'empty sql'}")
        from tests.analysis_eval.oracle import compute

        oracle_name = expected.get("oracle")
        payload = compute(oracle_name) if oracle_name else {}
        tolerance = expected.get("tolerance") or {"abs": 0.01}
        if sql_exec_ok:
            if kind == "scalar" or (payload.get("kind") == "scalar"):
                ok = compare_scalar(payload, result.get("rows"), result.get("columns"), tolerance)
            else:
                ok = compare_rows(
                    payload,
                    result.get("rows"),
                    result.get("columns"),
                    tolerance,
                    ordered=(kind == "ranking"),
                )
            stages["result_correct"] = ok
            if not ok:
                reasons.append("查询结果与 oracle 不一致")
        else:
            stages["result_correct"] = False
        number_stats = grade_answer_numbers(case, answer)
        stages["report_facts"] = number_stats["passed"]
        if not number_stats["passed"]:
            reasons.append(f"报告数字缺失/错误: {number_stats['missing']}")

    if result.get("needs_manual_review"):
        stages["report_facts"] = None
        reasons.append("自由文本未能可靠解析，待人工复核")

    first_error = None
    for name in ("transport", "sql_exec", "result_correct", "report_facts"):
        if stages.get(name) is False:
            first_error = name
            break
    # 整题正确：所有适用阶段通过（None=跳过不计通过也不计错）
    passed = all(stages.get(n) is not False for n in stages) and first_error is None
    # 关键阶段必须非 None（refusal 必须 result_correct 为 True）
    if kind not in ("refusal", "observation", "chart_only") and stages.get("sql_exec") is not True:
        passed = False
    if (
        kind in ("refusal", "observation", "chart_only")
        and stages.get("result_correct") is not True
    ):
        passed = False
    return {
        "id": case["id"],
        "category": case.get("category", ""),
        "observation": bool(case.get("observation", False)),
        "passed": passed,
        "stages": stages,
        "first_error_stage": first_error,
        "reasons": reasons,
        "number_stats": number_stats,
    }
