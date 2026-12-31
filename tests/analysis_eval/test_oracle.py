"""oracle 自检：标准答案由冻结 fixture 独立计算，防止题库/fixture 漂移。"""
from tests.analysis_eval.cases import CASE_BY_ID, CASES, DATASETS, dataset_path
from tests.analysis_eval.oracle import compute
from tests.analysis_eval.replay import freeze_expected, load_frozen


def test_case_bank_has_48_unique_cases():
    assert len(CASES) == 48
    assert len(CASE_BY_ID) == 48
    cats = {}
    for c in CASES:
        cats[c["category"]] = cats.get(c["category"], 0) + 1
    assert cats["basic"] == 5
    assert cats["aggregation"] == 6
    assert cats["time"] == 6
    assert cats["group_compare"] == 6
    assert cats["anomaly"] == 4
    assert cats["unanswerable"] == 5
    assert cats["non_sales"] == 10
    assert cats["multi_turn"] == 4


def test_fixtures_exist_and_frozen():
    for ds in DATASETS:
        assert dataset_path(ds).is_file()
    assert dataset_path("sales").read_text(encoding="utf-8").count("\n") >= 100


def test_oracle_matches_frozen_expected():
    frozen = load_frozen()
    assert frozen["case_count"] == 48
    for name, expected in frozen["oracles"].items():
        assert compute(name) == expected, f"oracle {name} drifted from frozen snapshot"


def test_every_oracle_case_is_resolvable():
    for case in CASES:
        name = case.get("expected", {}).get("oracle")
        if name:
            payload = compute(name)
            assert payload["kind"] in ("scalar", "table")
            if payload["kind"] == "scalar":
                assert payload.get("value") is not None
            else:
                assert payload.get("columns")


def test_refreeze_is_idempotent():
    before = load_frozen()
    after = freeze_expected()
    assert before == after
