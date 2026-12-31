"""B2 溯源：版本存储、查看依据接口、跨用户/删除数据/旧记录/截断报告。"""
import json
import uuid

import pytest

from agents.analysis_facts import build_facts_and_checks, finalize_report, render_fact_basis
from agents.analysis_spec import parse_analysis_spec
from memory import version_store
from tests.test_chat_sse_api import _FakeMemoryService

EXAMPLE_CSV = (
    "日期,地区,金额\n"
    "2024-01-01,华东,60\n"
    "2024-12-31,华东,40\n"
    "2025-01-01,华东,80\n"
    "2025-12-31,华东,43.60\n"
    "2025-12-31,华南,500\n"
    "2026-01-01,华东,900\n"
)


class _DB:
    def __init__(self, csv_text, table="transactions"):
        import os
        import tempfile

        import duckdb
        self.conn = duckdb.connect()
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(csv_text)
        p = self.path.replace("'", "''")
        self.conn.execute(
            f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto('{p}', header=true)")
        self.table_name = table

    def close(self):
        import os
        try:
            self.conn.close()
        except Exception:
            pass
        try:
            os.remove(self.path)
        except OSError:
            pass

    def query_df(self, sql):
        return self.conn.execute(sql).fetchdf()

    def execute_fetchall(self, sql):
        return self.conn.execute(sql).fetchall()


@pytest.fixture
def versions_tmp(tmp_path):
    version_store.set_versions_root(str(tmp_path / "versions"))
    yield
    version_store.set_versions_root(None)


def _make_example_facts(dataset_id="annual_eval", db_table="transactions"):
    db = _DB(EXAMPLE_CSV)
    try:
        cols = [{"name": r[0], "type": str(r[1])}
                for r in db.execute_fetchall("DESCRIBE transactions")]
        spec, clar = parse_analysis_spec(
            "2025 年华东销售额同比增长多少？", cols, dataset_id=dataset_id,
            revision="rev-annual-1", table=db_table,
            sample_values={"地区": ["华东", "华南"]})
        assert clar == ""
        verdict = build_facts_and_checks(spec, db=db, table=db_table, enforce=True)
        return spec, verdict
    finally:
        db.close()


def test_version_store_and_fact_basis_text(versions_tmp):
    spec, verdict = _make_example_facts()
    version = version_store.create_version(
        owner="u_owner", session_id="sess_1", task_id="task_1",
        spec=spec.to_dict(), facts=[f.to_dict() for f in verdict["facts"]],
        checks=verdict["checks"], view={"title": "同比分析"},
    )
    loaded = version_store.get_version("u_owner", version["id"])
    assert loaded is not None
    assert loaded["spec"]["revision"] == "rev-annual-1"
    assert len(loaded["facts"]) == 3
    basis = render_fact_basis(loaded["spec"], loaded["facts"], "fact_yoy")
    assert basis["basis_text"] == (
        "华东 · 销售额求和 · 2025 年 123.60 元 · 2024 年 100 元 · "
        "(123.60−100)/100 = 23.6%"
    )
    assert [i["id"] for i in basis["inputs"]] == ["fact_current", "fact_prior"]
    # 跨用户不可读取
    assert version_store.get_version("u_other", version["id"]) is None


def test_api_fact_basis_success_and_isolation(client, auth, swap_srv_seam, versions_tmp):
    from tests.test_chat_sse_api import _FakeMemoryService
    _ = _FakeMemoryService
    owner = auth["user_id"]
    # 注册数据集元数据，供数据集权限校验
    from database.datasources_db import datasources_db
    name = f"annual_eval_{uuid.uuid4().hex[:6]}"
    datasources_db.add_dataset(
        name=name, source_type="csv", file_path="x.csv", table_name=name,
        schema_json=json.dumps([{"name": "日期"}, {"name": "地区"}, {"name": "金额"}]),
        row_count=6, description="", owner_user_id=owner, display_name=name,
        revision="rev-annual-1",
    )
    spec, verdict = _make_example_facts(dataset_id=name)
    version = version_store.create_version(
        owner=owner, session_id="sess_api", task_id="t1",
        spec=spec.to_dict(), facts=[f.to_dict() for f in verdict["facts"]],
        checks=verdict["checks"], view={"title": "同比"},
    )
    try:
        r = client.get(
            f"/api/analysis/versions/{version['id']}/facts/fact_yoy",
            headers=auth["headers"])
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert "销售额求和" in body["basis_text"]
        assert "23.6%" in body["basis_text"]
        assert body["data_version"] == "rev-annual-1"
        assert body["query_time"]
        assert body["checks"]
        assert [i["id"] for i in body["inputs"]] == ["fact_current", "fact_prior"]

        # 会话不匹配 / 不存在 fact / 不存在 version 统一 404
        assert client.get(
            f"/api/analysis/versions/{version['id']}/facts/fact_yoy?session_id=other",
            headers=auth["headers"]).status_code == 404
        assert client.get(
            f"/api/analysis/versions/{version['id']}/facts/nope",
            headers=auth["headers"]).status_code == 404
        assert client.get(
            "/api/analysis/versions/ver_nope/facts/fact_yoy",
            headers=auth["headers"]).status_code == 404

        # 跨用户统一 404
        import secrets
        import time

        import database.user_db as user_db_mod
        other = f"t_other_{secrets.token_hex(4)}_{int(time.time() * 1000)}"
        user_db_mod.user_db.register(other, "Test1234!")
        login = user_db_mod.user_db.login(other, "Test1234!")
        other_headers = {"Authorization": f"Bearer {login['token']}"}
        assert client.get(
            f"/api/analysis/versions/{version['id']}/facts/fact_yoy",
            headers=other_headers).status_code == 404

        # 删除数据源后：依据不可用（清除关联依据），历史界面 404
        datasources_db.delete_dataset(name, owner_user_id=owner)
        version_store.invalidate_dataset(owner, name, name)
        v_after = version_store.get_version(owner, version["id"])
        assert v_after["basis_available"] is False
        assert all(f.get("source_ref") == {"basis_available": False}
                   for f in v_after["facts"])
        assert client.get(
            f"/api/analysis/versions/{version['id']}/facts/fact_yoy",
            headers=auth["headers"]).status_code == 404
    finally:
        datasources_db.delete_dataset(name, owner_user_id=owner)


def test_api_fact_basis_missing_dataset_returns_404(client, auth, versions_tmp):
    spec, verdict = _make_example_facts(dataset_id="deleted_dataset")
    version = version_store.create_version(
        owner=auth["user_id"], session_id="s1", task_id="t1",
        spec=spec.to_dict(), facts=[f.to_dict() for f in verdict["facts"]],
        checks=verdict["checks"], view={},
    )
    r = client.get(
        f"/api/analysis/versions/{version['id']}/facts/fact_current",
        headers=auth["headers"])
    assert r.status_code == 404


def test_legacy_records_and_old_task_still_readable(versions_tmp):
    # 旧版本 JSON 缺少新字段仍可读取（不崩溃），且无 facts 时不产生空按钮依据
    legacy = {
        "id": "ver_legacy_1", "user_id": "u_old", "session_id": "s_old",
        "created_at": "2025-01-01T00:00:00+00:00",
    }
    version_store._write(legacy)
    loaded = version_store.get_version("u_old", "ver_legacy_1")
    assert loaded["facts"] == []
    assert loaded["checks"] == []
    assert loaded["spec"] == {}
    assert loaded["basis_available"] is True

    # 旧 TaskRecord 无版本字段仍可恢复
    from memory.task_store import TaskRecord
    rec = TaskRecord.from_dict({"id": "task_old", "owner": "u_old",
                                "query": "q", "title": "t"})
    assert rec.id == "task_old"
    assert rec.status == "running"


def test_truncated_report_falls_back_to_full_summary():
    db = _DB(EXAMPLE_CSV)
    try:
        cols = [{"name": r[0], "type": str(r[1])}
                for r in db.execute_fetchall("DESCRIBE transactions")]
        spec, _ = parse_analysis_spec(
            "2025 年华东销售额同比增长多少？", cols, dataset_id="annual",
            revision="rev1", table="transactions",
            sample_values={"地区": ["华东", "华南"]})
        facts = build_facts_and_checks(spec, db=db, table="transactions")["facts"]
        truncated = "华东 2025 年销售额为 123.60 元，2024 年为 10"
        fin = finalize_report(truncated, spec, facts)
        assert fin["fallback"] is True
        assert any(c["code"] == "report_missing_facts" for c in fin["checks"])
        assert "100.00 元" in fin["markdown"]
        assert "23.6%" in fin["markdown"]
        assert fin["markdown"].endswith("增长 23.6%。")
    finally:
        db.close()


def test_retention_prune_and_session_cleanup(versions_tmp):
    from datetime import datetime, timedelta, timezone
    owner, sess = "u_keep", "sess_keep"
    now = datetime.now(timezone.utc)
    created = []
    for i in range(25):
        ts = (now - timedelta(minutes=25 - i)).isoformat(timespec="milliseconds")
        v = version_store.create_version(owner=owner, session_id=sess, created_at=ts)
        created.append(v["id"])
    remaining = version_store.list_versions(owner, sess)
    assert len(remaining) == version_store.MAX_VERSIONS_PER_SESSION
    # 保留最新 20 版
    assert [v["id"] for v in remaining] == list(reversed(created[-20:]))

    # 超过 30 天的旧版本被清理
    old = version_store.create_version(
        owner=owner, session_id="sess_old", created_at="2020-01-01T00:00:00+00:00")
    fresh = version_store.create_version(
        owner=owner, session_id="sess_old",
        created_at=now.isoformat(timespec="milliseconds"))
    ids = [v["id"] for v in version_store.list_versions(owner, "sess_old")]
    assert fresh["id"] in ids
    assert old["id"] not in ids

    removed = version_store.delete_session_versions(owner, sess)
    assert removed == 20
    assert version_store.list_versions(owner, sess) == []


def test_analysis_api_version_id_and_version_creation(client, auth_headers, swap_srv_seam,
                                                     versions_tmp):
    mem = _FakeMemoryService(session_id="sess_v1")
    result = {
        "success": True,
        "title": "同比分析",
        "task_id": "task_v1",
        "analysis_spec": {"dataset_id": "annual_eval", "metric": "金额"},
        "facts": [],
        "checks": [],
        "fact_summary": {"text": "摘要", "verified": False},
        "fact_published": False,
        "report": {"markdown": "# 报告", "report_fallback": False},
    }

    class _Analyst:
        def __init__(self):
            self.calls = []

        def run(self, payload):
            self.calls.append(payload)
            return dict(result)

    analyst = _Analyst()
    swap_srv_seam("_get_memory_service", lambda *a, **k: mem)
    swap_srv_seam("_get_planner_agent", lambda uid: analyst)

    r = client.post("/api/analysis", json={"query": "q"}, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["version_id"].startswith("ver_")
    assert body["version"]["basis_available"] is True

    # 以已有版本为基线再分析：传给 planner，parent_id 关联
    r2 = client.post("/api/analysis",
                     json={"query": "q2", "version_id": body["version_id"]},
                     headers=auth_headers)
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["version"]["parent_id"] == body["version_id"]
    assert analyst.calls[-1].get("base_version_id") == body["version_id"]

    # 越权/不存在的 version_id 返回 404
    r3 = client.post("/api/analysis",
                     json={"query": "q3", "version_id": "ver_nope"},
                     headers=auth_headers)
    assert r3.status_code == 404

    # 失败任务不发布版本
    class _FailAnalyst:
        def run(self, payload):
            return {"success": False, "errors": ["boom"], "report": {}}

    swap_srv_seam("_get_planner_agent", lambda uid: _FailAnalyst())
    r4 = client.post("/api/analysis", json={"query": "q4"}, headers=auth_headers)
    assert r4.status_code == 200
    assert "version_id" not in r4.json()
