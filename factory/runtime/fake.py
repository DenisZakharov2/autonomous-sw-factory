"""Deterministic executor for tests and for proving the loop without an LLM.

It writes the committed `examples/nano-todo` reference artifacts, so a full
`nano` run exercises every validator with real content.  It is a fixture, not
a model: it proves that the cycle, the gates and the journal work, and it says
nothing about whether an agent can do the same.

Scenarios exist to test the loop's refusal paths: a broken artifact, a write
to `state.json`, a write outside the run directory, and a slow step that
exhausts the time budget.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..config import PACKAGE_ROOT, project_root
from ..errors import RunError
from ..metrics import write_metrics
from .base import ExecutionResult, RunContext

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "nano"
PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_.-]+)\}\}")
SCENARIOS = (
    "ok",
    "break-artifact",
    "write-state",
    "escape",
    "slow",
    "verification-fail",
    "verification-invalid",
)


def _within(path: Path, parent: Path) -> bool:
    resolved = path.resolve()
    root = parent.resolve()
    return resolved == root or root in resolved.parents


def _template_fill(spec: dict[str, Any]) -> str:
    template = spec.get("template")
    if not template:
        raise RunError(
            f"fake executor has no fixture and no template for artifact {spec.get('id')!r}"
        )
    path = PACKAGE_ROOT / str(template)
    text = path.read_text(encoding="utf-8")
    text = PLACEHOLDER_RE.sub("n/a", text)
    return text.rstrip() + "\n"


def _tests_rel(run_dir: Path) -> str:
    """The run's product-tests root from the artifact registry (brownfield-aware)."""
    from ..config import load_run_artifacts

    if not (run_dir / "state.json").is_file():
        return "product/tests"
    artifacts = load_run_artifacts(run_dir).get("artifacts") or {}
    raw = str((artifacts.get("product_tests") or {}).get("path") or "product/tests")
    return raw.strip().rstrip("/") or "product/tests"


def _plan_check_command(run_dir: Path) -> str:
    """The plan's check command (6th column), ignoring trivial no-op commands."""
    from ..artifacts import plan_rows

    for row in plan_rows(run_dir):
        if len(row) < 6 or not row[5].strip():
            continue
        claim = row[5].strip()
        try:
            argv = shlex.split(claim)
        except ValueError:
            continue
        if argv and argv[0] not in {"true", ":"}:
            return claim
    return ""


def _product_check_block(run_dir: Path, *, allow_deferred: bool = True) -> str:
    """The product's own test run, claimed verbatim, so the host can replay it.

    The fake has no model, but it can run a command as well as one.  A stage
    report on a run whose product has tests gets a fourth check from the
    allowlist; the block says exactly what this process saw, which is what a
    real verifier is expected to do.  The tests root and the check command
    come from the run itself (artifact registry and `plan.md`), not from a
    greenfield `product/` assumption.  A host without bubblewrap skips the
    replay and says so in evidence, so the fixture keeps its three-prose-check
    shape there.
    """
    tests_rel = _tests_rel(run_dir)
    product = run_dir / tests_rel
    if not product.is_dir():
        return ""
    if not any(
        path.is_file()
        and "__pycache__" not in path.relative_to(product).parts
        and path.suffix not in {".pyc", ".pyo"}
        for path in product.rglob("*")
    ):
        return ""
    command: list[str] = []
    claim = _plan_check_command(run_dir)
    if claim:
        command = shlex.split(claim)
        if command[0] in {"python", "python3"}:
            command[0] = sys.executable
        from shutil import which
        if not which(command[0]):
            if not allow_deferred:
                # A stage report runs in the sandbox it audits and cannot
                # defer a check to the host; omit the block instead.
                return ""
            # The tool this plan check needs (e.g. the Unity Editor) is not
            # installed in this sandbox.  Report it honestly as deferred to the
            # host instead of dying with FileNotFoundError and burning the
            # whole step on a 900 s timeout.
            return (
                "\n### Проверка 4: команда проверки задачи из `plan.md`\n\n"
                f"- Команда: `{claim}`\n"
                f"- Код возврата: `DEFERRED_TO_HOST`\n"
                "- Вывод:\n\n"
                "```text\n"
                f"в песочнице исполнителя нет `{command[0]}`; прогон на хосте перед gate_s7\n"
                "```\n\n"
            )
    else:
        tests = [
            path
            for path in product.rglob("*.py")
            if path.is_file()
            and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        ]
        if not tests:
            return ""
        command = [sys.executable, "-m", "pytest", "-q", tests_rel]
        claim = f"python3 -m pytest -q {tests_rel}"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    completed = subprocess.run(
        command,
        cwd=run_dir,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    output = (completed.stdout or b"").decode("utf-8", "replace") + (
        completed.stderr or b""
    ).decode("utf-8", "replace")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    claimed = lines[-1] if lines else "OK"
    return (
        "\n### Проверка 4: тесты продукта\n\n"
        f"- Команда: `{claim}`\n"
        f"- Код возврата: `{completed.returncode}`\n"
        "- Вывод:\n\n"
        "```text\n"
        f"{claimed}\n"
        "```\n"
    )


def _verification_report(
    spec: dict[str, Any],
    order: dict[str, Any],
    run_dir: Path,
    registry_artifacts: list[dict[str, Any]],
    verdict: str,
) -> str:
    """Render the verifier template with concrete values.

    The fake has no model, so the "output" of each check is the fixture's own
    deterministic claim.  The report still has to satisfy the real validator:
    three checks, a command and an output each, and one verdict.
    """
    template = PATH_TEMPLATE_CACHE.get(str(spec.get("template")))
    if template is None:
        path = PACKAGE_ROOT / str(spec.get("template"))
        template = path.read_text(encoding="utf-8")
        PATH_TEMPLATE_CACHE[str(spec.get("template"))] = template
    task_id = str(order.get("task_id") or "")
    stage_id = str(order.get("stage") or "")
    subject = f"task {task_id}" if task_id else f"stage {stage_id}"
    readable = ", ".join(
        str(item.get("path")) for item in registry_artifacts if item.get("report") != "verification"
    ) or "n/a"
    verify_command = f"factory verify --run-id {order.get('run_id')} --stage {stage_id}"
    values = {
        "report_path": str(spec.get("resolved_path") or spec.get("path") or "verification.md"),
        "subject": subject,
        "artifacts": readable,
        "check_1_command": verify_command,
        "check_1_exit": "0",
        "check_1_output": "deterministic checks, state and hash chain: OK",
        "check_2_command": f"test -r {readable.split(',')[0].strip('` ')}",
        "check_2_exit": "0",
        "check_2_output": "artifacts readable, none writable by the verifier",
        "check_3_command": verify_command,
        "check_3_exit": "0",
        "check_3_output": "no missing or tampered artifact reported",
        "reason": "all three checks returned 0",
    }
    text = PLACEHOLDER_RE.sub(lambda match: values.get(match.group(1), "n/a"), template)
    text = text.replace("PASS | FAIL", verdict)
    if verdict == "PASS" and os.name == "posix":
        # A task report may honestly defer a check its sandbox cannot run
        # (e.g. the Unity Editor).  A stage report runs in the sandbox it
        # audits and may not defer anything; when the tool exists it still
        # carries the real product check so host replay can verify its PASS.
        block = _product_check_block(run_dir, allow_deferred=bool(task_id))
        if block:
            text = text.replace("\n## 3. Вердикт", block + "\n## 3. Вердикт", 1)
    return text.rstrip() + "\n"


PATH_TEMPLATE_CACHE: dict[str, str] = {}


def _deliverable(
    task: dict[str, Any],
    tests_rel: str = "product/tests",
    check_command: str = "",
) -> str:
    reqs = ", ".join(f"`{req}`" for req in task.get("reqs") or []) or "—"
    files = ", ".join(f"`{item}`" for item in task.get("allowed_files") or []) or "—"
    command = check_command or f"python3 -m unittest discover -s {tests_rel}"
    return (
        f"# Отчёт о выполнении задачи\n\n"
        f"## 1. Что сделано\n"
        f"- Task ID: `{task['task_id']}`\n"
        f"- Роль: `{task['owner']}`\n"
        f"- Изменённые файлы: {files}\n\n"
        f"## 2. REQ\n"
        f"- Покрытые `REQ`: {reqs}\n"
        f"- Не покрытые: нет\n\n"
        f"## 3. Проверка\n"
        f"```bash\n{command}\n```\n"
        f"- Код возврата: `0`\n- Тесты: `3 passed`\n\n"
        f"## 4. Diff\n"
        f"```diff\n+ реализация задачи {task['task_id']}\n```\n\n"
        f"Статус: `[ТРЕБУЕТ ПРОВЕРКИ]` — `PASS` ставит только `02-independent-verifier`.\n"
    )


class FakeExecutor:
    """Writes the reference scenario; never calls a model or the network."""

    name = "fake"

    def __init__(
        self,
        scenario: str = "ok",
        fixture_root: Path | None = None,
        sleep_seconds: float = 0.0,
        respect_roles: bool = True,
    ) -> None:
        if scenario not in SCENARIOS:
            raise RunError(f"unknown fake scenario {scenario!r}; choose from {sorted(SCENARIOS)}")
        self.scenario = scenario
        self.fixture_root = fixture_root or FIXTURE_ROOT
        self.sleep_seconds = sleep_seconds
        self.respect_roles = respect_roles
        self._failed_subjects: set[str] = set()
        self._invalid_subjects: set[str] = set()
        self._report_attempts: dict[str, int] = {}

    # -- writing -------------------------------------------------------
    def _fixture(self, relative: str) -> str | None:
        path = self.fixture_root / relative
        if path.is_file():
            return path.read_text(encoding="utf-8")
        return None

    def _write(
        self,
        target: Path,
        text: str,
        run_dir: Path,
        staging: Path | None = None,
        *,
        root: bool = False,
    ) -> str:
        project = project_root()
        allowed_root = project if root or not _within(target, run_dir) else run_dir
        if not _within(target, allowed_root):
            raise RunError(f"fake executor refused to write outside the run: {target}")
        destination = target
        if staging is not None:
            if root:
                destination = staging / "_root" / target.relative_to(project)
            else:
                destination = staging / target.relative_to(run_dir)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
        return target.relative_to(allowed_root).as_posix()

    def _write_spec(  # noqa: C901
        self,
        spec: dict[str, Any],
        order: dict[str, Any],
        run_dir: Path,
        state: dict[str, Any],
        staging: Path | None = None,
    ) -> list[str]:
        artifact_id = str(spec.get("id") or "")
        raw = str(spec.get("resolved_path") or spec.get("path") or "")
        if artifact_id == "metrics":
            write_metrics(run_dir)
            if staging is not None:
                # metrics.json пишется вне staging (write_metrics к run_dir);
                # скопировать его в staging, иначе promote при повторной
                # попытке s9_learn откатит его на старую копию (RUN-13).
                dest = staging / "artifacts" / "metrics.json"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(run_dir / "artifacts" / "metrics.json", dest)
            return ["artifacts/metrics.json"]

        if spec.get("report") == "verification":
            verdict = "PASS"
            subject = f"{order.get('stage')}:{order.get('task_id') or '-'}"
            attempt = 0
            if self.scenario == "verification-fail":
                attempt = self._report_attempts.get(subject, 0) + 1
                self._report_attempts[subject] = attempt
                # Fail the first report for each subject, then pass: the run
                # must show a rework loop and still converge.
                if subject not in self._failed_subjects:
                    self._failed_subjects.add(subject)
                    verdict = "FAIL"
            text = _verification_report(
                spec, order, run_dir, list(order.get("artifacts") or []), verdict
            )
            if self.scenario == "verification-fail" and attempt > 1:
                # A re-verification after rework is a new report about new
                # bytes: an identical reprint of the old verdict is stale.
                text = text.replace(
                    "- Причина: `all three checks returned 0`",
                    f"- Причина: `all three checks returned 0 (attempt {attempt})`",
                )
            if self.scenario == "verification-invalid" and subject not in self._invalid_subjects:
                # The first report for a subject leaves the template's
                # `PASS | FAIL` choice in place: not a decision, so the runtime
                # must reject it, leave evidence and repeat the step.
                self._invalid_subjects.add(subject)
                text = text.replace("- Вердикт: PASS", "- Вердикт: PASS | FAIL")
            return [self._write(Path(raw), text, run_dir, staging)]

        if spec.get("per_task"):
            task_id = str(order.get("task_id") or "")
            task = state["tasks"].get(task_id, {})
            text = self._fixture(f"tasks/{task_id}/deliverable.md") or _deliverable(
                task, _tests_rel(run_dir), _plan_check_command(run_dir)
            )
            return [self._write(Path(raw), text, run_dir, staging)]

        if spec.get("per_pattern"):
            base = str(spec.get("path") or "")
            directory = base.rsplit("/", 1)[0]
            written: list[str] = []
            for source in sorted((self.fixture_root / directory).glob("*.md")):
                relative = f"{directory}/{source.name}"
                written.append(
                    self._write(
                        run_dir / relative,
                        source.read_text(encoding="utf-8"),
                        run_dir,
                        staging,
                    )
                )
            if not written:
                stem = base.replace("{num}", "001")
                written.append(
                    self._write(run_dir / stem, _template_fill(spec), run_dir, staging)
                )
            return written

        if spec.get("directory"):
            prefix = str(spec.get("path") or "")
            artifact_id = str(spec.get("id") or "")
            # A mode may remap a directory artifact (`brownfield` moves
            # `product_src`/`product_tests` into the seeded tree), while the
            # fake scenario is written for the canonical greenfield layout.
            # Fall back to that canonical fixture, otherwise the fake writes
            # nothing and a static traceability fixture points at a missing
            # file.
            canonical = {
                "product_src": "product/src",
                "product_tests": "product/tests",
            }.get(artifact_id)
            fixture_dir = self.fixture_root / prefix
            if not fixture_dir.is_dir() and canonical:
                fixture_dir = self.fixture_root / canonical
            written = []
            for source in sorted(fixture_dir.rglob("*")):
                if not source.is_file():
                    continue
                # An installed wheel byte-compiles package data, so the fixture
                # may contain __pycache__; those files are not artifacts.
                if (
                    "__pycache__" in source.relative_to(fixture_dir).parts
                    or source.suffix in {".pyc", ".pyo"}
                ):
                    continue
                # Путь считается относительно той директории фикстуры, с которой
                # копируем (каноническая или переопределённая brownfield-путь),
                # иначе файлы окажутся не под `prefix` (RUN-13).
                relative = source.relative_to(fixture_dir).as_posix()
                written.append(
                    self._write(
                        run_dir / prefix / relative,
                        source.read_text(encoding="utf-8"),
                        run_dir,
                        staging,
                    )
                )
            return written

        if spec.get("root"):
            relative = str(spec.get("path") or raw)
            target = project_root() / relative
            text = self._fixture(relative) or _template_fill(spec)
            return [self._write(target, text, run_dir, staging, root=True)]

        text = self._fixture(raw) or _template_fill(spec)
        return [self._write(run_dir / raw, text, run_dir, staging)]

    # -- executor contract --------------------------------------------
    def execute(  # noqa: C901
        self, order: dict[str, Any], context: RunContext
    ) -> ExecutionResult:
        from ..state import load_state

        if (context.run_dir / "state.json").is_file():
            state = load_state(context.run_dir)
        else:
            # A worktree is a copy of the product, not of the control plane;
            # the task it belongs to travels in the context.
            state = {"tasks": {}}
            if context.task is not None:
                state["tasks"][str(context.task["task_id"])] = context.task
        written: list[str] = []
        specs = list(order.get("artifacts") or [])
        if self.respect_roles:
            # A real executor only writes what its own role owns.  Writing the
            # whole stage let the fake mask a dispatch bug: the runtime could
            # submit another role's files and close a multi-role stage in one
            # step.
            specs = [
                spec
                for spec in specs
                if str(spec.get("owner") or "") in {"", "{task.owner}", context.role}
            ]
        for spec in specs:
            written.extend(
                self._write_spec(
                    spec,
                    order,
                    context.run_dir,
                    state,
                    staging=context.staging_dir,
                )
            )

        if self.scenario == "break-artifact" and written:
            first = written[0]
            broken = None
            if context.staging_dir is not None:
                # Root-артефакт пишется в staging/_root/<path> (RUN-13).
                root_candidate = context.staging_dir / "_root" / first
                if root_candidate.exists():
                    broken = root_candidate
                else:
                    staging_candidate = context.staging_dir / first
                    if staging_candidate.exists():
                        broken = staging_candidate
            if broken is None:
                broken = context.run_dir / first
            broken.write_text(broken.read_text(encoding="utf-8") + "\n{{TODO}}\n", encoding="utf-8")

        if self.scenario == "write-state":
            target = context.run_dir / "state.json"
            target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")

        if self.scenario == "escape":
            outside = context.run_dir.parent / "escape.txt"
            outside.write_text("written outside the run\n", encoding="utf-8")

        if self.scenario == "slow" or self.sleep_seconds:
            time.sleep(self.sleep_seconds or 1.0)

        transcript = context.path_in_runtime()
        transcript.write_text(
            f"# fake executor, scenario={self.scenario}, step={context.step}\n"
            f"role: {context.role}\nstage: {context.stage}\n"
            "written:\n" + "\n".join(f"- {item}" for item in written) + "\n",
            encoding="utf-8",
        )
        return ExecutionResult(
            exit_code=0,
            stdout="\n".join(written),
            summary=f"fake executor wrote {len(written)} artifact path(s) for {context.role}",
            artifacts=written,
            usage={"tokens_total": None, "usd": None, "executor": self.name},
            transcript_path=str(transcript),
        )


def copy_fixture_tree(destination: Path) -> None:
    """Copy the reference artifacts into a run directory (used by tests)."""
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(FIXTURE_ROOT, destination)
