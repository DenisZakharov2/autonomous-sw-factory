"""Wave 4 code-review regressions: web UI, GitHub import, eval, reliability, RAG, ops."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

import factory.eval as eval_module
import factory.retrieval as retrieval
from factory.config import ConfigError
from factory.engine import init_run
from factory.errors import FactoryError, JournalError, RunError
from factory.eval import _parse_test_count, _run_checks, _seed_into, load_case
from factory.gh_import import fetch_gh_issues, import_issues, task_id_for_issue
from factory.knowledge import parse_lessons, search_lessons
from factory.reliability import reliability_check
from factory.runtime.fake import FakeExecutor
from factory.runtime.usage import UsageLedger
from factory.state import load_state, save_state
from factory.ui import data, export
from factory.ui.server import make_server

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "eval" / "cases"
JS = ROOT / "factory" / "ui" / "static" / "app.js"
CI = ROOT / ".github" / "workflows" / "ci.yml"
COMPOSE = ROOT / "docker-compose.yml"


@pytest.fixture()
def served(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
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


def get(base: str, path: str, headers: dict[str, str] | None = None):
    request = urllib.request.Request(base + path, headers=headers or {})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _js_section(start: str, end: str) -> str:
    text = JS.read_text(encoding="utf-8")
    return text[text.index(start) : text.index(end)]


# -- UI-01: dashboard wiring ------------------------------------------------


def test_app_js_wires_runs_and_compare_views_separately():
    wiring = _js_section("function runsWiring()", "function editionWiring()")
    assert '$("#btn-compare")' in wiring
    assert '$("#c-pause")' in wiring
    assert '$("#c-back")' in wiring
    edition = _js_section("function editionWiring()", "function panelWiring()")
    assert '$("#btn-compare")' not in edition
    assert '$("#c-pause")' not in edition
    assert '$("#c-back")' not in edition
    js = JS.read_text(encoding="utf-8")
    assert "runsWiring();" in js
    assert "compareWiring();" in js


def test_app_js_restores_chain_button_and_refetches_on_bucket_change():
    chain_fn = _js_section("async function checkChain()", "function renderSettings(")
    assert "finally" in chain_fn
    assert "btn.disabled = false" in chain_fn
    assert "Проверить цепочку" in chain_fn
    ts_fn = _js_section("function renderTimeseries(data)", "function drawChart(")
    bucket_handler = ts_fn[ts_fn.index('body.querySelector("#ts-bucket")') :]
    assert "etag = null;" in bucket_handler


def test_app_js_preserves_compare_selection_and_guards_drawer_race():
    js = JS.read_text(encoding="utf-8")
    assert "compareSelected.includes(run.run_id)" in js
    assert "let drawerReqId = 0;" in js
    assert "reqId !== drawerReqId" in js
    assert "LOWER_IS_BETTER" in js
    assert "deltaBadge(delta, deltaPct, LOWER_IS_BETTER.has(key))" in js


# -- UI-02 / UI-03: dashboard data and server --------------------------------


def test_read_events_from_refuses_a_symlinked_journal(tmp_path):
    target = tmp_path / "real.jsonl"
    target.write_text(json.dumps({"seq": 1}) + "\n", encoding="utf-8")
    link = tmp_path / "blackbox.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(FactoryError, match="symlink"):
        data.read_events_from(link, 0)


def test_tests_stamp_skips_symlinks_and_cache_and_invalidates_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    tests = run_dir / "product" / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "test_a.py").write_text("assert True\n", encoding="utf-8")
    before = data._tests_stamp(run_dir)
    first_revision = data.revision("run-01", runs)

    cache = tests / "__pycache__"
    cache.mkdir()
    (cache / "test_a.pyc").write_bytes(b"payload")
    outside = tmp_path / "outside.py"
    outside.write_text("x", encoding="utf-8")
    try:
        (tests / "test_link.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert data._tests_stamp(run_dir) == before
    assert data.revision("run-01", runs) == first_revision

    (tests / "test_a.py").write_text("assert 1 + 1 == 2\n", encoding="utf-8")
    assert data._tests_stamp(run_dir) != before
    assert data.revision("run-01", runs) != first_revision


def test_export_csv_limit_rejects_non_ascii_digits(served):
    base, _root, _run = served
    status, _headers, body = get(base, "/api/runs/run-01/export/journal.csv?limit=%D9%A1%D9%A2")
    assert status == 400
    assert "positive integer" in json.loads(body)["error"]
    status, _headers, _body = get(base, "/api/runs/run-01/export/journal.csv?limit=5")
    assert status == 200


def test_malformed_state_json_is_isolated_per_run(tmp_path):
    run_dir, _state, _event = init_run("good", "nano", root=tmp_path)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "state.json").write_text("[]", encoding="utf-8")
    (bad / "blackbox.jsonl").write_bytes(b"\xff\xfe\n")
    data.clear_cache()

    listing = data.list_runs(tmp_path)
    rows = {row["run_id"]: row for row in listing["runs"]}
    assert rows["good"]["error"] is None
    assert rows["bad"]["error"]

    portfolio = data.portfolio_summary(tmp_path)
    assert {row["id"] for row in portfolio["runs"]} == {"good"}

    payload = data.run_payload("good", tmp_path)
    assert payload["run_id"] == "good"
    assert isinstance(run_dir, Path)


def test_timeseries_tolerates_broken_usage_rows(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    usage = run_dir / "runtime" / "usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    usage.write_bytes(b"\xff\xfe\n[1, 2, 3]\n")
    data.clear_cache()
    payload = data.timeseries_data("run-01", tmp_path, ["tokens"], "minute")
    assert payload["points"] == []

    usage.write_text(
        json.dumps(
            {"stage": "s1_spec", "tokens_total": 10, "timestamp_utc": "2024-01-01T00:00:30Z"}
        )
        + "\n"
        + json.dumps([1, 2])
        + "\n",
        encoding="utf-8",
    )
    data.clear_cache()
    payload = data.timeseries_data("run-01", tmp_path, ["tokens"], "minute")
    assert any(point["value"] == 10 for point in payload["points"])


def test_read_artifact_guards_encoding_and_caps_lines(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    artifact = run_dir / "artifacts" / "spec.md"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"\xff\xfe broken")
    assert data._read_artifact(run_dir, "spec") is None

    artifact.write_text(
        "".join(f"line {index}\n" for index in range(data.ARTIFACT_DIFF_MAX_LINES + 50)),
        encoding="utf-8",
    )
    lines = data._read_artifact(run_dir, "spec")
    assert lines is not None
    assert len(lines) == data.ARTIFACT_DIFF_MAX_LINES + 1
    assert lines[-1].startswith("…")


def test_tail_lines_keeps_boundary_line_and_drops_partial(tmp_path):
    path = tmp_path / "journal.jsonl"
    # 40 lines of exactly 2048 bytes: the 64 KiB block starts on a newline
    # boundary, so the first line is whole and must not be dropped.
    lines = [f"{index:04d}" + "y" * 2043 + "\n" for index in range(40)]
    path.write_text("".join(lines), encoding="utf-8")
    tail = data._tail_lines(path, 50)
    assert len(tail) == 40
    assert tail[0] == lines[0].rstrip("\n")

    # A cut in the middle of a line still drops the partial first line.
    path2 = tmp_path / "journal2.jsonl"
    path2.write_text("x" * 1000 + "".join(f"{i}\n" for i in range(40000)), encoding="utf-8")
    tail2 = data._tail_lines(path2, 5)
    assert tail2 == ["39995", "39996", "39997", "39998", "39999"]


def test_portfolio_ignores_rejected_gate_when_deciding_blocked(tmp_path):
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    state = load_state(run_dir)
    gate_id = next(iter(state["gate_status"]))
    state["gate_status"][gate_id]["status"] = "rejected"
    save_state(run_dir, state)
    data.clear_cache()
    payload = data.portfolio_summary(tmp_path)
    assert payload["runs"][0]["status"] == "active"


def test_export_cell_escapes_leading_tab_and_cr():
    assert export._cell("\t=1+1") == "'\t=1+1"
    assert export._cell("\r=1+1") == "'\r=1+1"
    assert export._cell(" \t=1+1") == "' \t=1+1"


def test_events_stream_sends_security_headers(served):
    base, _root, _run = served
    request = urllib.request.Request(base + "/api/runs/run-01/events/stream?from_seq=0")  # noqa: S310
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "no-referrer"


# -- GHI-01: GitHub issue import --------------------------------------------


def _brownfield_ready(tmp_path):
    run_dir, _state, _event = init_run("run-01", "brownfield", root=tmp_path)
    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    return run_dir


def _issue(number: int, *, labels: list[str], title: str = "Задача") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": "REQ-001",
        "labels": [{"name": name} for name in labels],
        "url": f"https://github.com/o/r/issues/{number}",
        "state": "OPEN",
    }


def test_import_issues_requires_restore_drill_and_valid_state(tmp_path):
    run_dir, _state, _event = init_run("run-01", "brownfield", root=tmp_path)
    with pytest.raises(RunError, match="restore drill"):
        import_issues("run-01", [_issue(1, labels=["path:app"])], root=tmp_path)

    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    state["stage_status"]["s1_spec"] = "blocked"
    save_state(run_dir, state)
    with pytest.raises(RunError, match="blocked or escalated"):
        import_issues("run-01", [_issue(1, labels=["path:app"])], root=tmp_path)

    state["stage_status"]["s1_spec"] = "pending"
    state["stage_status"]["s4_build"] = "accepted"
    save_state(run_dir, state)
    with pytest.raises(RunError, match="s4_build is already accepted"):
        import_issues("run-01", [_issue(1, labels=["path:app"])], root=tmp_path)


def test_import_issues_rejects_verifier_owner(tmp_path):
    run_dir = _brownfield_ready(tmp_path)
    report = import_issues(
        "run-01",
        [
            _issue(2, labels=["role:02-independent-verifier", "path:app"]),
            _issue(3, labels=["path:app"]),
        ],
        root=tmp_path,
    )
    assert report["created"] == ["TASK-GH-3"]
    assert len(report["skipped"]) == 1
    assert report["skipped"][0]["number"] == 2
    assert "not a brownfield s4_build role" in report["skipped"][0]["reason"]
    assert "TASK-GH-2" not in load_state(run_dir)["tasks"]


def test_fetch_gh_issues_validates_repo_and_timeout():
    def unused_runner(_command, **_kwargs):
        return None

    for repo in ("owner/repo/extra", "../x", "owner/..", "no-slash"):
        with pytest.raises(RunError, match="owner/name"):
            fetch_gh_issues(repo, runner=unused_runner)

    def timeout_runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 60)

    with pytest.raises(RunError, match="timed out"):
        fetch_gh_issues("owner/repo", runner=timeout_runner)


def test_task_id_for_issue_validates_generated_id():
    with pytest.raises(ValueError):
        task_id_for_issue("9" * 80)


def test_import_issues_rewrites_non_utf8_meta_and_refuses_symlink(tmp_path):
    run_dir = _brownfield_ready(tmp_path)
    issues = [_issue(4, labels=["path:app"])]
    import_issues("run-01", issues, root=tmp_path)
    meta_path = run_dir / "tasks" / "TASK-GH-4" / "meta.json"
    meta_path.write_bytes(b"\xff\xfe broken")
    report = import_issues("run-01", issues, root=tmp_path)
    assert "TASK-GH-4" in report["updated"]
    assert json.loads(meta_path.read_text(encoding="utf-8"))["task_id"] == "TASK-GH-4"

    secret = tmp_path / "secret.json"
    secret.write_text('{"target": true}\n', encoding="utf-8")
    meta_path.unlink()
    try:
        meta_path.symlink_to(secret)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(JournalError):
        import_issues("run-01", issues, root=tmp_path)
    assert json.loads(secret.read_text(encoding="utf-8")) == {"target": True}


# -- EVL-01: eval baseline, seed and driving --------------------------------


def _synthetic_result(case_id: str, *, steps: int = 14) -> dict[str, Any]:
    observed = {
        "status": "complete",
        "steps": steps,
        "loop_steps": steps * 2,
        "events": 33,
        "rework_events": 0,
        "tasks": 2,
        "gates_closed": ["gate_s0"],
        "pass_at_1": 1.0,
        "tokens": None,
        "tokens_billable": None,
        "usd": None,
        "seconds": 0.5,
        "prompt_chars": 1000,
    }
    return {
        "case": case_id,
        "title": case_id,
        "mode": "nano",
        "run_id": f"{case_id}-synthetic",
        "run_dir": "",
        "ok": True,
        "status": "complete",
        "message": "",
        "errors": [],
        "observed": observed,
        "metrics": {"verification_coverage": 1.0, "traceability_coverage": 1.0},
    }


def test_update_baseline_for_one_case_preserves_other_cases(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "generated_at": "2026-01-01T00:00:00Z",
                "cases": {
                    "other-case": {
                        "status": "complete",
                        "steps": 5,
                        "events": 10,
                        "rework_events": 0,
                        "tasks": 1,
                        "gates_closed": [],
                        "pass_at_1": 1.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def fake_run_case(bundle, executor, runs_root, stamp, budget=None,
                      executor_user=None, span_recorder=None):
        return _synthetic_result(bundle["case"]["id"], steps=9)

    monkeypatch.setattr(eval_module, "run_case", fake_run_case)
    report = eval_module.run_eval_set(
        CASES,
        FakeExecutor(),
        root=tmp_path / "runs",
        update_baseline=baseline,
        stamp="merge",
        only={"nano-todo"},
    )
    assert report["ok"] is True
    stored = json.loads(baseline.read_text(encoding="utf-8"))
    assert set(stored["cases"]) == {"other-case", "nano-todo"}
    assert stored["cases"]["other-case"]["steps"] == 5
    assert stored["cases"]["nano-todo"]["steps"] == 9


def test_seed_archive_rejects_traversal_and_symlink(tmp_path):
    case_dir = tmp_path / "nano-todo"
    shutil.copytree(CASES / "nano-todo", case_dir)
    seed_dir = case_dir / "seed"
    seed_dir.mkdir()
    archive = tmp_path / "repo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("Cargo.toml")
        payload = b"x\n"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "1.0.0",
        "source": "https://example.invalid/repo",
        "commit": "0" * 40,
        "archive": "../repo.tar.gz",
        "sha256": digest,
        "require_git": False,
    }
    (seed_dir / "seed.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_case(case_dir)

    manifest["archive"] = "repo.tar.gz"
    (seed_dir / "seed.json").write_text(json.dumps(manifest), encoding="utf-8")
    try:
        (seed_dir / "repo.tar.gz").symlink_to(archive)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ConfigError, match="symlink"):
        load_case(case_dir)


def test_seed_into_uses_a_single_tarfile_handle(tmp_path, monkeypatch):
    archive = tmp_path / "repo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("Cargo.toml")
        payload = b"x\n"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    seed = {
        "archive": archive,
        "manifest": {
            "require_git": False,
            "commit": "0" * 40,
            "archive": archive.name,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        },
    }
    calls: list[tuple[Any, ...]] = []
    real_open = tarfile.open

    def counting_open(*args, **kwargs):
        calls.append(args)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(eval_module.tarfile, "open", counting_open)
    _seed_into(run_dir, seed)
    assert (run_dir / "Cargo.toml").read_text(encoding="utf-8") == "x\n"
    assert len(calls) == 1


def test_drive_run_does_not_report_stale_human_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    runs = tmp_path / "runs"
    bundle = load_case(CASES / "nano-todo")
    run_dir, _state, _event = init_run(
        "nano-todo-x", bundle["case"]["mode"], root=runs, idea=bundle["idea"]
    )
    if bundle["constraints"]:
        (run_dir / "constraints.md").write_text(bundle["constraints"], encoding="utf-8")
    from factory.config import load_pipeline
    from factory.eval import _budget_for

    budget = _budget_for(
        bundle["case"], load_pipeline()["modes"][bundle["case"]["mode"]].get("budget")
    )
    result = eval_module._drive_run(
        "nano-todo-x", FakeExecutor(), runs, max_steps=60, max_cycles=1, budget=budget
    )
    assert result["status"] != "human_gate"
    assert result["status"] in {"max_cycles", "max_steps", "complete"}
    state = load_state(run_dir)
    assert state["gate_status"]["gate_s00"]["status"] == "approved"


def test_run_case_writes_constraints_with_safe_write(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    case_dir = tmp_path / "cases" / "standard-mini"
    shutil.copytree(CASES / "standard-mini", case_dir)
    calls: list[Path] = []
    real_write = eval_module.safe_write_text

    def recording_write(path, text):
        calls.append(Path(path))
        real_write(path, text)

    monkeypatch.setattr(eval_module, "safe_write_text", recording_write)
    def fake_drive(_run_id, _executor, _root, **_kwargs):
        return {"status": "complete", "code": 0, "message": "ok", "loop_steps": 0}

    monkeypatch.setattr(eval_module, "_drive_run", fake_drive)
    bundle = load_case(case_dir)
    eval_module.run_case(bundle, FakeExecutor(), tmp_path / "runs", "copy")
    assert any(path.name == "constraints.md" for path in calls)


def test_run_checks_rejects_symlinked_check_files(tmp_path):
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "check_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    target = tmp_path / "outside.py"
    target.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    link = checks / "check_link.py"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(ConfigError, match="symlink"):
        _run_checks(run_dir, checks)


def test_parse_test_count_prefers_passed_over_ran():
    assert _parse_test_count("Ran 2 tests in 0.01s\n5 passed in 0.2s") == 5
    assert _parse_test_count("Tests 4 passed") == 4
    assert _parse_test_count("Ran 5 tests in 0.002s") == 5


# -- REL-01: reliability check ----------------------------------------------


def _check(result: dict[str, Any], name: str) -> dict[str, str]:
    return next(check for check in result["checks"] if check["name"] == name)


def test_reliability_detects_tampered_past_artifacts(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir = runs / "nano-todo"
    shutil.copytree(ROOT / "examples" / "nano-todo", run_dir)
    monkeypatch.setenv("FACTORY_ROOT", str(run_dir))
    clean = reliability_check("nano-todo", root=runs)
    assert _check(clean, "artifact_integrity")["status"] == "PASS"
    assert _check(clean, "checkpoint")["status"] == "PASS"
    assert clean["overall_status"] == "PASS"

    spec = run_dir / "artifacts" / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
    report = reliability_check("nano-todo", root=runs)
    integrity = _check(report, "artifact_integrity")
    assert integrity["status"] == "FAIL"
    assert "tampered" in integrity["details"]
    assert report["overall_status"] == "FAIL"


def test_reliability_budget_over_cap_is_fail(nano_run):
    run_dir, _state, _event = nano_run
    ledger = UsageLedger(run_dir / "runtime" / "usage.jsonl")
    ledger.append({"tokens_total": 9_000_000, "stage": "s4_build"})
    result = reliability_check("run-01", root=run_dir.parent)
    budget = _check(result, "budget_ok")
    assert budget["status"] == "FAIL"
    assert "budget exceeded" in budget["details"]
    assert result["overall_status"] == "NEEDS_RECOVERY"


def _inject_task(run_dir: Path, task_id: str, deliverable: str | None) -> None:
    state = load_state(run_dir)
    state["tasks"][task_id] = {
        "task_id": task_id,
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": "review",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    save_state(run_dir, state)
    if deliverable is not None:
        target = run_dir / "tasks" / task_id / "deliverable.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(deliverable, encoding="utf-8")


def test_reliability_deliverable_requires_zero_exit_code(nano_run):
    run_dir, _state, _event = nano_run
    _inject_task(run_dir, "TASK-001", "# d\n- exit_code: 1\n")
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "deliverable_complete")["status"] == "FAIL"
    _inject_task(run_dir, "TASK-001", "# d\n- exit_code: 0\n")
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "deliverable_complete")["status"] == "PASS"


def test_reliability_validates_present_per_task_files(tmp_path):
    from factory.config import load_pipeline

    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    state = load_state(run_dir)
    for stage in load_pipeline()["stages"]:
        if stage["id"] == "s4_build":
            state["stage_status"]["s4_build"] = "in_progress"
            state["current_stage"] = "s4_build"
            break
        state["stage_status"][stage["id"]] = "accepted"
        state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    state["human_spec_approved"] = True
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    _inject_task(run_dir, "TASK-001", None)
    _inject_task(run_dir, "TASK-002", "# только заголовок\n")

    result = reliability_check("run-01", root=runs)
    present = _check(result, "artifacts_present")
    assert present["status"] == "WARN"
    assert "deliverable" in present["details"]
    schema = _check(result, "schema_valid")
    assert schema["status"] == "FAIL"
    assert "TASK-002" in schema["details"] or "deliverable" in schema["details"]


# -- RAG-01: knowledge and repository index --------------------------------


def _write_lessons(root: Path, run_id: str, worked: list[str]) -> Path:
    path = root / run_id / "artifacts" / "lessons-learned.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Уроки\n\n## 1. Что сработало\n" + "".join(f"- {line}\n" for line in worked),
        encoding="utf-8",
    )
    return path


def test_knowledge_index_refreshes_when_lessons_change(tmp_path):
    root = tmp_path / "runs"
    lessons = _write_lessons(root, "run-a", ["кэширование индекса"])
    index = tmp_path / "index.jsonl"
    assert search_lessons("кэширование", root=root, index_path=index)
    meta_path = index.with_name(index.name + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["lessons"]

    lessons.write_text(
        lessons.read_text(encoding="utf-8")
        + "\n## 2. Что улучшить\n- свежий урок про блокировку\n",
        encoding="utf-8",
    )
    hits = search_lessons("блокировку", root=root, index_path=index)
    assert hits and hits[0]["run_id"] == "run-a"
    refreshed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert refreshed["lessons"] != meta["lessons"]


def test_parse_lessons_masks_fenced_code_blocks():
    text = (
        "## 1. Что сработало\n"
        "- настоящий урок\n"
        "```text\n"
        "- строка из примера\n"
        "```\n"
        "- второй урок\n"
    )
    entries = parse_lessons(text, "run-a", "run-a/artifacts/lessons-learned.md")
    assert [entry["text"] for entry in entries] == ["настоящий урок", "второй урок"]


def test_chunk_windows_report_exact_line_ranges():
    lines = [f"line {number:02d} " + "x" * 30 + "\n" for number in range(1, 21)]
    text = "".join(lines)
    windows = retrieval._chunk_windows(text, size=120, overlap=40)
    assert len(windows) > 1
    for start, end, piece in windows:
        assert piece == "".join(lines[start - 1 : end])
        assert end >= start
    assert any(windows[i + 1][0] <= windows[i][1] for i in range(len(windows) - 1))


def test_build_index_stores_exact_line_ranges(tmp_path, monkeypatch):
    source = tmp_path / "doc.md"
    source.write_text(
        "".join(f"строка номер {number} " + "w" * 40 + "\n" for number in range(1, 80)),
        encoding="utf-8",
    )
    monkeypatch.setattr(retrieval, "_tracked_files", lambda _root: [source])
    index_dir = tmp_path / "index"
    retrieval.build_index(root=tmp_path, index_dir=index_dir)
    payload = json.loads((index_dir / "index.json").read_text(encoding="utf-8"))
    lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    assert payload["chunks"]
    for chunk in payload["chunks"]:
        assert chunk["text"] == "".join(lines[chunk["start_line"] - 1 : chunk["end_line"]])


def test_tracked_files_skip_symlink_entries(tmp_path, monkeypatch):
    real = tmp_path / "real.md"
    real.write_text("x\n", encoding="utf-8")
    link = tmp_path / "link.md"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    completed = subprocess.CompletedProcess(
        ["git", "ls-files"], 0, stdout="real.md\nlink.md\n", stderr=""
    )
    def fake_run(_command, **_kwargs):
        return completed

    monkeypatch.setattr(retrieval.subprocess, "run", fake_run)
    assert retrieval._tracked_files(tmp_path) == [real]


# -- OPS-01: compose and CI hardening --------------------------------------


def test_compose_ui_mounts_checkpoints_and_has_healthcheck():
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = compose["services"]
    ui = services["factory-ui"]
    volumes = " ".join(str(item) for item in ui["volumes"])
    assert "factory-checkpoints:/data/checkpoints:ro" in volumes
    assert ui["environment"]["FACTORY_CHECKPOINT_DIR"] == "/data/checkpoints"
    assert "/health" in " ".join(ui["healthcheck"]["test"])
    assert ui["read_only"] is True

    cli = services["factory"]
    assert cli["read_only"] is True
    assert cli["environment"]["FACTORY_JOURNAL_KEY"] == "${FACTORY_JOURNAL_KEY:-}"
    assert cli["environment"]["FACTORY_BACKUP_KEY"] == "${FACTORY_BACKUP_KEY:-}"
    assert cli["tmpfs"] == ["/tmp", "/home/factory"]  # noqa: S108 - compose tmpfs mount, not a host path


def test_ci_lint_checks_ui_script_and_actions_are_pinned():
    text = CI.read_text(encoding="utf-8")
    assert "node --check factory/ui/static/app.js" in text
    uses = [line.split("uses:", 1)[1].strip() for line in text.splitlines() if "uses:" in line]
    assert uses
    for ref in uses:
        target = ref.split("#", 1)[0].strip()
        name, _, version = target.partition("@")
        assert len(version) == 40 and all(c in "0123456789abcdef" for c in version), ref
        assert name.startswith("actions/")
