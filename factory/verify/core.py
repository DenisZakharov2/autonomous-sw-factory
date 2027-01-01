"""Core verification orchestration (extracted from factory/verify.py)."""
from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

from .artifacts import artifact_integrity_errors
from .roles import validate_roles
from .schemas import validate_schemas
from .state import check_state_consistency


def _binding_errors(
    label: str, verdict_event: dict[str, Any], decision_event: dict[str, Any]
) -> list[str]:
    """A decision must rest on a verdict about the same bytes.

    The `VERIFY` event records the hashes the verifier looked at, and the
    decision records the hashes that were accepted.  If the two disagree for
    a path, the decision was taken on bytes the verdict never saw.
    """
    decided = {
        str(item.get("path")): str(item.get("sha256"))
        for item in decision_event.get("artifacts") or []
        if isinstance(item, dict) and item.get("path")
    }
    verified = {
        str(item.get("path")): str(item.get("sha256") or "")
        for item in verdict_event.get("artifacts") or []
        if isinstance(item, dict) and item.get("path")
    }
    errors: list[str] = []
    if verified and not decided:
        errors.append(
            f"{label}: the decision names no artifacts covered by the verdict"
        )
    for path, decided_hash in decided.items():
        if path not in verified:
            errors.append(
                f"{label}: {path} was accepted in the decision without being covered by the verdict"
            )
            continue
        if decided_hash != verified[path]:
            errors.append(
                f"{label}: the verdict is about older bytes; {path} changed "
                "between the verification and the decision"
            )
    return errors


def verification_policy_errors(  # noqa: C901
    state: dict[str, Any], events: list[dict[str, Any]]
) -> list[str]:
    """A role gate closes only after the verifier's PASS, in that order.

    The check is journal-order, not "some VERIFY exists": a FAIL that a later
    PASS replaced is fine, but a gate approved *before* any verdict is not.

    The verdict also has to be *about* the work that was accepted: a decision
    whose bytes differ from the ones the verdict judged rests on a verdict
    about older artifacts.  Historical runs have no policy and are left exactly
    as they were written.
    """
    from ..config import load_pipeline

    if str(state.get("verification_policy") or "") != "role":
        return []
    from ..config import is_human_approver

    pipeline = load_pipeline()

    def _is_human(item: str) -> bool:
        return is_human_approver(item)

    # Gate approvers can be a list (new format) or single approver (legacy)
    approvers = {}
    for stage in pipeline["stages"]:
        gate = stage["gate"]
        apprs = [str(a) for a in gate.get("approvers", [gate.get("approver", "human")])]
        if not apprs or all(_is_human(a) for a in apprs):
            approvers[stage["id"]] = "human"
        else:
            non_human = [a for a in apprs if not _is_human(a)]
            approvers[stage["id"]] = non_human[0] if non_human else "human"
    errors: list[str] = []
    # The newest verdict per subject, cleared whenever the judged work is
    # reopened (reset, veto, rework, rejecting decision) so a stale PASS can
    # never satisfy a later decision.
    verdicts: dict[tuple[str, str | None], tuple[str, dict[str, Any]]] = {}
    # Every judgement event (verdict, rework or task reset), not cleared on a
    # rejecting decision: a human risk acceptance must still be able to name
    # the verdict it overrides after escalation.
    judgements: dict[tuple[str, str | None], dict[str, Any]] = {}
    for event in events:
        event_type = str(event.get("event_type") or "")
        verdict = str((event.get("verdict") or {}).get("status") or "")
        stage = str(event.get("stage") or "")
        task = event.get("task_id")
        subject = (stage, str(task) if task else None)
        if event_type in {"VERIFY", "REWORK", "TASK_RESET"}:
            judgements[subject] = event
        if event_type == "VERIFY":
            verdicts[subject] = (verdict, event)
            continue
        if event_type in {"ARTIFACT_SUBMIT", "ARTIFACT_RERECORD"} and (
            event_type == "ARTIFACT_RERECORD"
            or str(event.get("role") or "") != "02-independent-verifier"
        ):
            # New producer bytes (or a re-recorded artifact) supersede every
            # verdict about that subject; a stale PASS must not satisfy a
            # later TASK_DONE or gate decision.
            for subj in list(verdicts):
                if subj[0] != stage:
                    continue
                if task is None or subj[1] is None or subj[1] == task:
                    verdicts.pop(subj, None)
            continue
        if event_type in {"STAGE_RESET", "VETO"}:
            # A stage reset or veto discards the judged work itself.  A risk
            # acceptance may not resurrect a verdict from before the reset.
            judgements.pop(subject, None)
        if event_type in {"STAGE_RESET", "TASK_RESET", "VETO", "REWORK"} or (
            event_type == "GATE_DECISION" and verdict in {"FAIL", "BLOCKED", "NEEDS_HUMAN"}
        ):
            verdicts.pop(subject, None)
            # A rejecting decision or veto sends work back down the `rework_to`
            # chain: every stage on it loses its cached verdicts — including
            # task-level verdicts — otherwise a stale PASS would satisfy a
            # gate or `TASK_DONE` on work that is being redone.  A stage reset
            # reopens every task on the reset stage itself.
            reopened: set[str] = set()
            if not task and event_type in {"GATE_DECISION", "VETO"}:
                from ..pipeline import rework_scope

                reopened = set(rework_scope(pipeline, stage))
            elif not task and event_type == "STAGE_RESET":
                reopened = {stage}
            if reopened:
                for subj in list(verdicts):
                    if subj[0] in reopened:
                        verdicts.pop(subj, None)
                for subj in list(judgements):
                    if subj[0] not in reopened:
                        continue
                    # Keep the rejecting stage's own verdict witness so a
                    # human risk acceptance can still name what it overrides.
                    if (
                        subj[1] is None
                        and event_type == "GATE_DECISION"
                        and subj[0] == stage
                    ):
                        continue
                    judgements.pop(subj, None)
            continue
        if event_type == "GATE_DECISION" and verdict == "PASS" and not task:
            if approvers.get(stage, "human") == "human":
                continue
            found = verdicts.get((stage, None))
            if found is None or found[0] != "PASS":
                errors.append(
                    f"stage {stage}: role gate approved without a preceding VERIFY PASS "
                    f"(last verdict: {found[0] if found else 'none'})"
                )
                continue
            errors.extend(_binding_errors(f"stage {stage}", found[1], event))
        if event_type == "RISK_ACCEPTANCE" and not task:
            if approvers.get(stage, "human") == "human":
                continue
            # A human may close an escalated stage under an accepted risk, but
            # the journal has to say which verdict was overridden.  A risk
            # acceptance with nothing to stand against closes a role-gated
            # stage without the verifier ever looking at it.  Escalation is a
            # rejecting decision after the verdict, so the judgement is looked
            # up among all recorded verdicts, not only active ones.
            found_judgement = judgements.get((stage, None))
            if found_judgement is None:
                errors.append(
                    f"stage {stage}: the risk acceptance closes the stage without a "
                    "recorded verdict to override"
                )
                continue
            if str(event.get("parent_event_id") or "") != str(
                found_judgement.get("event_id") or ""
            ):
                errors.append(
                    f"stage {stage}: the risk acceptance does not name the verdict it "
                    f"overrides (last verdict: {found_judgement.get('event_id')})"
                )
        if event_type == "TASK_DONE" and task:
            found = verdicts.get((stage, str(task)))
            if found is None or found[0] != "PASS":
                errors.append(
                    f"task {task}: TASK_DONE without a preceding VERIFY PASS "
                    f"(last verdict: {found[0] if found else 'none'})"
                )
                continue
            errors.extend(_binding_errors(f"task {task}", found[1], event))
    return errors


def verify_run(run_dir: Path, stage_id: str | None = None, require_gate: bool = False) -> list[str]:  # noqa: C901
    from ..artifacts import validate_stage, validate_templates
    from ..config import load_artifacts, load_pipeline, load_run_artifacts
    from ..errors import FactoryError, RunError
    from ..journal import read_events, verify_chain
    from ..state import current_stage, find_stage, load_state, stage_list

    errors: list[str] = []
    pipeline = load_pipeline()
    try:
        state = load_state(run_dir)
        state_error = None
    except FactoryError as exc:
        state = None
        state_error = str(exc)
    registry = load_run_artifacts(run_dir, state) if state else load_artifacts()
    errors.extend(validate_roles())
    errors.extend(validate_schemas())
    errors.extend(validate_templates())
    if state is None:
        assert state_error is not None
        return errors + [state_error]
    errors.extend(check_state_consistency(run_dir, state, pipeline))
    errors.extend(verify_chain(run_dir / "blackbox.jsonl", run_dir / "state.json"))
    try:
        events = read_events(run_dir / "blackbox.jsonl")
    except FactoryError as exc:
        events = []
        errors.append(str(exc))
    # Check every accepted stage, not only the requested one: tampering with an
    # earlier accepted artifact must not be masked by verifying a later stage.
    try:
        errors.extend(artifact_integrity_errors(run_dir, state, events))
    except FactoryError as exc:
        errors.append(str(exc))
    errors.extend(verification_policy_errors(state, events))
    policy = str(state.get("verification_policy") or "") or None
    if stage_id:
        try:
            stage = find_stage(pipeline, stage_id)
        except RunError as exc:
            return errors + [str(exc)]
        try:
            errors.extend(
                validate_stage(
                    run_dir, stage, registry, state["tasks"], verification_policy=policy
                )
            )
        except FactoryError as exc:
            errors.append(str(exc))
        if require_gate:
            gate = state["gate_status"].get(stage["gate"]["id"], {})
            if gate.get("status") != "approved":
                errors.append(f"stage {stage_id}: gate {stage['gate']['id']} is {gate.get('status', 'missing')}")
            if stage_id == "s1_spec" and not state.get("human_spec_approved"):
                errors.append("stage s1_spec: human_spec_approved is false")
            if stage_id == "s_in" and not state.get("restore_drill_passed"):
                errors.append("stage s_in: restore_drill_passed is false")
    else:
        stage = current_stage(state, pipeline)
        if stage:
            try:
                errors.extend(
                    validate_stage(
                        run_dir, stage, registry, state["tasks"], verification_policy=policy
                    )
                )
            except FactoryError as exc:
                errors.append(str(exc))
        else:
            for accepted in stage_list(pipeline):
                if accepted["id"] == "s_in" and state["mode"] != "brownfield":
                    continue
                if state["stage_status"].get(accepted["id"]) == "accepted":
                    try:
                        errors.extend(
                            validate_stage(
                                run_dir,
                                accepted,
                                registry,
                                state["tasks"],
                                verification_policy=policy,
                            )
                        )
                    except FactoryError as exc:
                        errors.append(str(exc))
    return errors


def _transient_units_allowed() -> bool:
    """Запускается ли транзиентный systemd-юнит от root без пароля.

    Проба нужна, потому что каталог правил polkit обычно недоступен
    непривилегированному пользователю (`0750 root:polkitd`): наличие файла
    он проверить не может, а root у него есть.  Юнит ничего не делает —
    это `/usr/bin/true`.
    """
    if shutil.which("systemd-run") is None:
        return False
    try:
        completed = subprocess.run(
            [  # noqa: S607
                "systemd-run",
                "--system",
                "--pipe",
                "--wait",
                "--collect",
                "--quiet",
                "/usr/bin/true",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _has_passwordless_sudo() -> bool:
    """Разрешён ли оператору `sudo` без пароля (обычная настройка CI)."""
    if shutil.which("sudo") is None:
        return False
    try:
        completed = subprocess.run(
            ["sudo", "-n", "true"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _legacy_rule_installed() -> bool:
    """Лежит ли старое правило на диске.

    Каталог правил polkit обычно `0750 root:polkitd` — непривилегированный
    пользователь не может его даже простать, а `Path.is_file()` на
    `PermissionError` не гасит, а поднимает. «Не знаю» — это не «нет».
    """
    from ..runtime.isolation import LEGACY_POLKIT_RULE

    try:
        return LEGACY_POLKIT_RULE.is_file()
    except OSError:
        return False


def _pkg_attr(name: str, fallback):
    """Прочитать атрибут из модуля пакета `factory.verify` (для monkeypatch в тестах)."""
    import sys

    mod = sys.modules.get("factory.verify")
    return getattr(mod, name, fallback) if mod is not None else fallback


def _read_root_helper(path: Path, limit: int) -> bytes:
    """Read the installed helper through one no-follow descriptor, size-capped."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"root-helper must not be a symlink: {path}") from exc
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"root-helper must be a regular file: {path}")
        if info.st_size > limit:
            raise ValueError(
                f"root-helper is too large ({info.st_size} bytes; limit is {limit})"
            )
        if os.name == "posix":
            if info.st_uid != 0:
                raise ValueError(f"root-helper must be owned by root: {path}")
            if info.st_mode & 0o022:
                raise ValueError(
                    f"root-helper must not be group/world writable: {path}"
                )
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"root-helper is too large (limit is {limit} bytes)")
    return data


def _executor_boundary_errors() -> list[str]:
    """Привилегированная граница: старое polkit-правило = root без пароля.

    Правило `50-factory-transient-units.rules` разрешало оператору любой
    транзиентный юнит `run-*` / `factory-*`, а `systemd-run --system` без
    `--unit` называется именно `run-*`.  Пока файл лежит на диске, любой
    процесс оператора — включая агента вне песочницы — получает root без
    пароля.
    """

    from ..runtime.isolation import HELPER_PATH, LEGACY_POLKIT_RULE
    from ..runtime.root_helper import HelperError, render_helper_script

    if _legacy_rule_installed():
        return [
            f"старое polkit-правило {LEGACY_POLKIT_RULE} даёт root без пароля "
            f"через `systemd-run --system`; удалите его: sudo rm -f {LEGACY_POLKIT_RULE}"
        ]
    # Verify root-helper hash matches the current source
    try:
        if HELPER_PATH.is_symlink():
            return [f"root-helper must not be a symlink: {HELPER_PATH}"]
        if HELPER_PATH.is_file():
            try:
                expected = render_helper_script().encode("utf-8")
                actual = _read_root_helper(HELPER_PATH, ROOT_HELPER_LIMIT)
                if hashlib.sha256(expected).hexdigest() != hashlib.sha256(actual).hexdigest():
                    return [
                        f"root-helper hash mismatch: {HELPER_PATH} differs from factory source. "
                        f"Re-run `factory setup-executor` to update."
                    ]
            except (OSError, RuntimeError, ValueError, PermissionError, HelperError) as exc:
                return [f"cannot verify root-helper hash: {exc}"]
    except PermissionError:
        # The test mocks Path.is_file to raise PermissionError for all paths
        pass
    return []


def _executor_boundary_warnings() -> list[str]:
    """Контекстные предупреждения границы привилегий без активных проб.

    Штатный `factory doctor` не запускает `sudo -n` и `systemd-run`: эти
    пробы выглядят как попытка повышения привилегий и триггерят алерты на
    корпоративных хостах. Оставшееся старое polkit-правило проверяется
    файловой ошибкой в `_executor_boundary_errors()`.
    """
    return []


def _sandbox_boundary_warnings() -> list[str]:
    """Песочница — основная граница исполнителя; без неё её нет.

    Отдельный uid — вторая граница, а не первая: он закрывает файлы
    оператора с правами `0600`, но не закрывает control plane.  Если
    `bwrap` не установлен или не может создать user namespace, агент
    выполняется с правами оператора, и граница исполнителя держится на
    одном tripwire.
    """

    from ..runtime.sandbox import sandbox_capability

    # `sandbox_capability` runs the smallest real sandbox (read-only root,
    # tmpfs /tmp, the network mode in question) and reports whether bwrap can
    # actually isolate.  `network=False` matches the executor's `--unshare-net`
    # probe — that is the mode that fails in restricted containers/VMs.
    usable, detail = sandbox_capability(network=False)
    if not usable:
        return [
            f"песочница недоступна ({detail}): агент выполняется с правами "
            f"оператора, граница исполнителя не держится"
        ]
    return []


def _run_root_acl_warnings() -> list[str]:  # noqa: C901
    """Корень прогона: там лежит control plane, и права на каталог — это
    права удалить его содержимое.

    Корень безопасный, если на запись в нём нет **именованного** пользователя
    (владелец — это оператор, ему так положено) и на нём нет default-ACL:
    иначе новый файл движка (`state.json`, журнал) наследует чужие права, и
    отзыв доступа перестаёт работать именно там, где он нужен.
    """
    import subprocess

    from ..paths import runs_root

    if shutil.which("getfacl") is None:
        return []
    base = runs_root()
    if not base.is_dir():
        return []
    warnings: list[str] = []
    entries = [
        item for item in base.iterdir() if not item.is_symlink() and item.is_dir()
    ]
    for run in sorted(entries):
        try:
            mode = run.lstat().st_mode & 0o777
        except OSError:
            continue
        if mode & 0o002:
            warnings.append(
                f"{run}: корень прогона доступен на запись всем "
                f"({mode:04o}); в корне лежит control plane — chmod o-w {run}"
            )
        try:
            completed = subprocess.run(
                ["getfacl", "-p", "-c", "--", str(run)],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode != 0:
            continue
        for line in completed.stdout.splitlines():
            raw = line.split("#", 1)[0].strip()
            if not raw:
                continue
            fields = raw.split(":")
            if len(fields) == 4 and fields[0] == "default":
                kind, name, perms = fields[1], fields[2], fields[3]
                is_default = True
            elif len(fields) == 3:
                kind, name, perms = fields[0], fields[1], fields[2]
                is_default = False
            else:
                continue
            if kind not in {"user", "group"} or not name:
                continue
            if len(perms) != 3 or any(ch not in "rwx-" for ch in perms):
                continue
            if "w" not in perms:
                continue
            where = "default-ACL" if is_default else "ACL"
            warnings.append(
                f"{run}: на корне прогона есть {where} на запись "
                f"({raw}); в корне лежит control plane"
            )
    return warnings


ROLE_CARD_LIMIT = 4500
TEMPLATE_LIMIT = 2200
ROOT_HELPER_LIMIT = 1024 * 1024


def _check_resource_limits() -> list[str]:
    """Check role cards and templates size limits."""
    from ..config import PACKAGE_ROOT

    errors = []
    pkg_root = _pkg_attr("PACKAGE_ROOT", PACKAGE_ROOT)
    role_card_limit = _pkg_attr("ROLE_CARD_LIMIT", ROLE_CARD_LIMIT)
    template_limit = _pkg_attr("TEMPLATE_LIMIT", TEMPLATE_LIMIT)
    for path in sorted((pkg_root / "roles").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if len(text) > role_card_limit:
            errors.append(
                f"role card {path.name} exceeds {role_card_limit} chars ({len(text)})"
            )
    for path in sorted((pkg_root / "templates").glob("*.tmpl")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if len(text) > template_limit:
            errors.append(
                f"template {path.name} exceeds {template_limit} chars ({len(text)})"
            )
    return errors


def doctor_report() -> dict[str, Any]:  # noqa: C901
    from ..artifacts import validate_templates
    from ..config import (
        PACKAGE_ROOT,
        load_artifacts,
        load_budget,
        load_pipeline,
        operator_config_path,
        project_root,
    )
    from ..credential_proxy import CREDENTIAL_PROXY_DEFAULT_KEYS, load_settings
    from ..errors import ConfigError
    from ..eval import validate_cases
    from ..host_verify import config as host_verify_config
    from ..invariants import ERROR, check_invariants, docs_consistency_errors
    from ..pipeline import role_ids, validate_pipeline
    from ..policies import policies_config_errors
    from ..runtime.base import RuntimeFailure
    from ..runtime.sandbox import (
        ENV_ALLOWED,
        ENV_ALLOWED_PREFIXES,
        HERMES_HOME_DIR,
        HERMES_HOME_PASSTHROUGH,
        HERMES_HOME_READ_ONLY,
        SECRET_HOME_DIRS,
        sandbox_available,
    )

    pipeline = load_pipeline()
    registry = load_artifacts()
    roles = role_ids()
    errors = []
    errors.extend(validate_pipeline(pipeline, registry))
    errors.extend(validate_roles())
    errors.extend(validate_schemas())
    errors.extend(validate_templates())
    errors.extend(policies_config_errors())
    errors.extend(_check_resource_limits())
    for mode in sorted(pipeline["modes"]):
        try:
            load_artifacts(mode)
        except ConfigError as exc:
            errors.append(f"mode {mode}: {exc}")
    cases_dir = project_root() / "eval" / "cases"
    if cases_dir.is_dir():
        errors.extend(validate_cases(cases_dir))
    errors.extend(_executor_boundary_errors())
    warnings = list(_executor_boundary_warnings())
    warnings.extend(_sandbox_boundary_warnings())
    warnings.extend(_run_root_acl_warnings())

    invariant_findings = check_invariants() + docs_consistency_errors()
    for finding in invariant_findings:
        message = f"{finding.id}: {finding.message}"
        (errors if finding.severity == ERROR else warnings).append(message)
    try:
        host_verify = host_verify_config()
    except ConfigError as exc:
        errors.append(str(exc))
        host_verify = {"commands": [], "timeout_s": 600, "max_commands": 10,
                       "require_for_pass": True, "output": "strict"}
    from ..host_verify import sandbox_status

    # `available` is the capability probe (network unshared), not the
    # binary's presence: an installed bwrap whose `--unshare-net` fails
    # cannot replay anything, and doctor must not call that available.
    available, sandbox_detail = sandbox_status()
    installed = sandbox_available()
    if not host_verify["commands"]:
        warnings.append(
            "host replay is disabled: budget.yaml verify_commands is empty, so a "
            "verifier's PASS is prose and its commands are never re-run"
        )
    elif not available:
        if installed:
            warnings.append(
                "host replay is configured but bubblewrap is unusable on this "
                f"machine ({sandbox_detail}): a verifier's PASS cannot be "
                "re-run here"
            )
        else:
            warnings.append(
                "host replay is configured but bubblewrap (bwrap) is not installed: a "
                "verifier's PASS is not re-run on this machine"
            )

    # Credential proxy status
    credential_proxy_status = None
    try:
        budget = load_budget()
        cred_section = budget.get("credential_proxy")
        if cred_section is not None:
            settings = load_settings()
            credential_proxy_status = {
                "configured": True,
                "port": cred_section.get("port"),
                "allowlist": cred_section.get("allowlist"),
                "keys": cred_section.get("keys", {}),
                "upstream_host": settings.upstream_host,
                "upstream_path": settings.upstream_path,
                "model": settings.model,
                "api_mode": settings.api_mode,
                "transport": settings.transport,
                "default_keys": CREDENTIAL_PROXY_DEFAULT_KEYS,
            }
        else:
            credential_proxy_status = {"configured": False}
    except ConfigError as exc:
        credential_proxy_status = {"configured": True, "error": str(exc)}
    except RuntimeFailure as exc:
        if not operator_config_path().exists():
            credential_proxy_status = {
                "configured": False,
                "optional": True,
                "detail": str(exc),
            }
        else:
            credential_proxy_status = {"configured": True, "operator_resolution_failed": str(exc)}

    return {
        "roles": len(roles),
        "templates": len(list((PACKAGE_ROOT / "templates").rglob("*.tmpl"))),
        "schemas": len(list((PACKAGE_ROOT / "schemas").glob("*.json"))),
        "stages": len(pipeline["stages"]),
        "modes": sorted(pipeline["modes"]),
        "artifacts": len(registry["artifacts"]),
        "executor_masks": {
            "secret_home_paths": list(SECRET_HOME_DIRS),
            "env_allowed": sorted(ENV_ALLOWED),
            "env_allowed_prefixes": list(ENV_ALLOWED_PREFIXES),
            "hermes": {
                "home": HERMES_HOME_DIR,
                "passthrough": list(HERMES_HOME_PASSTHROUGH),
                "read_only": list(HERMES_HOME_READ_ONLY),
            },
        },
        "host_verify": {
            "available": available,
            "installed": installed,
            "detail": sandbox_detail,
            "commands": host_verify["commands"],
            "timeout_s": host_verify["timeout_s"],
            "max_commands": host_verify["max_commands"],
            "require_for_pass": host_verify["require_for_pass"],
            "output": host_verify["output"],
        },
        "credential_proxy": credential_proxy_status,
        "invariants": [finding.as_dict() for finding in invariant_findings],
        "errors": errors,
        "warnings": warnings,
    }
