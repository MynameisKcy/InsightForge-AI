"""跨轮确定性复用：只复用授权版本内的结构化结果（禁用进程级共享）。"""
import hashlib
import json

from memory.version_store import CALC_VERSION


def _normalize_filters(filters) -> list[dict]:
    items = []
    for f in filters or []:
        if isinstance(f, dict):
            items.append({
                "column": str(f.get("column", "")),
                "op": str(f.get("op", "=")),
                "value": f.get("value"),
            })
    items.sort(key=lambda x: (x["column"], x["op"], str(x["value"])))
    return items


def normalized_spec(spec: dict | None) -> dict:
    spec = spec or {}
    return {
        "dataset_id": spec.get("dataset_id", ""),
        "revision": spec.get("revision", ""),
        "metric": spec.get("metric", ""),
        "metric_expr": spec.get("metric_expr", ""),
        "aggregation": spec.get("aggregation", ""),
        "dimensions": sorted(spec.get("dimensions") or []),
        "filters": _normalize_filters(spec.get("filters")),
        "period": spec.get("period") or {},
        "comparison": spec.get("comparison", ""),
        "grain": spec.get("grain", ""),
        "unit": spec.get("unit", ""),
    }


def spec_fingerprint(spec: dict | None) -> str:
    canonical = json.dumps(normalized_spec(spec), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cache_key(user_id: str, session_id: str, revision: str, spec: dict | None,
              calc_version: str = CALC_VERSION) -> str:
    raw = json.dumps([user_id, session_id, revision, spec_fingerprint(spec), calc_version],
                     ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reusable_from_version(user_id: str, session_id: str, base_version: dict | None,
                          new_spec: dict, current_revision: str) -> tuple[bool, str, dict | None]:
    """校验 用户/会话/数据版本/规范化口径/计算版本 后复用结构化结果。

    返回 (可复用?, 原因, 复用载荷)。任何一项不匹配都拒绝，绝不跨用户/会话共享。
    """
    if not base_version:
        return False, "no_base_version", None
    if base_version.get("user_id") != user_id:
        return False, "user_mismatch", None
    if not session_id or base_version.get("session_id") != session_id:
        return False, "session_mismatch", None
    base_spec = base_version.get("spec") or {}
    if not current_revision or base_spec.get("revision") != current_revision:
        return False, "revision_mismatch", None
    if (base_version.get("view") or {}).get("calc_version") != CALC_VERSION:
        return False, "calc_version_mismatch", None
    if spec_fingerprint(base_spec) != spec_fingerprint(new_spec):
        return False, "spec_mismatch", None
    if not base_version.get("facts"):
        return False, "no_facts", None
    payload = {
        "facts": list(base_version.get("facts") or []),
        "checks": list(base_version.get("checks") or []),
        "summary": (base_version.get("view") or {}).get("fact_summary") or {},
        "report_markdown": (base_version.get("view") or {}).get("report_markdown") or "",
        "view": dict(base_version.get("view") or {}),
        "cache_key": cache_key(user_id, session_id, current_revision, new_spec),
    }
    return True, "ok", payload
