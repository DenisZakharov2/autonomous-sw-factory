"""Regression tests for Batch 5 findings (OPS-5-01 .. OPS-5-10) and CI gates."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import yaml

from factory.cli import main
from factory.engine import init_run
from factory.errors import JournalError, RunError
from factory.gh_import import fetch_gh_issues, import_issues, load_issues_file
from factory.journal import verify_chain
from factory.state import load_state, save_state
from factory.ui import data, export
from factory.ui import server as ui_server
from factory.ui.server import make_server

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "factory" / "ui" / "static" / "app.js"


def _js_section(start: str, end: str) -> str:
    text = JS.read_text(encoding="utf-8")
    return text[text.index(start) : text.index(end, text.index(start))]


@pytest.fixture()
def served(tmp_path):
    init_run("run-01", "nano", root=tmp_path)
    data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        data.clear_cache()


def _get(base: str, path: str, headers: dict[str, str] | None = None):
    request = urllib.request.Request(base + path, headers=headers or {})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _raw_get_with_hosts(base: str, path: str, hosts: list[str]):
    split = urllib.parse.urlsplit(base)
    connection = http.client.HTTPConnection(split.hostname, split.port, timeout=10)
    try:
        connection.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        for host in hosts:
            connection.putheader("Host", host)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _brownfield_run(tmp_path: Path) -> Path:
    run_dir, _state, _event = init_run("run-01", "brownfield", root=tmp_path)
    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    return run_dir


def _issue(number: int = 1) -> dict:
    return {
        "number": number,
        "title": f"Задача {number}",
        "body": "",
        "labels": ["path:app/src"],
        "url": f"https://github.com/o/r/issues/{number}",
        "state": "OPEN",
    }


# =============================================================================
# OPS-5-01 — xlsx formula escaping and filename validation
# =============================================================================


def test_ops5_01_xlsx_escapes_formula_after_xml_sanitization() -> None:
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.load_workbook(
        io.BytesIO(
            export.xlsx_bytes(
                {
                    "S": (
                        ("v",),
                        [
                            {"v": "\x01=SUM(1,2)"},
                            {"v": "\x00=HYPERLINK(\"https://evil.example\",\"Open\")"},
                            {"v": {"nested": 1}},
                        ],
                    )
                }
            )
        )
    )
    sheet = book["S"]
    for row in (2, 3):
        cell = sheet.cell(row=row, column=1)
        assert cell.data_type == "s"
        assert cell.value.startswith("'=")
    assert sheet.cell(row=4, column=1).value == '{"nested": 1}'


def test_ops5_01_cell_sanitizes_before_formula_check() -> None:
    assert export._cell("\x01=SUM(1,2)") == "'=SUM(1,2)"
    assert export._cell("\x00=HYPERLINK(x)") == "'=HYPERLINK(x)"
    assert export._cell("\n=1+1") == "'\n=1+1"


def test_ops5_01_content_disposition_rejects_semicolon_and_controls() -> None:
    with pytest.raises(ValueError):
        export.content_disposition("a; filename=evil.csv")
    with pytest.raises(ValueError):
        export.content_disposition("a\x00b.csv")
    with pytest.raises(ValueError):
        export.content_disposition("a\x7fb.csv")


# =============================================================================
# OPS-5-02 — dashboard-wide crashes on stray dirs / malformed state / symlinks
# =============================================================================


def test_ops5_02_stray_dir_and_bad_stage_do_not_break_the_dashboard(tmp_path: Path) -> None:
    init_run("demo-1", "nano", root=tmp_path)
    stray = tmp_path / "INVALID_NAME"
    stray.mkdir()
    (stray / "state.json").write_text(json.dumps({"current_stage": "s00_intake"}), encoding="utf-8")
    bad = tmp_path / "bad-stage"
    bad.mkdir()
    (bad / "state.json").write_text(
        json.dumps({"current_stage": ["x"], "stage_status": {}}), encoding="utf-8"
    )
    data.clear_cache()

    runs = data.list_runs(tmp_path)
    by_id = {row["run_id"]: row for row in runs["runs"]}
    assert "demo-1" in by_id
    assert by_id["bad-stage"]["stage"] is None
    assert "INVALID_NAME" not in by_id
    row = data._run_row(bad)
    assert row["stage"] is None
    portfolio = data.portfolio_summary(tmp_path)
    assert {row["id"] for row in portfolio["runs"]} == {"bad-stage", "demo-1"}
    _fields, rows = export.runs_table(tmp_path)
    assert {row["run_id"] for row in rows} == {"bad-stage", "demo-1"}


def test_ops5_02_tail_lines_and_revision_refuse_symlinks(tmp_path: Path) -> None:
    run_dir, _state, _event = init_run("demo-1", "nano", root=tmp_path)
    log = run_dir / "blackbox.jsonl"
    real_log = tmp_path / "real-log.jsonl"
    real_log.write_text('{"seq": 1}\n', encoding="utf-8")
    log.unlink()
    try:
        log.symlink_to(real_log)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert data._tail_lines(log, 10) == []

    state_path = run_dir / "state.json"
    real_state = tmp_path / "real-state.json"
    real_state.write_text(state_path.read_text(encoding="utf-8"), encoding="utf-8")
    state_path.unlink()
    state_path.symlink_to(real_state)
    assert data.revision("demo-1", root=tmp_path) is None


# =============================================================================
# OPS-5-03 — connection cap, request timeout, export limit, duplicate Host
# =============================================================================


def test_ops5_03_export_limit_above_cap_is_400_json(served) -> None:
    base, _root = served
    status, headers, body = _get(
        base, "/api/runs/run-01/export/journal.csv?limit=999999999999999999999999"
    )
    assert status == 400
    assert headers["Content-Type"].startswith("application/json")
    assert "limit" in json.loads(body)


def test_ops5_03_duplicate_host_header_is_forbidden(served) -> None:
    base, _root = served
    status, body = _raw_get_with_hosts(base, "/api/runs", ["127.0.0.1", "evil.example"])
    assert status == 403
    assert json.loads(body)["error"] == "host not allowed"


def test_ops5_03_server_enforces_connection_slots_and_timeouts(tmp_path: Path, monkeypatch) -> None:
    httpd = make_server(runs_dir=tmp_path, port=0)
    try:
        assert httpd.MAX_CONNECTIONS == ui_server.MAX_CONNECTIONS == 64
        for _ in range(ui_server.MAX_CONNECTIONS):
            assert httpd._slots.acquire(blocking=False)
        closed: list[str] = []

        class FakeSocket:
            def shutdown(self, how: int) -> None:
                closed.append(f"shutdown:{how}")

            def close(self) -> None:
                closed.append("close")

        httpd.process_request(FakeSocket(), ("127.0.0.1", 0))
        assert "close" in closed
    finally:
        for _ in range(ui_server.MAX_CONNECTIONS):
            with contextlib.suppress(ValueError):
                httpd._slots.release()
        httpd.server_close()

    monkeypatch.setattr(ui_server, "REQUEST_TIMEOUT_S", 0.2)
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=5) as sock:
            sock.settimeout(3)
            assert sock.recv(1) == b""
    finally:
        httpd.shutdown()
        httpd.server_close()


# =============================================================================
# OPS-5-04 / OPS-5-09 — runs table wiring and display contracts in app.js
# =============================================================================


def test_ops5_04_sort_and_reset_render_loaded_runs() -> None:
    section = _js_section(
        'for (const th of document.querySelectorAll("#runs-body thead th"))',
        "if (runSel)",
    )
    assert "if (runsData) renderRuns(runsData); else loadRuns();" in section
    assert 'if (qRaw) np.set("q", qRaw); else np.delete("q");' in section
    assert 'np.set("q", q);' not in section
    reset = _js_section("if (!sorted.length) {", "return;")
    assert (
        "if (runsData) renderRuns(runsData); else { runsEtag = null; loadRuns(); }"
        in reset
    )


def test_ops5_09_status_lookup_and_display_contracts() -> None:
    text = JS.read_text(encoding="utf-8")
    assert (
        "const getStatus = (k) => (k != null && Object.prototype.hasOwnProperty.call(STATUS, k) ? STATUS[k] : null);"
        in text
    )
    assert text.count("STATUS[") == 1
    assert "usd === 0" not in text
    assert "v == null || v === 0" not in text

    metrics = _js_section("function renderCompareMetrics", "function renderCompareTotals")
    assert "top_reject_reasons" in metrics
    assert "reason_code" in metrics
    trace = _js_section("function renderCompareTrace", "// ---------------- compare timeseries")
    assert "Math.round(dCov * 1000) / 10" in trace
    boot = _js_section("function boot()", "// ---------------- drawer wiring")
    hidden = boot.index('document.visibilityState === "hidden"')
    assert "if (eventSource) { eventSource.close(); eventSource = null; }" in boot[hidden:]
    assert "startEventStream();" in boot[hidden:]


# =============================================================================
# OPS-5-05 — GitHub import journal/state sync and gate invalidation
# =============================================================================


def test_ops5_05_import_refuses_symlinked_deliverable_before_journal_write(tmp_path: Path) -> None:
    run_dir = _brownfield_run(tmp_path)
    task_dir = run_dir / "tasks" / "TASK-GH-1"
    task_dir.mkdir(parents=True)
    deliverable = task_dir / "deliverable.md"
    try:
        deliverable.symlink_to(tmp_path / "missing.md")
    except OSError:
        pytest.skip("symlinks unavailable")

    with pytest.raises((RunError, JournalError)):
        import_issues("run-01", [_issue(1)], root=tmp_path)

    assert verify_chain(run_dir / "blackbox.jsonl", run_dir / "state.json") == []
    assert "TASK-GH-1" not in load_state(run_dir)["tasks"]


def test_ops5_05_import_clears_partial_review_gate_approvals(tmp_path: Path) -> None:
    run_dir = _brownfield_run(tmp_path)
    state = load_state(run_dir)
    state["stage_status"]["s4_build"] = "review"
    gate = state["gate_status"]["gate_s4"]
    gate["status"] = "pending"
    gate["approvals"] = [
        {
            "approver": "02-independent-verifier",
            "action": "approve",
            "at": "2026-01-01T00:00:00Z",
            "jti": None,
        }
    ]
    save_state(run_dir, state)

    import_issues("run-01", [_issue(1)], root=tmp_path)

    updated = load_state(run_dir)
    assert updated["gate_status"]["gate_s4"]["approvals"] == []
    assert updated["stage_status"]["s4_build"] == "in_progress"
    assert "TASK-GH-1" in updated["tasks"]


def test_ops5_05_fetch_and_load_validate_limits_and_non_finite_json(tmp_path: Path) -> None:
    def never_called(*_args, **_kwargs):
        raise AssertionError("runner must not be called for an invalid limit")

    for bad in (0, -1, True, False, "5", 1.5):
        with pytest.raises(RunError):
            fetch_gh_issues("o/r", limit=bad, runner=never_called)

    bad_file = tmp_path / "issues.json"
    bad_file.write_text('[{"number": 1, "title": "x", "n": NaN}]', encoding="utf-8")
    with pytest.raises(RunError):
        load_issues_file(bad_file)
    bad_file.write_text('[{"number": 1, "title": "x", "n": Infinity}]', encoding="utf-8")
    with pytest.raises(RunError):
        load_issues_file(bad_file)


# =============================================================================
# OPS-5-06 — verify survives a corrupt checkpoint store under --json
# =============================================================================


def test_ops5_06_verify_json_reports_corrupt_checkpoint_store(tmp_path: Path, capsys) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    init_run("run-01", "nano", root=runs)
    store = tmp_path / "store"
    store.mkdir()
    (store / "run-01.json").write_text("{not valid json", encoding="utf-8")

    code = main(
        [
            "verify",
            "--run-id",
            "run-01",
            "--runs-root",
            str(runs),
            "--store",
            str(store),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["checkpoint"]["status"] == "error"
    assert payload["checkpoint"]["error"]
    assert payload["errors"]


# =============================================================================
# OPS-5-07 — non-finite JSON, bool deltas, reliability cache signature
# =============================================================================


def test_ops5_07_number_rejects_bool_and_non_finite() -> None:
    assert data._number(float("nan")) is None
    assert data._number(float("inf")) is None
    assert data._number(float("-inf")) is None
    assert data._number(True) is None
    assert data._number(3) == 3
    assert data._number(1.5) == 1.5


def test_ops5_07_compare_and_timeseries_never_emit_non_finite(tmp_path: Path, monkeypatch) -> None:
    init_run("a-1", "nano", root=tmp_path)
    init_run("b-1", "nano", root=tmp_path)
    payloads = {
        "a-1": {
            "header": {"project": "A"},
            "metrics": {"flag": True, "ratio": float("nan")},
            "stages": [],
            "trace": {"coverage": float("nan"), "covered": 1, "total": 2, "uncovered": []},
            "usage": {"totals": {"tokens": True, "seconds": float("inf"), "usd": 1.0}},
        },
        "b-1": {
            "header": {"project": "B"},
            "metrics": {"flag": 1, "ratio": 1.0},
            "stages": [],
            "trace": {"coverage": 0.5, "covered": 2, "total": 4, "uncovered": []},
            "usage": {"totals": {"tokens": 10, "seconds": 2.0, "usd": 2.0}},
        },
    }
    monkeypatch.setattr(data, "run_payload", lambda run_id, _root=None, **_kw: payloads[run_id])
    result = data.compare_runs("a-1", "b-1", root=tmp_path)
    json.dumps(result, allow_nan=False)
    assert result["metrics"]["flag"]["delta"] is None
    assert result["metrics"]["ratio"]["delta"] is None
    assert "tokens" not in result["totals"]
    assert "seconds" not in result["totals"]
    assert result["totals"]["usd"]["delta"] == 1.0
    assert "delta_coverage" not in result["trace"]
    assert result["trace"]["delta_covered"] == 1

    run_dir, _state, _event = init_run("run-02", "nano", root=tmp_path)
    data.clear_cache()
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        '{"stage": "s1_spec", "seconds": NaN, "timestamp_utc": "2026-01-01T00:00:00Z"}\n',
        encoding="utf-8",
    )
    series = data.timeseries_data("run-02", root=tmp_path, metrics=["seconds"], bucket="minute")
    json.dumps(series, allow_nan=False)
    assert series["points"] == []


def test_ops5_07_reliability_cache_tracks_checkpoint_artifacts_and_deliverables(
    tmp_path: Path, monkeypatch
) -> None:
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    data.clear_cache()
    calls: list[int] = []

    def fake_reliability(name, root=None):  # noqa: ARG001
        calls.append(1)
        return {"overall_status": "PASS", "checks": [], "stage": "s00_intake"}

    monkeypatch.setattr(data, "reliability_check", fake_reliability)
    monkeypatch.setattr(data, "budget_block", lambda *_a, **_k: {})
    data._reliability(run_dir)
    data._reliability(run_dir)
    assert len(calls) == 1

    (run_dir / "checkpoint.json").write_text("{}", encoding="utf-8")
    data._reliability(run_dir)
    assert len(calls) == 2

    artifacts = run_dir / "artifacts"
    artifacts.mkdir(exist_ok=True)
    (artifacts / "spec.md").write_text("# spec\n", encoding="utf-8")
    data._reliability(run_dir)
    assert len(calls) == 3

    task_dir = run_dir / "tasks" / "TASK-001"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "deliverable.md").write_text("# deliverable\n", encoding="utf-8")
    data._reliability(run_dir)
    assert len(calls) == 4


# =============================================================================
# OPS-5-08 — CLI validation gaps
# =============================================================================


def test_ops5_08_run_builds_executor_before_creating_run(tmp_path: Path, capsys) -> None:
    code = main(
        [
            "run",
            "--run-id",
            "orphan-test",
            "--mode",
            "standard",
            "--executor",
            "replay",
            "--runs-root",
            str(tmp_path),
        ]
    )
    assert code != 0
    assert "requires --replay-from" in capsys.readouterr().err
    assert not (tmp_path / "orphan-test").exists()


@pytest.mark.parametrize("port", ["70000", "-1"])
def test_ops5_08_ui_invalid_port_is_a_clean_error(port: str, capsys) -> None:
    code = main(["ui", "--port", port])
    captured = capsys.readouterr()
    assert code == 1
    assert "ERROR:" in captured.err
    assert "Traceback" not in captured.err


def test_ops5_08_quarantine_invalid_coverage_json_envelope(tmp_path: Path, capsys) -> None:
    code = main(
        [
            "quarantine",
            "verify-lock",
            "--lock",
            str(tmp_path / "lock.json"),
            "--min-coverage",
            "-1",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["errors"]


# =============================================================================
# OPS-5-10 — Docker, compose and CI gates
# =============================================================================


def test_ops5_10_dockerfile_is_multistage_with_slim_final_stage() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert text.upper().count("FROM ") >= 2
    last_from = text.rfind("FROM ")
    final = text[last_from:]
    assert final.splitlines()[0].strip() == "FROM python:3.12-slim"
    assert "COPY factory" not in final
    assert "COPY scripts" not in final
    assert "COPY --from=builder /wheels /wheels" in final
    assert "XDG_CACHE_HOME=/tmp/cache" in final
    assert "USER factory" in final
    assert "HEALTHCHECK" in final


def test_ops5_10_compose_sets_cache_home_and_home_tmpfs() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for name in ("factory-ui", "factory"):
        service = compose["services"][name]
        assert service["environment"]["XDG_CACHE_HOME"] == "/tmp/cache"
        assert "/tmp" in service["tmpfs"]
        assert "/home/factory" in service["tmpfs"]


def test_ops5_10_ci_builds_and_smokes_the_docker_image() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    docker_job = workflow["jobs"]["docker"]
    assert docker_job["needs"] == "lint"
    runs = "\n".join(
        str(step.get("run", "")) for step in docker_job["steps"] if isinstance(step, dict)
    )
    assert "docker build -t autonomous-sw-factory:ci ." in runs
    assert "docker run --rm --read-only --tmpfs /tmp autonomous-sw-factory:ci doctor" in runs


def test_ci_safety_invariants_script_passes_on_repository() -> None:
    script = ROOT / "scripts" / "check_safety_invariants.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_ci_safety_invariants_script_rejects_violations(tmp_path: Path) -> None:
    factory_dir = tmp_path / "factory"
    factory_dir.mkdir()
    (factory_dir / "bad.py").write_text(
        "import subprocess\n"
        "from .paths import write_bytes_nofollow\n"
        "def f(p):\n"
        "    target = p.resolve()\n"
        "    write_bytes_nofollow(target, b'x')\n"
        "def g():\n"
        "    return open('x', errors='replace')\n"
        "def h():\n"
        "    return subprocess.run(['true'])\n",
        encoding="utf-8",
    )
    script = ROOT / "scripts" / "check_safety_invariants.py"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "resolve" in output
    assert "errors='replace'" in output
    assert "timeout=" in output
