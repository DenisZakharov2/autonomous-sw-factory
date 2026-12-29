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
