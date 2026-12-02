"""SBOM artifact: declaration, CycloneDX schema and deterministic checks."""
from __future__ import annotations

import json
from pathlib import Path

from factory.artifacts import validate_artifact, validate_sbom
from factory.config import PACKAGE_ROOT, load_artifacts, load_json, load_pipeline, validate_instance
from factory.pipeline import effective_owner

VALID = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.5",
    "version": 1,
    "components": [
        {
            "type": "library",
            "name": "click",
            "version": "8.1.7",
            "purl": "pkg:pypi/click@8.1.7",
        }
    ],
}


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_sbom_artifact_is_declared_on_s6():
    registry = load_artifacts()
    spec = registry["artifacts"]["sbom"]
    assert spec["path"] == "artifacts/sbom.cdx.json"
    assert spec["schema"] == "schemas/sbom.schema.json"
    assert spec["owner"] == "16-security-engineer"
    pipeline = load_pipeline()
    stage = next(item for item in pipeline["stages"] if item["id"] == "s6_security")
    assert "sbom" in stage["artifacts"]


def test_nano_maps_sbom_to_its_active_security_role():
    pipeline = load_pipeline()
    assert effective_owner(pipeline, "nano", "sbom", "16-security-engineer") == "12-fullstack-developer"
    assert effective_owner(pipeline, "standard", "sbom", "16-security-engineer") == "16-security-engineer"


def test_schema_accepts_valid_cyclonedx():
    schema = load_json(PACKAGE_ROOT / "schemas" / "sbom.schema.json")
    validate_instance(VALID, schema, "valid sbom")
    empty = {**VALID, "components": []}
    validate_instance(empty, schema, "empty sbom")


def test_schema_rejects_broken_structure():
    schema = load_json(PACKAGE_ROOT / "schemas" / "sbom.schema.json")
    from factory.errors import ConfigError

    broken = [
        {**VALID, "bomFormat": "SPDX"},
        {**VALID, "specVersion": "9.9"},
        {key: value for key, value in VALID.items() if key != "components"},
        {**VALID, "components": [{"version": "1.0"}]},
        {**VALID, "components": [{"type": "library", "name": ""}]},
    ]
    for index, data in enumerate(broken):
        try:
            validate_instance(data, schema, f"broken sbom {index}")
        except ConfigError:
            continue
        raise AssertionError(f"broken sbom {index} was accepted")


def test_validate_sbom_passes_and_reports_broken_files(tmp_path):
    assert validate_sbom(_write(tmp_path / "good.json", VALID)) == []
    assert any("bomFormat" in error for error in validate_sbom(
        _write(tmp_path / "wrong-format.json", {**VALID, "bomFormat": "SPDX"})
    ))
    assert any("specVersion" in error for error in validate_sbom(
        _write(tmp_path / "wrong-version.json", {**VALID, "specVersion": "1.3"})
    ))
    assert any("components" in error for error in validate_sbom(
        _write(tmp_path / "no-components.json", {"bomFormat": "CycloneDX", "specVersion": "1.5"})
    ))
    assert any("'name'" in error for error in validate_sbom(
        _write(tmp_path / "no-name.json", {**VALID, "components": [{"type": "library"}]})
    ))
    assert any("missing artifact" in error for error in validate_sbom(tmp_path / "absent.json"))
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    assert any("invalid JSON" in error for error in validate_sbom(bad_json))


def test_validate_artifact_uses_the_sbom_schema(tmp_path):
    spec = load_artifacts()["artifacts"]["sbom"]
    _write(tmp_path / "artifacts" / "sbom.cdx.json", VALID)
    assert validate_artifact(tmp_path, spec) == []
    _write(
        tmp_path / "artifacts" / "sbom.cdx.json",
        {**VALID, "components": [{"type": "library"}]},
    )
    assert validate_artifact(tmp_path, spec), "a component without a name must fail"


def test_documentation_names_both_generation_methods():
    text = (PACKAGE_ROOT.parent / "docs" / "sbom.md").read_text(encoding="utf-8")
    assert "cyclonedx-py environment" in text
    assert "syft dir:" in text
    assert "bomFormat" in text
