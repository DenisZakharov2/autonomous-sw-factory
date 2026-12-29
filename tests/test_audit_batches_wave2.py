"""Audit batches 1-8, wave 2 regressions: validation, bounds, error handling."""
from __future__ import annotations

from pathlib import Path

from conftest import verification_report_text

from factory.config import load_artifacts
from factory.engine.verification import _task_deliverable_errors, verification_report

DELIVERABLE = (
    "## 1. Что сделано\n\nСделано.\n## 2. REQ\n\nREQ-001.\n"
    "## 3. Проверка\n\npytest.\n## 4. Diff\n\nНовый файл.\n"
)


def _stage_report(run_dir: Path, stage_id: str = "s4_build", *, verdict: str = "PASS") -> Path:
    path = run_dir / "artifacts" / "verification" / stage_id / "verification.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(verification_report_text(f"stage {stage_id}", verdict=verdict), encoding="utf-8")
    return path


# -- ENG-2B-11: verdict_errors from verification_reported --------------------


def test_verification_report_keeps_verdict_errors_when_report_checks_are_silent(
    nano_run, monkeypatch
):
    run_dir, _state, _event = nano_run
    path = _stage_report(run_dir)
    path.write_text(
        verification_report_text("stage s4_build").replace(
            "- Вердикт: PASS", "- Вердикт: PASS | FAIL"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "factory.engine.verification.validate_verification_report", lambda *_a, **_k: []
    )
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict is None
    assert any("verdict" in error for error in errors)


def test_verification_report_does_not_duplicate_verdict_errors(nano_run):
    run_dir, _state, _event = nano_run
    path = _stage_report(run_dir)
    path.write_text(
        verification_report_text("stage s4_build").replace(
            "- Вердикт: PASS", "- Вердикт: PASS | FAIL"
        ),
        encoding="utf-8",
    )
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict is None
    verdict_errors = [error for error in errors if "verdict" in error]
    assert len(verdict_errors) == 1
    assert len(errors) == len(set(errors))

    _stage_report(run_dir)
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict == "PASS"
    assert errors == []


# -- ENG-2B-12: task deliverable and artifacts use recorded-path containment -


def _task_fixture(run_dir: Path, artifacts: list[str] | None = None) -> dict[str, object]:
    deliverable = run_dir / "tasks" / "TASK-001" / "deliverable.md"
    deliverable.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text(DELIVERABLE, encoding="utf-8")
    product = run_dir / "product" / "src" / "todo.py"
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_text("TASKS = []\n", encoding="utf-8")
    return {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "artifacts": artifacts or ["product/src/todo.py"],
    }


def test_task_deliverable_errors_accepts_a_normal_task(nano_run):
    run_dir, _state, _event = nano_run
    task = _task_fixture(run_dir)
    assert _task_deliverable_errors(run_dir, task, load_artifacts()) == []


def test_task_deliverable_errors_reports_non_utf8_deliverable(nano_run):
    run_dir, _state, _event = nano_run
    task = _task_fixture(run_dir)
    (run_dir / "tasks" / "TASK-001" / "deliverable.md").write_bytes(b"\xff\xfe broken")
    errors = _task_deliverable_errors(run_dir, task, load_artifacts())
    assert errors
    assert any("cannot read artifact" in error for error in errors)


def test_task_deliverable_errors_reports_a_symlinked_deliverable(nano_run):
    run_dir, _state, _event = nano_run
    task = _task_fixture(run_dir)
    deliverable = run_dir / "tasks" / "TASK-001" / "deliverable.md"
    deliverable.unlink()
    outside = run_dir.parent / "outside-deliverable.md"
    outside.write_text(DELIVERABLE, encoding="utf-8")
    deliverable.symlink_to(outside)
    errors = _task_deliverable_errors(run_dir, task, load_artifacts())
    assert any("symlink" in error for error in errors)


def test_task_deliverable_errors_reports_a_symlinked_task_artifact(nano_run):
    run_dir, _state, _event = nano_run
    task = _task_fixture(run_dir, artifacts=["product/src/link.py"])
    outside = run_dir.parent / "outside.py"
    outside.write_text("x\n", encoding="utf-8")
    (run_dir / "product" / "src" / "link.py").symlink_to(outside)
    errors = _task_deliverable_errors(run_dir, task, load_artifacts())
    assert any("symlink" in error for error in errors)


def test_task_deliverable_errors_rejects_an_escaping_task_artifact(nano_run):
    run_dir, _state, _event = nano_run
    outside = run_dir.parent / "outside.txt"
    outside.write_text("x\n", encoding="utf-8")
    task = _task_fixture(run_dir, artifacts=["../outside.txt"])
    errors = _task_deliverable_errors(run_dir, task, load_artifacts())
    assert any("invalid task artifact" in error for error in errors)


def test_task_deliverable_errors_resolves_root_artifacts(nano_run, tmp_path, monkeypatch):
    run_dir, _state, _event = nano_run
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    (project / "skills-lock.json").write_text('{"skills": []}\n', encoding="utf-8")
    task = _task_fixture(run_dir, artifacts=["skills-lock.json"])
    assert _task_deliverable_errors(run_dir, task, load_artifacts()) == []


# -- B3-01: a gate with an empty approver list is a config error ------------


def test_next_action_rejects_a_gate_with_no_approvers(nano_run, monkeypatch):
    import pytest

    from factory.config import load_pipeline
    from factory.engine.next import next_action
    from factory.errors import ConfigError, RunError

    run_dir, state, _event = nano_run
    pipeline = load_pipeline()
    stage_id = state["current_stage"]
    for stage in pipeline["stages"]:
        if stage["id"] == stage_id:
            stage["gate"]["approvers"] = []
    monkeypatch.setattr("factory.engine.next.load_pipeline", lambda: pipeline)
    with pytest.raises((RunError, ConfigError), match="has no approvers configured"):
        next_action("run-01", root=run_dir.parent)


# -- B3-07: config readers normalize OSError and UnicodeDecodeError ---------


def test_config_unreadable_files_raise_config_error(tmp_path, monkeypatch):
    import pytest

    from factory.config import _read_yaml, load_json
    from factory.errors import ConfigError

    yaml_path = tmp_path / "pipeline.yaml"
    yaml_path.write_text("stages: []\n", encoding="utf-8")
    json_path = tmp_path / "data.json"
    json_path.write_text("{}\n", encoding="utf-8")
    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self in {yaml_path, json_path}:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    with pytest.raises(ConfigError, match="cannot read config file"):
        _read_yaml(yaml_path)
    for use_cache in (False, True):
        with pytest.raises(ConfigError, match="cannot read config file"):
            load_json(json_path, use_cache=use_cache)


def test_config_non_utf8_files_raise_config_error(tmp_path):
    import pytest

    from factory.config import _read_yaml, load_json
    from factory.errors import ConfigError

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_bytes(b"\xff\xfe broken")
    with pytest.raises(ConfigError, match="invalid UTF-8"):
        _read_yaml(bad_yaml)
    bad_json = tmp_path / "bad.json"
    bad_json.write_bytes(b"\xff\xfe broken")
    for use_cache in (False, True):
        with pytest.raises(ConfigError, match="invalid UTF-8"):
            load_json(bad_json, use_cache=use_cache)


def test_config_missing_file_messages_are_preserved(tmp_path):
    import pytest

    from factory.config import _read_yaml, load_json
    from factory.errors import ConfigError

    with pytest.raises(ConfigError, match="missing config file"):
        _read_yaml(tmp_path / "absent.yaml")
    with pytest.raises(ConfigError, match="missing file"):
        load_json(tmp_path / "absent.json", use_cache=False)
    with pytest.raises(ConfigError):
        load_json(tmp_path / "absent.json")


# -- B4-02: journal readers normalize read and decode errors -----------------


def test_read_events_normalizes_permission_error(tmp_path, monkeypatch):
    import pytest

    from factory.errors import JournalError
    from factory.journal import read_events

    log_path = tmp_path / "blackbox.jsonl"
    log_path.write_text("{}\n", encoding="utf-8")
    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self == log_path:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    with pytest.raises(JournalError, match="cannot read journal"):
        read_events(log_path)


def test_read_events_reports_invalid_utf8(tmp_path):
    import pytest

    from factory.errors import JournalError
    from factory.journal import read_events

    log_path = tmp_path / "blackbox.jsonl"
    log_path.write_bytes(b"\xff\xfe broken\n")
    with pytest.raises(JournalError, match="not valid UTF-8"):
        read_events(log_path)


def test_load_state_file_normalizes_unreadable_and_corrupt_state(tmp_path, monkeypatch):
    import pytest

    from factory.errors import JournalError
    from factory.journal import _load_state_file

    path = tmp_path / "state.json"
    path.write_text("{}\n", encoding="utf-8")
    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    with pytest.raises(JournalError, match="state.json: cannot read"):
        _load_state_file(tmp_path)
    monkeypatch.setattr(Path, "read_text", original)

    path.write_bytes(b"\xff\xfe broken")
    with pytest.raises(JournalError, match="state.json"):
        _load_state_file(tmp_path)

    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(JournalError, match="invalid JSON"):
        _load_state_file(tmp_path)


# -- B4-13: artifact text reads go through the shared UTF-8 helper ----------


def test_validate_traceability_reports_non_utf8_spec_and_human(nano_run):
    from factory.artifacts import validate_traceability

    run_dir, _state, _event = nano_run
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    spec = artifacts / "spec.md"
    human = artifacts / "spec-human.md"
    spec.write_bytes(b"\xff\xfe broken")
    human.write_text("REQ-001\n", encoding="utf-8")
    errors = validate_traceability(run_dir)
    assert any("spec.md" in error and "cannot read" in error for error in errors)

    spec.write_text("REQ-001\n", encoding="utf-8")
    human.write_bytes(b"\xff\xfe broken")
    errors = validate_traceability(run_dir)
    assert any("spec-human.md" in error and "cannot read" in error for error in errors)


def test_acceptance_status_reports_non_utf8_acceptance(tmp_path):
    from factory.artifacts import acceptance_status

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (artifacts / "acceptance.md").write_bytes(b"\xff\xfe broken")
    status = acceptance_status(tmp_path, "run-x")
    assert status["all_met"] is False
    assert status["criteria"] == []
    assert any("acceptance.md" in blocker for blocker in status["remaining_blockers"])


def test_validate_templates_reports_an_unreadable_template(monkeypatch):
    from factory.artifacts import validate_templates

    original = Path.read_text

    def corrupt(self, *args, **kwargs):
        if self.suffix == ".tmpl":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", corrupt)
    errors = validate_templates()
    assert errors
    assert all("template" in error for error in errors)


# -- B4-14: traceability JSON reads return structured validation errors ------


def test_validate_traceability_reports_unreadable_traceability_json(
    nano_run, monkeypatch
):
    from factory.artifacts import validate_traceability

    run_dir, _state, _event = nano_run
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (artifacts / "spec-human.md").write_text("REQ-001\n", encoding="utf-8")
    trace = artifacts / "traceability.json"
    trace.write_bytes(b"\xff\xfe broken")
    errors = validate_traceability(run_dir)
    assert any("traceability.json" in error and "cannot read" in error for error in errors)

    trace.write_text("{broken", encoding="utf-8")
    errors = validate_traceability(run_dir)
    assert any("traceability.json" in error for error in errors)

    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self == trace:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    errors = validate_traceability(run_dir)
    assert any("traceability.json" in error and "cannot read" in error for error in errors)


def test_validate_plan_reports_unreadable_traceability_json(nano_run, monkeypatch):
    from factory.artifacts import validate_plan

    run_dir, _state, _event = nano_run
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (artifacts / "plan.md").write_text(
        "## 1. Задачи\n| TASK-001 | 12-fullstack-developer | REQ-001 | - | a.py | true |\n",
        encoding="utf-8",
    )
    trace = artifacts / "traceability.json"
    trace.write_bytes(b"\xff\xfe broken")
    errors = validate_plan(run_dir)
    assert any("traceability.json" in error and "cannot read" in error for error in errors)

    trace.write_text("{broken", encoding="utf-8")
    errors = validate_plan(run_dir)
    assert any("traceability.json" in error and "not valid JSON" in error for error in errors)

    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self == trace:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    errors = validate_plan(run_dir)
    assert any("traceability.json" in error and "cannot read" in error for error in errors)


# -- B5-12: compare filters non-finite ledger numbers ------------------------


def test_compare_totals_ignore_non_finite_ledger_numbers(tmp_path, monkeypatch):
    import json

    from factory.compare import _billable, _totals, compare_runs
    from factory.engine import init_run

    finite = {
        "seconds": 1.5, "tokens_total": 100, "tokens_in": 40,
        "tokens_out": 60, "usd": 0.5, "api_calls": 2,
    }
    bad = {
        "seconds": float("nan"), "tokens_total": float("inf"),
        "tokens_in": float("-inf"), "tokens_out": float("nan"),
        "usd": float("inf"), "api_calls": float("nan"),
    }
    totals = _totals([finite, bad], [])
    assert totals["seconds"] == 1.5
    assert totals["tokens"] is None
    assert totals["tokens_billable"] is None
    assert totals["usd"] is None
    assert totals["api_calls"] is None
    assert _totals([finite], [])["tokens"] == 100
    assert _billable(bad) is None
    assert _billable(finite) == 100
    json.dumps(totals, allow_nan=False)

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    init_run("left", "nano", root=runs)
    init_run("right", "nano", root=runs)
    for run_id, rows in (("left", [finite]), ("right", [finite, bad])):
        usage = runs / run_id / "runtime" / "usage.jsonl"
        usage.parent.mkdir(parents=True, exist_ok=True)
        usage.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
    report = compare_runs("left", "right", root=runs)
    json.dumps(report, allow_nan=False)
    assert report["totals"]["seconds"]["left"] == 1.5
    assert report["totals"]["seconds"]["right"] == 1.5
    assert report["totals"]["tokens"]["left"] == 100
    assert report["totals"]["tokens"]["right"] is None
    assert report["totals"]["usd"]["right"] is None


# -- B6-M-03: executor crash evidence keeps metadata, not the prompt --------


def test_executor_crash_evidence_omits_prompt_text(tmp_path, monkeypatch):
    import hashlib
    import json

    from factory.engine import init_run
    from factory.runtime.base import RuntimeFailure
    from factory.runtime.loop import run_loop

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)

    captured: dict[str, str] = {}

    class Boom:
        name = "boom"

        def execute(self, order, context):  # noqa: ARG002
            captured["prompt"] = context.prompt
            raise RuntimeFailure("x" * 2000)

    result = run_loop("run-01", Boom(), max_steps=3, root=runs)
    assert result.status == "executor_failed"
    assert result.evidence_path
    payload = json.loads(Path(result.evidence_path).read_text(encoding="utf-8"))
    assert payload["status"] == "executor_crash"
    assert "prompt" not in payload
    prompt = captured["prompt"]
    assert payload["prompt_sha256"] == hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    assert payload["prompt_chars"] == len(prompt)
    assert len(payload["error"]) <= 500
    assert payload["error"].startswith("RuntimeFailure: ")
    assert prompt not in json.dumps(payload, ensure_ascii=False)
    assert (runs / "run-01" / payload["prompt_path"]).is_file()


# -- B6-M-05: negative usage numbers never reduce totals or bypass a budget --


def test_usage_ledger_append_rejects_negative_numeric_fields(tmp_path):
    import pytest

    from factory.errors import FactoryError
    from factory.runtime.usage import UsageLedger

    ledger = UsageLedger(tmp_path / "usage.jsonl")
    for field in (
        "seconds", "tokens_total", "tokens_in", "tokens_out", "cache_read", "usd",
    ):
        with pytest.raises(FactoryError, match=field):
            ledger.append({field: -1, "stage": "s1_spec"})
    assert ledger.records() == []
    ledger.append({"tokens_total": True, "usd": "not-a-number", "seconds": 1.0})
    assert ledger.totals().seconds == 1.0


def test_usage_ledger_totals_ignore_negative_and_non_finite_values(tmp_path):
    import json

    from factory.runtime.usage import UsageLedger

    path = tmp_path / "usage.jsonl"
    rows = [
        {
            "seconds": 10.0, "tokens_total": 100, "tokens_in": 60,
            "tokens_out": 40, "cache_read": 5, "usd": 1.5, "stage": "s1_spec",
        },
        {
            "seconds": -100.0, "tokens_total": -1000, "tokens_in": -500,
            "tokens_out": -500, "cache_read": -5, "usd": -100.0, "stage": "s1_spec",
        },
        {
            "seconds": float("nan"), "tokens_total": float("inf"),
            "tokens_in": float("-inf"), "tokens_out": float("nan"),
            "cache_read": float("-inf"), "usd": float("inf"), "stage": "s1_spec",
        },
    ]
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    ledger = UsageLedger(path)
    totals = ledger.totals()
    assert totals.seconds == 10.0
    assert totals.tokens == 100
    assert totals.tokens_in == 60
    assert totals.tokens_out == 40
    assert totals.cache_read == 5
    assert totals.usd == 1.5
    assert "token budget exceeded" in (ledger.budget_violation({"tokens": 50}) or "")
    assert "usd budget exceeded" in (ledger.budget_violation({"usd": 1.0}) or "")
