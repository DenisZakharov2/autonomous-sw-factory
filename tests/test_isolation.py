"""isolation.stop_unit: отказ helper'а не должен теряться молча."""
from __future__ import annotations

import subprocess

import pytest

from factory.runtime import isolation
from factory.runtime.base import RuntimeFailure


def test_stop_unit_raises_on_helper_failure(monkeypatch):
    def fake_run(argv, *, input_text=None):  # noqa: ARG001
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr="noise\n" * 200 + "factory-root-helper: pid 42 did not die after SIGKILL\n",
        )

    monkeypatch.setattr(isolation, "_run", fake_run)
    with pytest.raises(RuntimeFailure, match="did not die after SIGKILL") as excinfo:
        isolation.stop_unit("run-01", 5, "factory-executor")
    # В сообщение попадает хвост stderr, а не весь вывод.
    assert len(str(excinfo.value)) < 600


def test_stop_unit_passes_the_stop_command(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, *, input_text=None):  # noqa: ARG001
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(isolation, "_run", fake_run)
    isolation.stop_unit("run-01", 5, "factory-executor")
    assert calls[0][0] == "pkexec"
    assert calls[0][-3:] == [
        "stop",
        "factory-executor",
        str(isolation.pid_file_path("run-01", 5)),
    ]
