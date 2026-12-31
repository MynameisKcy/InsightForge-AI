"""grader 规则单测：容差、百分比、表格对齐、排名顺序、拒答、数字抽取、首个错误阶段。"""
from tests.analysis_eval.cases import CASE_BY_ID
from tests.analysis_eval.graders import (
    compare_rows,
    compare_scalar,
    extract_numbers,
    grade_answer_numbers,
    grade_case,
)
from tests.analysis_eval.oracle import compute


def _scalar_result(value, answer, error=None, sql="SELECT 1"):
    return {
        "transport_ok": True, "sql": sql, "error": error,
        "columns": ["v"], "rows": [[value]], "answer_text": answer, "sql_calls": 1,
    }


def test_scalar_yoy_rounded_display_and_tolerance():
    case = CASE_BY_ID["time_001"]
    expected = compute(case["expected"]["oracle"])["value"]
    # 展示一位小数容差 0.05 个百分点
    assert compare_scalar({"value": expected}, [[round(expected, 1)]], ["v"], {"abs": 0.05})
    assert not compare_scalar({"value": expected}, [[round(expected, 1) + 0.2]], ["v"], {"abs": 0.05})


def test_scalar_wrong_formula_is_detected():
    case = CASE_BY_ID["time_001"]
    # 交换分子分母 / 环比错误结果
    wrong = round(-0.2, 1)
    graded = grade_case(case, _scalar_result(wrong, f"同比增长 {wrong}%"))
    assert graded["passed"] is False
    assert graded["stages"]["result_correct"] is False
    assert graded["first_error_stage"] == "result_correct"


def test_table_is_order_insensitive_but_ranking_is_ordered():
    payload = {"columns": ["区域", "销售额"], "rows": [["华东", 100.0], ["华北", 80.0]]}
    cols = ["区域", "销售额"]
    rows_swapped = [["华北", 80.0], ["华东", 100.0]]
    assert compare_rows(payload, rows_swapped, cols, {"abs": 0.01}, ordered=False) is True
    assert compare_rows(payload, rows_swapped, cols, {"abs": 0.01}, ordered=True) is False
    assert compare_rows(payload, [[
        ["华东", 100.0], ["华北", 80.0]
    ][0]], cols, {"abs": 0.01}, ordered=True) is False


def test_ranking_tie_order_allowed_and_columns_aligned_by_name():
    payload = {"columns": ["产品", "销售额"], "rows": [["A", 10.0], ["B", 10.0]]}
    cols = ["销售额", "产品"]
    rows = [[10.0, "B"], [10.0, "A"]]
    assert compare_rows(payload, rows, cols, {"abs": 0.01}, ordered=True) is True


def test_table_missing_rows_or_column_mismatch_fails():
    payload = {"columns": ["区域", "销售额"], "rows": [["华东", 100.0], ["华北", 80.0]]}
    assert not compare_rows(payload, [["华东", 100.0]], ["区域", "销售额"], {"abs": 0.01}, ordered=False)
    assert not compare_rows(payload, [["华东", "x"], ["华北", 80.0]], ["区域", "销售额"],
                            {"abs": 0.01}, ordered=False)


def test_refusal_must_not_give_number_and_lists_reason():
    case = CASE_BY_ID["un_001"]
    good = grade_case(case, {
        "transport_ok": True, "sql": "", "error": None, "columns": [], "rows": [],
        "answer_text": "数据中没有复购率字段，无法计算。", "sql_calls": 0,
    })
    assert good["passed"] is True
    bad = grade_case(case, {
        "transport_ok": True, "sql": "", "error": None, "columns": [], "rows": [],
        "answer_text": "复购率是 23.6%。", "sql_calls": 0,
    })
    assert bad["passed"] is False
    assert any("拒答" in r or "无法" in r for r in bad["reasons"])


def test_extract_numbers_units_and_thousands():
    nums = extract_numbers("收入 1,234.50 元，增长 23.6%，约 1.2 万元，目标 3 亿")
    values = [n["value"] for n in nums]
    assert 1234.5 in values
    assert 23.6 in values
    assert 12000 in values
    assert 3e8 in values


def test_number_coverage_extra_unsupported_and_missing_facts():
    case = CASE_BY_ID["time_001"]
    expected = compute(case["expected"]["oracle"])["value"]
    rendered = f"同比增长 {expected:.1f}%，另外提到 99.9。"
    stats = grade_answer_numbers(case, rendered)
    assert stats["required_total"] == 1
    assert stats["correct"] == 1
    assert stats["passed"] is True
    assert "99.9" in stats["extra_numbers"]

    missing = grade_answer_numbers(case, "同比增长了很多。")
    assert missing["passed"] is False
    assert missing["answered"] == 0
    assert missing["missing"] == [expected]


def test_sql_failure_located_at_sql_exec():
    case = CASE_BY_ID["basic_001"]
    graded = grade_case(case, {
        "transport_ok": True, "sql": "SELECT * FROM nope", "error": "Binder Error",
        "columns": [], "rows": [], "answer_text": "结果是 120。", "sql_calls": 1,
    })
    assert graded["passed"] is False
    assert graded["first_error_stage"] == "sql_exec"


def test_report_missing_fact_located_at_report_facts():
    case = CASE_BY_ID["basic_001"]
    expected = compute(case["expected"]["oracle"])["value"]
    graded = grade_case(case, _scalar_result(expected, "结果如下。"))
    assert graded["stages"]["result_correct"] is True
    assert graded["stages"]["report_facts"] is False
    assert graded["first_error_stage"] == "report_facts"


def test_chart_only_requires_zero_sql_and_chart_mention():
    case = CASE_BY_ID["mt_003"]
    ok = grade_case(case, {
        "transport_ok": True, "sql": "", "error": None, "columns": [], "rows": [],
        "answer_text": "已切换为折线图。", "sql_calls": 0,
    })
    assert ok["passed"] is True
    bad = grade_case(case, {
        "transport_ok": True, "sql": "SELECT 1", "error": None, "columns": [], "rows": [],
        "answer_text": "已切换为折线图。", "sql_calls": 1,
    })
    assert bad["passed"] is False
