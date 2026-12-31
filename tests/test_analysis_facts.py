"""B1 事实与校验：§1 样例、边界用例、注入错误原因、预算耗尽降级。"""
import json
from decimal import Decimal

import duckdb

from agents.analysis_facts import (
    AnalysisVersion,
    CheckResult,
    Fact,
    build_facts_and_checks,
    check_report_facts,
    finalize_report,
)
from agents.analysis_spec import (
    parse_analysis_spec,
)
from agents.sql_agent import SQLAgent

EXAMPLE_CSV = (
    "日期,地区,金额\n"
    "2024-01-01,华东,60\n"
    "2024-12-31,华东,40\n"
    "2025-01-01,华东,80\n"
    "2025-12-31,华东,43.60\n"
    "2025-12-31,华南,500\n"
    "2026-01-01,华东,900\n"
)

EXAMPLE_QUERY = "2025 年华东销售额同比增长多少？"


class FakeDB:
    def __init__(self, csv_text: str, table: str = "transactions"):
        self.conn = duckdb.connect()
        tmp = "tmp_facts_test.csv"
        self._tmp = tmp
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(csv_text)
        path = tmp.replace("'", "''")
        self.conn.execute(
            f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto('{path}', header=true)")
        self.table_name = table

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
        import os
        try:
            os.remove(self._tmp)
        except OSError:
            pass

    def query_df(self, sql: str):
        return self.conn.execute(sql).fetchdf()

    def execute_fetchall(self, sql: str):
        return self.conn.execute(sql).fetchall()

    def get_table_names(self):
        return ["transactions"]

    def get_enhanced_schema_text(self, tables=None, compact=True):
        return "表 transactions（日期 DATE, 地区 VARCHAR, 金额 DOUBLE）"


def _example_spec(db: FakeDB):
    cols = [{"name": r[0], "type": str(r[1])} for r in db.execute_fetchall("DESCRIBE transactions")]
    return parse_analysis_spec(
        EXAMPLE_QUERY, cols, dataset_id="annual", revision="rev1",
        table="transactions", sample_values={"地区": ["华东", "华南"]})


def _good_spec_sql():
    return ("SELECT SUM(CASE WHEN 日期 >= '2025-01-01' AND 日期 < '2026-01-01' "
            "THEN 金额 ELSE NULL END) AS cur, "
            "SUM(CASE WHEN 日期 >= '2024-01-01' AND 日期 < '2025-01-01' "
            "THEN 金额 ELSE NULL END) AS prev "
            "FROM transactions WHERE 地区 = '华东'")


def _bad_missing_region_sql():
    return _good_spec_sql().replace(" WHERE 地区 = '华东'", "")


class _Resp:
    def __init__(self, content):
        self.content = content
        self.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}


class FakeModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        content = self.responses.pop(0) if self.responses else "```sql\nSELECT 1\n```"
        return _Resp(content)


def test_parse_spec_example_and_render_summary():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, clar = _example_spec(db)
        assert clar == ""
        assert spec is not None
        assert spec.metric == "金额"
        assert spec.metric_label == "销售额"
        assert spec.aggregation == "sum"
        assert spec.filters == [{"column": "地区", "op": "=", "value": "华东"}]
        assert spec.period == {"column": "日期", "start": "2025-01-01", "end": "2026-01-01"}
        assert spec.comparison == "yoy"
        assert spec.grain == "year"
        assert spec.unit == "元"

        verdict = build_facts_and_checks(spec, db=db, table="transactions", enforce=True)
        assert verdict["published"] is True
        assert verdict["blocked"] is False
        facts = {f.id: f for f in verdict["facts"]}
        assert facts["fact_current"].value == Decimal("123.6")
        assert facts["fact_prior"].value == Decimal("100.0")
        assert Decimal(facts["fact_yoy"].value) == Decimal("23.6")
        assert facts["fact_yoy"].input_ids == ["fact_current", "fact_prior"]
        assert facts["fact_yoy"].formula_id == "yoy"
        # 展示时才舍入
        assert verdict["summary"]["text"] == (
            "华东 2025 年销售额为 123.60 元，2024 年为 100.00 元，同比增长 23.6%。"
        )
        assert verdict["summary"]["verified"] is True
        # source_ref 不含 SQL/明细数据
        ref = facts["fact_current"].source_ref
        assert ref["revision"] == "rev1"
        assert "sql" not in json.dumps(ref, ensure_ascii=False).lower()
    finally:
        db.close()


def test_spec_clarifies_ambiguous_date_and_metric():
    cols = [
        {"name": "下单日期", "type": "DATE"},
        {"name": "发货日期", "type": "DATE"},
        {"name": "地区", "type": "VARCHAR"},
        {"name": "金额", "type": "DOUBLE"},
    ]
    spec, clar = parse_analysis_spec(
        "2025 年华东销售额是多少？", cols, table="t",
        sample_values={"地区": ["华东"]})
    assert spec is None and "多个日期列" in clar

    cols2 = [
        {"name": "日期", "type": "DATE"},
        {"name": "地区", "type": "VARCHAR"},
        {"name": "金额", "type": "DOUBLE"},
        {"name": "数量", "type": "BIGINT"},
        {"name": "单价", "type": "DOUBLE"},
    ]
    spec2, clar2 = parse_analysis_spec(
        "2025 年华东销售额是多少？", cols2, table="t",
        sample_values={"地区": ["华东"]})
    assert spec2 is None and "多个可能的指标口径" in clar2


def test_missing_region_injected_conflict_reason_and_block():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, _ = _example_spec(db)
        verdict = build_facts_and_checks(
            spec, sql=_bad_missing_region_sql(),
            sql_result={"error": None, "dataframe_json": "[{\"cur\": 623.6, \"prev\": 100}]"},
            db=db, table="transactions", enforce=True)
        codes = {(c["code"], c["status"]) for c in verdict["checks"]}
        assert ("missing_filter", "conflict") in codes
        assert any("地区=华东" in c["reason"] for c in verdict["checks"])
        assert verdict["blocked"] is True
        assert verdict["published"] is False
        assert verdict["facts"] == []
        # 旁路阶段：仍记录冲突，但不拦截
        bypass = build_facts_and_checks(
            spec, sql=_bad_missing_region_sql(),
            sql_result={"error": None, "dataframe_json": "[{\"cur\": 623.6, \"prev\": 100}]"},
            db=db, table="transactions", enforce=False)
        assert bypass["published"] is True
        assert bypass["blocked"] is True
    finally:
        db.close()


def test_yoy_formula_injected_swapped_detected_and_replaced():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, _ = _example_spec(db)
        # 误写为环比/交换分子分母：SQL 带除法并返回错误百分比
        bad_sql = ("SELECT SUM(CASE WHEN 日期 >= '2025-01-01' AND 日期 < '2026-01-01' "
                   "THEN 金额 ELSE NULL END) AS cur, "
                   "SUM(CASE WHEN 日期 >= '2024-01-01' AND 日期 < '2025-01-01' "
                   "THEN 金额 ELSE NULL END) AS prev, "
                   "(SUM(CASE WHEN 日期 >= '2024-01-01' AND 日期 < '2025-01-01' THEN 金额 ELSE 0 END) "
                   "/ SUM(CASE WHEN 日期 >= '2025-01-01' AND 日期 < '2026-01-01' THEN 金额 ELSE 1 END) "
                   "* 100) AS yoy FROM transactions WHERE 地区 = '华东'")
        result = {
            "error": None,
            "dataframe_json": json.dumps([{"cur": 123.6, "prev": 100.0, "yoy": -19.0939}]),
        }
        verdict = build_facts_and_checks(spec, sql=bad_sql, sql_result=result,
                                         db=db, table="transactions", enforce=True)
        codes = {c["code"] for c in verdict["checks"]}
        assert "yoy_formula_mismatch" in codes
        assert any("已替换为复算值" in c["reason"] for c in verdict["checks"])
        # 派生值被替换为正确的复算值，其余事实仍发布
        yoy = [f for f in verdict["facts"] if f.id == "fact_yoy"][0]
        assert Decimal(yoy.value) == Decimal("23.6")
        assert verdict["published"] is True
        assert "23.6%" in verdict["summary"]["text"]
    finally:
        db.close()


def test_date_boundary_and_grain_injected_conflicts():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, _ = _example_spec(db)
        bad_date = ("SELECT 0 AS x FROM transactions WHERE 地区 = '华东' "
                    "AND 日期 >= '2025-01-01' AND 日期 < '2025-12-31' "
                    "AND 日期 >= '2024-01-01'")
        verdict = build_facts_and_checks(
            spec, sql=bad_date,
            sql_result={"error": None, "dataframe_json": "[{\"x\": 0}]"},
            db=db, table="transactions", enforce=True)
        codes = {c["code"] for c in verdict["checks"]}
        assert "date_boundary_mismatch" in codes

        bad_grain = _good_spec_sql().replace(
            "SELECT", "SELECT STRFTIME(日期, '%Y-%m') AS m, ")
        bad_grain = bad_grain.replace("FROM transactions", "FROM transactions GROUP BY 1")
        v2 = build_facts_and_checks(
            spec, sql=bad_grain,
            sql_result={"error": None, "dataframe_json": "[{\"m\": \"2025-06\", \"cur\": 123.6}]"},
            db=db, table="transactions", enforce=False)
        assert "aggregation_grain_mismatch" in {c["code"] for c in v2["checks"]}
    finally:
        db.close()


def test_recompute_conflict_and_revision_changed_block():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, _ = _example_spec(db)
        wrong_result = {
            "error": None,
            "dataframe_json": json.dumps([{"cur": 999.0, "prev": 100.0}]),
        }
        verdict = build_facts_and_checks(
            spec, sql=_good_spec_sql(), sql_result=wrong_result,
            db=db, table="transactions", enforce=True)
        assert any(c["code"] == "recompute_mismatch" for c in verdict["checks"])
        assert verdict["published"] is False

        # 数据版本变化：废弃比较
        v2 = build_facts_and_checks(
            spec, sql=_good_spec_sql(), sql_result=wrong_result,
            db=db, table="transactions", current_revision="rev2", enforce=True)
        assert any(c["code"] == "revision_changed" for c in v2["checks"])
        assert v2["published"] is False
    finally:
        db.close()


def test_zero_missing_and_negative_base_boundaries():
    # 同期为零
    csv_zero = ("日期,地区,金额\n2024-01-01,华东,0\n2025-01-01,华东,80\n")
    db = FakeDB(csv_zero)
    try:
        spec, _ = _example_spec(db)
        v = build_facts_and_checks(spec, db=db, table="transactions", enforce=True)
        codes = {c["code"] for c in v["checks"]}
        assert "yoy_base_zero" in codes
        yoy = [f for f in v["facts"] if f.id == "fact_yoy"][0]
        assert yoy.value is None
        assert "无法计算同比增长（同期为零）" in v["summary"]["text"]
        assert v["published"] is True
    finally:
        db.close()

    # 缺少同期数据
    csv_missing = ("日期,地区,金额\n2025-01-01,华东,80\n")
    db = FakeDB(csv_missing)
    try:
        spec, _ = _example_spec(db)
        v = build_facts_and_checks(spec, db=db, table="transactions", enforce=True)
        assert "yoy_base_missing" in {c["code"] for c in v["checks"]}
        assert "缺少 2024 年同期数据" in v["summary"]["text"]
    finally:
        db.close()

    # 负基数：显示金额差并提示确认口径
    csv_neg = ("日期,地区,金额\n2024-01-01,华东,-50\n2025-01-01,华东,80\n")
    db = FakeDB(csv_neg)
    try:
        spec, _ = _example_spec(db)
        v = build_facts_and_checks(spec, db=db, table="transactions", enforce=True)
        assert "yoy_base_negative" in {c["code"] for c in v["checks"]}
        assert any(f.id == "fact_delta" for f in v["facts"])
        assert "金额差为 130.00 元" in v["summary"]["text"]
        assert "请确认口径" in v["summary"]["text"]
        assert "同比增长" not in v["summary"]["text"]
    finally:
        db.close()


def test_report_rewrite_and_causal_claim_fallback():
    db = FakeDB(EXAMPLE_CSV)
    try:
        spec, _ = _example_spec(db)
        facts = build_facts_and_checks(spec, db=db, table="transactions")["facts"]
        # 改写数字（同比写成 23.7%）
        checks = check_report_facts("2025年华东销售额为 123.60 元，同比增长 23.7%。", spec, facts)
        assert any(c.code == "report_number_mismatch" and "23.7%" in c.reason for c in checks)
        fin = finalize_report("2025年华东销售额为 123.60 元，同比增长 23.7%。", spec, facts)
        assert fin["fallback"] is True
        assert "23.6%" in fin["markdown"]
        assert "23.7%" not in fin["markdown"]

        # 无证据因果表述：回退摘要，原因只列作待验证假设
        md = "2025年华东销售额为 123.60 元，2024 年为 100.00 元，同比增长 23.6%。因为天气炎热导致销售增长。"
        fin2 = finalize_report(md, spec, facts)
        assert fin2["fallback"] is True
        assert "待验证假设" in fin2["markdown"]
        assert "因为天气炎热导致销售增长" in fin2["markdown"]
        assert fin2["markdown"].index("待验证假设") < fin2["markdown"].index("因为天气炎热")

        # 正常报告：不触发回退，前置核验摘要
        ok_md = "2025年华东销售额为 123.60 元，2024 年为 100.00 元，同比增长 23.6%。"
        fin3 = finalize_report(ok_md, spec, facts)
        assert fin3["fallback"] is False
        assert "23.6%" in fin3["markdown"]
    finally:
        db.close()


def test_sql_agent_execution_budget_and_cancel(monkeypatch):
    import agents.sql_agent as sql_mod
    from utils.cancel_token import CancelToken, reset_cancel_token, set_cancel_token

    db = FakeDB(EXAMPLE_CSV)
    monkeypatch.setattr(sql_mod, "init_duckdb",
                        lambda csv_path=None, user_id=None, **k: db)
    try:
        # 1) 执行失败 → 一次修复成功（共 2 次执行）
        model = FakeModel([
            "```sql\nSELECT * FROM missing_table\n```",
            "```sql\nSELECT COUNT(*) AS c FROM transactions\n```",
        ])
        agent = SQLAgent(model=model, user_id="u1")
        res = agent.run({"task": "q", "user_id": "u1"})
        assert res["error"] is None
        assert res["attempts"] == 2
        assert res["row_count"] == 1

        # 2) 相同错误 + 相同 SQL 不循环
        model2 = FakeModel(["```sql\nSELECT * FROM nope\n```"] * 3)
        agent2 = SQLAgent(model=model2, user_id="u1")
        rr = agent2.run({"task": "q", "user_id": "u1"})
        # _fix_sql 返回相同 SQL → 放弃，仅执行 1 次（不循环）
        assert rr["attempts"] == 1
        assert rr["error"]

        # 3) 预算耗尽：3 次执行后安全降级
        model3 = FakeModel([
            "```sql\nSELECT * FROM nope1\n```",
            "```sql\nSELECT * FROM nope2\n```",
            "```sql\nSELECT * FROM nope3\n```",
        ])
        agent3 = SQLAgent(model=model3, user_id="u1")
        r3 = agent3.run({"task": "q", "user_id": "u1"})
        assert r3["attempts"] == 3
        assert r3["error"]

        # 4) 取消后停止重试
        token = CancelToken()
        token.cancel()
        tok = set_cancel_token(token)
        try:
            model4 = FakeModel(["```sql\nSELECT * FROM nope\n```"] * 3)
            agent4 = SQLAgent(model=model4, user_id="u1")
            r4 = agent4.run({"task": "q", "user_id": "u1"})
            assert r4["attempts"] == 1
            assert r4["budget_exhausted"] is True
        finally:
            reset_cancel_token(tok)

        # 5) deadline / quota 检查
        import time
        model5 = FakeModel(["```sql\nSELECT * FROM nope\n```"] * 3)
        agent5 = SQLAgent(model=model5, user_id="u1")
        r5 = agent5.run({"task": "q", "user_id": "u1",
                         "deadline_monotonic": time.monotonic() - 1})
        assert r5["attempts"] == 1 and r5["budget_exhausted"] is True

        model6 = FakeModel(["```sql\nSELECT * FROM nope\n```"] * 3)
        agent6 = SQLAgent(model=model6, user_id="u1")
        r6 = agent6.run({"task": "q", "user_id": "u1", "quota_check": lambda: False})
        assert r6["attempts"] == 1 and r6["budget_exhausted"] is True
    finally:
        db.close()


def test_sql_agent_semantic_repair_once_within_budget(monkeypatch):
    import agents.sql_agent as sql_mod
    db = FakeDB(EXAMPLE_CSV)
    monkeypatch.setattr(sql_mod, "init_duckdb",
                        lambda csv_path=None, user_id=None, **k: db)
    try:
        spec, _ = _example_spec(db)
        model = FakeModel([
            "```sql\n" + _bad_missing_region_sql() + "\n```",
            "```sql\n" + _good_spec_sql() + "\n```",
        ])
        agent = SQLAgent(model=model, user_id="u1")
        res = agent.run({"task": EXAMPLE_QUERY, "user_id": "u1",
                         "analysis_spec": spec.to_dict()})
        assert res["error"] is None
        assert res["attempts"] == 2
        assert res["semantic_repairs"] == 1
        assert not any(c["status"] == "conflict" for c in res["checks"])
        # 修复提示词带口径差异
        assert "口径差异" in model.calls[1][1].content

        # 修复一次仍未达标：不再无限修复，返回冲突供上游拦截/降级
        model2 = FakeModel([
            "```sql\n" + _bad_missing_region_sql() + "\n```",
            "```sql\n" + _good_spec_sql().replace("华东", "华南") + "\n```",
        ])
        agent2 = SQLAgent(model=model2, user_id="u1")
        res2 = agent2.run({"task": EXAMPLE_QUERY, "user_id": "u1",
                           "analysis_spec": spec.to_dict()})
        assert res2["error"] is None
        assert res2["attempts"] == 2
        assert any(c["status"] == "conflict" for c in res2["checks"])
    finally:
        db.close()


def test_version_and_check_models_roundtrip():
    fact = Fact(id="f1", metric="销售额", value=Decimal("123.60"), unit="元",
                period={"start": "2025-01-01", "end": "2026-01-01"},
                group={"地区": "华东"}, formula_id="sum", input_ids=[],
                source_ref={"revision": "r1"})
    d = fact.to_dict()
    assert d["value"] == "123.60"
    assert Fact.from_dict(d).value == Decimal("123.60")
    chk = CheckResult(code="missing_filter", scope="sql", status="conflict",
                      fact_ids=[], reason="x", repair_target="sql", attempt=1)
    assert chk.to_dict()["status"] == "conflict"
    ver = AnalysisVersion(id="v1", session_id="s1", spec={"metric": "金额"},
                          facts=[d], checks=[chk.to_dict()], view={"chart": "line"})
    assert AnalysisVersion.from_dict(ver.to_dict()).id == "v1"
