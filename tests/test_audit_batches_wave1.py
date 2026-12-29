"""Audit batches 1-8, wave 1 regressions: trust boundary / symlinks / containment."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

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


# -- shared helper: bounded Windows file locking -----------------------------


class _FakeWindowsLock:
    LK_NBLCK = 1
    LK_UNLCK = 2

    def __init__(self, failures: list[int | None]) -> None:
        self.failures = failures
        self.calls: list[tuple[int, int]] = []

    def locking(self, fd: int, mode: int, nbytes: int) -> None:  # noqa: ARG002
        self.calls.append((fd, mode))
        if mode == self.LK_NBLCK and self.failures:
            code = self.failures.pop(0)
            if code is not None:
                raise OSError(code, "lock failed")


class _FakeLockHandle:
    def __init__(self) -> None:
        self.offsets: list[int] = []

    def seek(self, offset: int) -> None:
        self.offsets.append(offset)

    def fileno(self) -> int:
        return 42


def test_windows_lock_helper_retries_contention_and_distinguishes_fatal(monkeypatch):
    import errno as errno_mod

    from factory import paths

    monkeypatch.setattr(paths.time, "sleep", lambda _s: None)
    fake = _FakeWindowsLock([errno_mod.EACCES, errno_mod.EDEADLK, None])
    monkeypatch.setattr(paths, "msvcrt", fake)
    handle = _FakeLockHandle()
    paths.acquire_windows_lock(handle, timeout_s=1.0)
    paths.release_windows_lock(handle)
    assert [mode for _fd, mode in fake.calls] == [1, 1, 1, 2]
    assert handle.offsets and all(offset == 0 for offset in handle.offsets)

    fatal = _FakeWindowsLock([errno_mod.EPERM])
    monkeypatch.setattr(paths, "msvcrt", fatal)
    with pytest.raises(OSError) as excinfo:
        paths.acquire_windows_lock(_FakeLockHandle(), timeout_s=1.0)
    assert excinfo.value.errno == errno_mod.EPERM
    assert len(fatal.calls) == 1


def test_windows_lock_helper_times_out_when_contention_persists(monkeypatch):
    import errno as errno_mod

    from factory import paths

    monkeypatch.setattr(paths.time, "sleep", lambda _s: None)
    ticks = iter([0.0, 1.0])
    monkeypatch.setattr(paths.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(paths, "msvcrt", _FakeWindowsLock([errno_mod.EACCES, errno_mod.EACCES]))
    with pytest.raises(TimeoutError, match="timed out"):
        paths.acquire_windows_lock(_FakeLockHandle(), timeout_s=0.5)


def test_lock_call_sites_map_windows_failures_to_their_error(tmp_path, monkeypatch):
    import errno as errno_mod

    import factory.checkpoint as checkpoint
    import factory.engine.gates as gates
    import factory.journal as journal
    from factory import paths
    from factory.errors import ConfigError, JournalError, RunError

    monkeypatch.setattr(paths.time, "sleep", lambda _s: None)
    monkeypatch.setattr(paths, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    monkeypatch.setattr(journal, "fcntl", None)
    monkeypatch.setattr(journal, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    with pytest.raises(JournalError, match="cannot lock journal"), journal._locked(
        tmp_path / "journal.lock"
    ):
        pass

    monkeypatch.setattr(checkpoint, "fcntl", None)
    monkeypatch.setattr(paths, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    monkeypatch.setattr(checkpoint, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    with pytest.raises(ConfigError, match="cannot lock checkpoint store"), checkpoint._store_lock(
        tmp_path / "store.json"
    ):
        pass

    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(gates, "fcntl", None)
    monkeypatch.setattr(paths, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    monkeypatch.setattr(gates, "msvcrt", _FakeWindowsLock([errno_mod.EPERM]))
    with pytest.raises(RunError, match="cannot lock approval JTI lock"), gates._jti_store_lock():
        pass


# -- B3-08: load_run_artifacts must not silently fall back on a broken state -


def test_b3_08_corrupt_or_symlinked_state_is_not_silently_ignored(tmp_path):
    from factory.config import ConfigError, load_artifacts, load_run_artifacts

    real_state = tmp_path / "real_state.json"
    real_state.write_text('{"schema_version": "1.0.0", "mode": "brownfield"}', encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    state_file = run_dir / "state.json"
    state_file.symlink_to(real_state)
    with pytest.raises(ConfigError, match="symlink"):
        load_run_artifacts(run_dir)

    state_file.unlink()
    state_file.write_bytes(b"\xff\xfe broken")
    with pytest.raises(ConfigError, match="cannot read run state"):
        load_run_artifacts(run_dir)

    state_file.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_run_artifacts(run_dir)

    state_file.unlink()
    assert load_run_artifacts(run_dir) == load_artifacts()


# -- B3-25: trace _task_exists must not follow or crash on a broken state ----


def test_b3_25_task_exists_handles_symlinked_and_corrupt_state(tmp_path):
    from factory.trace import _task_exists

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    real_state = tmp_path / "state.json"
    real_state.write_text(json.dumps({"tasks": {"TASK-001": {}}}), encoding="utf-8")
    state_file = run_dir / "state.json"
    state_file.symlink_to(real_state)
    assert _task_exists(run_dir, "TASK-001") is False

    state_file.unlink()
    state_file.write_bytes(b"\xff\xfe broken")
    assert _task_exists(run_dir, "TASK-001") is False

    state_file.write_text("{not json", encoding="utf-8")
    assert _task_exists(run_dir, "TASK-001") is False

    state_file.write_text("[]", encoding="utf-8")
    assert _task_exists(run_dir, "TASK-001") is False

    state_file.write_text(json.dumps({"tasks": {"TASK-001": {}}}), encoding="utf-8")
    assert _task_exists(run_dir, "TASK-001") is True


# -- B4-03: pre-hashed journal artifact entries are validated inline ---------


def test_b4_03_normalise_rejects_bad_prehashed_entries(tmp_path):
    from factory.errors import JournalError
    from factory.journal import _normalise_artifacts

    run = tmp_path / "run"
    run.mkdir()
    good = {"path": "artifacts/spec.md", "sha256": "a" * 64, "bytes": 7}
    bad_cases = [
        {**good, "path": "artifacts\\spec.md"},
        {**good, "sha256": "xyz"},
        {**good, "sha256": "A" * 64},
        {**good, "bytes": -1},
        {**good, "bytes": True},
        {**good, "bytes": "7"},
        {**good, "old_sha256": "bad"},
        {**good, "old_sha256": "B" * 64},
    ]
    for bad in bad_cases:
        with pytest.raises(JournalError):
            _normalise_artifacts(run, [bad])
    entry = _normalise_artifacts(run, [good])[0]
    assert entry == good
    with_old = _normalise_artifacts(run, [{**good, "old_sha256": "b" * 64}])[0]
    assert with_old["old_sha256"] == "b" * 64


# -- B5-01: unreadable idea.md is a ConfigError ------------------------------


def test_b5_01_load_case_maps_idea_read_errors_to_config(tmp_path, monkeypatch):
    import shutil

    from factory.config import ConfigError
    from factory.eval import load_case

    cases = Path(__file__).resolve().parent.parent / "eval" / "cases" / "nano-todo"
    case_dir = tmp_path / "nano-todo"
    shutil.copytree(cases, case_dir)
    real_read_text = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self == case_dir / "idea.md":
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    with pytest.raises(ConfigError, match="cannot read idea.md"):
        load_case(case_dir)


# -- B5-02: seed tar members: negative size and duplicate names -------------


def test_b5_02_seed_member_errors_rejects_negative_size_and_duplicates(tmp_path):
    import io
    import tarfile

    from factory.eval import _seed_member_errors

    seed = {"archive": tmp_path / "seed.tar.gz", "manifest": {}}
    duplicate = tmp_path / "dup.tar.gz"
    with tarfile.open(duplicate, "w:gz") as tar:
        for name, payload in (("./same.txt", b"a\n"), ("same.txt", b"b\n")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    with tarfile.open(duplicate, "r:gz") as tar:
        errors = _seed_member_errors(tar.getmembers(), seed)
    assert any("duplicate" in error for error in errors), errors

    negative = tarfile.TarInfo("neg.txt")
    negative.type = tarfile.REGTYPE
    negative.size = -1
    errors = _seed_member_errors([negative], seed)
    assert any("negative size" in error for error in errors), errors


# -- B5-07: operator extra allowed files pass unsafe_producer_path ----------


def test_b5_07_normalize_issue_validates_extra_allowed_files():
    from factory.gh_import import normalize_issue

    raw = {"number": 21, "title": "x", "body": "", "labels": ["path:app/src"]}
    for unsafe in ("artifacts/verification/x", "state.json", "runtime/x"):
        with pytest.raises(ValueError, match="not producer-writable"):
            normalize_issue(raw, "12-fullstack-developer", [unsafe])
    normalized = normalize_issue(raw, "12-fullstack-developer", ["app/tests"])
    assert normalized["task"]["allowed_files"] == ["app/src", "app/tests"]


# -- B5-16: retrieval containment and guarded index load ---------------------


def test_b5_16_tracked_files_rejects_symlink_parent_outside_root(tmp_path, monkeypatch):
    from factory import retrieval

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    real = repo / "real.md"
    real.write_text("real\n", encoding="utf-8")
    (repo / "linked").symlink_to(outside, target_is_directory=True)
    completed = subprocess.CompletedProcess(
        ["git", "ls-files"], 0, stdout="real.md\nlinked/secret.md\n", stderr=""
    )
    monkeypatch.setattr(retrieval.subprocess, "run", lambda *_a, **_k: completed)
    assert retrieval._tracked_files(repo) == [real]


def test_b5_16_retrieve_ignores_symlinked_and_corrupt_index(tmp_path):
    from factory import retrieval

    index_dir = tmp_path / "index"
    index_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps(
            {
                "root": str(tmp_path),
                "chunks": [
                    {
                        "path": "doc.md",
                        "start_line": 1,
                        "end_line": 1,
                        "text": "factory token",
                        "tokens": ["factory", "token"],
                    }
                ],
                "df": {"factory": 1, "token": 1},
                "avgdl": 2.0,
                "doc_lens": [2],
            }
        ),
        encoding="utf-8",
    )
    index = index_dir / "index.json"
    index.symlink_to(outside)
    assert retrieval.retrieve("factory", index_dir=index_dir) == []

    index.unlink()
    index.write_bytes(b"\xff\xfe broken")
    assert retrieval.retrieve("factory", index_dir=index_dir) == []

    index.write_text("{not json", encoding="utf-8")
    assert retrieval.retrieve("factory", index_dir=index_dir) == []

    index.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    assert retrieval.retrieve("factory", index_dir=index_dir) == []


# -- B6-M-06: evidence filenames reject a traversal stage --------------------


def test_b6_m_06_evidence_store_rejects_traversal_stage(tmp_path):
    from factory.errors import JournalError
    from factory.runtime.evidence import EvidenceStore

    store = EvidenceStore(tmp_path / "run")
    for bad in ("../escape", "a/b", "..", "a..b", "bad stage", "x\\y"):
        with pytest.raises(JournalError, match="unsafe stage"):
            store.write_step(1, {"stage": bad}, {})
        with pytest.raises(JournalError, match="unsafe stage"):
            store.write_human_stop({"stage": bad}, {})
    assert not store.directory.exists()

    path = store.write_step(1, {"stage": "s4_build"}, {"status": "ok"})
    assert path.parent == store.directory
    assert path.name.endswith("-s4_build-01.json")


# -- B6-M-08: root-helper hash read is no-follow and size-capped ------------


def test_b6_m_08_root_helper_rejects_symlink_and_oversized(tmp_path, monkeypatch):
    import factory.verify.core as verify_core
    from factory.runtime import isolation, root_helper

    monkeypatch.setattr(root_helper, "render_helper_script", lambda: "echo hi\n")
    monkeypatch.setattr(isolation, "LEGACY_POLKIT_RULE", tmp_path / "absent.rules")
    target = tmp_path / "helper-real"
    target.write_text("echo hi\n", encoding="utf-8")
    link = tmp_path / "factory-root-helper"
    link.symlink_to(target)
    monkeypatch.setattr(isolation, "HELPER_PATH", link)
    errors = verify_core._executor_boundary_errors()
    assert any("symlink" in error for error in errors), errors

    big = tmp_path / "factory-root-helper-big"
    big.write_bytes(b"x" * (verify_core.ROOT_HELPER_LIMIT + 1))
    monkeypatch.setattr(isolation, "HELPER_PATH", big)
    errors = verify_core._executor_boundary_errors()
    assert any("too large" in error for error in errors), errors


# -- B6-M-09: root ACL warnings skip symlinked runs --------------------------


def test_b6_m_09_root_acl_warnings_ignores_symlinked_run(tmp_path, monkeypatch):
    import factory.verify.core as verify_core

    outside = tmp_path / "outside"
    outside.mkdir()
    os.chmod(outside, 0o777)  # noqa: S103 - world-writable fixture for the ACL warning
    runs = tmp_path / "runs"
    runs.mkdir()
    real = runs / "real"
    real.mkdir()
    os.chmod(real, 0o755)  # noqa: S103 - readable fixture directory
    link = runs / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setattr(verify_core.shutil, "which", lambda _name: "/usr/bin/getfacl")
    seen: list[str] = []

    def fake_run(argv, **_kwargs):
        seen.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(verify_core.subprocess, "run", fake_run)
    warnings = verify_core._run_root_acl_warnings()
    assert not any(str(link) in warning for warning in warnings), warnings
    assert str(link) not in seen
    assert seen == [str(real)]


# -- ENG-2A-09: approval-token run_id delimiter validation -------------------


def test_eng_2a_09_approval_token_rejects_delimiters_in_run_id(monkeypatch):
    from factory.engine.gates import _verify_approval_token, make_approval_token
    from factory.errors import RunError

    key = b"a" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    for run_id in ("a|b", "a\nb", "a\rb"):
        with pytest.raises(RunError, match="run_id"):
            make_approval_token(
                key=key,
                run_id=run_id,
                subject="gate_s00",
                approver="human:x",
                action="approve",
            )
        with pytest.raises(RunError, match="run_id"):
            _verify_approval_token(
                run_id, "gate_s00", "human:x", "9999999999.abcdefgh.00", "approve"
            )
