"""Hosted (docker-compose) contour: image/compose hygiene, no daemon needed.

The live container checks (`docker compose config`, `/health` from the
running UI) are done by hand / in CI logs; here we pin the security-relevant
shape of the files so a later edit cannot silently widen the exposure:
loopback-only publish, non-root user, dropped capabilities, no secrets in
the image or the committed env template.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"
DOCKERIGNORE = ROOT / ".dockerignore"
ENV_EXAMPLE = ROOT / ".env.example"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_dockerfile_runs_as_non_root_with_healthcheck() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", text, flags=re.MULTILINE)
    assert users and users[-1] not in {"root", "0"}, users
    assert "/health" in text
    assert "HEALTHCHECK" in text
    assert ".[xlsx]" in text  # UI exports need openpyxl; base deps alone break them


def test_dockerfile_never_broad_copies_or_bakes_secrets() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.strip().upper().startswith("COPY"):
            assert line.strip() not in {"COPY . .", "COPY . ./"}, line
            assert ".env" not in line, line
        m = re.match(r"\s*ENV\s+(\w+)=(.*)", line)
        if m:
            name, value = m.groups()
            assert "KEY" not in name and "TOKEN" not in name and "SECRET" not in name, line
            assert value.strip(), line


def test_compose_ui_publishes_loopback_only_and_is_read_only() -> None:
    services = _compose()["services"]
    ui = services["factory-ui"]
    ports = [str(p) for p in ui["ports"]]
    assert ports and all(p.startswith("127.0.0.1:") for p in ports), ports
    assert ui["read_only"] is True
    assert ui["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in ui["security_opt"]
    # The dashboard never needs the human-gate key.
    assert "FACTORY_APPROVAL_KEY" not in str(ui.get("environment", {}))


def test_compose_cli_is_profile_gated_and_shares_runs_volume() -> None:
    services = _compose()["services"]
    cli = services["factory"]
    assert cli["profiles"] == ["cli"]
    assert cli["cap_drop"] == ["ALL"]
    volumes = " ".join(str(v) for v in cli["volumes"])
    assert "/data/runs" in volumes
    assert "/data/spans" in volumes
    assert "/data/cassettes" in volumes
    # Approval key is a pass-through with an empty default, never a literal.
    env = cli["environment"]
    assert env["FACTORY_APPROVAL_KEY"] == "${FACTORY_APPROVAL_KEY:-}"


def test_dockerignore_excludes_secrets_and_runs() -> None:
    lines = {ln.strip() for ln in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()}
    assert ".env" in lines
    assert ".git" in lines
    assert "runs" in lines


def test_env_example_carries_no_secret_value() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    m = re.search(r"^FACTORY_APPROVAL_KEY=(.*)$", text, flags=re.MULTILINE)
    assert m is not None and m.group(1).strip() == ""


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")
def test_docker_compose_config_is_valid() -> None:
    try:
        probe = subprocess.run(
            ["docker", "info"], capture_output=True, text=True, timeout=30  # noqa: S607
        )
    except subprocess.TimeoutExpired:
        pytest.skip("docker daemon not available")
    if probe.returncode != 0:
        pytest.skip("docker daemon not available")
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), "config", "-q"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
