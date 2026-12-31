"""C 多轮交互：变更解析/白名单、按季度重算、切图零 SQL、幂等、过期 409、迟到不覆盖。"""

import threading
import uuid

import duckdb
import pytest

import agents.analysis_changes as changes_mod
from agents.analysis_changes import (
    ChangeError,
    apply_version_changes,
    normalize_changes,
    parse_natural_change,
)
from agents.analysis_facts import build_facts_and_checks
from agents.analysis_spec import parse_analysis_spec
from memory import version_store

EXAMPLE_CSV = (
    "日期,地区,金额\n"
    "2024-01-01,华东,60\n"
    "2024-12-31,华东,40\n"
    "2025-01-01,华东,80\n"
    "2025-12-31,华东,43.60\n"
    "2025-12-31,华南,500\n"
    "2026-01-01,华东,900\n"
)


class CountingDB:
    def __init__(self, csv_text, table="transactions"):
        import os
        import tempfile

        self.conn = duckdb.connect()
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(csv_text)
        p = self.path.replace("'", "''")
        self.conn.execute(
            f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto('{p}', header=true)"
        )
        self.table_name = table
        self.query_calls = 0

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
        self.query_calls += 1
        return self.conn.execute(sql).fetchdf()

    def execute_fetchall(self, sql):
        return self.conn.execute(sql).fetchall()


@pytest.fixture
def env_changes(tmp_path, monkeypatch):
    version_store.set_versions_root(str(tmp_path / "versions"))
    db = CountingDB(EXAMPLE_CSV)
    monkeypatch.setattr(changes_mod, "_get_db", lambda user_id: db)
    monkeypatch.setattr(changes_mod, "_lookup_revision", lambda user_id, table: "rev-annual-1")
    monkeypatch.setattr(changes_mod, "_dataset_ok", lambda u, d, t: True)
    yield db
    db.close()
    version_store.set_versions_root(None)


def _create_base_version(owner="u_c", session="sess_c"):
    db = CountingDB(EXAMPLE_CSV)
    try:
        cols = [
            {"name": r[0], "type": str(r[1])} for r in db.execute_fetchall("DESCRIBE transactions")
        ]
        spec, clar = parse_analysis_spec(
            "2025 年华东销售额同比增长多少？",
            cols,
            dataset_id="annual_eval",
            revision="rev-annual-1",
            table="transactions",
            sample_values={"地区": ["华东", "华南"]},
        )
        assert clar == ""
        verdict = build_facts_and_checks(spec, db=db, table="transactions", enforce=True)
        summary = verdict["summary"]
        version = version_store.create_version(
            owner=owner,
            session_id=session,
            task_id="task_base",
            spec=spec.to_dict(),
            facts=[f.to_dict() for f in verdict["facts"]],
            checks=verdict["checks"],
            view={
                "title": "同比分析",
                "report_markdown": summary["text"],
                "fact_summary": summary,
                "verified": True,
            },
        )
        return version
    finally:
        db.close()


def test_parse_natural_changes_and_whitelist(env_changes):
    base = _create_base_version()
    ch, clar = parse_natural_change("改成按季度看", base)
    assert clar == ""
    assert ch == [{"type": "grain", "value": "quarter"}]
    ch2, _ = parse_natural_change("换成折线图", base)
    assert ch2 == [{"type": "chart_type", "value": "line"}]
    ch3, _ = parse_natural_change("只看华南", base)
    assert ch3[0]["type"] == "filters"
    assert ch3[0]["value"] == [{"column": "地区", "op": "=", "value": "华南"}]
    ch4, _ = parse_natural_change("导出刚才的结果", base)
    assert ch4 == [{"type": "export", "value": "md"}]
    ch5, _ = parse_natural_change("回到上一版", base)
    assert ch5 == [{"type": "revert", "value": "previous"}]
    _, clar2 = parse_natural_change("帮我随便弄一下", base)
    assert clar2
    with pytest.raises(ChangeError):
        normalize_changes({"drop_table": "x"})
    with pytest.raises(ChangeError):
        normalize_changes({"grain": "decade"})


def test_full_followup_chain_quarter_then_chart_and_replay(client, auth, env_changes):
    owner = auth["user_id"]
    base = _create_base_version(owner=owner, session="sess_chain")
    session = "sess_chain"

    # 1) 按季度看：保留华东与同期对比；缺失季度标无数据，禁止补零
    r = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-q1",
            "query": "改成按季度看",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reused"] is False
    assert body["recomputed"] == {"sql_queries": 1, "report_generated": True}
    assert body["spec"]["grain"] == "quarter"
    assert body["spec"]["filters"] == [{"column": "地区", "op": "=", "value": "华东"}]
    assert body["spec"]["comparison"] == "yoy"
    facts = {f["id"]: f for f in body["facts"]}
    assert facts["fact_2025_q1"]["value"] == "80.0" or float(facts["fact_2025_q1"]["value"]) == 80.0
    assert facts["fact_2025_q4"]["value"] is None or float(facts["fact_2025_q4"]["value"]) == 43.6
    assert facts["fact_2025_q2"]["value"] is None
    assert facts["fact_2024_q1"]["value"] is not None
    text = body["summary"]["text"]
    assert "华东" in text
    assert "2025 年销售额按季度" in text
    assert "Q1 为 80.00 元" in text
    assert "2024 年同期 60.00 元" in text
    assert "同比增长 33.3%" in text
    assert "Q2 无数据" in text
    assert "Q2 为 0" not in text
    assert "Q2 为 0.00 元" not in text
    quarter_version = body["version_id"]

    # 2) 换成折线图：零 SQL、不重新生成报告
    calls_before = env_changes.query_calls
    r2 = client.post(
        f"/api/analysis/versions/{quarter_version}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": quarter_version,
            "request_id": "req-chart",
            "query": "换成折线图",
        },
    )
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert env_changes.query_calls == calls_before  # 切图零 SQL
    assert body2["recomputed"] == {"sql_queries": 0, "report_generated": False}
    assert body2["view"]["chart"]["type"] == "line"
    assert body2["view"]["chart"]["available"] is True
    assert body2["summary"]["text"] == body["summary"]["text"]
    assert [f["id"] for f in body2["facts"]] == [f["id"] for f in body["facts"]]
    chart_version = body2["version_id"]

    # 3) 重复 request_id 幂等：返回已有版本，不再执行
    r_dup = client.post(
        f"/api/analysis/versions/{quarter_version}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": quarter_version,
            "request_id": "req-chart",
            "query": "换成折线图",
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["reused"] is True
    assert r_dup.json()["version_id"] == chart_version
    assert env_changes.query_calls == calls_before

    # 4) 旧基线返回 409
    r_stale = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-stale",
            "query": "只看华南",
        },
    )
    assert r_stale.status_code == 409

    # 5) 回到上一版：复用历史快照并标注数据版本，重新检查权限
    r_revert = client.post(
        f"/api/analysis/versions/{chart_version}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": chart_version,
            "request_id": "req-revert",
            "query": "回到上一版",
        },
    )
    assert r_revert.status_code == 200, r_revert.text
    rev = r_revert.json()
    assert rev["reverted_from"] == quarter_version
    assert rev["data_version"] == "rev-annual-1"
    assert rev["recomputed"]["sql_queries"] == 0
    assert rev["spec"]["grain"] == "quarter"
    assert [f["id"] for f in rev["facts"]] == [f["id"] for f in body["facts"]]

    # 6) 导出指定版本：复用该版本报告，不推进版本
    current_after_revert = rev["version_id"]
    r_exp = client.post(
        f"/api/analysis/versions/{current_after_revert}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": current_after_revert,
            "request_id": "req-export",
            "query": "导出刚才的结果",
        },
    )
    assert r_exp.status_code == 200, r_exp.text
    exp = r_exp.json()
    assert exp["version_id"] == current_after_revert
    assert exp["recomputed"]["sql_queries"] == 0
    assert exp["export"]["version_id"] == current_after_revert
    assert "销售额按季度" in exp["export"]["markdown"]
    # 导出不推进当前版本
    assert version_store.current_version(owner, session)["id"] == current_after_revert

    # 7) 完整追问链可回放：另一会话重跑得到一致事实与摘要
    other_session = f"sess_{uuid.uuid4().hex[:6]}"
    base2 = _create_base_version(owner=owner, session=other_session)
    o1 = apply_version_changes(owner, base2, normalize_changes({"grain": "quarter"}))
    o2 = apply_version_changes(owner, base2, normalize_changes({"chart_type": "line"}))
    assert o1["summary"]["text"] == body["summary"]["text"]
    assert o2["view"]["chart"]["type"] == "line"


def test_filter_change_recomputes_with_missing_prior(client, auth, env_changes):
    owner = auth["user_id"]
    base = _create_base_version(owner=owner, session="sess_filter")
    r = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "sess_filter",
            "base_version_id": base["id"],
            "request_id": "req-filter",
            "query": "只看华南",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["spec"]["filters"] == [{"column": "地区", "op": "=", "value": "华南"}]
    assert body["recomputed"] == {"sql_queries": 1, "report_generated": True}
    facts = {f["id"]: f for f in body["facts"]}
    assert float(facts["fact_current"]["value"]) == 500.0
    assert facts["fact_prior"]["value"] is None
    assert "华南" in body["summary"]["text"]
    assert "缺少 2024 年同期数据" in body["summary"]["text"]


def test_failed_change_does_not_advance_version(client, auth, env_changes, monkeypatch):
    owner = auth["user_id"]
    base = _create_base_version(owner=owner, session="sess_fail")
    # 不支持的变更 → 400，不产生新版本
    r = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "sess_fail",
            "base_version_id": base["id"],
            "request_id": "req-bad",
            "changes": {"drop_table": "x"},
        },
    )
    assert r.status_code == 400
    assert version_store.current_version(owner, "sess_fail")["id"] == base["id"]

    # 计算阶段失败（模拟中断）→ 不推进版本
    def _boom(*a, **k):
        raise ChangeError("数据版本已变化", 409)

    monkeypatch.setattr(changes_mod, "apply_version_changes", _boom)
    r2 = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "sess_fail",
            "base_version_id": base["id"],
            "request_id": "req-fail",
            "query": "按季度看",
        },
    )
    assert r2.status_code == 409
    assert version_store.current_version(owner, "sess_fail")["id"] == base["id"]


def test_revision_changed_blocks_reuse(client, auth, env_changes, monkeypatch):
    owner = auth["user_id"]
    base = _create_base_version(owner=owner, session="sess_rev")
    monkeypatch.setattr(changes_mod, "_lookup_revision", lambda user_id, table: "rev-new")
    r = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "sess_rev",
            "base_version_id": base["id"],
            "request_id": "req-rev",
            "query": "按季度看",
        },
    )
    assert r.status_code == 409
    assert version_store.current_version(owner, "sess_rev")["id"] == base["id"]


def test_late_result_does_not_overwrite_newer_version(client, auth, env_changes, monkeypatch):
    owner = auth["user_id"]
    base = _create_base_version(owner=owner, session="sess_late")
    started = threading.Event()
    release = threading.Event()
    real_apply = changes_mod.apply_version_changes

    def _slow_for_quarter(user_id, base_version, changes):
        if any(c["type"] == "grain" for c in changes):
            started.set()
            release.wait(timeout=5)
        return real_apply(user_id, base_version, changes)

    monkeypatch.setattr(changes_mod, "apply_version_changes", _slow_for_quarter)
    results = {}

    def _run_quarter():
        from fastapi.testclient import TestClient

        import api.fastapi_server as srv

        c = TestClient(srv.app)
        results["quarter"] = c.post(
            f"/api/analysis/versions/{base['id']}/changes",
            headers=auth["headers"],
            json={
                "session_id": "sess_late",
                "base_version_id": base["id"],
                "request_id": "req-slow",
                "query": "按季度看",
            },
        )

    t = threading.Thread(target=_run_quarter)
    t.start()
    assert started.wait(timeout=5)
    # 另一个请求（切图）先基于同一基线完成，推进当前版本
    r_fast = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "sess_late",
            "base_version_id": base["id"],
            "request_id": "req-fast",
            "query": "换成折线图",
        },
    )
    assert r_fast.status_code == 200, r_fast.text
    fast_version = r_fast.json()["version_id"]
    release.set()
    t.join(timeout=10)
    assert results["quarter"].status_code == 409
    # 当前版本仍是先完成的新版本，晚到的按季度结果没有覆盖
    current = version_store.current_version(owner, "sess_late")
    assert current["id"] == fast_version
    versions = version_store.list_versions(owner, "sess_late")
    assert len(versions) == 2  # base + fast_version


def test_request_cache_bound_to_user_session_version_and_content(client, auth, env_changes):
    owner = auth["user_id"]
    session = "sess_bind"
    base = _create_base_version(owner=owner, session=session)
    body = {
        "session_id": session,
        "base_version_id": base["id"],
        "request_id": "req-bind",
        "query": "换成折线图",
    }
    r1 = client.post(
        f"/api/analysis/versions/{base['id']}/changes", headers=auth["headers"], json=body
    )
    assert r1.status_code == 200, r1.text
    created = r1.json()["version_id"]

    r_dup = client.post(
        f"/api/analysis/versions/{base['id']}/changes", headers=auth["headers"], json=body
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["reused"] is True and r_dup.json()["version_id"] == created

    # 同 request_id 但请求内容不同：不得返回旧缓存（基线已过期 → 409）
    r_diff_body = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-bind",
            "query": "按季度看",
        },
    )
    assert r_diff_body.status_code == 409
    assert r_diff_body.json().get("reused") is not True

    # 不同会话使用同一 request_id：会话不匹配 404，不返回旧结果
    r_diff_session = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": "other_session",
            "base_version_id": base["id"],
            "request_id": "req-bind",
            "query": "换成折线图",
        },
    )
    assert r_diff_session.status_code == 404

    # 同一用户在另一个会话/基线上复用 request_id 不会拿到旧会话结果
    other_session = "sess_bind_other"
    base2 = _create_base_version(owner=owner, session=other_session)
    r_other = client.post(
        f"/api/analysis/versions/{base2['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": other_session,
            "base_version_id": base2["id"],
            "request_id": "req-bind",
            "query": "换成折线图",
        },
    )
    assert r_other.status_code == 200, r_other.text
    assert r_other.json()["reused"] is False
    assert r_other.json()["version_id"] != created


def test_delete_session_purges_versions_and_request_cache(client, auth, env_changes):
    from pathlib import Path

    owner = auth["user_id"]
    session = "sess_del_cache"
    base = _create_base_version(owner=owner, session=session)
    r1 = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-del",
            "query": "换成折线图",
        },
    )
    assert r1.status_code == 200, r1.text
    req_dir = Path(version_store._change_requests_dir(owner))
    assert any(req_dir.glob("*.json"))

    deleted_versions, deleted_requests = version_store.delete_session_data(owner, session)
    assert deleted_versions >= 2
    assert deleted_requests >= 1
    assert version_store.list_versions(owner, session) == []
    assert list(req_dir.glob("*.json")) == []

    # 删除会话后重复 request_id：基线版本已不存在 → 404，不返回旧缓存
    r_dup = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-del",
            "query": "换成折线图",
        },
    )
    assert r_dup.status_code == 404


def test_dataset_delete_purges_cache_and_blocks_cache_return(
    client, auth, env_changes, monkeypatch
):
    from pathlib import Path

    owner = auth["user_id"]
    session = "sess_ds_cache"
    base = _create_base_version(owner=owner, session=session)
    r1 = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-ds",
            "query": "换成折线图",
        },
    )
    assert r1.status_code == 200, r1.text
    req_dir = Path(version_store._change_requests_dir(owner))
    assert any(req_dir.glob("*.json"))

    # 数据源删除：权限校验在命中缓存之前 → 404，不返回缓存
    monkeypatch.setattr(changes_mod, "_dataset_ok", lambda u, d, t: False)
    r_dup = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-ds",
            "query": "换成折线图",
        },
    )
    assert r_dup.status_code == 404

    # 失效流程同步清理缓存并标记版本依据不可用
    changed = version_store.invalidate_dataset(owner, "annual_eval", "transactions")
    assert changed >= 1
    assert list(req_dir.glob("*.json")) == []
    assert version_store.get_version(owner, base["id"])["basis_available"] is False
    r_dup2 = client.post(
        f"/api/analysis/versions/{base['id']}/changes",
        headers=auth["headers"],
        json={
            "session_id": session,
            "base_version_id": base["id"],
            "request_id": "req-ds",
            "query": "换成折线图",
        },
    )
    assert r_dup2.status_code == 404


def test_session_delete_during_compute_blocks_late_publish(client, auth, env_changes, monkeypatch):
    from pathlib import Path

    owner = auth["user_id"]
    session = "sess_del_publish"
    base = _create_base_version(owner=owner, session=session)
    started = threading.Event()
    release = threading.Event()
    real_apply = changes_mod.apply_version_changes

    def _slow_for_quarter(user_id, base_version, changes):
        if any(c["type"] == "grain" for c in changes):
            started.set()
            release.wait(timeout=5)
        return real_apply(user_id, base_version, changes)

    monkeypatch.setattr(changes_mod, "apply_version_changes", _slow_for_quarter)
    results = {}

    def _run_change():
        from fastapi.testclient import TestClient

        import api.fastapi_server as srv

        c = TestClient(srv.app)
        results["resp"] = c.post(
            f"/api/analysis/versions/{base['id']}/changes",
            headers=auth["headers"],
            json={
                "session_id": session,
                "base_version_id": base["id"],
                "request_id": "req-del-late",
                "query": "按季度看",
            },
        )

    t = threading.Thread(target=_run_change)
    t.start()
    assert started.wait(timeout=5)
    # 计算期间删除会话（与发布共用会话锁）
    deleted_versions, _ = version_store.delete_session_data(owner, session)
    assert deleted_versions >= 1
    release.set()
    t.join(timeout=10)
    assert results["resp"].status_code == 409
    # 迟到的结果不得重新创建已删除会话的版本
    assert version_store.list_versions(owner, session) == []
    assert version_store.current_version(owner, session) is None
    req_dir = Path(version_store._change_requests_dir(owner))
    assert list(req_dir.glob("*.json")) == []
