from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, save_config
from codex_chatgpt_bridge.manager.processes import (
    BridgeProcessManager,
    ProcessError,
    ProcessInfo,
)
from codex_chatgpt_bridge.manager.tunnel import TunnelError, TunnelManager

RUNTIME_KEY_REFERENCE = "file:C:\\Users\\operator\\bridge\\tunnel-runtime.key"


class FakeProcessBackend:
    def __init__(self, listeners: list[ProcessInfo]) -> None:
        self.current = listeners
        self.terminated: list[int] = []

    def listeners(self, port: int) -> list[ProcessInfo]:
        assert port == 8766
        return list(self.current)

    def terminate(self, pid: int, timeout_s: float) -> None:
        self.terminated.append(pid)
        self.current = [item for item in self.current if item.pid != pid]


def _listener(config_path: Path, *, owner: str = "MACHINE\\user") -> ProcessInfo:
    return ProcessInfo(
        pid=1234,
        username=owner,
        executable="C:\\Python\\python.exe",
        cmdline=(
            "C:\\Python\\python.exe",
            "-m",
            "codex_chatgpt_bridge.cli",
            "--config",
            str(config_path.resolve()),
            "run",
        ),
    )


def test_bridge_listener_is_identified_and_only_exact_pid_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    backend = FakeProcessBackend([_listener(config_path)])
    manager = BridgeProcessManager(config_path, backend=backend)
    monkeypatch.setattr(manager, "_health", lambda host, port: True)

    assert manager.status()["state"] == "running"
    assert manager.stop()["state"] == "stopped"
    assert backend.terminated == [1234]


def test_unrelated_python_listener_is_never_killed(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    unrelated = ProcessInfo(
        pid=999,
        username="MACHINE\\user",
        executable="python.exe",
        cmdline=("python.exe", "unrelated_server.py"),
    )
    backend = FakeProcessBackend([unrelated])
    manager = BridgeProcessManager(config_path, backend=backend)

    assert manager.status()["state"] == "conflict"
    with pytest.raises(ProcessError, match="refusing to stop"):
        manager.stop()
    assert backend.terminated == []


def test_start_is_blocked_under_sandbox_identity(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    launched: list[list[str]] = []
    manager = BridgeProcessManager(
        config_path,
        backend=FakeProcessBackend([]),
        identity_provider=lambda: "MACHINE\\CodexSandboxOffline",
        launcher=lambda command, cwd, stdout, stderr: launched.append(command),
    )

    with pytest.raises(ProcessError, match="CodexSandboxOffline"):
        manager.start()
    assert launched == []


def test_running_sandbox_listener_is_reported_and_not_accepted_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    backend = FakeProcessBackend([_listener(config_path, owner="MACHINE\\CodexSandboxOffline")])
    manager = BridgeProcessManager(config_path, backend=backend)
    monkeypatch.setattr(manager, "_health", lambda host, port: True)

    with pytest.raises(ProcessError, match="CodexSandboxOffline"):
        manager.start()


class TunnelRunner:
    def __init__(self, responses: list[subprocess.CompletedProcess[str]]) -> None:
        self.responses = responses
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        return self.responses.pop(0)


def _completed(payload: dict[str, object], returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=json.dumps(payload), stderr=""
    )


def _stopped_tunnel_payload() -> dict[str, object]:
    return {
        "profile_path": "configured",
        "tunnel_id": "tunnel_localtest123",
        "process_running": False,
        "process": {
            "target_kind": "server_url",
            "target_value": "http://127.0.0.1:8766/mcp/local-test-endpoint",
        },
    }


def test_tunnel_start_operates_only_validated_alias_and_verifies_health() -> None:
    runner = TunnelRunner(
        [
            _completed(_stopped_tunnel_payload()),
            _completed({"started": True}),
            _completed(
                {
                    "profile_path": "configured",
                    "process_running": True,
                    "healthy": True,
                    "ready": True,
                }
            ),
        ]
    )
    manager = TunnelManager(
        "codex-chatgpt-bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    result = manager.start()

    assert result["ready"] is True
    assert runner.commands[1] == [
        "tunnel-client.exe",
        "runtimes",
        "connect",
        "--alias",
        "codex-chatgpt-bridge",
        "--tunnel-id",
        "tunnel_localtest123",
        "--mcp-server-url",
        "http://127.0.0.1:8766/mcp/local-test-endpoint",
        "--runtime-api-key",
        RUNTIME_KEY_REFERENCE,
        "--json",
    ]
    assert all("create" not in command and "rm" not in command for command in runner.commands)


def test_tunnel_stop_uses_only_specified_runtime_alias() -> None:
    runner = TunnelRunner(
        [
            _completed(
                {
                    "profile_path": "configured",
                    "process_running": True,
                    "healthy": True,
                    "ready": True,
                }
            ),
            _completed({"stopped": True}),
            _completed({"profile_path": "configured", "process_running": False}),
        ]
    )
    manager = TunnelManager("bridge", binary="tunnel-client.exe", runner=runner)

    result = manager.stop()

    assert result["process_running"] is False
    assert runner.commands[1] == [
        "tunnel-client.exe",
        "runtimes",
        "stop",
        "bridge",
        "--json",
    ]


def test_invalid_tunnel_alias_blocks_command_injection() -> None:
    with pytest.raises(TunnelError, match="unsupported"):
        TunnelManager("bridge; Remove-Item C:\\", binary="tunnel-client.exe")


def test_tunnel_start_failure_is_redacted() -> None:
    runner = TunnelRunner(
        [
            _completed(_stopped_tunnel_payload()),
            subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr="failed target http://127.0.0.1:8766/mcp/abcdefghijklmnop",
            ),
        ]
    )
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    with pytest.raises(TunnelError) as error:
        manager.start()
    assert "abcdefghijklmnop" not in str(error.value)


def test_tunnel_error_redacts_key_value_credentials() -> None:
    runner = TunnelRunner(
        [
            _completed(_stopped_tunnel_payload()),
            subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="runtime_api_key=verysecretvalue"
            ),
        ]
    )
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    with pytest.raises(TunnelError) as error:
        manager.start()
    assert "verysecretvalue" not in str(error.value)


def test_tunnel_structured_failure_returns_only_safe_error_field() -> None:
    runner = TunnelRunner(
        [
            _completed(_stopped_tunnel_payload()),
            subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout=json.dumps(
                    {
                        "command": "tunnel-client run --secret should-not-escape",
                        "error": "runtime failed without credential details",
                    }
                ),
                stderr="",
            ),
        ]
    )
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    with pytest.raises(TunnelError, match="runtime failed without credential details") as error:
        manager.start()
    assert "should-not-escape" not in str(error.value)


def test_tunnel_start_is_blocked_under_sandbox_identity() -> None:
    runner = TunnelRunner([_completed(_stopped_tunnel_payload())])
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\CodexSandboxOffline",
    )

    with pytest.raises(TunnelError, match="CodexSandboxOffline"):
        manager.start()
    assert len(runner.commands) == 1


@pytest.mark.parametrize(
    "target",
    [
        "https://remote.example.com/mcp/not-local",
        "file:///C:/bridge/config.toml",
        "http://127.0.0.1:8766/not-mcp",
        "http://user:pass@127.0.0.1:8766/mcp/secret",
    ],
)
def test_tunnel_start_rejects_non_loopback_or_unsafe_existing_target(target: str) -> None:
    payload = _stopped_tunnel_payload()
    payload["process"] = {"target_kind": "server_url", "target_value": target}
    runner = TunnelRunner([_completed(payload)])
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    with pytest.raises(TunnelError, match="no reusable local MCP server URL"):
        manager.start()
    assert len(runner.commands) == 1


def test_tunnel_start_rejects_missing_or_invalid_existing_tunnel_id() -> None:
    payload = _stopped_tunnel_payload()
    payload["tunnel_id"] = "invalid; Remove-Item C:\\"
    runner = TunnelRunner([_completed(payload)])
    manager = TunnelManager(
        "bridge",
        binary="tunnel-client.exe",
        runtime_api_key=RUNTIME_KEY_REFERENCE,
        runner=runner,
        identity_provider=lambda: "MACHINE\\user",
    )

    with pytest.raises(TunnelError, match="no reusable tunnel id"):
        manager.start()
    assert len(runner.commands) == 1
