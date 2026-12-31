"""api/chat_stream.py 单元测试：纯函数表测 + 流翻译核心直测。

与 tests/test_chat_sse_api.py 的分工：那边经 TestClient 钉住 /api/chat
端到端线协议（字节级不变的重构安全网）；这里绕开 HTTP 层，直接以假
agent/memory/is_disconnected 注入，覆盖端点测试够不着的分支——
断连采样（心跳期/每 20 chunk）、取消路径三不做、图表 diff、事件路由。
"""
import asyncio
import json
import threading
from pathlib import Path
from queue import Queue

import pytest

from api.chat_stream import (
    progress_event_token,
    stream_chat_sse,
    thinking_token,
)

# ── 纯函数：进度事件路由 ──

def test_metrics_event_routed_to_metrics_token():
    ev = {"type": "metrics", "input_tokens": 12}
    assert progress_event_token(ev) == \
        f"data: [METRICS:{json.dumps(ev, ensure_ascii=False)}]\n\n"


def test_decision_event_routed_to_decision_token():
    ev = {"type": "decision", "tool": "run_full_analysis"}
    assert progress_event_token(ev) == \
        f"data: [DECISION:{json.dumps(ev, ensure_ascii=False)}]\n\n"


def test_other_event_defaults_to_step_token():
    ev = {"type": "step", "index": 1, "name": "sql_query"}
    assert progress_event_token(ev) == \
        f"data: [STEP:{json.dumps(ev, ensure_ascii=False)}]\n\n"


# ── 纯函数：THINKING 切片 ──

def test_thinking_token_strips_marker_keeps_frame():
    assert thinking_token("[THINKING]解析问题中") == "data: [THINKING]解析问题中\n\n"


def test_non_thinking_chunk_returns_none():
    assert thinking_token("普通正文。") is None


# ── 流翻译核心：直测（假 agent/memory/is_disconnected）──

class _FakeMemory:
    def __init__(self):
        self.end_calls = []

    def end_turn(self, user_id, session_id, query, response, input_tokens=None):
        self.end_calls.append({"response": response, "input_tokens": input_tokens})


class _FakeAgent:
    def __init__(self, chunks=(), exc=None, on_start=None):
        self.chunks = list(chunks)
        self.exc = exc
        self.on_start = on_start
        self._last_input_tokens = 7

    def execute_stream(self, query, history=None, user_id=None,
                       session_id=None, progress_emitter=None, cancel_token=None):
        if self.on_start:
            self.on_start(progress_emitter)
        yield from self.chunks
        if self.exc:
            raise self.exc


def _collect(agen):
    """收集异步生成器的全部输出（无 asyncio 插件，手动跑 loop）。"""

    async def _run():
        return [item async for item in agen]

    return asyncio.run(_run())


def _stream(agent, mem, *, disconnected=False, cancel=None,
            interval=15.0):
    from utils.cancel_token import CancelToken
    if cancel is None:
        cancel = CancelToken()

    async def _is_disc():
        return disconnected

    return _collect(stream_chat_sse(
        agent=agent, memory_service=mem, query="分析", user_id="u1",
        session_id="s1", mem_context=[], new_session=False,
        cancel=cancel, is_disconnected=_is_disc,
        heartbeat_interval=interval,
    ))


def test_stream_happy_path_frames_and_persists():
    mem = _FakeMemory()
    out = _stream(_FakeAgent(["[THINKING]想", "第一句。第二句。"]), mem)

    assert out[0] == "data: [SESSION]s1\n\n"
    assert "data: [THINKING]想\n\n" in out
    # 按句拆分逐个下发
    assert "data: 第一句。\n\n" in out
    assert "data: 第二句。\n\n" in out
    assert out[-1] == "data: [DONE]\n\n"
    # 入记忆的是纯正文（[THINKING] 不落库）+ 实测 token
    assert len(mem.end_calls) == 1
    assert mem.end_calls[0]["response"] == "第一句。第二句。"
    assert mem.end_calls[0]["input_tokens"] == 7


def test_stream_progress_events_routed():
    mem = _FakeMemory()

    def _emit(emitter):
        emitter.emit("step", {"index": 1, "name": "sql_query"})

    out = _stream(_FakeAgent(["好。"], on_start=_emit), mem)
    assert any(line.startswith("data: [STEP:") for line in out)


def test_stream_error_yields_error_token_no_done_no_memory():
    mem = _FakeMemory()
    out = _stream(_FakeAgent(["部分。"], exc=RuntimeError("boom")), mem)

    assert "data: [ERROR] 模型服务请求失败，请检查配置或稍后重试\n\n" in out
    assert not any("[DONE]" in line for line in out)
    assert mem.end_calls == []


def test_stream_pre_cancelled_skips_done_and_memory():
    from utils.cancel_token import CancelToken
    cancel = CancelToken()
    cancel.cancel()
    mem = _FakeMemory()
    out = _stream(_FakeAgent(["内容。"]), mem, cancel=cancel)

    assert not any("[DONE]" in line for line in out)
    assert mem.end_calls == []
    # 取消后不再下发正文
    assert not any("内容。" in line for line in out)


@pytest.mark.parametrize("late_chunks", [(), ("延迟输出。",)], ids=["done-only", "late-chunk"])
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_stream_disconnect_on_heartbeat_cancels_and_aborts(late_chunks, caplog):
    mem = _FakeMemory()
    from utils.cancel_token import CancelToken

    cancel = CancelToken()
    release_producer = threading.Event()
    producer_threads = Queue()

    def _pause_producer(_emitter):
        producer_threads.put(threading.current_thread())
        assert release_producer.wait(timeout=5)

    agent = _FakeAgent(late_chunks, on_start=_pause_producer)
    try:
        out = _stream(agent, mem, disconnected=True, cancel=cancel, interval=0.05)
    finally:
        # _stream 返回时事件循环已关闭，此时才允许生产者投递。
        release_producer.set()
        worker = producer_threads.get(timeout=5)
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert "Event loop is closed" not in caplog.text
    assert not any("[DONE]" in line for line in out)
    assert mem.end_calls == []          # 断连不入记忆
    assert cancel.cancelled             # 已通知生产者止损
    # 心跳帧不再下发给已断开的客户端
    assert "[KEEPALIVE]" not in "".join(out)


def test_stream_disconnect_sampled_every_20_chunks():
    mem = _FakeMemory()
    from utils.cancel_token import CancelToken
    cancel = CancelToken()
    chunks = [f"第{i}句。" for i in range(25)]

    out = _stream(_FakeAgent(chunks), mem, disconnected=True, cancel=cancel)

    assert not any("[DONE]" in line for line in out)
    assert mem.end_calls == []
    assert cancel.cancelled


def test_stream_new_charts_emitted_and_embedded(monkeypatch, tmp_path):
    from utils import report_paths
    from utils.request_context import reset_request_context, set_request_context

    monkeypatch.setattr(report_paths, "get_abs_path", lambda p: str(tmp_path / p))
    urls = []
    token = set_request_context("u1")
    try:
        for _ in range(3):
            path = Path(report_paths.new_artifact_path("charts", "html"))
            path.write_text("chart", encoding="utf8")
            urls.append(report_paths.fs_to_web_url(str(path)))
    finally:
        reset_request_context(token)

    def _emit(emitter):
        for url in urls[1:]:
            emitter.emit("chart", {"url": url})

    mem = _FakeMemory()
    out = _stream(_FakeAgent(["图好了。"], on_start=_emit), mem)
    assert [frame for frame in out if "[CHART:" in frame] == [
        f"data: [CHART:{url}]\n\n" for url in urls[1:]
    ]
    assert out[-1] == "data: [DONE]\n\n"
    assert mem.end_calls[0]["response"].endswith("\n".join(f"[CHART:{u}]" for u in urls[1:]))
    assert urls[0] not in mem.end_calls[0]["response"]
