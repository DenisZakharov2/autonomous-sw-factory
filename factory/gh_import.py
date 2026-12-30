"""Brownfield importer: GitHub issues -> s4_build tasks (task 2.5).

An issue becomes exactly one task, `TASK-GH-<issue number>` — the mapping is
deterministic, so re-importing is idempotent: existing pending tasks get
their owner/reqs/allowed-files refreshed (the same rule `_import_plan_state`
applies to plan imports), task directories keep a fresh `meta.json` snapshot
of the issue, and a producer-started `deliverable.md` is never overwritten.

Import is brownfield-only and goes through the engine (`_import_plan_state`
under `run_lock`, `TASK_ADD` journal events) — never by editing state or the
journal by hand. Sources: a local JSON export (`gh issue list --json ...`)
or the `gh` CLI itself, fetched only when explicitly requested.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .artifacts import extract_req_ids, unsafe_producer_path
from .config import load_pipeline
from .engine.common import VERIFIER
from .engine.core import _import_plan_state, _invalidate_review_gate
from .errors import JournalError, RunError
from .journal import _reject_json_constant, run_lock
from .paths import run_dir as safe_run_dir
from .paths import safe_write_text, validate_task_id
from .pipeline import effective_roles
from .state import find_stage, load_state, save_state

DEFAULT_OWNER = "12-fullstack-developer"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def task_id_for_issue(number: Any) -> str:
    if isinstance(number, bool) or not isinstance(number, (int, str)):
        raise ValueError(f"issue number must be a positive integer, got {number!r}")
    try:
        value = int(str(number).strip())
    except ValueError:
        raise ValueError(f"issue number must be a positive integer, got {number!r}") from None
    if value < 1:
        raise ValueError(f"issue number must be a positive integer, got {number!r}")
    task_id = f"TASK-GH-{value}"
    try:
        validate_task_id(task_id)
    except RunError:
        raise ValueError(f"issue number must be a positive integer, got {number!r}") from None
    return task_id


def _label_names(raw: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw, list):
        return names
    for item in raw:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict) and str(item.get("name") or "").strip():
            names.append(str(item["name"]).strip())
    return names


def _label_values(labels: list[str], prefix: str) -> list[str]:
    return [label[len(prefix) :].strip() for label in labels if label.startswith(prefix)]


def normalize_issue(
    raw: Any, default_owner: str, extra_allowed_files: list[str] | None = None
) -> dict[str, Any]:
    """One raw gh-issue dict -> engine task dict + meta snapshot.

    Raises ValueError with a human-readable reason for malformed entries;
    the caller turns those into per-issue skips instead of aborting the batch.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"issue entry must be an object, got {type(raw).__name__}")
    task_id = task_id_for_issue(raw.get("number"))
    title = str(raw.get("title") or "").strip()
    if not title:
        raise ValueError(f"issue {raw.get('number')!r} has no title")
    body = str(raw.get("body") or "")
    labels = _label_names(raw.get("labels"))
    owners = _label_values(labels, "role:")
    owner = owners[0] if owners else default_owner
    # A `path:` label is issue-author input, not operator input: a label
    # naming a witness or control-plane path must not become a writable
    # grant.  The task is still created with the safe labels, and the
    # rejected ones stay visible in meta instead of vanishing silently.
    allowed: list[str] = []
    rejected_path_labels: list[str] = []
    for entry in _label_values(labels, "path:"):
        if unsafe_producer_path(entry) is not None:
            rejected_path_labels.append(entry)
        elif entry not in allowed:
            allowed.append(entry)
    for extra in extra_allowed_files or []:
        entry = str(extra)
        reason = unsafe_producer_path(entry)
        if reason is not None:
            raise ValueError(
                f"extra allowed file {entry!r} is not producer-writable: {reason}"
            )
        if entry not in allowed:
            allowed.append(entry)
    task = {
        "task_id": task_id,
        "stage": "s4_build",
        "owner": owner,
        "reqs": sorted(extract_req_ids(f"{title}\n{body}")),
        "deps": [],
        "allowed_files": allowed,
        "status": "pending",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    meta = {
        "task_id": task_id,
        "issue_number": int(str(raw["number"]).strip()),
        "title": title,
        "body": body,
        "url": str(raw.get("url") or raw.get("html_url") or ""),
        "state": str(raw.get("state") or ""),
        "labels": labels,
        "rejected_path_labels": rejected_path_labels,
    }
    return {"task": task, "meta": meta}


def _deliverable_skeleton(task: dict[str, Any], meta: dict[str, Any]) -> str:
    reqs = ", ".join(task["reqs"]) if task["reqs"] else "—"
    source = meta["url"] or f"issue #{meta['issue_number']}"
    return (
        f"# {task['task_id']} — {meta['title']}\n\n"
        f"Источник: {source}\n\n"
        "## 1. Что сделано\n\n- не выполнено\n\n"
        f"## 2. REQ\n\n{reqs}\n\n"
        "## 3. Проверка\n\n- команда: \n- exit_code: —\n\n"
        "## 4. Diff\n\n- ещё нет\n"
    )


def import_issues(  # noqa: C901
    run_id: str,
    issues: Any,
    *,
    root: str | Path | None = None,
    default_owner: str = DEFAULT_OWNER,
    extra_allowed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Import normalized issues as pending s4_build tasks; idempotent."""
    if not isinstance(issues, list):
        raise RunError("issues must be a list (gh --json array or {\"issues\": [...]})")
    for entry in extra_allowed_files or []:
        reason = unsafe_producer_path(str(entry))
        if reason is not None:
            raise RunError(
                f"extra allowed file {entry!r} is not producer-writable: {reason}"
            )
    run_dir = safe_run_dir(run_id, root)
    with run_lock(run_dir):
        state = load_state(run_dir)
        if state["mode"] != "brownfield":
            raise RunError(
                f"issue import requires a brownfield run, got mode {state['mode']!r}"
            )
        if state.get("restore_drill_passed") is not True:
            raise RunError(
                "issue import requires the restore drill to have passed "
                "(restore_drill_passed is false)"
            )
        statuses = state.get("stage_status") or {}
        blocked = sorted(
            stage for stage, value in statuses.items() if value in {"blocked", "escalated"}
        )
        if blocked:
            raise RunError(
                "issue import refused while stage(s) are blocked or escalated: "
                + ", ".join(blocked)
            )
        if statuses.get("s4_build") == "accepted":
            raise RunError("issue import refused: s4_build is already accepted")
        pipeline = load_pipeline()
        mode_roles = [
            role
            for role in effective_roles(pipeline, "brownfield", find_stage(pipeline, "s4_build"))
            if role != VERIFIER
        ]

        parsed: list[dict[str, Any]] = []
        metas: dict[str, dict[str, Any]] = {}
        skipped: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in issues:
            number = raw.get("number") if isinstance(raw, dict) else None
            try:
                normalized = normalize_issue(raw, default_owner, extra_allowed_files)
            except ValueError as exc:
                skipped.append({"number": number, "reason": str(exc)})
                continue
            task = normalized["task"]
            if task["task_id"] in seen:
                skipped.append({"number": number, "reason": "duplicate issue in input"})
                continue
            seen.add(task["task_id"])
            if task["owner"] not in mode_roles:
                skipped.append(
                    {
                        "number": number,
                        "reason": f"owner {task['owner']!r} is not a brownfield s4_build role",
                    }
                )
                continue
            if not task["allowed_files"]:
                # A task with no writable path can only write its deliverable:
                # the plan graph rejects it, so skip the issue with a reason
                # instead of aborting the whole batch (ENG-09).
                skipped.append(
                    {
                        "number": number,
                        "reason": "no allowed_files: add a path:<dir> label or --allowed-file",
                    }
                )
                continue
            parsed.append(task)
            metas[task["task_id"]] = normalized["meta"]

        new_tasks = {str(task["task_id"]): task for task in parsed}
        old_tasks = {task_id: state["tasks"].get(task_id) for task_id in new_tasks}
        changed_pending = {
            task_id
            for task_id, task in new_tasks.items()
            if old_tasks[task_id] is not None
            and old_tasks[task_id].get("status") == "pending"
            and any(
                old_tasks[task_id].get(field) != task[field]
                for field in ("owner", "reqs", "allowed_files", "deps")
            )
        }
        # Refuse symlinks before the journal is touched: a failure while writing
        # meta/deliverable afterwards must not leave blackbox.jsonl ahead of state.
        from .runtime.base import RuntimeFailure
        from .runtime.staging import reject_symlink_chain

        for task_id in metas:
            task_dir = run_dir / "tasks" / task_id
            for candidate in (task_dir, task_dir / "meta.json", task_dir / "deliverable.md"):
                try:
                    reject_symlink_chain(run_dir, candidate)
                except RuntimeFailure as exc:
                    raise JournalError(str(exc)) from exc
        created = _import_plan_state(run_dir, state, parsed) if parsed else []
        created_ids = {str(task["task_id"]) for task in created}
        if created or changed_pending:
            # New or changed work invalidates a partial review cycle; save the
            # state anchor before any task file write.
            _invalidate_review_gate(state, pipeline, "s4_build")
            save_state(run_dir, state)

        updated_ids: set[str] = set()
        for task_id, meta in metas.items():
            task_dir = run_dir / "tasks" / task_id
            task_dir.mkdir(parents=True, exist_ok=True)
            meta_text = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            meta_path = task_dir / "meta.json"
            deliverable = task_dir / "deliverable.md"
            old = old_tasks[task_id]
            if old is None:
                safe_write_text(meta_path, meta_text)
                if not deliverable.is_symlink() and not deliverable.exists():
                    task = new_tasks[task_id]
                    safe_write_text(deliverable, _deliverable_skeleton(task, meta))
                continue
            if old.get("status") != "pending":
                continue
            meta_changed = True
            if not meta_path.is_symlink() and meta_path.is_file():
                try:
                    meta_changed = meta_path.read_text(encoding="utf-8") != meta_text
                except (OSError, UnicodeDecodeError):
                    meta_changed = True
            if meta_changed or task_id in changed_pending:
                safe_write_text(meta_path, meta_text)
                updated_ids.add(task_id)
            if not deliverable.is_symlink() and not deliverable.exists():
                # Skeleton only: filling it in is the producer's work, and a
                # re-import must never clobber a started deliverable.
                task = new_tasks[task_id]
                safe_write_text(deliverable, _deliverable_skeleton(task, meta))

        return {
            "created": sorted(created_ids),
            "updated": sorted(updated_ids),
            "skipped": skipped,
            "tasks": sorted(metas),
        }


def load_issues_file(path: str | Path) -> list[Any]:
    """Read a gh --json export: a bare list or an object with an `issues` list."""
    source = Path(path)
    if source.is_symlink():
        raise RunError(f"issues file must not be a symlink: {source}")
    try:
        data = json.loads(
            source.read_text(encoding="utf-8"), parse_constant=_reject_json_constant
        )
    except FileNotFoundError:
        raise RunError(f"issues file not found: {source}") from None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RunError(f"cannot read issues file {source}: {exc}") from None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        issues = data.get("issues")
        if isinstance(issues, list):
            return issues
    raise RunError(f"{source}: expected a JSON list of issues or an object with an 'issues' list")


def fetch_gh_issues(
    repo: str,
    *,
    limit: int = 200,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[Any]:
    """Fetch open issues via the gh CLI (explicit opt-in; network on request)."""
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise RunError(f"repo must look like owner/name, got {repo!r}")
    if any(part in {".", ".."} for part in repo.split("/")):
        raise RunError(f"repo must look like owner/name, got {repo!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise RunError(f"limit must be a positive integer, got {limit!r}")
    command = [
        "gh", "issue", "list", "--repo", repo, "--state", "open",
        "--limit", str(limit), "--json", "number,title,body,labels,url,state",
    ]
    run = runner or subprocess.run
    try:
        completed = run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        raise RunError("gh CLI not found: install gh or import from a JSON file with --from-file") from None
    except subprocess.TimeoutExpired:
        raise RunError(f"gh issue list timed out for {repo!r}") from None
    except UnicodeDecodeError:
        raise RunError(f"gh output is not valid UTF-8 for {repo!r}") from None
    except OSError as exc:
        raise RunError(f"gh issue list failed to start: {exc}") from None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-500:]
        raise RunError(f"gh issue list failed for {repo!r}: {detail}")
    try:
        data = json.loads(completed.stdout or "[]", parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise RunError(f"gh returned invalid JSON for {repo!r}: {exc}") from None
    if not isinstance(data, list):
        raise RunError(f"gh returned a non-list payload for {repo!r}")
    return data
