"""D 调度与效率：并发模式/超时/取消/恢复/隔离 + 确定性复用 + 计时计数。"""
import time

import pytest

import agents.planner_agent as planner_mod
from agents.analysis_spec import AnalysisSpec
from agents.pipeline_context import PipelineContext
from agents.planner_agent import PlannerAgent, RequestContext
from agents.version_reuse import cache_key, reusable_from_version, spec_fingerprint
from memory import version_store


class _Slow:
    """可控制的假分析处理器：写 worker 上下文结果字段，返回独立结果。"""

    def __init__(self, field, delay=0.0, fail=False, cancel_token=None, mutate=None):
        self.field = field
        self.delay = delay
        self.fail = fail
        self.cancel_token = cancel_token
        self.mutate = mutate
        self.calls = 0

    def __call__(self, task, wctx, ctx):
        self.calls += 1
        if self.cancel_token is not None:
            self.cancel_token.cancel()
        if self.delay:
            time.sleep(self.delay)
        if self.mutate:
            self.mutate(wctx)
        if self.fail:
            raise RuntimeError("branch boom")
        setattr(wctx, self.field, {"agent": self.field, "task": task, "value": 1})


def _planner_with(handlers):
    p = PlannerAgent.__new__(PlannerAgent)
    p._agent_map = handlers
    p.sql_agent = None
    p.report_agent = None
    return p


def _ctx(**kw):
    defaults = {"user_id": "u1", "session_id": "s1", "dataset_name": "d",
                "csv_path": "", "primary_table": "t", "query": "q"}
    defaults.update(kw)
    return RequestContext(**defaults)


def _step(num, agent, deps=(1,)):
    return {"step": num, "agent": agent, "task": f"task-{agent}",
            "depends_on": list(deps)}


# ── 并发模式与共享调度 ──

def test_detect_concurrency_modes(monkeypatch):
    plan2 = [_step(1, "sql_query", ()), _step(2, "trend_analysis"),
             _step(3, "product_analysis")]
    monkeypatch.setenv("ANALYSIS_CONCURRENCY_MODE", "3way")
    assert PlannerAgent._detect_analysis_concurrency_group(plan2) is None
    monkeypatch.setenv("ANALYSIS_CONCURRENCY_MODE", "2way")
    g = PlannerAgent._detect_analysis_concurrency_group(plan2)
    assert g and g["mode"] == "2way" and g["concurrency"] == 2
    assert g["head_step_num"] == 2 and g["member_step_nums"] == [3]
    monkeypatch.setenv("ANALYSIS_CONCURRENCY_MODE", "serial")
    assert PlannerAgent._detect_analysis_concurrency_group(plan2) is None

    plan3 = plan2 + [_step(4, "risk_analysis")]
    assert PlannerAgent._detect_analysis_concurrency_group(plan3, mode="3way")["concurrency"] == 3
    g2 = PlannerAgent._detect_analysis_concurrency_group(plan3, mode="2way")
    assert g2["concurrency"] == 2 and g2["member_step_nums"] == [3]
    # 依赖不一致仍不并发
    plan_mixed = [_step(1, "sql_query", ()), _step(2, "trend_analysis"),
                  _step(3, "product_analysis", (1, 2)), _step(4, "risk_analysis")]
    assert PlannerAgent._detect_analysis_concurrency_group(plan_mixed, mode="2way") is not None
    assert PlannerAgent._detect_analysis_concurrency_group(plan_mixed, mode="3way") is None


def test_two_way_group_runs_parallel_and_merges_by_step(monkeypatch):
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)
    h_trend = _Slow("trend_result", delay=0.05,
                    mutate=lambda c: setattr(c, "title", "worker-mutated"))
    h_product = _Slow("product_result", delay=0.05)
    planner = _planner_with({"trend_analysis": h_trend, "product_analysis": h_product})
    pctx = PipelineContext(title="main-title")
    planner._init_run_metrics(pctx)
    pctx.completed_steps.add(1)
    ctx = _ctx()
    group = {
        "head_step_num": 2, "member_step_nums": [3], "mode": "2way", "concurrency": 2,
        "steps": [_step(2, "trend_analysis"), _step(3, "product_analysis")],
    }
    t0 = time.perf_counter()
    planner._execute_analysis_group_concurrent(group, pctx, ctx, "q")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.09, f"two-way group should be ~50ms, got {elapsed:.3f}s"
    assert pctx.completed_steps == {1, 2, 3}
    assert pctx.trend_result["agent"] == "trend_result"
    assert pctx.product_result["agent"] == "product_result"
    # 工作线程对上下文的修改不污染主线程
    assert pctx.title == "main-title"
    assert pctx.errors == []
    assert pctx.run_metrics["concurrency_groups"][-1]["mode"] == "2way"
    assert [s["step"] for s in pctx.run_metrics["steps"]] == [2, 3]
    assert all("queue_ms" in s and "duration_ms" in s for s in pctx.run_metrics["steps"])


def test_timeout_rejects_late_result_and_keeps_other_branch(monkeypatch):
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)
    monkeypatch.setattr(planner_mod, "_stage_timeout_seconds", lambda: 0.05)
    h_slow = _Slow("trend_result", delay=0.25)
    h_fast = _Slow("product_result", delay=0.01)
    planner = _planner_with({"trend_analysis": h_slow, "product_analysis": h_fast})
    pctx = PipelineContext(title="t")
    planner._init_run_metrics(pctx)
    pctx.completed_steps.add(1)
    group = {
        "head_step_num": 2, "member_step_nums": [3], "mode": "2way", "concurrency": 2,
        "steps": [_step(2, "trend_analysis"), _step(3, "product_analysis")],
    }
    t0 = time.perf_counter()
    planner._execute_analysis_group_concurrent(group, pctx, _ctx(), "q")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.20, f"timeout should return quickly, got {elapsed:.3f}s"
    # 另一支成功结果仍可用
    assert pctx.product_result["agent"] == "product_result"
    assert 3 in pctx.completed_steps and 2 not in pctx.completed_steps
    # 超时分支写降级占位 + 错误 + 弃用标记
    assert "error" in pctx.trend_result
    assert any("timeout" in e for e in pctx.errors)
    assert "trend_analysis" in pctx.abandoned_agents
    # 迟到结果被拒收：等待慢线程结束后仍不覆盖降级占位
    time.sleep(0.30)
    assert "error" in pctx.trend_result
    assert "agent" not in pctx.trend_result


def test_branch_failure_does_not_block_others(monkeypatch):
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)
    h_bad = _Slow("trend_result", delay=0.01, fail=True)
    h_ok = _Slow("product_result", delay=0.01)
    planner = _planner_with({"trend_analysis": h_bad, "product_analysis": h_ok})
    pctx = PipelineContext(title="t")
    planner._init_run_metrics(pctx)
    pctx.completed_steps.add(1)
    group = {
        "head_step_num": 2, "member_step_nums": [3], "mode": "2way", "concurrency": 2,
        "steps": [_step(2, "trend_analysis"), _step(3, "product_analysis")],
    }
    planner._execute_analysis_group_concurrent(group, pctx, _ctx(), "q")
    assert pctx.product_result["agent"] == "product_result"
    assert "error" in pctx.trend_result
    assert any("branch boom" in e for e in pctx.errors)
    assert 2 not in pctx.completed_steps


def test_cancel_stops_submitting_and_during_wait(monkeypatch):
    from utils.cancel_token import CancelToken, reset_cancel_token, set_cancel_token
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)
    # 预先取消：不提交任何任务
    token = CancelToken()
    token.cancel()
    tok = set_cancel_token(token)
    try:
        h1 = _Slow("trend_result")
        h2 = _Slow("product_result")
        planner = _planner_with({"trend_analysis": h1, "product_analysis": h2})
        pctx = PipelineContext(title="t")
        planner._init_run_metrics(pctx)
        pctx.completed_steps.add(1)
        group = {
            "head_step_num": 2, "member_step_nums": [3], "mode": "2way", "concurrency": 2,
            "steps": [_step(2, "trend_analysis"), _step(3, "product_analysis")],
        }
        with pytest.raises(Exception):
            planner._execute_analysis_group_concurrent(group, pctx, _ctx(), "q")
        assert h1.calls == 0 and h2.calls == 0
    finally:
        reset_cancel_token(tok)

    # 等待中取消：立即抛出且不合并迟到结果
    token2 = CancelToken()

    def _mutate(c):
        pass

    h3 = _Slow("trend_result", delay=0.2, cancel_token=token2, mutate=_mutate)
    planner2 = _planner_with({"trend_analysis": h3, "product_analysis": _Slow("product_result", delay=0.2)})
    pctx2 = PipelineContext(title="t")
    planner2._init_run_metrics(pctx2)
    pctx2.completed_steps.add(1)
    tok2 = set_cancel_token(token2)
    try:
        with pytest.raises(Exception):
            planner2._execute_analysis_group_concurrent(group, pctx2, _ctx(), "q")
        assert pctx2.trend_result is None and pctx2.product_result is None
    finally:
        reset_cancel_token(tok2)
        time.sleep(0.25)


def test_resume_uses_shared_concurrency_logic(tmp_path, monkeypatch):
    from memory.task_store import TaskRecord, new_task_id, save_task, set_tasks_root
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)
    set_tasks_root(str(tmp_path / "tasks"))
    try:
        h_trend = _Slow("trend_result", delay=0.01)
        h_product = _Slow("product_result", delay=0.01)
        h_risk = _Slow("risk_result", delay=0.01)
        planner = _planner_with({"trend_analysis": h_trend,
                                 "product_analysis": h_product,
                                 "risk_analysis": h_risk})
        called = []
        real_group = planner._execute_analysis_group_concurrent

        def _wrapped(group, pctx, ctx, query):
            called.append(group)
            return real_group(group, pctx, ctx, query)

        planner._execute_analysis_group_concurrent = _wrapped
        plan = [_step(1, "sql_query", ()), _step(2, "trend_analysis"),
                _step(3, "product_analysis"), _step(4, "risk_analysis")]
        rec = save_task(TaskRecord(
            id=new_task_id(), owner="u1", query="分析趋势", title="报告", plan=plan,
            completed_steps=[1], stage_results={"sql_query": {"error": None}},
            dataframe_json='[{"a":1}]', dataset_name="DS", primary_table="",
            status="running", session_id="s1",
        ))
        import database.data_resolver as resolver_mod
        monkeypatch.setattr(resolver_mod.DataResolver, "resolve",
                            staticmethod(lambda *a, **k: {
                                "name": "", "csv_path": "", "description": ""}))
        result = planner.resume(rec.id, "u1", "s1")
        assert result["success"] is True and result["resumed"] is True
        assert len(called) == 1 and called[0]["concurrency"] == 3
        assert result["results"].completed_steps == {1, 2, 3, 4}
        assert result["results"].trend_result["agent"] == "trend_result"
        assert result["run_metrics"]["concurrency_groups"][0]["mode"] == "3way"
    finally:
        set_tasks_root(None)


# ── 确定性复用 ──

def test_version_reuse_validation_and_isolation(tmp_path):
    version_store.set_versions_root(str(tmp_path / "versions"))
    try:
        spec = {
            "dataset_id": "ds", "revision": "rev1", "metric": "金额",
            "aggregation": "sum", "filters": [
                {"column": "地区", "op": "=", "value": "华东"},
                {"column": "产品", "op": "=", "value": "A"},
            ],
            "period": {"column": "日期", "start": "2025-01-01", "end": "2026-01-01"},
            "comparison": "yoy", "grain": "year", "unit": "元",
        }
        version = version_store.create_version(
            owner="u1", session_id="s1", spec=spec,
            facts=[{"id": "fact_current", "value": "1", "unit": "元"}],
            view={"fact_summary": {"text": "摘要", "verified": True},
                  "report_markdown": "报告"},
        )
        base = version_store.get_version("u1", version["id"])
        ok, reason, payload = reusable_from_version("u1", "s1", base, spec, "rev1")
        assert ok is True and reason == "ok"
        assert payload["facts"][0]["id"] == "fact_current"
        assert payload["report_markdown"] == "报告"

        # 规范化口径：筛选条件顺序不影响指纹
        spec_reordered = dict(spec, filters=list(reversed(spec["filters"])))
        assert spec_fingerprint(spec) == spec_fingerprint(spec_reordered)

        checks = [
            ("u2", "s1", "rev1", spec, "user_mismatch"),
            ("u1", "s2", "rev1", spec, "session_mismatch"),
            ("u1", "s1", "rev2", spec, "revision_mismatch"),
            ("u1", "s1", "rev1", dict(spec, unit=""), "spec_mismatch"),
        ]
        for uid, sid, rev, sp, expect in checks:
            ok2, reason2, _ = reusable_from_version(uid, sid, base, sp, rev)
            assert ok2 is False and reason2 == expect

        # 计算版本不匹配（旧版本不参与复用）
        base_old = dict(base, view={**base["view"], "calc_version": "old"})
        ok3, reason3, _ = reusable_from_version("u1", "s1", base_old, spec, "rev1")
        assert ok3 is False and reason3 == "calc_version_mismatch"
        # 不同用户/会话的 cache key 不同（禁用进程级共享）
        assert cache_key("u1", "s1", "rev1", spec) != cache_key("u2", "s1", "rev1", spec)
        assert cache_key("u1", "s1", "rev1", spec) != cache_key("u1", "s2", "rev1", spec)
        # 跨用户读取版本仍为 None
        assert version_store.get_version("u2", version["id"]) is None
    finally:
        version_store.set_versions_root(None)


def test_planner_reuse_checks_and_report_reuse(tmp_path):
    version_store.set_versions_root(str(tmp_path / "versions"))
    try:
        spec = {
            "dataset_id": "ds", "revision": "rev1", "metric": "金额",
            "aggregation": "sum", "filters": [], "period": {
                "column": "日期", "start": "2025-01-01", "end": "2026-01-01"},
            "comparison": "yoy", "grain": "year", "unit": "元",
        }
        version = version_store.create_version(
            owner="u1", session_id="s1", spec=spec,
            facts=[{"id": "fact_current", "value": "123.6", "unit": "元"}],
            view={"fact_summary": {"text": "核验摘要", "verified": True},
                  "report_markdown": "# 旧报告"},
        )
        planner = _planner_with({})
        spec_obj = AnalysisSpec.from_dict(spec)
        ctx = _ctx(base_version_id=version["id"])
        payload = planner._reuse_base_version(ctx, spec_obj, "rev1")
        assert payload is not None and payload["report_markdown"] == "# 旧报告"
        # 不同会话 / 数据版本 → 不复用
        assert planner._reuse_base_version(_ctx(session_id="s2",
                                                base_version_id=version["id"]),
                                           spec_obj, "rev1") is None
        assert planner._reuse_base_version(ctx, spec_obj, "rev2") is None

        # _run_report 复用已核验报告：不调用 report_agent
        class _BoomReport:
            def run(self, payload):
                raise AssertionError("report agent should not be called on reuse")

        planner.report_agent = _BoomReport()
        pctx = PipelineContext(title="t")
        planner._init_run_metrics(pctx)
        pctx.run_metrics["_reused_payload"] = payload
        pctx.fact_summary = {"text": "核验摘要", "verified": True}
        pctx.fact_published = True
        planner._run_report("task", pctx, ctx)
        assert pctx.report_result["markdown"] == "# 旧报告"
        assert pctx.report_result["reused_from_version"] == version["id"]
        assert pctx.run_metrics["duplicate_calls"] >= 1
    finally:
        version_store.set_versions_root(None)


# ── 计时与计数 ──

def test_step_timing_and_run_metrics_counters(monkeypatch):
    captured = []
    monkeypatch.setattr(planner_mod, "emit_progress",
                        lambda channel, payload=None: captured.append((channel, payload)),
                        raising=False)
    monkeypatch.setattr(PlannerAgent, "_emit_progress", staticmethod(
        lambda event_type, data=None: captured.append((event_type, data))))
    planner = _planner_with({"trend_analysis": _Slow("trend_result", delay=0.01)})
    pctx = PipelineContext(title="t")
    planner._init_run_metrics(pctx)
    pctx.run_metrics["sql_attempts"] = 2
    pctx.run_metrics["recompute_queries"] = 1
    ctx = _ctx()
    step = _step(2, "trend_analysis")
    status = planner._execute_step(step, pctx, ctx)
    assert status == "ok"
    timing = [d for t, d in captured if t == "step_timing"][0]
    assert timing["sql_attempts"] == 2
    assert timing["recompute_queries"] == 1
    assert "queue_ms" in timing and timing["queue_ms"] >= 0
    assert pctx.run_metrics["steps"][0]["step"] == 2
    assert pctx.run_metrics["first_content_ms"] is not None
    pctx.journal.append({"status": "cache_hit"})
    public = PlannerAgent._finalize_run_metrics(pctx)
    assert public["duplicate_calls"] >= 1
    assert "sql_attempts" in public and "recompute_queries" in public
    assert not any(str(k).startswith("_") for k in public)


def test_parallel_benefit_over_serial_synthetic(monkeypatch):
    """同组题模拟收益验证：串行 vs 两路/三路；结果一致、调用数一致（成本不增）。"""
    monkeypatch.setattr(planner_mod, "get_progress_emitter", lambda: None)

    def _run_serial(handlers):
        pctx = PipelineContext(title="t")
        planner = _planner_with(handlers)
        planner._init_run_metrics(pctx)
        pctx.completed_steps.add(1)
        t0 = time.perf_counter()
        for i, agent in enumerate(["trend_analysis", "product_analysis", "risk_analysis"], 2):
            planner._execute_step(_step(i, agent), pctx, _ctx())
        return time.perf_counter() - t0, pctx

    def _make_handlers(delay=0.05):
        return {
            "trend_analysis": _Slow("trend_result", delay=delay),
            "product_analysis": _Slow("product_result", delay=delay),
            "risk_analysis": _Slow("risk_result", delay=delay),
        }

    serial_times, results = [], []
    for _ in range(5):
        elapsed, pc = _run_serial(_make_handlers())
        serial_times.append(elapsed)
        results.append((pc.trend_result, pc.product_result, pc.risk_result))

    parallel_times, parallel_results = [], []
    for _ in range(5):
        handlers = _make_handlers()
        planner = _planner_with(handlers)
        pctx = PipelineContext(title="t")
        planner._init_run_metrics(pctx)
        pctx.completed_steps.add(1)
        group = {
            "head_step_num": 2, "member_step_nums": [3, 4], "mode": "3way",
            "concurrency": 3,
            "steps": [_step(2, "trend_analysis"), _step(3, "product_analysis"),
                      _step(4, "risk_analysis")],
        }
        t0 = time.perf_counter()
        planner._execute_analysis_group_concurrent(group, pctx, _ctx(), "q")
        parallel_times.append(time.perf_counter() - t0)
        parallel_results.append((pctx.trend_result, pctx.product_result, pctx.risk_result))
        assert sum(h.calls for h in handlers.values()) == 3  # 无额外调用（成本不增）

    assert parallel_results == results  # 正确结果一致
    serial_p50 = sorted(serial_times)[2]
    parallel_p50 = sorted(parallel_times)[2]
    # 模拟实验阈值：P95 目标降低 20%，这里 3×50ms 并发应远优于该门槛
    assert parallel_p50 < serial_p50 * 0.8
