"""Tests for credential proxy (PR-C2)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# Windows has no Unix sockets in socketserver; the proxy class refuses to start there.
# These tests run on POSIX only.
POSIX_ONLY = pytest.mark.skipif(
    not hasattr(os, "fork"),
    reason="credential proxy requires Unix domain sockets (Linux/POSIX)",
)


@POSIX_ONLY
class TestCredentialProxySettings:
    """Tests for ProxySettings dataclass and load_settings()."""

    def test_proxy_settings_properties(self, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG002
        from factory.credential_proxy import ProxySettings

        settings = ProxySettings(
            port=8899,
            allowlist=("api.openai.com", "api.anthropic.com"),
            keys={"api.openai.com": "OPENAI_API_KEY"},
            upstream_host="api.openai.com",
            upstream_port=443,
            upstream_path="/v1",
            model="gpt-4o",
            api_mode="chat_completions",
            transport="openai_chat",
            real_key="sk-test123",
            token="factory-proxy-key-abc123",  # noqa: S106
        )

        assert settings.path_prefix == "/v1"
        assert settings.sandbox_base_url == "http://api.openai.com/v1"
        assert settings.real_key_env == "OPENAI_API_KEY"
        assert settings.token.startswith("factory-proxy-key-")


@POSIX_ONLY
class TestOpenCodeSettings:
    """`load_settings(kind='opencode')` reads OpenCode's config, not ~/.hermes."""

    @staticmethod
    def _budget(monkeypatch: pytest.MonkeyPatch) -> None:
        import factory.credential_proxy as cp_module

        def mock_load_budget() -> dict:
            return {
                "credential_proxy": {
                    "port": 8899,
                    "allowlist": ["api.openai.com"],
                    "keys": {"api.openai.com": "OPENAI_API_KEY"},
                }
            }

        monkeypatch.setattr(cp_module, "load_budget", mock_load_budget)

    @staticmethod
    def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (
            "OPENCODE_CONFIG",
            "FACTORY_PROXY_UPSTREAM",
            "FACTORY_PROXY_MODEL",
            "FACTORY_PROXY_API_MODE",
            "FACTORY_PROXY_API_KEY",
            "OPENAI_API_KEY",
            "OPENCODE_TEST_KEY",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
        hermes = tmp_path / ".hermes"
        hermes.mkdir()
        (hermes / "config.yaml").write_text(
            "model:\n"
            '  provider: "anthropic"\n'
            '  default: "hermes-only"\n'
            '  base_url: "https://api.anthropic.com/v1"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("HERMES_HOME", str(hermes))

    def test_opencode_uses_its_own_config_and_auth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from factory.credential_proxy import load_settings

        self._isolate(tmp_path, monkeypatch)
        self._budget(monkeypatch)
        config = tmp_path / "xdg-config" / "opencode" / "opencode.jsonc"
        config.parent.mkdir(parents=True)
        config.write_text(
            "// operator choice\n"
            "{\n"
            '  "provider": {"openrouter": {"options": {"baseURL": "https://api.openai.com/v1"}}},\n'
            '  "model": "openrouter/gpt-4o-mini"\n'
            "}\n",
            encoding="utf-8",
        )
        auth = tmp_path / "xdg-data" / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text('{"openrouter": {"type": "api", "key": "sk-from-auth"}}', encoding="utf-8")

        settings = load_settings(kind="opencode")

        assert settings.upstream_host == "api.openai.com"
        assert settings.model == "gpt-4o-mini"
        assert settings.api_mode == "chat_completions"
        assert settings.transport == "openai_chat"
        assert settings.real_key == "sk-from-auth"

    def test_opencode_does_not_read_the_hermes_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from factory.credential_proxy import load_settings
        from factory.runtime.base import RuntimeFailure

        self._isolate(tmp_path, monkeypatch)
        self._budget(monkeypatch)

        with pytest.raises(RuntimeFailure, match="not configured"):
            load_settings(kind="opencode")

    def test_opencode_env_placeholder_and_explicit_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from factory.credential_proxy import load_settings

        self._isolate(tmp_path, monkeypatch)
        self._budget(monkeypatch)
        monkeypatch.setenv("OPENCODE_TEST_KEY", "sk-from-env")
        config = tmp_path / "xdg-config" / "opencode" / "opencode.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            '{"provider": {"openrouter": {"options": '
            '{"baseURL": "https://api.openai.com/v1", "apiKey": "{env:OPENCODE_TEST_KEY}"}}}, '
            '"model": "openrouter/ignored"}',
            encoding="utf-8",
        )

        settings = load_settings("openrouter/gpt-4o", kind="opencode")

        assert settings.model == "gpt-4o"
        assert settings.real_key == "sk-from-env"


@POSIX_ONLY
class TestRenderHermesConfig:
    """Tests for render_hermes_config()."""

    def test_render_minimal_config(self) -> None:
        from factory.credential_proxy import ProxySettings, render_hermes_config

        settings = ProxySettings(
            port=8899,
            allowlist=("api.openai.com",),
            keys={"api.openai.com": "OPENAI_API_KEY"},
            upstream_host="api.openai.com",
            upstream_port=443,
            upstream_path="/v1",
            model="gpt-4o",
            api_mode="chat_completions",
            transport="openai_chat",
            real_key="sk-real",
            token="factory-proxy-key-token123",  # noqa: S106
        )

        config = render_hermes_config(settings)

        assert 'provider: "custom:factory-proxy"' in config
        assert "default: \"gpt-4o\"" in config
        assert 'base_url: "http://api.openai.com/v1"' in config
        assert 'api_mode: "chat_completions"' in config
        assert 'api_key: "factory-proxy-key-token123"' in config
        assert "factory-proxy:" in config
        assert 'transport: "openai_chat"' in config
        assert 'default_model: "gpt-4o"' in config
        # Real key must NOT appear in generated config
        assert "sk-real" not in config

    def test_render_config_with_custom_path_prefix(self) -> None:
        from factory.credential_proxy import ProxySettings, render_hermes_config

        settings = ProxySettings(
            port=8899,
            allowlist=("api.anthropic.com",),
            keys={"api.anthropic.com": "ANTHROPIC_API_KEY"},
            upstream_host="api.anthropic.com",
            upstream_port=443,
            upstream_path="/v1/messages",
            model="claude-3-5-sonnet",
            api_mode="anthropic_messages",
            transport="anthropic_messages",
            real_key="sk-ant-real",
            token="factory-proxy-key-token456",  # noqa: S106
        )

        config = render_hermes_config(settings)

        assert 'base_url: "http://api.anthropic.com/v1/messages"' in config
        assert 'api_mode: "anthropic_messages"' in config
        assert 'transport: "anthropic_messages"' in config


@POSIX_ONLY
class TestCredentialProxyIntegration:
    """Integration-style tests with mocked operator config."""

    def test_load_settings_with_mocked_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """load_settings() resolves budget + operator config without network."""
        from factory.credential_proxy import load_settings

        # Create a fake operator config
        hermes_dir = tmp_path / ".hermes"
        hermes_dir.mkdir()
        config_yaml = hermes_dir / "config.yaml"
        config_yaml.write_text(
            """model:
  provider: "custom:test-provider"
  default: "test-model"
  base_url: "https://api.openai.com/v1"
  api_mode: "chat_completions"
providers:
  test-provider:
    api: "https://api.openai.com/v1"
    key_env: "OPENAI_API_KEY"
""",
            encoding="utf-8",
        )
        (hermes_dir / ".env").write_text(
            'OPENAI_API_KEY="sk-fake-key-for-testing"\n',
            encoding="utf-8",
        )

        import factory.credential_proxy as cp_module

        def mock_load_budget() -> dict:
            return {
                "credential_proxy": {
                    "port": 8899,
                    "allowlist": ["api.openai.com"],
                    "keys": {"api.openai.com": "OPENAI_API_KEY"},
                }
            }

        monkeypatch.setattr(cp_module, "load_budget", mock_load_budget)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(hermes_dir))

        settings = load_settings()

        assert settings.upstream_host == "api.openai.com"
        assert settings.model == "test-model"
        assert settings.api_mode == "chat_completions"
        assert settings.transport == "openai_chat"
        assert settings.real_key == "sk-fake-key-for-testing"
        assert settings.token.startswith("factory-proxy-key-")
        assert settings.port == 8899

    def test_credential_proxy_start_stop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG002
        """CredentialProxy.start() creates dir, config, socket; stop() cleans up."""
        from factory.credential_proxy import CredentialProxy, ProxySettings

        settings = ProxySettings(
            port=8899,
            allowlist=("api.openai.com",),
            keys={"api.openai.com": "OPENAI_API_KEY"},
            upstream_host="api.openai.com",
            upstream_port=443,
            upstream_path="/v1",
            model="gpt-4o",
            api_mode="chat_completions",
            transport="openai_chat",
            real_key="sk-test",
            token="factory-proxy-key-token123",  # noqa: S106
        )

        proxy = CredentialProxy(settings)
        proxy.start()

        try:
            assert proxy.directory is not None
            dir_path = proxy.directory
            assert dir_path.exists()
            assert proxy.config_path is not None
            assert proxy.config_path.exists()
            assert proxy.config_path.read_text().find("factory-proxy-key-token123") != -1

            socket_path = dir_path / "proxy.sock"
            assert socket_path.exists()
            assert oct(socket_path.stat().st_mode)[-3:] == "600"

            config_path = dir_path / "config.yaml"
            assert oct(config_path.stat().st_mode)[-3:] == "600"

            # Environment for sandbox
            env = proxy.environment()
            assert env["HTTP_PROXY"] == "http://127.0.0.1:8899"
            assert env["http_proxy"] == "http://127.0.0.1:8899"
            assert env["NO_PROXY"] == ""
            assert env["no_proxy"] == ""

            # Wrapper command
            wrapper = proxy.wrapper(["hermes", "chat"])
            # Bridge mount path is constant
            assert wrapper[:2] == ["python3", "/tmp/factory-proxy/bridge.py"]  # noqa: S108
            assert "--unix" in wrapper
            assert "--port" in wrapper
            assert wrapper[-3:] == ["--", "hermes", "chat"]
        finally:
            proxy.stop()

        # Directory must be gone after stop()
        assert not dir_path.exists()


@POSIX_ONLY
class TestBridgeScript:
    """Tests for the TCP→Unix bridge script."""

    def test_bridge_help(self) -> None:
        """Bridge script shows usage without command."""
        import subprocess
        import sys

        bridge_path = Path(__file__).parent.parent / "factory" / "runtime" / "proxy_bridge.py"
        result = subprocess.run(
            [sys.executable, str(bridge_path)],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "missing command after --" in result.stderr or "usage" in result.stderr.lower()


@POSIX_ONLY
class TestCredentialProxyNegative:
    """Negative tests: invalid config, missing keys, etc."""

    def test_load_settings_missing_budget_section(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Patch load_budget in the credential_proxy module directly
        import factory.credential_proxy as cp_module
        from factory.credential_proxy import load_settings
        from factory.runtime.base import RuntimeFailure

        def mock_load_budget() -> dict:
            return {"verify_timeout_s": 600}

        monkeypatch.setattr(cp_module, "load_budget", mock_load_budget)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        (tmp_path / ".hermes").mkdir()

        with pytest.raises(RuntimeFailure, match="credential proxy is not configured"):
            load_settings()

    def test_load_settings_upstream_not_in_allowlist(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from factory.credential_proxy import load_settings
        from factory.runtime.base import RuntimeFailure

        hermes_dir = tmp_path / ".hermes"
        hermes_dir.mkdir()
        (hermes_dir / "config.yaml").write_text(
            """model:
  provider: "custom:test"
  default: "test"
  base_url: "https://api.badhost.com/v1"
providers:
  test:
    api: "https://api.badhost.com/v1"
""",
            encoding="utf-8",
        )

        import factory.credential_proxy as cp_module

        def mock_load_budget() -> dict:
            return {
                "credential_proxy": {
                    "port": 8899,
                    "allowlist": ["api.openai.com"],
                    "keys": {"api.openai.com": "OPENAI_API_KEY"},
                }
            }

        monkeypatch.setattr(cp_module, "load_budget", mock_load_budget)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(hermes_dir))

        with pytest.raises(RuntimeFailure, match="not in credential_proxy.allowlist"):
            load_settings()

    def test_load_settings_missing_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from factory.credential_proxy import load_settings
        from factory.runtime.base import RuntimeFailure

        hermes_dir = tmp_path / ".hermes"
        hermes_dir.mkdir()
        (hermes_dir / "config.yaml").write_text(
            """model:
  provider: "custom:test"
  default: "test"
  base_url: "https://api.openai.com/v1"
providers:
  test:
    api: "https://api.openai.com/v1"
""",
            encoding="utf-8",
        )

        import factory.credential_proxy as cp_module

        def mock_load_budget() -> dict:
            return {
                "credential_proxy": {
                    "port": 8899,
                    "allowlist": ["api.openai.com"],
                    "keys": {"api.openai.com": "OPENAI_API_KEY"},
                }
            }

        monkeypatch.setattr(cp_module, "load_budget", mock_load_budget)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(hermes_dir))
        # Don't set OPENAI_API_KEY or .env

        with pytest.raises(RuntimeFailure, match="is empty and the operator config has no model.api_key"):
            load_settings()


@POSIX_ONLY
class TestNormalizePath:
    """_normalize_path resolves dot segments before the prefix check (H-3)."""

    def test_dot_segments_are_resolved(self) -> None:
        from factory.credential_proxy import _normalize_path

        assert _normalize_path("/v1/../admin") == "/admin"
        assert _normalize_path("/v1/chat/../chat/completions") == "/v1/chat/completions"
        assert _normalize_path("/v1/chat/completions") == "/v1/chat/completions"
        assert _normalize_path("/v1//chat") == "/v1/chat"
        assert _normalize_path("") == "/"

    def test_percent_encoding_is_decoded_once(self) -> None:
        from factory.credential_proxy import _normalize_path

        assert _normalize_path("/v1/%2e%2e/admin") == "/admin"
        assert _normalize_path("/v1/%2E%2E/admin") == "/admin"

    def test_double_encoding_is_refused(self) -> None:
        from factory.credential_proxy import _normalize_path

        assert _normalize_path("/v1/%252e%252e/admin") is None

    def test_backslash_semicolon_and_controls_are_refused(self) -> None:
        from factory.credential_proxy import _normalize_path

        assert _normalize_path("/v1\\admin") is None
        assert _normalize_path("/v1/%5cadmin") is None
        assert _normalize_path("/v1/chat;jsessionid=x") is None
        assert _normalize_path("/v1/\x01admin") is None


@POSIX_ONLY
class TestAllowedPathNormalized:
    def test_prefix_checks_the_normalized_path(self) -> None:
        from factory.credential_proxy import _allowed_path, _normalize_path

        assert _allowed_path(_normalize_path("/v1/../admin"), "/v1") is False
        assert _allowed_path(_normalize_path("/v1/%2e%2e/admin"), "/v1") is False
        assert _allowed_path(_normalize_path("/v1/chat/completions"), "/v1") is True
        assert _allowed_path("/admin", "/") is True
        assert _allowed_path("/admin", "") is True


@POSIX_ONLY
class TestRenderOpenCodeConfig:
    """render_opencode_config(): token in, real key out, bridge base URL."""

    def _settings(self, api_mode: str = "chat_completions"):
        from factory.credential_proxy import ProxySettings

        return ProxySettings(
            port=8899,
            allowlist=("api.openai.com",),
            keys={"api.openai.com": "OPENAI_API_KEY"},
            upstream_host="api.openai.com",
            upstream_port=443,
            upstream_path="/v1",
            model="gpt-4o",
            api_mode=api_mode,
            transport="openai_chat",
            real_key="sk-SECRET-REAL-KEY",
            token="factory-proxy-key-SANDBOX-TOKEN",  # noqa: S106
        )

    def test_config_is_valid_json_with_token_not_real_key(self) -> None:
        import json

        from factory.credential_proxy import render_opencode_config

        rendered = render_opencode_config(self._settings())
        config = json.loads(rendered)

        provider = config["provider"]["factory-proxy"]
        assert provider["options"]["apiKey"] == "factory-proxy-key-SANDBOX-TOKEN"
        assert provider["options"]["baseURL"] == "http://127.0.0.1:8899/v1"
        assert provider["models"] == {"gpt-4o": {"name": "gpt-4o"}}
        assert config["model"] == "factory-proxy/gpt-4o"
        assert "sk-SECRET-REAL-KEY" not in rendered

    def test_anthropic_upstream_is_refused(self) -> None:
        from factory.credential_proxy import render_opencode_config
        from factory.runtime.base import RuntimeFailure

        with pytest.raises(RuntimeFailure, match="openai-compatible"):
            render_opencode_config(self._settings(api_mode="anthropic_messages"))
        with pytest.raises(RuntimeFailure, match="openai-compatible"):
            render_opencode_config(self._settings(api_mode="anthropic"))

    def test_proxy_start_opencode_writes_json_config(self) -> None:
        import json

        from factory.credential_proxy import CredentialProxy

        proxy = CredentialProxy(self._settings())
        proxy.start(kind="opencode")
        try:
            assert proxy.config_kind == "opencode"
            assert proxy.config_path is not None
            assert proxy.config_path.name == "opencode.json"
            config = json.loads(proxy.config_path.read_text(encoding="utf-8"))
            assert config["model"] == "factory-proxy/gpt-4o"
            assert proxy.environment() == {
                "OPENCODE_CONFIG": "/tmp/factory-proxy/opencode.json"  # noqa: S108
            }
        finally:
            proxy.stop()