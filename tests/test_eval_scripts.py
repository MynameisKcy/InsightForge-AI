"""评测脚本与真实模型评分回归：预授权账号、按类型评分、费用预算累计。"""

import hashlib
import json

import pytest

from scripts import benchmark as bench
from scripts import quality_eval as qe
from tests.analysis_eval.cases import CASE_BY_ID
from tests.analysis_eval.graders import grade_live_case
from tests.analysis_eval.oracle import compute


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._body = body or {}
        self.content = json.dumps(self._body).encode()
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


def _live_outcome(**over):
    base = {
        "transport_ok": True,
        "error": "",
        "answer_text": "答案",
        "session_id": "sess_x",
        "first_content_s": 0.1,
        "completion_s": 0.2,
        "metrics": {"input_tokens": 1, "output_tokens": 1, "cost_cny": 0.1},
        "step_agents": [],
        "done": True,
    }
    base.update(over)
    return base


def _patch_upload(monkeypatch):
    monkeypatch.setattr(qe, "ensure_auth", lambda *a, **k: "token")
    monkeypatch.setattr(
        qe,
        "upload_dataset",
        lambda base_url, token, filename, content: {
            "revision": hashlib.sha256(content).hexdigest()
        },
    )


# ── P1-1 预授权账号登录 ──


def test_ensure_auth_uses_authorized_account_login(monkeypatch):
    calls = []

    def _post(url, json=None, timeout=None):
        calls.append((url, json))
        return _Resp(200, {"success": True, "token": "tok-login", "user_id": "u_eval"})

    monkeypatch.setattr(bench.requests, "post", _post)
    token = bench.ensure_auth("http://x", "pw", account="eval_user")
    assert token == "tok-login"
    assert calls == [("http://x/api/login", {"account": "eval_user", "password": "pw"})]


def test_ensure_auth_login_failure_does_not_register(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bench.requests,
        "post",
        lambda url, **k: (calls.append(url), _Resp(401, {"success": False, "error": "密码错误"}))[
            1
        ],
    )
    with pytest.raises(SystemExit) as exc:
        bench.ensure_auth("http://x", "bad", account="eval_user")
    assert "登录失败" in str(exc.value)
    assert calls == ["http://x/api/login"]


def test_ensure_auth_requires_password_for_account(monkeypatch):
    called = []
    monkeypatch.setattr(bench.requests, "post", lambda *a, **k: called.append(1))
    with pytest.raises(SystemExit):
        bench.ensure_auth("http://x", "", account="eval_user")
    assert called == []


def test_ensure_auth_register_hint_when_registration_closed(monkeypatch):
    monkeypatch.setattr(
        bench.requests,
        "post",
        lambda url, **k: _Resp(403, {"success": False, "error": "当前服务已关闭公开注册"}),
    )
    with pytest.raises(SystemExit) as exc:
        bench.ensure_auth("http://x", "pw")
    msg = str(exc.value)
    assert "EVAL_ACCOUNT" in msg and "预授权" in msg


def test_run_live_eval_passes_account_to_ensure_auth(monkeypatch):
    captured = {}

    def _auth(base_url, password=None, account=None):
        captured.update(base_url=base_url, password=password, account=account)
        return "tok"

    _patch_upload(monkeypatch)
    monkeypatch.setattr(qe, "ensure_auth", _auth)
    monkeypatch.setattr(qe, "ask_live", lambda *a, **k: _live_outcome())
    cases = [CASE_BY_ID["basic_001"]]
    qe.run_live_eval("http://x", cases=cases, max_cost_cny=10.0, account="eval_user", password="pw")
    assert captured["account"] == "eval_user" and captured["password"] == "pw"


# ── P1-2 按答案类型评分 ──


def test_live_grader_rejects_empty_answer_for_text_question():
    case = CASE_BY_ID["grp_002"]
    expected_value = compute(case["expected"]["oracle"])["value"]
    res = grade_live_case(case, "", transport_ok=True)
    assert res["passed"] is False
    assert any("答案为空" in r for r in res["reasons"])
    assert expected_value  # 该题期望为产品名称文本


def test_live_grader_checks_product_text_answer():
    case = CASE_BY_ID["grp_002"]
    expected_value = compute(case["expected"]["oracle"])["value"]
    ok = grade_live_case(case, f"销售额最高的产品是{expected_value}。", transport_ok=True)
    assert ok["passed"] is True
    wrong = "云帆CRM标准版" if expected_value != "云帆CRM标准版" else "云帆CRM专业版"
    bad = grade_live_case(case, f"销售额最高的产品是{wrong}。", transport_ok=True)
    assert bad["passed"] is False
    assert any("未包含期望结果" in r for r in bad["reasons"])


def test_live_grader_checks_ranking_order():
    case = CASE_BY_ID["grp_001"]
    rows = compute(case["expected"]["oracle"])["rows"]
    correct = "排名：" + "；".join(f"{row[0]} {row[1]:.2f} 元" for row in rows)
    ok = grade_live_case(case, correct, transport_ok=True)
    assert ok["passed"] is True
    reversed_text = "排名：" + "；".join(f"{row[0]} {row[1]:.2f} 元" for row in reversed(rows))
    bad = grade_live_case(case, reversed_text, transport_ok=True)
    assert bad["passed"] is False
    assert any("排名顺序" in r for r in bad["reasons"])


def test_live_grader_checks_table_cells():
    case = CASE_BY_ID["grp_004"]
    payload = compute(case["expected"]["oracle"])
    cols = payload["columns"]
    rows = payload["rows"]
    parts = []
    for row in rows:
        parts.append(" ".join(f"{c}={'无数据' if v is None else v}" for c, v in zip(cols, row)))
    ok = grade_live_case(case, "；".join(parts), transport_ok=True)
    assert ok["passed"] is True
    # 缺少一行类别/数量应判错
    bad = grade_live_case(case, "；".join(parts[:-1]), transport_ok=True)
    assert bad["passed"] is False


def test_live_grader_numeric_requires_must_mention():
    case = CASE_BY_ID["time_001"]
    val = compute(case["expected"]["oracle"])["value"]
    ok = grade_live_case(case, f"2025 年比 2024 年同比增长 {val:.1f}%。", transport_ok=True)
    assert ok["passed"] is True
    missing_years = grade_live_case(case, f"同比增长 {val:.1f}%。", transport_ok=True)
    assert missing_years["passed"] is False
    assert any("必备" in r or "必答" in r for r in missing_years["reasons"])
    empty = grade_live_case(case, "", transport_ok=True)
    assert empty["passed"] is False


# ── P1-3 费用预算与多轮累计 ──


def test_multi_turn_cost_is_summed_and_budget_checked(monkeypatch):
    _patch_upload(monkeypatch)
    outcomes = [_live_outcome(metrics={"cost_cny": c}) for c in (0.3, 0.4, 0.5)]
    calls = []

    def _ask(base_url, token, query, session_id="", timeout=600):
        calls.append(query)
        return outcomes[len(calls) - 1]

    monkeypatch.setattr(qe, "ask_live", _ask)
    report = qe.run_live_eval("http://x", cases=[CASE_BY_ID["mt_001"]], max_cost_cny=10.0)
    assert len(calls) == 3
    assert report["meta"]["spent_cny"] == pytest.approx(1.2)
    assert report["performance"]["total_cost_cny"] == pytest.approx(1.2)
    assert report["performance"]["metrics_unknown"] == 0


def test_budget_checked_before_each_turn_and_stops_remaining(monkeypatch):
    _patch_upload(monkeypatch)
    outcomes = [_live_outcome(metrics={"cost_cny": c}) for c in (0.3, 0.4, 0.5)]
    calls = []

    def _ask(base_url, token, query, session_id="", timeout=600):
        calls.append(query)
        return outcomes[len(calls) - 1]

    monkeypatch.setattr(qe, "ask_live", _ask)
    report = qe.run_live_eval(
        "http://x", cases=[CASE_BY_ID["mt_001"], CASE_BY_ID["basic_001"]], max_cost_cny=0.5
    )
    # 第 1 轮 0.3 后继续，第 2 轮后累计 0.7 ≥ 0.5，第 3 轮不再发起
    assert len(calls) == 2
    assert report["meta"]["spent_cny"] == pytest.approx(0.7)
    assert report["meta"]["budget_exhausted"] is True
    assert report["meta"]["budget_stop_reason"] == "budget_exhausted"
    assert report["samples"] == 1
    q = report["questions"][0]
    assert q["passed"] is False
    assert any("预算不足" in r for r in q["reasons"])


def test_missing_cost_metrics_stops_further_paid_requests(monkeypatch):
    _patch_upload(monkeypatch)
    calls = []

    def _ask(base_url, token, query, session_id="", timeout=600):
        calls.append(query)
        return _live_outcome(metrics=None, answer_text="2025年比2024年增长23.6%")

    monkeypatch.setattr(qe, "ask_live", _ask)
    report = qe.run_live_eval(
        "http://x", cases=[CASE_BY_ID["time_001"], CASE_BY_ID["basic_001"]], max_cost_cny=10.0
    )
    assert len(calls) == 1
    assert report["meta"]["cost_unknown"] is True
    assert report["meta"]["budget_exhausted"] is True
    assert report["meta"]["budget_stop_reason"] == "metrics_unknown"
    assert report["meta"]["spent_cny"] == 0.0
    assert report["performance"]["metrics_unknown"] == 1
    assert report["performance"]["total_cost_cny"] is None
