"""Doctor invariants INV-01..09 and the docs ↔ code checks.

Each invariant is exercised on a synthetic package so the test says which
contract broke, and one test deletes a role card from a copy of the real
package to prove `factory doctor` fails end to end — the criterion from the
plan.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import yaml

from factory import __version__
from factory.config import PACKAGE_ROOT
from factory.invariants import (
    ERROR,
    EXPECTED_ROLES,
    EXPECTED_SCHEMAS,
    WARNING,
    check_invariants,
    docs_consistency_errors,
)

ROOT = Path(__file__).resolve().parent.parent


def _minimal_pipeline() -> dict:
    return {
        "stages": [{"id": f"s{i}"} for i in range(13)],
        "modes": {
            "nano": {
                "roles": ["00-orchestrator", "12-fullstack-developer"],
                "stage_roles": {"s0": ["00-orchestrator"]},
            }
        },
    }


def _minimal_registry(template: str = "templates/a.tmpl") -> dict:
    return {"artifacts": {"brief": {"template": template}}}


DECLARED_ROLES = ("00-orchestrator", "12-fullstack-developer")


def _package(
    tmp_path: Path,
    *,
    roles: int = EXPECTED_ROLES,
    schemas: int = EXPECTED_SCHEMAS,
    templates: int = 39,
) -> Path:
    root = tmp_path / "factory"
    (root / "roles").mkdir(parents=True)
    (root / "schemas").mkdir()
    (root / "templates").mkdir()
    names = list(DECLARED_ROLES) + [
        f"{index:02d}-filler" for index in range(max(roles - len(DECLARED_ROLES), 0))
    ]
    for name in names[:roles]:
        (root / "roles" / f"{name}.md").write_text("---\n---\n", encoding="utf-8")
    for index in range(schemas):
        (root / "schemas" / f"s{index}.json").write_text("{}", encoding="utf-8")
    for index in range(templates):
        (root / "templates" / f"t{index}.tmpl").write_text("x", encoding="utf-8")
    return root


def _ids(findings) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for finding in findings:
        result.setdefault(finding.id, []).append(finding.message)
    return result


def test_the_real_package_satisfies_every_invariant():
    findings = check_invariants()
    assert [f.message for f in findings if f.severity == ERROR] == []
    assert [f.message for f in docs_consistency_errors() if f.severity == ERROR] == []


def test_inv_01_counts_stages(tmp_path):
    root = _package(tmp_path)
    pipeline = _minimal_pipeline()
    pipeline["stages"] = pipeline["stages"][:-1]
    findings = check_invariants(root, pipeline, _minimal_registry())
    assert "INV-01" in _ids(findings)
    assert all(f.severity == WARNING for f in findings if f.id == "INV-01")


def test_inv_02_counts_role_cards(tmp_path):
    root = _package(tmp_path, roles=EXPECTED_ROLES - 1)
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    assert any("role cards" in message for message in _ids(findings).get("INV-02", []))


def test_inv_03_counts_schemas(tmp_path):
    root = _package(tmp_path, schemas=EXPECTED_SCHEMAS - 1)
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    assert "INV-03" in _ids(findings)


def test_inv_04_counts_templates(tmp_path):
    root = _package(tmp_path, templates=38)
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    assert "INV-04" in _ids(findings)


def test_inv_05_names_a_declared_role_without_a_card(tmp_path):
    root = _package(tmp_path)
    (root / "roles" / "12-fullstack-developer.md").unlink()
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    messages = _ids(findings)["INV-05"]
    assert any("12-fullstack-developer" in message for message in messages)
    assert any("mode nano" in message for message in messages)
    assert all(f.severity == ERROR for f in findings if f.id == "INV-05")


def test_inv_06_names_a_missing_template(tmp_path):
    root = _package(tmp_path)
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry("templates/absent.tmpl"))
    messages = _ids(findings)["INV-06"]
    assert any("brief" in message and "absent.tmpl" in message for message in messages)


def test_inv_07_compares_version_file_with_the_package(tmp_path):
    root = _package(tmp_path)
    (tmp_path / "VERSION").write_text("0.0.0\n", encoding="utf-8")
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    messages = _ids(findings)["INV-07"]
    assert any("0.0.0" in message and __version__ in message for message in messages)


def test_inv_08_warns_about_a_card_that_can_never_run(tmp_path):
    root = _package(tmp_path)
    (root / "roles" / "00-role.md").write_text(
        "---\nrole_id: 00-role\nactive_stages: []\n---\n", encoding="utf-8"
    )
    findings = check_invariants(root, _minimal_pipeline(), _minimal_registry())
    assert any(f.id == "INV-08" and f.severity == WARNING for f in findings)


def test_doc_01_reports_a_role_the_roster_promises(tmp_path):
    root = _package(tmp_path)
    (tmp_path / "ROSTER.md").write_text(
        "| Роль | Название |\n| --- | --- |\n| `99-ghost-role` | Ghost |\n",
        encoding="utf-8",
    )
    findings = docs_consistency_errors(root, tmp_path)
    assert any(f.id == "DOC-01" and f.severity == ERROR for f in findings)


def test_doc_02_reports_a_card_the_roster_forgot(tmp_path):
    root = _package(tmp_path)
    (tmp_path / "ROSTER.md").write_text("| Роль | Название |\n| --- | --- |\n", encoding="utf-8")
    findings = docs_consistency_errors(root, tmp_path)
    assert any(f.id == "DOC-02" and f.severity == WARNING for f in findings)


def test_deleting_a_role_card_fails_doctor(tmp_path, monkeypatch):
    """The plan's criterion: remove a card, `factory doctor` names INV-05."""
    from factory import invariants, pipeline, verify

    package = tmp_path / "factory"
    shutil.copytree(PACKAGE_ROOT / "roles", package / "roles")
    shutil.copytree(PACKAGE_ROOT / "schemas", package / "schemas")
    shutil.copytree(PACKAGE_ROOT / "templates", package / "templates")
    # `03-product-owner` is named explicitly by the standard and brownfield
    # modes, so removing it is drift the invariants can see.
    (package / "roles" / "03-product-owner.md").unlink()

    monkeypatch.setattr(verify, "PACKAGE_ROOT", package)
    monkeypatch.setattr(invariants, "PACKAGE_ROOT", package)
    monkeypatch.setattr(pipeline, "ROLE_DIR", package / "roles")

    errors = verify.doctor_report()["errors"]
    assert any("INV-05" in error and "03-product-owner" in error for error in errors), errors


def test_strict_json_reports_ok_false(monkeypatch, capsys):
    from factory.cli.commands import doctor as doctor_module

    monkeypatch.setattr(
        doctor_module,
        "doctor_report",
        lambda: {"roles": 22, "templates": 39, "schemas": 14, "stages": 13,
                 "artifacts": 44, "modes": ["nano"], "errors": [],
                 "warnings": ["inventory drift"], "invariants": []},
    )
    assert doctor_module.cmd_doctor(argparse.Namespace(json=True, strict=True)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["details"]["strict"] is True
    assert payload["ok"] is False
    assert payload["warnings"] == ["inventory drift"]


def test_the_invariant_ids_are_the_documented_ones():
    from factory import invariants

    assert invariants.EXPECTED_STAGES == 13
    assert invariants.EXPECTED_ROLES == 22
    assert invariants.EXPECTED_SCHEMAS == 19
    assert invariants.EXPECTED_TEMPLATES == 39
    assert yaml.safe_load((PACKAGE_ROOT / "pipeline.yaml").read_text(encoding="utf-8"))
