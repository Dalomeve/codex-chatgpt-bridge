from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

from codex_chatgpt_bridge.codex_sessions import CodexSessionRecord, CodexSessionStore
from codex_chatgpt_bridge.config import BridgeConfig, add_grant, save_config
from codex_chatgpt_bridge.manager.grants import GrantRepository
from codex_chatgpt_bridge.manager.mcp_server import (
    TOOL_SPECS,
    ManagerMcpAdapter,
    ManagerMcpServer,
)
from codex_chatgpt_bridge.manager.service import BridgeManager
from codex_chatgpt_bridge.manager.sessions import SessionManager

BRIDGE_ID = "11111111-1111-4111-8111-111111111111"
CODEX_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class FakeProcesses:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def status(self) -> dict[str, object]:
        self.calls.append("status")
        return {"running": False, "pid": None}

    def start(self) -> dict[str, object]:
        self.calls.append("start")
        return {"running": True, "pid": 123}

    def stop(self) -> dict[str, object]:
        self.calls.append("stop")
        return {"running": False, "stopped": True}

    def restart(self) -> dict[str, object]:
        self.calls.append("restart")
        return {"running": True, "pid": 124}


class FakeTunnel:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def status(self) -> dict[str, object]:
        self.calls.append("status")
        return {"running": False, "healthy": False}

    def start(self) -> dict[str, object]:
        self.calls.append("start")
        return {"running": True, "healthy": True}

    def stop(self) -> dict[str, object]:
        self.calls.append("stop")
        return {"running": False, "stopped": True}

    def restart(self) -> dict[str, object]:
        self.calls.append("restart")
        return {"running": True, "healthy": True}


def _config(config_path: Path, *, grant_path: Path | None = None) -> None:
    config = BridgeConfig(auth_token="auth-secret", connector_secret="connector-secret")
    if grant_path is not None:
        config = add_grant(
            config,
            path=grant_path,
            name="study",
            read=True,
            write=False,
            execute=True,
        )
    save_config(config, config_path)


def _adapter(
    config_path: Path,
    *,
    sessions: SessionManager | None = None,
    processes: FakeProcesses | None = None,
    tunnel: FakeTunnel | None = None,
) -> ManagerMcpAdapter:
    manager = BridgeManager(
        config_path,
        sessions=sessions or SessionManager(config_path, opener=lambda _: None),
        processes=processes or FakeProcesses(),  # type: ignore[arg-type]
        tunnel=tunnel or FakeTunnel(),  # type: ignore[arg-type]
    )
    return ManagerMcpAdapter(manager)


def _data(result: dict[str, object]) -> dict[str, object]:
    assert "isError" not in result, result
    data = result["structuredContent"]
    assert isinstance(data, dict)
    return data


def test_fixed_mcp_tools_call_existing_manager_service(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config(config_path)
    processes = FakeProcesses()
    tunnel = FakeTunnel()
    adapter = _adapter(config_path, processes=processes, tunnel=tunnel)

    status = _data(adapter.call_tool("get_bridge_status"))
    started = _data(adapter.call_tool("manage_bridge", {"action": "start"}))
    tunnel_status = _data(adapter.call_tool("manage_tunnel", {"action": "status"}))

    assert status["process"] == {"running": False, "pid": None}
    assert started == {"running": True, "pid": 123}
    assert tunnel_status == {"running": False, "healthy": False}
    assert processes.calls == ["status", "start"]
    assert tunnel.calls == ["status"]
    assert {tool["name"] for tool in TOOL_SPECS} == {
        "get_bridge_status",
        "manage_bridge",
        "manage_tunnel",
        "list_workspace_grants",
        "plan_grant_change",
        "apply_grant_change",
        "list_sessions",
        "get_session",
        "open_bridge_session",
        "get_manager_status",
    }


def test_new_grant_plan_is_read_only_and_does_not_mutate(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    paper = tmp_path / "paper"
    _config(config_path)
    adapter = _adapter(config_path)

    plan = _data(
        adapter.call_tool(
            "plan_grant_change", {"operation": "add", "path": str(paper)}
        )
    )

    assert plan["current"] is None
    assert plan["desired"] == {
        "path": str(paper.resolve()),
        "name": None,
        "read": True,
        "write": False,
        "execute": False,
    }
    assert plan["requires_confirmation"] is False
    assert GrantRepository(config_path).list() == []

    applied = _data(
        adapter.call_tool("apply_grant_change", {"plan_id": plan["plan_id"]})  # type: ignore[dict-item]
    )
    grant = GrantRepository(config_path).resolve(str(paper))
    assert applied["applied"] is True
    assert (grant.read, grant.write, grant.execute) == (True, False, False)


def test_privilege_increase_requires_explicit_one_shot_confirmation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    study = tmp_path / "study"
    _config(config_path, grant_path=study)
    adapter = _adapter(config_path)

    plan = _data(
        adapter.call_tool(
            "plan_grant_change",
            {"operation": "modify", "path": "study", "write": True},
        )
    )

    assert plan["requires_confirmation"] is True
    assert plan["current"] == {
        "path": str(study.resolve()),
        "name": "study",
        "read": True,
        "write": False,
        "execute": True,
    }
    assert plan["delta"] == {"increases": ["write: false -> true"], "decreases": []}
    assert GrantRepository(config_path).resolve("study").write is False

    unconfirmed = adapter.call_tool(
        "apply_grant_change", {"plan_id": plan["plan_id"], "confirmation": "继续"}
    )
    assert unconfirmed["isError"] is True
    assert GrantRepository(config_path).resolve("study").write is False

    confirmed = _data(
        adapter.call_tool(
            "apply_grant_change", {"plan_id": plan["plan_id"], "confirmation": "确认"}
        )
    )
    replay = adapter.call_tool(
        "apply_grant_change", {"plan_id": plan["plan_id"], "confirmation": "确认"}
    )
    assert confirmed["applied"] is True
    assert GrantRepository(config_path).resolve("study").write is True
    assert replay["isError"] is True


def test_stale_grant_plan_is_consumed_and_requires_replan(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config(config_path, grant_path=tmp_path / "study")
    adapter = _adapter(config_path)
    plan = _data(
        adapter.call_tool(
            "plan_grant_change",
            {"operation": "modify", "path": "study", "write": True},
        )
    )

    repository = GrantRepository(config_path)
    repository.apply(repository.plan_modify("study", read=False))

    stale = adapter.call_tool(
        "apply_grant_change", {"plan_id": plan["plan_id"], "confirmation": "允许"}
    )
    replay = adapter.call_tool(
        "apply_grant_change", {"plan_id": plan["plan_id"], "confirmation": "允许"}
    )
    current = GrantRepository(config_path).resolve("study")
    assert stale["isError"] is True
    assert "stale grant plan" in stale["structuredContent"]["error"]  # type: ignore[index]
    assert replay["isError"] is True
    assert "already-consumed" in replay["structuredContent"]["error"]  # type: ignore[index]
    assert current.read is False
    assert current.write is False


def test_recent_session_opens_and_invalid_id_is_rejected(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    store_path = tmp_path / "sessions.json"
    _config(config_path)
    CodexSessionStore(store_path).upsert(
        CodexSessionRecord(
            bridge_session_id=BRIDGE_ID,
            codex_session_id=CODEX_ID,
            cwd=str(tmp_path),
            created_at="2026-08-29T01:00:00Z",
            updated_at="2026-08-29T02:00:00Z",
        )
    )
    opened: list[str] = []
    sessions = SessionManager(config_path, session_store_path=store_path, opener=opened.append)
    adapter = _adapter(config_path, sessions=sessions)

    recent = _data(adapter.call_tool("open_bridge_session", {"selector": "recent"}))
    invalid = adapter.call_tool(
        "open_bridge_session", {"selector": f"{BRIDGE_ID};Start-Process calc"}
    )

    assert recent["opened"]["bridge_session_id"] == BRIDGE_ID  # type: ignore[index]
    assert opened == [f"codex://threads/{CODEX_ID}"]
    assert invalid["isError"] is True
    assert opened == [f"codex://threads/{CODEX_ID}"]


def test_stdio_json_rpc_lists_and_calls_typed_tools(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config(config_path)
    server = ManagerMcpServer(_adapter(config_path))
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_workspace_grants", "arguments": {}},
        },
    ]
    input_stream = StringIO("".join(json.dumps(item) + "\n" for item in requests))
    output_stream = StringIO()

    server.serve(input_stream, output_stream)

    responses = [json.loads(line) for line in output_stream.getvalue().splitlines()]
    assert [response["id"] for response in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
    assert len(responses[1]["result"]["tools"]) == 10
    assert responses[2]["result"]["structuredContent"] == {"grants": []}
