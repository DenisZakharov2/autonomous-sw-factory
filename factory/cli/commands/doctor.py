"""`factory doctor` — validate configuration, roles, schemas and templates."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from ...config import PACKAGE_ROOT, project_root
from ...verify import doctor_report
from ..common import _json_envelope, _print_json


def _read_repo_file(path: Path, errors: list[str]) -> str | None:
    if path.is_symlink():
        errors.append(f"{path.name} must not be a symlink")
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"cannot read {path.name}: {exc}")
        return None


def collect_doctor_report(*, strict: bool = False, strict_lock: bool = False) -> dict:  # noqa: C901
    """Build the doctor result once for both the CLI and the MCP server."""
    report = doctor_report()
    errors = list(report["errors"])
    project = project_root()
    # Only check VERSION/pyproject.toml/LICENSE if FACTORY_ROOT points to
    # the package's own repository, not a different project.
    pkg_repo = PACKAGE_ROOT.parent
    pyproject_path = project / "pyproject.toml"
    if project == pkg_repo and (pyproject_path.exists() or pyproject_path.is_symlink()):
        version_file = project / "VERSION"
        # VERSION vs package version is INV-07 in doctor_report(); here only
        # the repository's own pyproject.toml and LICENSE are checked.
        if version_file.exists() or version_file.is_symlink():
            actual_version = _read_repo_file(version_file, errors)
            pyproject_text = _read_repo_file(pyproject_path, errors)
            if actual_version is not None and pyproject_text is not None:
                actual_version = actual_version.strip()
                m_ver = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject_text)
                # If pyproject.toml uses dynamic version (placeholder), skip the check
                if m_ver and m_ver.group(1) != "0.0.0" and m_ver.group(1) != actual_version:
                    errors.append(f"pyproject.toml version ({m_ver.group(1)}) does not match VERSION file ({actual_version})")
        license_file = project / "LICENSE"
        if license_file.exists() or license_file.is_symlink():
            license_text = _read_repo_file(license_file, errors)
            if license_text is not None and "Permission is hereby granted" not in license_text:
                errors.append("LICENSE is missing the MIT grant text")
    report["errors"] = errors
    warnings = list(report.get("warnings") or [])
    if strict_lock:
        # Pipeline pinning (INV-09): a drifted factory.lock is normally a
        # warning; --strict-lock promotes it to a failure on its own,
        # without --strict's wider inventory sweep.
        for finding in report.get("invariants") or []:
            if finding.get("id") == "INV-09" and finding.get("severity") == "warning":
                message = f"INV-09: {finding.get('message')}"
                if message in warnings:
                    warnings.remove(message)
                if message not in errors:
                    errors.append(message)
    details = {key: value for key, value in report.items() if key not in {"errors", "warnings"}}
    details["strict"] = strict
    failed = bool(errors) or (strict and bool(warnings))
    return _json_envelope(not failed, errors=errors, warnings=warnings, details=details)


def cmd_doctor(args: argparse.Namespace) -> int:  # noqa: C901
    strict = bool(getattr(args, "strict", False))
    envelope = collect_doctor_report(
        strict=strict, strict_lock=bool(getattr(args, "strict_lock", False))
    )
    report = envelope["details"]
    errors = envelope["errors"]
    warnings = envelope["warnings"]
    failed = not envelope["ok"]
    if args.json:
        _print_json(envelope)
    else:
        print(
            f"roles={report['roles']} templates={report['templates']} schemas={report['schemas']} "
            f"stages={report['stages']} artifacts={report['artifacts']} modes={','.join(report['modes'])}"
        )
        masks = report.get("executor_masks")
        if masks:
            print(
                "executor masks: "
                f"secret_home={len(masks['secret_home_paths'])} "
                f"env_allow={len(masks['env_allowed'])} "
                f"env_prefixes={len(masks['env_allowed_prefixes'])}"
            )
            print("  secret home paths: " + ", ".join(masks["secret_home_paths"]))
            print("  env allowed: " + ", ".join(masks["env_allowed"]))
            print(
                "  env allowed prefixes: "
                + ", ".join(f"{prefix}*" for prefix in masks["env_allowed_prefixes"])
            )
            hermes_masks = masks.get("hermes") or {}
            home = hermes_masks.get("home", "")
            if hermes_masks.get("passthrough"):
                print(f"  ~/{home} pass-through: " + ", ".join(hermes_masks["passthrough"]))
            if hermes_masks.get("read_only"):
                print(f"  ~/{home} read-only: " + ", ".join(hermes_masks["read_only"]))
        verify = report.get("host_verify")
        if verify:
            if verify["available"]:
                state = "available"
            elif verify.get("installed"):
                state = f"unavailable (bubblewrap unusable: {verify.get('detail') or 'probe failed'})"
            else:
                state = "unavailable (bubblewrap not installed)"
            print(
                "host verify: "
                f"{len(verify['commands'])} allowlisted command(s) "
                f"timeout={verify['timeout_s']:g}s max={verify['max_commands']} "
                f"output={verify['output']} required={verify['require_for_pass']} "
                f"{state}"
            )
            for entry in verify["commands"]:
                print("  " + " ".join(entry))
        cred_proxy = report.get("credential_proxy")
        if cred_proxy:
            if not cred_proxy.get("configured"):
                if cred_proxy.get("optional"):
                    print(
                        "credential proxy: not configured "
                        "(optional; create ~/.config/factory/operator.yaml to enable)"
                    )
                else:
                    print("credential proxy: not configured (add credential_proxy to budget.yaml)")
            elif cred_proxy.get("error"):
                print(f"credential proxy: configuration error: {cred_proxy['error']}")
            elif cred_proxy.get("operator_resolution_failed"):
                print(f"credential proxy: operator resolution failed: {cred_proxy['operator_resolution_failed']}")
            else:
                print(
                    "credential proxy: "
                    f"port={cred_proxy['port']} allowlist={len(cred_proxy['allowlist'])} host(s) "
                    f"upstream={cred_proxy['upstream_host']}{cred_proxy['upstream_path']} "
                    f"model={cred_proxy['model']} mode={cred_proxy['api_mode']} "
                    f"transport={cred_proxy['transport']}"
                )
        if errors:
            print("DOCTOR FAILED:")
            for error in errors:
                print(f"- {error}")
        elif strict and warnings:
            print(f"DOCTOR FAILED (--strict): {len(warnings)} warning(s) treated as errors:")
            for warning in warnings:
                print(f"- {warning}")
        else:
            print("DOCTOR OK: configuration, roles, schemas, templates and pipeline are consistent.")
        if errors or not (strict and warnings):
            for warning in warnings:
                print(f"WARNING: {warning}")
    return 1 if failed else 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("doctor", help="validate config, roles, schemas and templates")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat warnings (inventory drift, docs mismatch) as failures",
    )
    parser.add_argument(
        "--strict-lock",
        action="store_true",
        help="treat a drifted factory.lock (INV-09) as a failure",
    )
    parser.set_defaults(func=cmd_doctor)
