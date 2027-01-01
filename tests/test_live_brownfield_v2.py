"""Regression tests for the v2 live brownfield rerun findings.

The run against an external repository (FACTORY_ROOT != factory source tree)
must not resolve project-root artifacts against the factory's own checkout,
and the target repository has to stay readable inside the executor sandbox.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from factory.cli.commands.init import _warn_default_project_root
from factory.runtime.sandbox import sandbox_command, sandbox_usable

SANDBOX = pytest.mark.skipif(
    not sandbox_usable(network=True),
    reason="bubblewrap sandbox is not usable in this environment",
)
POSIX_ONLY = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt",
    reason="POSIX symlinks only",
)


def _has_ro_bind(cmd: list[str], path: Path) -> bool:
    bind = ["--ro-bind", str(path), str(path)]
    return any(cmd[i : i + 3] == bind for i in range(len(cmd) - 2))


def test_init_warns_when_factory_root_is_not_set(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    _warn_default_project_root("brownfield", base=tmp_path)
    err = capsys.readouterr().err
    assert "FACTORY_ROOT" in err
    assert str(tmp_path.resolve()) in err


def test_init_project_root_warning_only_for_brownfield(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    _warn_default_project_root("brownfield", base=tmp_path)
    assert capsys.readouterr().err == ""
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    _warn_default_project_root("nano", base=tmp_path)
    assert capsys.readouterr().err == ""


@SANDBOX
def test_sandbox_mounts_external_project_root_readonly(tmp_path, monkeypatch):
    project = tmp_path / "repo"
    run = project / "runs" / "run-01"
    run.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    cmd = sandbox_command(["true"], run)
    assert _has_ro_bind(cmd, project.resolve()), cmd


@SANDBOX
@POSIX_ONLY
def test_sandbox_mounts_realpath_when_factory_root_is_a_symlink(tmp_path, monkeypatch):
    project = tmp_path / "real-repo"
    run = project / "runs" / "run-01"
    run.mkdir(parents=True)
    link = tmp_path / "repo-link"
    link.symlink_to(project, target_is_directory=True)
    monkeypatch.setenv("FACTORY_ROOT", str(link))
    cmd = sandbox_command(["true"], run)
    assert _has_ro_bind(cmd, project.resolve()), cmd
