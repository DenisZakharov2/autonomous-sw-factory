"""Regression tests for the Phase 1 findings of the 5-batch code review.

Covers STA-01..STA-04, STA-07, SEC-01..SEC-13 and OPS-05.  Every test pins
the security contract stated in the audit report.
"""
from __future__ import annotations

import contextlib
import http.client
import http.server
import io
import json
import os
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from factory import config as config_module
from factory import host_verify, mcp_server
from factory.artifacts import (
    collect_artifact_entries,
    resolve_recorded_path,
    unsafe_producer_path,
)
from factory.config import load_json
from factory.errors import ConfigError, JournalError, RunError
from factory.journal import append_event, run_lock, verify_chain
from factory.paths import run_dir, write_bytes_nofollow
from factory.plugins import _merge_plugin, discover_plugins, resolve_role_card
from factory.runtime import isolation
from factory.runtime.sandbox import sandbox_command
from factory.state import load_state, save_state

POSIX_ONLY = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"),
    reason="symlink protection is POSIX-only",
)
ROOT = Path(__file__).resolve().parent.parent


def _event(run_dir_path: Path, action: str = "x") -> None:
    append_event(
        run_dir_path,
        stage="s1_spec",
        task_id=None,
        role="01-smart-interviewer",
        event_type="ARTIFACT_SUBMIT",
        why="test",
        for_what="test",
        action=action,
        verdict_status="DRAFT",
        verified_by="01-smart-interviewer",
    )


# --- STA-01 ---------------------------------------------------------------


@POSIX_ONLY
def test_append_creates_a_missing_file(tmp_path: Path) -> None:
    target = tmp_path / "run-01" / "runtime" / "new.jsonl"
    target.parent.mkdir(parents=True)
    write_bytes_nofollow(target, b"first\n", append=True)
    write_bytes_nofollow(target, b"second\n", append=True)
    assert target.read_text() == "first\nsecond\n"


@POSIX_ONLY
def test_intermediate_symlink_outside_runs_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "a" / "b"
    real.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "a" / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(JournalError):
        write_bytes_nofollow(link / "c" / "file.txt", b"attack")
    assert not (outside / "c" / "file.txt").exists()


@POSIX_ONLY
def test_run_dir_refuses_a_symlinked_run(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    (root / "run-a").mkdir(parents=True)
    (root / "run-b").symlink_to(root / "run-a", target_is_directory=True)
    with pytest.raises(RunError, match="symlink"):
        run_dir("run-b", root)


# --- STA-02 ---------------------------------------------------------------


def test_truncated_journal_cannot_be_laundered(nano_run) -> None:
    run_dir_path, _state, _ = nano_run
    state_file = run_dir_path / "state.json"
    before = state_file.read_text(encoding="utf-8")
    log = run_dir_path / "blackbox.jsonl"
    log.write_text("", encoding="utf-8")
    with pytest.raises(JournalError, match="state anchor"):
        _event(run_dir_path, "after truncation")
    assert state_file.read_text(encoding="utf-8") == before


@POSIX_ONLY
def test_symlinked_journal_lock_is_refused(tmp_path: Path) -> None:
    run_dir_path = tmp_path / "run-01"
    run_dir_path.mkdir()
    target = tmp_path / "outside.lock"
    target.write_text("x", encoding="utf-8")
    (run_dir_path / "blackbox.lock").symlink_to(target)
    with pytest.raises(JournalError, match="symlink"), run_lock(run_dir_path):
        pass
    assert target.read_text() == "x"


def test_verify_chain_reports_missing_state_file(nano_run) -> None:
    run_dir_path, _state, _ = nano_run
    errors = verify_chain(
        run_dir_path / "blackbox.jsonl", run_dir_path / "missing-state.json"
    )
    assert any("state.json not found" in error for error in errors)


# --- STA-03 ---------------------------------------------------------------


def test_git_is_not_producer_writable() -> None:
    assert unsafe_producer_path(".git/hooks/pre-commit") is not None
    assert unsafe_producer_path(".git/config") is not None


def test_recorded_path_rejects_absolute_and_traversal(tmp_path: Path) -> None:
    run_dir_path = tmp_path / "run-01"
    run_dir_path.mkdir()
    with pytest.raises(RunError):
        resolve_recorded_path(run_dir_path, "/etc/passwd")
    with pytest.raises(RunError):
        resolve_recorded_path(run_dir_path, "../outside")


@POSIX_ONLY
def test_root_artifact_symlink_is_rejected(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"skills": []}', encoding="utf-8")
    (project / "skills-lock.json").symlink_to(outside)
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    run_dir_path = tmp_path / "runs" / "run-01"
    run_dir_path.mkdir(parents=True)
    with pytest.raises(RunError, match="symlink"):
        collect_artifact_entries(
            run_dir_path, ["skills-lock.json"], root_paths=["skills-lock.json"]
        )


# --- STA-04 ---------------------------------------------------------------


def test_state_reads_bypass_the_json_cache(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"v": 1}', encoding="utf-8")
    first = load_json(path)
    path.write_text('{"v": 2}', encoding="utf-8")
    assert load_json(path) is not None
    assert load_json(path, use_cache=False) == {"v": 2}
    assert first == {"v": 1}


def test_state_reread_after_atomic_rewrite(nano_run) -> None:
    run_dir_path, state, _ = nano_run
    # Two atomic rewrites with identical byte counts in the same clock tick.
    state["mode"] = "nano"
    save_state(run_dir_path, state)
    first = load_state(run_dir_path)
    state["autonomy_level"] = "strict"
    save_state(run_dir_path, state)
    second = load_state(run_dir_path)
    assert first["event_count"] == second["event_count"] == 1


@pytest.mark.parametrize("bad", ["runtime/evil", ".git/hooks"])
def test_artifact_path_override_is_producer_safe(bad: str) -> None:
    with pytest.raises(ConfigError):
        config_module._validate_artifact_path_override("test", bad)


# --- STA-07 ---------------------------------------------------------------


def test_resolve_role_card_rejects_traversal() -> None:
    assert resolve_role_card("../../README") is None
    assert resolve_role_card("../README") is None
    assert resolve_role_card("01-smart-interviewer") is not None


def _write_plugin(
    root: Path, name: str, *, modes=None, duplicate_of: str | None = None
) -> None:
    plugin = root / name
    (plugin / "roles").mkdir(parents=True)
    card = plugin / "roles" / "90-sec-helper.md"
    card.write_text(
        "---\nrole_id: \"90-sec-helper\"\ntitle: \"Sec Helper\"\n"
        "default_model_tier: \"tier-3-frontier\"\nreasoning_effort: \"high\"\n"
        "active_stages: [\"s4_build\"]\nwrite_scopes: [\"own_artifacts\"]\n"
        "veto_type: \"advisory\"\nveto_scope: \"s4_build\"\n"
        "blackbox_logging: \"required\"\n---\n\n# card\n",
        encoding="utf-8",
    )
    payload = {
        "name": duplicate_of or name,
        "version": "1.0.0",
        "roles": [{"id": "90-sec-helper", "card": "roles/90-sec-helper.md"}],
    }
    if modes is not None:
        payload["modes"] = modes
    (plugin / "plugin.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")


def test_plugin_empty_modes_do_not_expand_to_all(tmp_path: Path) -> None:
    pipeline = {
        "modes": {"nano": {"roles": ["00-orchestrator"]}, "standard": {"roles": ["00-orchestrator"]}},
        "stages": [{"id": "s4_build", "roles": ["04-team-lead"]}],
    }
    plugin = {
        "name": "p",
        "modes": [],
        "roles": [{"id": "90-sec-helper"}],
        "stages": {},
    }
    _merge_plugin(pipeline, plugin)
    assert "90-sec-helper" not in pipeline["modes"]["nano"]["roles"]
    assert "90-sec-helper" not in pipeline["modes"]["standard"]["roles"]


@POSIX_ONLY
def test_plugin_symlink_and_duplicate_names_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "plugins"
    root.mkdir()
    _write_plugin(root, "plugin-a")
    with pytest.raises(ConfigError, match="duplicate"):
        _write_plugin(root, "plugin-b", duplicate_of="plugin-a")
        discover_plugins(root)

    other = tmp_path / "other"
    _write_plugin(other, "plugin-c")
    (root / "link").symlink_to(other / "plugin-c", target_is_directory=True)
    with pytest.raises(ConfigError, match="symlink"):
        discover_plugins(root)


# --- SEC-01 / SEC-04 ------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["pytest", "--version"],
        ["python3", "-m", "pytest", "--help"],
        ["pytest", "--collect-only"],
        ["pytest", "-c", "/dev/null"],
        ["pytest", "-o", "addopts="],
        ["pytest", "--noconftest"],
        ["cargo", "test", "--help"],
    ],
)
def test_noop_and_config_override_flags_are_forbidden(argv) -> None:
    assert host_verify._forbidden_execution_flag(argv) is not None


def test_legitimate_pytest_argv_is_allowed() -> None:
    assert host_verify._forbidden_execution_flag(["pytest", "-q"]) is None
    assert host_verify._forbidden_execution_flag(["python3", "-m", "pytest", "tests/test_todo.py"]) is None


def test_replay_refuses_noop_command_as_pass_evidence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config_module, "PACKAGE_ROOT", tmp_path)
    (tmp_path / "budget.yaml").write_text(
        "default_max_attempts: 3\nmax_veto_retries: 3\n"
        "verify_commands:\n  - [\"pytest\"]\n",
        encoding="utf-8",
    )
    report = tmp_path / "verification.md"
    report.write_text(
        "# Отчёт\n\n## 1. Проверено\n\n- Предмет проверки: `stage s4_build`\n\n"
        "## 2. Проверки\n\n### Проверка 1: сбор\n\n"
        "- Команда: `pytest --version`\n- Код возврата: `0`\n- Вывод:\n\n```text\n"
        "pytest 8.0\n```\n\n## 3. Вердикт\n\n- Вердикт: PASS\n- Причина: `ок`\n",
        encoding="utf-8",
    )
    result = host_verify.replay_report(report, tmp_path)
    assert result.errors
    assert "forbidden flag" in result.errors[0]
    assert "--version" in result.errors[0]


# --- SEC-02 / SEC-12 ------------------------------------------------------


def test_mcp_runs_root_always_anchored(tmp_path: Path, monkeypatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(allowed))
    with pytest.raises(ValueError, match="configured --runs-root"):
        mcp_server._runs_root({"runs_root": str(tmp_path.parent)}, None)
    with pytest.raises(ValueError, match="configured --runs-root"):
        mcp_server._runs_root({"runs_root": str(tmp_path / "outside")}, None)
    assert mcp_server._runs_root({}, None) == str(allowed.resolve())


@POSIX_ONLY
def test_mcp_rejects_intermediate_symlink(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (allowed / "linkdir").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        mcp_server._runs_root({"runs_root": str(allowed / "linkdir" / "run1")}, str(allowed))


def test_mcp_message_limit_is_in_bytes() -> None:
    # 600k two-byte characters are 1.2 MiB although only 600k characters.
    oversized = "я" * 600_000 + "\n"
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    out = io.StringIO()
    mcp_server.serve(io.StringIO(oversized + ping), out)
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["result"] == {}


def test_mcp_strict_argument_validation() -> None:
    extra = mcp_server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "factory_doctor",
                "arguments": {"unknown": 1},
            },
        }
    )
    assert extra is not None
    payload = json.loads(extra["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "unknown argument" in payload["errors"][0]

    wrong_type = mcp_server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "factory_verify",
                "arguments": {"run_id": "demo", "require_gate": "false"},
            },
        }
    )
    assert wrong_type is not None
    payload = json.loads(wrong_type["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "boolean" in payload["errors"][0]


# --- SEC-03 / SEC-10 ------------------------------------------------------


@POSIX_ONLY
def test_grant_has_no_default_acl_on_witness_containers(tmp_path: Path, monkeypatch) -> None:
    run = tmp_path / "run-01"
    for part in ("artifacts", "tasks/TASK-001/verification", "product/src", "runtime/agent"):
        (run / part).mkdir(parents=True)

    calls: list[list[str]] = []

    def fake_run(argv, *, input_text=None):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(isolation, "_run", fake_run)
    monkeypatch.setattr(isolation, "_setfacl_quiet", lambda args: calls.append(list(args)))
    isolation.grant_run_tree("nobody", run)

    for call in calls:
        if "-d" in call:
            target = call[-1].replace("\\", "/")
            assert not target.endswith("/artifacts"), call
            assert not target.endswith("/tasks"), call
            assert not target.endswith("/tasks/TASK-001"), call
    assert (run / "artifacts").stat().st_mode & stat.S_ISVTX
    assert (run / "tasks").stat().st_mode & stat.S_ISVTX
    assert (run / "tasks" / "TASK-001").stat().st_mode & stat.S_ISVTX


@pytest.mark.skipif(sys.platform != "linux", reason="bubblewrap sandbox is Linux-only")
def test_sandbox_refuses_run_as_staged_source(tmp_path: Path) -> None:
    run = tmp_path / "run-01"
    (run / "product").mkdir(parents=True)
    with pytest.raises(Exception, match="staged source escapes the run"):
        sandbox_command(
            ["true"],
            run,
            staged=[(str(run / "product"), str(run))],
            backend="bwrap",
        )


@pytest.mark.skipif(sys.platform != "linux", reason="bubblewrap sandbox is Linux-only")
def test_sandbox_refuses_read_write_below_staged_destination(tmp_path: Path) -> None:
    run = tmp_path / "run-01"
    (run / "product").mkdir(parents=True)
    nested = run / "product" / "nested"
    nested.mkdir()
    with pytest.raises(Exception, match="over the staged path"):
        sandbox_command(
            ["true"],
            run,
            staged=[(str(run / "product"), str(run / "product"))],
            read_write=(str(nested),),
            backend="bwrap",
        )


# --- SEC-05 / SEC-06 / SEC-07 --------------------------------------------


def test_setup_executor_detects_stale_helper(tmp_path, monkeypatch) -> None:
    helper = tmp_path / "factory-root-helper"
    helper.write_text("old helper", encoding="utf-8")
    monkeypatch.setattr(isolation, "HELPER_PATH", helper)
    monkeypatch.setattr(isolation, "helper_installed", lambda: True)
    monkeypatch.setattr(isolation, "render_helper_script", lambda: "new helper")
    with pytest.raises(isolation.ExecutorUserError, match="устарел"):
        isolation.setup_executor_user("factory-executor", "alice")


def test_env_escape_roundtrip(tmp_path: Path) -> None:
    from factory.runtime import root_helper

    values = {
        "LITERAL": "a\\nb\\r\\\"c\\\\d",
        "NEWLINE": "line1\nline2",
        "QUOTE": 'say "hi"',
        "BACKSLASH": "C:\\temp\\x",
    }
    path = tmp_path / "run.env"
    path.write_text(isolation._render_env_file(values), encoding="utf-8")
    assert root_helper._parse_env_file(path) == values


def test_env_and_pid_names_match_helper_patterns() -> None:
    from factory.runtime import root_helper

    for run_id in ("Run_ID.With.Dots", "x" * 95, "---", "MixedCase-Run"):
        env_name = isolation.env_file_path(run_id).name
        assert root_helper.ENV_NAME_RE.fullmatch(env_name), env_name
        for seq in (0, 1, "s4_build"):
            pid_name = isolation.pid_file_path(run_id, seq).name
            assert root_helper.PID_NAME_RE.fullmatch(pid_name), pid_name


# --- SEC-08 ---------------------------------------------------------------


def _proxy_settings(**overrides):
    from factory.credential_proxy import ProxySettings

    values = {
        "port": 0,
        "allowlist": ("127.0.0.1",),
        "keys": {"127.0.0.1": "TEST_KEY"},
        "upstream_host": "127.0.0.1",
        "upstream_port": 1,
        "upstream_path": "/v1",
        "model": "m",
        "api_mode": "chat_completions",
        "transport": "openai_chat",
        "real_key": "sk-real-key",
        "token": "factory-proxy-key-test-token",  # noqa: S106
        "upstream_scheme": "http",
    }
    values.update(overrides)
    return ProxySettings(**values)


def _start_proxy(settings):
    from factory.credential_proxy import CredentialProxy

    proxy = CredentialProxy(settings)
    proxy.start()
    assert proxy.directory is not None
    return proxy, proxy.directory / "proxy.sock"


def _unix_exchange(sock_path: Path, raw: bytes) -> bytes:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(str(sock_path))
    try:
        sock.sendall(raw)
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    finally:
        sock.close()
    return b"".join(chunks)


def _get_request(settings, path: str = "/v1/models", extra: str = "") -> bytes:
    return (
        f"GET http://{settings.upstream_host}{path} HTTP/1.0\r\n"
        f"Host: {settings.upstream_host}\r\n"
        f"Authorization: Bearer {settings.token}\r\n"
        f"{extra}\r\n"
    ).encode()


def _record_upstream(received: list):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, list(self.headers.items())))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # noqa: ARG002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="credential proxy is POSIX-only")
def test_custom_auth_header_is_replaced_not_forwarded() -> None:
    received: list = []
    server = _record_upstream(received)
    try:
        settings = _proxy_settings(
            upstream_port=server.server_address[1],
            auth_header="x-custom-auth",
            real_key="sk-real-key",
        )
        proxy, sock_path = _start_proxy(settings)
        try:
            response = _unix_exchange(
                sock_path, _get_request(settings, extra="X-Custom-Auth: leaked\r\n")
            )
            assert response.split(b"\r\n", 1)[0].endswith(b" 200 OK")
            assert received and received[0][0] == "/v1/models"
            values = [
                value
                for name, value in received[0][1]
                if name.lower() == "x-custom-auth"
            ]
            assert values == ["sk-real-key"]
            assert all("leaked" not in value for _name, value in received[0][1])
            assert all(settings.token not in value for _name, value in received[0][1])
        finally:
            proxy.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_sandbox_base_url_brackets_ipv6() -> None:
    settings = _proxy_settings(upstream_host="::1", allowlist=("::1",))
    assert settings.sandbox_base_url == "http://[::1]/v1"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="credential proxy is POSIX-only")
def test_get_without_body_has_no_content_length() -> None:
    received: list = []
    server = _record_upstream(received)
    try:
        settings = _proxy_settings(upstream_port=server.server_address[1])
        proxy, sock_path = _start_proxy(settings)
        try:
            response = _unix_exchange(sock_path, _get_request(settings))
            assert response.split(b"\r\n", 1)[0].endswith(b" 200 OK")
            assert received, "upstream never saw the request"
            assert not [
                name
                for name, _value in received[0][1]
                if name.lower() == "content-length"
            ]
        finally:
            proxy.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_start_removes_temp_directory_when_server_fails(
    tmp_path: Path, monkeypatch
) -> None:
    import factory.credential_proxy as cp_module

    created = tmp_path / "proxy-tmp"

    class _FakeTempfile:
        @staticmethod
        def mkdtemp(prefix: str = "") -> str:
            assert prefix.startswith("factory-credential-proxy-")
            created.mkdir()
            return str(created)

    def boom(*_args, **_kwargs):
        raise RuntimeError("bind failed")

    monkeypatch.setattr(cp_module, "tempfile", _FakeTempfile)
    monkeypatch.setattr(cp_module, "_Server", boom)
    proxy = cp_module.CredentialProxy(_proxy_settings())
    with pytest.raises(RuntimeError, match="bind failed"):
        proxy.start()
    assert not created.exists()
    assert proxy.directory is None
    assert proxy.config_path is None


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="credential proxy is POSIX-only")
def test_upstream_truncated_body_is_not_a_clean_eof() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve_once() -> None:
        conn, _addr = server.accept()
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 100\r\n\r\nshort"
            )
        finally:
            conn.close()

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    settings = _proxy_settings(upstream_port=port)
    proxy, sock_path = _start_proxy(settings)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(sock_path))
        try:
            sock.sendall(_get_request(settings, path="/v1/stream"))
            response = http.client.HTTPResponse(sock)
            response.begin()
            assert response.status == 200
            assert response.getheader("Content-Length") == "100"
            with pytest.raises(http.client.IncompleteRead):
                response.read()
        finally:
            sock.close()
    finally:
        proxy.stop()
        server.close()
        thread.join(timeout=2)


# --- SEC-09 ---------------------------------------------------------------


def _skill_dir(base: Path, name: str = "skill") -> Path:
    skill = base / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")
    return skill


def _safe_report() -> dict:
    return {
        "skill": {"name": "demo"},
        "risk_assessment": {"recommendation": "SAFE", "severity": "LOW"},
        "analysis_completeness": {
            "is_complete": True,
            "coverage_percent": 100.0,
            "analyzer_statuses": [],
        },
        "metadata": {"skillspector_version": "2.12.0"},
    }


def _fake_scanner(payload: dict):
    def run(command, **_kwargs):
        output = Path(command[command.index("--output") + 1])
        output.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return run


@POSIX_ONLY
def test_verify_lock_rejects_dotdot_absolute_and_root_paths(tmp_path: Path) -> None:
    from factory.quarantine import quarantine_skill, verify_lock

    skill = _skill_dir(tmp_path)
    lock = tmp_path / "skills-lock.json"
    action, _result, _entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, runner=_fake_scanner(_safe_report()),
    )
    assert action == "AUTO_ALLOW"
    data = json.loads(lock.read_text(encoding="utf-8"))
    (tmp_path / "subdir").mkdir()
    (tmp_path / "sym_to_skill").symlink_to(skill, target_is_directory=True)
    for bad in ("subdir/../sym_to_skill", str(skill), "."):
        entry = dict(data["skills"][0])
        entry["path"] = bad
        bad_lock = tmp_path / "bad-lock.json"
        bad_lock.write_text(
            json.dumps({"schema_version": "1.0.0", "skills": [entry]}), encoding="utf-8"
        )
        errors = verify_lock(bad_lock, tmp_path)
        assert errors, bad
        assert any("path" in error or "root" in error for error in errors), (bad, errors)


def test_quarantine_skill_rejects_paths_outside_the_lock_root(tmp_path: Path) -> None:
    from factory.errors import QuarantineError
    from factory.quarantine import quarantine_skill

    root = tmp_path / "root"
    root.mkdir()
    outside = _skill_dir(tmp_path / "outside")
    calls: list = []

    def runner(command, **_kwargs):
        calls.append(command)
        raise AssertionError("scanner must not run for a skill outside the lock root")

    for bad_path in (outside, root):
        with pytest.raises(QuarantineError, match="subdirectory"):
            quarantine_skill(
                bad_path, name="demo", pack="local", commit="local", license="MIT",
                lock_path=root / "skills-lock.json", runner=runner,
            )
    assert calls == []


# --- SEC-11 ---------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="pidfd and /proc are Linux-only")
def test_stop_kills_the_whole_process_group(tmp_path: Path, monkeypatch) -> None:
    import signal
    import time
    from pathlib import PurePosixPath

    from factory.runtime import root_helper

    monkeypatch.setattr(root_helper, "ENV_ROOT", tmp_path)
    monkeypatch.setattr(root_helper, "ENV_ROOT_POSIX", PurePosixPath(str(tmp_path)))
    monkeypatch.setattr(
        root_helper, "_user_ids", lambda _user: (os.getuid(), os.getgid())
    )
    grandchild_pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(grandchild_pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    leader = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    grandchild_pid = 0
    try:
        pid_path = tmp_path / "run-01-5.pid"
        pid_path.write_text(str(leader.pid), encoding="ascii")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (
            grandchild_pid_file.exists() and grandchild_pid_file.read_text().strip()
        ):
            time.sleep(0.05)
        grandchild_pid = int(grandchild_pid_file.read_text().strip())
        root_helper._stop("factory-executor", str(pid_path))
        assert not pid_path.exists()
        assert leader.wait(timeout=10) == -signal.SIGTERM

        def _dead(pid: int) -> bool:
            try:
                text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            except OSError:
                return True
            return text.rsplit(")", 1)[1].split()[0] == "Z"

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not _dead(grandchild_pid):
            time.sleep(0.05)
        assert _dead(grandchild_pid), f"grandchild pid {grandchild_pid} survived _stop"
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait()
        if grandchild_pid:
            with contextlib.suppress(OSError):
                os.kill(grandchild_pid, signal.SIGKILL)


# --- SEC-13 ---------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="sandbox mounts /tmp on Linux only")
def test_nested_ro_bind_parent_before_child(monkeypatch) -> None:
    import shutil
    import tempfile

    base = Path(tempfile.mkdtemp(prefix="factory-ro-bind-", dir="/tmp"))
    try:
        prefix = base / "tmp" / "a"
        executable = base / "pyvenv" / "bin" / "python3"
        prefix.mkdir(parents=True)
        executable.parent.mkdir(parents=True)
        executable.write_text("", encoding="utf-8")
        run = base / "run"
        run.mkdir()
        monkeypatch.setattr(host_verify.sys, "prefix", str(prefix))
        monkeypatch.setattr(host_verify.sys, "executable", str(executable))
        command = host_verify._sandboxed(["python3", "-m", "pytest"], run)
        prefix_positions = [i for i, item in enumerate(command) if item == str(prefix)]
        executable_positions = [i for i, item in enumerate(command) if item == str(executable)]
        assert prefix_positions and executable_positions
        assert max(prefix_positions) < min(executable_positions)
    finally:
        shutil.rmtree(base, ignore_errors=True)


# --- OPS-05 ---------------------------------------------------------------


def test_compose_persists_checkpoints() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    cli = compose["services"]["factory"]
    assert cli["environment"]["FACTORY_CHECKPOINT_DIR"] == "/data/checkpoints"
    assert any("/data/checkpoints" in str(volume) for volume in cli["volumes"])
    assert "factory-checkpoints" in compose["volumes"]
