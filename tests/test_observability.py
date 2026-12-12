"""Observability (task 3.4): spans, structured logging, UI /health.

Spans are opt-in records with OpenTelemetry-compatible flat attributes: with
no recorder configured a live run records nothing and behaves as before;
with one, executor steps and the loop itself close a span on every exit
path — success, refusal and crash alike. The JSON log formatter carries
every `extra=` field the call site set, not a fixed allowlist.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import urllib.error
import urllib.request

import pytest

from factory import __version__
from factory.engine import init_run
from factory.errors import FactoryError
from factory.logging import JsonFormatter
from factory.observability import SpanRecorder, record_span
from factory.runtime.base import RuntimeFailure
from factory.runtime.fake import FakeExecutor
from factory.runtime.loop import run_loop
from factory.ui.server import make_server


def test_span_records_ok_with_attributes_and_ids(tmp_path):
    recorder = SpanRecorder(tmp_path / "spans.jsonl")
    with record_span(recorder, "factory.executor.execute", {"factory.stage": "s1_spec"}) as span:
        span.set_attribute("factory.exit_code", 0)
        span.set_attribute("factory.tokens_total", None)  # dropped, never invented
    (recorded,) = recorder.spans
    assert recorded.name == "factory.executor.execute"
    assert recorded.status == "ok"
    assert len(recorded.trace_id) == 32
    assert len(recorded.span_id) == 16
    assert recorded.parent_span_id is None
    assert recorded.duration_ms >= 0
    assert recorded.attributes == {"factory.stage": "s1_spec", "factory.exit_code": 0}


def test_span_records_error_when_body_raises():
    recorder = SpanRecorder()
    with pytest.raises(RuntimeFailure, match="boom"), record_span(recorder, "factory.work"):
        raise RuntimeFailure("boom")
    (recorded,) = recorder.spans
    assert recorded.status == "error"


def test_recorder_appends_jsonl(tmp_path):
    path = tmp_path / "nested" / "spans.jsonl"
    recorder = SpanRecorder(path)
    with record_span(recorder, "factory.run_loop", {"run.id": "run-01"}):
        pass
    with record_span(recorder, "factory.run_loop", {"run.id": "run-01"}):
        pass
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["name"] == "factory.run_loop"
    assert first["status"] == "ok"
    assert first["attributes"] == {"run.id": "run-01"}
    assert first["trace_id"] != json.loads(lines[1])["trace_id"]


def test_recorder_refuses_a_symlinked_path(tmp_path):
    target = tmp_path / "target.jsonl"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "spans.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(FactoryError, match="symlink"):
        SpanRecorder(link)


def test_recorder_from_env_only_when_configured(monkeypatch, tmp_path):
    monkeypatch.delenv("FACTORY_SPANS_PATH", raising=False)
    assert SpanRecorder.from_env() is None
    monkeypatch.setenv("FACTORY_SPANS_PATH", str(tmp_path / "spans.jsonl"))
    recorder = SpanRecorder.from_env()
    assert recorder is not None
    assert recorder.path == tmp_path / "spans.jsonl"


@pytest.fixture()
def run_env(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_SPANS_PATH", raising=False)
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)
    return runs


def test_loop_records_executor_and_loop_spans(run_env, tmp_path):
    path = tmp_path / "spans.jsonl"
    recorder = SpanRecorder(path)
    result = run_loop(
        "run-01", FakeExecutor(), max_steps=1, root=run_env, span_recorder=recorder
    )
    assert result.steps == 1
    by_name = {span.name: span for span in recorder.spans}
    executor_span = by_name["factory.executor.execute"]
    loop_span = by_name["factory.run_loop"]
    assert executor_span.trace_id == loop_span.trace_id
    assert executor_span.parent_span_id == loop_span.span_id
    assert executor_span.attributes["run.id"] == "run-01"
    assert executor_span.attributes["factory.stage"] == "s00_intake"
    assert executor_span.attributes["factory.role"] == "01-smart-interviewer"
    assert executor_span.attributes["factory.exit_code"] == 0
    assert "factory.tokens_total" not in executor_span.attributes  # fake reports null
    assert loop_span.attributes["factory.mode"] == "nano"
    assert loop_span.attributes["factory.steps"] == 1
    assert len(path.read_text(encoding="utf-8").splitlines()) == len(recorder.spans)


class _BoomExecutor:
    name = "boom"

    def execute(self, order, context):  # noqa: ARG002
        raise RuntimeFailure("executor exploded")


def test_loop_spans_close_as_error_on_executor_crash(run_env):
    recorder = SpanRecorder()
    result = run_loop(
        "run-01", _BoomExecutor(), max_steps=5, root=run_env, span_recorder=recorder
    )
    assert result.status == "executor_failed"
    by_name = {span.name: span for span in recorder.spans}
    assert by_name["factory.executor.execute"].status == "error"
    assert by_name["factory.run_loop"].status == "error"


def test_loop_without_recorder_records_nothing(run_env, tmp_path):
    result = run_loop("run-01", FakeExecutor(), max_steps=1, root=run_env)
    assert result.steps == 1
    runtime_dir = run_env / "run-01" / "runtime"
    assert not (runtime_dir / "spans.jsonl").exists()


def test_json_formatter_carries_every_extra_field():
    record = logging.LogRecord(
        name="factory.runtime.loop",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="step executed for %s",
        args=("run-01",),
        exc_info=None,
    )
    record.run_id = "run-01"
    record.stage = "s1_spec"
    record.mode = "nano"
    record.step = 3
    record.custom_marker = "kept"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["msg"] == "step executed for run-01"
    assert payload["logger"] == "factory.runtime.loop"
    assert payload["run_id"] == "run-01"
    assert payload["stage"] == "s1_spec"
    assert payload["mode"] == "nano"
    assert payload["step"] == 3
    assert payload["custom_marker"] == "kept"
    assert "pathname" not in payload
    assert payload["ts"].endswith("Z") and "%f" not in payload["ts"]


def test_json_formatter_includes_exception():
    try:
        raise RuntimeFailure("kaput")
    except RuntimeFailure:
        record = logging.LogRecord(
            name="factory.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    payload = json.loads(JsonFormatter().format(record))
    assert "kaput" in payload["exc"]


def _serve(tmp_path):
    httpd = make_server(runs_dir=tmp_path / "no-such-runs-root", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _request(url, method="GET"):
    request = urllib.request.Request(url, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_health_answers_without_any_runs(tmp_path):
    httpd, base = _serve(tmp_path)
    try:
        status, body = _request(base + "/health")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200
    assert json.loads(body) == {"status": "ok", "version": __version__}


def test_health_is_read_only(tmp_path):
    httpd, base = _serve(tmp_path)
    try:
        status, _body = _request(base + "/health", method="POST")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 405
