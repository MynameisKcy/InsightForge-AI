"""真实模型质量评测（手动门控，默认排除；需运行中的服务与模型 Key）。

运行：
    python -m pytest tests/analysis_eval/test_live_accuracy.py -m analysis_eval -v -s
    ANALYSIS_EVAL_MAX_CASES=5 python -m pytest ... （冒烟）
环境变量：
    ANALYSIS_EVAL_BASE_URL（默认 http://localhost:8502）
    ANALYSIS_EVAL_MAX_CASES（默认 0=全量 48 题）
    ANALYSIS_EVAL_MAX_COST_CNY（默认 5.0，费用上限）
    DASHSCOPE_API_KEY（缺失时 skip）
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

pytestmark = pytest.mark.analysis_eval


def test_live_accuracy_report():
    if not os.getenv("DASHSCOPE_API_KEY"):
        pytest.skip("需要 DASHSCOPE_API_KEY（真实模型评测）")
    from scripts.quality_eval import run_live_eval
    base_url = os.getenv("ANALYSIS_EVAL_BASE_URL", "http://localhost:8502")
    report = run_live_eval(
        base_url,
        max_cases=int(os.getenv("ANALYSIS_EVAL_MAX_CASES", "0")),
        max_cost_cny=float(os.getenv("ANALYSIS_EVAL_MAX_COST_CNY", "5.0")),
    )
    assert report["mode"] == "live"
    assert report["samples"] > 0
    # 首轮只产出基线不设硬阈值；稳定后再加阈值断言
    print(report["denominators"])
    print(report["error_distribution"])
