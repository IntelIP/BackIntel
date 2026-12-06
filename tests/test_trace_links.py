import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from zipfile import ZipFile, is_zipfile

import langsmith
import pytest

from backintel import analysis, artifacts, tracing
from backintel.presentation import review
from tests.test_analysis_completion import CompletionTestModel

URL = "https://trace.example.test/analysis"


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    run = SimpleNamespace(session_name="offline", get_url=Mock(return_value=URL), end=Mock())

    @contextmanager
    def local_trace(name, **kwargs):
        run.name, run.args, run.id = name, kwargs, kwargs["run_id"]
        yield run

    monkeypatch.setattr(langsmith, "trace", local_trace)
    monkeypatch.setattr(langsmith.utils, "tracing_is_enabled", lambda: True)
    return run


@pytest.fixture
def fake_analysis(monkeypatch, tmp_path):
    spec = json.loads((Path(__file__).parents[1] / "examples/analysis-report.json").read_text())
    spec["charts"] = []  # Render the table-only fixture without the VM's charting packages.
    sandbox = MagicMock(env={})
    sandbox.__enter__.return_value = sandbox
    sandbox.resource_usage.return_value = {}
    sandbox.write_file.return_value.exit_code = sandbox.run_python.return_value.exit_code = 0
    sandbox.export_artifacts.side_effect = lambda dest: artifacts.render_report(spec, dest / "report")
    monkeypatch.setattr(analysis, "AnalysisSandbox", lambda **kwargs: sandbox)
    monkeypatch.setattr(artifacts, "verify_bundle", lambda path: {"verified": True})

    def execute(*, cancel=False):
        async def stream(*args, **kwargs):
            if cancel:
                raise asyncio.CancelledError
            yield {"structured_response": {"status": "completed", "summary": "Synthetic example."}}

        def build(model, store, sandbox, identity, rendered, **kwargs):
            rendered.update(spec=spec, spec_sha256="test", reproduction={})
            return SimpleNamespace(astream=stream)

        monkeypatch.setattr(analysis, "build_analysis_agent", build)
        output = tmp_path / "output"
        asyncio.run(
            analysis.run_analysis(
                analysis.AnalysisBrief(objective="Describe the assigned data."),
                model=CompletionTestModel(responses=[]),
                model_id="scripted",
                store=MagicMock(id="assigned"),
                output=output,
                scripted=True,
            )
        )
        return json.loads((output / "run.json").read_text())

    return execute


@pytest.mark.parametrize("enabled", [False, "local"])
def test_disabled_tracing_skips_lookup(root, monkeypatch, enabled):
    monkeypatch.setattr(langsmith.utils, "tracing_is_enabled", lambda: enabled)
    root.id = langsmith.uuid7()
    link = asyncio.run(tracing.trace_link_async(root))
    assert link == {"trace_id": str(root.id), "project": "offline", "url": None, "status": "tracing_disabled"}
    root.get_url.assert_not_called()


def test_analysis_links_root_and_keeps_business_files_trace_free(root, fake_analysis, tmp_path):
    record = fake_analysis()
    trace_id = str(root.args["run_id"])
    assert root.name == "backintel-analysis" and root.args["run_type"] == "chain"
    assert root.args["inputs"] == {"brief": record["brief"]}
    assert root.args["metadata"] == {
        "backintel_run_id": record["run_id"],
        "model": "scripted",
        "scripted": True,
        "billing_mode": "api",
    }
    assert record["trace"] == {"trace_id": trace_id, "project": "offline", "url": URL, "status": "linked"}
    assert record["status"] == "completed", record.get("error")
    root.end.assert_called_once_with(outputs={"status": "completed", "backintel_run_id": record["run_id"]})
    for folder in ["artifacts", "dashboard"]:
        files = [path for path in (tmp_path / "output" / folder).rglob("*") if path.is_file()]
        assert files
        for path in files:
            contents = [path.read_bytes()]
            if is_zipfile(path):
                with ZipFile(path) as archive:
                    contents.extend(archive.read(name) for name in archive.namelist())
            assert all(trace_id.encode() not in data and URL.encode() not in data for data in contents), path


def test_lookup_error_preserves_completion_and_hides_private_text(root, fake_analysis, tmp_path):
    root.get_url.side_effect = RuntimeError("private service error")
    record = fake_analysis()
    assert record["status"] == "completed", record.get("error")
    assert record["trace"] == {
        "trace_id": str(root.id),
        "project": "offline",
        "url": None,
        "status": "url_unavailable",
        "error_type": "RuntimeError",
    }
    assert "private service error" not in (tmp_path / "output/run.json").read_text()


def test_cancelled_analysis_records_id_without_lookup(root, fake_analysis, tmp_path):
    with pytest.raises(asyncio.CancelledError):
        fake_analysis(cancel=True)
    record = json.loads((tmp_path / "output/run.json").read_text())
    assert record["status"] == "cancelled"
    assert record["trace"] == {
        "trace_id": str(root.id),
        "project": "offline",
        "url": None,
        "status": "url_unavailable",
        "error_type": "cancelled",
    }
    root.get_url.assert_not_called()


def test_link_lookup_timeout_returns_unavailable(root, monkeypatch):
    root.id = langsmith.uuid7()
    timeout = asyncio.timeout

    def immediate_timeout(seconds):
        assert seconds == 10
        return timeout(0)

    async def slow_lookup(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "timeout", immediate_timeout)
    monkeypatch.setattr(asyncio, "to_thread", slow_lookup)
    result = asyncio.run(tracing.trace_link_async(root))
    assert result["status"] == "url_unavailable" and result["error_type"] == "TimeoutError"


def test_standalone_dashboard_review_returns_root_link(root, monkeypatch, tmp_path):
    @asynccontextmanager
    async def local_trace(name, **kwargs):
        assert name == "backintel-dashboard-review"
        root.id = kwargs["run_id"]
        yield root

    async def assessed(*args, **kwargs):
        return {"status": "passed"}

    monkeypatch.setattr(review, "trace", local_trace)
    monkeypatch.setattr(review, "review_dashboard_async", assessed)
    result = review.review_dashboard(tmp_path / "dashboard", tmp_path / "review")
    assert result["trace"] == {
        "trace_id": str(root.id),
        "project": "offline",
        "url": URL,
        "status": "linked",
    }
    root.end.assert_called_once_with(outputs={"status": "passed"})
