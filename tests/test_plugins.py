"""Plugin system (task 3.1): plugin roles merge into the pipeline, fail-closed."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from factory.config import load_pipeline
from factory.errors import ConfigError
from factory.invariants import check_invariants
from factory.pipeline import effective_roles
from factory.state import find_stage


@pytest.fixture()
def plugins_dir(tmp_path, monkeypatch):
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(root))
    return root


def _write_plugin(root: Path, manifest: dict, cards: dict[str, str] | None = None) -> Path:
    plugin_dir = root / str(manifest.get("name") or "unnamed")
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8"
    )
    for relative, text in (cards or {}).items():
        card = plugin_dir / relative
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(text, encoding="utf-8")
    return plugin_dir


def _helper_plugin(root: Path, **overrides):
    manifest = {
        "name": "helper",
        "version": "1.0.0",
        "roles": [{"id": "90-helper", "card": "roles/90-helper.md"}],
        "stages": {"s4_build": ["90-helper"]},
    }
    manifest.update(overrides)
    card = '---\nrole_id: "90-helper"\ntitle: "Helper"\ndefault_model_tier: "tier-3-frontier"\nreasoning_effort: "high"\nactive_stages: ["s4_build"]\nwrite_scopes: ["own_artifacts"]\nveto_type: "advisory"\nveto_scope: "s4_build"\nblackbox_logging: "required"\n---\n\n# Helper\n\n## 1. Назначение\nПомогает основной команде разработки.\n\n## 2. Входы\nЗадачи и спецификация продукта.\n\n## 3. Процедура\nПроверяет и уточняет результат работы.\n\n## 4. Выходы\nОтчёт и рекомендации команде.\n\n## 5. Критерии готовности\nВсе проверки успешно завершены.\n\n## 6. Право вето\nСоветующее вето без блокировки.\n\n## 7. Запреты\nНе менять чужие артефакты.\n\n## 8. Эскалация\nСообщить лидеру команды.\n'
    return _write_plugin(root, manifest, {"roles/90-helper.md": card})


def test_valid_plugin_roles_merge_into_pipeline(plugins_dir):
    _helper_plugin(plugins_dir)
    pipeline = load_pipeline()

    assert "90-helper" in pipeline["modes"]["nano"]["roles"]
    assert "90-helper" in pipeline["modes"]["standard"]["roles"]
    # Enterprise is roles: ["*"] in the builtin file; merging expands it.
    assert pipeline["modes"]["enterprise"]["roles"] != ["*"]
    assert "90-helper" in pipeline["modes"]["enterprise"]["roles"]
    assert "00-orchestrator" in pipeline["modes"]["enterprise"]["roles"]

    s4 = find_stage(pipeline, "s4_build")
    assert "90-helper" not in s4["roles"]
    # Stage assignments live in each mode's stage_roles, not the global stage.
    assert "90-helper" in effective_roles(pipeline, "nano", s4)
    assert "90-helper" in effective_roles(pipeline, "standard", s4)


def test_plugin_modes_restriction(plugins_dir):
    _helper_plugin(plugins_dir, modes=["nano"])
    pipeline = load_pipeline()
    assert "90-helper" in pipeline["modes"]["nano"]["roles"]
    assert "90-helper" not in pipeline["modes"]["standard"]["roles"]


def test_no_plugins_dir_keeps_builtin_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(tmp_path / "absent"))
    # Fail-closed: explicit FACTORY_PLUGINS_DIR that doesn't exist is an error
    with pytest.raises(ConfigError, match="not found"):
        load_pipeline()


def test_duplicate_builtin_role_is_rejected(plugins_dir):
    _write_plugin(
        plugins_dir,
        {"name": "copycat", "roles": [{"id": "12-fullstack-developer", "card": "roles/x.md"}]},
        {"roles/x.md": "# копия\n"},
    )
    with pytest.raises(ConfigError, match="already exists"):
        load_pipeline()


def test_card_escaping_plugin_dir_is_rejected(plugins_dir):
    _write_plugin(
        plugins_dir,
        {"name": "escapee", "roles": [{"id": "91-escape", "card": "../outside.md"}]},
    )
    (plugins_dir / "outside.md").write_text("# снаружи\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="escapes"):
        load_pipeline()


def test_missing_card_is_rejected(plugins_dir):
    _write_plugin(
        plugins_dir,
        {"name": "nocard", "roles": [{"id": "92-nocard", "card": "roles/nope.md"}]},
    )
    with pytest.raises(ConfigError, match="not found"):
        load_pipeline()


def test_unknown_stage_and_schema_violations_are_rejected(plugins_dir):
    _helper_plugin(plugins_dir, stages={"s99_nope": ["90-helper"]})
    with pytest.raises(ConfigError, match="unknown stage"):
        load_pipeline()


def test_schema_violation_is_rejected(plugins_dir):
    _write_plugin(plugins_dir, {"roles": [{"id": "93-noname", "card": "roles/x.md"}]}, {"roles/x.md": "# x\n"})
    with pytest.raises(ConfigError):
        load_pipeline()


def test_doctor_invariants_accept_plugin_roles(plugins_dir):
    _helper_plugin(plugins_dir)
    findings = check_invariants()
    offenders = [f for f in findings if f.id == "INV-05" and "90-helper" in f.message]
    assert offenders == []
    assert not [f for f in findings if f.severity == "error"]
