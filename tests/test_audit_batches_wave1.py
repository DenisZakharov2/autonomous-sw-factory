"""Audit batches 1-8, wave 1 regressions: trust boundary / symlinks / containment."""
from __future__ import annotations

import os

import pytest

POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem semantics")


# -- shared helper: safe UTF-8 read ------------------------------------------


def test_read_utf8_returns_text_for_a_regular_file(tmp_path):
    from factory.paths import _read_utf8

    path = tmp_path / "note.md"
    path.write_text("привет\n", encoding="utf-8")
    text, error = _read_utf8(path)
    assert text == "привет\n"
    assert error is None


def test_read_utf8_returns_error_for_missing_and_non_utf8_files(tmp_path):
    from factory.paths import _read_utf8

    missing_text, missing_error = _read_utf8(tmp_path / "absent.txt")
    assert missing_text is None
    assert isinstance(missing_error, OSError)

    broken = tmp_path / "broken.txt"
    broken.write_bytes(b"\xff\xfe broken")
    broken_text, broken_error = _read_utf8(broken)
    assert broken_text is None
    assert isinstance(broken_error, UnicodeDecodeError)


# -- shared helper: positive finite CLI bounds -------------------------------


def test_require_positive_finite_rejects_nonfinite_and_nonpositive():
    from factory.cli.common import _require_positive_finite
    from factory.errors import FactoryError

    for value in (0, -1, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(FactoryError, match="must be a finite number greater than 0"):
            _require_positive_finite("--timeout", value)
    _require_positive_finite("--timeout", 1.5)
    _require_positive_finite("--budget-tokens", 10)


def test_cli_rejects_nonfinite_timeout_and_budget(tmp_path, capsys, monkeypatch):
    from factory.cli import main

    runs = tmp_path / "runs"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    for command, extra in (
        ("run", ["--timeout", "nan"]),
        ("run", ["--budget-usd", "inf"]),
        ("eval", ["--timeout", "nan"]),
        ("eval", ["--budget-minutes", "inf"]),
    ):
        argv = [command]
        if command == "run":
            argv += ["--run-id", "x", "--executor", "fake", "--runs-root", str(runs)]
        else:
            argv += ["--cases", str(tmp_path), "--runs-root", str(runs)]
        code = main([*argv, *extra])
        assert code == 1
        assert "finite number greater than 0" in capsys.readouterr().err
