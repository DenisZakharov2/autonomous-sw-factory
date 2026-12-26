"""Regression tests for Batch 3 (isolation, worktree/replay/guard, plugins, named-human, policies/checkpoint/quarantine, UI)."""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from factory.checkpoint import checkpoint_state, sign_run, verify_checkpoint
from factory.config import load_pipeline
from factory.engine import init_run
from factory.engine.common import _model_for
from factory.engine.work_order import _next_role
from factory.pipeline import validate_pipeline
from factory.plugins import resolve_role_card
from factory.policies import evaluate_policies
from factory.quarantine import (
    ESCALATE_HUMAN,
    hash_skill_dir,
    load_lock,
    quarantine_skill,
    verify_lock,
)
from factory.runtime.base import RuntimeFailure
from factory.runtime.guard import PROTECTED_FILES
from factory.runtime.isolation import _executor_write_dirs
from factory.runtime.prompt import _role_card
from factory.runtime.replay import ReplayExecutor
from factory.runtime.worktree import SKIP_TOP_LEVEL
from factory.ui import data as ui_data
from factory.ui.server import make_server
from factory.verify import doctor_report, verification_policy_errors

ROOT = Path(__file__).resolve().parent.parent


# --- 1. Isolation, Guard, Replay & Worktree --------------------------------


def test_isolation_write_dirs_follow_brownfield_artifact_paths(tmp_path: Path) -> None:
    run_dir, _, _ = init_run(
        "bf-iso",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "crates/app/src", "product_tests": "crates/app/tests"},
    )
    dirs = _executor_write_dirs(run_dir)
    assert "crates/app/src" in dirs
    assert "crates/app/tests" in dirs
    assert "product" not in dirs


def test_guard_and_worktree_protect_checkpoint_and_checks() -> None:
    assert "checkpoint.json" in PROTECTED_FILES
    assert "AUDIT_TRAIL.md" in PROTECTED_FILES
    assert "checkpoint.json" in SKIP_TOP_LEVEL
    assert "checks" in SKIP_TOP_LEVEL


def test_guard_fingerprint_covers_checks_and_verification_trees(tmp_path: Path) -> None:
    from factory.runtime.guard import Fingerprint

    run_dir = tmp_path / "run"
    (run_dir / "checks").mkdir(parents=True)
    (run_dir / "artifacts" / "verification").mkdir(parents=True)
    (run_dir / "tasks" / "TASK-001" / "verification").mkdir(parents=True)
    (run_dir / "checks" / "test_eval.py").write_text("x", encoding="utf-8")
    (run_dir / "artifacts" / "verification" / "verification.md").write_text("v", encoding="utf-8")
    (run_dir / "tasks" / "TASK-001" / "verification" / "verification.md").write_text(
        "t", encoding="utf-8"
    )
    before = Fingerprint.capture(run_dir)
    (run_dir / "checks" / "test_eval.py").write_text("changed", encoding="utf-8")
    (run_dir / "artifacts" / "verification" / "verification.md").write_text(
        "changed", encoding="utf-8"
    )
    (run_dir / "tasks" / "TASK-001" / "verification" / "extra.md").write_text(
        "new", encoding="utf-8"
    )
    drift = before.drift(Fingerprint.capture(run_dir))
    assert any("checks/test_eval.py" in msg for msg in drift), drift
    assert any("artifacts/verification/verification.md" in msg for msg in drift), drift
    assert any("tasks/TASK-001/verification/extra.md" in msg for msg in drift), drift


def test_replay_refuses_checks_and_run_area_verification_report(tmp_path: Path) -> None:
    payload = b"forged"
    digest = hashlib.sha256(payload).hexdigest()
    for bad_path, area in (
        ("checks/test_eval.py", "run"),
        ("checks/test_eval.py", "staging"),
        ("artifacts/verification/s4_build/verification.md", "run"),
        ("tasks/TASK-001/verification/verification.md", "run"),
        ("checkpoint.json", "run"),
    ):
        cassette = tmp_path / f"bad-{abs(hash((bad_path, area)))}.json"
        cassette.write_text(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "recorded_by": "test",
                    "created_at": "2026-12-25T00:00:00Z",
                    "steps": [
                        {
                            "run_id": "run-01",
                            "action": "produce",
                            "stage": "s4_build",
                            "task_id": None,
                            "next_role": "12-fullstack-developer",
                            "exit_code": 0,
                            "stdout": "",
                            "stderr": "",
                            "summary": "",
                            "usage": {},
                            "files": [
                                {
                                    "path": bad_path,
                                    "area": area,
                                    "sha256": digest,
                                    "content_b64": base64.b64encode(payload).decode("ascii"),
                                }
                            ],
                            "deleted": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(RuntimeFailure, match="protected control-plane path"):
            ReplayExecutor(cassette)


# --- 2. Plugins & Named-human gates & doctor_report ------------------------


def test_plugin_role_resolves_card_tier_prompt_and_validate_pipeline(
    tmp_path: Path, monkeypatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin = plugins_dir / "sec-extra"
    (plugin / "roles").mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "sec-extra",
                "version": "1.0.0",
                "roles": [{"id": "90-sec-helper", "card": "roles/90-sec-helper.md"}],
                "stages": {"s4_build": ["90-sec-helper"]},
            }
        ),
        encoding="utf-8",
    )
    (plugin / "roles" / "90-sec-helper.md").write_text('---\nrole_id: "90-sec-helper"\ntitle: "Sec Helper"\ndefault_model_tier: "tier-3-frontier"\nreasoning_effort: "high"\nactive_stages: ["s4_build"]\nwrite_scopes: ["own_artifacts"]\nveto_type: "advisory"\nveto_scope: "s4_build"\nblackbox_logging: "required"\n---\n\n# Plugin helper card\n\n## 1. Назначение\nПомогает основной команде разработки.\n\n## 2. Входы\nЗадачи и спецификация продукта.\n\n## 3. Процедура\nПроверяет и уточняет результат работы.\n\n## 4. Выходы\nОтчёт и рекомендации команде.\n\n## 5. Критерии готовности\nВсе проверки успешно завершены.\n\n## 6. Право вето\nСоветующее вето без блокировки.\n\n## 7. Запреты\nНе менять чужие артефакты.\n\n## 8. Эскалация\nСообщить лидеру команды.\n', encoding="utf-8")
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(plugins_dir))

    card = resolve_role_card("90-sec-helper")
    assert card is not None and card.is_file()
    assert _model_for("90-sec-helper")["tier"] == "tier-3-frontier"
    _title, body = _role_card("90-sec-helper")
    assert "Plugin helper card" in body
    assert validate_pipeline(load_pipeline()) == []


def test_named_human_approver_is_treated_as_human_gate(monkeypatch) -> None:
    from factory import config as config_mod

    patched = load_pipeline()
    for stage in patched["stages"]:
        if stage["id"] == "s1_spec":
            stage["gate"]["approvers"] = ["human:alice", "human:bob"]
            stage["gate"]["required_approvals"] = 2
    monkeypatch.setattr(config_mod, "load_pipeline", lambda: patched)

    stage_s1 = next(s for s in patched["stages"] if s["id"] == "s1_spec")
    assert _next_role([], {"action": "gate"}, stage_s1, None) is None

    events = [
        {
            "event_type": "GATE_DECISION",
            "stage": "s1_spec",
            "task_id": None,
            "verdict": {"status": "PASS"},
            "artifacts": [],
        }
    ]
    assert verification_policy_errors({"verification_policy": "role"}, events) == []


def test_doctor_report_counts_templates_from_package_not_foreign_factory_root(
    tmp_path: Path, monkeypatch
) -> None:
    foreign = tmp_path / "foreign-project"
    foreign.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(foreign))
    report = doctor_report()
    assert report["templates"] >= 39
    assert report["schemas"] >= 19


# --- 3. Checkpoint missing_store, Policies symlinks, Quarantine CAUTION ----


def test_checkpoint_missing_external_store_fails_verification(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    key_file = tmp_path / "journal.key"
    key_file.write_bytes(bytes(range(32)).hex().encode("ascii"))
    store = tmp_path / "checkpoints"
    sign_run(run_dir, key_file=key_file, store=store)

    # Delete the external store while leaving checkpoint.json inside the run.
    (store / "run-01.json").unlink()
    status = checkpoint_state(run_dir, store)
    assert status["status"] == "missing_store"
    errors = verify_checkpoint(run_dir, key_file=key_file, store=store)
    assert any("external checkpoint store is missing" in err for err in errors)


def test_policies_refuses_symlinked_artifact(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    outside = tmp_path / "outside.md"
    outside.write_text("## 1. Цель (JTBD)\nOK\n", encoding="utf-8")
    link = run_dir / "artifacts" / "interview-brief.md"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    pol = tmp_path / "policies.yaml"
    pol.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "policies": {
                    "gate_s00": [
                        {
                            "id": "brief_check",
                            "type": "required_sections",
                            "artifact": "interview_brief",
                            "sections": ["## 1. Цель (JTBD)"],
                            "required": True,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    res = evaluate_policies(run_dir, "gate_s00", path=pol)
    assert not res.ok
    assert any("symlink" in f for f in res.failures)


def test_quarantine_human_can_approve_caution_and_verify_lock_rejects_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill = tmp_path / "skill-a"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# Demo\n", encoding="utf-8")
    lock = tmp_path / "skills-lock.json"

    def fake_runner(command, **kwargs):
        out = Path(command[command.index("--output") + 1])
        out.write_text(
            json.dumps(
                {
                    "skill": {"name": "skill-a"},
                    "risk_assessment": {"recommendation": "CAUTION", "severity": "MEDIUM"},
                    "analysis_completeness": {
                        "is_complete": True,
                        "coverage_percent": 100.0,
                        "analyzer_statuses": [],
                    },
                    "metadata": {"skillspector_version": "2.12.0"},
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    from factory.engine.gates import make_approval_token

    key = b"k" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", key.decode("ascii"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "cp"))
    token = make_approval_token(
        key=key,
        run_id="quarantine",
        subject="skill-a",
        approver="human:reviewer",
        action="quarantine-approve",
    )
    action, _res, entry = quarantine_skill(
        skill,
        name="skill-a",
        pack="local",
        commit="local",
        license="MIT",
        lock_path=lock,
        approved_by="human:reviewer",
        approval_token=token,
        runner=fake_runner,
    )
    assert action == ESCALATE_HUMAN
    assert entry is not None
    assert entry["sha256"] == hash_skill_dir(skill)
    assert load_lock(lock)["skills"][0]["approved_by"] == "human:reviewer"
    assert verify_lock(lock, tmp_path) == []

    # Replacing the skill directory with a symlink must be caught by verify_lock.
    real_copy = tmp_path / "real-copy"
    skill.rename(real_copy)
    try:
        skill.symlink_to(real_copy, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    errors = verify_lock(lock, tmp_path)
    assert any("symlink forbidden" in err for err in errors)


# --- 4. UI fixes: mojibake, gate_approver, timeseries ETag, 500 sanitize ---


def test_ui_index_has_no_mojibake_and_uses_versioned_static_urls() -> None:
    html = (ROOT / "factory" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "\u00f0\u009f\u008c\u0099" not in html
    assert html.count("\U0001f319") == 3
    assert "/static/styles.css?v={{VERSION}}" in html
    assert "/static/app.js?v={{VERSION}}" in html


def test_ui_gate_approver_timeseries_etag_and_500_sanitization(tmp_path: Path) -> None:
    run_dir, _, _ = init_run("run-01", "nano", root=tmp_path)
    ui_data.clear_cache()
    payload = ui_data.run_payload("run-01", root=tmp_path)
    s00 = next(s for s in payload["stages"] if s["id"] == "s00_intake")
    assert s00["gate_approver"] == "human"

    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage", timeout=10) as r1:  # noqa: S310
            etag_tokens = r1.headers["ETag"]
        with urllib.request.urlopen(base + "/api/runs/run-01/timeseries?metrics=seconds&bucket=stage", timeout=10) as r2:  # noqa: S310
            etag_seconds = r2.headers["ETag"]
        assert etag_tokens != etag_seconds

        # Foreign Host on POST must return 403, not 405
        req = urllib.request.Request(  # noqa: S310
            base + "/api/runs", data=b"{}", method="POST", headers={"Host": "evil.example.com"}
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=10)  # noqa: S310
        assert exc_info.value.code == 403

        # HTTP 500 on broken state.json must not leak host filesystem paths
        (run_dir / "state.json").write_text("{broken", encoding="utf-8")
        ui_data.clear_cache()
        with pytest.raises(urllib.error.HTTPError) as err500:
            urllib.request.urlopen(base + "/api/runs/run-01", timeout=10)  # noqa: S310
        assert err500.value.code == 500
        body = json.loads(err500.value.read())
        assert str(tmp_path) not in body["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        ui_data.clear_cache()
