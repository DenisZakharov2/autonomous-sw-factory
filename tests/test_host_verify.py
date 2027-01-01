"""Host replay of a verifier report: unit and sandbox tests."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from factory import config as config_module
from factory.config import ConfigError, load_budget
from factory.host_verify import (
    _matches,
    _normalise,
    _output_mismatch,
    _product_has_files,
    replay_report,
)
from factory.runtime.sandbox import sandbox_usable

BASE = "default_max_attempts: 3\nmax_veto_retries: 3\n"


def _budget(tmp_path: Path, monkeypatch, extra: str):
    monkeypatch.setattr(config_module, "PACKAGE_ROOT", tmp_path)
    (tmp_path / "budget.yaml").write_text(BASE + extra, encoding="utf-8")
    return load_budget()


def _report(path: Path, blocks, verdict: str = "PASS") -> Path:
    lines = [
        "# Отчёт",
        "",
        "## 1. Проверено",
        "",
        "- Предмет проверки: `stage s4_build`",
        "",
        "## 2. Проверки",
        "",
    ]
    for index, (command, code, output) in enumerate(blocks, 1):
        lines += [
            f"### Проверка {index}: проверка {index}",
            "",
            f"- Команда: `{command}`",
            f"- Код возврата: `{code}`",
            "- Вывод:",
            "",
            "```text",
            output,
            "```",
            "",
        ]
    lines += ["## 3. Вердикт", "", f"- Вердикт: {verdict}", "- Причина: `проверено`", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _works() -> bool:
    """The replay sandbox works here — the capability probe, not the binary."""
    return sandbox_usable(network=False)


def _product(root: Path, passing: bool = True) -> None:
    tests = root / "product" / "tests"
    tests.mkdir(parents=True)
    body = "def test_ok():\n    assert True\n"
    if not passing:
        body = "def test_bad():\n    assert False\n"
    (tests / "test_sample.py").write_text(body, encoding="utf-8")


def test_a_shell_in_the_allowlist_is_a_config_error(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="may not run"):
        _budget(tmp_path, monkeypatch, "verify_commands:\n  - ['bash', '-c', 'true']\n")


def test_a_malformed_allowlist_is_a_config_error(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="argv lists"):
        _budget(tmp_path, monkeypatch, "verify_commands: 'pytest'\n")


def test_the_timeout_has_ceilings(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="verify_timeout_s"):
        _budget(tmp_path, monkeypatch, "verify_timeout_s: 0\n")
    with pytest.raises(ConfigError, match="verify_timeout_s"):
        _budget(tmp_path, monkeypatch, "verify_timeout_s: 99999\n")


def test_the_command_cap_has_ceilings(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="verify_max_commands"):
        _budget(tmp_path, monkeypatch, "verify_max_commands: 0\n")
    with pytest.raises(ConfigError, match="verify_max_commands"):
        _budget(tmp_path, monkeypatch, "verify_max_commands: 1000\n")


def test_an_unknown_output_mode_is_a_config_error(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="verify_output"):
        _budget(tmp_path, monkeypatch, 'verify_output: "sometimes"\n')


def test_a_valid_block_is_read_with_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "factory.host_verify.load_budget",
        lambda: {"verify_commands": [["python3", "-m", "pytest"]]},
    )
    from factory.host_verify import config

    data = config()
    assert data["commands"] == [["python3", "-m", "pytest"]]
    assert data["timeout_s"] == 600
    assert data["max_commands"] == 10
    assert data["require_for_pass"] is True
    assert data["output"] == "strict"


def test_the_allowlist_matches_an_argv_head():
    prefix = ["python3", "-m", "pytest"]
    assert _matches(["python3", "-m", "pytest", "-q", "product"], prefix)
    assert not _matches(["python3", "-m", "pytesthtml"], prefix)
    assert not _matches(["python3", "-m", "unittest"], prefix)
    assert not _matches(["python3"], prefix)


def test_timings_are_normalised_on_both_sides():
    assert _normalise("Ran 3 tests in 0.003s") == _normalise("Ran 3 tests in 1.2s")
    assert _normalise("1 passed in 0.003s") == _normalise("1 passed in 12.5s")


def test_the_report_may_omit_lines_but_not_invent_them():
    actual = "collecting\n1 passed in 0.02s\n"
    assert _output_mismatch("collecting\n1 passed in 0.01s", actual) is None
    assert _output_mismatch("1 passed in 0.01s", actual) is None
    # An output block that is only an omission marker claims nothing that was
    # printed: under strict comparison that cannot be evidence for PASS.
    assert _output_mismatch("...", actual) is not None
    assert _output_mismatch("all 42 requirements covered", actual) is not None


def test_the_report_output_keeps_its_order():
    actual = "first\nsecond\nlast\n"
    assert _output_mismatch("first\nlast", actual) is None
    assert _output_mismatch("last\nfirst", actual) is not None


def test_product_roots_come_from_the_mode_registry(tmp_path):
    run = tmp_path / "run-01"
    green = run / "product" / "src"
    green.mkdir(parents=True)
    (green / "todo.py").write_text("NAME = 'todo'\n", encoding="utf-8")
    assert _product_has_files(run)
    brownfield = {"artifacts": {"product_src": {"path": "src/"}}}
    assert not _product_has_files(run, brownfield)
    seeded = run / "src"
    seeded.mkdir(parents=True)
    (seeded / "main.py").write_text("print('ok')\n", encoding="utf-8")
    assert _product_has_files(run, brownfield)


def test_product_detection_does_not_follow_directory_symlinks(tmp_path):
    run = tmp_path / "run-01"
    (run / "product").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("x = 1\n", encoding="utf-8")
    try:
        (run / "product" / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    assert not _product_has_files(run)


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_a_venv_under_tmp_is_rebound_after_the_tmpfs(tmp_path, monkeypatch):
    """CI installs the factory into /tmp/sdist-venv; the replay must see it."""
    import sys

    from factory.host_verify import _sandboxed

    prefix = Path("/tmp") / f"sdist-venv-{os.getpid()}"  # noqa: S108
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(prefix / "bin" / "python"))
    command = _sandboxed(["python3", "-m", "pytest"], tmp_path)
    tmpfs = next(
        index
        for index, token in enumerate(command)
        if token == "/tmp" and command[index - 1] == "--tmpfs"  # noqa: S105,S108
    )
    rebound = command.index(str(prefix))
    assert tmpfs < rebound
    assert command[rebound - 1] == "--ro-bind"
    assert command[rebound + 1] == str(prefix)


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
class TestReplay:
    def test_a_truthful_pass_is_replayed(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root)
        report = _report(root / "verification.md", [
            ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
            ("python3 -m pytest -q product/tests", 0, "1 passed in 0.02s"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root)
        assert result.ok, result.errors
        assert result.executed == 2
        assert any("host replay" in item for item in result.evidence)

    def test_a_claimed_pass_that_fails_is_refused(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root, passing=False)
        report = _report(root / "verification.md", [
            ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
            ("python3 -m unittest discover -s product", 0, "OK"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root)
        assert not result.ok
        assert any(
            "exit 1" in error and "claims exit 0" in error for error in result.errors
        ), result.errors

    def test_an_invented_output_line_is_refused(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root)
        report = _report(root / "verification.md", [
            ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
            ("python3 -m pytest -q product/tests", 0, "all 42 requirements covered"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root)
        assert not result.ok
        assert any("did not produce that line" in error for error in result.errors), result.errors

    def test_a_check_that_is_not_allowlisted_is_not_run(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root)
        marker = tmp_path / "pwned"
        report = _report(root / "verification.md", [
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
            (f"bash -c 'touch {marker}'", 0, "touched"),
            ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
        ])
        result = replay_report(report, root)
        assert result.ok, result.errors
        assert result.executed == 1
        assert result.skipped == 2
        assert not marker.exists()

    def test_no_replayable_check_refuses_a_product_pass(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root)
        marker = tmp_path / "pwned"
        report = _report(root / "verification.md", [
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
            (f"bash -c 'touch {marker}'", 0, "touched"),
            ("test -r product/src", 0, "readable"),
        ])
        result = replay_report(report, root)
        assert not result.ok
        assert any("no replayable check" in error for error in result.errors), result.errors
        assert not marker.exists()

    def test_a_failing_check_cannot_evidence_a_pass(self, tmp_path):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        _product(root, passing=False)
        report = _report(root / "verification.md", [
            ("python3 -m pytest -q product", 1, "1 failed in 0.02s"),
            ("python3 -m pytest -q product/tests", 1, "1 failed in 0.02s"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root)
        assert not result.ok
        assert any("failing check cannot be the evidence" in error for error in result.errors), result.errors

    def test_a_task_report_needs_no_replayable_check(self, tmp_path):
        root = tmp_path / "run-01"
        _product(root)
        report = _report(root / "verification.md", [
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
            ("test -r product/src", 0, "readable"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root, require_executable=False)
        assert result.ok, result.errors

    def test_an_empty_product_needs_no_replayable_check(self, tmp_path):
        root = tmp_path / "run-01"
        root.mkdir()
        report = _report(root / "verification.md", [
            ("factory verify --run-id run-01 --stage s15_quarantine", 0, "VERIFY OK"),
            ("test -r artifacts/security-review-skills.md", 0, "readable"),
            ("factory verify --run-id run-01 --stage s15_quarantine", 0, "VERIFY OK"),
        ])
        result = replay_report(report, root, require_executable=True)
        assert result.ok, result.errors

    def test_a_timeout_refuses_the_pass(self, tmp_path, monkeypatch):
        if not _works():
            pytest.skip("bubblewrap cannot create a namespace here")
        root = tmp_path / "run-01"
        tests = root / "product" / "tests"
        tests.mkdir(parents=True)
        (tests / "test_slow.py").write_text(
            "import time\n\ndef test_slow():\n    time.sleep(5)\n", encoding="utf-8"
        )
        report = _report(root / "verification.md", [
            ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
            ("python3 -m pytest -q product/tests", 0, "1 passed in 0.02s"),
            ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ])
        monkeypatch.setattr(
            "factory.host_verify.config",
            lambda: {
                "commands": [["python3", "-m", "pytest"]],
                "timeout_s": 1,
                "max_commands": 10,
                "require_for_pass": True,
                "output": "strict",
            },
        )
        result = replay_report(report, root)
        assert not result.ok
        assert any("did not finish within" in error for error in result.errors), result.errors


def _replay_cfg(monkeypatch, **overrides):
    cfg = {
        "commands": [["python3", "-m", "pytest"]],
        "timeout_s": 60,
        "max_commands": 10,
        "require_for_pass": True,
        "output": "strict",
    }
    cfg.update(overrides)
    monkeypatch.setattr("factory.host_verify.config", lambda: cfg)
    return cfg


def _planned_report(tmp_path):
    root = tmp_path / "run-01"
    _product(root)
    report = _report(root / "verification.md", [
        ("python3 -m pytest -q product", 0, "1 passed in 0.02s"),
    ])
    return root, report


def test_an_unusable_sandbox_refuses_the_pass_without_blaming_the_report(tmp_path, monkeypatch):
    """bwrap is installed but `--unshare-net` fails: infra, not a lying report."""
    _replay_cfg(monkeypatch)
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (False, "loopback: Failed RTM_NEWADDR"),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.sandbox_available", lambda *a, **k: True)  # noqa: ARG005
    root, report = _planned_report(tmp_path)

    result = replay_report(report, root)

    assert not result.ok
    assert any("unusable" in error for error in result.errors), result.errors
    assert any("loopback: Failed RTM_NEWADDR" in error for error in result.errors), result.errors
    assert not any("the report claims" in error for error in result.errors), result.errors
    assert result.executed == 0


def test_an_unusable_sandbox_refuses_a_pass_with_no_replayable_check(tmp_path, monkeypatch):
    _replay_cfg(monkeypatch)
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (False, "loopback: Failed RTM_NEWADDR"),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.sandbox_available", lambda *a, **k: True)  # noqa: ARG005
    root = tmp_path / "run-01"
    _product(root)
    report = _report(root / "verification.md", [
        ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
    ])

    result = replay_report(report, root)

    assert not result.ok
    assert any("unusable" in error for error in result.errors), result.errors


def test_a_missing_bubblewrap_on_linux_refuses_the_pass(tmp_path, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("the fail-closed branch is Linux-specific")
    _replay_cfg(monkeypatch)
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (False, "bubblewrap is not installed"),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.sandbox_available", lambda *a, **k: False)  # noqa: ARG005
    root, report = _planned_report(tmp_path)

    result = replay_report(report, root)

    assert not result.ok
    assert any("not installed" in error for error in result.errors), result.errors
    assert any("verify_require_for_pass=false" in error for error in result.errors), result.errors


def test_a_missing_bubblewrap_off_linux_is_a_platform_skip(tmp_path, monkeypatch):
    _replay_cfg(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (False, "bubblewrap is not installed"),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.sandbox_available", lambda *a, **k: False)  # noqa: ARG005
    root, report = _planned_report(tmp_path)

    result = replay_report(report, root)

    assert result.ok, result.errors
    assert result.executed == 0
    assert any("host replay skipped" in item for item in result.evidence), result.evidence


def test_an_exit_mismatch_error_carries_the_host_output_tail(tmp_path, monkeypatch):
    _replay_cfg(monkeypatch)
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (True, ""),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.sandbox_available", lambda *a, **k: True)  # noqa: ARG005
    monkeypatch.setattr(
        "factory.host_verify._run",
        lambda *a: (  # noqa: ARG005
            1,
            "collecting\nFAILED product/tests/test_sample.py::test_ok\n1 failed in 0.02s\n",
            None,
        ),
    )
    root, report = _planned_report(tmp_path)

    result = replay_report(report, root)

    assert not result.ok
    assert any("host output:" in error for error in result.errors), result.errors
    assert any("1 failed" in error for error in result.errors), result.errors


def test_empty_verify_commands_cannot_evidence_a_product_pass(tmp_path, monkeypatch):
    _replay_cfg(monkeypatch, commands=[])
    root, report = _planned_report(tmp_path)

    result = replay_report(report, root)

    assert not result.ok
    assert any("verify_commands is empty" in error for error in result.errors), result.errors


def test_run_reports_an_unusable_sandbox_as_infrastructure(tmp_path, monkeypatch):
    from factory.host_verify import _run

    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (False, "loopback: Failed RTM_NEWADDR"),  # noqa: ARG005
    )
    exit_code, output, problem = _run(["python3", "-m", "pytest"], tmp_path, 5)

    assert exit_code is None
    assert output == ""
    assert problem is not None and problem.startswith("sandbox unavailable: loopback")


def test_a_brownfield_replay_runs_from_the_project_root(tmp_path, monkeypatch):
    """`runs/<run_id>` sits two levels below the repository a brownfield run
    edits.  A verifier's `python3 scripts/...` command was run at the root —
    replaying it from the run directory would fail an honest check."""
    if not _works():
        pytest.skip("bubblewrap cannot create a namespace here")
    project = tmp_path / "Game"
    (project / "scripts").mkdir(parents=True)
    (project / "scripts" / "check.py").write_text("print('ok-27')\n", encoding="utf-8")
    run = project / "runs" / "run-01"
    run.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    monkeypatch.setattr("factory.state.load_state", lambda run_dir: {"mode": "brownfield"})  # noqa: ARG005
    _replay_cfg(monkeypatch, commands=[["python3", "scripts/check.py"]])
    report = _report(run / "verification.md", [
        ("python3 scripts/check.py", 0, "ok-27"),
        ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
        ("factory verify --run-id run-01 --stage s4_build", 0, "VERIFY OK"),
    ])
    result = replay_report(report, run)
    assert result.ok, result.errors
    assert result.executed == 1

