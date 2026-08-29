"""Typed stdio MCP adapter for the deterministic Bridge Manager service."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO
from uuid import uuid4

from ..config import default_config_path
from .models import ManagementAction
from .redaction import redact_text
from .service import BridgeManager, PlannedAction
from .tunnel import TunnelManager

_CONFIRMATIONS = {"是", "允许", "确认", "授权", "yes", "confirm", "allow", "authorize"}
_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_NO_ARGUMENTS: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _object_schema(
    properties: dict[str, Any], required: tuple[str, ...] = ()
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "get_bridge_status",
        "description": "Read the current Bridge process and policy status.",
        "inputSchema": _NO_ARGUMENTS,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "manage_bridge",
        "description": "Start, stop, or restart the Bridge through Bridge Manager.",
        "inputSchema": _object_schema(
            {"action": {"type": "string", "enum": ["start", "stop", "restart"]}},
            ("action",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "manage_tunnel",
        "description": "Read or manage the preconfigured Tunnel runtime.",
        "inputSchema": _object_schema(
            {
                "action": {
                    "type": "string",
                    "enum": ["status", "start", "stop", "restart"],
                }
            },
            ("action",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "list_workspace_grants",
        "description": "List Bridge workspace grants without exposing other config values.",
        "inputSchema": _NO_ARGUMENTS,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "plan_grant_change",
        "description": (
            "Plan an add, modify, or revoke without changing config. New grants default to "
            "read=true, write=false, execute=false."
        ),
        "inputSchema": _object_schema(
            {
                "operation": {"type": "string", "enum": ["add", "modify", "revoke"]},
                "path": {"type": "string", "minLength": 1},
                "new_path": {"type": "string", "minLength": 1},
                "name": {"type": "string"},
                "read": {"type": "boolean"},
                "write": {"type": "boolean"},
                "execute": {"type": "boolean"},
            },
            ("operation", "path"),
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "apply_grant_change",
        "description": (
            "Apply one exact, unexpired grant plan. Privilege increases require the user's "
            "explicit confirmation reply; never invent or infer it."
        ),
        "inputSchema": _object_schema(
            {
                "plan_id": {"type": "string", "minLength": 1},
                "confirmation": {"type": "string"},
            },
            ("plan_id",),
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "list_sessions",
        "description": "List sessions from the existing Bridge session store.",
        "inputSchema": _NO_ARGUMENTS,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_session",
        "description": "Get one Bridge session by Bridge or Codex UUID.",
        "inputSchema": _object_schema(
            {"session_id": {"type": "string", "minLength": 1}}, ("session_id",)
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "open_bridge_session",
        "description": (
            "Open a Bridge-created Codex Desktop thread. Use selector='recent' for the newest "
            "openable session, or pass a Bridge/Codex UUID."
        ),
        "inputSchema": _object_schema(
            {"selector": {"type": "string", "minLength": 1}}, ("selector",)
        ),
        "annotations": {"readOnlyHint": False, "openWorldHint": False},
    },
    {
        "name": "get_manager_status",
        "description": "Read Manager security/model status and pending-plan metadata.",
        "inputSchema": _NO_ARGUMENTS,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
)

_TOOL_NAMES = {tool["name"] for tool in TOOL_SPECS}


@dataclass(frozen=True)
class _StoredGrantPlan:
    planned: PlannedAction
    expires_at_monotonic: float
    expires_at: str


class ManagerMcpAdapter:
    """Expose fixed typed operations while retaining Manager v1 as policy/executor."""

    def __init__(self, manager: BridgeManager, *, plan_ttl_seconds: float = 600.0) -> None:
        if plan_ttl_seconds <= 0:
            raise ValueError("plan_ttl_seconds must be positive")
        self.manager = manager
        self.plan_ttl_seconds = plan_ttl_seconds
        self._grant_plans: dict[str, _StoredGrantPlan] = {}

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call one fixed tool and return an MCP tools/call result."""

        args = arguments or {}
        try:
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            data = self._dispatch(name, args)
            return _tool_result(data)
        except Exception as exc:
            return _tool_result({"error": redact_text(str(exc))}, is_error=True)

    def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in _TOOL_NAMES:
            raise ValueError(f"unknown Manager MCP tool: {name}")
        if name == "get_bridge_status":
            self._no_arguments(args)
            return self._execute("bridge_status")
        if name == "manage_bridge":
            self._only(args, {"action"})
            action = self._enum(args, "action", {"start", "stop", "restart"})
            return self._execute(f"bridge_{action}")
        if name == "manage_tunnel":
            self._only(args, {"action"})
            action = self._enum(args, "action", {"status", "start", "stop", "restart"})
            return self._execute(f"tunnel_{action}")
        if name == "list_workspace_grants":
            self._no_arguments(args)
            return self._execute("grant_list")
        if name == "plan_grant_change":
            return self._plan_grant_change(args)
        if name == "apply_grant_change":
            return self._apply_grant_change(args)
        if name == "list_sessions":
            self._no_arguments(args)
            return self._execute("session_list")
        if name == "get_session":
            self._only(args, {"session_id"})
            return self._execute("session_status", session_id=self._string(args, "session_id"))
        if name == "open_bridge_session":
            self._only(args, {"selector"})
            selector = self._string(args, "selector")
            if selector.casefold() == "recent":
                return self._execute("open_recent_bridge_session")
            return self._execute("open_bridge_session", session_id=selector)
        if name == "get_manager_status":
            self._no_arguments(args)
            self._discard_expired()
            return {
                "security": self._execute("security_status"),
                "models": self._execute("model_status"),
                "pending_grant_plans": len(self._grant_plans),
                "grant_plan_ttl_seconds": self.plan_ttl_seconds,
            }
        raise AssertionError("tool name guard is exhaustive")  # pragma: no cover

    def _plan_grant_change(self, args: dict[str, Any]) -> dict[str, Any]:
        allowed = {"operation", "path", "new_path", "name", "read", "write", "execute"}
        self._only(args, allowed)
        operation = self._enum(args, "operation", {"add", "modify", "revoke"})
        action_arguments: dict[str, Any] = {"path": self._string(args, "path")}
        permitted = {
            "add": {"name", "read", "write", "execute"},
            "modify": {"new_path", "name", "read", "write", "execute"},
            "revoke": set(),
        }[operation]
        unexpected = (set(args) - {"operation", "path"}) - permitted
        if unexpected:
            joined = ", ".join(sorted(unexpected))
            raise ValueError(f"{operation} does not accept: {joined}")
        for key in permitted:
            if key not in args:
                continue
            value = args[key]
            if key in {"read", "write", "execute"}:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be a boolean")
            elif not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            action_arguments[key] = value

        planned = self.manager.plan(
            ManagementAction(action=f"grant_{operation}", arguments=action_arguments)  # type: ignore[arg-type]
        )
        if planned.grant_change is None:  # pragma: no cover - service invariant
            raise RuntimeError("Manager returned a grant plan without a grant change")

        self._discard_expired()
        plan_id = planned.confirmation.request_id if planned.confirmation else str(uuid4())
        expires_at = datetime.now(UTC) + timedelta(seconds=self.plan_ttl_seconds)
        self._grant_plans[plan_id] = _StoredGrantPlan(
            planned=planned,
            expires_at_monotonic=time.monotonic() + self.plan_ttl_seconds,
            expires_at=expires_at.isoformat(),
        )
        change = planned.grant_change
        return {
            "plan_id": plan_id,
            "operation": change.action,
            "path": change.canonical_path,
            "current": change.old.model_dump(mode="json") if change.old else None,
            "desired": change.new.model_dump(mode="json") if change.new else None,
            "delta": change.delta.model_dump(mode="json"),
            "requires_confirmation": planned.confirmation is not None,
            "confirmation_prompt": (
                planned.confirmation.prompt if planned.confirmation is not None else None
            ),
            "expires_at": expires_at.isoformat(),
        }

    def _apply_grant_change(self, args: dict[str, Any]) -> dict[str, Any]:
        self._only(args, {"plan_id", "confirmation"})
        plan_id = self._string(args, "plan_id")
        self._discard_expired()
        stored = self._grant_plans.get(plan_id)
        if stored is None:
            raise ValueError("unknown, expired, or already-consumed grant plan; plan again")
        if stored.planned.confirmation is not None:
            confirmation = args.get("confirmation")
            if (
                not isinstance(confirmation, str)
                or confirmation.strip().casefold() not in _CONFIRMATIONS
            ):
                raise ValueError(
                    "explicit user confirmation required; pass the user's exact confirmation reply"
                )

        # Consume before executing so a successful confirmation, stale plan, or executor failure
        # cannot be replayed as an authorization token.
        del self._grant_plans[plan_id]
        result = self.manager.execute(stored.planned)
        return {"plan_id": plan_id, "applied": True, **result}

    def _execute(self, action: str, **arguments: Any) -> dict[str, Any]:
        planned = self.manager.plan(
            ManagementAction(action=action, arguments=arguments)  # type: ignore[arg-type]
        )
        if planned.confirmation is not None:
            raise RuntimeError("grant escalation must use plan_grant_change and apply_grant_change")
        return self.manager.execute(planned)

    def _discard_expired(self) -> None:
        now = time.monotonic()
        expired = [
            plan_id
            for plan_id, stored in self._grant_plans.items()
            if stored.expires_at_monotonic <= now
        ]
        for plan_id in expired:
            del self._grant_plans[plan_id]

    @staticmethod
    def _no_arguments(args: dict[str, Any]) -> None:
        if args:
            raise ValueError("this tool does not accept arguments")

    @staticmethod
    def _only(args: dict[str, Any], allowed: set[str]) -> None:
        unexpected = set(args) - allowed
        if unexpected:
            joined = ", ".join(sorted(unexpected))
            raise ValueError(f"unexpected tool arguments: {joined}")

    @staticmethod
    def _string(args: dict[str, Any], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
        return value.strip()

    @classmethod
    def _enum(cls, args: dict[str, Any], key: str, allowed: set[str]) -> str:
        value = cls._string(args, key).casefold()
        if value not in allowed:
            choices = ", ".join(sorted(allowed))
            raise ValueError(f"{key} must be one of: {choices}")
        return value


class ManagerMcpServer:
    """Minimal JSON-RPC/MCP stdio server with no non-Manager execution surface."""

    def __init__(self, adapter: ManagerMcpAdapter) -> None:
        self.adapter = adapter

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "invalid JSON-RPC request")
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str):
            return _rpc_error(request_id, -32600, "request method must be a string")
        if "id" not in message:
            return None
        try:
            if method == "initialize":
                params = message.get("params") or {}
                if not isinstance(params, dict):
                    raise ValueError("initialize params must be an object")
                requested = params.get("protocolVersion")
                protocol = requested if requested in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0]
                result = {
                    "protocolVersion": protocol,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "codex-chatgpt-bridge-manager",
                        "version": "0.1.0",
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(TOOL_SPECS)}
            elif method == "tools/call":
                params = message.get("params") or {}
                if not isinstance(params, dict):
                    raise ValueError("tools/call params must be an object")
                name = params.get("name")
                arguments = params.get("arguments", {})
                if not isinstance(name, str) or not name:
                    raise ValueError("tools/call name must be a non-empty string")
                if not isinstance(arguments, dict):
                    raise ValueError("tools/call arguments must be an object")
                result = self.adapter.call_tool(name, arguments)
            else:
                return _rpc_error(request_id, -32601, f"method not found: {method}")
        except ValueError as exc:
            return _rpc_error(request_id, -32602, redact_text(str(exc)))
        except Exception as exc:  # pragma: no cover - fail-closed protocol guard
            return _rpc_error(request_id, -32603, redact_text(str(exc)))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, input_stream: TextIO, output_stream: TextIO) -> None:
        """Serve newline-delimited JSON-RPC until stdin closes."""

        for raw_line in input_stream:
            if not raw_line.strip():
                continue
            try:
                message = json.loads(raw_line)
                response = self.handle_message(message)
            except json.JSONDecodeError as exc:
                response = _rpc_error(None, -32700, f"parse error: {exc.msg}")
            if response is None:
                continue
            output_stream.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")))
            output_stream.write("\n")
            output_stream.flush()


def _tool_result(data: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(data, ensure_ascii=False, indent=2),
            }
        ],
        "structuredContent": data,
    }
    if is_error:
        result["isError"] = True
    return result


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="codex-chatgpt-bridge-manager-mcp",
        description="Typed stdio MCP adapter for Bridge Manager v1.",
    )
    parser.add_argument("--config", type=Path, default=default_config_path())
    parser.add_argument("--tunnel-alias", default="codex-chatgpt-bridge")
    parser.add_argument("--tunnel-client-bin", default=None)
    parser.add_argument("--grant-plan-ttl", type=float, default=600.0)
    args = parser.parse_args()

    tunnel = TunnelManager(args.tunnel_alias, binary=args.tunnel_client_bin)
    manager = BridgeManager(args.config, tunnel_alias=args.tunnel_alias, tunnel=tunnel)
    adapter = ManagerMcpAdapter(manager, plan_ttl_seconds=args.grant_plan_ttl)
    ManagerMcpServer(adapter).serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
