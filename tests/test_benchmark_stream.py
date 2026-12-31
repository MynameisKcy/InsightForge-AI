"""A1 基准修正：benchmark SSE 传输判定与统计口径离线测试。

覆盖：正常完成、提前断流、ERROR 后 DONE、超时、全失败、缺 METRICS；
并验证失败耗时不混入成功分位数、无样本分位数为空值。
"""
import json

import requests

from scripts import benchmark as bench


class _FakeResponse:
    def __init__(self, lines, status_code=200, text=""):
        self._lines = lines
        self.status_code = status_code
        self.text = text

    def iter_lines(self):
        yield from self._lines


class _Clock:
    def __init__(self, step=0.5):
        self.now = 0.0
        self.step = step

    def __call__(self):
        return self.now


def _lines(*chunks):
    out = []
    for chunk in chunks:
        out.append(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
    return out


def _frame(token, payload=""):
    if payload:
        return f"[{token}:{payload}]"
    return f"[{token}]"


def test_normal_stream_success_collects_first_content_and_metrics():
    clock = _Clock()
    lines = _lines(
        "data: " + _frame("SESSION", "s1"),
        "data: " + _frame("STEP", json.dumps({"step": 1}, ensure_ascii=False)),
        "data: 华东 2025 年销售额为 123.60 元",
        "data: " + _frame("METRICS", json.dumps({"input_tokens": 10, "output_tokens": 20, "cost_cny": 0.01})),
        "data: " + _frame("DONE"),
    )
    outcome = bench.consume_sse_lines(iter(lines), 0.0, clock=clock)
    assert outcome["ok"] is True
    assert outcome["done"] is True
    assert outcome["error"] == ""
    assert outcome["metrics"] == {"input_tokens": 10, "output_tokens": 20, "cost_cny": 0.01}
    # 首次有效内容在协议帧之后；不是 SESSION/STEP
    assert outcome["first_content_s"] is not None


def test_premature_stream_end_is_failure():
    clock = _Clock()
    lines = _lines("data: 部分回答")
    outcome = bench.consume_sse_lines(iter(lines), 0.0, clock=clock)
    assert outcome["ok"] is False
    assert outcome["done"] is False
    assert "without [DONE]" in outcome["error"]


def test_error_followed_by_done_is_still_failure():
    clock = _Clock()
    lines = _lines(
        "data: " + _frame("ERROR", "模型服务请求失败"),
        "data: " + _frame("DONE"),
    )
    outcome = bench.consume_sse_lines(iter(lines), 0.0, clock=clock)
    assert outcome["ok"] is False
    assert outcome["error"] == "模型服务请求失败"


def test_timeout_is_failure_with_duration(monkeypatch):
    def _raise(*args, **kwargs):
        raise requests.Timeout("read timed out")

    monkeypatch.setattr(bench.requests, "post", _raise)
    clock = _Clock()
    outcome = bench.run_one("http://x", "tok", "q", timeout=5, clock=clock)
    assert outcome["ok"] is False
    assert "timeout" in outcome["error"]
    assert outcome["completion_s"] == 0.0


def test_missing_metrics_marked_unknown():
    clock = _Clock()
    lines = _lines("data: 回答", "data: " + _frame("DONE"))
    outcome = bench.consume_sse_lines(iter(lines), 0.0, clock=clock)
    assert outcome["ok"] is True
    summary = bench.summarize_outcomes([outcome])
    assert summary["metrics_unknown"] == 1
    assert summary["token_input"] is None
    assert summary["cost_cny"] is None


def test_no_samples_returns_null_percentiles():
    summary = bench.summarize_outcomes([])
    assert summary["samples"] == 0
    assert summary["p50_s"] is None
    assert summary["p95_s"] is None
    assert summary["mean_s"] is None
    assert summary["first_content_p50_s"] is None


def test_all_failed_has_no_success_percentiles():
    outcomes = [
        {"ok": False, "error": "timeout", "completion_s": 3.0, "metrics": None},
        {"ok": False, "error": "stream ended without [DONE]", "completion_s": 4.0, "metrics": None},
    ]
    summary = bench.summarize_outcomes(outcomes)
    assert summary["samples"] == 2
    assert summary["failures"] == 2
    assert summary["p50_s"] is None
    assert summary["failure_p50_s"] == 3.5


def test_failure_duration_not_mixed_into_success_percentiles():
    outcomes = [
        {"ok": True, "error": "", "completion_s": 1.0, "first_content_s": 0.2,
         "metrics": {"input_tokens": 5, "output_tokens": 6, "cost_cny": 0.02}},
        {"ok": True, "error": "", "completion_s": 2.0, "first_content_s": 0.4,
         "metrics": {"input_tokens": 5, "output_tokens": 6, "cost_cny": 0.02}},
        {"ok": False, "error": "timeout", "completion_s": 100.0, "metrics": None},
    ]
    summary = bench.summarize_outcomes(outcomes)
    assert summary["success_samples"] == 2
    assert summary["failures"] == 1
    assert summary["p50_s"] == 1.5
    assert summary["p95_s"] == 1.95
    assert summary["failure_p50_s"] == 100.0
    assert summary["token_input"] == 10
    assert summary["cost_cny"] == 0.04
    assert summary["stats_version"] == bench.STATS_VERSION


def test_run_one_http_error_and_stream_exception(monkeypatch):
    monkeypatch.setattr(
        bench.requests, "post",
        lambda *a, **k: _FakeResponse([], status_code=404, text="{}"),
    )
    outcome = bench.run_one("http://x", "tok", "q", clock=_Clock())
    assert outcome["ok"] is False
    assert outcome["http_status"] == 404

    class _BrokenResp(_FakeResponse):
        def iter_lines(self):
            raise requests.ConnectionError("broken pipe")

    monkeypatch.setattr(bench.requests, "post", lambda *a, **k: _BrokenResp([]))
    outcome = bench.run_one("http://x", "tok", "q", clock=_Clock())
    assert outcome["ok"] is False
    assert "stream interrupted" in outcome["error"]


def test_upload_dataset_verifies_revision(monkeypatch):
    content = b"a,b\n1,2\n"

    class _Resp:
        ok = True
        status_code = 200

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    import hashlib
    good = {"success": True, "name": "t", "revision": hashlib.sha256(content).hexdigest()}
    monkeypatch.setattr(bench.requests, "post", lambda *a, **k: _Resp(good))
    assert bench.upload_dataset("http://x", "tok", "t.csv", content)["name"] == "t"

    bad = {"success": True, "name": "t", "revision": "deadbeef"}
    monkeypatch.setattr(bench.requests, "post", lambda *a, **k: _Resp(bad))
    try:
        bench.upload_dataset("http://x", "tok", "t.csv", content)
        raise AssertionError("should fail on revision mismatch")
    except SystemExit as e:
        assert "版本校验失败" in str(e)
