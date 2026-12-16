"""Owner-scoped chart, report and export files under the authenticated /reports route."""
import hashlib
import os
import re
from pathlib import Path
from uuid import uuid4

from utils.path_tool import get_abs_path
from utils.request_context import get_user_id

REPORTS_DIR = "reports"
CHARTS_SUBDIR = "charts"
CHARTS_DIR = f"{REPORTS_DIR}/{CHARTS_SUBDIR}"
WEB_REPORTS_PREFIX = "/reports"
WEB_CHARTS_PREFIX = f"{WEB_REPORTS_PREFIX}/{CHARTS_SUBDIR}"
_ARTIFACT_TYPES = {
    "charts": {"html", "png"},
    "reports": {"md"},
    "exports": {"html", "md", "docx", "pdf"},
}


def _owner_dir(kind: str, user_id: str) -> Path:
    # Hashing preserves a stable namespace without putting user names in URLs.
    owner = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return Path(get_abs_path(REPORTS_DIR)) / kind / owner


def is_chart_artifact(path) -> bool:
    """路径是否位于 charts 产物子树（仅对 owned_artifact 返回的可信路径有意义）。"""
    return path.parent.parent.name == CHARTS_SUBDIR


def new_artifact_path(kind: str, extension: str, user_id: str | None = None) -> str:
    if extension not in _ARTIFACT_TYPES.get(kind, ()):
        raise ValueError("Unsupported artifact type")
    directory = _owner_dir(kind, user_id or get_user_id())
    if directory.resolve() != directory:
        raise ValueError("Invalid artifact directory")
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory / f"{uuid4().hex}.{extension}")


def owned_artifact(url: str, user_id: str) -> Path | None:
    """Only a server-issued URL in the authenticated user's directory may resolve."""
    parts = url.split("/")
    if len(parts) != 5 or parts[:2] != ["", "reports"]:
        return None
    kind, owner, name = parts[2:]
    match = re.fullmatch(r"[0-9a-f]{32}\.([a-z0-9]+)", name)
    if not match or match[1] not in _ARTIFACT_TYPES.get(kind, ()):
        return None
    directory = _owner_dir(kind, user_id)
    if owner != directory.name:
        return None
    path = directory / name
    try:
        if path.resolve(strict=True) == path and path.is_file():
            return path
    except (OSError, RuntimeError):
        pass
    return None


def fs_to_web_url(path: str) -> str:
    """Convert a report path for serialization. Access is checked at delivery."""
    normalized = (path or "").replace("\\", "/")
    idx = normalized.find(WEB_REPORTS_PREFIX + "/")
    return normalized[idx:] if idx >= 0 else normalized


def chart_web_url(path: str | None) -> str | None:
    if path and isinstance(path, str):
        url = fs_to_web_url(path)
        if url.startswith(WEB_CHARTS_PREFIX + "/"):
            return url
    return None


def png_sibling_path(html_path: str) -> str:
    return os.path.splitext(html_path)[0] + ".png" if html_path else ""
