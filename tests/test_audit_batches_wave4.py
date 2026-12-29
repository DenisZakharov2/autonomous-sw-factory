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


def _cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    process_env = dict(os.environ)
    process_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "factory.cli", *args],
        cwd=Path(__file__).resolve().parent.parent,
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
