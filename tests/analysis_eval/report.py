"""质量评测报告聚合：指标口径 + 分母 + 逐题结果。

严格区分离线与真实模型（mode 字段），无样本指标返回 None；
失败耗时单列，不混入成功分位数；缺失 METRICS 标未知。
"""
from scripts.benchmark import percentile

STATS_VERSION = 2


def _pct(values, p):
    if not values:
        return None
    vals = sorted(values)
    return round(percentile(vals, p), 2)


def _rate(num, den):
    return round(num / den, 4) if den else None


def build_report(records: list[dict], *, mode: str = "offline", meta: dict | None = None) -> dict:
    """聚合逐题结果。records 见 tests/analysis_eval/README.md。"""
    report = {
        "stats_version": STATS_VERSION,
        "mode": mode,
        "meta": meta or {},
        "samples": len(records),
    }
    main = [r for r in records if not r.get("observation")]
    observations = [r for r in records if r.get("observation")]

    # 传输完成率
    transport_ok = sum(1 for r in records if r.get("transport_ok", True))
    report["transport_completion_rate"] = _rate(transport_ok, len(records))
    report["transport"] = {
        "initiated": len(records),
        "completed": transport_ok,
        "failed": len(records) - transport_ok,
    }

    # 整题正确率（排除观察项）
    correct_main = sum(1 for r in main if r.get("passed"))
    report["whole_question_accuracy"] = _rate(correct_main, len(main))
    report["denominators"] = {
        "all_questions": len(records),
        "main_questions": len(main),
        "observation_questions": len(observations),
        "correct_main": correct_main,
    }

    # 数字准确率与覆盖率
    req_total = sum(int((r.get("number_stats") or {}).get("required_total", 0)) for r in main)
    answered = sum(int((r.get("number_stats") or {}).get("answered", 0)) for r in main)
    correct_num = sum(int((r.get("number_stats") or {}).get("correct", 0)) for r in main)
    extra_numbers = []
    for r in main:
        for raw in (r.get("number_stats") or {}).get("extra_numbers", []):
            extra_numbers.append({"id": r.get("id"), "raw": raw})
    report["number_accuracy"] = _rate(correct_num, answered)
    report["number_coverage"] = _rate(answered, req_total)
    report["numbers"] = {
        "required_total": req_total,
        "answered": answered,
        "correct": correct_num,
        "extra_unsupported": extra_numbers,
    }

    # 校验效果（注入错误检出 / 正确样本误拦 / 修复后答对）
    ver = [r.get("verification") for r in records if isinstance(r.get("verification"), dict)]
    if ver:
        injected = [v for v in ver if v.get("injected")]
        correct_samples = [v for v in ver if v.get("correct_sample")]
        repaired = [v for v in ver if v.get("repair_attempted")]
        report["verification"] = {
            "injected": len(injected),
            "detected": sum(1 for v in injected if v.get("detected")),
            "detection_rate": _rate(sum(1 for v in injected if v.get("detected")), len(injected)),
            "correct_samples": len(correct_samples),
            "false_blocks": sum(1 for v in correct_samples if v.get("blocked")),
            "false_block_rate": _rate(sum(1 for v in correct_samples if v.get("blocked")),
                                      len(correct_samples)),
            "repair_attempts": len(repaired),
            "repair_succeeded": sum(1 for v in repaired if v.get("repair_succeeded")),
            "repair_success_rate": _rate(
                sum(1 for v in repaired if v.get("repair_succeeded")), len(repaired)),
        }
    else:
        report["verification"] = {
            "injected": 0, "detected": 0, "detection_rate": None,
            "correct_samples": 0, "false_blocks": 0, "false_block_rate": None,
            "repair_attempts": 0, "repair_succeeded": 0, "repair_success_rate": None,
        }

    # 性能与费用
    successes = [r for r in records if r.get("transport_ok", True)
                 and isinstance(r.get("completion_s"), (int, float))]
    failures = [r for r in records if not r.get("transport_ok", True)
                and isinstance(r.get("completion_s"), (int, float))]
    first_vals = [r["first_content_s"] for r in successes
                  if isinstance(r.get("first_content_s"), (int, float))]
    complete_vals = [r["completion_s"] for r in successes]
    fail_vals = [r["completion_s"] for r in failures]
    known_costs = []
    metrics_unknown = 0
    for r in records:
        m = r.get("metrics")
        if isinstance(m, dict) and m.get("cost_cny") is not None:
            known_costs.append(float(m.get("cost_cny") or 0))
        else:
            metrics_unknown += 1
    total_cost = round(sum(known_costs), 4) if known_costs else None
    report["performance"] = {
        "first_content_p50_s": _pct(first_vals, 0.50),
        "first_content_p95_s": _pct(first_vals, 0.95),
        "completion_p50_s": _pct(complete_vals, 0.50),
        "completion_p95_s": _pct(complete_vals, 0.95),
        "failure_count": len(failures),
        "failure_durations_s": [round(v, 3) for v in sorted(fail_vals)],
        "metrics_unknown": metrics_unknown,
        "total_cost_cny": total_cost,
        "cost_per_correct_answer": (
            round(total_cost / correct_main, 4)
            if total_cost is not None and correct_main else None
        ),
    }

    report["questions"] = [
        {
            "id": r.get("id"),
            "category": r.get("category"),
            "observation": bool(r.get("observation")),
            "passed": bool(r.get("passed")),
            "transport_ok": bool(r.get("transport_ok", True)),
            "stages": r.get("stages", {}),
            "first_error_stage": r.get("first_error_stage"),
            "reasons": r.get("reasons", []),
            "needs_manual_review": bool(r.get("needs_manual_review")),
        }
        for r in records
    ]
    report["observations"] = [
        {"id": r.get("id"), "passed": bool(r.get("passed")),
         "reasons": r.get("reasons", [])}
        for r in observations
    ]
    report["error_distribution"] = _error_distribution(main)
    report["unparsed_manual_review"] = [
        r.get("id") for r in records if r.get("needs_manual_review")
    ]
    return report


def _error_distribution(main: list[dict]) -> dict:
    dist: dict[str, dict[str, int]] = {}
    for r in main:
        if r.get("passed"):
            continue
        cat = r.get("category") or "unknown"
        stage = r.get("first_error_stage") or "unknown"
        dist.setdefault(cat, {})
        dist[cat][stage] = dist[cat].get(stage, 0) + 1
    return dist
