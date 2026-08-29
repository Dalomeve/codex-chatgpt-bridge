from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, save_config
from codex_chatgpt_bridge.manager.models import ManagerResponse

AGENT_CONFIG = Path(__file__).parents[1] / "examples" / "codex-agents" / "bridge-manager.toml"
LIFECYCLE_ACTIONS = (
    "bridge_status",
    "bridge_start",
    "bridge_stop",
    "bridge_restart",
    "tunnel_status",
    "tunnel_start",
    "tunnel_stop",
    "tunnel_restart",
)
TUNNEL_BINARY_ARGUMENT = (
    "--tunnel-client-bin D:/agentstart/study/.tools/tunnel-client/bin/tunnel-client.exe"
)


def test_agent_uses_cli_bootstrap_and_does_not_require_manager_mcp() -> None:
    config = tomllib.loads(AGENT_CONFIG.read_text(encoding="utf-8"))
    instructions = config["developer_instructions"]

    assert config["mcp_servers"]["bridge-manager"]["required"] is False
    for action in LIFECYCLE_ACTIONS[:4]:
        assert f"codex-chatgpt-bridge-manager action {action}" in instructions
    for action in LIFECYCLE_ACTIONS[4:]:
        assert (
            f"codex-chatgpt-bridge-manager {TUNNEL_BINARY_ARGUMENT} action {action}"
            in instructions
        )
    assert "Manager MCP “Session terminated”" in instructions
    assert "Bridge v2" in instructions

    assert instructions.index("call tunnel_stop, then bridge_stop") < instructions.index(
        "For “重启 bridge 和 tunnel”"
    )
    restart = instructions[instructions.index("For “重启 bridge 和 tunnel”") :]
    assert restart.index("tunnel_stop") < restart.index("bridge_restart")
    assert restart.index("bridge_restart") < restart.index("tunnel_start")


@pytest.mark.parametrize("action", LIFECYCLE_ACTIONS)
def test_manager_cli_accepts_structured_lifecycle_action(
    action: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import codex_chatgpt_bridge.manager.cli as cli

    captured: list[str] = []

    class FakeAgent:
        def __init__(self, manager: object) -> None:
            assert manager == "manager"

        def submit(self, request):
            captured.append(request.action)
            return ManagerResponse(status="ok", action=request.action, data={"verified": True})

    monkeypatch.setattr(cli, "TunnelManager", lambda *args, **kwargs: "tunnel")
    monkeypatch.setattr(cli, "BridgeManager", lambda *args, **kwargs: "manager")
    monkeypatch.setattr(cli, "ManagerAgent", FakeAgent)
    monkeypatch.setattr(
        sys,
        "argv",
        ["codex-chatgpt-bridge-manager", "action", action],
    )

    cli.main()

    assert captured == [action]
    assert '"status": "ok"' in capsys.readouterr().out


def test_manager_cli_reuses_sibling_runtime_key_file_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import codex_chatgpt_bridge.manager.cli as cli

    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    runtime_key_path = tmp_path / "tunnel-runtime.key"
    runtime_key_path.write_text("test-only-placeholder", encoding="utf-8")
    captured: dict[str, object] = {}

    class FakeAgent:
        def __init__(self, manager: object) -> None:
            assert manager == "manager"

        def submit(self, request):
            return ManagerResponse(status="ok", action=request.action, data={})

    def fake_tunnel(alias: str, **kwargs: object) -> str:
        captured["alias"] = alias
        captured.update(kwargs)
        return "tunnel"

    monkeypatch.setattr(cli, "TunnelManager", fake_tunnel)
    monkeypatch.setattr(cli, "BridgeManager", lambda *args, **kwargs: "manager")
    monkeypatch.setattr(cli, "ManagerAgent", FakeAgent)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "codex-chatgpt-bridge-manager",
            "--config",
            str(config_path),
            "action",
            "tunnel_status",
        ],
    )

    cli.main()

    assert captured["runtime_api_key"] == f"file:{runtime_key_path.resolve()}"
