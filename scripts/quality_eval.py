#!/usr/bin/env python3
"""独立质量评测入口（真实模型，走 /api/chat，手动门控）。

与 scripts/benchmark.py（性能基准）分离：
- 使用预先授权的评测账号登录（--account/--password 或 EVAL_ACCOUNT/EVAL_PASSWORD），
  保留服务端模型权限白名单控制；未提供账号时兼容注册临时用户；
- 固定合成 fixture 上传并核对内容 revision（不复用账号下任意已有表）；
- 每道独立题新建会话，多轮题继承 SESSION；
- 逐题独立评分（文本/数值/表格/排名/拒答），输出逐题结果与分母；
- 固定模型/提示词(commit)/数据版本/采样参数并受单次费用上限约束：
  每次请求前检查剩余预算，多轮累计费用，费用未知时暂停后续付费请求；
- 报告写入 logs/eval_runs/<UTC>-<model>.json，与离线报告通过 mode 字段区分。

用法（服务已启动，配置好模型）：
    EVAL_ACCOUNT=eval_user EVAL_PASSWORD=... python scripts/quality_eval.py --max-cases 5
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.benchmark import ensure_auth, upload_dataset
from tests.analysis_eval.cases import CASES, dataset_path
from tests.analysis_eval.graders import grade_live_case
from tests.analysis_eval.report import build_report
from utils.sse_protocol import DATA_PREFIX, DONE, ERROR, METRICS, SESSION, STEP, parse_frame


def _git_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(Path(__file__).resolve().parent.parent),
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def ask_live(
    base_url: str, token: str, query: str, session_id: str = "", timeout: float = 600
) -> dict:
    """发一次真实 /api/chat 请求并解析 SSE（正文 / session / metrics / step）。"""
    headers = {"Authorization": f"Bearer {token}"}
    start = time.perf_counter()
    outcome = {
        "transport_ok": False,
        "error": "",
        "answer_text": "",
        "session_id": session_id,
        "first_content_s": None,
        "completion_s": None,
        "metrics": None,
        "step_agents": [],
        "done": False,
    }
    try:
        resp = requests.post(
            f"{base_url}/api/chat",
            headers=headers,
            stream=True,
            timeout=timeout,
            json={"query": query, "session_id": session_id},
        )
    except requests.Timeout:
        outcome["error"] = f"timeout after {timeout}s"
        outcome["completion_s"] = round(time.perf_counter() - start, 3)
        return outcome
    except requests.RequestException as e:
        outcome["error"] = f"request failed: {type(e).__name__}"
        outcome["completion_s"] = round(time.perf_counter() - start, 3)
        return outcome
    if resp.status_code != 200:
        outcome["error"] = f"HTTP {resp.status_code}: {getattr(resp, 'text', '')[:80]}"
        outcome["completion_s"] = round(time.perf_counter() - start, 3)
        return outcome

    text_parts = []
    done = False
    error = ""
    try:
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            if not line.startswith(DATA_PREFIX):
                continue
            data = line[len(DATA_PREFIX) :]
            tok, payload = parse_frame(data)
            if tok == METRICS:
                try:
                    outcome["metrics"] = json.loads(payload.strip())
                except json.JSONDecodeError:
                    pass
            elif tok == ERROR:
                error = payload.strip() or "ERROR"
            elif tok == SESSION:
                outcome["session_id"] = payload.strip()
            elif tok == STEP:
                try:
                    ev = json.loads(payload)
                    agent = ev.get("agent") or ev.get("step") or ev.get("type")
                    if agent:
                        outcome["step_agents"].append(str(agent))
                except json.JSONDecodeError:
                    pass
            elif tok == DONE:
                done = True
                break
            elif tok == "":
                if data.strip():
                    if outcome["first_content_s"] is None:
                        outcome["first_content_s"] = round(time.perf_counter() - start, 3)
                    text_parts.append(data)
    except requests.Timeout:
        error = f"timeout after {timeout}s"
    except requests.RequestException as e:
        error = f"stream interrupted: {type(e).__name__}"
    outcome["done"] = done
    outcome["completion_s"] = round(time.perf_counter() - start, 3)
    outcome["answer_text"] = "\n".join(text_parts).strip()
    if not done and not error:
        error = "stream ended without [DONE]"
    outcome["error"] = error
    outcome["transport_ok"] = bool(done) and not error
    if not outcome["transport_ok"]:
        outcome["first_content_s"] = None
    return outcome


def _known_cost(metrics) -> float | None:
    """返回已知费用；缺失 METRICS/cost_cny 或非法值返回 None（未知，不按 0 处理）。"""
    if not isinstance(metrics, dict) or "cost_cny" not in metrics:
        return None
    raw = metrics.get("cost_cny")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        cost = float(raw)
    except (TypeError, ValueError):
        return None
    if cost < 0:
        return None
    return cost


def _token_counts(metrics) -> tuple[int, int]:
    if not isinstance(metrics, dict):
        return 0, 0
    try:
        return int(metrics.get("input_tokens") or 0), int(metrics.get("output_tokens") or 0)
    except (TypeError, ValueError):
        return 0, 0


def run_live_eval(
    base_url: str,
    *,
    cases=None,
    max_cost_cny: float = 5.0,
    timeout: float = 600,
    max_cases: int = 0,
    datasets=None,
    password: str | None = None,
    account: str | None = None,
) -> dict:
    selected = list(cases or CASES)
    if max_cases > 0:
        selected = selected[:max_cases]
    needed = sorted({c["dataset"] for c in selected})
    if datasets:
        needed = [d for d in needed if d in datasets]
        selected = [c for c in selected if c["dataset"] in datasets]

    if account is None:
        account = os.getenv("EVAL_ACCOUNT") or os.getenv("ANALYSIS_EVAL_ACCOUNT", "")
    if password is None:
        password = os.getenv("EVAL_PASSWORD") or os.getenv("ANALYSIS_EVAL_PASSWORD", "")
    account_clean = (account or "").strip()
    if account_clean and not password:
        raise SystemExit("使用预授权评测账号需要提供密码（--password 或 EVAL_PASSWORD）")
    token = ensure_auth(
        base_url,
        password or f"qe_{uuid.uuid4().hex[:12]}",
        account=account_clean or None,
    )
    revisions = {}
    for ds in needed:
        content = dataset_path(ds).read_bytes()
        body = upload_dataset(base_url, token, f"eval_{ds}.csv", content)
        expected = hashlib.sha256(content).hexdigest()
        assert body.get("revision") == expected
        revisions[ds] = expected

    records = []
    spent = 0.0
    budget_exhausted = False
    stop_reason = ""
    cost_unknown = False

    def _stop_due_budget() -> bool:
        return cost_unknown or max_cost_cny <= 0 or spent >= max_cost_cny

    for case in selected:
        if _stop_due_budget():
            budget_exhausted = True
            stop_reason = stop_reason or ("metrics_unknown" if cost_unknown else "budget_exhausted")
            break
        turns = case.get("turns") or [{"question": case["question"]}]
        session_id = ""
        last = None
        executed_turns = 0
        case_cost = 0.0
        case_in = 0
        case_out = 0
        case_metrics_known = True
        turn_error = ""

        for turn in turns:
            if _stop_due_budget():
                budget_exhausted = True
                stop_reason = stop_reason or (
                    "metrics_unknown" if cost_unknown else "budget_exhausted"
                )
                turn_error = (
                    "费用未知，已暂停后续付费请求"
                    if cost_unknown
                    else "预算不足，已暂停后续付费请求"
                )
                break
            last = ask_live(
                base_url, token, turn["question"], session_id=session_id, timeout=timeout
            )
            executed_turns += 1
            if last["session_id"]:
                session_id = last["session_id"]
            metrics = last.get("metrics")
            cost = _known_cost(metrics)
            if cost is None:
                cost_unknown = True
                case_metrics_known = False
                budget_exhausted = True
                stop_reason = stop_reason or "metrics_unknown"
                turn_error = "费用未知，已暂停后续付费请求"
            else:
                case_cost += cost
                spent += cost
                tin, tout = _token_counts(metrics)
                case_in += tin
                case_out += tout
            if not last["transport_ok"]:
                break
            if cost is None:
                break

        if last is None:
            break
        completed_all_turns = executed_turns == len(turns) and bool(last.get("transport_ok"))
        record_transport_ok = bool(last.get("transport_ok")) and completed_all_turns
        if not completed_all_turns and last.get("transport_ok"):
            turn_error = turn_error or "未完成全部轮次"

        graded = grade_live_case(
            case,
            last.get("answer_text", ""),
            transport_ok=record_transport_ok,
            step_agents=last.get("step_agents", []),
            needs_manual_review=False,
        )
        graded["transport_ok"] = record_transport_ok
        graded["completion_s"] = last.get("completion_s")
        graded["first_content_s"] = last.get("first_content_s") if record_transport_ok else None
        graded["metrics"] = (
            {"input_tokens": case_in, "output_tokens": case_out, "cost_cny": round(case_cost, 6)}
            if case_metrics_known
            else None
        )
        if not last["transport_ok"] and last.get("error"):
            graded["reasons"].append(last["error"])
        if turn_error:
            graded["reasons"].append(turn_error)
        records.append(graded)

    meta = {
        "base_url": base_url,
        "model": os.getenv("CHAT_MODEL_NAME", "unknown"),
        "prompt_version": _git_commit(),
        "data_revisions": revisions,
        "sampling": {"temperature": os.getenv("CHAT_TEMPERATURE", "config-default")},
        "budget_cny": max_cost_cny,
        "spent_cny": round(spent, 4),
        "budget_exhausted": budget_exhausted,
        "budget_stop_reason": stop_reason or None,
        "cost_unknown": cost_unknown,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return build_report(records, mode="live", meta=meta)


def main():
    parser = argparse.ArgumentParser(description="InsightForge AI 真实模型质量评测")
    parser.add_argument("--base-url", default="http://localhost:8502")
    parser.add_argument("--max-cases", type=int, default=0, help="只跑前 N 题（0=全量）")
    parser.add_argument("--max-cost-cny", type=float, default=5.0, help="单次运行费用上限")
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument(
        "--dataset", action="append", default=None, help="只跑指定数据集（可多次指定）"
    )
    parser.add_argument(
        "--account",
        default=os.getenv("EVAL_ACCOUNT") or os.getenv("ANALYSIS_EVAL_ACCOUNT", ""),
        help="预先授权的评测账号（默认取 EVAL_ACCOUNT / ANALYSIS_EVAL_ACCOUNT）",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("EVAL_PASSWORD") or os.getenv("ANALYSIS_EVAL_PASSWORD", ""),
        help="评测账号密码（默认取 EVAL_PASSWORD / ANALYSIS_EVAL_PASSWORD）",
    )
    parser.add_argument("--out-dir", default=None)
    args = parser.parse_args()

    report = run_live_eval(
        args.base_url,
        max_cost_cny=args.max_cost_cny,
        timeout=args.timeout,
        max_cases=args.max_cases,
        datasets=args.dataset,
        account=args.account.strip() or None,
        password=args.password or None,
    )
    out_dir = (
        Path(args.out_dir)
        if args.out_dir
        else (Path(__file__).resolve().parent.parent / "logs" / "eval_runs")
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fname = out_dir / f"{stamp}-{report['meta']['model']}.json"
    fname.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"质量评测（live） samples={report['samples']} "
        f"transport={report['transport_completion_rate']} "
        f"整题正确率={report['whole_question_accuracy']} "
        f"数字准确率={report['number_accuracy']} 覆盖率={report['number_coverage']}"
    )
    print(f"分母: {report['denominators']}")
    print(f"报告已保存: {fname}")


if __name__ == "__main__":
    main()
