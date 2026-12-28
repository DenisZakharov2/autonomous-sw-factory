"""Brownfield importer (task 2.5): GitHub issues -> TASK-GH-NNN tasks."""
from __future__ import annotations

import json
import subprocess

import pytest

from factory.engine import init_run
from factory.errors import RunError
from factory.gh_import import (
    fetch_gh_issues,
    import_issues,
    load_issues_file,
    task_id_for_issue,
)
from factory.state import load_state, save_state


def _brownfield_run(tmp_path, run_id="run-01"):
    run_dir, state, event = init_run(run_id, "brownfield", root=tmp_path)
    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    return run_dir, event

ISSUES = [
    {
        "number": 7,
        "title": "Падает импорт при пустом REQ",
        "body": "Нужно для REQ-042 и REQ-007",
        "labels": [{"name": "bug"}, {"name": "role:04-team-lead"}, {"name": "path:app/src"}],
        "url": "https://github.com/o/r/issues/7",
        "state": "OPEN",
    },
    {
        "number": 12,
        "title": "Добавить экспорт",
        "body": "Без требований",
        "labels": ["enhancement", "path:app/export"],
        "url": "https://github.com/o/r/issues/12",
        "state": "OPEN",
    },
]


def test_import_creates_tasks_meta_and_deliverable_skeleton(tmp_path):
    run_dir, _event = _brownfield_run(tmp_path)
    report = import_issues("run-01", ISSUES, root=tmp_path)

    assert report["created"] == ["TASK-GH-12", "TASK-GH-7"]
    assert report["skipped"] == []
    state = load_state(run_dir)
    seven = state["tasks"]["TASK-GH-7"]
    assert seven["stage"] == "s4_build"
    assert seven["status"] == "pending"
    assert seven["owner"] == "04-team-lead"  # role: label wins
    assert seven["reqs"] == ["REQ-007", "REQ-042"]
    assert seven["allowed_files"] == ["app/src"]
    assert state["tasks"]["TASK-GH-12"]["owner"] == "12-fullstack-developer"

    for task_id in ("TASK-GH-7", "TASK-GH-12"):
        task_dir = run_dir / "tasks" / task_id
        meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta["task_id"] == task_id
        assert meta["url"].endswith(f"/{meta['issue_number']}")
        deliverable = (task_dir / "deliverable.md").read_text(encoding="utf-8")
        assert task_id in deliverable
        assert "exit_code: —" in deliverable  # skeleton never fakes a result
        assert (task_dir / "verification").is_dir()


def test_reimport_is_idempotent_and_preserves_deliverable(tmp_path):
    run_dir, _event = _brownfield_run(tmp_path)
    import_issues("run-01", ISSUES, root=tmp_path)
    deliverable = run_dir / "tasks" / "TASK-GH-7" / "deliverable.md"
    deliverable.write_text("# начата работа\n", encoding="utf-8")

    changed = [dict(ISSUES[0], title="Падает импорт при пустом REQ (исправлено)")]
    report = import_issues("run-01", changed, root=tmp_path)

    assert report["created"] == []
    assert report["updated"] == ["TASK-GH-7"]
    assert deliverable.read_text(encoding="utf-8") == "# начата работа\n"
    meta = json.loads((run_dir / "tasks" / "TASK-GH-7" / "meta.json").read_text(encoding="utf-8"))
    assert meta["title"].endswith("(исправлено)")


def test_bad_entries_are_skipped_with_reasons(tmp_path):
    run_dir, _event = _brownfield_run(tmp_path)
    report = import_issues(
        "run-01",
        [
            {"title": "без номера"},
            {"number": 5},
            {"number": 6, "title": "чужая роль", "labels": [{"name": "role:bogus-role"}]},
            ISSUES[0],
            ISSUES[0],
        ],
        root=tmp_path,
    )
    assert report["created"] == ["TASK-GH-7"]
    reasons = [row["reason"] for row in report["skipped"]]
    assert len(reasons) == 4
    assert any("positive integer" in reason for reason in reasons)
    assert any("no title" in reason for reason in reasons)
    assert any("bogus-role" in reason for reason in reasons)
    assert any("duplicate" in reason for reason in reasons)
    assert "TASK-GH-6" not in load_state(run_dir)["tasks"]


def test_issue_without_allowed_files_is_skipped(tmp_path):
    """ENG-09: a plan task with no allowed_files is invalid; skip it with a reason."""
    run_dir, _event = _brownfield_run(tmp_path)
    report = import_issues(
        "run-01",
        [
            {
                "number": 13,
                "title": "Без пути",
                "body": "",
                "labels": ["enhancement"],
            }
        ],
        root=tmp_path,
    )
    assert report["created"] == []
    assert report["skipped"] == [
        {
            "number": 13,
            "reason": "no allowed_files: add a path:<dir> label or --allowed-file",
        }
    ]
    assert "TASK-GH-13" not in load_state(run_dir)["tasks"]


def test_import_requires_brownfield_mode(tmp_path):
    init_run("run-01", "nano", root=tmp_path)
    with pytest.raises(RunError, match="brownfield"):
        import_issues("run-01", ISSUES, root=tmp_path)


def test_task_id_mapping():
    assert task_id_for_issue(7) == "TASK-GH-7"
    assert task_id_for_issue("42") == "TASK-GH-42"
    with pytest.raises(ValueError):
        task_id_for_issue(0)
    with pytest.raises(ValueError):
        task_id_for_issue("abc")


def test_load_issues_file_shapes(tmp_path):
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps(ISSUES), encoding="utf-8")
    assert load_issues_file(bare) == ISSUES

    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(json.dumps({"issues": ISSUES}), encoding="utf-8")
    assert load_issues_file(wrapped) == ISSUES

    with pytest.raises(RunError, match="not found"):
        load_issues_file(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text('{"nope": 1}', encoding="utf-8")
    with pytest.raises(RunError, match="expected a JSON list"):
        load_issues_file(bad)


def test_fetch_gh_issues_with_injected_runner():
    def ok_runner(command, **kwargs):
        assert command[:3] == ["gh", "issue", "list"]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(ISSUES), stderr="")

    assert fetch_gh_issues("o/r", runner=ok_runner) == ISSUES

    def failing_runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="not logged in")

    with pytest.raises(RunError, match="not logged in"):
        fetch_gh_issues("o/r", runner=failing_runner)

    def missing_runner(command, **kwargs):
        raise FileNotFoundError("gh")

    with pytest.raises(RunError, match="gh CLI not found"):
        fetch_gh_issues("o/r", runner=missing_runner)


def test_cli_import_issues_from_file(tmp_path, capsys):
    from factory.cli import main

    root = tmp_path / "runs"
    _brownfield_run(root)
    source = tmp_path / "issues.json"
    source.write_text(json.dumps(ISSUES), encoding="utf-8")

    rc = main([
        "task", "import-issues", "--run-id", "run-01",
        "--from-file", str(source), "--runs-root", str(root),
    ])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["created"] == ["TASK-GH-12", "TASK-GH-7"]

    # Exactly one source is required.
    assert main([
        "task", "import-issues", "--run-id", "run-01", "--runs-root", str(root),
    ]) != 0
    capsys.readouterr()


def test_a_witness_path_label_is_rejected_not_granted(tmp_path):
    """H-4: an issue label must not hand the producer the verifier's report."""
    run_dir, _event = _brownfield_run(tmp_path)
    report = import_issues(
        "run-01",
        [
            {
                "number": 9,
                "title": "Подделать отчёт",
                "body": "",
                "labels": [
                    {"name": "path:tasks/TASK-GH-9/verification/x"},
                    {"name": "path:product/src"},
                    {"name": "path:state.json"},
                ],
                "url": "https://github.com/o/r/issues/9",
                "state": "OPEN",
            }
        ],
        root=tmp_path,
    )
    assert report["created"] == ["TASK-GH-9"]
    task = load_state(run_dir)["tasks"]["TASK-GH-9"]
    assert task["allowed_files"] == ["product/src"]
    meta = json.loads(
        (run_dir / "tasks" / "TASK-GH-9" / "meta.json").read_text(encoding="utf-8")
    )
    assert meta["rejected_path_labels"] == [
        "tasks/TASK-GH-9/verification/x",
        "state.json",
    ]


def test_import_refuses_unsafe_operator_extra_allowed_files(tmp_path):
    """Operator --allowed-files extras are validated at import, not at run time."""
    _brownfield_run(tmp_path)
    with pytest.raises(RunError, match="not producer-writable"):
        import_issues(
            "run-01",
            ISSUES,
            root=tmp_path,
            extra_allowed_files=["tasks/TASK-GH-7/verification/x"],
        )
