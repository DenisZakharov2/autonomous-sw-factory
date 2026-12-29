"""The dashboard: payload shape, read-only promise, HTTP surface, chain check.

A1-A8 and A11 of the spec are tested here, M1 export in A12; A9-A10 (drag,
resize, layout import/export) are JS behaviour and are checked in the browser --
the repository has no JS test harness and one file does not justify building one.
"""
import csv
import hashlib
import http.client
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from factory.engine import init_run
from factory.errors import FactoryError
from factory.ui import data, export
from factory.ui.server import make_server
from factory.usage_report import build_usage_report

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples"


@pytest.fixture()
def served(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    (run_dir / "idea.md").write_text("Нано-todo на stdlib\n", encoding="utf-8")
    data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path, run_dir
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


def page_text() -> str:
    """Read the HTML and append external JS/CSS for testing purposes."""
    html = (ROOT / "factory" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "factory" / "ui" / "static" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "factory" / "ui" / "static" / "styles.css").read_text(encoding="utf-8")
    return html + "\n<!-- JS -->\n" + js + "\n<!-- CSS -->\n" + css


# -- Portfolio --------------------------------------------------------------
PORTFOLIO_FIELDS = {
    "id", "mode", "current_stage", "stage_title", "event_count", "open_tasks",
    "tokens", "usd", "last_activity", "status",
}


def test_portfolio_endpoint_lists_every_run_and_the_summary(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    data.clear_cache()

    status, headers, body = get(base, "/api/portfolio")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    payload = json.loads(body)
    rows = {row["id"]: row for row in payload["runs"]}
    assert set(rows) == {"run-01", "run-02"}
    assert set(rows["run-01"]) >= PORTFOLIO_FIELDS

    state = json.loads((root / "run-01" / "state.json").read_text(encoding="utf-8"))
    row = rows["run-01"]
    assert row["mode"] == "nano"
    assert row["current_stage"] == state["current_stage"]
    assert row["event_count"] == state["event_count"]
    assert row["stage_title"]
    assert row["status"] in {"active", "complete", "blocked"}
    assert payload["summary"]["total_runs"] == 2
    assert payload["summary"]["active"] == sum(r["status"] == "active" for r in rows.values())
    assert payload["summary"]["total_tokens"] == sum(r["tokens"] for r in rows.values())
    assert payload["generated_at"].endswith("Z")


def test_portfolio_marks_escalated_runs_as_blocked(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    state_path = root / "run-02" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    first_stage = next(iter(state["stage_status"]))
    state["stage_status"][first_stage] = "escalated"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()

    rows = {row["id"]: row for row in json.loads(get(base, "/api/portfolio")[2])["runs"]}
    assert rows["run-01"]["status"] == "active"
    assert rows["run-02"]["status"] == "blocked"


def test_portfolio_marks_a_finished_run_as_complete():
    payload = data.portfolio_summary(EXAMPLE)
    row = next(row for row in payload["runs"] if row["id"] == "nano-todo")
    assert row["status"] == "complete"
    assert row["current_stage"] is None
    assert row["stage_title"] == "complete"


def test_portfolio_on_an_empty_runs_root(tmp_path):
    payload = data.portfolio_summary(tmp_path / "missing")
    assert payload["runs"] == []
    assert payload["summary"] == {
        "total_runs": 0, "active": 0, "total_tokens": 0, "total_usd": 0.0,
    }


def test_portfolio_is_cached_until_state_changes(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    first = data.portfolio_summary(root)
    assert data.portfolio_summary(root)["summary"] == first["summary"]

    state_path = run_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["event_count"] += 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    second = data.portfolio_summary(root)
    assert second["runs"][0]["event_count"] == first["runs"][0]["event_count"] + 1


def test_portfolio_etag_returns_304_when_unchanged(served):
    base, _root, _run = served
    status, headers, _body = get(base, "/api/portfolio")
    assert status == 200
    etag = headers["ETag"]
    status, _headers, body = get(base, "/api/portfolio", {"If-None-Match": etag})
    assert status == 304
    assert body == b""


# -- Reliability panel (portfolio follow-up) --------------------------------
def test_run_payload_includes_reliability_and_budget_summary(served):
    base, _root, _run = served
    _status, _headers, body = get(base, "/api/runs/run-01")
    payload = json.loads(body)
    reliability = payload["reliability"]
    assert reliability["overall_status"] in {"PASS", "FAIL", "NEEDS_RECOVERY"}
    assert {check["name"] for check in reliability["checks"]} == {
        "hash_chain", "state_anchor", "artifact_integrity", "checkpoint",
        "artifacts_present", "schema_valid", "deliverable_complete", "budget_ok",
    }
    budget = payload["budget_summary"]
    assert budget["tokens_cap"] == 7_800_000
    assert payload["reliability_error"] is None


def test_run_payload_reliability_probe_failure_degrades_to_nulls(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    root.mkdir()
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    data.clear_cache()

    def boom(*args, **kwargs):
        raise ValueError("probe exploded")

    monkeypatch.setattr(data, "reliability_check", boom)
    payload = data.run_payload("run-01", root=root)
    assert payload["reliability"] is None
    assert payload["budget_summary"] is None
    assert "probe exploded" in payload["reliability_error"]
    assert (run_dir / "state.json").is_file()


def test_run_payload_reliability_unexpected_exception_is_not_masked(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    root.mkdir()
    init_run("run-01", "nano", root=root)
    data.clear_cache()

    def boom(*args, **kwargs):
        raise RuntimeError("probe bug")

    monkeypatch.setattr(data, "reliability_check", boom)
    with pytest.raises(RuntimeError, match="probe bug"):
        data.run_payload("run-01", root=root)


def test_run_payload_reliability_sees_state_tampering(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    run_dir, _state, _event = init_run("run-01", "nano", root=root)
    data.clear_cache()
    first = data.run_payload("run-01", root=root)
    assert first["reliability"]["overall_status"] != "FAIL"

    state_path = run_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["last_event_hash"] = "0" * 64
    state_path.write_text(json.dumps(state), encoding="utf-8")
    second = data.run_payload("run-01", root=root)
    assert second["reliability"]["overall_status"] == "FAIL"


def test_static_ships_portfolio_summary_and_reliability_panel():
    text = page_text()
    assert 'id="portfolio-summary"' in text
    assert "/api/portfolio" in text
    assert "renderPortfolioSummary" in text
    assert "renderReliability" in text
    assert '"p10"' in text
    assert "NEEDS_RECOVERY" in text


# -- A1: stages -------------------------------------------------------------
def test_all_thirteen_stages_and_their_real_gate_ids():
    payload = data.run_payload("nano-todo", root=EXAMPLE)
    assert len(payload["stages"]) == 13
    by_id = {stage["id"]: stage for stage in payload["stages"]}
    assert by_id["s2_architecture"]["gate"] == "gate_s2"
    assert by_id["s2_architecture"]["gate_status"] == "approved"
    # The gate id is read from the pipeline, never derived from the stage id.
    assert by_id["s00_intake"]["gate"] == "gate_s00"


def test_greenfield_marks_s_in_as_not_applicable(served):
    base, _root, _run = served
    _status, _headers, body = get(base, "/api/runs/run-01")
    payload = json.loads(body)
    s_in = next(stage for stage in payload["stages"] if stage["id"] == "s_in")
    assert s_in["applicable"] is False
    assert len(payload["stages"]) == 13


# -- A2: project title ------------------------------------------------------
def test_project_title_is_the_first_line(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    (run_dir / "idea.md").write_text("\n\n  Первая строка  \nвторая\n", encoding="utf-8")
    payload = data.run_payload("run-01", root=tmp_path)
    assert payload["header"]["project"] == "Первая строка"


def test_project_title_is_cut_at_120_and_falls_back_to_run_id(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    (run_dir / "idea.md").write_text("я" * 300 + "\n", encoding="utf-8")
    assert data.run_payload("run-01", root=tmp_path)["header"]["project"] == "я" * 120
    (run_dir / "idea.md").unlink()
    assert data.run_payload("run-01", root=tmp_path)["header"]["project"] == "run-01"


# -- A3: revision and the polling contract ----------------------------------
def test_revision_changes_and_the_new_event_reaches_the_payload(served):
    base, root, run_dir = served
    _status, headers, body = get(base, "/api/runs/run-01")
    first = json.loads(body)
    etag = headers["ETag"]
    _status, _headers, body = get(base, "/api/runs/run-01", {"If-None-Match": etag})
    assert _status == 304

    with (root / "run-01" / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"seq": 2, "event_type": "APPENDED", "why": "новое событие"}) + "\n")

    status, headers, body = get(base, "/api/runs/run-01", {"If-None-Match": etag})
    assert status == 200
    fresh = json.loads(body)
    assert fresh["revision"] != first["revision"]
    assert fresh["journal"]["events"][-1]["event_type"] == "APPENDED"


def test_client_polls_every_two_seconds_only_when_visible():
    text = page_text()
    assert "const POLL_MS = 2000;" in text
    assert "document.visibilityState" in text


# -- A4: payload cost -------------------------------------------------------
def test_warm_payload_for_117_events_stays_under_250ms(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    lines = [json.dumps({"seq": index, "event_type": "INIT", "why": f"event {index}"}) for index in range(117)]
    (run_dir / "blackbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    data.run_payload("run-01", root=tmp_path)  # warm the caches
    started = time.perf_counter()
    data.run_payload("run-01", root=tmp_path)
    assert (time.perf_counter() - started) < 0.250


# -- A5: air-gapped page ----------------------------------------------------
def test_page_has_no_external_urls(served):
    base, _root, _run = served
    status, headers, body = get(base, "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    text = body.decode("utf-8")
    assert "http://" not in text and "https://" not in text
    assert "//cdn" not in text and "@import" not in text


def test_page_is_under_250kb():
    assert len(page_text().encode("utf-8")) < 250 * 1024


# -- A6: read-only ----------------------------------------------------------
def test_get_requests_leave_the_run_byte_identical(served):
    base, _root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(json.dumps({"tokens_total": 10, "seconds": 1.5}) + "\n", encoding="utf-8")
    watched = [run_dir / "state.json", run_dir / "blackbox.jsonl", usage]

    def digest():
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in watched}

    before = digest()
    for _ in range(3):
        for path in ("/", "/api/runs", "/api/runs/run-01", "/api/runs/run-01/chain?refresh=1"):
            get(base, path)
    assert digest() == before


def test_writes_are_refused_with_405(served):
    base, _root, _run = served
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        request = urllib.request.Request(base + "/api/runs", data=b"{}", method=method)  # noqa: S310
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)  # noqa: S310
        assert caught.value.code == 405
        assert caught.value.headers["Allow"] == "GET"


# -- A7: errors -------------------------------------------------------------
def test_unknown_run_is_a_404_json(served):
    base, _root, _run = served
    status, headers, body = get(base, "/api/runs/no-such-run")
    assert status == 404
    assert headers["Content-Type"].startswith("application/json")
    assert "no-such-run" in json.loads(body)["error"]


def test_run_id_outside_the_schema_is_a_404(served):
    base, _root, _run = served
    for run_id in ("../etc", "Run_01", "a" * 64):
        status, _headers, body = get(base, f"/api/runs/{urllib.parse.quote(run_id, safe='')}")
        assert status == 404, run_id
        assert "run_id must match" in json.loads(body)["error"] or "does not exist" in json.loads(body)["error"]


def test_broken_state_json_is_a_500_and_the_page_still_loads(served):
    base, _root, run_dir = served
    (run_dir / "state.json").write_text("{not json", encoding="utf-8")
    data.clear_cache()
    status, _headers, body = get(base, "/api/runs/run-01")
    assert status == 500
    assert json.loads(body)["error"]
    status, _headers, _body = get(base, "/")
    assert status == 200


def test_runs_index_survives_one_unreadable_run(served):
    base, _root, run_dir = served
    broken, _state, _event = init_run("run-02", "nano", root=run_dir.parent)
    (broken / "state.json").write_text("{not json", encoding="utf-8")
    status, _headers, body = get(base, "/api/runs")
    assert status == 200
    rows = {row["run_id"]: row for row in json.loads(body)["runs"]}
    assert rows["run-01"]["error"] is None
    assert rows["run-02"]["error"]


# -- A8: chain --------------------------------------------------------------
def test_tampered_journal_is_reported_with_the_exact_seq(served):
    base, _root, run_dir = served
    log = run_dir / "blackbox.jsonl"
    event = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    event["why"] = "подменено"
    log.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
    status, _headers, body = get(base, "/api/runs/run-01/chain?refresh=1")
    report = json.loads(body)
    assert status == 200
    assert report["status"] == "TAMPERED"
    assert report["seq"] == 1


def test_intact_chain_is_ok_and_is_cached(served):
    base, _root, _run = served
    first = json.loads(get(base, "/api/runs/run-01/chain?refresh=1")[2])
    assert first["status"] == "OK"
    cached = json.loads(get(base, "/api/runs/run-01/chain")[2])
    assert cached["checked_at"] == first["checked_at"]  # no second verify_chain


# -- panels ---------------------------------------------------------------
def test_now_panel_maps_the_expected_action():
    payload = data.run_payload("nano-todo", root=EXAMPLE)
    assert payload["now"]["expected"] == "активной стадии нет"
    assert payload["now"]["last_event"]["event_type"] == "GATE_DECISION"


def test_tasks_panel_carries_the_state_fields(served):
    base, _root, run_dir = served
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    task = {
        "task_id": "TASK-001", "stage": "s4_build", "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"], "allowed_files": ["product/src/a.py", "product/src/b.py", "product/src/c.py"],
        "deps": [], "status": "review", "attempts": 2, "artifacts": [], "lease": None,
        "reject_reasons": ["тесты не запускались"],
    }
    state["tasks"] = {"TASK-001": task}
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()
    payload = json.loads(get(base, "/api/runs/run-01")[2])
    assert payload["tasks"] == [{
        "task_id": "TASK-001", "stage": "s4_build", "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"], "status": "review", "attempts": 2, "lease": None, "deps": [],
        "reject_reasons": ["тесты не запускались"],
        "allowed_files": ["product/src/a.py", "product/src/b.py", "product/src/c.py"],
        "artifacts": [],
    }]
    assert payload["now"]["task_counts"] == {"review": 1}


def test_journal_panel_is_capped_at_fifty_events(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    lines = [json.dumps({"seq": index, "event_type": "INIT", "why": f"event {index}"}) for index in range(80)]
    (run_dir / "blackbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    payload = data.run_payload("run-01", root=tmp_path)
    assert len(payload["journal"]["events"]) == 50
    assert payload["journal"]["events"][-1]["seq"] == 79


def test_usage_panel_exposes_three_groupings_and_the_budget(served):
    base, _root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        "\n".join([
            json.dumps({"stage": "s1_spec", "role": "01-smart-interviewer", "task_id": "TASK-001",
                        "tokens_in": 100, "tokens_out": 20, "tokens_total": 120, "seconds": 4.5, "usd": None}),
            json.dumps({"stage": "s1_spec", "role": "02-independent-verifier",
                        "tokens_in": 50, "tokens_out": 10, "tokens_total": 60, "seconds": 1.25, "usd": None}),
        ]) + "\n",
        encoding="utf-8",
    )
    data.clear_cache()
    usage_panel = json.loads(get(base, "/api/runs/run-01")[2])["usage"]
    assert usage_panel["totals"]["tokens"] == 180
    assert usage_panel["totals"]["seconds"] == 5.75
    assert usage_panel["totals"]["usd"] is None  # "не измерено", not zero
    assert [group["key"] for group in usage_panel["by_role"]] == ["01-smart-interviewer", "02-independent-verifier"]
    assert [group["key"] for group in usage_panel["by_task"]] == ["-", "TASK-001"]
    assert usage_panel["budget"]["tokens"] > 0


def test_trace_panel_reports_a_missing_spec_instead_of_failing(served):
    base, _root, _run = served
    payload = json.loads(get(base, "/api/runs/run-01")[2])
    assert payload["trace"]["available"] is False
    assert "spec.md" in payload["trace"]["error"]


def test_metrics_panel_has_all_nine_values_including_honest_nulls():
    payload = data.run_payload("nano-todo", root=EXAMPLE)
    metrics = payload["metrics"]
    assert {
        "first_pass_rate", "rework_rate", "escaped_defect_rate",
        "cycle_time_p50_minutes", "cycle_time_p90_minutes", "cost_per_artifact_usd",
        "top_reject_reasons", "verification_coverage", "traceability_coverage",
    } <= set(metrics)
    assert metrics["escaped_defect_rate"] is None  # "не измерено", not zero
    assert metrics["cost_per_artifact_usd"] is None
    assert metrics["first_pass_rate"] == 1.0
    assert metrics["traceability_coverage"] == 1.0


def test_metrics_panel_is_catalogued_and_visible_in_the_audit_preset():
    text = page_text()
    assert 'const PANEL_IDS = ["p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9", "p10"];' in text
    assert 'p8: { title: "Метрики", badge: "10" }' in text
    assert 'p9: { title: "Time-series", badge: "4" }' in text
    assert 'order: ["p2", "p6", "p8", "p9", "p10", "p7"]' in text
    assert "renderMetrics(data);" in text
    for label in ("первый проход", "переделки", "утекшие дефекты", "время цикла p50",
                  "время цикла p90", "цена артефакта", "частые отказы",
                  "покрытие проверкой", "покрытие трассировкой", "восстановление задач"):
        assert label in text


def test_runs_table_scrolls_inside_its_own_container():
    text = page_text()
    assert '<div class="runs-scroll"><table class="runs-table">' in text
    assert ".runs-scroll{overflow-x:auto}" in text


# -- A11: packaging, CLI, help ---------------------------------------------
def test_static_page_is_reachable_from_the_installed_package():
    from importlib import resources

    page = resources.files("factory.ui") / "static" / "index.html"
    assert page.is_file()
    assert b"<!doctype html>" in page.read_bytes()


def test_cli_ui_help_lists_the_flags():
    from factory.cli import build_parser

    args = build_parser().parse_args(["ui"])
    assert args.func.__name__ == "cmd_ui"
    assert args.ui_command == "serve"
    assert (args.runs_dir, args.host, args.port, args.open) == (None, "127.0.0.1", 8420, False)
    parsed = build_parser().parse_args(["ui", "serve", "--port", "0", "--open", "--runs-dir", "/tmp/runs"])  # noqa: S108
    assert (parsed.port, parsed.open, parsed.runs_dir) == (0, True, "/tmp/runs")  # noqa: S108


def test_cli_ui_passes_the_runs_dir_to_the_server(monkeypatch):
    from factory.cli import build_parser, cmd_ui

    seen = {}
    monkeypatch.setattr("factory.ui.server.serve", lambda **kwargs: seen.update(kwargs) or 0)
    args = build_parser().parse_args(["ui", "--runs-dir", "/tmp/factory-runs"])  # noqa: S108
    assert cmd_ui(args) == 0
    assert seen["runs_dir"] == "/tmp/factory-runs"  # noqa: S108


# -- A12: CSV and .xlsx export ---------------------------------------------
def csv_rows(body: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body.decode("utf-8-sig")), delimiter=";"))


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def test_every_csv_is_utf8_bom_semicolon_and_crlf(served):
    base, _root, _run = served
    paths = [
        "/api/export/runs.csv",
        "/api/runs/run-01/export/journal.csv",
        "/api/runs/run-01/export/tasks.csv",
        "/api/runs/run-01/export/usage.csv",
        "/api/runs/run-01/export/trace.csv",
    ]
    for path in paths:
        status, headers, body = get(base, path)
        assert status == 200, path
        assert headers["Content-Type"] == "text/csv; charset=utf-8", path
        assert headers["Content-Disposition"].startswith("attachment; filename="), path
        # Excel in a Russian locale reads Cyrillic only with the BOM and CRLF.
        assert body[:3] == b"\xef\xbb\xbf", path
        text = body[3:].decode("utf-8")
        assert text.endswith("\r\n"), path
        assert "\n" not in text.replace("\r\n", ""), path


def test_csv_filename_carries_run_dataset_and_date(served):
    base, _root, _run = served
    _status, headers, _body = get(base, "/api/runs/run-01/export/journal.csv")
    assert headers["Content-Disposition"] == f'attachment; filename="run-01-journal-{today()}.csv"'
    _status, headers, _body = get(base, "/api/export/runs.csv")
    assert headers["Content-Disposition"] == f'attachment; filename="runs-{today()}.csv"'


def test_runs_csv_has_one_row_per_run_directory(served):
    base, root, _run = served
    run_two, _state, _event = init_run("run-02", "nano", root=root)
    (run_two / "idea.md").write_text("Второй прогон\n", encoding="utf-8")
    data.clear_cache()
    status, _headers, body = get(base, "/api/export/runs.csv")
    assert status == 200
    rows = csv_rows(body)
    assert rows[0] == list(export.RUN_FIELDS)
    directories = [entry for entry in root.iterdir() if (entry / "state.json").is_file()]
    assert len(rows) - 1 == len(directories) == 2
    by_id = {row[0]: row for row in rows[1:]}
    assert by_id["run-01"][1] == "Нано-todo на stdlib"
    assert by_id["run-02"][1] == "Второй прогон"
    assert by_id["run-01"][4] == "pending"  # stage status from state.json


def test_journal_export_is_the_whole_log_not_the_tail(served):
    base, _root, run_dir = served
    lines = [json.dumps({"seq": index, "event_type": "INIT", "why": f"event {index}"}) for index in range(80)]
    (run_dir / "blackbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["event_count"] = 80
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()
    rows = csv_rows(get(base, "/api/runs/run-01/export/journal.csv")[2])
    assert rows[0] == list(export.JOURNAL_FIELDS)
    assert len(rows) - 1 == 80 == json.loads(get(base, "/api/runs/run-01")[2])["header"]["event_count"]
    # The screen still shows 50; only the file carries all 80.
    assert json.loads(get(base, "/api/runs/run-01")[2])["journal"]["limit"] == 50
    limited = csv_rows(get(base, "/api/runs/run-01/export/journal.csv?limit=7")[2])
    assert [row[0] for row in limited[1:]] == [str(index) for index in range(73, 80)]
    status, _headers, body = get(base, "/api/runs/run-01/export/journal.csv?limit=0")
    assert status == 400 and "positive integer" in json.loads(body)["error"]


def test_stages_export_has_all_thirteen_stages(served):
    base, _root, _run_dir = served
    rows = csv_rows(get(base, "/api/runs/run-01/export/stages.csv")[2])
    assert rows[0] == list(export.STAGE_FIELDS)
    assert len(rows) - 1 == 13  # header + 13 stages
    stage_ids = [row[0] for row in rows[1:]]
    assert "s_in" in stage_ids
    assert "s0_vision" in stage_ids
    assert "s9_learn" in stage_ids
    # Unknown dataset is still 404
    status, _headers, body = get(base, "/api/runs/run-01/export/nonexistent.csv")
    assert status == 404
    assert "unknown export dataset" in json.loads(body)["error"]


def test_journal_filter_hides_fail_outside_the_tail(served):
    base, _root, run_dir = served
    # Build 117 events: first 67 contain FAIL, tail 68..117 are all PASS.
    lines = []
    for index in range(1, 118):
        verdict = "FAIL" if index <= 67 else "PASS"
        stage = "s5_acceptance" if index <= 67 else "s_in"
        lines.append(json.dumps({"seq": index, "event_type": "VERIFY", "stage": stage, "verdict": {"status": verdict}}))
    (run_dir / "blackbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["event_count"] = 117
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()

    # Without filters the tail shows PASS events only.
    p = json.loads(get(base, "/api/runs/run-01")[2])
    assert p["journal"]["matched"] == 117
    assert p["journal"]["shown"] == 50
    assert all(e["verdict"] == "PASS" for e in p["journal"]["events"])

    # With verdict=FAIL the tail is the 67 FAIL events, and the count is 117 total.
    p = json.loads(get(base, "/api/runs/run-01?verdict=FAIL")[2])
    assert p["journal"]["matched"] == 67
    assert p["journal"]["shown"] == 50
    assert p["journal"]["total"] == 117
    assert all(e["verdict"] == "FAIL" for e in p["journal"]["events"])
    assert [e["seq"] for e in p["journal"]["events"]] == list(range(1, 118))[17:67]

    # With verdict=FAIL&stage=s5_acceptance the result is the same.
    p = json.loads(get(base, "/api/runs/run-01?verdict=FAIL&stage=s5_acceptance")[2])
    assert p["journal"]["matched"] == 67

    # With an unknown verdict the response is 400 with an allowed list.
    status, _headers, body = get(base, "/api/runs/run-01?verdict=NOPE")
    assert status == 400
    assert "allowed" in json.loads(body)

    # The limit applies to the filtered result.
    p = json.loads(get(base, "/api/runs/run-01?verdict=FAIL&limit=10")[2])
    assert p["journal"]["shown"] == 10
    assert len(p["journal"]["events"]) == 10

    # ETag differs between filters, and a repeat of the same filter is 304.
    etag_fail = get(base, "/api/runs/run-01?verdict=FAIL")[1]["ETag"]
    etag_all = get(base, "/api/runs/run-01")[1]["ETag"]
    assert etag_fail != etag_all
    status, _headers, _body = get(base, "/api/runs/run-01?verdict=FAIL", headers={"If-None-Match": etag_fail})
    assert status == 304
    status, _headers, _body = get(base, "/api/runs/run-01?verdict=FAIL&stage=s5_acceptance", headers={"If-None-Match": etag_fail})
    assert status == 200

    # The CSV export honors the filter and the limit.
    rows = csv_rows(get(base, "/api/runs/run-01/export/journal.csv?verdict=FAIL")[2])
    assert len(rows) - 1 == 50
    assert all(row[7] == "FAIL" for row in rows[1:])
    rows = csv_rows(get(base, "/api/runs/run-01/export/journal.csv?verdict=FAIL&limit=10")[2])
    assert len(rows) - 1 == 10
    rows = csv_rows(get(base, "/api/runs/run-01/export/journal.csv")[2])
    assert len(rows) - 1 == 117

    # The event-by-seq endpoint returns the full event.
    ev = json.loads(get(base, "/api/runs/run-01/events/35")[2])
    assert ev["seq"] == 35
    assert ev["event_type"] == "VERIFY"
    assert ev["verdict"]["status"] == "FAIL"

    # Bad seqs are rejected.
    status, _headers, _body = get(base, "/api/runs/run-01/events/abc")
    assert status == 400
    status, _headers, _body = get(base, "/api/runs/run-01/events/999999")
    assert status == 404


def test_export_escapes_formula_injection_prefixes():
    assert export._cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert export._cell("-2+3") == "'-2+3"
    assert export._cell("@mention") == "'@mention"
    assert export._cell(["=x", "y"]) == "'=x; y"
    assert export._cell("plain") == "plain"
    assert export._cell(42) == 42
    assert export._cell(None) == ""


def test_usage_export_matches_the_usage_report(served):
    base, root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        "\n".join(
            [
                json.dumps({"stage": "s1_spec", "role": "01-smart-interviewer", "task_id": "TASK-001",
                            "tokens_in": 100, "tokens_out": 20, "tokens_total": 120, "seconds": 4.5, "usd": None}),
                json.dumps({"stage": "s1_spec", "role": "02-independent-verifier",
                            "tokens_in": 50, "tokens_out": 10, "tokens_total": 60, "seconds": 1.25, "usd": None}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    data.clear_cache()
    for query, grouping in (("", "stage"), ("?by=role", "role"), ("?by=task", "task")):
        status, _headers, body = get(base, f"/api/runs/run-01/export/usage.csv{query}")
        assert status == 200
        rows = csv_rows(body)
        assert rows[0] == list(export.USAGE_FIELDS)
        report, _warning = build_usage_report("run-01", group_by=grouping, root=root)
        expected = [
            [export._cell(group["key"])]
            + [export._cell("" if group[name] is None else str(group[name])) for name in export.USAGE_FIELDS[1:]]
            for group in report["groups"]
        ]
        assert rows[1:] == expected, grouping
    status, _headers, body = get(base, "/api/runs/run-01/export/usage.csv?by=nope")
    assert status == 400
    assert "unknown usage grouping" in json.loads(body)["error"]


def test_tasks_export_has_one_row_per_task_with_joined_lists(served):
    base, _root, run_dir = served
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["tasks"] = {
        "TASK-001": {
            "task_id": "TASK-001", "stage": "s4_build", "owner": "12-fullstack-developer",
            "reqs": ["REQ-001", "REQ-002"], "allowed_files": ["product/src/a.py", "product/src/b.py"],
            "deps": [], "status": "review", "attempts": 2, "artifacts": [], "lease": None,
            "reject_reasons": ["тесты не запускались"],
        }
    }
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()
    rows = csv_rows(get(base, "/api/runs/run-01/export/tasks.csv")[2])
    assert rows[0] == list(export.TASK_FIELDS)
    assert len(rows) == 2
    row = dict(zip(rows[0], rows[1], strict=False))
    assert row["reqs"] == "REQ-001; REQ-002"
    assert row["allowed_files"] == "product/src/a.py; product/src/b.py"
    assert row["deps"] == ""  # null, not the word "none"
    assert row["reject_reasons"] == "тесты не запускались"


def test_trace_export_has_one_row_per_requirement():
    payload = data.run_payload("nano-todo", root=EXAMPLE)
    fields, rows = export.trace_table(payload)
    assert fields == export.TRACE_FIELDS
    assert len(rows) == payload["trace"]["total"] == 3
    parsed = csv_rows(export.csv_bytes(fields, rows))
    assert parsed[0] == list(fields)
    assert [row[0] for row in parsed[1:]] == [row["req"] for row in rows]


def test_trace_export_without_a_spec_is_a_header_only_csv(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/export/trace.csv")
    assert status == 200
    assert csv_rows(body) == [list(export.TRACE_FIELDS)]


def test_workbook_has_six_sheets_and_the_csv_headers(served):
    openpyxl = pytest.importorskip("openpyxl")
    base, _root, _run = served
    status, headers, body = get(base, "/api/runs/run-01/export.xlsx")
    assert status == 200
    assert headers["Content-Type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert headers["Content-Disposition"] == f'attachment; filename="run-01-{today()}.xlsx"'
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book.sheetnames == ["Прогон", "Стадии", "Задачи", "Журнал", "Расход", "Трассировка"]
    for sheet, fields in (
        ("Прогон", export.RUN_FIELDS),
        ("Стадии", export.STAGE_FIELDS),
        ("Задачи", export.TASK_FIELDS),
        ("Журнал", export.JOURNAL_FIELDS),
        ("Расход", export.USAGE_FIELDS),
        ("Трассировка", export.TRACE_FIELDS),
    ):
        assert [cell.value for cell in book[sheet][1]] == list(fields), sheet
        assert book[sheet].freeze_panes == "A2", sheet
    # A null is an empty cell, not the string "None".
    journal = {cell.value: book["Журнал"].cell(row=2, column=index).value for index, cell in enumerate(book["Журнал"][1], 1)}
    assert journal["task_id"] is None


def test_xlsx_without_openpyxl_is_501_with_the_extra_name(served, monkeypatch):
    base, _root, _run = served
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    status, headers, body = get(base, "/api/runs/run-01/export.xlsx")
    assert status == 501
    assert headers["Content-Type"].startswith("application/json")
    assert "autonomous-sw-factory[xlsx]" in json.loads(body)["error"]


def test_exports_leave_the_run_byte_identical(served):
    base, _root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(json.dumps({"stage": "s1_spec", "tokens_total": 10, "seconds": 1.5}) + "\n", encoding="utf-8")
    data.clear_cache()
    watched = [run_dir / "state.json", run_dir / "blackbox.jsonl", usage]

    def digest():
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in watched}

    before = digest()
    for _ in range(2):
        for path in (
            "/api/export/runs.csv",
            "/api/runs/run-01/export/journal.csv",
            "/api/runs/run-01/export/tasks.csv",
            "/api/runs/run-01/export/usage.csv",
            "/api/runs/run-01/export/trace.csv",
        ):
            assert get(base, path)[0] == 200, path
        # The CI `build` job has no openpyxl: a 501 must not touch the run either.
        assert get(base, "/api/runs/run-01/export.xlsx")[0] in (200, 501)
    assert digest() == before


def test_export_is_one_icon_menu_in_the_header():
    text = page_text()
    assert text.count('id="menu-export"') == 1
    assert 'aria-label="Экспорт ▾"' in text
    assert text.count('id="btn-export"') == 1
    for dataset in ("journal", "tasks", "usage", "trace", "xlsx", "runs"):
        assert f'data-export="{dataset}"' in text
    # The icon keeps the bar on one line: no text button next to it.
    assert ".btn.icon{width:28px;height:28px" in text


# -- A13: compare endpoint --------------------------------------------------
def test_compare_requires_both_params(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare")
    assert status == 400
    assert "both 'a' and 'b'" in json.loads(body)["error"]
    status, _headers, body = get(base, "/api/compare?a=run-01")
    assert status == 400
    status, _headers, body = get(base, "/api/compare?b=run-01")
    assert status == 400


def test_compare_same_run_returns_400(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare?a=run-01&b=run-01")
    assert status == 400
    assert "differ" in json.loads(body)["error"]


def test_compare_unknown_run_returns_404(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare?a=run-01&b=nonexistent")
    assert status == 404


def test_compare_returns_deltas(served):
    base, root, _run = served
    # Create a second run with some data
    run2_dir, _state2, _event2 = init_run("run-02", "nano", root=root)
    (run2_dir / "idea.md").write_text("Второй прогон\n", encoding="utf-8")
    # Add some usage data to both runs
    for run_id in ("run-01", "run-02"):
        usage = root / run_id / "runtime" / "usage.jsonl"
        usage.parent.mkdir(parents=True, exist_ok=True)
        usage.write_text(
            json.dumps({
                "stage": "s1_spec",
                "role": "01-smart-interviewer",
                "task_id": "TASK-001",
                "tokens_in": 100,
                "tokens_out": 20,
                "tokens_total": 120,
                "seconds": 4.5,
                "usd": None,
            }) + "\n",
            encoding="utf-8",
        )
    data.clear_cache()

    status, headers, body = get(base, "/api/compare?a=run-01&b=run-02")
    assert status == 200
    payload = json.loads(body)
    assert payload["a"]["run_id"] == "run-01"
    assert payload["b"]["run_id"] == "run-02"
    assert "metrics" in payload
    assert "stages" in payload
    assert "trace" in payload
    assert "totals" in payload
    # ETag should be present
    assert headers.get("ETag")

    # 304 on repeat with same ETag
    etag = headers["ETag"]
    status, _headers, _body = get(base, "/api/compare?a=run-01&b=run-02", headers={"If-None-Match": etag})
    assert status == 304


def test_compare_ui_elements_in_page():
    text = page_text()
    # Compare view section
    assert 'id="view-compare"' in text
    assert 'id="c-title"' in text
    assert 'id="c-metrics-body"' in text
    assert 'id="c-totals-body"' in text
    assert 'id="c-stages-body"' in text
    assert 'id="c-trace-body"' in text
    assert 'id="c-back"' in text
    assert 'id="c-pause"' in text
    assert 'id="c-dot"' in text
    assert 'id="c-live"' in text
    # Compare button in runs view
    assert 'id="btn-compare"' in text
    # Checkbox class for selection
    assert 'class="compare-checkbox"' in text
    # Delta badge function
    assert "function deltaBadge" in text
    assert "loadCompare" in text
    assert "renderCompare" in text


# -- M3: timeseries ---------------------------------------------------------
def test_timeseries_endpoint_requires_metrics_param(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/timeseries")
    assert status == 400
    assert "metrics parameter is required" in json.loads(body)["error"]
    assert "allowed" in json.loads(body)


def test_timeseries_endpoint_rejects_unknown_metric(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/timeseries?metrics=unknown")
    assert status == 400
    assert "unknown metric" in json.loads(body)["error"]


def test_timeseries_endpoint_rejects_unknown_bucket(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=unknown")
    assert status == 400
    assert "unknown bucket" in json.loads(body)["error"]


def test_timeseries_endpoint_returns_404_for_unknown_run(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/no-such-run/timeseries?metrics=tokens")
    assert status == 404


def test_timeseries_endpoint_returns_points(served):
    base, root, run_dir = served
    # Add some usage data
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        "\n".join([
            json.dumps({"stage": "s1_spec", "role": "01-smart-interviewer", "task_id": "TASK-001",
                        "tokens_total": 100, "seconds": 4.5, "usd": 0.001, "api_calls": 1}),
            json.dumps({"stage": "s2_architecture", "role": "02-independent-verifier",
                        "tokens_total": 50, "seconds": 2.0, "usd": 0.0005, "api_calls": 1}),
        ]) + "\n",
        encoding="utf-8",
    )
    # Add journal events for stages
    journal = run_dir / "blackbox.jsonl"
    events = [
        {"seq": 1, "event_type": "INIT", "stage": "s_in", "timestamp_utc": "2024-01-01T00:00:00Z"},
        {"seq": 2, "event_type": "STAGE_RESET", "stage": "s1_spec", "timestamp_utc": "2024-01-01T00:01:00Z"},
        {"seq": 3, "event_type": "STAGE_RESET", "stage": "s2_architecture", "timestamp_utc": "2024-01-01T00:02:00Z"},
    ]
    journal.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["event_count"] = 3
    state["last_event_hash"] = "abc"
    state["updated_at"] = "2024-01-01T00:02:00Z"
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()

    status, headers, body = get(base, "/api/runs/run-01/timeseries?metrics=tokens,seconds&bucket=stage")
    assert status == 200
    payload = json.loads(body)
    assert "points" in payload
    assert "metrics" in payload
    assert "bucket" in payload
    assert payload["bucket"] == "stage"
    assert set(payload["metrics"]) == {"tokens", "seconds"}
    # Should have points for each stage with tokens/seconds
    points = payload["points"]
    assert len(points) > 0
    for p in points:
        assert "t" in p
        assert "stage" in p
        assert "metric" in p
        assert "value" in p
    # ETag should be present
    assert headers.get("ETag")


def test_timeseries_etag_304(served):
    base, _root, _run = served
    status, headers, _body = get(base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage")
    assert status == 200
    etag = headers["ETag"]
    # Repeat with same ETag
    status, _headers, _body = get(base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage", headers={"If-None-Match": etag})
    assert status == 304


def test_timeseries_bucket_event(served):
    base, root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        json.dumps({"stage": "s1_spec", "tokens_total": 100, "seconds": 4.5, "api_calls": 1}) + "\n",
        encoding="utf-8",
    )
    journal = run_dir / "blackbox.jsonl"
    events = [
        {"seq": 1, "event_type": "INIT", "stage": "s_in", "timestamp_utc": "2024-01-01T00:00:00Z"},
        {"seq": 2, "event_type": "STAGE_RESET", "stage": "s1_spec", "timestamp_utc": "2024-01-01T00:01:00Z"},
    ]
    journal.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["event_count"] = 2
    state["last_event_hash"] = "abc"
    state["updated_at"] = "2024-01-01T00:01:00Z"
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    data.clear_cache()

    status, _headers, body = get(base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=event")
    assert status == 200
    payload = json.loads(body)
    assert payload["bucket"] == "event"
    # Should have one point per event
    assert len(payload["points"]) >= 1


def test_timeseries_bucket_minute(served):
    base, root, run_dir = served
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        json.dumps({"stage": "s1_spec", "tokens_total": 100, "seconds": 4.5, "timestamp_utc": "2024-01-01T00:00:30Z", "api_calls": 1}) + "\n",
        encoding="utf-8",
    )
    data.clear_cache()

    status, _headers, body = get(base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=minute")
    assert status == 200
    payload = json.loads(body)
    assert payload["bucket"] == "minute"


def test_timeseries_panel_in_page():
    text = page_text()
    # Panel p9 should be in PANEL_IDS and META
    assert 'const PANEL_IDS = ["p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9", "p10"];' in text
    assert 'p9: { title: "Time-series", badge: "4" }' in text
    # renderTimeseries function should exist
    assert "function renderTimeseries" in text
    assert "function drawChart" in text
    # Canvas element should be created
    assert "id=\"ts-chart\"" in text
    # Tabs for metrics
    for label in ("Токены", "Секунды", "USD", "API-вызовов"):
        assert label in text
    # Bucket selector
    assert 'id="ts-bucket"' in text


# -- M3: compare timeseries ---------------------------------------------------
def test_compare_timeseries_requires_both_params(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare/timeseries")
    assert status == 400
    assert "both 'a' and 'b'" in json.loads(body)["error"]
    status, _headers, _body = get(base, "/api/compare/timeseries?a=run-01")
    assert status == 400
    status, _headers, _body = get(base, "/api/compare/timeseries?b=run-01")
    assert status == 400


def test_compare_timeseries_same_run_returns_400(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare/timeseries?a=run-01&b=run-01&metrics=tokens")
    assert status == 400
    assert "differ" in json.loads(body)["error"]


def test_compare_timeseries_requires_metrics(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    status, _headers, body = get(base, "/api/compare/timeseries?a=run-01&b=run-02")
    assert status == 400
    payload = json.loads(body)
    assert "metrics parameter is required" in payload["error"]
    assert payload["allowed"]


def test_compare_timeseries_rejects_unknown_metric(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    status, _headers, body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=bogus")
    assert status == 400
    payload = json.loads(body)
    assert "unknown metric" in payload["error"]
    assert payload["allowed"]


def test_compare_timeseries_rejects_unknown_bucket(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    status, _headers, body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens&bucket=bogus")
    assert status == 400
    payload = json.loads(body)
    assert "unknown bucket" in payload["error"]
    assert payload["allowed"]


def test_compare_timeseries_unknown_run_returns_404(served):
    base, _root, _run = served
    status, _headers, _body = get(base, "/api/compare/timeseries?a=run-01&b=nope&metrics=tokens")
    assert status == 404
    status, _headers, _body = get(base, "/api/compare/timeseries?a=nope&b=run-01&metrics=tokens")
    assert status == 404


def _seed_stage_series(root, run_dir, suffix):
    """Two stages of usage + journal so bucket=stage yields points."""
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_text(
        "\n".join([
            json.dumps({"stage": "s1_spec", "role": "01-smart-interviewer",
                        "tokens_total": 100, "seconds": 4.5, "usd": 0.001, "api_calls": 1}),
            json.dumps({"stage": "s2_architecture", "role": "02-independent-verifier",
                        "tokens_total": 50, "seconds": 2.0, "usd": 0.0005, "api_calls": 1}),
        ]) + "\n",
        encoding="utf-8",
    )
    journal = run_dir / "blackbox.jsonl"
    events = [
        {"seq": 1, "event_type": "INIT", "stage": "s_in", "timestamp_utc": "2024-01-01T00:00:00Z"},
        {"seq": 2, "event_type": "STAGE_RESET", "stage": "s1_spec", "timestamp_utc": "2024-01-01T00:01:00Z"},
        {"seq": 3, "event_type": "STAGE_RESET", "stage": "s2_architecture", "timestamp_utc": "2024-01-01T00:02:00Z"},
    ]
    journal.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    state["event_count"] = 3
    state["last_event_hash"] = "abc" + suffix
    state["updated_at"] = "2024-01-01T00:02:00Z"
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")


def test_compare_timeseries_returns_both_series(served):
    base, root, run_dir = served
    _seed_stage_series(root, run_dir, "a")
    run2_dir, _state2, _event2 = init_run("run-02", "nano", root=root)
    _seed_stage_series(root, run2_dir, "b")
    data.clear_cache()

    status, headers, body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens,seconds&bucket=stage")
    assert status == 200
    payload = json.loads(body)
    assert payload["a"]["run_id"] == "run-01"
    assert payload["b"]["run_id"] == "run-02"
    assert payload["bucket"] == "stage"
    assert set(payload["metrics"]) == {"tokens", "seconds"}
    for side in ("a", "b"):
        assert payload[side]["points"], f"side {side} has no points"
        for p in payload[side]["points"]:
            assert "t" in p
            assert "stage" in p
            assert "metric" in p
            assert "value" in p
    assert headers.get("ETag")

    status, _headers, _body = get(
        base,
        "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens,seconds&bucket=stage",
        headers={"If-None-Match": headers["ETag"]},
    )
    assert status == 304


def test_compare_timeseries_etag_changes_with_bucket_and_metrics(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    _status, headers, _body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens&bucket=stage")
    etag_stage = headers["ETag"]
    _status, headers, _body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens&bucket=event")
    etag_event = headers["ETag"]
    _status, headers, _body = get(base, "/api/compare/timeseries?a=run-01&b=run-02&metrics=usd&bucket=stage")
    etag_usd = headers["ETag"]
    assert etag_stage != etag_event
    assert etag_stage != etag_usd


def test_compare_timeseries_ui_elements_in_page():
    text = page_text()
    assert 'id="c-ts-body"' in text
    assert 'data-panel="cp5"' in text
    assert "/api/compare/timeseries" in text
    assert "function loadCompareTimeseries" in text
    assert "function renderCompareTimeseries" in text
    assert "CMP_SERIES_COLORS" in text


# -- M4: compare artifact -------------------------------------------------------
def test_compare_artifact_requires_both_params(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/compare/artifact")
    assert status == 400
    assert "both 'a' and 'b'" in json.loads(body)["error"]
    status, _headers, _body = get(base, "/api/compare/artifact?a=run-01")
    assert status == 400
    status, _headers, _body = get(base, "/api/compare/artifact?b=run-01")
    assert status == 400


def test_compare_artifact_same_run_returns_400(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    status, _headers, body = get(base, "/api/compare/artifact?a=run-01&b=run-01&name=spec")
    assert status == 400
    assert "differ" in json.loads(body)["error"]


def test_compare_artifact_rejects_unknown_name(served):
    base, root, _run = served
    init_run("run-02", "nano", root=root)
    status, _headers, body = get(base, "/api/compare/artifact?a=run-01&b=run-02&name=bogus")
    assert status == 400
    payload = json.loads(body)
    assert "unknown artifact name" in payload["error"]
    assert payload["allowed"] == ["spec", "acceptance", "plan"]


def test_compare_artifact_unknown_run_returns_404(served):
    base, _root, _run = served
    status, _headers, _body = get(base, "/api/compare/artifact?a=run-01&b=nope&name=spec")
    assert status == 404
    status, _headers, _body = get(base, "/api/compare/artifact?a=nope&b=run-01&name=spec")
    assert status == 404


def _seed_artifact(root, run_dir, name, content):
    artifact = run_dir / "artifacts" / f"{name}.md"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(content, encoding="utf-8")


def test_compare_artifact_returns_diff(served):
    base, root, run_dir = served
    _seed_artifact(root, run_dir, "spec", "# Spec A\n\nLine 1\nLine 2\n")
    run2_dir, _state2, _event2 = init_run("run-02", "nano", root=root)
    _seed_artifact(root, run2_dir, "spec", "# Spec B\n\nLine 1\nLine 2 modified\nLine 3\n")
    data.clear_cache()

    status, headers, body = get(base, "/api/compare/artifact?a=run-01&b=run-02&name=spec")
    assert status == 200
    payload = json.loads(body)
    assert payload["name"] == "spec"
    assert payload["a"]["run_id"] == "run-01"
    assert payload["a"]["present"] is True
    assert payload["b"]["run_id"] == "run-02"
    assert payload["b"]["present"] is True
    assert headers.get("ETag")

    # Check rows structure
    rows = payload["rows"]
    assert rows, "should have diff rows"
    tags = [r["tag"] for r in rows]
    assert "equal" in tags
    assert "delete" in tags or "insert" in tags or "replace" in tags

    # 304 on repeated request
    status, _headers, _body = get(
        base,
        "/api/compare/artifact?a=run-01&b=run-02&name=spec",
        headers={"If-None-Match": headers["ETag"]},
    )
    assert status == 304


def test_compare_artifact_missing_one_side(served):
    base, root, run_dir = served
    # run-01 has no spec.md
    run2_dir, _state2, _event2 = init_run("run-02", "nano", root=root)
    _seed_artifact(root, run2_dir, "spec", "# Spec B\n\nOnly in B\n")
    data.clear_cache()

    status, _headers, body = get(base, "/api/compare/artifact?a=run-01&b=run-02&name=spec")
    assert status == 200
    payload = json.loads(body)
    assert payload["a"]["present"] is False
    assert payload["a"]["lines"] is None
    assert payload["b"]["present"] is True
    assert payload["b"]["lines"] is not None
    # Rows should show all inserts (from B perspective)
    for row in payload["rows"]:
        assert row["tag"] in ("insert", "equal")


def test_compare_artifact_etag_changes_with_name(served):
    base, root, run_dir = served
    _seed_artifact(root, run_dir, "spec", "# Spec A\n")
    _seed_artifact(root, run_dir, "acceptance", "# Accept A\n")
    run2_dir, _state2, _event2 = init_run("run-02", "nano", root=root)
    _seed_artifact(root, run2_dir, "spec", "# Spec B\n")
    _seed_artifact(root, run2_dir, "acceptance", "# Accept B\n")
    data.clear_cache()
    _status, headers, _body = get(base, "/api/compare/artifact?a=run-01&b=run-02&name=spec")
    etag_spec = headers["ETag"]
    _status, headers, _body = get(base, "/api/compare/artifact?a=run-01&b=run-02&name=acceptance")
    etag_acc = headers["ETag"]
    assert etag_spec != etag_acc


def test_compare_artifact_ui_elements_in_page():
    text = page_text()
    assert 'id="c-artifacts-body"' in text
    assert 'data-panel="cp6"' in text
    assert "/api/compare/artifact" in text
    assert "function loadCompareArtifacts" in text
    assert "function renderCompareArtifacts" in text
    assert "ARTIFACT_NAMES" in text


# -- SSE /events/stream -------------------------------------------------------
def read_sse_frame(response, timeout: float = 10.0) -> dict[str, str]:
    """Read one SSE frame (fields until a blank line), skipping comments."""
    frame: dict[str, str] = {}
    data_lines: list[str] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = response.readline()
        if not line:
            break
        line = line.decode("utf-8").rstrip("\r\n")
        if not line:
            if frame or data_lines:
                break
            continue
        if line.startswith(":"):
            continue  # heartbeat / comment
        field, _, value = line.partition(": ")
        if field == "data":
            data_lines.append(value)
        else:
            frame[field] = value
    if data_lines:
        frame["data"] = "\n".join(data_lines)
    return frame


def test_read_events_from_leaves_a_partial_line_for_the_next_call(tmp_path):
    journal = tmp_path / "blackbox.jsonl"
    journal.write_text(
        json.dumps({"seq": 1, "event_type": "ONE"}) + "\n" + '{"seq": 2, "even',
        encoding="utf-8",
    )
    events, offset = data.read_events_from(journal, 0)
    assert [event["seq"] for event in events] == [1]
    # The writer finishes the line; the next read resumes where we stopped.
    with journal.open("a", encoding="utf-8") as handle:
        handle.write('t_type": "TWO"}\n')
    events, _offset = data.read_events_from(journal, offset)
    assert [event["seq"] for event in events] == [2]


def test_read_events_from_recovers_from_truncation(tmp_path):
    journal = tmp_path / "blackbox.jsonl"
    journal.write_text(json.dumps({"seq": 1, "event_type": "A_LONGER_FIRST_LINE"}) + "\n", encoding="utf-8")
    _events, offset = data.read_events_from(journal, 0)
    journal.write_text(json.dumps({"seq": 5}) + "\n", encoding="utf-8")  # shorter file
    events, _offset = data.read_events_from(journal, offset)
    assert [event["seq"] for event in events] == [5]


def test_read_events_from_raises_on_a_corrupt_complete_line(tmp_path):
    journal = tmp_path / "blackbox.jsonl"
    journal.write_text("not json\n", encoding="utf-8")
    with pytest.raises(FactoryError):
        data.read_events_from(journal, 0)


def test_events_stream_unknown_run_is_404(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/nope/events/stream")
    assert status == 404
    assert json.loads(body)["error"]


def test_events_stream_rejects_bad_from_seq(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/events/stream?from_seq=abc")
    assert status == 400
    assert "from_seq" in json.loads(body)["error"]
    status, _headers, body = get(base, "/api/runs/run-01/events/stream?from_seq=-1")
    assert status == 400


def test_events_stream_replays_journal_from_seq_zero(served):
    base, _root, _run = served
    request = urllib.request.Request(base + "/api/runs/run-01/events/stream?from_seq=0")  # noqa: S310
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        assert response.headers["Content-Type"].startswith("text/event-stream")
        frame = read_sse_frame(response)
    assert frame["id"] == "1"
    assert json.loads(frame["data"])["seq"] == 1


def test_events_stream_default_sends_only_new_appends(served):
    base, root, _run = served
    request = urllib.request.Request(base + "/api/runs/run-01/events/stream")  # noqa: S310
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        time.sleep(0.5)  # let the handler open the stream before the append
        with (root / "run-01" / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"seq": 42, "event_type": "APPENDED", "why": "live"}) + "\n")
        frame = read_sse_frame(response)
    # The pre-existing seq 1 is skipped: the first frame is the live append.
    assert frame["id"] == "42"
    assert json.loads(frame["data"])["event_type"] == "APPENDED"


def test_events_stream_resumes_with_last_event_id(served):
    base, root, _run = served
    with (root / "run-01" / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"seq": 2, "event_type": "SECOND"}) + "\n")
    request = urllib.request.Request(  # noqa: S310
        base + "/api/runs/run-01/events/stream", headers={"Last-Event-ID": "1"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        frame = read_sse_frame(response)
    assert frame["id"] == "2"
    assert json.loads(frame["data"])["event_type"] == "SECOND"


def test_events_stream_refuses_when_the_connection_cap_is_reached(tmp_path):
    from factory.ui import server as ui_server

    init_run("run-01", "nano", root=tmp_path)
    data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with httpd.sse_lock:
            httpd.sse_active = ui_server.SSE_MAX_CONNECTIONS
        status, _headers, body = get(base, "/api/runs/run-01/events/stream?from_seq=0")
        assert status == 503
        assert "too many" in json.loads(body)["error"]

        with httpd.sse_lock:
            httpd.sse_active = 0
        request = urllib.request.Request(  # noqa: S310
            base + "/api/runs/run-01/events/stream?from_seq=0"
        )
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            assert response.headers["Content-Type"].startswith("text/event-stream")
            read_sse_frame(response)
            assert httpd.sse_active == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        data.clear_cache()


def test_run_view_opens_an_event_stream_and_keeps_polling_as_the_data_path():
    text = page_text()
    assert "EventSource" in text
    assert "/events/stream" in text
    assert "startEventStream();" in text
    assert "const POLL_MS = 2000;" in text  # SSE несёт события в журнал и пинает ранний poll


# -- UX: тема, шорткаты, виртуализация журнала ------------------------------
def test_theme_switcher_in_every_header_and_light_overrides_are_color_only():
    text = page_text()
    assert text.count("data-theme-toggle") >= 3  # прогоны, прогон, сравнение
    assert 'const THEME_KEY = "ftcs.theme.v1";' in text
    assert "prefers-color-scheme: light" in text
    assert "document.documentElement.dataset.theme" in text
    assert '[data-theme="light"]{' in text
    assert "--bg:#f3f5f9" in text
    # Светлая тема переопределяет только цвета: ни размеров, ни шрифтов в блоке.
    light_block = text.split('[data-theme="light"]{', 1)[1].split("}", 1)[0]
    assert "radius" not in light_block and "font" not in light_block


def test_keyboard_shortcuts_are_global_and_skip_inputs():
    text = page_text()
    assert 'id="help"' in text
    assert 'ev.target.closest("input,select,textarea,[contenteditable]")' in text
    for key in ('ev.key === "j"', 'ev.key === "g"', 'ev.key === "G"', 'ev.key === "r"',
                'ev.key === "/"', 'ev.key === "?"', 'ev.key === "Enter"', 'ev.key === "Escape"'):
        assert key in text, key
    assert "showDrawerEvent(jSel)" in text
    assert 'id="runs-q"' in text
    assert 'id="p7-filter-text"' in text  # поиск-альтернатива Ctrl+F поверх виртуализации


def test_journal_is_virtualized_and_fed_by_sse_replay():
    text = page_text()
    assert "const J_OVER = 50;" in text
    assert 'class="p7-scroll"' in text
    assert 'class="vsp" aria-hidden="true"' in text  # распорки держат высоту скроллбара
    assert "/events/stream?from_seq=0" in text       # полный реплей журнала в клиентское хранилище
    assert "function renderJournalWindow()" in text


def test_the_payload_cache_evicts_the_oldest_entry():
    """Долгоживущий дашборд открывает много прогонов: словарь не должен расти без предела."""
    data.clear_cache()
    for index in range(data._CACHE_MAX_SIZE + 3):
        assert data._cached(f"key:{index}", index, lambda index=index: index) == index
    assert len(data._cache) == data._CACHE_MAX_SIZE
    assert "key:0" not in data._cache
    assert f"key:{data._CACHE_MAX_SIZE + 2}" in data._cache


def test_a_cache_hit_moves_the_entry_out_of_the_eviction_order():
    data.clear_cache()
    assert data._cached("keep", "sig", lambda: "value") == "value"
    for index in range(data._CACHE_MAX_SIZE - 1):
        data._cached(f"filler:{index}", index, lambda index=index: index)
    # The cache is full and "keep" is the oldest entry; a hit makes it the newest.
    assert data._cached("keep", "sig", lambda: "produced again") == "value"
    data._cached("new", "sig", lambda: "new")
    assert "keep" in data._cache
    assert "filler:0" not in data._cache


# -- Security: static allowlist + Host guard (C-1) ---------------------------
def raw_get(base, path, host=None, *, send_host=True):
    """GET via http.client so the test controls the Host header exactly."""
    split = urllib.parse.urlsplit(base)
    connection = http.client.HTTPConnection(split.hostname, split.port, timeout=10)
    try:
        if not send_host:
            connection.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
            connection.endheaders()
        elif host is None:
            connection.request("GET", path)
        else:
            connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_static_serves_exactly_the_shipped_files(served):
    base, _root, _run = served
    expected_types = {
        "app.js": "application/javascript",
        "styles.css": "text/css",
    }
    for name, content_type in expected_types.items():
        status, headers, body = get(base, f"/static/{name}")
        assert status == 200, name
        assert headers["Content-Type"].startswith(content_type), name
        assert body == (ROOT / "factory" / "ui" / "static" / name).read_bytes(), name
    # The page itself is only served through `/` so CSP and the fresh nonce
    # are always applied.
    status, headers, body = get(base, "/static/index.html")
    assert status == 404
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(body)["error"]


def test_static_traversal_and_unknown_names_are_404(served):
    base, _root, _run = served
    attempts = [
        "/static/../server.py",
        "/static/../../credential_proxy.py",
        "/static//etc/passwd",
        "/static/%2e%2e%2fserver.py",
        "/static/..%2fserver.py",
        "/static/%2e%2e/server.py",
        "/static/..%5cserver.py",
        "/static/server.py",
        "/static/app.js/extra",
        "/static/APP.JS",
        "/static/",
        "/static/no-such-file.js",
    ]
    for path in attempts:
        status, headers, body = get(base, path)
        assert status == 404, path
        assert headers["Content-Type"].startswith("application/json"), path
        assert json.loads(body)["error"], path
        # Nothing from outside the static directory may leak in the body.
        assert b"root:" not in body, path
        assert b"DashboardHandler" not in body, path
        assert b"Read-only HTTP server" not in body, path


def test_static_path_allowlist_and_symlink_containment(tmp_path, monkeypatch):
    from factory.ui import server as ui_server

    assert ui_server._static_path("../server.py") is None
    assert ui_server._static_path("/etc/passwd") is None
    assert ui_server._static_path("nope.js") is None
    shipped = ui_server._static_path("app.js")
    assert shipped is not None and shipped.name == "app.js"

    # Defense in depth: an allowlisted name that symlinks outside is refused.
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    try:
        (static_dir / "app.js").symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    (static_dir / "styles.css").write_text("body{}", encoding="utf-8")
    monkeypatch.setattr(ui_server, "_static_dir", lambda: static_dir)
    assert ui_server._static_path("app.js") is None
    inside = ui_server._static_path("styles.css")
    assert inside is not None and inside.read_text(encoding="utf-8") == "body{}"


def test_foreign_host_is_refused_on_every_route(served):
    base, _root, _run = served
    # The SSE route is in the list: the guard runs before routing, so a
    # rebound name gets a 403 JSON, never an open event stream.
    for path in ("/", "/health", "/api/runs", "/static/app.js",
                 "/api/runs/run-01/events/stream"):
        status, _headers, body = get(base, path, {"Host": "evil.example.com"})
        assert status == 403, path
        assert json.loads(body)["error"], path
    for host in ("evil.example.com:8420", "localhost.evil.example.com",
                 "127.0.0.1.evil.example.com"):
        status, _headers, _body = get(base, "/api/runs", {"Host": host})
        assert status == 403, host


def test_loopback_hosts_are_allowed(served):
    base, _root, _run = served
    port = urllib.parse.urlsplit(base).port
    for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}",
                 "127.0.0.1", "localhost", f"[::1]:{port}"):
        status, _headers, _body = get(base, "/api/runs", {"Host": host})
        assert status == 200, host
    # An unbracketed IPv6 literal and a missing Host header need raw control.
    status, _headers, _body = raw_get(base, "/api/runs", host="::1")
    assert status == 200
    status, _headers, _body = raw_get(base, "/api/runs", send_host=False)
    assert status == 403


def test_allowed_host_unit_rules():
    from factory.ui.server import _allowed_host

    assert _allowed_host(None, "127.0.0.1") is False
    assert _allowed_host("", "127.0.0.1") is False
    assert _allowed_host("[::1", "127.0.0.1") is False
    assert _allowed_host("[::1]evil", "127.0.0.1") is False
    assert _allowed_host("localhost.:8420", "127.0.0.1") is True
    assert _allowed_host("user@localhost:8420", "127.0.0.1") is False
    # A concrete bound host is allowed; a wildcard bind adds nothing.
    assert _allowed_host("192.168.1.10:8420", "192.168.1.10") is True
    assert _allowed_host("192.168.1.10:8420", "0.0.0.0") is False  # noqa: S104
    assert _allowed_host("dashboard.local:8420", "dashboard.local") is True
    assert _allowed_host("dashboard.local:8420", "::") is False
    assert _allowed_host("[::1]:8420", "::") is True  # loopback always allowed


def test_make_server_records_the_bound_host(tmp_path):
    httpd = make_server(runs_dir=tmp_path, host="127.0.0.1", port=0)
    try:
        assert httpd.bound_host == "127.0.0.1"
    finally:
        httpd.server_close()

