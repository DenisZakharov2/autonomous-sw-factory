"""Host-side replay of the independent verifier's checks.

A verification report is prose: a command, the exit code the verifier says it
saw, and the output it says was printed.  Until this module existed, the engine
believed all three and checked only their shape -- a report could pass a gate
without a single test having run.

The host cannot read the verifier's mind, but it can re-run the commands.  At
gate closure every check whose argv starts with an entry from `verify_commands`
in `budget.yaml` is executed in a fresh bubblewrap:

* the whole filesystem is read-only, so the replay cannot change the product;
* the network namespace is unshared, so a test cannot reach a provider or an
  exfiltration endpoint;
* the operator's secret home paths are masked by the same `home_mask_args`
  the executor sandbox uses, so a reported `cat` sees what a sandboxed `cat`
  would have seen;
* writable space is a tmpfs `/tmp`, with the per-tool cache variables (pytest,
  Go, Cargo, npm, pip) pointed there -- that is what those tools need to build.

The allowlist is an argv prefix list, not a shell.  The command text is split
with `shlex` and passed to `execve` as a list; `;`, `|`, `$()` and quotes are
ordinary characters and never syntax.  Shells and `env` are refused by the
configuration validator: a shell inside the allowlist would undo exactly the
property the allowlist exists for.

What is compared:

* the exit code -- exactly; and a PASS may only replay commands that returned 0;
* the output -- line by line.  Every non-empty line the report claims must
  appear in the real combined stdout/stderr, in order.  The report may omit
  lines (a verifier rarely pastes a whole coverage table) and may use an
  ellipsis line for an omitted region, but it may not invent one.  Timing
  decorations, hex addresses, ISO timestamps and temporary paths are
  normalised on both sides before the comparison: pytest prints a different
  duration on every run.

The replay is fail-closed.  When `verify_require_for_pass` is on (the
default), a PASS that the host cannot re-run is refused, not waved through:
on Linux a missing bubblewrap and an installed-but-unusable one (the
capability probe in `factory.runtime.sandbox` runs the smallest real
sandbox, because a binary on PATH proves nothing in a VM whose
`--unshare-net` fails) both block the PASS, and so does an empty
`verify_commands` on a run with product files.  The one skip that remains
is a platform limitation — a non-Linux machine without bubblewrap cannot
replay at all, so the replay is skipped and said so in evidence instead of
pretending a check happened; `factory doctor` reports the probe result.
Setting `verify_require_for_pass: false` is the operator's explicit opt-out
and restores evidence-only skips.  Running reported commands unsandboxed is
never the fallback.
"""
from __future__ import annotations

import contextlib
import os
import re
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .artifacts import verification_checks
from .config import load_budget
from .runtime.sandbox import (
    sandbox_available,
    sandbox_capability,
    sandbox_command,
    sandbox_env,
)
from .runtime.staging import reject_symlink_chain

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# `Ran 3 tests in 0.003s`, `1 passed in 0.08s`, `finished in 1.2 seconds`:
# only the clock decoration changes between two runs of the same suite.
DURATION_RE = re.compile(
    r"\bin \d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds?|min|mins|minutes?)\b"
)
HEX_ADDRESS_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
ISO_TIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"
)
POSIX_TMP_RE = re.compile(r"/(?:tmp|var/tmp)/pytest-of-[^\s/]+/pytest-\d+/[^\s:]+")
POSIX_MKDTEMP_RE = re.compile(r"/(?:tmp|var/tmp)/tmp[0-9A-Za-z_.-]{8,}")
WINDOWS_TMP_RE = re.compile(r"[A-Za-z]:\\[^\s]*\\Temp\\[^\s:]+")
OMISSION_RE = re.compile(r"^(?:\.{3,}|…+|\[\.\.\.\]|<\.\.\.>)$")
OUTPUT_LIMIT = 4 * 1024 * 1024

CACHE_ROOT = "/tmp/factory-verify-cache"  # noqa: S108


def config() -> dict[str, Any]:
    """The operator's replay policy, already validated by `load_budget`."""
    data = load_budget()
    commands = data.get("verify_commands") or []
    return {
        "commands": [list(entry) for entry in commands],
        "timeout_s": float(data.get("verify_timeout_s", 600)),
        "max_commands": int(data.get("verify_max_commands", 10)),
        "require_for_pass": bool(data.get("verify_require_for_pass", True)),
        "output": str(data.get("verify_output", "strict")),
    }


def sandbox_status() -> tuple[bool, str]:
    """`(usable, detail)` for the replay sandbox (network unshared).

    The capability probe, not the binary's presence: policies and doctor
    must agree with the replay about whether a check can run at all.
    """
    return sandbox_capability(network=False)


def _output_tail(output: str) -> str:
    """The last three non-empty lines of host output, capped — the evidence
    a mismatch error owes the reader (the same tail policies show)."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return " | ".join(lines[-3:])[:400]


def _sandbox_unavailable(result: ReplayResult, cfg: dict[str, Any], detail: str) -> None:
    """Record why the replay cannot run: a refusal, or the one honest skip.

    Fail-closed by default.  The skip survives only where replay is
    impossible in principle — a non-Linux machine without bubblewrap — or
    where the operator opted out with `verify_require_for_pass: false`.
    Everywhere else the PASS is refused: an unreplayed PASS is prose.
    """
    if not cfg["require_for_pass"]:
        result.evidence.append(
            "host replay skipped: the sandbox is unavailable "
            f"({detail}) and verify_require_for_pass is false"
        )
        return
    if sys.platform != "linux" and not sandbox_available():
        result.evidence.append(
            "host replay skipped: bubblewrap (bwrap) is not installed on this machine"
        )
        return
    if sandbox_available():
        result.errors.append(
            "host replay cannot run: bubblewrap is present but unusable "
            f"({detail}); the PASS cannot be trusted"
        )
    else:
        result.errors.append(
            "host replay cannot run: bubblewrap (bwrap) is not installed on "
            "this machine; install bubblewrap or set "
            "verify_require_for_pass=false in budget.yaml; the PASS cannot "
            "be trusted"
        )


def _parse_command(text: str) -> list[str] | None:
    """`shlex` only; no shell is ever involved after this point."""
    try:
        parts = shlex.split(text, posix=True)
    except ValueError:
        return None
    if not parts:
        return None
    if any("\x00" in part for part in parts):
        return None
    return parts


def _matches(argv: list[str], prefix: list[str]) -> bool:
    return len(argv) >= len(prefix) and argv[: len(prefix)] == prefix


# A PASS must rest on a command that actually ran the tests.  Flags that only
# print metadata/collect tests, and flags that replace the runner's config with
# an empty one, exit 0 without exercising the product; they are refused before
# anything is replayed, on every platform.
_NOOP_FLAGS = frozenset(
    {
        "--help", "-h", "--version", "-V", "--collect-only", "--co",
        "--fixtures", "--markers", "--list", "-list", "-help", "--listTests",
        "--setup-plan", "--setup-only", "--fixtures-per-test", "--cache-show",
        "--showConfig", "--no-run",
    }
)
_CONFIG_OVERRIDE_FLAGS = frozenset({"-c", "-o", "--override-ini", "--noconftest"})
_BUNDLED_SHORT_FLAGS = frozenset({"h", "V", "c", "o"})
_BUNDLED_SHORT_VALUE_FLAGS = frozenset({"c", "o", "k", "m", "W", "p", "r", "n"})
_GO_NOOP_FLAGS = frozenset({"-n", "-exec"})
# Only POSIX short-flag runners bundle options (`pytest -qc`).  Go, CTest and
# Maven spell options as single-dash words (`go test -race -count=1`), so
# scanning every token would read `-cover` as `-c` and refuse a real run.
_BUNDLED_SHORT_FLAG_RUNNERS = frozenset({"pytest", "unittest", "rspec"})
# Long (--prefix) forbidden flags for prefix-match on argparse abbreviations.
# e.g. --he matches --help, --co matches --collect-only, --ver matches --version.
_LONG_FORBIDDEN_FLAGS = frozenset(
    f for f in (_NOOP_FLAGS | _CONFIG_OVERRIDE_FLAGS) if f.startswith("--")
)
# Go's flag package accepts --flag identically to -flag; --exec, --c, --n,
# --list, --help all bypass exact-set checks.
_GO_LONG_FORBIDDEN = frozenset({"-exec", "-c", "-n", "-list", "-help"})


def _invokes_short_flag_runner(argv: list[str]) -> bool:
    """Does argv run pytest/unittest/rspec, directly or via `python -m`?

    Also handles `python3 -u -m pytest ...`: interpreter short flags
    (-B, -E, -I, -O, -P, -S, -s, -u, -v, -q) may appear before `-m`.
    """
    _INTERP_SHORT_FLAGS = frozenset({"B", "E", "I", "O", "P", "S", "s", "u", "v", "q"})
    first = Path(argv[0]).name if argv else ""
    if first.startswith("python"):
        # Scan past interpreter short flags to find `-m <module>`.
        idx = 1
        while idx < len(argv) and argv[idx].startswith("-") and not argv[idx].startswith("--"):
            for ch in argv[idx][1:]:
                if ch == "m":
                    # -m takes the next arg as the module name.
                    if idx + 1 < len(argv):
                        first = Path(argv[idx + 1]).name
                        return first in _BUNDLED_SHORT_FLAG_RUNNERS
                    return False
                if ch not in _INTERP_SHORT_FLAGS:
                    break
            idx += 1
        if len(argv) > 2 and argv[1] == "-m":
            first = Path(argv[2]).name
        elif len(argv) > 1:
            first = Path(argv[1]).name
    return first in _BUNDLED_SHORT_FLAG_RUNNERS


def _invokes_go_test(argv: list[str]) -> bool:
    return (
        bool(argv)
        and Path(argv[0]).name == "go"
        and len(argv) > 1
        and argv[1] == "test"
    )


def _forbidden_execution_flag(argv: list[str]) -> str | None:  # noqa: C901
    bundled = _invokes_short_flag_runner(argv)
    go_test = _invokes_go_test(argv)
    for part in argv:
        # `--` separates runner flags from the test-binary flags (cargo test --,
        # npm test --): those still decide whether any test runs, so keep
        # scanning instead of stopping at the separator.
        if part == "--":
            continue
        flag = part.split("=", 1)[0]
        if flag in _NOOP_FLAGS:
            return flag
        if flag in _CONFIG_OVERRIDE_FLAGS:
            return flag
        if go_test:
            # Go's flag package accepts --flag identically to -flag.
            normalized = "-" + flag.lstrip("-") if flag.startswith("-") else flag
            if normalized in _GO_NOOP_FLAGS or normalized in _GO_LONG_FORBIDDEN:
                return flag
        if bundled:
            if flag.startswith("-") and not flag.startswith("--") and len(flag) > 2:
                # Bundled short flags (`pytest -qc`, `-qh`, `-qV`) hide a no-op or
                # config override inside one token.
                for short in flag[1:]:
                    if short in _BUNDLED_SHORT_FLAGS:
                        return f"-{short}"
                    if short in _BUNDLED_SHORT_VALUE_FLAGS:
                        break
            # Argparse long-flag abbreviations: `--he` matches `--help`, etc.
            # Only flags with >= 4 chars after `--` can be ambiguous abbreviations
            # (e.g. `--ver` -> `--version`, `--co` -> `--collect-only`).
            if (
                flag.startswith("--")
                and len(flag) >= 4
                and any(forbidden.startswith(flag) for forbidden in _LONG_FORBIDDEN_FLAGS)
            ):
                return flag
    return None


def _product_has_files(run_dir: Path, registry: dict[str, Any] | None = None) -> bool:
    """Does the run carry a product tree at all?

    A spec/architecture stage has no product files yet; there is nothing to
    test and the mandatory replay does not apply.  The roots come from the
    run's resolved artifact registry (`state.json` `artifact_paths` + mode),
    so brownfield repositories with custom source/test layouts are covered
    just like the greenfield `product/` layout.
    `os.walk` does not follow directory symlinks, so a product link cannot
    point the walk at the operator's home.
    """
    if registry is None:
        from .config import load_run_artifacts

        registry = load_run_artifacts(run_dir)
    roots: list[Path] = []
    artifacts = (registry or {}).get("artifacts") or {}
    for name in ("product_src", "product_tests"):
        spec = artifacts.get(name) or {}
        raw = str(spec.get("path") or "").rstrip("/")
        if raw and "{" not in raw:
            roots.append(run_dir / raw)
    if not roots:
        roots = [run_dir / "product"]
    for root in roots:
        reject_symlink_chain(run_dir, root)
        if not root.is_dir():
            continue
        for _root, _dirs, files in os.walk(root, followlinks=False):
            if files:
                return True
    return False


def _normalise(text: str) -> list[str]:
    text = ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw in text.split("\n"):
        line = " ".join(raw.split())
        if not line:
            continue
        line = DURATION_RE.sub("in <time>", line)
        line = HEX_ADDRESS_RE.sub("<addr>", line)
        line = ISO_TIME_RE.sub("<timestamp>", line)
        line = POSIX_TMP_RE.sub("<tmp>", line)
        line = POSIX_MKDTEMP_RE.sub("<tmp>", line)
        line = WINDOWS_TMP_RE.sub("<tmp>", line)
        lines.append(line)
    return lines


def _output_mismatch(claimed: str, actual: str) -> str | None:
    """The first claimed line the command never printed, if any."""
    actual_lines = _normalise(actual)
    position = 0
    matched = 0
    for line in _normalise(claimed):
        if OMISSION_RE.match(line):
            continue
        found = position
        while found < len(actual_lines) and actual_lines[found] != line:
            found += 1
        if found == len(actual_lines):
            return (
                "the report claims the command printed "
                f"{line!r}, but the host's run did not produce that line"
            )
        matched += 1
        position = found + 1
    if actual_lines and matched == 0:
        return (
            "the report's output is only an omission marker; it claims no line "
            "the host's run printed"
        )
    return None


@dataclass
class ReplayResult:
    """The outcome of re-running one report, ready for `VerificationError`."""

    errors: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    executed: int = 0
    skipped: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def _execution_env() -> dict[str, str]:
    env = sandbox_env()
    cache = CACHE_ROOT
    # The report says `python3 -m pytest`; the interpreter that answers must be
    # the one the factory itself runs under, or the replay tests a different
    # installation and disagrees with a truthful verifier.
    interpreter_dir = str(Path(sys.executable).parent)
    env["PATH"] = interpreter_dir + os.pathsep + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": f"{cache}/pycache",
            "PYTEST_ADDOPTS": (env.get("PYTEST_ADDOPTS", "") + " -p no:cacheprovider").strip(),
            "XDG_CACHE_HOME": f"{cache}/xdg",
            "GOCACHE": f"{cache}/go-build",
            "GOTMPDIR": "/tmp",  # noqa: S108
            "GOPROXY": "off",
            "CARGO_TARGET_DIR": f"{cache}/cargo-target",
            "CARGO_NET_OFFLINE": "true",
            "npm_config_cache": f"{cache}/npm",
            "npm_config_offline": "true",
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
    )
    return env


def _sandboxed(argv: list[str], run_dir: Path, cwd: Path | None = None) -> list[str]:
    """The bwrap argv, with the interpreter visible again if `/tmp` hides it.

    The sandbox mounts a fresh tmpfs on `/tmp`, so a factory installed into a
    virtualenv under `/tmp` would lose both its `python3` and its site-packages
    at `execve` time.  The reported command runs on the host but the replay
    must see the same interpreter: rebind the prefix read-only after the
    tmpfs, as a later mount.
    """
    command = sandbox_command(argv, run_dir, enabled=True, network=False, cwd=cwd)
    tmpfs_root = Path("/tmp")  # noqa: S108
    prefix = Path(sys.prefix).resolve()
    executable = Path(sys.executable).resolve()
    candidates = [prefix]
    if executable != prefix and prefix not in executable.parents:
        candidates.append(executable)
    hidden = [
        path
        for path in candidates
        if path == tmpfs_root or tmpfs_root in path.parents
    ]
    if not hidden:
        return command
    separator = len(command) - len(argv) - 1
    assert command[separator] == "--", "sandbox argv separator is not where the command starts"
    for path in sorted(hidden, key=lambda item: len(item.parts)):
        command[separator:separator] = ["--ro-bind", str(path), str(path)]
        # Keep the parent bind before its child: a later mount shadows the
        # earlier one, so child-before-parent would hide the child.
        separator += 3
    return command


def _run(  # noqa: C901
    argv: list[str],
    run_dir: Path,
    timeout: float,
    cwd: Path | None = None,
) -> tuple[int | None, str, str | None]:
    """`(exit code, combined output, problem)` for one argv inside bwrap."""
    usable, detail = sandbox_capability(network=False)
    if not usable:
        # The sandbox's own failure is infrastructure, never the reported
        # command's exit code: blaming the verifier for bwrap's
        # `loopback: Failed RTM_NEWADDR` is how a truthful report gets
        # refused for the machine's limits.
        return None, "", f"sandbox unavailable: {detail}"
    work = cwd.resolve() if cwd is not None else run_dir
    if cwd is not None and not work.is_dir():
        return None, "", f"working directory is not a directory: {cwd}"
    sandboxed = _sandboxed(argv, run_dir, cwd=cwd)
    try:
        proc = subprocess.Popen(
            sandboxed,
            cwd=work,
            env=_execution_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        return None, "", f"cannot be started: {exc}"
    except subprocess.SubprocessError as exc:
        return None, "", f"failed: {exc}"
    chunks: list[bytes] = []
    drained = {"total": 0, "truncated": False}

    def drain() -> None:
        assert proc.stdout is not None
        while True:
            try:
                chunk = proc.stdout.read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            if drained["total"] >= OUTPUT_LIMIT:
                drained["truncated"] = True
                continue
            take = chunk[: OUTPUT_LIMIT - drained["total"]]
            chunks.append(take)
            drained["total"] += len(take)
            if len(take) < len(chunk):
                drained["truncated"] = True

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=5)
    reader.join(timeout=5)
    with contextlib.suppress(OSError):
        if proc.stdout is not None:
            proc.stdout.close()
    output = b"".join(chunks).decode("utf-8", "replace")
    if drained["truncated"]:
        output += "\n[host replay: output truncated]\n"
    if timed_out:
        return None, output, f"did not finish within {timeout:g}s"
    if proc.returncode != 0:
        # Fallback for a sandbox that passed the probe and still failed to
        # build: bwrap names itself on the first line, and that line is
        # infrastructure, not the command's verdict.
        first = next((line.strip() for line in output.splitlines() if line.strip()), "")
        if first.startswith("bwrap:"):
            return None, output, f"sandbox unavailable: {first[:400]}"
        if proc.returncode == 127:
            return (
                127,
                output,
                "command exited 127 inside bwrap (not found or symlink target "
                "is unmounted inside the sandbox, e.g. /run/media/...; this "
                "does NOT prove the tool is missing from the host)",
            )
    return proc.returncode, output, None


def is_allowlisted(argv: list[str], commands: list[list[str]] | None = None) -> bool:
    """Does argv start with an operator allowlist prefix?

    Gate policies use the same fence as report replay: an operator config file
    never turns into an arbitrary command runner just because it is trusted.
    """
    prefixes = config()["commands"] if commands is None else commands
    return any(_matches(argv, prefix) for prefix in prefixes)


def run_command(
    argv: list[str],
    run_dir: Path,
    timeout: float | None = None,
    cwd: Path | None = None,
) -> tuple[int | None, str, str | None]:
    """Run one argv in the verification sandbox (see `_run`).

    `run_dir` is the whole mounted tree; `cwd` is the working directory inside
    it.  Keeping them separate lets a policy run in a product subdirectory
    without hiding the rest of the run from the sandbox.
    """
    return _run(
        argv,
        run_dir,
        float(timeout) if timeout is not None else config()["timeout_s"],
        cwd=cwd,
    )


def _replay_cwd(run_dir: Path) -> Path:
    """Where the report's checks were run, as far as the host can tell.

    A greenfield run keeps its product inside the run directory.  A brownfield
    run edits a project that lives in its own tree: the verifier stands at the
    repository root when it runs `python3 scripts/validate_gamedata.py` or the
    project's tests, and a replay from `runs/<run_id>` (two levels below) would
    turn that honest command into "No such file or directory".
    """
    from .errors import FactoryError

    try:
        from .state import load_state

        state = load_state(run_dir)
    except (FactoryError, OSError):
        return run_dir
    if str(state.get("mode") or "") != "brownfield":
        return run_dir
    from .config import project_root

    root = project_root().resolve()
    return root if root.is_dir() else run_dir


def replay_report(  # noqa: C901
    report_path: Path,
    run_dir: Path,
    *,
    require_executable: bool = True,
    registry: dict[str, Any] | None = None,
) -> ReplayResult:
    """Re-run the report's allowlisted checks; return errors that block PASS.

    `require_executable` is true at a stage gate, where a PASS must rest on at
    least one command the host can re-run if the run has a product.  A task
    report is accepted inside `s4_build`, where the suite is still being
    assembled and a later task's test may legitimately fail; there the replay
    binds the claims a report makes but does not demand that it make one.  The
    stage gate is the chokepoint that demands evidence for the whole product.

    The caller is a PASS path: a PASS is refused for any replay failure.  A
    report that says FAIL is not replayed, because a failure is not evidence
    for the work and running the adversarial commands again on a rejection
    path spends the budget for nothing.
    """
    result = ReplayResult()
    cfg = config()

    checks = verification_checks(report_path)

    planned: list[tuple[Any, list[str]]] = []
    seen: set[tuple[str, ...]] = set()
    for check in checks:
        if not check.command:
            result.skipped += 1
            continue
        argv = _parse_command(check.command)
        if argv is None or not any(_matches(argv, prefix) for prefix in cfg["commands"]):
            result.skipped += 1
            continue
        forbidden = _forbidden_execution_flag(argv)
        if forbidden is not None:
            result.errors.append(
                f"verification check {check.number} ({' '.join(argv)}): "
                f"forbidden flag {forbidden!r} cannot be evidence for PASS "
                "(no-op and config-override flags skip the real run)"
            )
            continue
        key = tuple(argv)
        if key in seen:
            # SEC-1A-08: do not skip duplicates during planning — every check
            # is validated against the cached _run result.  Only the unique
            # command count counts toward max_commands.
            seen.add(key)  # already there; keep idempotent
            planned.append((check, argv))
            continue
        seen.add(key)
        planned.append((check, argv))

    if result.errors:
        return result
    if not planned:
        if require_executable and cfg["require_for_pass"] and _product_has_files(run_dir, registry):
            if not cfg["commands"]:
                # An empty allowlist is not a skip: the operator requires a
                # replayed PASS and configured nothing to replay with.
                result.errors.append(
                    "the verification report has no replayable check: "
                    "budget.yaml verify_commands is empty, so the host cannot "
                    "re-run any check; a PASS on a run with product files "
                    "cannot be trusted (configure verify_commands or set "
                    "verify_require_for_pass=false)"
                )
            else:
                usable, detail = sandbox_status()
                if usable:
                    result.errors.append(
                        "the verification report has no replayable check: a PASS on a run with "
                        "product files must carry at least one '- Команда:' whose argv starts with "
                        "an entry from budget.yaml verify_commands"
                    )
                else:
                    _sandbox_unavailable(result, cfg, detail)
        elif not cfg["commands"]:
            result.evidence.append(
                "host replay: verify_commands is empty in budget.yaml; "
                "the report's commands were not re-run"
            )
        return result

    # SEC-1A-08: count max_commands by unique commands, not total checks.
    unique_commands = {tuple(argv) for _, argv in planned}
    if len(unique_commands) > cfg["max_commands"]:
        result.errors.append(
            f"the verification report asks the host to replay {len(unique_commands)} unique commands; "
            f"budget.yaml verify_max_commands is {cfg['max_commands']}"
        )
        return result

    usable, detail = sandbox_status()
    if not usable:
        _sandbox_unavailable(result, cfg, detail)
        return result

    # SEC-1A-08: run _run once per unique argv, validate every check against
    # the cached result.
    cwd = _replay_cwd(run_dir)
    ran: dict[tuple[str, ...], tuple[int | None, str, str | None]] = {}
    for check, argv in planned:
        key = tuple(argv)
        command = " ".join(argv)
        if key not in ran:
            exit_code, output, problem = _run(argv, run_dir, cfg["timeout_s"], cwd)
            ran[key] = (exit_code, output, problem)
            result.executed += 1
        else:
            result.evidence.append(
                f"host replay: check {check.number} repeats cached command; "
                f"reusing result from first run"
            )
        exit_code, output, problem = ran[key]
        if problem is not None:
            result.errors.append(
                f"verification check {check.number} ({command}): the host's replay {problem}"
            )
            continue
        assert exit_code is not None
        if check.exit_code is None:
            # The check was deferred to the host (its tool is absent in the
            # sandbox — e.g. the Unity Editor).  The host runs it before the
            # release gate; it never counts as replay evidence here.
            result.evidence.append(
                f"verification check {check.number} ({command}): deferred to host, "
                "not replayed here"
            )
            continue
        if exit_code != check.exit_code:
            tail = _output_tail(output)
            result.errors.append(
                f"verification check {check.number} ({command}): the host ran it and got exit "
                f"{exit_code}, the report claims exit {check.exit_code}"
                + (f"; host output: {tail}" if tail else "")
            )
            continue
        if check.exit_code != 0:
            result.errors.append(
                f"verification check {check.number} ({command}): a PASS report replays a command "
                f"that exited {exit_code}; a failing check cannot be the evidence for PASS"
            )
            continue
        if cfg["output"] == "strict":
            if not check.output:
                result.errors.append(
                    f"verification check {check.number} ({command}): report has no command output to compare"
                )
                continue
            mismatch = _output_mismatch(check.output, output)
            if mismatch is not None:
                result.errors.append(
                    f"verification check {check.number} ({command}): {mismatch}"
                )
                continue
        result.evidence.append(
            f"host replay {result.executed}: {command} -> exit {exit_code}, report exit "
            f"{check.exit_code}, output {'matched' if cfg['output'] == 'strict' else 'ignored'}"
        )
    return result
