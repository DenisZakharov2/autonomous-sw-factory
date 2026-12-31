"""Operator-defined gate policies, evaluated before a gate can close.

A gate's `verify` checks the shape of artifacts and the journal.  An operator
may also want a policy of its own: "gate_s7 may close only if the acceptance
report has a Verdict section" or "gate_s5 may close only if the product suite
passes".  Those rules live in `factory/policies.yaml`, outside the run, where
the executor sandbox cannot write to them.

Two kinds of policy are supported:

* `required_sections` — an artifact must contain the named Markdown headings.
  This reuses `artifacts.check_sections`, the same check the registry applies.
* `command` — an argv is re-run in the verification sandbox (`host_verify`),
  with the same `budget.yaml verify_commands` allowlist that gates report
  replay.  A required command that cannot be replayed fails closed.

There is no policies.yaml in the shipped package, so the default behaviour is
unchanged: no policy is active until an operator writes one.  A malformed file
is never silently ignored — it is a doctor error and a gate failure.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .artifacts import check_sections
from .config import (
    PACKAGE_ROOT,
    SCHEMA_DIR,
    _read_yaml,
    load_artifacts,
    load_json,
    load_pipeline,
    load_run_artifacts,
    project_root,
    validate_instance,
)
from .errors import ConfigError

POLICIES_FILE_ENV = "FACTORY_POLICIES_FILE"
DEFAULT_POLICIES_FILE = PACKAGE_ROOT / "policies.yaml"


@dataclass
class PolicyResult:
    """Blocking failures, advisory warnings and journal evidence for one gate."""

    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def policies_path(path: str | Path | None = None) -> Path:
    """Where the operator's policies live; an explicit path wins over the env."""
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get(POLICIES_FILE_ENV)
    if env and env.strip():
        return Path(env.strip()).expanduser()
    return DEFAULT_POLICIES_FILE


def load_policies(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate policies.yaml; an absent file means no policies."""
    explicit = path is not None
    env_set = bool(os.environ.get(POLICIES_FILE_ENV, "").strip())
    target = policies_path(path)
    if target.is_symlink():
        raise ConfigError(f"policies file must not be a symlink: {target}")
    if not target.exists():
        if explicit or env_set:
            raise ConfigError(f"policies file not found: {target}")
        return {"schema_version": "1.0", "policies": {}}
    if not target.is_file():
        raise ConfigError(f"policies file is not a regular file: {target}")
    # Reject NUL bytes in the raw file before YAML parsing
    raw = target.read_bytes()
    if b"\x00" in raw:
        raise ConfigError(f"policies file contains NUL byte: {target}")
    data = _read_yaml(target)
    schema = load_json(SCHEMA_DIR / "policies.schema.json")
    validate_instance(data, schema, str(target))
    return data


def policies_config_errors(path: str | Path | None = None) -> list[str]:  # noqa: C901
    """Doctor-facing validation: a malformed policy file is an error."""
    try:
        data = load_policies(path)
    except ConfigError as exc:
        return [str(exc)]
    policies = data.get("policies") or {}
    if not policies:
        return []
    from .host_verify import _forbidden_execution_flag, is_allowlisted

    errors: list[str] = []
    gate_ids = {stage["gate"]["id"] for stage in load_pipeline()["stages"]}
    artifacts = load_artifacts().get("artifacts") or {}
    for gate_id, entries in policies.items():
        if gate_id not in gate_ids:
            errors.append(f"policy gate {gate_id!r} does not exist in pipeline.yaml")
        for policy in entries or []:
            pid = str(policy.get("id"))
            if policy.get("type") == "command":
                argv = [str(token) for token in policy.get("argv") or []]
                # Reject NUL bytes in argv
                for token in argv:
                    if "\x00" in token:
                        errors.append(f"{pid}: argv token contains NUL byte: {token!r}")
                if not is_allowlisted(argv):
                    errors.append(
                        f"{pid}: argv {argv!r} is not allowed by budget.yaml verify_commands"
                    )
                forbidden = _forbidden_execution_flag(argv)
                if forbidden:
                    errors.append(f"{pid}: argv uses a forbidden no-op flag {forbidden!r}")
                if "cwd_relative" in policy and _safe_relative(str(policy["cwd_relative"])) is None:
                    errors.append(f"{pid}: cwd_relative must stay inside the run")
                # Reject NaN/Inf timeout_s
                timeout_raw = policy.get("timeout_s")
                if timeout_raw is not None:
                    try:
                        timeout_val = float(timeout_raw)
                    except (TypeError, ValueError):
                        errors.append(f"{pid}: timeout_s is not a number: {timeout_raw!r}")
                    else:
                        import math
                        if not math.isfinite(timeout_val):
                            errors.append(f"{pid}: timeout_s must be finite, got {timeout_raw!r}")
            else:
                artifact_id = str(policy.get("artifact") or "")
                if (
                    not artifact_id
                    or "/" in artifact_id
                    or "\\" in artifact_id
                    or ".." in artifact_id
                    or artifact_id not in artifacts
                ):
                    errors.append(f"{pid}: artifact {artifact_id!r} is not in the artifact registry")
                else:
                    spec = artifacts.get(artifact_id) or {}
                    if "{" in str(spec.get("path", "")):
                        errors.append(
                            f"{pid}: artifact {artifact_id!r} uses a templated path; "
                            "policies require a static artifact path"
                        )
                    elif spec.get("directory"):
                        errors.append(
                            f"{pid}: artifact {artifact_id!r} is a directory; "
                            "required_sections apply to file artifacts only"
                        )
    return errors


def _safe_relative(raw: str) -> str | None:
    """A cwd_relative must stay inside the run and never escape it."""
    if "\x00" in raw:
        return None
    if Path(raw).is_absolute():
        return None
    # Reject Windows drive-relative paths (e.g. C:\foo or C:/foo)
    if len(raw) >= 2 and raw[1] == ":":
        return None
    # Reject backslash paths
    if "\\" in raw:
        return None
    parts = Path(raw).parts
    if ".." in parts:
        return None
    return str(Path(*parts)) if parts else "."


def _eval_command(run_dir: Path, policy: dict[str, Any]) -> list[str]:
    # Imported lazily: host_verify pulls in factory.runtime, which imports the
    # engine back.  At call time the engine is fully loaded; at module import
    # time it is not (gates imports policies).
    from .host_verify import _forbidden_execution_flag, is_allowlisted, run_command, sandbox_status

    pid = str(policy["id"])
    argv = [str(token) for token in policy["argv"]]
    if not is_allowlisted(argv):
        return [
            f"{pid}: argv {argv!r} is not allowed by budget.yaml verify_commands"
        ]
    forbidden = _forbidden_execution_flag(argv)
    if forbidden:
        return [f"{pid}: argv uses a forbidden no-op flag {forbidden!r}"]
    usable, detail = sandbox_status()
    if not usable:
        # A required command policy must not turn into "no policy ran" on a
        # machine whose sandbox cannot run — installed is not usable, and
        # the probe says why.  Optional callers downgrade this to a warning,
        # but the check is still reported.
        return [f"{pid}: sandbox unavailable: {detail}"]
    from .runtime.base import RuntimeFailure
    from .runtime.staging import reject_symlink_chain

    cwd_relative = _safe_relative(str(policy.get("cwd_relative", ".")))
    if cwd_relative is None:
        return [f"{pid}: cwd_relative must be a relative path inside the run"]
    run_root = run_dir.resolve()
    cwd_path = run_root / cwd_relative
    try:
        reject_symlink_chain(run_root, cwd_path)
    except RuntimeFailure as exc:
        return [f"{pid}: cwd_relative contains a symlink: {exc}"]
    if not cwd_path.resolve().is_relative_to(run_root):
        return [f"{pid}: cwd_relative escapes the run"]
    if not cwd_path.is_dir():
        return [f"{pid}: cwd_relative is not a directory: {cwd_relative}"]
    timeout = float(policy.get("timeout_s", 60))
    expected = int(policy.get("expected_exit", 0))
    exit_code, output, problem = run_command(argv, run_root, timeout, cwd_path)
    if problem is not None:
        return [f"{pid}: command {argv!r} could not run: {problem}"]
    if exit_code != expected:
        tail = " | ".join(output.splitlines()[-3:])[:400]
        return [
            f"{pid}: command {argv!r} exited {exit_code}, expected {expected}"
            + (f"; output: {tail}" if tail else "")
        ]
    return []


def _eval_sections(
    run_dir: Path, policy: dict[str, Any], registry: dict[str, Any] | None
) -> list[str]:
    from .runtime.base import RuntimeFailure
    from .runtime.staging import reject_symlink_chain

    pid = str(policy["id"])
    artifact_id = str(policy["artifact"])
    entries = (registry or load_run_artifacts(run_dir)).get("artifacts", {})
    if artifact_id not in entries:
        return [f"{pid}: artifact {artifact_id!r} is not in the artifact registry"]
    spec = entries.get(artifact_id) or {}
    raw = str(spec.get("path") or f"artifacts/{artifact_id}")
    # Reject absolute paths and NUL bytes in artifact path
    if "\x00" in raw:
        return [f"{pid}: artifact {artifact_id!r} path contains NUL byte"]
    if Path(raw).is_absolute():
        return [f"{pid}: artifact {artifact_id!r} path must not be absolute: {raw}"]
    if "{" in raw:
        return [
            f"{pid}: artifact {artifact_id!r} uses a templated path {raw!r}; "
            "policies require a static artifact path"
        ]
    base = project_root().resolve() if spec.get("root") else run_dir.resolve()
    raw_target = base / raw
    try:
        reject_symlink_chain(base, raw_target)
    except RuntimeFailure as exc:
        return [f"{pid}: artifact path contains a symlink: {exc}"]
    target = raw_target.resolve()
    if not target.is_relative_to(base):
        return [f"{pid}: artifact path escapes the run: {raw}"]
    if not target.is_file():
        return [f"{pid}: artifact is missing: {raw}"]
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [f"{pid}: cannot read {raw}: invalid UTF-8: {exc}"]
    except OSError as exc:
        return [f"{pid}: cannot read {raw}: {exc}"]
    missing = check_sections(text, [str(section) for section in policy["sections"]])
    if missing:
        return [f"{pid}: {raw} is missing sections {missing}"]
    return []


def evaluate_policies(
    run_dir: Path,
    gate_id: str,
    *,
    path: str | Path | None = None,
    registry: dict[str, Any] | None = None,
) -> PolicyResult:
    """Evaluate every policy declared for `gate_id` in the operator's file."""
    data = load_policies(path)
    policies = data.get("policies", {}).get(gate_id, []) or []
    result = PolicyResult()
    for policy in policies:
        pid = str(policy["id"])
        required = bool(policy.get("required", True))
        if policy["type"] == "command":
            failures = _eval_command(run_dir, policy)
            detail = " ".join(str(token) for token in policy["argv"])
        else:
            failures = _eval_sections(run_dir, policy, registry)
            detail = str(policy["artifact"])
        if failures:
            # Command policies are security-critical: never downgrade to warnings.
            if policy["type"] == "command":
                result.failures.extend(failures)
            else:
                (result.failures if required else result.warnings).extend(failures)
            status = "FAIL" if policy["type"] == "command" else ("FAIL" if required else "WARN")
        else:
            status = "PASS"
        result.evidence.append(f"policy {pid} ({policy['type']}, {detail}): {status}")
    return result
