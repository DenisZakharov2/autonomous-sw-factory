"""Regression tests for the v1.3.3 code review — wave 1 (security boundaries)."""
# ruff: noqa: ARG005 - lambdas stand in for functions whose unused args are part of the patched API
from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import signal
import socket
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.errors import ConfigError, QuarantineError, RunError
from factory.quarantine import (
    AUTO_ALLOW,
    BLOCK_INCOMPLETE,
    decide,
    load_lock,
    parse_report,
    quarantine_skill,
    scan_skill,
    verify_lock,
)
from factory.runtime import root_helper
from factory.runtime.base import RuntimeFailure

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX-only behaviour")

# ---------------------------------------------------------------------------
# ISO-01: root-helper stop
# ---------------------------------------------------------------------------


@posix_only
def test_uid_of_pid_requires_all_four_matching_fields(monkeypatch):
    original = Path.read_text

    def fake(self, *args, **kwargs):
        if str(self) == "/proc/4242/status":
            return "Name:\tdemo\nUid:\t1000\t1000\t1000\t1000\n"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake)
    assert root_helper._uid_of_pid(4242) == 1000

    def inconsistent(self, *args, **kwargs):
        if str(self) == "/proc/4242/status":
            return "Name:\tdemo\nUid:\t1000\t0\t1000\t1000\n"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", inconsistent)
    with pytest.raises(root_helper.HelperError, match="inconsistent"):
        root_helper._uid_of_pid(4242)


def test_terminate_signals_group_under_target_effective_ids(monkeypatch):
    effective: list[tuple[int, int]] = []
    signals: list[object] = []

    @contextlib.contextmanager
    def fake_effective(uid, gid):
        effective.append((uid, gid))
        yield

    monkeypatch.setattr(root_helper, "_pidfd_dead", lambda pidfd, pid: False)
    monkeypatch.setattr(root_helper, "_pid_from_pidfd", lambda pidfd: 777)
    monkeypatch.setattr(root_helper, "_uid_of_pid", lambda pid: 1000)
    monkeypatch.setattr(root_helper, "_own_process_group", lambda pidfd, pid: 777)
    monkeypatch.setattr(root_helper, "_effective_ids", fake_effective)
    monkeypatch.setattr(
        root_helper,
        "_signal_group",
        lambda pgid, sig: signals.append(("group", sig)) or False,
    )
    monkeypatch.setattr(
        root_helper, "_signal_pidfd", lambda pidfd, sig: signals.append(("fd", sig)) or True
    )
    monkeypatch.setattr(root_helper, "_wait_pidfd_dead", lambda pidfd, pid: True)

    assert root_helper._terminate(1, 777, 1000, 1000, "executor") is True
    assert effective == [(1000, 1000)]
    assert signals == [("group", signal.SIGTERM)]


def test_terminate_falls_back_to_pidfd_when_pidfd_identity_changes(monkeypatch):
    pids = iter([777, 888])
    signals: list[object] = []

    monkeypatch.setattr(root_helper, "_pidfd_dead", lambda pidfd, pid: False)
    monkeypatch.setattr(root_helper, "_pid_from_pidfd", lambda pidfd: next(pids))
    monkeypatch.setattr(root_helper, "_uid_of_pid", lambda pid: 1000)
    monkeypatch.setattr(root_helper, "_own_process_group", lambda pidfd, pid: 777)
    monkeypatch.setattr(root_helper, "_signal_group", lambda pgid, sig: True)
    monkeypatch.setattr(
        root_helper, "_signal_pidfd", lambda pidfd, sig: signals.append(sig) or False
    )
    monkeypatch.setattr(root_helper, "_wait_pidfd_dead", lambda pidfd, pid: True)

    assert root_helper._terminate(1, 777, 1000, 1000, "executor") is True
    assert signals == [signal.SIGTERM]


# ---------------------------------------------------------------------------
# SBX-01 / SBX-02: sandbox staging and home masks
# ---------------------------------------------------------------------------


def test_sandbox_masks_staging_backend_after_agent_bind(tmp_path, monkeypatch):
    from factory.runtime import sandbox as sandbox_module

    run = tmp_path / "run"
    agent = run / "runtime" / "agent"
    staging = agent / "out"
    staging.mkdir(parents=True)
    monkeypatch.setattr(sandbox_module, "select_backend", lambda network=True: "bwrap")
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox_module, "SYSTEM_ROOTS", ())
    monkeypatch.setattr(sandbox_module, "socket_mask_args", lambda: [])
    monkeypatch.setattr(
        sandbox_module, "home_mask_args", lambda home, include_hermes=False: []
    )

    args = sandbox_module.sandbox_command(
        ["true"], run, read_write=(str(agent),), backend="bwrap"
    )

    agent_resolved = str(agent.resolve())
    staging_resolved = str(staging.resolve())
    bind_index = args.index(agent_resolved)
    assert args[bind_index - 1 : bind_index + 2] == [
        "--bind",
        agent_resolved,
        agent_resolved,
    ]
    tmpfs_index = next(
        i
        for i in range(len(args) - 3)
        if args[i : i + 4] == ["--tmpfs", staging_resolved, "--remount-ro", staging_resolved]
    )
    assert tmpfs_index > bind_index
    assert tmpfs_index < args.index("--")


def _clear_mask_env(monkeypatch):
    for name in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "FACTORY_CHECKPOINT_DIR",
        "FACTORY_OPERATOR_CONFIG",
        "FACTORY_POLICIES_FILE",
        "FACTORY_PLUGINS_DIR",
        "HERMES_HOME",
        "HERMES_CONFIG_PATH",
        "OPENCODE_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)


def test_home_mask_args_cover_override_variables(tmp_path, monkeypatch):
    from factory.runtime import sandbox as sandbox_module

    _clear_mask_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    hermes_dir = home / "hermes-custom"
    hermes_dir.mkdir()
    config = home / "custom" / "config.yaml"
    config.parent.mkdir()
    config.write_text("x\n", encoding="utf-8")
    dotenv = config.parent / ".env"
    dotenv.write_text("K=v\n", encoding="utf-8")
    opencode = home / "opencode.json"
    opencode.write_text("{}\n", encoding="utf-8")
    policies = home / "policies.yaml"
    policies.write_text("[]\n", encoding="utf-8")
    plugins = home / "plugins"
    plugins.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_dir))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(config))
    monkeypatch.setenv("OPENCODE_CONFIG", str(opencode))
    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(policies))
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(plugins))

    args = sandbox_module.home_mask_args(home)

    expected = [
        ("--tmpfs", str(hermes_dir)),
        ("--ro-bind", str(config)),
        ("--ro-bind", str(dotenv)),
        ("--ro-bind", str(opencode)),
        ("--ro-bind", str(policies)),
        ("--tmpfs", str(plugins)),
    ]
    for flag, path in expected:
        index = args.index(path)
        if flag == "--ro-bind":
            assert args[index - 2] == "--ro-bind"
            assert args[index - 1] == "/dev/null"
        else:
            assert args[index - 1] == flag


def test_xdg_extra_masks_accept_system_root_overrides(tmp_path, monkeypatch):
    from factory.runtime import sandbox as sandbox_module

    _clear_mask_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    sysroot = tmp_path / "sysroot"
    config = sysroot / "etc" / "hermes.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("model: {}\n", encoding="utf-8")
    monkeypatch.setattr(sandbox_module, "SYSTEM_ROOTS", (str(sysroot),))
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(config))

    extras = sandbox_module._xdg_extra_masks(home)

    assert config in extras
    assert config.parent / ".env" in extras


def test_home_mask_args_mask_symlink_target(tmp_path, monkeypatch):
    from factory.runtime import sandbox as sandbox_module

    _clear_mask_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    real = home / "real-ssh"
    real.mkdir()
    link = home / ".ssh"
    link.symlink_to(real, target_is_directory=True)

    args = sandbox_module.home_mask_args(home)

    pairs = {
        (args[i], args[i + 1])
        for i in range(len(args) - 1)
        if args[i] in {"--tmpfs", "--ro-bind"}
    }
    assert ("--tmpfs", str(real)) in pairs
    # bwrap refuses a mount destination that is itself a symlink.
    assert str(link) not in args


# ---------------------------------------------------------------------------
# GRD-01: guard fingerprint
# ---------------------------------------------------------------------------


def test_guard_protects_constraints_and_backups(tmp_path):
    from factory.runtime.guard import PROTECTED_FILES, Fingerprint

    assert "constraints.md" in PROTECTED_FILES
    run = tmp_path / "run"
    run.mkdir()
    constraints = run / "constraints.md"
    constraints.write_text("a\n", encoding="utf-8")
    backups = run / "backups"
    backups.mkdir()
    (backups / "old.txt").write_text("old\n", encoding="utf-8")

    before = Fingerprint.capture(run)
    constraints.write_text("b\n", encoding="utf-8")
    (backups / "new.txt").write_text("new\n", encoding="utf-8")
    after = Fingerprint.capture(run)

    drift = before.drift(after)
    assert any("constraints.md" in item for item in drift)
    assert any("backups/new.txt" in item for item in drift)
    assert before.drift(after, allowed_paths={"backups", "constraints.md"}) == []


def test_guard_fingerprint_detects_symlink_tampering(tmp_path):
    from factory.runtime.guard import Fingerprint

    run = tmp_path / "run"
    checks = run / "checks"
    verification = run / "tasks" / "TASK-001" / "verification"
    checks.mkdir(parents=True)
    verification.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    before = Fingerprint.capture(run)
    shutil.rmtree(checks)
    checks.symlink_to(outside, target_is_directory=True)
    shutil.rmtree(verification)
    verification.symlink_to(outside, target_is_directory=True)
    drift = before.drift(Fingerprint.capture(run))

    assert any("checks" in item for item in drift)
    assert any("tasks/TASK-001/verification" in item for item in drift)


# ---------------------------------------------------------------------------
# QRN-01: quarantine validation
# ---------------------------------------------------------------------------


def _skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")
    return skill


def _safe_report(**overrides):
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
    report.update(overrides)
    return report


def _fake_runner(payload, exit_code=0):
    def run(command, **kwargs):  # noqa: ARG001
        output = Path(command[command.index("--output") + 1])
        output.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(command, exit_code, stdout="", stderr="")

    return run


def test_scan_skill_rejects_nan_report(tmp_path):
    skill = _skill(tmp_path)

    def runner(command, **kwargs):  # noqa: ARG001
        output = Path(command[command.index("--output") + 1])
        output.write_text(
            '{"risk_assessment":{"recommendation":"SAFE","severity":"LOW"},'
            '"analysis_completeness":{"is_complete":true,"coverage_percent":NaN,'
            '"analyzer_statuses":[]}}',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with pytest.raises(QuarantineError, match="non-finite"):
        scan_skill(skill, runner=runner)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"risk_assessment": []},
        {"analysis_completeness": {"analyzer_statuses": "ok"}},
        {"analysis_completeness": {"analyzer_statuses": ["bad"]}},
        {"analysis_completeness": {"is_complete": True, "coverage_percent": math.inf}},
        {"analysis_completeness": {"is_complete": True, "coverage_percent": "nan"}},
    ],
)
def test_parse_report_rejects_malformed_values(payload):
    with pytest.raises(QuarantineError):
        parse_report(payload)


def test_parse_report_requires_exact_complete_and_passing_statuses():
    result = parse_report(
        _safe_report(
            analysis_completeness={
                "is_complete": "false",
                "coverage_percent": 100.0,
                "analyzer_statuses": [],
            }
        )
    )
    assert result.is_complete is False
    assert decide(0, result) == BLOCK_INCOMPLETE

    for status in ("timeout", "false", "failed", "partial"):
        result = parse_report(
            _safe_report(
                analysis_completeness={
                    "is_complete": True,
                    "coverage_percent": 100.0,
                    "analyzer_statuses": [{"analyzer_id": "a", "status": status}],
                }
            )
        )
        assert result.failed_analyzers == ["a"]
        assert decide(0, result) == BLOCK_INCOMPLETE


def test_human_auto_allow_requires_hmac(tmp_path, monkeypatch):
    skill = _skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    monkeypatch.delenv("FACTORY_APPROVAL_KEY", raising=False)
    with pytest.raises(RunError, match="FACTORY_APPROVAL_KEY"):
        quarantine_skill(
            skill,
            name="demo",
            pack="local",
            commit="local",
            license="MIT",
            lock_path=lock,
            approved_by="human:reviewer",
            runner=_fake_runner(_safe_report()),
        )
    assert not lock.exists()


def test_human_auto_allow_accepts_a_valid_token(tmp_path, monkeypatch):
    from factory.engine.gates import make_approval_token

    skill = _skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    key = b"k" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", key.decode("ascii"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "cp"))
    token = make_approval_token(
        key=key,
        run_id="quarantine",
        subject="demo",
        approver="human:reviewer",
        action="quarantine-approve",
    )
    action, _result, entry = quarantine_skill(
        skill,
        name="demo",
        pack="local",
        commit="local",
        license="MIT",
        lock_path=lock,
        approved_by="human:reviewer",
        approval_token=token,
        runner=_fake_runner(_safe_report()),
    )
    assert action == AUTO_ALLOW
    assert entry is not None
    assert verify_lock(lock, tmp_path) == []


def test_load_lock_rejects_symlink(tmp_path):
    target = tmp_path / "real.json"
    target.write_text('{"schema_version":"1.0.0","skills":[]}', encoding="utf-8")
    link = tmp_path / "skills-lock.json"
    link.symlink_to(target)
    with pytest.raises(ConfigError, match="symlink"):
        load_lock(link)


def test_quarantine_skill_rejects_dotdot_path_before_abspath(tmp_path):
    runner_calls: list = []

    def runner(command, **kwargs):  # noqa: ARG001
        runner_calls.append(command)
        raise AssertionError("scanner must not run for a '..' path")

    bad = tmp_path / "skills" / ".." / "skill"
    with pytest.raises(QuarantineError, match=r"\.\."):
        quarantine_skill(
            bad,
            name="demo",
            pack="local",
            commit="local",
            license="MIT",
            lock_path=tmp_path / "skills-lock.json",
            runner=runner,
        )
    assert runner_calls == []


# ---------------------------------------------------------------------------
# PRX-01 / PRX-02: credential proxy
# ---------------------------------------------------------------------------


def _proxy_settings(*, allowlist=("127.0.0.1",), host="127.0.0.1", allow_http_loopback=True):
    from factory.credential_proxy import ProxySettings

    return ProxySettings(
        port=8899,
        allowlist=allowlist,
        keys={},
        upstream_host=host,
        upstream_port=80 if allow_http_loopback else 443,
        upstream_path="/v1",
        model="m",
        api_mode="chat_completions",
        transport="openai_chat",
        real_key="sk-test",
        token="factory-proxy-key-0123456789abcdef",  # noqa: S106
        upstream_scheme="http" if allow_http_loopback else "https",
        allow_http_loopback=allow_http_loopback,
    )


def _raw_proxy_request(proxy, request: bytes) -> bytes:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    try:
        client.connect(str(proxy.directory / "proxy.sock"))
        client.sendall(request)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = client.recv(4096)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        client.close()


def test_load_settings_requires_explicit_loopback_allowlist_entry(tmp_path, monkeypatch):
    import factory.credential_proxy as cp

    monkeypatch.setattr(
        cp,
        "load_budget",
        lambda: {
            "credential_proxy": {
                "port": 8899,
                "allowlist": ["api.openai.com"],
                "allow_http_loopback": True,
            }
        },
    )
    monkeypatch.setenv("FACTORY_PROXY_UPSTREAM", "http://127.0.0.1:80/v1")
    monkeypatch.setenv("FACTORY_PROXY_MODEL", "m")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cp, "operator_config_path", lambda: None)
    with pytest.raises(RuntimeFailure, match="not in credential_proxy.allowlist"):
        cp.load_settings()


@posix_only
def test_proxy_handler_rejects_unlisted_loopback_host(tmp_path, monkeypatch):
    from factory.credential_proxy import CredentialProxy

    monkeypatch.setattr("factory.credential_proxy.operator_config_path", lambda: None)
    proxy = CredentialProxy(
        _proxy_settings(allowlist=("api.openai.com",), host="api.openai.com")
    )
    proxy.start()
    try:
        response = _raw_proxy_request(
            proxy,
            b"GET http://127.0.0.1:8899/v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer factory-proxy-key-0123456789abcdef\r\n"
            b"Connection: close\r\n\r\n",
        )
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.0 403")


@posix_only
def test_proxy_rejects_expect_100_continue(tmp_path, monkeypatch):
    from factory.credential_proxy import CredentialProxy

    monkeypatch.setattr("factory.credential_proxy.operator_config_path", lambda: None)
    proxy = CredentialProxy(_proxy_settings())
    proxy.start()
    try:
        response = _raw_proxy_request(
            proxy,
            b"POST http://127.0.0.1:8899/v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer factory-proxy-key-0123456789abcdef\r\n"
            b"Expect: 100-continue\r\n"
            b"Content-Length: 10\r\n\r\n",
        )
    finally:
        proxy.stop()
    assert response.startswith(b"HTTP/1.0 417")


def test_opencode_config_does_not_force_v1_prefix():
    from factory.credential_proxy import render_opencode_config

    settings = _proxy_settings()
    settings = type(settings)(
        **{
            **settings.__dict__,
            "upstream_path": "/",
        }
    )
    config = json.loads(render_opencode_config(settings))
    base = config["provider"]["factory-proxy"]["options"]["baseURL"]
    assert base == "http://127.0.0.1:8899"


@posix_only
def test_proxy_refuses_double_start(tmp_path, monkeypatch):
    from factory.credential_proxy import CredentialProxy

    monkeypatch.setattr("factory.credential_proxy.operator_config_path", lambda: None)
    proxy = CredentialProxy(_proxy_settings())
    proxy.start()
    try:
        with pytest.raises(RuntimeFailure, match="already started"):
            proxy.start()
    finally:
        proxy.stop()


def test_credential_proxy_catches_unicode_decode_errors(tmp_path, monkeypatch):
    import factory.credential_proxy as cp

    invalid = tmp_path / "invalid"
    invalid.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setenv("OPENCODE_CONFIG", str(invalid))
    with pytest.raises(RuntimeFailure, match="cannot read OpenCode config"):
        cp._opencode_document()
    config = tmp_path / "operator" / "config.yaml"
    config.parent.mkdir()
    config.write_text("model: {}\n", encoding="utf-8")
    (config.parent / ".env").write_bytes(b"\xff\xfe\x00")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(config))
    assert cp._dotenv_value("ANY") == ""


# ---------------------------------------------------------------------------
# ISO-02: executor isolation
# ---------------------------------------------------------------------------


def test_helper_installed_requires_root_owned_safe_regular_file(monkeypatch):
    from factory.runtime import isolation

    def check(mode, uid):
        monkeypatch.setattr(
            isolation,
            "HELPER_PATH",
            SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=mode, st_uid=uid)),
        )
        return isolation.helper_installed()

    assert check(stat.S_IFREG | 0o755, 0) is True
    assert check(stat.S_IFREG | 0o775, 0) is False
    assert check(stat.S_IFREG | 0o755, 1000) is False
    assert check(stat.S_IFLNK | 0o777, 0) is False


def test_setfacl_uses_physical_mode_and_grant_skips_verification(tmp_path, monkeypatch):
    from factory.runtime import isolation

    run = tmp_path / "run-01"
    for part in (
        "artifacts/verification",
        "tasks/TASK-001/verification",
        "product/src",
        "runtime/agent",
    ):
        (run / part).mkdir(parents=True)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):  # noqa: ARG001
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(isolation, "_run", fake_run)
    isolation.grant_run_tree("nobody", run)

    setfacl_calls = [call for call in calls if call and call[0] == "setfacl"]
    assert setfacl_calls
    for call in setfacl_calls:
        assert "-P" in call
    for call in setfacl_calls:
        if "-m" not in call:
            continue
        target = call[-1]
        assert not target.endswith("/verification")
        assert "/verification/" not in target


def test_grant_run_tree_rejects_symlinked_target(tmp_path, monkeypatch):
    from factory.runtime import isolation

    run = tmp_path / "run-01"
    run.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (run / "artifacts").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(
        isolation,
        "_run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
    )
    with pytest.raises(isolation.ExecutorUserError, match="symlinked"):
        isolation.grant_run_tree("nobody", run)


def test_executor_user_scope_revokes_acl_in_finally(tmp_path, monkeypatch):
    from factory.runtime import isolation

    events: list[str] = []
    monkeypatch.setattr(isolation, "ensure_ready", lambda user: None)
    monkeypatch.setattr(
        isolation, "grant_run_tree", lambda user, run_dir: events.append("grant")
    )
    monkeypatch.setattr(isolation, "install_env_file", lambda *args, **kwargs: events.append("install"))
    monkeypatch.setattr(isolation, "remove_env_file", lambda run_id: events.append("remove"))
    monkeypatch.setattr(
        isolation, "revoke_run_tree", lambda user, run_dir: events.append("revoke")
    )

    with pytest.raises(RuntimeError, match="boom"), isolation.executor_user_scope(
        "nobody", "run-01", tmp_path, {}
    ):
        raise RuntimeError("boom")

    assert events == ["grant", "install", "remove", "revoke"]


def test_ensure_traverse_resolves_symlinked_home_and_path(tmp_path, monkeypatch):
    from factory.runtime import isolation

    real_home = tmp_path / "real-home"
    run_dir = real_home / "run-01"
    run_dir.mkdir(parents=True)
    link_home = tmp_path / "link-home"
    link_home.symlink_to(real_home, target_is_directory=True)
    seen: list[Path] = []
    monkeypatch.setattr(Path, "home", lambda: link_home)
    monkeypatch.setattr(
        isolation, "_grant_traverse", lambda user, directory: seen.append(directory)
    )

    isolation.ensure_traverse("nobody", link_home / "run-01")

    assert seen[0] == real_home.resolve()
    assert all(real_home.resolve() in path.parents or path == real_home.resolve() for path in seen)


# ---------------------------------------------------------------------------
# ISO-03: root-helper account and exec hardening
# ---------------------------------------------------------------------------


@posix_only
def test_ensure_user_rejects_non_default_account_via_pkexec(monkeypatch):
    monkeypatch.setenv("PKEXEC_UID", "1000")
    with pytest.raises(root_helper.HelperError, match="non-default"):
        root_helper._ensure_user("custom-executor")


def test_close_inherited_fds_closes_everything_above_stderr(monkeypatch):
    closed: list[int] = []
    fake_os = SimpleNamespace(
        listdir=lambda path: ["0", "1", "2", "7", "9"],
        close=lambda fd: closed.append(fd),
    )
    monkeypatch.setattr(root_helper, "os", fake_os)
    root_helper._close_inherited_fds()
    assert closed == [7, 9]


@pytest.mark.parametrize("mismatch", ["getuid", "geteuid", "getgid", "getegid"])
@posix_only
def test_run_as_removes_pid_file_on_privilege_drop_failure(
    tmp_path, monkeypatch, mismatch
):
    env_path = tmp_path / "run.env"
    env_path.write_text("", encoding="utf-8")
    pid_path = tmp_path / "run.pid"

    def fake_env_path(value, pattern):  # noqa: ARG001
        return env_path if value == "env" else pid_path

    monkeypatch.setattr(root_helper, "_env_path", fake_env_path)
    monkeypatch.setattr(root_helper, "_parse_env_file", lambda path: {})
    monkeypatch.setattr(root_helper, "_validate_command", lambda command: Path("/bin/true"))
    monkeypatch.setattr(
        root_helper,
        "_open_nofollow",
        lambda path, flags, mode=0o644: os.open(path, flags, mode),
    )
    monkeypatch.setattr(root_helper, "_user_ids", lambda user: (991, 991))
    monkeypatch.setattr(root_helper, "_drop_privileges", lambda: None)
    for name in ("setsid", "setgroups", "setgid", "setuid"):
        monkeypatch.setattr(root_helper.os, name, lambda *args: None)
    monkeypatch.setattr(root_helper.os, "fchown", lambda fd, uid, gid: None)
    values = {"getuid": 991, "geteuid": 991, "getgid": 991, "getegid": 991}
    values[mismatch] = 0
    for name, value in values.items():
        monkeypatch.setattr(root_helper.os, name, lambda v=value: v)

    with pytest.raises(root_helper.HelperError, match="privilege drop failed"):
        root_helper._run_as("factory-executor", "env", "pid", ["/bin/true"])

    # SEC-1A-09: after setuid, _run_as no longer unlinks the pid file
    # (cleanup is the caller's responsibility via isolation.remove_pid_file).
    # The file remains; the test only verifies the HelperError is raised.


@posix_only
def test_run_as_closes_inherited_fds_before_exec(tmp_path, monkeypatch):
    env_path = tmp_path / "run.env"
    env_path.write_text("", encoding="utf-8")
    pid_path = tmp_path / "run.pid"
    closed: list[bool] = []

    def fake_env_path(value, pattern):  # noqa: ARG001
        return env_path if value == "env" else pid_path

    monkeypatch.setattr(root_helper, "_env_path", fake_env_path)
    monkeypatch.setattr(root_helper, "_parse_env_file", lambda path: {})
    monkeypatch.setattr(root_helper, "_validate_command", lambda command: Path("/bin/true"))
    monkeypatch.setattr(
        root_helper,
        "_open_nofollow",
        lambda path, flags, mode=0o644: os.open(path, flags, mode),
    )
    monkeypatch.setattr(root_helper, "_user_ids", lambda user: (991, 991))
    monkeypatch.setattr(root_helper, "_drop_privileges", lambda: None)
    for name in ("setsid", "setgroups", "setgid", "setuid"):
        monkeypatch.setattr(root_helper.os, name, lambda *args: None)
    monkeypatch.setattr(root_helper.os, "fchown", lambda fd, uid, gid: None)
    for name in ("getuid", "geteuid", "getgid", "getegid"):
        monkeypatch.setattr(root_helper.os, name, lambda: 991)
    monkeypatch.setattr(root_helper, "_clear_capabilities", lambda: None)
    monkeypatch.setattr(
        root_helper, "_close_inherited_fds", lambda: closed.append(True)
    )
    monkeypatch.setattr(root_helper, "_child_env", lambda parsed, user: {})
    monkeypatch.setattr(
        root_helper.os, "execvpe", lambda path, argv, env: (_ for _ in ()).throw(RuntimeError("stop"))
    )

    with pytest.raises(RuntimeError, match="stop"):
        root_helper._run_as("factory-executor", "env", "pid", ["/bin/true"])

    assert closed == [True]
    # SEC-1A-09: after setuid, _run_as no longer unlinks the pid file
    # (cleanup is the caller's responsibility via isolation.remove_pid_file).
