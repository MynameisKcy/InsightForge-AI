import pytest


def test_registration_is_closed_by_default(client, monkeypatch):
    monkeypatch.delenv("INSIGHTFORGE_ALLOW_REGISTRATION", raising=False)
    resp = client.post("/api/register", json={})
    assert resp.status_code == 403


def test_unapproved_model_requests_stop_before_business_logic(client, auth_headers, monkeypatch):
    monkeypatch.delenv("INSIGHTFORGE_MODEL_USER_IDS", raising=False)
    for path in ("/api/chat", "/api/analysis", "/api/tasks/sample/resume", "/api/knowledge/reindex"):
        assert client.post(path, headers=auth_headers, json={}).status_code == 403


def test_resume_requires_owned_destination(client, auth_headers, auth, swap_srv_seam, tmp_path):
    from memory.task_store import TaskRecord, new_task_id, save_task, set_tasks_root

    set_tasks_root(str(tmp_path))
    try:
        rec = save_task(TaskRecord(id=new_task_id(), owner=auth["user_id"], query="fixture",
                                   title="test", plan=[], status="running"))
        swap_srv_seam("_get_planner_agent", lambda uid: pytest.fail("未授权会话进入执行器"))
        resp = client.post(f"/api/tasks/{rec.id}/resume", headers=auth_headers,
                           json={"session_id": "missing-session"})
        assert resp.status_code == 404
    finally:
        set_tasks_root(None)


def test_persistent_history_rejects_wrong_owner_and_deleted_session(tmp_path):
    from memory.long_term import LongTermMemory

    db = LongTermMemory(str(tmp_path / "private.db"))
    sid = db.create_session("alice")
    with pytest.raises(PermissionError):
        db.save_conversation_pair("bob", "question", "answer", session_id=sid)
    assert db.get_session_conversation(sid) == []
    db.save_summary("alice", "summary", session_id=sid)
    assert len(db.get_recent_summaries("alice")) == 1
    db.delete_session(sid)
    assert db.get_recent_summaries("alice") == []
    with pytest.raises(PermissionError):
        db.save_summary("alice", "background result", session_id=sid)
    with pytest.raises(PermissionError):
        db.save_conversation_pair("alice", "question", "answer", session_id=sid)


def test_quota_expires_and_returns_429(monkeypatch):
    from fastapi import HTTPException

    from api import admission

    clock = [10.0]
    monkeypatch.setattr(admission.time, "monotonic", lambda: clock[0])
    budget = admission.RequestBudget(60, 1)
    budget.charge("first")
    budget.charge("second")
    with pytest.raises(HTTPException) as blocked:
        budget.charge("first")
    assert blocked.value.status_code == 429
    clock[0] += 60
    budget.charge("first")


def test_decision_log_omits_private_payloads(monkeypatch, tmp_path):
    from utils import decision_log

    monkeypatch.setattr(decision_log, "get_abs_path", lambda _: str(tmp_path))
    marker = "local-private-fixture"
    decision = decision_log.make_decision(user_query=marker, reasoning=marker,
                                          tool_args={"input": marker}, result_summary=marker)
    decision_log.log_decision(decision)
    content = next(tmp_path.rglob("*.jsonl")).read_text(encoding="utf8")
    assert marker not in content
    assert content.endswith("\n")


def test_cookie_uses_secure_flag_when_configured(monkeypatch):
    from fastapi.responses import Response

    from api.auth import set_auth_cookie

    monkeypatch.setenv("INSIGHTFORGE_SECURE_COOKIES", "true")
    response = Response()
    set_auth_cookie(response, "fixture")
    assert "secure" in response.headers["set-cookie"].lower()


def test_logger_suppresses_api_credentials():
    import logging

    from utils.logger_handler import RedactedFormatter

    marker = "fixture-private-value"
    record = logging.LogRecord("audit", logging.INFO, "", 1, "api_key=%s", (marker,), None)
    assert marker not in RedactedFormatter().format(record)


def test_model_access_releases_stream_slot_when_closed(auth, monkeypatch):
    import asyncio
    from threading import BoundedSemaphore

    from fastapi import HTTPException

    from api import admission

    monkeypatch.setattr(admission, "_slots", BoundedSemaphore(1))

    async def check():
        stream = admission.require_model_access(auth)
        assert await anext(stream) == auth
        try:
            with pytest.raises(HTTPException) as blocked:
                await anext(admission.require_model_access(auth))
            assert blocked.value.status_code == 429
        finally:
            await stream.aclose()
        async for actual in admission.require_model_access(auth):
            assert actual == auth

    asyncio.run(check())


@pytest.mark.parametrize("sensitive_file", [".env.local", "nested/staging.env", "database/users.db-wal",
                                            "dev/settings.local.json", "keys/service.pem"])
def test_runtime_files_are_blocked_even_if_force_added(sensitive_file):
    from scripts.check_sensitive_paths import is_sensitive

    assert is_sensitive(sensitive_file)
    assert not is_sensitive(".env.example")


def test_registration_opt_in_works_locally(client, monkeypatch):
    monkeypatch.setenv("INSIGHTFORGE_ALLOW_REGISTRATION", "true")
    assert client.post("/api/register", json={}).status_code == 400


def test_decision_file_contains_multiple_valid_json_lines(monkeypatch, tmp_path):
    import json

    from utils import decision_log

    monkeypatch.setattr(decision_log, "get_abs_path", lambda _: str(tmp_path))
    for _ in range(2):
        decision_log.log_decision(decision_log.make_decision(source="planner", reasoning="private"))
    lines = next(tmp_path.rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(json.loads(line)["source"] == "planner" for line in lines)


def test_credential_store_uses_separate_docker_runtime_directory(monkeypatch, tmp_path):
    from utils.path_tool import get_abs_path

    monkeypatch.setenv("INSIGHTFORGE_DATABASE_DIR", str(tmp_path))
    assert get_abs_path("database/users.db") == str(tmp_path / "users.db")
    assert get_abs_path("database/user_db.py") != str(tmp_path / "user_db.py")


def test_registration_and_login_share_an_ip_limit(monkeypatch, client):
    from api import admission

    monkeypatch.setattr(admission, "_auth_budget", admission.RequestBudget(60, 1))
    monkeypatch.setenv("INSIGHTFORGE_ALLOW_REGISTRATION", "true")
    assert client.post("/api/register", json={}).status_code == 400
    assert client.post("/api/login", json={}).status_code == 429
