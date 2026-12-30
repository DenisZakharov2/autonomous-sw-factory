"""Wave 5 code-review regressions: low-severity hardening and code hygiene."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import factory.host_verify as host_verify
import factory.plugins as plugins_module
import factory.retrieval as retrieval
from factory.artifacts import sha256_dir
from factory.config import ConfigError, load_artifacts, load_pipeline
from factory.engine.submit import _declared_specs_for_path
from factory.errors import JournalError, QuarantineError, RunError
from factory.eval import load_case
from factory.journal import _reject_symlink_components, read_events
from factory.pinning import pinned_files
from factory.plugins import resolve_role_card
from factory.policies import policies_config_errors
from factory.quarantine import hash_skill_dir, purge_quarantined_skill, verify_lock
from factory.runtime.prompt import _role_card, build_prompt
from factory.runtime.sandbox import sandbox_command
from factory.state import check_allowed_files

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "factory" / "ui" / "static" / "app.js"
CASES = ROOT / "eval" / "cases"
BWRAP = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem semantics")


def _js_section(start: str, end: str) -> str:
    text = JS.read_text(encoding="utf-8")
    return text[text.index(start) : text.index(end)]


# -- PLG-02: a broken plugin must not look like "role not found" -------------


def test_resolve_role_card_propagates_a_broken_plugin(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    (plugins / "broken").mkdir(parents=True)
    (plugins / "broken" / "plugin.yaml").write_text("name: [unclosed", encoding="utf-8")
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(plugins))
    with pytest.raises(ConfigError):
        resolve_role_card("90-not-a-builtin-role")


# -- POL-02: required_sections on a directory artifact -----------------------


def test_policy_required_sections_on_directory_artifact_is_reported(tmp_path):
    path = tmp_path / "policies.yaml"
    data = {
        "schema_version": "1.0",
        "policies": {
            "gate_s0": [
                {
                    "id": "sections",
                    "type": "required_sections",
                    "artifact": "product_src",
                    "sections": ["## 1. Итог"],
                }
            ]
        },
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    errors = policies_config_errors(path)
    assert any("is a directory" in error for error in errors), errors


# -- PIN-01 / ART-03 / QRN-02: __pycache__ filter uses relative parts ---------


def test_pycache_checks_use_relative_parts(tmp_path):
    """A checkout tree that lives under a directory named __pycache__ still works."""
    base = tmp_path / "__pycache__" / "repo"

    screens = base / "artifacts" / "screens"
    screens.mkdir(parents=True)
    (screens / "screen.md").write_text("## 1. Экран\n", encoding="utf-8")
    assert sha256_dir(screens)

    skill = base / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# demo\n", encoding="utf-8")
    assert hash_skill_dir(skill)

    plugin = base / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: demo\n", encoding="utf-8")
    stamps = plugins_module.plugins_fingerprint(plugin)
    assert any(len(stamp) > 1 and stamp[0] == "plugin.yaml" for stamp in stamps)

    package_root = base / "pkg"
    package_root.mkdir(parents=True)
    for name in ("pipeline.yaml", "artifacts.yaml", "budget.yaml", "models.yaml"):
        (package_root / name).write_text("x: 1\n", encoding="utf-8")
    (package_root / "roles").mkdir()
    (package_root / "roles" / "a.md").write_text("# role\n", encoding="utf-8")
    (package_root / "templates").mkdir()
    (package_root / "schemas").mkdir()
    pinned = [path.relative_to(package_root).as_posix() for path in pinned_files(package_root)]
    assert "roles/a.md" in pinned


# -- EVL-02: non-UTF-8 idea.md ----------------------------------------------


def test_load_case_rejects_non_utf8_idea(tmp_path):
    copy = tmp_path / "nano-todo"
    shutil.copytree(CASES / "nano-todo", copy)
    (copy / "idea.md").write_bytes(b"\xff\xfe broken")
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_case(copy)


# -- HV-03: sandbox argv separator assertion ---------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap argv layout is Linux-only")
def test_sandboxed_asserts_the_command_separator(monkeypatch, tmp_path):
    monkeypatch.setattr(host_verify.sys, "prefix", "/tmp/fake-venv")  # noqa: S108
    monkeypatch.setattr(host_verify.sys, "executable", "/tmp/fake-venv/bin/python")  # noqa: S108
    monkeypatch.setattr(host_verify, "sandbox_command", lambda *_a, **_k: ["bwrap", "true"])
    with pytest.raises(AssertionError):
        host_verify._sandboxed(["true"], tmp_path)

    monkeypatch.setattr(host_verify, "sandbox_command", lambda *_a, **_k: ["bwrap", "--", "true"])
    command = host_verify._sandboxed(["true"], tmp_path)
    assert command[-2:] == ["--", "true"]
    assert "--ro-bind" in command


# -- QRN-02: special files, duplicate lock entries, honest purge ------------


@POSIX
def test_hash_skill_dir_rejects_special_files(tmp_path):
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    os.mkfifo(skill / "pipe")
    with pytest.raises(QuarantineError, match="special file"):
        hash_skill_dir(skill)


def _quarantined_skill(tmp_path: Path) -> tuple[Path, Path]:
    from factory.quarantine import quarantine_skill

    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")

    def runner(command, **kwargs):  # noqa: ARG001
        output = Path(command[command.index("--output") + 1])
        report = {
            "skill": {"name": "demo"},
            "risk_assessment": {"recommendation": "SAFE", "severity": "LOW"},
            "analysis_completeness": {
                "is_complete": True,
                "coverage_percent": 100.0,
                "analyzer_statuses": [],
            },
            "metadata": {"skillspector_version": "2.12.0"},
        }
        output.write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    lock = tmp_path / "skills-lock.json"
    action, _result, _entry = quarantine_skill(
        skill,
        name="demo",
        pack="local",
        commit="local",
        license="MIT",
        lock_path=lock,
        runner=runner,
    )
    assert action == "AUTO_ALLOW"
    return skill, lock


def test_verify_lock_rejects_duplicate_name_and_path(tmp_path):
    _skill, lock = _quarantined_skill(tmp_path)
    data = json.loads(lock.read_text(encoding="utf-8"))
    data["skills"].append(dict(data["skills"][0]))
    lock.write_text(json.dumps(data), encoding="utf-8")
    errors = verify_lock(lock, tmp_path)
    assert any("duplicate skill name" in error for error in errors), errors

    data["skills"] = [data["skills"][0], dict(data["skills"][0], name="demo-copy")]
    lock.write_text(json.dumps(data), encoding="utf-8")
    errors = verify_lock(lock, tmp_path)
    assert any("duplicate skill path" in error for error in errors), errors


@POSIX
def test_purge_clears_read_only_tree_and_reports_gone(tmp_path):
    quarantined = tmp_path / ".quarantine" / "demo"
    quarantined.mkdir(parents=True)
    target = quarantined / "SKILL.md"
    target.write_text("x\n", encoding="utf-8")
    target.chmod(0o400)
    quarantined.chmod(0o500)
    assert purge_quarantined_skill(quarantined) is True
    assert not quarantined.exists()


def test_purge_reports_surviving_directory(tmp_path, monkeypatch):
    quarantined = tmp_path / ".quarantine" / "demo"
    quarantined.mkdir(parents=True)
    (quarantined / "SKILL.md").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "rmtree", lambda *_a, **_k: None)
    assert purge_quarantined_skill(quarantined) is False


# -- SBX-03: symlink chains in read_only and staged paths --------------------


@BWRAP
def test_sandbox_rejects_symlink_in_read_only_chain(tmp_path):
    run = tmp_path / "run-01"
    run.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (real / "prompt.md").write_text("prompt", encoding="utf-8")
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    with pytest.raises(Exception, match="symlink"):
        sandbox_command(
            ["true"], run, read_only=(str(tmp_path / "link" / "prompt.md"),), backend="bwrap"
        )


@BWRAP
def test_sandbox_rejects_symlink_in_staged_chain(tmp_path):
    run = tmp_path / "run-01"
    real = run / "real"
    inner = real / "x"
    inner.mkdir(parents=True)
    (run / "link").symlink_to(real, target_is_directory=True)
    with pytest.raises(Exception, match="symlink"):
        sandbox_command(
            ["true"],
            run,
            staged=[(str(run / "link" / "x"), str(inner))],
            backend="bwrap",
        )


# -- ISO-04: stale helper temp dir and per-user ACL on /run/factory-executor -


def test_setup_executor_cleans_staging_on_stale_helper(tmp_path, monkeypatch):
    from factory.runtime import isolation

    installed = tmp_path / "factory-root-helper"
    installed.write_text("old helper", encoding="utf-8")
    staging = tmp_path / "factory-setup-fake"

    def fake_mkdtemp(prefix: str) -> str:  # noqa: ARG001
        staging.mkdir()
        return str(staging)

    monkeypatch.setattr(isolation, "HELPER_PATH", installed)
    monkeypatch.setattr(isolation, "helper_installed", lambda: True)
    monkeypatch.setattr(isolation, "render_helper_script", lambda: "new helper")
    monkeypatch.setattr(isolation.tempfile, "mkdtemp", fake_mkdtemp)
    with pytest.raises(isolation.ExecutorUserError, match="устарел") as exc:
        isolation.setup_executor_user("factory-executor", "alice")
    # SEC-1A-02: the stale-helper path keeps the 0700 staging directory so the
    # operator can install the freshly rendered helper from it.
    helper = staging / "factory-root-helper"
    assert helper.read_text(encoding="utf-8") == "new helper"
    assert str(helper) in str(exc.value)


@pytest.mark.skipif(sys.platform != "linux", reason="root helper runs on Linux only")
def test_env_root_keeps_root_group_and_grants_user_by_acl(tmp_path, monkeypatch):
    from factory.runtime import root_helper

    env_root = tmp_path / "factory-executor"
    monkeypatch.setattr(root_helper, "ENV_ROOT", env_root)
    monkeypatch.setattr(root_helper, "_user_ids", lambda _user: (991, 991))
    monkeypatch.setattr(root_helper, "_root_owned", lambda _path: True)
    monkeypatch.setattr(root_helper, "_root_owned_chain", lambda _path: True)
    owners: list[tuple[str, int, int]] = []
    monkeypatch.setattr(
        root_helper.os, "chown", lambda path, uid, gid: owners.append((str(path), uid, gid))
    )
    monkeypatch.setattr(root_helper.os, "chmod", lambda _path, _mode: None)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):  # noqa: ARG001
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/setfacl")
    monkeypatch.setattr(subprocess, "run", fake_run)

    root_helper._ensure_env_root("factory-executor")  # noqa: SLF001
    assert owners == [(str(env_root), 0, 0)]
    assert calls and calls[0][1:] == ["-m", "u:factory-executor:r-x", str(env_root)]


# -- PRM-01: non-UTF-8 inputs in prompt assembly -----------------------------


def test_build_prompt_skips_non_utf8_idea_and_constraints(nano_run):
    run_dir, _state, _event = nano_run
    (run_dir / "idea.md").write_bytes(b"\xff\xfe broken")
    (run_dir / "constraints.md").write_bytes(b"\xff\xfe broken")
    order = {
        "run_id": run_dir.name,
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    prompt = build_prompt(order, run_dir=run_dir)
    assert "# Идея продукта" not in prompt
    assert "# Ограничения кейса" not in prompt


def test_role_card_survives_non_utf8_file(tmp_path, monkeypatch):
    bad = tmp_path / "bad-card.md"
    bad.write_bytes(b"\xff\xfe broken")
    monkeypatch.setattr("factory.plugins.resolve_role_card", lambda _role: bad)
    assert _role_card("01-smart-interviewer") == ("01-smart-interviewer", "")


# -- BRG-01: replay transcript goes through safe_write_text ------------------


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="nofollow write is POSIX-only")
def test_replay_transcript_refuses_a_symlink(tmp_path):
    from factory.runtime.base import RunContext
    from factory.runtime.replay import ReplayExecutor

    order = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    cassette = tmp_path / "cassette.json"
    cassette.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "recorded_by": "test",
                "created_at": "2026-12-28T00:00:00Z",
                "steps": [
                    {
                        "run_id": "run-01",
                        "action": "produce",
                        "stage": "s00_intake",
                        "task_id": None,
                        "next_role": "01-smart-interviewer",
                        "exit_code": 0,
                        "stdout": "",
                        "stderr": "",
                        "summary": "stub",
                        "usage": {"tokens_total": None},
                        "files": [],
                        "deleted": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run-01"
    run_dir.mkdir()
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=order, mode="nano", prompt=""
    )
    transcript = context.path_in_runtime()
    outside = tmp_path / "outside.log"
    transcript.symlink_to(outside)
    with pytest.raises(JournalError, match="symlink"):
        ReplayExecutor(cassette).execute(order, context)
    assert not outside.exists()


# -- LOOP-03: proxy bridge prctl args, dead add_spec, opencode --model -------


@pytest.mark.skipif(sys.platform != "linux", reason="PR_SET_PDEATHSIG is Linux-only")
def test_proxy_bridge_death_signal_uses_five_long_args(monkeypatch):
    from factory.runtime import proxy_bridge

    calls: list[tuple[Any, ...]] = []

    class _Libc:
        def prctl(self, *args: Any) -> int:
            calls.append(args)
            return 0

    exited: list[int] = []
    monkeypatch.setattr(proxy_bridge.ctypes, "CDLL", lambda *_a, **_k: _Libc())
    monkeypatch.setattr(proxy_bridge.os, "getppid", lambda: os.getpid())
    monkeypatch.setattr(proxy_bridge.os, "_exit", lambda code: exited.append(code))
    proxy_bridge._death_signal(os.getpid())
    assert len(calls) == 1
    assert len(calls[0]) == 5
    assert all(isinstance(arg, proxy_bridge.ctypes.c_long) for arg in calls[0])
    assert exited == []

    monkeypatch.setattr(proxy_bridge.os, "getppid", lambda: 1)
    proxy_bridge._death_signal(os.getpid())
    assert exited == [1]


def test_loop_has_no_dead_add_spec_helper():
    source = (ROOT / "factory" / "runtime" / "loop.py").read_text(encoding="utf-8")
    assert "def add_spec" not in source


def test_opencode_prompt_mode_forwards_model(tmp_path):
    from factory.runtime.opencode import OpenCodeExecutor

    executor = OpenCodeExecutor(sandbox=False, mode="prompt", model="glm-4.6")
    cmd = executor.command("prompt", tmp_path)
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "glm-4.6"


# -- SUB-02: task_for_path prefers the active task ---------------------------


def test_declared_specs_prefer_the_active_task_for_a_directory_artifact(tmp_path):
    run_dir = tmp_path / "run-01"
    (run_dir / "product" / "src").mkdir(parents=True)
    state = {
        "mode": "enterprise",
        "tasks": {
            "TASK-001": {
                "task_id": "TASK-001",
                "stage": "s4_build",
                "owner": "12-fullstack-developer",
                "status": "accepted",
                "allowed_files": ["product/src/"],
                "artifacts": [],
            },
            "TASK-002": {
                "task_id": "TASK-002",
                "stage": "s4_build",
                "owner": "11-backend-developer",
                "status": "in_progress",
                "allowed_files": ["product/src/"],
                "artifacts": [],
            },
        },
    }
    target = (run_dir / "product" / "src").resolve()
    matches = _declared_specs_for_path(
        run_dir,
        load_pipeline(),
        load_artifacts("enterprise"),
        state,
        target,
        role="11-backend-developer",
    )
    assert matches
    assert matches[0][2] == "TASK-002"
    assert matches[0][1] == "11-backend-developer"


# -- ST-02: a file-shaped Allowed Files entry cannot widen to a directory ----


def test_allowed_file_entry_does_not_widen_to_directory(tmp_path):
    run_dir = tmp_path / "run-01"
    (run_dir / "product" / "src" / "app.py").mkdir(parents=True)
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/app.py"]}
    check_allowed_files(task, ["product/src/app.py"], run_dir)
    with pytest.raises(RunError, match="outside allowed_files"):
        check_allowed_files(task, ["product/src/app.py/evil.py"], run_dir)


# -- COR-01: plan import validates task ids ----------------------------------


def test_import_plan_state_validates_task_ids(tmp_path):
    from factory.engine.core import _import_plan_state

    run_dir = tmp_path / "run-01"
    run_dir.mkdir()
    state: dict[str, Any] = {"mode": "nano", "tasks": {}, "stage_status": {}}
    parsed = [
        {
            "task_id": "../TASK-1",
            "stage": "s4_build",
            "owner": "12-fullstack-developer",
            "reqs": [],
            "deps": [],
            "allowed_files": ["product/src/a.py"],
            "status": "pending",
            "attempts": 0,
            "artifacts": [],
            "lease": None,
        }
    ]
    with pytest.raises(RunError, match="task_id must match"):
        _import_plan_state(run_dir, state, parsed)


# -- JRN-02: '..' before abspath, non-UTF-8, NaN ------------------------------


def test_journal_rejects_dotdot_before_abspath(tmp_path):
    run_dir = tmp_path / "run-01"
    run_dir.mkdir()
    with pytest.raises(JournalError, match="must not contain"):
        _reject_symlink_components(run_dir, run_dir / "product" / ".." / "x.md")


def test_read_events_rejects_non_utf8_and_nan(tmp_path):
    bad_utf8 = tmp_path / "bad-utf8.jsonl"
    bad_utf8.write_bytes(b"\xff\xfe\n")
    with pytest.raises(JournalError, match="not valid UTF-8"):
        read_events(bad_utf8)

    nan = tmp_path / "nan.jsonl"
    nan.write_text('{"seq": NaN}\n', encoding="utf-8")
    with pytest.raises(JournalError, match="non-finite"):
        read_events(nan)


# -- UI-04: compare metrics, SSE pause, download() ---------------------------


def test_compare_metrics_include_recovery_success_rate():
    body = _js_section("function renderCompareMetrics", "function renderCompareTotals")
    assert "recovery_success_rate: pct" in body
    assert "recovery_success_rate:" in body.split("const labels", 1)[1]


def test_pause_closes_the_event_stream_and_resumes_it():
    handler = _js_section('$("#btn-pause").addEventListener', '$("#btn-layout").addEventListener')
    assert "eventSource.close()" in handler
    assert "startEventStream()" in handler
    text = JS.read_text(encoding="utf-8")
    assert "eventSource.onmessage = (msg) => {\n    if (paused) return;" in text


def test_download_does_not_revoke_http_urls():
    body = _js_section("function download(url)", "// The CSV export must match the screen")
    assert "revokeObjectURL" not in body


# -- RAG-02: retrieve() without an index -------------------------------------


def test_retrieve_returns_empty_without_index(tmp_path):
    assert retrieval.retrieve("factory", index_dir=tmp_path / "absent") == []
