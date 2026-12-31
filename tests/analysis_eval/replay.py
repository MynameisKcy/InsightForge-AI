"""离线回放：golden SQL 在真实 DuckDB 上执行 → grader 判分 → 汇总报告。

不调用任何 LLM；用于验证 oracle/grader/指标与题库在 fixture 上的可重复性。
"""
import json
from pathlib import Path

import duckdb

from tests.analysis_eval.cases import CASES, dataset_path
from tests.analysis_eval.graders import grade_case
from tests.analysis_eval.oracle import compute

EVAL_DIR = Path(__file__).resolve().parent
FROZEN_FILE = EVAL_DIR / "frozen_expected.json"


def freeze_expected() -> dict:
    oracles = {}
    for case in CASES:
        name = case.get("expected", {}).get("oracle")
        if name:
            oracles[name] = compute(name)
    payload = {"oracles": oracles, "case_count": len(CASES)}
    FROZEN_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def load_frozen() -> dict:
    return json.loads(FROZEN_FILE.read_text(encoding="utf-8"))


def _fmt_num(v, unit):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if unit == "%":
        return f"{float(v):.1f}%"
    if float(v).is_integer():
        return str(int(v))
    return f"{float(v):.2f}"


def render_reference_answer(case: dict) -> str:
    """把 oracle 结果渲染成参考回答（供离线回放检验 report_facts grader）。"""
    expected = case.get("expected", {})
    kind = expected.get("kind")
    if kind in ("refusal", "observation"):
        return case.get("golden_answer", "数据中没有相关字段，无法回答。")
    if kind == "chart_only":
        return "已切换为折线图展示。"
    oracle_name = expected.get("oracle")
    payload = compute(oracle_name)
    unit = expected.get("unit", "")
    if payload["kind"] == "scalar":
        v = payload["value"]
        if isinstance(v, str):
            return f"结果是 {v}。"
        return f"结果是 {_fmt_num(v, unit)}{'' if unit == '%' else unit}。"
    cols = payload.get("columns", [])
    rows = payload.get("rows", [])
    parts = []
    for row in rows:
        cells = []
        for c, v in zip(cols, row):
            if v is None:
                cells.append(f"{c}=无数据")
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                cells.append(f"{c}={_fmt_num(v, unit)}{'' if unit == '%' else unit}")
            else:
                cells.append(f"{c}={v}")
        parts.append("，".join(cells))
    return "；".join(parts) + f"（共 {len(rows)} 行）。"


def _check_inheritance(case: dict, sql: str) -> list[str]:
    problems = []
    sql_u = (sql or "").upper()
    for cond in case.get("must_inherit", []):
        typ, val = cond.get("type"), cond.get("value")
        if typ == "filter":
            if str(val) not in (sql or ""):
                problems.append(f"未继承筛选条件 {cond.get('column')}={val}")
        elif typ == "grain":
            if str(val) == "quarter":
                if "QUARTER" not in sql_u:
                    problems.append("未继承时间粒度 quarter")
            elif str(val).upper() not in sql_u:
                problems.append(f"未继承时间粒度 {val}")
        elif typ == "time_range":
            if str(val) not in (sql or ""):
                problems.append(f"未继承时间范围 {val}")
        elif typ == "limit":
            if f"LIMIT {val}" not in sql_u:
                problems.append(f"未继承 LIMIT {val}")
    return problems


def run_offline_case(case: dict, connections: dict) -> dict:
    """在真实 DuckDB 上执行 golden SQL 并判分，返回单题结果记录。"""
    kind = case.get("expected", {}).get("kind")
    dataset = case["dataset"]
    conn = connections.get(dataset)
    sql_calls = 0
    sql = ""
    error = None
    columns: list = []
    rows: list = []

    if kind not in ("refusal", "observation", "chart_only"):
        turns = case.get("turns") or [case]
        for turn in turns:
            turn_sql = turn.get("golden_sql")
            if not turn_sql:
                continue
            sql_calls += 1
            sql = turn_sql
            try:
                cur = conn.execute(turn_sql)
                columns = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchall()]
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                columns, rows = [], []
                break

    answer_text = (case.get("golden_answer") if kind in ("refusal", "observation")
                   else render_reference_answer(case))
    result = {
        "transport_ok": True,
        "sql": sql,
        "error": error,
        "columns": columns,
        "rows": rows,
        "answer_text": answer_text,
        "sql_calls": sql_calls,
    }
    graded = grade_case(case, result)
    if case.get("turns"):
        problems = _check_inheritance(case, sql)
        if problems:
            graded["passed"] = False
            graded["stages"]["result_correct"] = False
            graded["reasons"].extend(problems)
            if not graded["first_error_stage"]:
                graded["first_error_stage"] = "result_correct"
    return graded


def open_connections() -> dict:
    conns = {}
    for ds in ("sales", "students", "hr", "equipment"):
        conn = duckdb.connect(database=":memory:")
        path = str(dataset_path(ds)).replace("'", "''")
        conn.execute(f"CREATE TABLE transactions AS SELECT * FROM read_csv_auto('{path}')")
        conns[ds] = conn
    return conns


def close_connections(connections: dict) -> None:
    for conn in connections.values():
        try:
            conn.close()
        except Exception:
            pass
