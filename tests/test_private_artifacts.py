"""Private chart and export boundaries, using synthetic report data only."""
import os
from pathlib import Path

import pytest
from PIL import Image

from agents.export_agent import ExportAgent
from utils import permission_hooks, report_paths
from utils.request_context import reset_request_context, set_request_context


@pytest.fixture(autouse=True)
def report_root(monkeypatch, tmp_path):
    monkeypatch.setattr(report_paths, "get_abs_path", lambda p: str(tmp_path / p))
    monkeypatch.setattr(permission_hooks, "_allowed_write_roots", lambda: [str(tmp_path / "reports")])


def test_repeated_exports_are_distinct_and_owner_scoped():
    paths = []
    for owner in ("fixture-one", "fixture-one", "fixture-two"):
        token = set_request_context(owner)
        try:
            paths.append(Path(ExportAgent(model=object())._export_markdown("synthetic", "Sample")))
        finally:
            reset_request_context(token)
    try:
        assert len(set(paths)) == 3
        assert paths[0].parent == paths[1].parent != paths[2].parent
        assert "fixture-one" not in str(paths[0])
        assert "Sample" not in paths[0].name
    finally:
        for path in set(paths):
            path.unlink(missing_ok=True)


def test_export_uses_only_owned_generated_images(tmp_path):
    local = tmp_path / "sample.png"
    Image.new("RGB", (2, 2)).save(local)
    agent = ExportAgent(model=object())
    assert agent._resolve_chart_image(str(local)) is None


def test_html_exports_escape_labels_and_keep_formatting():
    html = ExportAgent(model=object())._md_to_html(
        '# A < B\n\n![R & S](missing)\n\n**A & B**', 'R & S'
    )
    assert "<title>R &amp; S</title>" in html
    assert "<h1>A &lt; B</h1>" in html
    assert "图表：R &amp; S" in html
    assert "<strong>A &amp; B</strong>" in html


def test_artifact_download_is_private(client, auth):
    from agents.report_agent import ReportAgent

    token = set_request_context(auth["user_id"])
    try:
        path = Path(ReportAgent(model=object())._save_report("synthetic", "Sample"))
    finally:
        reset_request_context(token)
    try:
        url = report_paths.fs_to_web_url(str(path))
        assert client.get(url).status_code == 401
        own = client.get(url, headers=auth["headers"])
        assert own.text == "synthetic"
        assert own.headers["content-disposition"].startswith("attachment")
        assert own.headers["cache-control"] == "private, no-store"
    finally:
        path.unlink(missing_ok=True)

def test_legacy_and_foreign_artifacts_fail_closed():
    original = Path(report_paths.new_artifact_path("charts", "png"))
    Image.new("RGB", (2, 2)).save(original)
    own_url = report_paths.fs_to_web_url(str(original))
    assert report_paths.owned_artifact(own_url, "default") == original
    assert report_paths.owned_artifact(own_url, "fixture-other") is None
    assert report_paths.owned_artifact("/reports/charts/legacy.png", "default") is None
    token = set_request_context("fixture-other")
    try:
        assert ExportAgent(model=object())._resolve_chart_image(own_url) is None
    finally:
        reset_request_context(token)

def test_artifacts_reject_directory_links(tmp_path):
    path = Path(report_paths.new_artifact_path("charts", "png"))
    path.parent.rmdir()
    other = tmp_path / "other"
    other.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(other), str(path.parent))
    else:
        path.parent.symlink_to(other, target_is_directory=True)
    try:
        (other / path.name).write_bytes(b"synthetic")
        url = report_paths.fs_to_web_url(str(path))
        assert report_paths.owned_artifact(url, "default") is None
        with pytest.raises(ValueError):
            report_paths.new_artifact_path("charts", "html")
    finally:
        if os.name == "nt":
            path.parent.rmdir()
        else:
            path.parent.unlink()


def test_explicit_export_owner_applies_without_chat_context():
    agent = ExportAgent(user_id="fixture-export", model=object())
    path = agent._export_html("Synthetic", "Sample")
    url = report_paths.fs_to_web_url(path)
    assert report_paths.owned_artifact(url, "fixture-export") == Path(path)
    assert report_paths.owned_artifact(url, "default") is None


def test_invalid_and_oversize_images_are_omitted(monkeypatch):
    import agents.export_agent as export

    path = Path(report_paths.new_artifact_path("charts", "png"))
    url = report_paths.fs_to_web_url(str(path))
    agent = ExportAgent(model=object())
    path.write_bytes(b"synthetic example")
    assert agent._resolve_chart_image(url) is None
    Image.new("RGB", (3, 4)).save(path)
    with monkeypatch.context() as patch:
        patch.setattr(export, "_MAX_PNG_PIXELS", 10)
        assert agent._resolve_chart_image(url) is None
    monkeypatch.setattr(export, "_MAX_PNG_BYTES", 10)
    assert agent._resolve_chart_image(url) is None


def test_chart_worker_preserves_owner_and_emits_only_its_chart(client, auth, monkeypatch):
    from agents.pipeline_context import PipelineContext
    from agents.planner_agent import PlannerAgent, RequestContext
    from utils.progress_emitter import reset_progress_emitter, set_progress_emitter
    from visualization import charts

    class Figure:
        def write_html(self, path):
            Path(path).write_text("<html>fixture</html>", encoding="utf8")

    emitted = []

    class Emitter:
        def emit(self, event_type, data):
            if event_type == "chart":
                emitted.append(data["url"])

    monkeypatch.setattr(charts, "_kaleido_available", False)
    planner = PlannerAgent.__new__(PlannerAgent)
    planner._agent_map = {"visualization": lambda *_: charts._save_chart(Figure())}
    token = set_progress_emitter(Emitter())
    try:
        status = planner._execute_step(
            {"step": 1, "agent": "visualization"}, PipelineContext(), RequestContext(user_id=auth["user_id"])
        )
    finally:
        reset_progress_emitter(token)
    assert status == "ok"
    url, = emitted
    own = client.get(url, headers=auth["headers"])
    assert own.text == "<html>fixture</html>"
    assert "sandbox allow-scripts;" in own.headers["content-security-policy"]
    assert "allow-same-origin" not in own.headers["content-security-policy"]
    assert "content-disposition" not in own.headers


def test_export_html_download_stays_attachment(client, auth):
    result = client.post("/api/report/export", headers=auth["headers"],
                         json={"title": "Sample", "markdown": "# A & B", "format": "html"})
    assert result.status_code == 200
    assert result.headers["content-disposition"] == 'attachment; filename="Sample.html"'
    assert "<h1>A &amp; B</h1>" in result.text
    artifacts = list(Path(report_paths.get_abs_path("reports")).rglob("*.html"))
    path, = artifacts
    url = report_paths.fs_to_web_url(str(path))
    assert client.get(url, headers=auth["headers"]).headers["content-disposition"].startswith("attachment")

    token = set_request_context("another-fixture")
    try:
        foreign = Path(report_paths.new_artifact_path("exports", "html"))
        foreign.write_text("another-fixture", encoding="utf8")
    finally:
        reset_request_context(token)
    denied = client.get(report_paths.fs_to_web_url(str(foreign)), headers=auth["headers"])
    assert denied.status_code == 404
    assert "another-fixture" not in denied.text
