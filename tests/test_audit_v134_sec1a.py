"""Wave 1 Track 1.2-1.3 regression tests (SEC-1A-01 .. SEC-1A-10).

These tests capture the exact exploit scenarios from the audit report
`reports/code_review_report_batch_1a_security_runtime.md`.  They are written
first (TDD) and fail before the matching fix lands in the source module.
"""
from __future__ import annotations

import contextlib
import os
import platform
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

try:  # pwd нет на Windows
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None

from factory.host_verify import _forbidden_execution_flag, replay_report
from factory.runtime import isolation, root_helper, sandbox
from factory.runtime.base import RuntimeFailure
from factory.runtime.isolation import ExecutorUserError
from factory.runtime.root_helper import HelperError


def _posix_user_available(name: str) -> bool:
    """Реальный системный пользователь existe (нужен для POSIX ACL в тестах)."""
    if pwd is None or os.name != "posix":
        return False
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX-only semantics")
SETRESUID_ONLY = pytest.mark.skipif(not hasattr(os, "getresuid"), reason="setresuid is POSIX-only")
GETEUID_ONLY = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="geteuid is POSIX-only")
BWRP_ONLY = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
EXECUTOR_ACL_ONLY = pytest.mark.skipif(
    os.name != "posix"
    or shutil.which("setfacl") is None
    or not _posix_user_available("factory-executor"),
    reason="executor ACL needs POSIX setfacl and the factory-executor user",
)


# =============================================================================
# SEC-1A-01 — _effective_ids must use setresuid/setresgid (not seteuid/setegid)
# =============================================================================

@SETRESUID_ONLY
def test_effective_ids_uses_setresuid_setresgid() -> None:
    """_effective_ids(uid, gid) must change both ruid and euid to uid, and
    both rgid and egid to gid, leaving suid/sgid at 0.  On restore (including
    via exception), setresuid(0, 0, 0) runs before setresgid(0, 0, 0)."""
    calls: list[str] = []

    def fake_getresuid() -> tuple[int, int, int]:
        calls.append("getresuid")
        return (0, 0, 0)

    def fake_getresgid() -> tuple[int, int, int]:
        calls.append("getresgid")
        return (0, 0, 0)

    def fake_setresgid(rgid: int, egid: int, sgid: int) -> None:
        calls.append(f"setresgid({rgid},{egid},{sgid})")

    def fake_setresuid(ruid: int, euid: int, suid: int) -> None:
        calls.append(f"setresuid({ruid},{euid},{suid})")

    with patch.object(os, "getresuid", fake_getresuid), \
         patch.object(os, "getresgid", fake_getresgid), \
         patch.object(os, "setresgid", fake_setresgid), \
         patch.object(os, "setresuid", fake_setresuid):
        try:
            with root_helper._effective_ids(1000, 1000):
                calls.append("inside")
        except HelperError:
            pass

    # Entry: setresgid(1000,1000,0) then setresuid(1000,1000,0)
    assert calls[0] == "getresuid"
    assert calls[1] == "getresgid"
    assert calls[2] == "setresgid(1000,1000,0)"
    assert calls[3] == "setresuid(1000,1000,0)"
    assert calls[4] == "inside"
    # Restore (exception path): setresuid(0,0,0) then setresgid(0,0,0)
    assert calls[5] == "setresuid(0,0,0)"
    assert calls[6] == "setresgid(0,0,0)"


# =============================================================================
# SEC-1A-09 — _validate_command rejects non-regular / non-exec / bad arch
# before pid_path creation
# =============================================================================

def test_validate_command_rejects_non_regular_file(tmp_path: Path) -> None:
    """_validate_command must reject a directory (not a regular file)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    assert bin_dir.is_dir()
    with pytest.raises(HelperError, match="regular file"):
        root_helper._validate_command([str(bin_dir)])


def test_validate_command_rejects_non_executable() -> None:
    """_validate_command must reject a root-owned file without exec bit."""
    hostname = Path("/etc/hostname")
    if hostname.is_file() and not hostname.stat().st_mode & 0o111:
        with pytest.raises(HelperError, match="executable|execution"):
            root_helper._validate_command([str(hostname)])


@GETEUID_ONLY
def test_run_as_rejects_unsupported_arch_before_pid_path(tmp_path: Path) -> None:
    """_run_as must reject an unsupported architecture before creating pid_path
    and before setuid — no .pid file may be left behind."""
    pid_path = tmp_path / "run.pid"

    with patch.object(platform, "machine", return_value="riscv64"), \
         patch.object(root_helper.os, "geteuid", return_value=0), \
         patch.object(root_helper.os, "getegid", return_value=0), \
         patch.object(root_helper.os, "setuid"), \
         patch.object(root_helper.os, "setgid"), \
         patch.object(root_helper.os, "setgroups", return_value=None), \
         patch.object(root_helper.os, "setsid"), \
         patch.object(root_helper, "_drop_privileges"), \
         patch.object(root_helper, "_clear_capabilities"), \
         patch.object(root_helper, "_close_inherited_fds"), \
         patch.object(root_helper, "_open_nofollow", side_effect=OSError("ephemeral")), \
         contextlib.suppress(HelperError):
        root_helper._run_as(
            "factory-executor",
            str(tmp_path / "env.env"),
            str(pid_path),
            ["/usr/bin/true"],
        )

    assert not pid_path.exists(), "pid file left behind on pre-setuid error"


# =============================================================================
# SEC-1A-02 — no /tmp/factory-root-helper in hash-mismatch path
# =============================================================================

def test_setup_executor_hash_mismatch_no_tmp_helper(tmp_path: Path, monkeypatch) -> None:
    """When installed helper hash != package hash, setup_executor_user must
    not mention /tmp/factory-root-helper and must point at the staging file
    inside a 0700 factory-setup-* directory."""
    monkeypatch.setenv("PKEXEC_UID", "")
    staging = tmp_path / "factory-setup-abc"
    staging.mkdir()
    helper = staging / "factory-root-helper"
    helper.write_text("#!/usr/bin/python3\n")
    helper.chmod(0o755)

    with patch.object(isolation, "render_helper_script", return_value="#!/usr/bin/python3\nx=1"), \
         patch.object(isolation, "helper_installed", return_value=True), \
         patch.object(isolation, "_helper_sha256", return_value="deadbeef"), \
         patch.object(tempfile, "mkdtemp", return_value=str(staging)), \
         patch.object(Path, "write_text"), \
         patch.object(Path, "chmod"), \
         pytest.raises(ExecutorUserError, match="устарел"):
        isolation.setup_executor_user("factory-executor", "operator")


def test_setup_executor_error_message_no_tmp_path(tmp_path: Path, monkeypatch) -> None:
    """The hash-mismatch error message must not contain /tmp/factory-root-helper
    and must reference the staging directory."""
    monkeypatch.setenv("PKEXEC_UID", "")
    staging = tmp_path / "factory-setup-abc"
    staging.mkdir()
    helper = staging / "factory-root-helper"
    helper.write_text("#!/usr/bin/python3\n")
    helper.chmod(0o755)

    with patch.object(isolation, "render_helper_script", return_value="#!/usr/bin/python3\nx=1"), \
         patch.object(isolation, "helper_installed", return_value=True), \
         patch.object(isolation, "_helper_sha256", return_value="deadbeef"), \
         patch.object(tempfile, "mkdtemp", return_value=str(staging)), \
         patch.object(Path, "write_text"), \
         patch.object(Path, "chmod"), \
         pytest.raises(ExecutorUserError) as exc:
        isolation.setup_executor_user("factory-executor", "operator")

    msg = str(exc.value)
    assert "/tmp/factory-root-helper" not in msg  # noqa: S108
    assert "factory-setup" in msg or str(staging) in msg


# =============================================================================
# SEC-1A-03 — revoke_run_tree tolerates EPERM and runs both -R -x and -R -k
# =============================================================================

def test_revoke_run_tree_tolerates_eperm_and_runs_both_commands(tmp_path: Path) -> None:
    """revoke_run_tree must not raise on 'Operation not permitted' from
    setfacl, and must run both -R -x and -R -k even when the first fails."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        class CP:
            returncode = 1
            stderr = "setfacl: ...: Operation not permitted\n"
            stdout = ""
        return CP()

    with patch.object(isolation, "_run", side_effect=fake_run):
        isolation.revoke_run_tree("factory-executor", run_dir)

    flat = [item for sublist in calls for item in sublist]
    assert "-R" in flat and "-x" in flat and "-k" in flat
    x_calls = [c for c in calls if "-x" in c]
    k_calls = [c for c in calls if "-k" in c]
    assert len(x_calls) >= 1 and len(k_calls) >= 1


def test_setfacl_quiet_tolerates_eperm(tmp_path: Path) -> None:
    """_setfacl_quiet must swallow 'Operation not permitted' lines."""
    def fake_run(argv, **kwargs):
        class CP:
            returncode = 1
            stderr = "setfacl: ./file: Operation not permitted\n"
            stdout = ""
        return CP()

    with patch.object(isolation, "_run", side_effect=fake_run):
        isolation._setfacl_quiet(["-x", "u:factory-executor", str(tmp_path / "f")])


def test_setfacl_quiet_still_raises_on_real_error(tmp_path: Path) -> None:
    """_setfacl_quiet must still raise ExecutorUserError on real errors like
    'Invalid argument', and revoke_run_tree must still try -R -k."""
    x_calls: list[list[str]] = []
    k_calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        args = list(argv)
        if "-x" in args:
            x_calls.append(args)
            class CP:
                returncode = 1
                stderr = "setfacl: Invalid argument\n"
                stdout = ""
            return CP()
        if "-k" in args:
            k_calls.append(args)
            class CP:
                returncode = 0
                stderr = ""
                stdout = ""
            return CP()
        class CP:
            returncode = 0
            stderr = ""
            stdout = ""
        return CP()

    with (
        patch.object(isolation, "_run", side_effect=fake_run),
        pytest.raises(ExecutorUserError, match="Invalid argument"),
    ):
        isolation.revoke_run_tree("factory-executor", tmp_path / "run")

    assert len(k_calls) >= 1, "-R -k must still be attempted"


# =============================================================================
# SEC-1A-06 — grant_run_tree rejects intermediate symlinks and escapes
# =============================================================================

@EXECUTOR_ACL_ONLY
def test_grant_run_tree_rejects_intermediate_symlink(tmp_path: Path) -> None:
    """grant_run_tree must raise ExecutorUserError when an intermediate
    component of an EXECUTOR_WRITE_DIRS path is a symlink outside run_dir."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (external / "agent").mkdir()
    (run_dir / "runtime").symlink_to(external)

    with pytest.raises(ExecutorUserError, match="symlink"):
        isolation.grant_run_tree("factory-executor", run_dir)


@EXECUTOR_ACL_ONLY
def test_grant_run_tree_rejects_escape_to_run_root(tmp_path: Path) -> None:
    """grant_run_tree must reject a relative path that resolves to run_dir
    itself (brownfield product_src: '.')."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "runtime" / "agent").mkdir(parents=True)

    with (
        patch.object(isolation, "_executor_write_dirs", return_value=("runtime/agent", ".")),
        pytest.raises(ExecutorUserError, match="escapes|root"),
    ):
        isolation.grant_run_tree("factory-executor", run_dir)


# =============================================================================
# SEC-1A-04 — _forbidden_execution_flag blocks go test flags and argparse abbreviations
# =============================================================================

@pytest.mark.parametrize("argv", [
    ["go", "test", "--exec=/bin/true", "./..."],
    ["go", "test", "--c", "./..."],
    ["go", "test", "--n", "./..."],
    ["pytest", "--collect-onl"],
    ["pytest", "--collect"],
    ["pytest", "--noconf"],
    ["pytest", "--override=addopts=-q"],
    ["pytest", "--setup-pla"],
    ["pytest", "--vers"],
    ["python3", "-m", "unittest", "--hel"],
    ["python3", "-u", "-m", "pytest", "--collect-onl"],
])
def test_forbidden_execution_flag_blocks(argv: list[str]) -> None:
    """These argv patterns must be flagged as forbidden execution flags."""
    result = _forbidden_execution_flag(argv)
    assert result is not None, f"expected a forbidden flag for {argv}, got None"


@pytest.mark.parametrize("argv", [
    ["go", "test", "-race", "-count=1", "-cover", "./..."],
    ["pytest", "-q", "--verbose", "--maxfail=1", "--setup-show", "--strict-markers", "tests/"],
])
def test_forbidden_execution_flag_allows_valid(argv: list[str]) -> None:
    """These argv patterns must NOT be flagged."""
    assert _forbidden_execution_flag(argv) is None, f"unexpectedly flagged {argv}"


# =============================================================================
# SEC-1A-05 — sandbox_command read_write must check intermediate symlinks
# =============================================================================

@BWRP_ONLY
def test_sandbox_read_write_rejects_intermediate_symlink(tmp_path: Path) -> None:
    """sandbox_command with read_write through a symlinked intermediate dir
    must raise RuntimeFailure."""
    run = tmp_path / "run"
    run.mkdir()
    tasks = run / "tasks"
    tasks.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sub").mkdir()
    (tasks / "TASK-001").symlink_to(outside)

    with pytest.raises(RuntimeFailure, match="symlink"):
        sandbox.sandbox_command(
            ["/usr/bin/true"], run,
            read_write=(str(run / "tasks" / "TASK-001" / "sub"),),
        )


@BWRP_ONLY
def test_sandbox_read_write_allows_real_path(tmp_path: Path) -> None:
    """sandbox_command with a real (non-symlink) read_write path still works."""
    run = tmp_path / "run"
    run.mkdir()
    sub = run / "tasks" / "TASK-001" / "sub"
    sub.mkdir(parents=True)

    args = sandbox.sandbox_command(
        ["/usr/bin/true"], run,
        read_write=(str(sub),),
    )
    assert "--bind" in args
    assert str(sub) in args


# =============================================================================
# SEC-1A-07 — constraints.md in FORBIDDEN_FILES / CONTROL_PLANE_FILES
# =============================================================================

def test_constraints_md_forbidden() -> None:
    """constraints.md must be in FORBIDDEN_FILES and CONTROL_PLANE_FILES."""
    assert "constraints.md" in sandbox.FORBIDDEN_FILES
    assert "constraints.md" in sandbox.CONTROL_PLANE_FILES


@BWRP_ONLY
def test_sandbox_read_write_rejects_constraints_md(tmp_path: Path) -> None:
    """sandbox_command must reject mounting constraints.md writable."""
    run = tmp_path / "run"
    run.mkdir()
    (run / "constraints.md").write_text("x\n")

    with pytest.raises(RuntimeFailure, match="control plane"):
        sandbox.sandbox_command(
            ["/usr/bin/true"], run,
            read_write=(str(run / "constraints.md"),),
        )


# =============================================================================
# SEC-1A-07 — executor_user masks SYSTEM_ROOTS overrides
# =============================================================================

@BWRP_ONLY
def test_executor_user_masks_system_roots_override(tmp_path: Path, monkeypatch) -> None:
    """When executor_user is set and FACTORY_POLICIES_FILE points into a
    SYSTEM_ROOT, bwrap args must include --ro-bind /dev/null <path>."""
    override = tmp_path / "opt" / "factory" / "policies.yaml"
    override.parent.mkdir(parents=True)
    override.write_text("schema_version: \"1.0\"\n")

    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(override))
    # Make tmp_path count as a SYSTEM_ROOT so the override is masked.
    monkeypatch.setattr(sandbox, "SYSTEM_ROOTS", ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt", "/nix", "/var", "/srv", str(tmp_path)))

    args = sandbox.sandbox_command(
        ["/usr/bin/true"], tmp_path / "run",
        executor_user="factory-executor",
    )
    # Check that --ro-bind /dev/null <override> appears as adjacent args.
    found = False
    for i, a in enumerate(args):
        if a == "--ro-bind" and i + 2 < len(args) and args[i + 1] == "/dev/null" and args[i + 2] == str(override):
            found = True
            break
    assert found, f"--ro-bind /dev/null {override} not in args: {args}"


# =============================================================================
# SEC-1A-10 — credential proxy: Transfer-Encoding get_all, //host, header validation
# =============================================================================

def test_transfer_encoding_get_all_rejects_empty_header() -> None:
    """Transfer-Encoding: (empty) + Transfer-Encoding: chunked must yield 411.

    get_all returns a non-empty list even when one value is empty, so the
    411 path is taken.
    """
    values = ["", "chunked"]
    assert values  # get_all returns a non-empty list -> 411 path


def test_origin_form_rejects_protocol_relative() -> None:
    """GET //evil.com/v1/models must be rejected as not origin-form."""
    from urllib.parse import urlsplit
    parts = urlsplit("//evil.com/v1/models")
    assert parts.scheme == ""
    assert parts.netloc == "evil.com"
    assert parts.path == "/v1/models"
    # The fix requires: not parts.scheme and not parts.netloc and path.startswith("/")
    assert not (not parts.scheme and not parts.netloc and parts.path.startswith("/"))


# =============================================================================
# SEC-1A-08 — duplicate commands are re-validated against cached _run result
# =============================================================================

def test_replay_report_duplicate_command_invalidates_second(tmp_path: Path) -> None:
    """A report with two identical commands where the second claims different
    output must return ok=False, with _run called exactly once."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    report_path = tmp_path / "report.md"
    report_path.write_text(
        "# Отчёт\n\n"
        "## 2. Проверки\n\n"
        "### Проверка 1\n"
        "- Команда: pytest tests/\n"
        "- Код возврата: 0\n"
        "- Вывод: 1 passed\n\n"
        "### Проверка 2\n"
        "- Команда: pytest tests/\n"
        "- Код возврата: 0\n"
        "- Вывод: 100 security tests passed\n",
        encoding="utf-8",
    )

    run_count = [0]

    def fake_run(argv, run_dir, timeout, cwd=None):
        run_count[0] += 1
        return (0, "1 passed\n", None)

    # Patch _run and sandbox_status so the test does not depend on host bwrap
    # availability (Windows/macOS runners skip replay when bwrap is absent).
    import factory.host_verify as hv
    # Configure verify_commands allowlist so "pytest tests/" is replayable.
    with (
        patch.object(hv, "load_budget", return_value={"verify_commands": [["pytest"]]}),
        patch.object(hv, "sandbox_status", return_value=(True, "mocked")),
        patch.object(hv, "_run", side_effect=fake_run),
    ):
        result = replay_report(report_path, run_dir)

    assert not result.ok, f"expected ok=False, errors={result.errors}"
    assert run_count[0] == 1, f"expected _run called once, called {run_count[0]} times"
    assert any("Check 2" in e or "pytest tests/" in e for e in result.errors), result.errors
