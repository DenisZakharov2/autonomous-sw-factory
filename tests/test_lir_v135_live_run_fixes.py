"""Regression tests for live brownfield run findings LIR-01..09 (v1.3.5)."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.artifacts import validate_verification_report
from factory.cli.commands.init import _warn_missing_tests_dir
from factory.engine import gate_approve, init_run, make_approval_token, submit_work
from factory.runtime.base import RuntimeFailure
from factory.runtime.hermes import HermesExecutor, resolve_reasoning_effort
from factory.runtime.sandbox import home_mask_args
from factory.runtime.staging import StagedPath, check_shrinkage, promote
from factory.state import load_state


def test_lir01_shrinkage_guard_blocks_destructive_rewrite(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("FACTORY_ALLOW_SHRINKAGE", raising=False)
    target = tmp_path / "FreeRoamController.cs"
    old = "\n".join(f"// line {i}" for i in range(202)).encode("utf-8")
    new = "\n".join(f"// line {i}" for i in range(55)).encode("utf-8")
    with pytest.raises(RuntimeFailure, match="refusing destructive shrinkage"):
        check_shrinkage(target, old, new)


def test_lir01_shrinkage_guard_allows_small_diff_and_opt_in(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("FACTORY_ALLOW_SHRINKAGE", raising=False)
    target = tmp_path / "FreeRoamController.cs"
    old = "\n".join(f"// line {i}" for i in range(100)).encode("utf-8")
    slightly_smaller = "\n".join(f"// line {i}" for i in range(85)).encode("utf-8")
    check_shrinkage(target, old, slightly_smaller)

    drastic = "\n".join(f"// line {i}" for i in range(20)).encode("utf-8")
    monkeypatch.setenv("FACTORY_ALLOW_SHRINKAGE", "1")
    check_shrinkage(target, old, drastic)


def test_lir01_promote_enforces_shrinkage_only_when_guarded(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("FACTORY_ALLOW_SHRINKAGE", raising=False)
    run_dir = tmp_path / "run"
    target = run_dir / "src" / "FreeRoamController.cs"
    staged = run_dir / "runtime" / "agent" / "out" / "src" / "FreeRoamController.cs"
    target.parent.mkdir(parents=True)
    staged.parent.mkdir(parents=True)
    old = "\n".join(f"// line {i}" for i in range(202)) + "\n"
    new = "\n".join(f"// line {i}" for i in range(55)) + "\n"
    target.write_text(old, encoding="utf-8")
    staged.write_text(new, encoding="utf-8")
    plan = [StagedPath(target=target, staged=staged, kind="file")]

    with pytest.raises(RuntimeFailure, match="refusing destructive shrinkage"):
        promote(plan, run_dir=run_dir, project=tmp_path, guard_shrinkage=True)
    assert target.read_text(encoding="utf-8") == old

    promote(plan, run_dir=run_dir, project=tmp_path)
    assert target.read_text(encoding="utf-8") == new


def test_lir02_verification_report_rejects_exit_127_on_pass(tmp_path: Path) -> None:
    report = tmp_path / "s5_acceptance.md"
    report.write_text(
        "# Отчёт\n\n"
        "## 1. Проверено\n- x\n\n"
        "## 2. Проверки\n\n"
        "### Проверка 1: детерминированная проверка\n"
        "- Команда: `factory verify --stage s5_acceptance`\n"
        "- Код возврата: `0`\n"
        "- Вывод:\n```text\nVERIFY_OK\n```\n\n"
        "### Проверка 2: сборка\n"
        "- Команда: `/home/user/Unity/Editor/Unity -batchmode`\n"
        "- Код возврата: `127`\n"
        "- Вывод:\n```text\nNo such file or directory\n```\n\n"
        "### Проверка 3: границы\n"
        "- Команда: `true`\n"
        "- Код возврата: `0`\n"
        "- Вывод:\n```text\nok\n```\n\n"
        "## 3. Вердикт\n"
        "- Вердикт: PASS\n"
        "- Причина: `done`\n",
        encoding="utf-8",
    )
    errors = validate_verification_report(report)
    assert any("exited 127" in err for err in errors), errors


def test_lir02_host_replay_127_marks_unmounted_symlink_not_missing_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory import host_verify

    class FakeProc:
        returncode = 127

        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"bash: /home/user/Unity: No such file or directory\n")

        def wait(self, timeout=None) -> int:  # noqa: ARG002
            return 127

        def kill(self) -> None:
            return None

    monkeypatch.setattr(host_verify, "sandbox_capability", lambda **kwargs: (True, ""))  # noqa: ARG005
    monkeypatch.setattr(host_verify, "_sandboxed", lambda argv, *args, **kwargs: list(argv))  # noqa: ARG005
    monkeypatch.setattr(host_verify.subprocess, "Popen", lambda *args, **kwargs: FakeProc())  # noqa: ARG005

    code, _output, problem = host_verify._run(
        ["/home/user/Unity", "-batchmode"], tmp_path, 5
    )
    assert code == 127
    assert problem is not None
    assert "exited 127 inside bwrap" in problem


def test_lir03_masks_hermes_gateway_service_without_touching_host(tmp_path: Path) -> None:
    (tmp_path / ".hermes").mkdir()
    unit = tmp_path / ".config" / "systemd" / "user" / "hermes-gateway.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\nDescription=Hermes Gateway\n", encoding="utf-8")

    args = home_mask_args(tmp_path, include_hermes=True)
    assert unit.is_file()
    # Hermes checks for the unit with lstat(): a /dev/null bind keeps the path
    # present, so the unit directory is replaced with a tmpfs instead.
    idx = args.index(str(unit.parent))
    assert args[idx - 1] == "--tmpfs"
    assert str(unit) not in args


def test_lir04_hermes_installs_bound_rw_when_present(tmp_path: Path) -> None:
    installs = tmp_path / ".hermes" / "installs"
    installs.mkdir(parents=True)
    args = home_mask_args(tmp_path, include_hermes=True)
    idx = args.index(str(installs))
    assert args[idx - 1] == "--bind"
    assert args[idx + 1] == str(installs)


def _write_sections(path: Path, sections: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"{section}\n\nСодержимое раздела.\n" for section in sections)
    path.write_text(body, encoding="utf-8")


def test_lir05_gate_s_in_persists_restore_drill_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    runs = tmp_path / "runs"
    run_dir, state, _event = init_run("bf-lir05", "brownfield", root=runs)
    assert state["restore_drill_passed"] is False
    _write_sections(
        run_dir / "artifacts" / "onboarding-plan.md",
        ["## 1. Исходное состояние", "## 2. Бэкап", "## 3. Восстановление", "## 4. Untouchable Paths"],
    )
    _write_sections(
        run_dir / "artifacts" / "restore-drill.md",
        ["## 1. Метод", "## 2. Команды", "## 3. Результат", "## 4. Вывод"],
    )
    _write_sections(
        run_dir / "artifacts" / "brownfield-audit.md",
        ["## 1. Границы скана", "## 2. Найденное", "## 3. Риски"],
    )
    submit_work(
        "bf-lir05",
        stage_id="s_in",
        role="01-smart-interviewer",
        artifacts=["artifacts/onboarding-plan.md", "artifacts/restore-drill.md"],
        root=runs,
    )
    submit_work(
        "bf-lir05",
        stage_id="s_in",
        role="08-software-architect",
        artifacts=["artifacts/brownfield-audit.md"],
        root=runs,
    )
    token = make_approval_token(
        key=b"a" * 32,
        run_id="bf-lir05",
        subject="gate_s_in",
        approver="human:reviewer",
        action="approve",
    )
    gate_approve(
        "bf-lir05",
        gate_id="gate_s_in",
        approver="human:reviewer",
        evidence=["restore drill PASS"],
        root=runs,
        approval_token=token,
    )
    assert load_state(run_dir)["restore_drill_passed"] is True
    raw = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert raw["restore_drill_passed"] is True
    assert raw["stage_status"]["s_in"] == "accepted"


def test_lir06_deepseek_modular_reasoning_fallback(tmp_path: Path) -> None:
    model = "deepseek/deepseek-v4.1-flash-1214"
    assert resolve_reasoning_effort(model, "medium") == "high"
    assert resolve_reasoning_effort(model, "low") == "low"
    assert resolve_reasoning_effort("other/model", "medium") == "medium"

    executor = HermesExecutor(model=model, reasoning="medium", sandbox=False)
    cmd = executor.command(
        "hello",
        tmp_path,
        tmp_path / "usage.json",
        prompt_file=tmp_path / "prompt.md",
    )
    idx = cmd.index("--reasoning")
    assert cmd[idx + 1] == "high"


def test_lir07_doctor_reports_optional_when_operator_yaml_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("FACTORY_OPERATOR_CONFIG", raising=False)
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    from factory.verify.core import doctor_report

    report = doctor_report()
    cred = report["credential_proxy"]
    assert cred is not None
    if not cred.get("configured"):
        assert cred.get("optional") is True
        assert "operator_resolution_failed" not in cred


def test_lir07_doctor_prints_optional_proxy_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from factory.cli.commands import doctor as doctor_cli

    details = {
        "roles": 1,
        "templates": 1,
        "schemas": 1,
        "stages": 1,
        "artifacts": 1,
        "modes": ["nano"],
        "credential_proxy": {"configured": False, "optional": True},
    }
    envelope = {"ok": True, "errors": [], "warnings": [], "details": details}
    monkeypatch.setattr(doctor_cli, "collect_doctor_report", lambda **kwargs: envelope)  # noqa: ARG005
    args = SimpleNamespace(json=False, strict=False, strict_lock=False)
    assert doctor_cli.cmd_doctor(args) == 0
    assert "optional; create ~/.config/factory/operator.yaml to enable" in capsys.readouterr().out


def test_lir08_warn_missing_tests_dir_suggests_existing_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "Assets" / "_Project" / "Tests" / "EditMode").mkdir(parents=True)
    suggestions = _warn_missing_tests_dir(
        "brownfield",
        "Assets/_Project",
        "Assets/Tests",
        base=tmp_path,
    )
    captured = capsys.readouterr()
    assert "Assets/_Project/Tests" in suggestions
    assert "WARNING: --tests-dir 'Assets/Tests' does not exist." in captured.err

    assert _warn_missing_tests_dir("nano", "Assets/_Project", "Assets/Tests", base=tmp_path) == []
    assert _warn_missing_tests_dir("brownfield", "Assets/_Project", "Assets/_Project/Tests", base=tmp_path) == []
