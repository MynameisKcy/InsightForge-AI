#!/usr/bin/env python3
"""InsightForge AI — 单用户端到端性能基准（真实走 HTTP + SSE）。

流程：注册/登录 bench 用户 → 检查数据集（无则上传内置样例 CSV）→
5 类查询 × N 次迭代，消费 SSE 流到 [DONE] → 输出 P50/P95/P99/均值 + Token/成本。

统计口径（stats_version=2）：
- 传输完成 = HTTP 200 + 收到 [DONE] + 未收到 [ERROR]（提前断流/超时计失败）；
- 成功分位数只统计传输完成的请求，失败耗时单列（failure_p50_s/failure_p95_s）；
- 首个有效内容排除心跳与进度事件（SESSION/STEP/METRICS 等协议帧）；
- 缺失 [METRICS] 时 token/cost 标 None 并计入 metrics_unknown，不静默当 0。

用法（服务已启动的前提下）：
    python scripts/benchmark.py                     # 默认 http://localhost:8502，5 轮
    python scripts/benchmark.py --base-url http://localhost:8502 --iterations 3
"""

import argparse
import csv
import hashlib
import io
import json
import os
import random
import statistics
import sys
import time
import uuid
from datetime import date, timedelta
from pathlib import Path

import requests

# 任意 cwd 直接运行均可用：把 repo 根挂进 sys.path（本脚本位于 scripts/ 下）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.sse_protocol import DATA_PREFIX, DONE, ERROR, METRICS, parse_frame

STATS_VERSION = 2

QUERIES = [
    "数据里一共有多少条记录？",
    "按月份统计销售额趋势",
    "对比各个区域的销售金额",
    "检测销售额中的异常值",
    "总结这份数据的关键发现",
]


def ensure_auth(base_url: str, password: str | None = None, account: str | None = None) -> str:
    """获取 Bearer token。

    优先使用预先授权的评测账号登录（account + password），保留服务端模型权限控制；
    未提供账号时向后兼容注册临时用户（需服务端开启注册）。
    """
    account = (account or "").strip()
    if account:
        if not password:
            raise SystemExit("使用预授权评测账号需要提供密码（--password 或 EVAL_PASSWORD）")
        resp = requests.post(
            f"{base_url}/api/login", json={"account": account, "password": password}, timeout=30
        )
        body = resp.json() if resp.content else {}
        if resp.ok and body.get("success") and body.get("token"):
            return body["token"]
        raise SystemExit(f"登录失败: {resp.status_code} {body}")
    if not password:
        password = f"bench_{uuid.uuid4().hex[:12]}"
    new_account = f"bench_{uuid.uuid4().hex[:8]}"
    resp = requests.post(
        f"{base_url}/api/register", json={"account": new_account, "password": password}, timeout=30
    )
    body = resp.json() if resp.content else {}
    if body.get("success") and body.get("token"):
        return body["token"]
    raise SystemExit(
        f"注册失败: {resp.status_code} {body}；请使用预授权评测账号（--account/--password 或 "
        "EVAL_ACCOUNT/EVAL_PASSWORD）"
    )


def upload_dataset(
    base_url: str, token: str, filename: str, content: bytes, timeout: float = 120
) -> dict:
    """上传 CSV 并核对返回的数据版本（内容 SHA-256），防止沿用非预期数据。"""
    headers = {"Authorization": f"Bearer {token}"}
    files = {"file": (filename, content, "text/csv")}
    resp = requests.post(
        f"{base_url}/api/datasets/upload", headers=headers, files=files, timeout=timeout
    )
    body = resp.json() if resp.ok else {}
    if not resp.ok or body.get("error"):
        raise SystemExit(f"数据集上传失败: {resp.status_code} {body}")
    expected = hashlib.sha256(content).hexdigest()
    if body.get("revision") != expected:
        raise SystemExit(
            f"数据集版本校验失败: expected={expected[:12]} got={str(body.get('revision'))[:12]}"
        )
    return body


def ensure_dataset(base_url: str, token: str) -> str:
    """确保 bench 用户至少有一个数据集；没有则上传生成的样例销售 CSV，返回数据集名。"""
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(f"{base_url}/api/datasets", headers=headers, timeout=30)
    datasets = resp.json() if resp.ok else []
    # 兼容返回结构：list 或 {"datasets": [...]}
    if isinstance(datasets, dict):
        datasets = datasets.get("datasets", [])
    if datasets:
        name = (
            datasets[0].get("display_name")
            or datasets[0].get("name")
            or datasets[0].get("table_name")
        )
        print(f"  使用已有数据集: {name}")
        return name

    # 生成 200 行样例销售数据
    regions = ["华东", "华北", "华南", "西南", "东北"]
    products = ["云帆CRM标准版", "云帆CRM专业版", "数据洞察模块", "定制开发服务"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["订单日期", "区域", "产品", "销售额", "数量"])
    today = date.today()  # noqa: DTZ011  （基准脚本用本地日期生成样例数据）
    for i in range(200):
        d = today - timedelta(days=random.randint(0, 180))
        writer.writerow(
            [
                d.isoformat(),
                random.choice(regions),
                random.choice(products),
                round(random.uniform(2000, 50000), 2),
                random.randint(1, 20),
            ]
        )
    content = buf.getvalue().encode("utf-8")
    body = upload_dataset(base_url, token, "bench_sales.csv", content)
    name = body.get("display_name") or body.get("name") or "bench_sales"
    print(f"  已上传样例数据集: {name}")
    return name


def consume_sse_lines(lines, started: float, clock=time.perf_counter) -> dict:
    """消费 SSE 行流，返回传输结果（纯函数，离线可测）。

    判定：HTTP 成功（由调用方传入）、收到 DONE 且未出现 ERROR 才算传输完成；
    ERROR 后即使再收到 DONE 也计失败（错误不可被后续 DONE 掩盖）；
    流提前结束且未收到 DONE/ERROR 计失败（stream ended without [DONE]）。
    """
    first_content_s = None
    last_metrics = None
    error = ""
    done = False
    for raw in lines:
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if not line.startswith(DATA_PREFIX):
            continue
        data = line[len(DATA_PREFIX) :]
        tok, payload = parse_frame(data)
        if tok == METRICS:
            try:
                last_metrics = json.loads(payload.strip())
            except json.JSONDecodeError:
                pass
        elif tok == ERROR:
            error = payload.strip() or "ERROR"
        elif tok == DONE:
            done = True
            break
        elif tok == "":
            if data.strip() and first_content_s is None:
                first_content_s = clock() - started
    completion_s = clock() - started
    if not done and not error:
        error = "stream ended without [DONE]"
    ok = bool(done) and not error
    return {
        "ok": ok,
        "done": done,
        "error": error,
        "http_status": 200,
        "first_content_s": first_content_s if ok else None,
        "completion_s": completion_s,
        "metrics": last_metrics,
    }


def _failed_outcome(started: float, clock, error: str, *, http_status=None) -> dict:
    return {
        "ok": False,
        "done": False,
        "error": error,
        "http_status": http_status,
        "first_content_s": None,
        "completion_s": clock() - started,
        "metrics": None,
    }


def run_one(
    base_url: str,
    token: str,
    query: str,
    *,
    session_id: str = "",
    timeout: float = 600,
    clock=time.perf_counter,
) -> dict:
    """跑一次对话（默认每次新会话），返回结构化传输结果。

    session_id 传空串让服务端新建会话：传自造 ID 会命中 IDOR 防护直接 404
    （会话不存在即拒绝，且 404 响应体非 SSE，须按 HTTP 状态码判失败）。
    """
    headers = {"Authorization": f"Bearer {token}"}
    start = clock()
    try:
        resp = requests.post(
            f"{base_url}/api/chat",
            headers=headers,
            stream=True,
            timeout=timeout,
            json={"query": query, "session_id": session_id},
        )
    except requests.Timeout:
        return _failed_outcome(start, clock, f"timeout after {timeout}s")
    except requests.RequestException as e:
        return _failed_outcome(start, clock, f"request failed: {type(e).__name__}")
    if resp.status_code != 200:
        body = getattr(resp, "text", "") or ""
        return _failed_outcome(
            start, clock, f"HTTP {resp.status_code}: {body[:80]}", http_status=resp.status_code
        )
    try:
        return consume_sse_lines(resp.iter_lines(), start, clock=clock)
    except requests.Timeout:
        return _failed_outcome(
            start, clock, f"timeout after {timeout}s", http_status=resp.status_code
        )
    except requests.RequestException as e:
        return _failed_outcome(
            start, clock, f"stream interrupted: {type(e).__name__}", http_status=resp.status_code
        )


def percentile(sorted_latencies: list[float], p: float) -> float:
    """线性插值分位数（小样本下比取整下标更稳）。"""
    if len(sorted_latencies) == 1:
        return sorted_latencies[0]
    k = (len(sorted_latencies) - 1) * p
    f, c = int(k), min(int(k) + 1, len(sorted_latencies) - 1)
    return sorted_latencies[f] + (sorted_latencies[c] - sorted_latencies[f]) * (k - f)


def _pct(sorted_values: list[float], p: float):
    if not sorted_values:
        return None
    return round(percentile(sorted_values, p), 2)


def summarize_outcomes(
    outcomes: list[dict], *, base_url: str = "", iterations: int = 0, queries: int = 0
) -> dict:
    """聚合传输结果（纯函数）。

    - 无样本时各分位数为 None（空值），不返回 0 误导；
    - 失败耗时不混入成功分位数，单独报告 failure_p50_s/failure_p95_s；
    - 只有传输完成（ok）的请求参与 p50_s/p95_s/p99_s/mean_s。
    保留旧 benchmark 输出字段名并追加 stats_version。
    """
    successes = [o for o in outcomes if o.get("ok")]
    failures = [o for o in outcomes if not o.get("ok")]
    success_lat = sorted(float(o.get("completion_s", 0.0)) for o in successes)
    failure_lat = sorted(float(o.get("completion_s", 0.0)) for o in failures)
    first_contents = sorted(
        float(o["first_content_s"]) for o in successes if o.get("first_content_s") is not None
    )
    known_metrics = [o["metrics"] for o in successes if isinstance(o.get("metrics"), dict)]
    metrics_unknown = sum(1 for o in outcomes if not isinstance(o.get("metrics"), dict))
    if known_metrics:
        total_in = sum(int(m.get("input_tokens", 0) or 0) for m in known_metrics)
        total_out = sum(int(m.get("output_tokens", 0) or 0) for m in known_metrics)
        cost = round(sum(float(m.get("cost_cny", 0) or 0) for m in known_metrics), 4)
    else:
        total_in = total_out = None
        cost = None

    result = {
        "stats_version": STATS_VERSION,
        "base_url": base_url,
        "iterations": iterations,
        "queries": queries,
        "samples": len(outcomes),
        "failures": len(failures),
        "success_samples": len(successes),
        "p50_s": _pct(success_lat, 0.50),
        "p95_s": _pct(success_lat, 0.95),
        "p99_s": _pct(success_lat, 0.99),
        "mean_s": round(statistics.mean(success_lat), 2) if success_lat else None,
        "completion_p50_s": _pct(success_lat, 0.50),
        "completion_p95_s": _pct(success_lat, 0.95),
        "first_content_p50_s": _pct(first_contents, 0.50),
        "first_content_p95_s": _pct(first_contents, 0.95),
        "failure_p50_s": _pct(failure_lat, 0.50),
        "failure_p95_s": _pct(failure_lat, 0.95),
        "token_input": total_in,
        "token_output": total_out,
        "cost_cny": cost,
        "metrics_unknown": metrics_unknown,
    }
    return result


def main():
    parser = argparse.ArgumentParser(description="InsightForge AI 性能基准")
    parser.add_argument("--base-url", default="http://localhost:8502")
    parser.add_argument("--iterations", type=int, default=5, help="每类查询的重复次数")
    parser.add_argument(
        "--max-queries",
        type=int,
        default=len(QUERIES),
        help="只跑前 N 类查询（默认全跑；CI 冒烟用 1 省配额）",
    )
    parser.add_argument(
        "--account",
        default=os.getenv("EVAL_ACCOUNT") or os.getenv("BENCH_ACCOUNT", ""),
        help="预先授权的评测账号（默认取 EVAL_ACCOUNT / BENCH_ACCOUNT）",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("EVAL_PASSWORD") or os.getenv("BENCH_PASSWORD", ""),
        help="评测账号密码（默认取 EVAL_PASSWORD / BENCH_PASSWORD；未提供账号时生成临时密码）",
    )
    args = parser.parse_args()

    queries = QUERIES[: max(1, min(args.max_queries, len(QUERIES)))]
    print(
        f"🚀 性能基准 (base_url={args.base_url}, iterations={args.iterations}, "
        f"queries={len(queries)})"
    )
    account = args.account.strip()
    password = args.password or ("" if account else f"bench_{uuid.uuid4().hex[:12]}")
    token = ensure_auth(args.base_url, password, account=account or None)
    print("  bench 用户就绪")
    ensure_dataset(args.base_url, token)

    outcomes: list[dict] = []
    seq = 0
    for query in queries:
        for _ in range(args.iterations):
            seq += 1
            outcome = run_one(args.base_url, token, query)
            outcomes.append(outcome)
            latency = outcome["completion_s"]
            status = f"{latency:.2f}s" if outcome["ok"] else f"FAIL ({outcome['error'][:40]})"
            print(f"  [{seq:2d}] {query[:18]:<20} {status}")

    result = summarize_outcomes(
        outcomes, base_url=args.base_url, iterations=args.iterations, queries=len(queries)
    )

    print("\n📊 性能结果:")
    print(f"  样本数: {result['samples']}（失败 {result['failures']}）")
    print(f"  P50: {result['p50_s']}s   P95: {result['p95_s']}s   P99: {result['p99_s']}s")
    print(f"  平均: {result['mean_s']}s")
    print(
        f"  首个有效内容 P50/P95: {result['first_content_p50_s']}s / "
        f"{result['first_content_p95_s']}s"
    )
    if result["failures"]:
        print(f"  失败耗时 P50/P95: {result['failure_p50_s']}s / {result['failure_p95_s']}s")
    print(
        f"  Token: 输入 {result['token_input']} / 输出 {result['token_output']}，"
        f"估算成本 ¥{result['cost_cny']}（缺指标 {result['metrics_unknown']}）"
    )

    out_file = Path(__file__).resolve().parent.parent / "agent" / "logs" / "benchmark_results.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已保存: {out_file}")
    if outcomes and any(not o["ok"] for o in outcomes):
        sys.exit(1)


if __name__ == "__main__":
    main()
