"""Audit batches 1-8, wave 4 regressions: low and nit cleanup.

Covers the four grouped cleanup themes from the PR-ready remediation
checklist: CLI/API boundary validation, exception narrowing and symlink/error
guards, Cyrillic/English hygiene, dead code and doc drift.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TMP_HOME_ENV = "HOME"
ROOT = Path(__file__).resolve().parent.parent


def _cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    process_env = dict(os.environ)
    process_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "factory.cli", *args],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


# -- B7-L-10 / B7-L-11: --k must be positive at CLI and API boundaries -------


def test_index_cli_rejects_non_positive_k(tmp_path):
    for value in ("0", "-3"):
        result = _cli(
            "index", "--query", "factory", "--k", value,
            env={TMP_HOME_ENV: str(tmp_path)},
        )
        assert result.returncode == 1, (value, result.stderr)
        assert "--k" in result.stderr
        assert "Traceback" not in result.stderr


def test_knowledge_cli_rejects_non_positive_k(tmp_path):
    index = tmp_path / "index.jsonl"
    for value in ("0", "-3"):
        result = _cli(
            "knowledge", "search", "--query", "factory", "--k", value,
            "--runs-root", str(tmp_path), "--index-path", str(index),
        )
        assert result.returncode == 1, (value, result.stderr)
        assert "--k" in result.stderr
        assert "Traceback" not in result.stderr
    assert not index.exists()


def test_retrieve_returns_nothing_for_non_positive_k(tmp_path):
    from factory import retrieval

    root = tmp_path / "repo"
    root.mkdir()
    (root / "note.md").write_text("alpha beta gamma\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)  # noqa: S607
    subprocess.run(["git", "add", "note.md"], cwd=root, check=True)  # noqa: S607
    index_dir = tmp_path / "index"
    retrieval.build_index(root=root, index_dir=index_dir)
    assert retrieval.retrieve("alpha", index_dir=index_dir, root=root, k=5)
    assert retrieval.retrieve("alpha", index_dir=index_dir, root=root, k=0) == []
    assert retrieval.retrieve("alpha", index_dir=index_dir, root=root, k=-3) == []


def test_search_lessons_returns_nothing_for_non_positive_k(tmp_path):
    from factory.knowledge import search_lessons

    run = tmp_path / "runs" / "run-a"
    (run / "artifacts").mkdir(parents=True)
    bullets = "".join(f"- alpha beta item {index}\n" for index in range(5))
    (run / "artifacts" / "lessons-learned.md").write_text(
        f"## 1. Что сработало\n\n{bullets}", encoding="utf-8"
    )
    index = tmp_path / "index.jsonl"
    assert search_lessons("alpha", root=tmp_path / "runs", index_path=index, k=5)
    assert search_lessons("alpha", root=tmp_path / "runs", index_path=index, k=0) == []
    assert search_lessons("alpha", root=tmp_path / "runs", index_path=index, k=-3) == []


# -- B7-L-12: approval-token validates --ttl and warns about the bearer token -


def test_approval_token_rejects_non_positive_ttl(tmp_path):
    env = {"FACTORY_APPROVAL_KEY": "a" * 32}
    for value in ("0", "-1"):
        result = _cli(
            "approval-token", "--run-id", "demo-01", "--gate", "gate_s00",
            "--approver", "human:reviewer", "--action", "approve",
            "--ttl", value, env=env,
        )
        assert result.returncode == 1, (value, result.stderr)
        assert "--ttl" in result.stderr
        assert result.stdout.strip() == ""
        assert "Traceback" not in result.stderr


def test_approval_token_help_warns_about_the_bearer_token():
    result = _cli("approval-token", "--help")
    assert result.returncode == 0, result.stderr
    assert "bearer" in result.stdout.lower()
    assert "do not log" in result.stdout.lower()


# -- B8-L-07: journal export rejects a negative limit -------------------------


def test_journal_table_rejects_negative_limit(tmp_path):
    from factory.ui import export

    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(ValueError, match="non-negative"):
        export.journal_table(run, limit=-5)
    assert export.journal_table(run, limit=None) == (export.JOURNAL_FIELDS, [])
    assert export.journal_table(run, limit=0) == (export.JOURNAL_FIELDS, [])
    assert export.journal_table(run, limit=10) == (export.JOURNAL_FIELDS, [])


# -- B8-L-08 / B8-L-11: export filenames and Content-Disposition -------------


def test_export_filenames_reject_injection():
    from factory.ui import export

    for bad in ('run"01', "run\r\nX-Injected: 1", "run/01", "run\\01", "..", "run..01"):
        with pytest.raises(ValueError):
            export.csv_filename("journal", bad)
        with pytest.raises(ValueError):
            export.xlsx_filename(bad)
    with pytest.raises(ValueError):
        export.csv_filename('jour"nal')
    with pytest.raises(ValueError):
        export.content_disposition('file"\r\nX: y')
    assert export.content_disposition("run-01-journal-20261229.csv") == (
        'attachment; filename="run-01-journal-20261229.csv"'
    )


def test_ui_download_rejects_unsafe_filename(tmp_path, monkeypatch):
    import threading
    import urllib.error
    import urllib.request

    from factory.engine import init_run
    from factory.ui import data, export
    from factory.ui.server import make_server

    init_run("run-01", "nano", root=tmp_path)
    data.clear_cache()
    monkeypatch.setattr(
        export, "csv_filename", lambda *_args, **_kwargs: 'bad"\r\nX-Injected: 1'
    )
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = (
            f"http://127.0.0.1:{httpd.server_address[1]}"
            "/api/runs/run-01/export/journal.csv"
        )
        try:
            with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310
                status = response.status
                headers = dict(response.headers)
        except urllib.error.HTTPError as exc:
            status = exc.code
            headers = dict(exc.headers)
    finally:
        httpd.shutdown()
        httpd.server_close()
        data.clear_cache()
    assert status == 500
    assert "Content-Disposition" not in headers


# -- B8-L-09: Excel sheet titles are validated --------------------------------


def test_xlsx_bytes_rejects_invalid_sheet_titles():
    try:
        import openpyxl  # noqa: F401
    except ImportError:  # pragma: no cover - dev extra ships openpyxl
        pytest.skip("openpyxl is not installed")
    from factory.ui import export

    assert export.xlsx_bytes({"Лист": (("value",), [{"value": "ok"}])})
    for bad in ("x" * 32, "a/b", "a\\b", "a?b", "a*b", "a[b", "a]b", "a:b", ""):
        with pytest.raises(ValueError, match="sheet title"):
            export.xlsx_bytes({bad: (("value",), [])})


# -- B8-L-13: Host header ports are validated fail-closed --------------------


def test_host_header_parser_validates_ports():
    from factory.ui.server import _hostname_from_host_header as parse

    assert parse("localhost:8420") == "localhost"
    assert parse("localhost:1") == "localhost"
    assert parse("localhost:65535") == "localhost"
    assert parse("127.0.0.1") == "127.0.0.1"
    assert parse("[::1]") == "::1"
    assert parse("[::1]:8420") == "::1"
    for bad in (
        "localhost:abc", "localhost:0", "localhost:65536", "localhost:",
        "localhost:-1", "localhost:8420x", "[::1]:", "[::1]:abc", "[::1]:0",
    ):
        assert parse(bad) is None, bad


# -- B7-L-07: budget probe hides error details and narrows exceptions --------


def test_budget_cli_hides_spend_errors_and_narrows_exceptions(tmp_path, monkeypatch, capsys):
    import argparse
    import json

    import factory.reliability as reliability_module
    from factory.cli.commands import budget as budget_module
    from factory.engine import init_run
    from factory.errors import FactoryError

    init_run("run-01", "nano", root=tmp_path)
    args = argparse.Namespace(run_id="run-01", runs_root=str(tmp_path))

    def fail(error: BaseException):
        def _boom(*_args, **_kwargs):
            raise error
        return _boom

    for error in (
        OSError(f"cannot read {tmp_path}/secret/ledger.jsonl"),
        FactoryError(f"broken ledger at {tmp_path}/secret"),
        ValueError(f"invalid value at {tmp_path}/secret"),
    ):
        monkeypatch.setattr(reliability_module, "budget_block", fail(error))
        assert budget_module.cmd_budget(args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["spend"]["alert"] == "budget_unknown"
        rendered = json.dumps(payload["spend"])
        assert str(tmp_path) not in rendered
        assert "secret" not in rendered

    monkeypatch.setattr(
        reliability_module, "budget_block", fail(RuntimeError("unexpected bug"))
    )
    with pytest.raises(RuntimeError, match="unexpected bug"):
        budget_module.cmd_budget(args)


# -- B8-L-02 / B8-L-01 / B8-L-03: reliability probe and tests stamp guards ---


def test_tests_stamp_rejects_paths_outside_the_run(tmp_path, monkeypatch):
    import factory.config as config_module
    from factory.ui import data

    run = tmp_path / "runs" / "run-01"
    tests = run / "product" / "tests"
    tests.mkdir(parents=True)
    inside = tests / "test_inside.py"
    inside.write_text("assert True\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_outside.py").write_text("assert True\n", encoding="utf-8")

    monkeypatch.setattr(
        config_module,
        "load_run_artifacts",
        lambda _run_path: {
            "artifacts": {
                "product_tests": {"path": "../outside"},
                "product_src": {"path": str(outside)},
            }
        },
    )
    stamp = data._tests_stamp(run)
    assert stamp == (inside.stat().st_mtime_ns, inside.stat().st_size)


def test_tests_stamp_survives_one_unreadable_file(tmp_path, monkeypatch):
    import factory.config as config_module
    from factory.ui import data

    run = tmp_path / "run-01"
    tests = run / "product" / "tests"
    tests.mkdir(parents=True)
    good = tests / "test_good.py"
    good.write_text("assert True\n", encoding="utf-8")
    bad = tests / "test_bad.py"
    bad.write_text("assert True\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "load_run_artifacts", lambda _p: {"artifacts": {}})
    original_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == bad:
            raise PermissionError("denied")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    stamp = data._tests_stamp(run)
    assert stamp == (good.stat().st_mtime_ns, good.stat().st_size)


# -- B7-L-02: doctor reports unreadable and symlinked repository files -------


def _doctor_repo(tmp_path):
    package = tmp_path / "repo" / "factory"
    package.mkdir(parents=True)
    repo = package.parent
    (repo / "VERSION").write_text("0.0.1", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    (repo / "LICENSE").write_text(
        "Permission is hereby granted, free of charge\n", encoding="utf-8"
    )
    return package, repo


def _doctor_namespace():
    import argparse

    return argparse.Namespace(json=True)


def test_doctor_reports_non_utf8_repository_files(tmp_path, monkeypatch, capsys):
    import json

    from factory.cli.commands import doctor as doctor_module

    package, repo = _doctor_repo(tmp_path)
    (repo / "LICENSE").write_bytes(b"\xff\xfe not utf-8")
    monkeypatch.setattr(doctor_module, "PACKAGE_ROOT", package)
    monkeypatch.setattr(doctor_module, "project_root", lambda: repo)
    monkeypatch.setattr(doctor_module, "doctor_report", lambda: {"errors": [], "warnings": []})

    assert doctor_module.cmd_doctor(_doctor_namespace()) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("cannot read LICENSE" in error for error in errors)


def test_doctor_reports_symlinked_repository_files(tmp_path, monkeypatch, capsys):
    import json

    from factory.cli.commands import doctor as doctor_module

    package, repo = _doctor_repo(tmp_path)
    try:
        (repo / "real_version").write_text("0.0.1", encoding="utf-8")
        (repo / "VERSION").unlink()
        (repo / "VERSION").symlink_to(repo / "real_version")
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.setattr(doctor_module, "PACKAGE_ROOT", package)
    monkeypatch.setattr(doctor_module, "project_root", lambda: repo)
    monkeypatch.setattr(doctor_module, "doctor_report", lambda: {"errors": [], "warnings": []})

    assert doctor_module.cmd_doctor(_doctor_namespace()) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert any("VERSION must not be a symlink" in error for error in errors)


# -- B8-L-17 / B8-L-18 / B8-N-07: fixture sync symlink and encoding guards ---


def _run_sync(monkeypatch, examples: Path, fixture: Path, mode: str) -> int:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_nano_fixture as sync
    finally:
        sys.path.pop(0)
    monkeypatch.setattr(sync, "EXAMPLES", examples)
    monkeypatch.setattr(sync, "FIXTURE", fixture)
    monkeypatch.setattr(sys, "argv", ["sync_nano_fixture.py", mode])
    return sync.main()


def test_sync_nano_fixture_ignores_symlinks(tmp_path, monkeypatch):
    examples = tmp_path / "examples"
    fixture = tmp_path / "fixture"
    examples.mkdir()
    fixture.mkdir()
    (examples / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "same.txt").write_text("same\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    try:
        (examples / "link_from_examples.txt").symlink_to(outside)
        (fixture / "link_in_fixture.txt").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")

    assert _run_sync(monkeypatch, examples, fixture, "--check") == 0
    assert _run_sync(monkeypatch, examples, fixture, "--fix") == 0
    assert (fixture / "link_in_fixture.txt").is_symlink()
    assert not (fixture / "link_from_examples.txt").exists()
    assert outside.read_text(encoding="utf-8") == "outside\n"


def test_sync_nano_fixture_fix_does_not_write_through_symlinked_directory(
    tmp_path, monkeypatch
):
    examples = tmp_path / "examples"
    fixture = tmp_path / "fixture"
    examples.mkdir()
    fixture.mkdir()
    (examples / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "same.txt").write_text("same\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (examples / "sub").mkdir()
    (examples / "sub" / "new.txt").write_text("new\n", encoding="utf-8")
    try:
        (fixture / "sub").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    assert _run_sync(monkeypatch, examples, fixture, "--fix") == 0
    assert not (outside / "new.txt").exists()


def test_sync_nano_fixture_handles_non_utf8_json(tmp_path, monkeypatch):
    examples = tmp_path / "examples"
    fixture = tmp_path / "fixture"
    examples.mkdir()
    fixture.mkdir()
    (examples / "data.json").write_bytes(b"\xff\xfe not utf-8")
    (fixture / "data.json").write_bytes(b"\xff\xfe not utf-8")
    (examples / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "same.txt").write_text("same\n", encoding="utf-8")

    assert _run_sync(monkeypatch, examples, fixture, "--check") == 0
    (fixture / "data.json").write_bytes(b"\xfe\xff other bytes")
    assert _run_sync(monkeypatch, examples, fixture, "--check") == 1
    assert _run_sync(monkeypatch, examples, fixture, "--fix") == 0
    assert (fixture / "data.json").read_bytes() == b"\xff\xfe not utf-8"


# -- B5-N-19 / B7-N-03..05 / B8-N-02: English modules carry no Russian prose --


def test_english_modules_contain_no_russian_prose():
    import re

    cyrillic = re.compile(r"[А-Яа-яЁё]")
    modules = (
        "factory/retrieval.py",
        "factory/cli/commands/index.py",
        "factory/cli/commands/knowledge.py",
        "factory/cli/commands/setup_executor.py",
        "factory/ui/data.py",
    )
    for name in modules:
        text = (ROOT / name).read_text(encoding="utf-8")
        hits = [line for line in text.splitlines() if cyrillic.search(line)]
        hits = [
            line for line in hits
            if not (name == "factory/retrieval.py" and 'r"[a-zа-яё0-9_]+"' in line)
        ]
        assert hits == [], (name, hits)


# -- B7-N-02: run command shares one run_loop call through nullcontext --------


def test_run_command_enters_executor_user_scope(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    import factory.runtime.loop as loop_module
    from factory.cli import build_parser
    from factory.cli.commands import run as run_module
    from factory.engine import init_run

    init_run("run-01", "nano", root=tmp_path)
    calls: list[tuple] = []

    @contextmanager
    def fake_scope(user, run_id, run_dir, env):
        calls.append(("enter", user, run_id, run_dir))
        try:
            yield
        finally:
            calls.append(("exit",))

    def fake_run_loop(*_args, **_kwargs):
        calls.append(("loop",))
        return SimpleNamespace(
            run_id="run-01",
            status="ok",
            code=0,
            steps=0,
            stage="s_in",
            message="",
            usage={},
            evidence_path=None,
        )

    def fake_sandbox_env():
        return {}

    import factory.runtime.isolation as isolation_module
    import factory.runtime.sandbox as sandbox_module

    monkeypatch.setattr(isolation_module, "executor_user_scope", fake_scope)
    monkeypatch.setattr(sandbox_module, "sandbox_env", fake_sandbox_env)
    monkeypatch.setattr(loop_module, "run_loop", fake_run_loop)
    args = build_parser().parse_args([
        "run", "--run-id", "run-01", "--executor", "fake",
        "--executor-user", "factory-executor", "--runs-root", str(tmp_path),
        "--json",
    ])
    assert run_module.cmd_run(args) == 0
    assert [call[0] for call in calls] == ["enter", "loop", "exit"]
    assert calls[0][1] == "factory-executor"
