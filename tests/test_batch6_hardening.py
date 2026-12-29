"""Batch 6 regression tests: hardening, audit closure and previously uncovered items."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import socket
import sys
import tarfile
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import verification_report_text

from factory.artifacts import validate_traceability
from factory.backup import create_backup
from factory.config import load_artifacts, load_budget, load_pipeline
from factory.credential_proxy import load_settings
from factory.engine import (
    artifact_rerecord,
    gate_approve,
    init_run,
    make_approval_token,
    next_action,
)
from factory.engine.core import _validate_plan_graph
from factory.engine.gates import _jti_store_lock
from factory.engine.submit import _declared_specs_for_path, _validate_rerecord_target
from factory.errors import ConfigError, QuarantineError, RunError, VerificationError
from factory.journal import read_events
from factory.pipeline import validate_pipeline
from factory.runtime.base import RunContext
from factory.runtime.fake import _deliverable, _product_check_block
from factory.runtime.guard import Fingerprint
from factory.runtime.loop import _writable_entries
from factory.runtime.prompt import build_prompt
from factory.state import check_allowed_files, load_state, save_state
from factory.trace import _strip_c_comments, _symbol_declared

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
KEY = b"a" * 32


@pytest.fixture()
def example_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    return target


# --- 6A: core gates, re-record semantic validation, plan/path matching ------


def test_require_code_replay_is_declarative_and_forces_replay(
    nano_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "linux":
        pytest.skip("host replay requires bubblewrap on Linux")
    from factory.config import load_run_artifacts
    from factory.engine import verification

    run_dir, state, _ = nano_run
    pipeline = load_pipeline()
    stages = {stage["id"]: stage for stage in pipeline["stages"]}
    assert stages["s4_build"].get("require_code_replay") is True
    assert stages["s5_acceptance"].get("require_code_replay") is True

    (run_dir / "product" / "src").mkdir(parents=True, exist_ok=True)
    (run_dir / "product" / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    report = run_dir / "artifacts" / "verification" / "s4_build" / "verification.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(verification_report_text("stage s4_build"), encoding="utf-8")

    custom = {
        "id": "s4_build",
        "order": 70,
        "title": "custom",
        "entry": [],
        "exit": ["ok"],
        "roles": [],
        "artifacts": [],
        "gate": {"id": "gate_custom", "blocking": True, "evidence": []},
        "max_attempts": 1,
        "rework_to": "s4_build",
        "require_code_replay": True,
    }
    monkeypatch.setattr(verification, "find_stage", lambda _pipeline, _sid: custom)
    registry = load_run_artifacts(run_dir, state)
    with pytest.raises(VerificationError, match="replay"):
        verification._record_verification_locked(
            run_dir,
            state,
            registry,
            stage_id="s4_build",
            task_id=None,
            evidence=["test"],
        )


def test_rerecord_rejects_semantic_failures(example_run: Path) -> None:
    root = example_run.parent
    acceptance = example_run / "artifacts" / "acceptance.md"
    acceptance.write_text(
        acceptance.read_text(encoding="utf-8").replace("`PASS`", "`FAIL`", 1),
        encoding="utf-8",
    )
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo",
            path="artifacts/acceptance.md",
            role="12-fullstack-developer",
            reason="acceptance failure",
            evidence=["e"],
            root=root,
        )


def test_rerecord_rejects_plan_traceability_api_contract_and_lock(
    example_run: Path, tmp_path: Path
) -> None:
    root = example_run.parent
    plan = example_run / "artifacts" / "plan.md"
    plan.write_text(plan.read_text(encoding="utf-8").replace("`REQ-003`", "`REQ-XXX`"), encoding="utf-8")
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo", path="artifacts/plan.md", role="01-smart-interviewer",
            reason="lost coverage", evidence=["e"], root=root,
        )

    trace = example_run / "artifacts" / "traceability.json"
    data = json.loads(trace.read_text(encoding="utf-8"))
    data["requirements"]["REQ-001"]["tests"] = ["product/tests/missing_test.py::test_add"]
    trace.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo", path="artifacts/traceability.json", role="01-smart-interviewer",
            reason="missing test", evidence=["e"], root=root,
            approver="human:reviewer",
            approval_token=make_approval_token(
                key=KEY, run_id="nano-todo", subject="gate_s1",
                approver="human:reviewer", action="artifact-rerecord",
            ),
        )

    contract = example_run / "artifacts" / "api-contract.md"
    contract.write_text(contract.read_text(encoding="utf-8") + "\nTODO: finish\n", encoding="utf-8")
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo", path="artifacts/api-contract.md", role="12-fullstack-developer",
            reason="todo marker", evidence=["e"], root=root,
        )

    bad_lock = tmp_path / "skills-lock.json"
    bad_lock.write_text("{not json", encoding="utf-8")
    errors = _validate_rerecord_target(example_run, bad_lock, {"id": "skills_lock"}, "s15_quarantine", {})
    assert errors


def test_plan_graph_overlap_normalises_dot_slash() -> None:
    tasks = [
        {"task_id": "TASK-001", "owner": "12-fullstack-developer", "allowed_files": ["product/src/a.py"], "deps": []},
        {"task_id": "TASK-002", "owner": "12-fullstack-developer", "allowed_files": ["./product/src/a.py"], "deps": []},
    ]
    with pytest.raises(RunError, match="write the same files"):
        _validate_plan_graph(tasks, ["12-fullstack-developer"])


def test_rerecord_prefers_the_task_owning_the_file(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-01"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "todo.py").write_text("x = 1\n", encoding="utf-8")
    state = {
        "mode": "enterprise",
        "tasks": {
            "TASK-001": {
                "task_id": "TASK-001", "stage": "s4_build", "owner": "12-fullstack-developer",
                "allowed_files": ["product/src/todo.py"],
                "artifacts": ["product/src/todo.py"],
            },
            "TASK-002": {
                "task_id": "TASK-002", "stage": "s4_build", "owner": "11-backend-developer",
                "allowed_files": ["product/src/todo.py"],
                "artifacts": ["product/src/todo.py"],
            },
        },
    }
    target = (run_dir / "product" / "src" / "todo.py").resolve()
    matches = _declared_specs_for_path(
        run_dir, load_pipeline(), load_artifacts("enterprise"), state, target
    )
    assert matches[0][1] == "12-fullstack-developer"
    assert matches[0][2] == "TASK-001"


def test_allowed_files_directory_without_trailing_slash(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-01"
    (run_dir / "product" / "src").mkdir(parents=True)
    task = {"task_id": "TASK-001", "allowed_files": ["product/src"]}
    check_allowed_files(task, ["product/src/app.py"], run_dir)
    entries = _writable_entries({"artifacts": [], "stage": "s4_build"}, run_dir, task)
    assert any(entry.kind == "tree" and entry.target == (run_dir / "product" / "src").resolve() for entry in entries)


def test_log_stem_includes_task_id(tmp_path: Path) -> None:
    context = RunContext(
        run_id="run-01",
        run_dir=tmp_path,
        step=1,
        order={"stage": "s4_build", "task_id": "TASK-007", "next_role": "12-fullstack-developer"},
        mode="nano",
        prompt="x",
        sequence=0,
    )
    assert context.log_stem("log") == "ev-0001-s4_build-TASK-007-12-fullstack-developer.log"


def test_fingerprint_drift_allows_only_the_verifier_own_report(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-01"
    own = run_dir / "artifacts" / "verification" / "s4_build" / "verification.md"
    other = run_dir / "artifacts" / "verification" / "s5_acceptance" / "verification.md"
    own.parent.mkdir(parents=True)
    own.write_text("old\n", encoding="utf-8")
    before = Fingerprint.capture(run_dir)
    own.write_text("new\n", encoding="utf-8")
    other.parent.mkdir(parents=True)
    other.write_text("foreign\n", encoding="utf-8")
    drift = before.drift(
        Fingerprint.capture(run_dir),
        allowed_paths={"artifacts/verification/s4_build/verification.md"},
    )
    assert not any("s4_build/verification.md" in item for item in drift)
    assert any("s5_acceptance/verification.md" in item for item in drift)


def test_no_sandbox_verifier_writes_its_report_directly_without_tampered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.runtime.fake import FakeExecutor
    from factory.runtime.loop import run_loop

    class DirectFakeExecutor(FakeExecutor):
        """Writes straight into the run directory, as --no-sandbox would."""

        def _write(  # type: ignore[override]
            self, target, text, run_dir, staging=None, *, root=False  # noqa: ARG002
        ):
            return super()._write(target, text, run_dir, None, root=root)

    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    init_run("run-01", "nano", root=runs)
    result = None
    for _ in range(20):
        result = run_loop("run-01", DirectFakeExecutor(), max_steps=30, root=runs)
        if result.code == 2:
            gate_id = str(result.order["gate"]["id"])
            token = make_approval_token(
                key=KEY, run_id="run-01", subject=gate_id, approver="human:test", action="approve"
            )
            gate_approve(
                "run-01", gate_id=gate_id, approver="human:test",
                evidence=["ok"], root=runs, approval_token=token,
            )
            continue
        break
    assert result is not None and result.status == "complete", getattr(result, "message", "")
    assert result.code == 0


def test_jti_lock_refuses_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    lock_dir = tmp_path / "checkpoints"
    lock_dir.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    lock = lock_dir / "approval-jti.json.lock"
    try:
        lock.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"), _jti_store_lock():
        pass


def test_policies_and_checkpoint_refuse_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.checkpoint import checkpoint_state, read_store
    from factory.policies import load_policies

    real_policies = tmp_path / "policies.yaml"
    real_policies.write_text("schema_version: '1.0'\npolicies: {}\n", encoding="utf-8")
    link_policies = tmp_path / "policies-link.yaml"
    try:
        link_policies.symlink_to(real_policies)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ConfigError, match="symlink"):
        load_policies(link_policies)

    store = tmp_path / "store"
    store.mkdir()
    real_store = store / "target.json"
    real_store.write_text("{}", encoding="utf-8")
    (store / "run-01.json").symlink_to(real_store)
    with pytest.raises(ConfigError, match="symlink"):
        read_store("run-01", store=store)

    runs = tmp_path / "runs"
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    events = read_events(run_dir / "blackbox.jsonl")
    (store / "run-01.json").unlink()
    (store / "run-01.json").write_text(
        json.dumps(
            {
                "run_id": "run-01",
                "key_id": "k",
                "checkpoints": [{"event_count": 1, "head_hash": events[0]["hash"]}],
            }
        ),
        encoding="utf-8",
    )
    copy_target = tmp_path / "copy-target.json"
    copy_target.write_text("{}", encoding="utf-8")
    (run_dir / "checkpoint.json").symlink_to(copy_target)
    assert checkpoint_state(run_dir, store=store).get("run_copy_edited") is True


# --- 6B: brownfield trace/backup, trace parser, credential proxy ------------


def test_brownfield_early_trace_skips_missing_tests_until_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    run_dir, state, _ = init_run(
        "bf-trace",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "tests"},
    )
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    (run_dir / "artifacts" / "spec.md").write_text("## 1. Требования\nREQ-001\n## 2. Приёмка\nA\n", encoding="utf-8")
    (run_dir / "artifacts" / "spec-human.md").write_text("## 1. Что делает система\nREQ-001\n## 2. Как проверяем\nA\n", encoding="utf-8")
    (run_dir / "artifacts" / "plan.md").write_text(
        "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `src/` | `true` |\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": ["TASK-001"],
                        "tests": ["tests/test_new.py::test_new"],
                        "acceptance": "A-1",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "src").mkdir()
    (run_dir / "src" / "existing.py").write_text("value = 1\n", encoding="utf-8")
    assert validate_traceability(run_dir) == []

    state["stage_status"]["s4_build"] = "in_progress"
    save_state(run_dir, state)
    errors = validate_traceability(run_dir)
    assert any("test file does not exist" in error for error in errors)

    (run_dir / "tests").mkdir()
    real = run_dir / "src" / "existing.py"
    try:
        (run_dir / "tests" / "test_new.py").symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert any("symlink" in error for error in validate_traceability(run_dir))


def test_backup_includes_root_build_manifests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = tmp_path / "runs"
    run_dir, _, _ = init_run(
        "bf-backup", "brownfield", root=runs,
        artifact_paths={"product_src": "src", "product_tests": "tests"},
    )
    (run_dir / "src").mkdir()
    (run_dir / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    (run_dir / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (run_dir / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text("{}\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        (run_dir / "package.json").symlink_to(outside)
    bundle = tmp_path / "bundle"
    create_backup("bf-backup", bundle, root=runs, key=b"k" * 32)
    with tarfile.open(bundle / "payload.tar.gz", "r:gz") as tar:
        names = set(tar.getnames())
    assert {"pyproject.toml", "Cargo.toml"} <= names
    assert "package.json" not in names


def test_trace_parser_keeps_urls_and_ignores_commented_rust_tests() -> None:
    assert 'const u = "https://example.com";' in _strip_c_comments(
        'const u = "https://example.com"; // comment\n'
    )
    assert _symbol_declared(
        'test("parses https://example.com", () => {});',
        "parses https://example.com",
        ".js",
    )
    assert not _symbol_declared("/* #[test]\nfn fake() {}\n*/", "fake", ".rs")
    assert _symbol_declared("#[test]\nfn real() {}", "real", ".rs")


def test_operator_proxy_unknown_keys_and_loopback_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"credential_proxy": {"unknown": 1}}), encoding="utf-8")
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(bad))
    with pytest.raises(ConfigError, match="unsupported credential_proxy"):
        load_budget()

    good = tmp_path / "good.yaml"
    good.write_text(
        yaml.safe_dump(
            {
                "credential_proxy": {
                    "allowlist": ["localhost", "127.0.0.1", "::1"],
                    "allow_http_loopback": True,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(good))
    budget = load_budget()
    assert {"localhost", "127.0.0.1", "::1"} <= set(budget["credential_proxy"]["allowlist"])


def test_proxy_load_settings_loopback_needs_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory.credential_proxy as cp

    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("FACTORY_PROXY_API_KEY", "FACTORY_PROXY_MODEL", "FACTORY_PROXY_API_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FACTORY_PROXY_UPSTREAM", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("FACTORY_PROXY_MODEL", "llama3")
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setattr(
        cp,
        "load_budget",
        lambda: {
            "credential_proxy": {
                "port": 8899,
                "allowlist": ["127.0.0.1"],
                "allow_custom_ports": True,
                "allow_http_loopback": True,
            }
        },
    )
    settings = load_settings()
    assert settings.upstream_host == "127.0.0.1"
    assert settings.upstream_port == 11434
    assert settings.upstream_scheme == "http"
    assert settings.real_key == ""


def test_proxy_loopback_handler_sends_host_port_without_empty_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    posix_only = not hasattr(os, "fork")
    if posix_only:
        pytest.skip("Unix sockets unavailable")
    from factory.credential_proxy import CredentialProxy, ProxySettings

    received: dict[str, Any] = {}

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received["host"] = self.headers.get("Host")
            received["authorization"] = self.headers.get("Authorization")
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:  # noqa: ARG002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = "factory-proxy-key-test"  # noqa: S105
    settings = ProxySettings(
        port=8899,
        allowlist=("127.0.0.1",),
        keys={"127.0.0.1": "NO_KEY"},
        upstream_host="127.0.0.1",
        upstream_port=port,
        upstream_path="/v1",
        model="llama3",
        api_mode="chat_completions",
        transport="openai_chat",
        real_key="",
        token=token,
        upstream_scheme="http",
        auth_header="authorization",
        allow_http_loopback=True,
    )
    proxy = CredentialProxy(settings)
    proxy.start()
    try:
        assert proxy.directory is not None
        sock = proxy.directory / "proxy.sock"
        request = (
            f"POST http://127.0.0.1:{port}/v1/chat HTTP/1.0\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n\r\n{}"
        ).encode()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(10)
            client.connect(str(sock))
            client.sendall(request)
            chunks = []
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        response = b"".join(chunks)
        assert b" 200 " in response.splitlines()[0]
        assert received["host"] == f"127.0.0.1:{port}"
        assert received["authorization"] is None
    finally:
        proxy.stop()
        server.shutdown()
        server.server_close()


def test_upstream_override_does_not_reuse_old_key_or_api_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    import factory.credential_proxy as cp
    from factory.runtime.base import RuntimeFailure as ProxyFailure

    monkeypatch.setenv("FACTORY_PROXY_UPSTREAM", "https://api.openai.com/v1")
    monkeypatch.setenv("FACTORY_PROXY_MODEL", "gpt-4o")
    monkeypatch.delenv("FACTORY_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(
        cp,
        "load_budget",
        lambda: {
            "credential_proxy": {
                "port": 8899,
                "allowlist": ["api.openai.com"],
                "keys": {"api.openai.com": "OPENAI_API_KEY"},
            }
        },
    )
    monkeypatch.setattr(
        cp,
        "_hermes_source",
        lambda *_args: cp._UpstreamSource(
            provider="anthropic",
            model="gpt-4o",
            base="https://api.openai.com/v1",
            api_mode="anthropic_messages",
            fallback_env="ANTHROPIC_API_KEY",
            api_key="stale-key",
        ),
    )
    with pytest.raises(ProxyFailure, match="is empty"):
        load_settings()
    monkeypatch.setenv("OPENAI_API_KEY", "fresh-key")
    settings = load_settings()
    assert settings.real_key == "fresh-key"
    assert settings.api_mode == "chat_completions"


# --- 6C: plugins, named humans/mixed gates, quarantine, sandbox, fake, UI ---


def _write_plugin(root: Path, role_id: str, card_file: str, card_role_id: str, active: list[str]) -> Path:
    plugins = root / "plugins"
    plugin = plugins / "extra"
    (plugin / "roles").mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "extra",
                "version": "1.0.0",
                "roles": [{"id": role_id, "card": f"roles/{card_file}"}],
                "stages": {"s4_build": [role_id]},
            }
        ),
        encoding="utf-8",
    )
    body = (
        "---\n"
        f"role_id: \"{card_role_id}\"\n"
        "title: \"Helper\"\n"
        "default_model_tier: \"tier-3-frontier\"\n"
        "reasoning_effort: \"high\"\n"
        f"active_stages: {json.dumps(active)}\n"
        "write_scopes: [\"own_artifacts\"]\n"
        "veto_type: \"advisory\"\n"
        "veto_scope: \"s4_build\"\n"
        "blackbox_logging: \"required\"\n"
        "---\n\n"
        "# Helper card\n\n"
        "## 1. Назначение\nПомогает основной команде разработки.\n\n"
        "## 2. Входы\nЗадачи и спецификация продукта.\n\n"
        "## 3. Процедура\nПроверяет и уточняет результат работы.\n\n"
        "## 4. Выходы\nОтчёт и рекомендации команде.\n\n"
        "## 5. Критерии готовности\nВсе проверки успешно завершены.\n\n"
        "## 6. Право вето\nСоветующее вето без блокировки.\n\n"
        "## 7. Запреты\nНе менять чужие артефакты.\n\n"
        "## 8. Эскалация\nСообщить лидеру команды.\n"
    )
    (plugin / "roles" / card_file).write_text(body, encoding="utf-8")
    return plugins


def test_plugin_role_id_mismatch_and_validate_roles_include_plugin_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.plugins import apply_plugins
    from factory.verify.roles import validate_roles

    root = tmp_path / "mismatch"
    _write_plugin(root, "90-sec-helper", "91-other.md", "91-other", ["s4_build"])
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(root / "plugins"))
    with pytest.raises(ConfigError, match="card declares role_id"):
        apply_plugins(load_pipeline())

    root2 = tmp_path / "bad-active"
    _write_plugin(root2, "90-sec-helper", "90-sec-helper.md", "90-sec-helper", ["s0_vision"])
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(root2 / "plugins"))
    errors = validate_roles()
    assert any("missing from active_stages" in error for error in errors)


def test_validate_pipeline_accepts_named_human_approver() -> None:
    pipeline = load_pipeline()
    for stage in pipeline["stages"]:
        if stage["id"] == "s1_spec":
            stage["gate"]["approvers"] = ["human:alice"]
            stage["gate"]["required_approvals"] = 1
    assert validate_pipeline(pipeline) == []


def test_mixed_gate_verifier_signs_then_human_stops_then_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory import config as cfg
    from factory.plugins import plugins_fingerprint
    from factory.runtime.fake import FakeExecutor
    from factory.runtime.loop import run_loop
    from factory.runtime.sandbox import sandbox_usable

    if not sandbox_usable(network=False):
        pytest.skip("host replay sandbox is not usable in this environment")
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    init_run("run-01", "nano", root=runs)
    patched = cfg.load_pipeline()
    for stage in patched["stages"]:
        if stage["id"] == "s15_quarantine":
            stage["gate"]["approvers"] = ["02-independent-verifier", "human:test"]
            stage["gate"]["required_approvals"] = 2
    cache: OrderedDict[Any, Any] = OrderedDict()
    cache[(cfg._file_key(cfg.PACKAGE_ROOT / "pipeline.yaml"), plugins_fingerprint())] = patched
    monkeypatch.setattr(cfg, "_PIPELINE_CACHE", cache)
    initial = load_state(runs / "run-01")
    initial["gate_status"]["gate_s15"]["required_approvals"] = 2
    save_state(runs / "run-01", initial)

    def approve(result: Any) -> None:
        gate_id = str(result.order["gate"]["id"])
        token = make_approval_token(
            key=KEY, run_id="run-01", subject=gate_id, approver="human:test", action="approve"
        )
        gate_approve(
            "run-01", gate_id=gate_id, approver="human:test",
            evidence=["ok"], root=runs, approval_token=token,
        )

    result = None
    for _ in range(20):
        result = run_loop("run-01", FakeExecutor(), max_steps=30, root=runs)
        if result.code == 2:
            state = load_state(runs / "run-01")
            if result.order["gate"]["id"] == "gate_s15":
                approvals = state["gate_status"]["gate_s15"]["approvals"]
                assert [item["approver"] for item in approvals] == ["02-independent-verifier"]
                assert state["gate_status"]["gate_s15"]["status"] == "pending"
                assert state["stage_status"]["s15_quarantine"] == "review"
                break
            approve(result)
            continue
        raise AssertionError(f"unexpected stop: {result.status}: {result.message}")
    else:
        raise AssertionError("did not reach the mixed gate")
    assert result is not None and result.order["gate"]["id"] == "gate_s15"
    approve(result)
    run_loop("run-01", FakeExecutor(), max_steps=5, root=runs)
    assert load_state(runs / "run-01")["stage_status"]["s15_quarantine"] == "accepted"


def test_quarantine_rejects_symlinked_skill_dir(tmp_path: Path) -> None:
    from factory.quarantine import quarantine_skill

    skill = tmp_path / "real-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")
    link = tmp_path / "link-skill"
    try:
        link.symlink_to(skill, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(QuarantineError, match="symlink"):
        quarantine_skill(
            link, name="demo", pack="local", commit="local", license="MIT",
            lock_path=tmp_path / "skills-lock.json",
        )


def test_quarantine_cli_human_approved_caution_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from factory import cli as cli_module
    from factory.quarantine import ESCALATE_HUMAN, ScanResult

    result = ScanResult(
        recommendation="CAUTION", severity="MEDIUM", is_complete=True, coverage_percent=100.0,
        scanner_version="2.12.0",
    )
    entry = {"name": "demo", "sha256": "b" * 64}
    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *args, **kwargs: (ESCALATE_HUMAN, result, entry),  # noqa: ARG005
    )
    assert cli_module.main(["init", "--run-id", "run-01", "--runs-root", str(tmp_path)]) == 0
    skill = tmp_path / "skill"
    skill.mkdir()
    code = cli_module.main([
        "quarantine", "scan", str(skill), "--name", "demo",
        "--lock", str(tmp_path / "skills-lock.json"),
        "--approved-by", "human:alice", "--run-id", "run-01", "--runs-root", str(tmp_path),
    ])
    assert code == 0
    installs = [
        event for event in read_events(tmp_path / "run-01" / "blackbox.jsonl")
        if event["event_type"] == "SKILL_INSTALL"
    ]
    assert installs and installs[0]["why"] == "Human (human:alice) approved CAUTION skill"


def test_sandbox_masks_custom_xdg_data_and_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from factory.runtime.sandbox import _secret_home_collision, home_mask_args

    home = tmp_path / "home"
    home.mkdir()
    xdg_config = tmp_path / "xdg-config"
    xdg_data = tmp_path / "xdg-data"
    (xdg_config / "opencode").mkdir(parents=True)
    (xdg_config / "opencode" / "opencode.json").write_text("{}", encoding="utf-8")
    (xdg_data / "opencode").mkdir(parents=True)
    (xdg_data / "opencode" / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    args = home_mask_args(home)
    assert "--tmpfs" in args
    assert str(xdg_config) in args
    assert str(xdg_data) in args
    assert _secret_home_collision(home, (xdg_data / "opencode" / "auth.json").resolve())


def test_prompt_uses_dynamic_tests_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    init_run(
        "run-01", "brownfield", root=runs,
        artifact_paths={"product_src": "app/src", "product_tests": "app/tests"},
    )
    order = next_action("run-01", root=runs)
    prompt = build_prompt(order, run_dir=runs / "run-01")
    assert "app/tests" in prompt


def test_fake_uses_plan_command_for_non_python_run(tmp_path: Path) -> None:
    run_dir, _, _ = init_run(
        "bf-fake", "brownfield", root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "tests"},
    )
    (run_dir / "tests").mkdir()
    (run_dir / "tests" / "check.rs").write_text("// non-python test\n", encoding="utf-8")
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    claim = "python3 -c \"print('rust-ok')\""
    (run_dir / "artifacts" / "plan.md").write_text(
        "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Команда проверки |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        f"| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `tests/check.rs` | `{claim}` |\n",
        encoding="utf-8",
    )
    block = _product_check_block(run_dir)
    assert "### Проверка 4: тесты продукта" in block
    assert "rust-ok" in block
    assert claim in _deliverable({"task_id": "TASK-001", "owner": "12-fullstack-developer"}, "tests", claim)


def test_ui_timeseries_event_matches_reference_and_errors_are_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.ui import data as ui_data

    run_dir = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, run_dir)
    usage = run_dir / "runtime" / "usage.jsonl"
    records = [
        {"stage": "s00_intake", "tokens_total": 10, "seconds": 1.5, "usd": 0.1, "api_calls": 1},
        {"stage": "s1_spec", "tokens_total": 20, "seconds": 2.0, "usd": 0.2, "api_calls": 2},
        {"stage": "s4_build", "tokens_total": 30, "seconds": 3.0, "usd": 0.3, "api_calls": 3},
    ]
    usage.write_text("\n".join(json.dumps(row) for row in records) + "\n", encoding="utf-8")
    metrics = ["tokens", "seconds", "usd", "api_calls"]
    ui_data.clear_cache()
    result = ui_data._timeseries(run_dir, metrics, "event")
    events = read_events(run_dir / "blackbox.jsonl")
    from factory.config import load_pipeline

    stage_order = {stage["id"]: int(stage["order"]) for stage in load_pipeline()["stages"]}
    fields = {
        "tokens": "tokens_total",
        "seconds": "seconds",
        "usd": "usd",
        "api_calls": "api_calls",
    }

    def cumulative(stage: str | None, field: str):
        if stage not in stage_order:
            return None
        target = stage_order[stage]
        running = None
        for order in sorted(stage_order.values()):
            if order > target:
                break
            stage_total = None
            for record in records:
                if (
                    record.get("stage") in stage_order
                    and stage_order[record["stage"]] == order
                    and field in record
                ):
                    stage_total = (
                        record[field]
                        if stage_total is None
                        else stage_total + record[field]
                    )
            if stage_total is not None:
                running = stage_total if running is None else running + stage_total
        return running

    expected = []
    for event in events:
        stage = event.get("stage")
        for metric in metrics:
            expected.append({
                "t": event.get("timestamp_utc"),
                "stage": stage,
                "metric": metric,
                "value": cumulative(stage, fields[metric]),
            })
    assert result["points"] == expected

    with pytest.raises(ui_data.RunNotFound) as caught:
        ui_data._run_path("no-such-run", tmp_path)
    assert str(caught.value) == "run 'no-such-run' does not exist"
    assert str(tmp_path) not in str(caught.value)
    assert "state.json" in ui_data._public_error(
        OSError(f"cannot read {tmp_path}/runs/run-01/state.json"), tmp_path / "runs" / "run-01"
    )
    assert "/home/" not in ui_data._public_error(OSError("cannot read /home/user/run/state.json"))


def test_quickstart_defaults_to_sandbox_and_reflects_no_sandbox(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from factory.cli.commands.quickstart import cmd_quickstart

    runs_root = tmp_path / "runs"
    args = argparse.Namespace(
        mode="nano", run_id="qs-default", yes=True, sandbox=None,
        runs_root=str(runs_root), json=False,
    )
    assert cmd_quickstart(args) == 0
    out = capsys.readouterr().out
    assert "Sandbox: on" in out
    run_line = next(line for line in out.splitlines() if "factory run" in line)
    assert "--no-sandbox" not in run_line

    args = argparse.Namespace(
        mode="nano", run_id="qs-nosandbox", yes=True, sandbox=False,
        runs_root=str(runs_root), json=False,
    )
    assert cmd_quickstart(args) == 0
    out = capsys.readouterr().out
    assert "--no-sandbox" in out
    assert "Recommended for production runs" not in out


def test_docs_have_no_stale_audit_strings() -> None:
    checked = [
        ROOT / "docs" / "runtime.md",
        ROOT / "docs" / "eval.md",
        ROOT / "docs" / "adapters" / "hermes.md",
        ROOT / "README.en.md",
        ROOT / "eval" / "cases" / "brownfield-proxy-mini" / "idea.md",
        ROOT / ".github" / "workflows" / "ci.yml",
        ROOT / "factory" / "credential_proxy.py",
    ]
    text = "\n".join(path.read_text(encoding="utf-8") for path in checked)
    for stale in ("hermes -z", "Ubuntu-only", "Config::parse", "Config::validate", "3.1M", "2.9M", "4.5M"):
        assert stale not in text, stale


# --- Previously uncovered audit items --------------------------------------


def test_acl_revoke_covers_stage_and_task_verification_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.runtime import isolation

    run_dir = tmp_path / "run-01"
    (run_dir / "artifacts" / "verification" / "s4_build").mkdir(parents=True)
    (run_dir / "tasks" / "TASK-001" / "verification").mkdir(parents=True)
    calls: list[list[str]] = []
    monkeypatch.setattr(isolation, "_setfacl_quiet", lambda args: calls.append(list(args)))
    isolation._revoke_control_plane("executor", run_dir)
    flat = [" ".join(call).replace("\\", "/") for call in calls]
    assert any("artifacts/verification" in line and "-R -x u:executor" in line for line in flat)
    assert any("tasks/TASK-001/verification" in line and "-k" in line for line in flat)


def test_artifacts_cache_key_changes_with_pipeline_and_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import factory.config as cfg
    import factory.plugins as plugins

    monkeypatch.setattr(cfg, "_ARTIFACTS_CACHE", OrderedDict())
    load_artifacts("nano")
    assert len(cfg._ARTIFACTS_CACHE) == 1
    monkeypatch.setattr(plugins, "plugins_fingerprint", lambda: (("changed", 1, 2),))
    load_artifacts("nano")
    assert len(cfg._ARTIFACTS_CACHE) == 2


def test_policies_refuse_symlinked_cwd_and_root_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.policies import evaluate_policies

    run_dir = tmp_path / "run-01"
    run_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (run_dir / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))
    policies = tmp_path / "policies.yaml"
    policies.write_text(
        "schema_version: '1.0'\npolicies:\n"
        "  gate_s4:\n"
        "    - id: cmd\n      type: command\n      argv: [\"pytest\"]\n      cwd_relative: link\n",
        encoding="utf-8",
    )
    result = evaluate_policies(run_dir, "gate_s4", path=policies, registry=load_artifacts("nano"))
    assert any("cwd_relative contains a symlink" in failure for failure in result.failures)

    project = tmp_path / "project"
    project.mkdir()
    (project / "skills-lock.json").write_text('{"schema_version":"1.0.0","skills":[]}\n', encoding="utf-8")
    target = tmp_path / "target.md"
    target.write_text("# md\n", encoding="utf-8")
    (project / "real-link.md").symlink_to(target)
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    registry = {
        "artifacts": {
            "skills_lock": {"path": "real-link.md", "owner": "00-orchestrator", "root": True},
        }
    }
    policies.write_text(
        "schema_version: '1.0'\npolicies:\n"
        "  gate_s15:\n"
        "    - id: sec\n      type: required_sections\n      artifact: skills_lock\n"
        "      sections: [\"# md\"]\n",
        encoding="utf-8",
    )
    result = evaluate_policies(run_dir, "gate_s15", path=policies, registry=registry)
    assert any("contains a symlink" in failure for failure in result.failures)


def test_root_helper_write_all_handles_short_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from factory.runtime import root_helper

    target = tmp_path / "out.bin"
    fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o600)
    real_write = os.write

    def short_write(descriptor: int, data: Any) -> int:
        return real_write(descriptor, bytes(data)[:1])

    monkeypatch.setattr(root_helper.os, "write", short_write)
    try:
        root_helper._write_all(fd, b"abcdef")
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert target.read_bytes() == b"abcdef"


def test_role_cards_have_no_stale_brownfield_paths_or_scanner_pin() -> None:
    for card in sorted((ROOT / "factory" / "roles").glob("*.md")):
        text = card.read_text(encoding="utf-8")
        assert "runs/<run_id>/product/" not in text, card.name
        assert "2.12.0" not in text, card.name


def test_sync_nano_fixture_generated_artifacts() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_nano_fixture as sync
    finally:
        sys.path.pop(0)
    assert sync.is_generated_artifact("artifacts/verification/s4_build/verification.md")
    assert sync.is_generated_artifact("tasks/TASK-777/verification/verification.md")
    assert sync.is_generated_artifact("state.json")
    assert sync.is_generated_artifact("metrics.json")
    assert not sync.is_generated_artifact("tasks/TASK-001/deliverable.md")
    assert not sync.is_generated_artifact("product/src/todo.py")
