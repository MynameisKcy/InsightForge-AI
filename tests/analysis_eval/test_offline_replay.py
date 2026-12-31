"""离线回放：48 题 golden SQL 真实执行 DuckDB → 判分 → 指标聚合（无 LLM/无网络）。"""
import pytest

from tests.analysis_eval.cases import CASE_BY_ID, CASES
from tests.analysis_eval.replay import (
    close_connections,
    open_connections,
    run_offline_case,
)
from tests.analysis_eval.report import build_report


@pytest.fixture(scope="module")
def connections():
    conns = open_connections()
    yield conns
    close_connections(conns)


@pytest.fixture(scope="module")
def offline_records(connections):
    records = []
    for case in CASES:
        rec = run_offline_case(case, connections)
        rec["transport_ok"] = True
        records.append(rec)
    return records


def test_all_48_cases_replay_and_pass(offline_records):
    failed = [(r["id"], r["reasons"]) for r in offline_records if not r["passed"]]
    assert failed == []


def test_report_metrics_snapshot(offline_records):
    report = build_report(offline_records, mode="offline", meta={"source": "golden"})
    assert report["mode"] == "offline"
    assert report["transport_completion_rate"] == 1.0
    assert report["whole_question_accuracy"] == 1.0
    assert report["denominators"]["all_questions"] == 48
    assert report["denominators"]["main_questions"] == 46
    assert report["denominators"]["observation_questions"] == 2
    assert report["number_coverage"] == 1.0
    assert report["number_accuracy"] == 1.0
    assert report["numbers"]["required_total"] > 0
    assert len(report["questions"]) == 48
    assert report["error_distribution"] == {}


def test_offline_report_is_repeatable(connections, offline_records):
    again = [run_offline_case(c, connections) for c in CASES]
    for r in again:
        r["transport_ok"] = True
    assert build_report(again, mode="offline") == build_report(offline_records, mode="offline")


def test_injected_wrong_answer_located_at_result_stage(connections):
    case = CASE_BY_ID["time_001"]
    bad = dict(case, golden_sql=(
        "SELECT ROUND((s24 - s25) / s25 * 100, 4) AS 同比增长率 FROM ("
        "SELECT SUM(CASE WHEN 订单日期 >= '2025-01-01' AND 订单日期 < '2026-01-01' "
        "THEN 数量 * 单价 ELSE 0 END) AS s25, "
        "SUM(CASE WHEN 订单日期 >= '2024-01-01' AND 订单日期 < '2025-01-01' "
        "THEN 数量 * 单价 ELSE 0 END) AS s24 FROM transactions) t"
    ))
    rec = run_offline_case(bad, connections)
    assert rec["passed"] is False
    assert rec["first_error_stage"] == "result_correct"

    missing_region = dict(case, golden_sql=(
        "SELECT ROUND((s25 - s24) / s24 * 100, 4) AS 同比增长率 FROM ("
        "SELECT SUM(CASE WHEN 订单日期 >= '2025-01-01' AND 订单日期 < '2026-01-01' "
        "THEN 数量 * 单价 ELSE 0 END) AS s25, "
        "SUM(CASE WHEN 订单日期 >= '2024-01-01' AND 订单日期 < '2025-01-01' "
        "THEN 数量 * 单价 ELSE 0 END) AS s24 FROM transactions) t"
    ))
    rec2 = run_offline_case(missing_region, connections)
    assert rec2["passed"] is True  # 本题口径本就未限定地区（校验口径归 B1 校验器）


def test_multi_turn_inheritance_violation_detected(connections):
    case = CASE_BY_ID["mt_001"]
    broken_turns = [dict(t) for t in case["turns"]]
    broken_turns[-1] = dict(
        broken_turns[-1],
        golden_sql="SELECT 1 AS x",
    )
    broken = dict(case, turns=broken_turns, golden_sql=broken_turns[-1]["golden_sql"])
    rec = run_offline_case(broken, connections)
    assert rec["passed"] is False
    assert any("继承" in r for r in rec["reasons"])


def test_report_numbers_zero_samples_null():
    report = build_report([], mode="live")
    assert report["samples"] == 0
    assert report["transport_completion_rate"] is None
    assert report["whole_question_accuracy"] is None
    assert report["number_accuracy"] is None
    assert report["number_coverage"] is None
    assert report["performance"]["completion_p50_s"] is None
    assert report["performance"]["cost_per_correct_answer"] is None


def test_report_performance_excludes_failure_durations():
    records = [
        {"id": "a", "category": "basic", "passed": True, "transport_ok": True,
         "completion_s": 2.0, "first_content_s": 0.5,
         "metrics": {"cost_cny": 0.1}, "stages": {}, "first_error_stage": None,
         "number_stats": {"required_total": 1, "answered": 1, "correct": 1,
                          "extra_numbers": []}},
        {"id": "b", "category": "basic", "passed": False, "transport_ok": False,
         "completion_s": 60.0, "first_content_s": None, "metrics": None,
         "stages": {"transport": False}, "first_error_stage": "transport",
         "number_stats": {"required_total": 1, "answered": 0, "correct": 0,
                          "extra_numbers": []}},
    ]
    report = build_report(records, mode="live")
    assert report["transport_completion_rate"] == 0.5
    assert report["whole_question_accuracy"] == 0.5
    assert report["performance"]["completion_p50_s"] == 2.0
    assert report["performance"]["failure_count"] == 1
    assert report["performance"]["metrics_unknown"] == 1
    assert report["performance"]["total_cost_cny"] == 0.1
    assert report["performance"]["cost_per_correct_answer"] == 0.1
    assert report["number_accuracy"] == 1.0
    assert report["number_coverage"] == 0.5
