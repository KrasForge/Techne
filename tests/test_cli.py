from pathlib import Path

import pytest

from praxis_harness.cli import check, load_config

EXAMPLE = Path(__file__).parents[1] / "examples" / "worker.toml"
ENV = {"PRAXIS_HARNESS_REGISTRY_TOKEN": "r", "PRAXIS_HARNESS_KERNEL_TOKEN": "k", "ANTHROPIC_API_KEY": "a",
       "NOESIS_MCP_TOKEN": "n"}


def test_example_config_loads_with_secrets_from_the_environment():
    config = load_config(EXAMPLE, ENV)
    assert (config.worker_id, config.registry_token, config.kernel_token, config.port) == ("harness-1", "r", "k", 8710)


def test_missing_secret_and_unknown_settings_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="kernel_token_env"):
        load_config(EXAMPLE, {"PRAXIS_HARNESS_REGISTRY_TOKEN": "r", "ANTHROPIC_API_KEY": "a", "NOESIS_MCP_TOKEN": "n"})
    bad = tmp_path / "w.toml"
    bad.write_text(EXAMPLE.read_text().replace("capacity = 1", "capacity = 1\nsurprise = 1"))
    with pytest.raises(ValueError, match="unknown settings"):
        load_config(bad, ENV)


def test_non_loopback_listener_requires_mutual_tls():
    config = load_config(EXAMPLE, ENV)
    exposed = type(config)(**{**config.__dict__, "host": "0.0.0.0"})
    assert any("mutual TLS" in p for p in check(exposed))


def test_isolated_tools_name_configured_servers(tmp_path):
    for names, ok in (('["noesis"]', True), ('["nobody"]', False), ('"noesis"', False)):
        file = tmp_path / "w.toml"
        file.write_text(f"isolated_tools = {names}\n" + EXAMPLE.read_text())
        if ok:
            assert load_config(file, ENV).isolated_tools == ("noesis",)
        else:
            with pytest.raises(ValueError, match="isolated_tools"):
                load_config(file, ENV)
