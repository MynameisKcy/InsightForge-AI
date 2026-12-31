"""分析版本存储（不可变快照 + 本地单实例保留策略）。

- 存储：data/versions/<owner>/<version_id>.json（owner 隔离，tmp + os.replace 原子写）；
- 读取/删除：owner 联合校验，越权与不存在统一按不存在处理；
- 保留：每会话最近 20 版、最长 30 天；删除会话同步清理；
- 数据源删除：invalidate_dataset 清除关联依据（source_ref）并标记 basis_available=False，
  历史界面显示依据不可用；
- 兼容旧记录：缺少新字段（spec/facts/checks/view 等）仍可读取。
"""

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from utils.logger_handler import logger
from utils.path_tool import get_abs_path

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_versions_root: str | None = None  # 测试接缝

MAX_VERSIONS_PER_SESSION = 20
MAX_AGE_DAYS = 30
CALC_VERSION = "facts-v1"  # 计算版本：变更计算逻辑时递增，使旧版本结构化结果不再被复用

# 会话级并发控制：会话删除、版本发布、变更缓存读写共用同一把可重入锁
_session_locks: dict[tuple[str, str], threading.RLock] = {}
_session_locks_guard = threading.Lock()


@contextmanager
def session_lock(owner: str, session_id: str):
    key = (owner or "", session_id or "")
    with _session_locks_guard:
        lock = _session_locks.setdefault(key, threading.RLock())
    with lock:
        yield


def set_versions_root(path: str | None) -> None:
    global _versions_root
    _versions_root = path


def versions_root() -> str:
    if _versions_root is not None:
        return _versions_root
    root = get_abs_path("data/versions")
    os.makedirs(root, exist_ok=True)
    return root


def new_version_id() -> str:
    stamp = time.strftime("%Y%m%d%H%M%S")
    micro = int(time.time() * 1_000_000) % 1_000_000
    return f"ver_{stamp}_{micro:06d}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _owner_dir(owner: str) -> str:
    if not _SAFE_NAME_RE.match(owner or ""):
        raise ValueError(f"非法 owner: {owner!r}")
    return os.path.join(versions_root(), owner)


def _version_path(owner: str, version_id: str) -> str:
    if not _SAFE_NAME_RE.match(version_id or ""):
        raise ValueError(f"非法 version_id: {version_id!r}")
    path = os.path.join(_owner_dir(owner), f"{version_id}.json")
    real_root = os.path.realpath(versions_root())
    if not os.path.realpath(path).startswith(real_root + os.sep):
        raise ValueError(f"版本路径越界: {path!r}")
    return path


def _write(version: dict) -> None:
    owner = version.get("user_id") or ""
    path = _version_path(owner, version["id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if _versions_root is None:
        try:
            from utils.permission_hooks import POINT_FILE_WRITE, trigger_hooks

            reason = trigger_hooks(POINT_FILE_WRITE, path=path, purpose="version")
            if reason:
                raise ValueError(reason)
        except ImportError:
            pass
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(version, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_file(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"version_store read failed: {e}")
        return None


def create_version(
    *,
    owner: str,
    session_id: str = "",
    task_id: str = "",
    spec: dict | None = None,
    facts: list[dict] | None = None,
    checks: list[dict] | None = None,
    view: dict | None = None,
    parent_id: str = "",
    created_at: str | None = None,
) -> dict:
    """保存一个不可变分析版本，并按保留策略清理会话历史版本。"""
    ver_id = new_version_id()
    # 同微秒碰撞保护
    while os.path.exists(_version_path(owner, ver_id)):
        time.sleep(0.001)
        ver_id = new_version_id()
    view_data = dict(view or {})
    view_data.setdefault("calc_version", CALC_VERSION)
    version = {
        "id": ver_id,
        "parent_id": parent_id or "",
        "session_id": session_id or "",
        "task_id": task_id or "",
        "spec": spec or {},
        "facts": facts or [],
        "checks": checks or [],
        "view": view_data,
        "created_at": created_at or _now_iso(),
        "user_id": owner,
        "basis_available": True,
    }
    _write(version)
    prune_session_versions(owner, session_id)
    return version


def get_version(owner: str, version_id: str) -> dict | None:
    try:
        path = _version_path(owner, version_id)
    except ValueError:
        return None
    if not os.path.isfile(path):
        return None
    data = _read_file(path)
    if not data:
        return None
    if data.get("user_id") != owner:
        return None
    # 兼容旧记录：补齐缺省字段，不因缺字段崩溃
    data.setdefault("parent_id", "")
    data.setdefault("session_id", "")
    data.setdefault("task_id", "")
    data.setdefault("spec", {})
    data.setdefault("facts", [])
    data.setdefault("checks", [])
    data.setdefault("view", {})
    data.setdefault("created_at", "")
    data.setdefault("basis_available", True)
    for fact in data.get("facts") or []:
        if isinstance(fact, dict):
            fact.setdefault("source_ref", {})
            fact.setdefault("input_ids", [])
            fact.setdefault("unit", "")
    return data


def list_versions(owner: str, session_id: str | None = None) -> list[dict]:
    try:
        directory = _owner_dir(owner)
    except ValueError:
        return []
    if not os.path.isdir(directory):
        return []
    out = []
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        data = _read_file(os.path.join(directory, name))
        if not data or data.get("user_id") != owner:
            continue
        if session_id is not None and data.get("session_id") != session_id:
            continue
        data.setdefault("basis_available", True)
        out.append(data)
    out.sort(key=lambda v: (v.get("created_at", ""), v.get("id", "")), reverse=True)
    return out


def prune_session_versions(
    owner: str,
    session_id: str,
    *,
    keep: int = MAX_VERSIONS_PER_SESSION,
    max_age_days: int = MAX_AGE_DAYS,
) -> int:
    """每会话保留最近 keep 版、最长 max_age_days 天；返回清理数量。"""
    if not session_id:
        return 0
    versions = list_versions(owner, session_id)  # 新→旧
    removed = 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    for idx, v in enumerate(versions):
        stale_by_count = idx >= keep
        stale_by_age = False
        try:
            created = datetime.fromisoformat(v.get("created_at", ""))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            stale_by_age = created < cutoff
        except Exception:
            stale_by_age = False
        if stale_by_count or stale_by_age:
            try:
                os.remove(_version_path(owner, v["id"]))
                removed += 1
            except OSError:
                pass
    return removed


def _delete_session_versions_unlocked(owner: str, session_id: str) -> int:
    versions = list_versions(owner, session_id)
    removed = 0
    for v in versions:
        try:
            os.remove(_version_path(owner, v["id"]))
            removed += 1
        except OSError:
            pass
    return removed


def delete_session_versions(owner: str, session_id: str) -> int:
    """删除会话时同步清理其分析版本与幂等响应缓存（与发布共用会话锁）。"""
    with session_lock(owner, session_id):
        versions = _delete_session_versions_unlocked(owner, session_id)
        _delete_session_requests_unlocked(owner, session_id)
        return versions


def delete_session_data(owner: str, session_id: str) -> tuple[int, int]:
    """统一并发控制：原子清理会话的分析版本与幂等响应缓存。"""
    with session_lock(owner, session_id):
        versions = _delete_session_versions_unlocked(owner, session_id)
        requests = _delete_session_requests_unlocked(owner, session_id)
        return versions, requests


def invalidate_dataset(owner: str, dataset_id: str = "", table: str = "") -> int:
    """数据源删除后清除关联依据与缓存（保留版本记录，标记依据不可用）。"""
    targets = {t for t in (dataset_id, table) if t}
    if not targets:
        return 0
    changed = 0
    affected_ids: set[str] = set()
    for v in list_versions(owner):
        spec = v.get("spec") or {}
        refs = [f.get("source_ref") or {} for f in v.get("facts") or [] if isinstance(f, dict)]
        hit = (
            spec.get("dataset_id") in targets
            or spec.get("table") in targets
            or any(r.get("dataset_id") in targets or r.get("table") in targets for r in refs)
        )
        if not hit:
            continue
        v["basis_available"] = False
        for fact in v.get("facts") or []:
            if isinstance(fact, dict):
                # 清除关联依据细节（列/筛选/查询摘要），只留事实本身供历史展示
                fact["source_ref"] = {"basis_available": False}
        v.pop("_basis_cache", None)
        try:
            _write(v)
            changed += 1
            affected_ids.add(v.get("id"))
            if v.get("parent_id"):
                affected_ids.add(v["parent_id"])
        except Exception as e:
            logger.warning(f"invalidate_dataset write failed ({v.get('id')}): {e}")
    if affected_ids:
        purge_change_requests_for_versions(owner, affected_ids)
    return changed


def current_version(owner: str, session_id: str) -> dict | None:
    """会话当前版本 = 最新创建的版本（失败/取消/迟到结果不推进）。"""
    versions = list_versions(owner, session_id)
    return versions[0] if versions else None


def _change_requests_dir(owner: str) -> str:
    return os.path.join(_owner_dir(owner), "_requests")


def _change_request_path(
    owner: str,
    request_id: str,
    *,
    session_id: str = "",
    base_version_id: str = "",
    request_fingerprint: str = "",
) -> str:
    import hashlib

    raw = json.dumps(
        [request_id, session_id, base_version_id, request_fingerprint],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    directory = _change_requests_dir(owner)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"{digest}.json")


def get_change_request(
    owner: str,
    request_id: str,
    *,
    session_id: str = "",
    base_version_id: str = "",
    request_fingerprint: str = "",
) -> dict | None:
    """重复 request_id 幂等：按用户/会话/基线版本/请求内容绑定校验后返回已有结果。"""
    if not request_id:
        return None
    with session_lock(owner, session_id):
        try:
            path = _change_request_path(
                owner,
                request_id,
                session_id=session_id,
                base_version_id=base_version_id,
                request_fingerprint=request_fingerprint,
            )
        except ValueError:
            return None
        if not os.path.isfile(path):
            return None
        data = _read_file(path)
        if not data or data.get("request_id") != request_id:
            return None
        if (
            data.get("session_id") != session_id
            or data.get("base_version_id") != base_version_id
            or data.get("request_fingerprint") != request_fingerprint
        ):
            return None
        return data.get("response")


def save_change_request(
    owner: str,
    request_id: str,
    response: dict,
    *,
    session_id: str = "",
    base_version_id: str = "",
    request_fingerprint: str = "",
) -> None:
    if not request_id:
        return
    with session_lock(owner, session_id):
        path = _change_request_path(
            owner,
            request_id,
            session_id=session_id,
            base_version_id=base_version_id,
            request_fingerprint=request_fingerprint,
        )
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "request_id": request_id,
                    "session_id": session_id,
                    "base_version_id": base_version_id,
                    "request_fingerprint": request_fingerprint,
                    "response": response,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(tmp, path)


def _iter_change_request_entries(owner: str):
    try:
        directory = _change_requests_dir(owner)
    except ValueError:
        return
    if not os.path.isdir(directory):
        return
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        data = _read_file(path)
        if isinstance(data, dict):
            yield path, data


def _delete_session_requests_unlocked(owner: str, session_id: str) -> int:
    removed = 0
    for path, data in list(_iter_change_request_entries(owner)):
        response = data.get("response") if isinstance(data.get("response"), dict) else {}
        if data.get("session_id") == session_id or response.get("session_id") == session_id:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed


def delete_session_change_requests(owner: str, session_id: str) -> int:
    """删除会话时清理其幂等响应缓存。"""
    with session_lock(owner, session_id):
        return _delete_session_requests_unlocked(owner, session_id)


def purge_change_requests_for_versions(owner: str, version_ids: set[str]) -> int:
    """数据源失效时清理引用受影响版本的幂等响应缓存。"""
    if not version_ids:
        return 0
    removed = 0
    for path, data in list(_iter_change_request_entries(owner)):
        response = data.get("response") if isinstance(data.get("response"), dict) else {}
        export = response.get("export") if isinstance(response.get("export"), dict) else {}
        referenced = {
            str(v)
            for v in (
                response.get("version_id"),
                response.get("parent_id"),
                export.get("version_id"),
                data.get("base_version_id"),
            )
            if v
        }
        if referenced & version_ids:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed


def record_version_from_result(
    owner: str, session_id: str, result: dict, *, parent_id: str = ""
) -> dict:
    """从 PlannerAgent.run 结果创建版本（失败/无核验事实时按规则裁剪）。"""
    published = bool(result.get("fact_published"))
    facts = list(result.get("facts") or []) if published else []
    spec = result.get("analysis_spec") or {}
    checks = list(result.get("checks") or [])
    report = result.get("report") or {}
    view = {
        "title": result.get("title", ""),
        "verified": bool((result.get("fact_summary") or {}).get("verified")),
        "report_fallback": bool(report.get("report_fallback", False)),
        "report_markdown": report.get("markdown", ""),
        "fact_summary": result.get("fact_summary") or {},
    }
    return create_version(
        owner=owner,
        session_id=session_id,
        task_id=result.get("task_id") or "",
        spec=spec,
        facts=facts,
        checks=checks,
        view=view,
        parent_id=parent_id,
    )
