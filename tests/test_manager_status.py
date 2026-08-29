from __future__ import annotations

import json
from pathlib import Path

from codex_chatgpt_bridge.config import (
    BridgeConfig,
    ModelCapabilityConfig,
    ModelSelectionConfig,
    add_grant,
    save_config,
)
from codex_chatgpt_bridge.manager.models import ManagementAction
from codex_chatgpt_bridge.manager.service import BridgeManager
from codex_chatgpt_bridge.manager.sessions import SessionManager


class FakeProcesses:
    def status(self) -> dict[str, object]:
        return {"state": "stopped", "pid": None, "owner": None, "healthy": False}


class UnusedTunnel:
    pass


def _manager(tmp_path: Path) -> BridgeManager:
    config_path = tmp_path / "config.toml"
    config = add_grant(
        BridgeConfig(
            auth_token="do-not-print-auth",
            connector_secret="do-not-print-connector",
            trust_mode="restricted",
            tool_profile="delegate",
            enable_codex_tasks=True,
            model_selection=ModelSelectionConfig(
                allowed_models=["gpt-example"],
                models=[
                    ModelCapabilityConfig(
                        model="gpt-example",
                        reasoning_efforts=["low", "high"],
                        routing_hint="operator hint",
                    )
                ],
            ),
        ),
        path=tmp_path / "study",
        name="study",
        read=True,
        write=True,
        execute=True,
    )
    save_config(config, config_path)
    return BridgeManager(
        config_path,
        sessions=SessionManager(config_path, session_store_path=tmp_path / "sessions.json"),
        processes=FakeProcesses(),  # type: ignore[arg-type]
        tunnel=UnusedTunnel(),  # type: ignore[arg-type]
    )


def test_security_status_whitelists_fields_and_never_returns_secrets(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    result = manager.execute(manager.plan(ManagementAction(action="security_status")))
    encoded = json.dumps(result)

    assert result["trust_mode"] == "restricted"
    assert result["tool_profile"] == "delegate"
    assert result["auth_token"] == "configured"
    assert result["connector_secret"] == "configured"
    assert "do-not-print-auth" not in encoded
    assert "do-not-print-connector" not in encoded


def test_model_status_keeps_unobserved_provenance_unknown(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    result = manager.execute(manager.plan(ManagementAction(action="model_status")))

    assert result["allowed_models"] == ["gpt-example"]
    assert result["models"][0]["reasoning_efforts"] == ["low", "high"]
    assert result["latest_session_provenance"] is None


def test_bridge_status_combines_exact_process_and_safe_config_state(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    result = manager.execute(manager.plan(ManagementAction(action="bridge_status")))

    assert result == {
        "process": {"state": "stopped", "pid": None, "owner": None, "healthy": False},
        "host": "127.0.0.1",
        "port": 8766,
        "trust_mode": "restricted",
        "tool_profile": "delegate",
        "codex_tasks_enabled": True,
        "grant_count": 1,
    }
