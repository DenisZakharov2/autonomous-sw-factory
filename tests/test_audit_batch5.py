"""Regression tests for Batch 5 (Eval, UI, CLI & CI) of the audit roadmap."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import factory.eval as eval_module
from factory.engine import init_run
from factory.errors import ConfigError, FactoryError
from factory.eval import (
    _artifact_errors,
    _case_run_id,
    _parse_test_count,
    _run_checks,
    _seed_errors,
    write_baseline,
)
from factory.paths import validate_run_id
from factory.runtime.fake import FakeExecutor
from factory.ui import data, export
from factory.ui.server import make_server

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "factory" / "ui" / "static" / "app.js"
HTML = ROOT / "factory" / "ui" / "static" / "index.html"


@pytest.fixture()
def served(tmp_path):
    init_run("run-01", "nano", root=tmp_path)
    data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path, httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        data.clear_cache()


def get(base, path, headers=None):
    request = urllib.request.Request(base + path, headers=headers or {})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


# -- OPS-01: CSP blocks inline styles ---------------------------------------
def test_csp_keeps_style_self_and_static_files_have_no_inline_styles(served):
    base, _root, _httpd = served
    _status, headers, body = get(base, "/")
    csp = headers["Content-Security-Policy"]
    assert "style-src 'self'" in csp
    assert "unsafe-inline" not in csp
    html = HTML.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    assert 'style="' not in html
    assert 'style="' not in js
    assert "style='" not in html
    assert "applyDataStyles" in js
    # The dynamic bars still exist, just sized through CSSOM after insertion.
    assert "data-pct=" in js
    assert "function applyDataStyles" in js


# -- OPS-02: app.js functional fixes ---------------------------------------
def test_app_js_fixes_veto_filter_tabs_chain_and_stage_drawer():
    js = JS.read_text(encoding="utf-8")
    assert '$("btn-chain")' not in js
    assert '$("#btn-chain")' in js
    assert 'rawVerdict === "VETO"' in js
    assert 'url.searchParams.set("event_type", "VETO")' in js
    assert 'const VERDICTS = ["DRAFT", "INIT_OK", "PASS", "FAIL"' in js
    assert "stage.tasks" not in js
    assert "payload.tasks.filter((t) => t.stage === stageId)" in js
    assert 'const drawer = $("#drawer")' in js
    # Time-series polls all metrics; tabs come from the fixed metric list.
    assert 'tsParams.get("ts") ? [tsParams.get("ts")]' not in js
    assert "TS_METRICS.join" in js
    assert "TS_METRICS.map" in js


# -- OPS-03: binary SSE reader + stream shutdown ----------------------------
def test_read_events_from_uses_real_byte_offsets_for_cyrillic(tmp_path):
    journal = tmp_path / "blackbox.jsonl"
    journal.write_text(
        json.dumps({"seq": 1, "why": "кириллица"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    events, offset = data.read_events_from(journal, 0)
    assert [event["seq"] for event in events] == [1]
    assert offset == journal.stat().st_size
    events_again, offset_again = data.read_events_from(journal, offset)
    assert events_again == []
    assert offset_again == offset


def test_sse_stream_exits_when_the_server_stops(served):
    base, _root, httpd = served
    request = urllib.request.Request(base + "/api/runs/run-01/events/stream?from_seq=0")  # noqa: S310
    response = urllib.request.urlopen(request, timeout=10)  # noqa: S310
    try:
        assert response.readline().startswith(b"id:")
        httpd.shutdown()
        assert httpd.stopping.is_set()
        # The handler sees the stop flag, exits and closes the connection.
        rest = response.read()
        assert isinstance(rest, bytes)
    finally:
        response.close()


# -- OPS-04: eval checks run sandboxed; scope opens after init --------------
def test_eval_run_checks_uses_the_sandbox(tmp_path, monkeypatch):
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls = {}

    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))

    def fake_run(argv, _run_dir, _timeout):
        calls["argv"] = argv
        return 0, "1 passed in 0.01s", None

    monkeypatch.setattr("factory.host_verify.run_command", fake_run)
    result = _run_checks(run_dir, checks)
    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert calls["argv"][:3] == [sys.executable, "-m", "pytest"]


@pytest.mark.skipif(sys.platform != "linux", reason="fail-closed is Linux-specific")
def test_eval_run_checks_fails_closed_without_a_sandbox(tmp_path, monkeypatch):
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (False, "no bwrap"))
    monkeypatch.setattr("factory.runtime.sandbox.sandbox_available", lambda: False)
    result = _run_checks(run_dir, checks)
    assert result["ran"] is True
    assert result["ok"] is False
    assert "sandbox" in result["error"]


def test_eval_run_case_opens_executor_scope_after_preparing_the_run(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    case_dir = tmp_path / "cases" / "standard-mini"
    shutil.copytree(ROOT / "eval" / "cases" / "standard-mini", case_dir)
    seen = {}

    @contextlib.contextmanager
    def fake_scope(_user, _run_id, run_dir, _env):
        seen["state"] = (run_dir / "state.json").is_file()
        seen["constraints"] = (run_dir / "constraints.md").is_file()
        yield

    def fake_drive(*_args, **_kwargs):
        return {"status": "complete", "code": 0, "message": "stopped by test", "loop_steps": 0}

    monkeypatch.setattr(eval_module, "executor_user_scope", fake_scope)
    monkeypatch.setattr(eval_module, "_drive_run", fake_drive)
    bundle = eval_module.load_case(case_dir)
    eval_module.run_case(
        bundle, FakeExecutor(), tmp_path / "runs", "scope", executor_user="factory-executor"
    )
    assert seen == {"state": True, "constraints": True}


# -- OPS-06: quarantine-approve token + verify checkpoint statuses ----------
def test_approval_token_mints_quarantine_approve_for_a_skill(tmp_path, monkeypatch, capsys):
    from factory.cli import main
    from factory.engine.gates import _verify_approval_token

    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "k" * 32)
    code = main(
        [
            "approval-token",
            "--run-id", "run-01",
            "--approver", "human:reviewer",
            "--action", "quarantine-approve",
            "--skill", "skill-a",
        ]
    )
    assert code == 0
    token = capsys.readouterr().out.strip()
    assert _verify_approval_token(
        "run-01", "skill-a", "human:reviewer", token, "quarantine-approve"
    )
    with pytest.raises(FactoryError):
        _verify_approval_token(
            "run-01", "other-skill", "human:reviewer", token, "quarantine-approve"
        )
    # --skill is required for quarantine-approve.
    code = main(
        [
            "approval-token",
            "--run-id", "run-01",
            "--approver", "human:reviewer",
            "--action", "quarantine-approve",
        ]
    )
    assert code != 0
    assert "--skill is required" in capsys.readouterr().err


@pytest.mark.parametrize(
    "status",
    [
        {"status": "missing_store", "checkpoints": 0, "store": "/data/checkpoints"},
        {"status": "foreign", "checkpoints": 1, "run_id": "other-run", "store": "/data/checkpoints"},
    ],
)
def test_verify_formats_checkpoint_statuses_without_keyerror(
    tmp_path, monkeypatch, capsys, status
):
    from factory.cli.commands import verify as verify_module

    monkeypatch.setattr(verify_module, "safe_run_dir", lambda *a, **k: tmp_path)  # noqa: ARG005
    monkeypatch.setattr(verify_module, "verify_run", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(verify_module, "verify_checkpoint", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(verify_module, "checkpoint_state", lambda *a, **k: status)  # noqa: ARG005
    monkeypatch.setattr(verify_module, "rerecord_summary", lambda *a, **k: [])  # noqa: ARG005
    args = argparse.Namespace(
        run_id="run-01", stage=None, require_gate=False, key_file=None,
        store=None, json=False, runs_root=None,
    )
    assert verify_module.cmd_verify(args) == 0
    out = capsys.readouterr().out
    assert status["status"] in out


# -- OPS-07 / OPS-14: UI data fixes -----------------------------------------
def test_portfolio_cache_key_includes_the_runs_root(tmp_path):
    data.clear_cache()
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    init_run("run-a", "nano", root=root_a)
    init_run("run-b", "nano", root=root_b)
    data.portfolio_summary(root_a)
    data.portfolio_summary(root_b)
    keys = set(data._cache)
    assert f"portfolio:{root_a.resolve()}" in keys
    assert f"portfolio:{root_b.resolve()}" in keys


def test_run_payload_honours_limit_above_the_default_tail(tmp_path):
    root = tmp_path / "runs"
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    with (run_dir / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
        for seq in range(2, 62):
            handle.write(json.dumps({"seq": seq, "event_type": "APPENDED"}) + "\n")
    data.clear_cache()
    payload = data.run_payload("run-01", root, limit=200)
    assert len(payload["journal"]["events"]) == 61


def test_compare_runs_orders_stages_by_pipeline_order(tmp_path):
    root = tmp_path / "runs"
    init_run("run-01", "nano", root=root)
    init_run("run-02", "nano", root=root)
    data.clear_cache()
    result = data.compare_runs("run-01", "run-02", root=root)
    expected = [
        stage["id"]
        for stage in sorted(data._pipeline()["stages"], key=lambda item: item["order"])
    ]
    assert [row["stage_id"] for row in result["stages"]] == expected


def test_timeseries_keeps_none_and_does_not_fold_init_into_s_in(tmp_path):
    root = tmp_path / "runs"
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        json.dumps({"stage": "s1_spec", "tokens_total": 10, "seconds": 1.5}) + "\n",
        encoding="utf-8",
    )
    events = [
        {"seq": 1, "event_type": "INIT", "stage": "init", "timestamp_utc": "2024-01-01T00:00:00Z"},
        {"seq": 2, "event_type": "STAGE_RESET", "stage": "s1_spec", "timestamp_utc": "2024-01-01T00:01:00Z"},
        {"seq": 3, "event_type": "STAGE_RESET", "stage": "s2_architecture", "timestamp_utc": "2024-01-01T00:02:00Z"},
    ]
    (run_dir / "blackbox.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    data.clear_cache()
    event_points = {
        (point["stage"], point["t"]): point["value"]
        for point in data._timeseries(run_dir, ["tokens"], "event")["points"]
    }
    assert event_points[("init", "2024-01-01T00:00:00Z")] is None
    assert event_points[("s1_spec", "2024-01-01T00:01:00Z")] == 10
    assert event_points[("s2_architecture", "2024-01-01T00:02:00Z")] == 10
    stage_points = {
        point["stage"]: point["value"]
        for point in data._timeseries(run_dir, ["tokens"], "stage")["points"]
    }
    assert "init" not in stage_points
    assert stage_points["s1_spec"] == 10
    assert stage_points["s2_architecture"] is None


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_ui_data_rejects_symlinks_and_stamps_inode(tmp_path):
    root = tmp_path / "runs"
    real_run, _state, _event = init_run("real-run", "nano", root=root)
    (real_run / "idea.md").write_text("Проект\n", encoding="utf-8")
    (root / "link-run").symlink_to(real_run, target_is_directory=True)
    assert [row["run_id"] for row in data.list_runs(root)["runs"]] == ["real-run"]
    assert [row["id"] for row in data.portfolio_summary(root)["runs"]] == ["real-run"]
    outside = tmp_path / "outside.md"
    outside.write_text("Снаружи\n", encoding="utf-8")
    (real_run / "idea.md").unlink()
    (real_run / "idea.md").symlink_to(outside)
    assert data.project_title(real_run) == "real-run"
    state_file = real_run / "state.json"
    assert data._stamp(state_file)[2] == state_file.stat().st_ino


def test_ui_delta_excludes_bool_and_chain_cache_is_bounded(tmp_path):
    assert data._delta(2, 5) == {"a": 2, "b": 5, "delta": 3, "delta_pct": 150.0}
    assert data._delta(True, 5)["delta"] is None
    root = tmp_path / "runs"
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    data.clear_cache()
    for index in range(data._CACHE_MAX_SIZE):
        data._cached(f"filler:{index}", index, lambda index=index: index)
    report = data.chain_report("run-01", root)
    assert report["status"] in {"OK", "TAMPERED"}
    assert len(data._cache) <= data._CACHE_MAX_SIZE
    assert f"chain:{data.run_path('run-01', root)}" in data._cache
    assert run_dir.is_dir()


def test_ui_pipeline_cache_is_keyed_by_the_file_stamp():
    from factory.config import PACKAGE_ROOT

    data.clear_cache()
    data._pipeline()
    key = f"pipeline:{PACKAGE_ROOT / 'pipeline.yaml'}"
    assert key in data._cache
    signature, _value = data._cache[key]
    assert signature[0] == data._stamp(PACKAGE_ROOT / "pipeline.yaml")


def test_compare_artifact_revision_is_stable_when_one_side_is_missing(tmp_path):
    root = tmp_path / "runs"
    run_a, _state, _event = init_run("run-a", "nano", root=root)
    init_run("run-b", "nano", root=root)
    first = data.compare_artifact_revision("run-a", "run-b", root, "spec")
    assert isinstance(first, str) and len(first) == 20
    artifact = run_a / "artifacts" / "spec.md"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("# Spec A\n", encoding="utf-8")
    second = data.compare_artifact_revision("run-a", "run-b", root, "spec")
    assert second and second != first


# -- OPS-08: UI server/export error handling + ETag -------------------------
def test_export_xlsx_strips_xml_control_characters():
    try:
        import openpyxl
    except ImportError:  # pragma: no cover - dev extra ships openpyxl
        pytest.skip("openpyxl is not installed")
    body = export.xlsx_bytes({"Лист": (("value",), [{"value": "bad\x01value"}])})
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book["Лист"]["A2"].value == "badvalue"


def test_ui_server_weak_etag_and_static_cache_control(served):
    base, _root, _httpd = served
    status, headers, _body = get(base, "/api/runs")
    assert status == 200
    etag = headers["ETag"]
    status, _headers, _body = get(base, "/api/runs", {"If-None-Match": f"W/{etag}"})
    assert status == 304
    status, headers, _body = get(base, "/static/app.js")
    etag = headers["ETag"]
    assert headers["Cache-Control"] == "no-cache"
    status, headers, _body = get(base, "/static/app.js", {"If-None-Match": f"W/{etag}"})
    assert status == 304
    assert headers["Cache-Control"] == "no-cache"


def test_ui_server_maps_factory_and_export_errors_to_500(served, monkeypatch):
    base, _root, _httpd = served

    def boom(*_args, **_kwargs):
        raise FactoryError("broken journal")

    monkeypatch.setattr(data, "event_by_seq", boom)
    status, _headers, body = get(base, "/api/runs/run-01/events/1")
    assert status == 500
    assert json.loads(body)["error"] == "internal error"

    monkeypatch.setattr(data, "read_journal_filters", boom)
    status, _headers, body = get(base, "/api/runs/run-01/export/journal.csv")
    assert status == 500

    monkeypatch.setattr(export, "xlsx_bytes", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad cell")))
    status, _headers, body = get(base, "/api/runs/run-01/export.xlsx")
    assert status == 500
    assert json.loads(body)["error"] == "export failed"


# -- OPS-09 / OPS-15: frontend mojibake, export filters, deep-link, text -----
def test_ui_frontend_export_deeplink_limit_and_text_fixes():
    html = HTML.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    assert "ðŸ" not in html and "ðŸ" not in js
    assert "function exportUrl(kind, base)" in js
    assert 'params.set("by", layout.settings.p5.groupBy || "stage")' in js
    assert 'params.set("event_type", "VETO")' in js
    assert "deepLinkOpened" in js
    assert "// Deep link for event drawer" not in js
    assert "clamp(Math.round(Number(given.p7.limit)) || 50, 10, 200)" in js
    assert "clamp(Math.round(Number(value)) || 50, 10, 200)" in js
    assert "verdict.evidence.join(\"\\n\")" in js
    assert "Сравнение: ${esc(" not in js
    assert "Стадия ${escHtml(" not in js
    assert "Задача ${escHtml(" not in js
    assert "Событие #${escHtml(" not in js


# -- OPS-10: eval security / validation -------------------------------------
def _tar(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tar:
        for name, blob in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(blob)
            tar.addfile(info, io.BytesIO(blob))
    return path


def test_eval_seed_errors_reject_protected_backslash_and_size_limits(tmp_path, monkeypatch):
    manifest = {"require_git": False}
    protected = _tar(tmp_path / "a.tar.gz", {"state.json": b"x"})
    errors = _seed_errors({"archive": protected, "manifest": manifest})
    assert any("control plane" in error for error in errors)

    backslash = _tar(tmp_path / "b.tar.gz", {"foo\\bar.py": b"x"})
    errors = _seed_errors({"archive": backslash, "manifest": manifest})
    assert any("backslash" in error for error in errors)

    many = _tar(tmp_path / "c.tar.gz", {"a.txt": b"1", "b.txt": b"2"})
    monkeypatch.setattr(eval_module, "SEED_MAX_MEMBERS", 1)
    errors = _seed_errors({"archive": many, "manifest": manifest})
    assert any("limit" in error for error in errors)
    monkeypatch.setattr(eval_module, "SEED_MAX_MEMBERS", 5000)

    big = _tar(tmp_path / "d.tar.gz", {"big.bin": b"x" * 20})
    monkeypatch.setattr(eval_module, "SEED_MAX_BYTES", 10)
    errors = _seed_errors({"archive": big, "manifest": manifest})
    assert any("limit" in error for error in errors)


def test_eval_parse_test_count_sums_multiple_blocks():
    assert _parse_test_count("2 passed in 0.1s\n3 passed in 0.2s") == 5
    cargo = (
        "test result: ok. 4 passed; 0 failed; 0 ignored\n"
        "test result: ok. 1 passed; 0 failed; 0 ignored\n"
    )
    assert _parse_test_count(cargo) == 5


def test_eval_artifact_errors_per_task_and_stage_template(tmp_path):
    from factory.config import load_artifacts

    run_dir, state, _event = init_run("run-01", "nano", root=tmp_path)
    registry = load_artifacts("nano")
    errors = _artifact_errors(run_dir, state, {"artifacts": ["deliverable"]}, registry)
    assert any("no tasks" in error for error in errors)

    errors = _artifact_errors(run_dir, state, {"artifacts": ["verification"]}, registry)
    assert any("missing artifact: verification" in error for error in errors)
    stage_id = next(iter(state["stage_status"]))
    report = run_dir / "artifacts" / "verification" / stage_id / "verification.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# report\n", encoding="utf-8")
    errors = _artifact_errors(run_dir, state, {"artifacts": ["verification"]}, registry)
    assert not any("verification" in error for error in errors)


def test_eval_case_run_id_is_truncated_to_the_schema_limit():
    run_id = _case_run_id("a" * 80, "20260101-120000")
    assert len(run_id) <= 63
    assert run_id.endswith("-20260101-120000")
    validate_run_id(run_id)


@pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"), reason="symlink-safe writes are POSIX-only"
)
def test_eval_write_baseline_refuses_a_symlink_target(tmp_path):
    victim = tmp_path / "victim.json"
    victim.write_text("original\n", encoding="utf-8")
    link = tmp_path / "baseline.json"
    link.symlink_to(victim)
    result = {
        "case": "demo",
        "observed": {
            "status": "complete", "steps": 1, "loop_steps": 1, "events": 1,
            "rework_events": 0, "tasks": 0, "gates_closed": [], "pass_at_1": 1.0,
            "tokens": 0, "tokens_billable": 0, "usd": 0.0, "seconds": 0.0,
            "prompt_chars": 0,
        },
        "metrics": {"verification_coverage": 1.0, "traceability_coverage": 1.0},
    }
    with pytest.raises(ConfigError):
        write_baseline(link, [result])
    assert victim.read_text(encoding="utf-8") == "original\n"


# -- OPS-11: CLI validation fixes -------------------------------------------
def test_quarantine_validates_run_id_before_the_scan_writes_the_lock(
    tmp_path, monkeypatch
):
    from factory.cli import main

    called = []
    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *_a, **_k: called.append(True),
    )
    lock = tmp_path / "skills-lock.json"
    code = main(
        [
            "quarantine", "scan", str(tmp_path / "skill"),
            "--lock", str(lock), "--run-id", "Bad Id", "--runs-root", str(tmp_path),
        ]
    )
    assert code != 0
    assert called == []
    assert not lock.exists()


def test_quarantine_append_event_failure_is_reported(tmp_path, monkeypatch, capsys):
    from factory.cli import main
    from factory.quarantine import AUTO_ALLOW, ScanResult

    init_run("run-01", "nano", root=tmp_path)
    result = ScanResult(
        recommendation="SAFE", severity="LOW", is_complete=True, coverage_percent=100.0
    )
    entry = {"name": "demo", "sha256": "b" * 64}
    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *_a, **_k: (AUTO_ALLOW, result, entry),
    )

    def broken(*_a, **_k):
        raise FactoryError("journal broken")

    monkeypatch.setattr("factory.cli.commands.quarantine.append_event", broken)
    code = main(
        [
            "quarantine", "scan", str(tmp_path / "skill"), "--name", "demo",
            "--lock", str(tmp_path / "lock.json"), "--run-id", "run-01",
            "--runs-root", str(tmp_path), "--json",
        ]
    )
    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "journal broken" in payload["errors"][0]


def test_quickstart_yes_requires_mode_without_prompting(capsys, monkeypatch):
    from factory.cli.commands.quickstart import cmd_quickstart

    monkeypatch.setattr(
        "builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("prompted"))
    )
    args = argparse.Namespace(
        mode=None, run_id="demo", yes=True, sandbox=None, runs_root=None, json=False
    )
    assert cmd_quickstart(args) == 1
    assert "--mode is required" in capsys.readouterr().err


def test_quickstart_interactive_respects_run_id_and_no_sandbox(
    tmp_path, monkeypatch, capsys
):
    from factory.cli.commands.quickstart import cmd_quickstart

    monkeypatch.setattr(
        "builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("prompted"))
    )
    args = argparse.Namespace(
        mode="nano", run_id="qs-given", yes=False, sandbox=False,
        runs_root=str(tmp_path / "runs"), json=False,
    )
    assert cmd_quickstart(args) == 0
    assert (tmp_path / "runs" / "qs-given" / "state.json").is_file()
    assert "--no-sandbox" in capsys.readouterr().out


def test_run_rejects_non_positive_limits(tmp_path, capsys):
    from factory.cli import main

    for extra in (["--max-steps", "0"], ["--parallel-tasks", "-1"], ["--timeout", "0"]):
        code = main(
            ["run", "--run-id", "x", "--executor", "fake", *extra, "--runs-root", str(tmp_path / "runs")]
        )
        assert code == 1
        assert "ERROR" in capsys.readouterr().err


def test_run_rejects_creation_flags_on_an_existing_run(tmp_path, capsys):
    from factory.cli import main

    runs = tmp_path / "runs"
    assert main(["init", "--run-id", "existing", "--mode", "nano", "--runs-root", str(runs)]) == 0
    code = main(
        ["run", "--run-id", "existing", "--mode", "standard", "--executor", "fake", "--runs-root", str(runs)]
    )
    assert code == 1
    assert "already exists" in capsys.readouterr().err


def test_task_claim_and_submit_require_role(capsys):
    from factory.cli import main

    for command in ("claim", "submit"):
        code = main(["task", command, "--run-id", "x", "--task-id", "TASK-001"])
        assert code == 1
        assert "--role is required" in capsys.readouterr().err


def test_doctor_has_no_duplicate_version_check():
    source = (ROOT / "factory" / "cli" / "commands" / "doctor.py").read_text(encoding="utf-8")
    assert "VERSION does not match factory.__version__" not in source


def test_fake_scenario_accepts_verification_invalid():
    from factory.cli import build_parser

    args = build_parser().parse_args(
        ["run", "--run-id", "x", "--fake-scenario", "verification-invalid"]
    )
    assert args.fake_scenario == "verification-invalid"


# -- OPS-12: text hygiene + fixture sync ------------------------------------
def _make_text_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    version = "1.0.0"
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "README.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-blue.svg)\n\n**Версия {version}.**\n",
        encoding="utf-8",
    )
    (root / "README.en.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-blue.svg)\n\n**Version {version}.**\n",
        encoding="utf-8",
    )
    (root / "DESIGN.md").write_text(
        f"# DESIGN.md — концепция v{version}\n",
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "quickstart.md").write_text(
        f"Ожидаемо: `factory {version}`.\n",
        encoding="utf-8",
    )
    (root / "docs" / "runtime.md").write_text(
        f"версии `{version}`\n",
        encoding="utf-8",
    )
    (root / "PROJECT_STATUS.md").write_text(f"**Версия:** {version}\n", encoding="utf-8")
    (root / "HANDOFF.md").write_text(f"**Версия репозитория:** {version}\n", encoding="utf-8")


def test_text_hygiene_resolves_links_from_the_right_base_and_skips_inline_code(tmp_path):
    _make_text_repo(tmp_path)
    (tmp_path / "b.md").write_text("# root b\n", encoding="utf-8")
    (tmp_path / "rootfile.md").write_text("# root\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    note = docs / "a.md"
    note.write_text(
        "[local](b.md)\n\n[abs](/rootfile.md)\n\n`[example](missing.md)`\n",
        encoding="utf-8",
    )
    script = ROOT / "scripts" / "check_text_hygiene.py"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 1
    assert "docs/a.md:1" in result.stdout
    assert "broken relative markdown link 'b.md'" in result.stdout
    assert "missing.md" not in result.stdout
    assert "rootfile.md" not in result.stdout

    (docs / "b.md").write_text("# local b\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_sync_nano_fixture_fix_removes_extras_and_ignores_pycache(
    tmp_path, monkeypatch
):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_nano_fixture as sync
    finally:
        sys.path.pop(0)
    examples = tmp_path / "examples"
    fixture = tmp_path / "fixture"
    examples.mkdir()
    fixture.mkdir()
    (examples / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "extra.txt").write_text("extra\n", encoding="utf-8")
    (examples / "__pycache__").mkdir()
    (examples / "__pycache__" / "x.pyc").write_bytes(b"x")
    monkeypatch.setattr(sync, "EXAMPLES", examples)
    monkeypatch.setattr(sync, "FIXTURE", fixture)
    monkeypatch.setattr(sys, "argv", ["sync_nano_fixture.py", "--fix"])
    assert sync.main() == 0
    assert not (fixture / "extra.txt").exists()
    assert sync.should_ignore("pkg/__pycache__/mod.pyc") is True
    assert not (fixture / "__pycache__").exists()


# -- OPS-13: CI pipeline gaps -----------------------------------------------
def test_ci_runs_scripts_ruff_fixture_sync_boundary_and_sdist_checks():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "ruff check factory/ tests/ scripts/" in ci
    assert "python scripts/sync_nano_fixture.py --check" in ci
    assert "Fail on skipped boundary checks" in ci
    assert 'grep -q "^SKIPPED"' in ci
    sdist_step = ci.split("Test the built sdist in a clean environment", 1)[1]
    assert "scripts/check_text_hygiene.py" in sdist_step
    assert "python -m factory.mcp_server --help" in sdist_step


def test_compose_ui_healthcheck_exists():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "HEALTHCHECK" in dockerfile
    assert "/health" in dockerfile
