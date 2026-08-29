"""Deterministic policy/executor facade for Bridge Manager actions."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import load_config
from .grants import GrantChange, GrantRepository
from .models import ConfirmationRequest, ManagementAction
from .processes import BridgeProcessManager
from .sessions import SessionManager
from .tunnel import TunnelManager


class ManagerError(RuntimeError):
    """A structured Manager action is invalid or could not be completed."""


@dataclass(frozen=True)
class PlannedAction:
    action: ManagementAction
    grant_change: GrantChange | None = None
    confirmation: ConfirmationRequest | None = None


class BridgeManager:
    """Map typed actions onto deterministic, independently testable operators."""

    def __init__(
        self,
        config_path: Path,
        *,
        tunnel_alias: str = "codex-chatgpt-bridge",
        grants: GrantRepository | None = None,
        sessions: SessionManager | None = None,
        processes: BridgeProcessManager | None = None,
        tunnel: TunnelManager | None = None,
    ) -> None:
        self.config_path = config_path.resolve(strict=False)
        self.grants = grants or GrantRepository(self.config_path)
        self.sessions = sessions or SessionManager(self.config_path)
        self.processes = processes or BridgeProcessManager(self.config_path)
        self.tunnel = tunnel or TunnelManager(tunnel_alias)

    def plan(self, action: ManagementAction) -> PlannedAction:
        """Compute live privilege deltas before any grant mutation."""

        args = action.arguments
        change: GrantChange | None = None
        if action.action == "grant_add":
            change = self.grants.plan_add(
                self._string(args, "path"),
                name=self._optional_string(args, "name"),
                read=self._optional_bool(args, "read", True),
                write=self._optional_bool(args, "write", False),
                execute=self._optional_bool(args, "execute", False),
            )
        elif action.action == "grant_modify":
            change = self.grants.plan_modify(
                self._string(args, "path"),
                new_path=self._optional_string(args, "new_path"),
                name=self._optional_string(args, "name"),
                read=self._nullable_bool(args, "read"),
                write=self._nullable_bool(args, "write"),
                execute=self._nullable_bool(args, "execute"),
            )
        elif action.action == "grant_revoke":
            change = self.grants.plan_revoke(self._string(args, "path"))
        if change is None or not change.delta.requires_confirmation:
            return PlannedAction(action=action, grant_change=change)
        request = ConfirmationRequest(
            request_id=str(uuid4()),
            requested_action=action.action,
            canonical_path=change.canonical_path,
            current=change.old,
            desired=change.new,
            increases=change.delta.increases,
            decreases=change.delta.decreases,
            prompt=self._confirmation_prompt(change),
        )
        return PlannedAction(action=action, grant_change=change, confirmation=request)

    def execute(self, planned: PlannedAction) -> dict[str, Any]:
        """Execute exactly the plan; grant adapters revalidate source state again."""

        name = planned.action.action
        args = planned.action.arguments
        if name in {"grant_add", "grant_modify", "grant_revoke"}:
            if planned.grant_change is None:
                raise ManagerError("grant action has no deterministic change plan")
            result = self.grants.apply(planned.grant_change)
            return {
                "grant": result.model_dump(mode="json") if result else None,
                "removed": result is None,
                "delta": planned.grant_change.delta.model_dump(mode="json"),
            }
        if name == "grant_list":
            return {"grants": [item.model_dump(mode="json") for item in self.grants.list()]}
        if name == "bridge_status":
            return self._bridge_status()
        if name == "bridge_start":
            return self.processes.start()
        if name == "bridge_stop":
            return self.processes.stop()
        if name == "bridge_restart":
            return self.processes.restart()
        if name == "tunnel_status":
            return self.tunnel.status()
        if name == "tunnel_start":
            return self.tunnel.start()
        if name == "tunnel_stop":
            return self.tunnel.stop()
        if name == "tunnel_restart":
            return self.tunnel.restart()
        if name == "session_list":
            return {"sessions": [item.model_dump(mode="json") for item in self.sessions.list()]}
        if name == "session_status":
            result = self.sessions.status(self._string(args, "session_id"))
            return {"session": result.model_dump(mode="json")}
        if name == "open_recent_bridge_session":
            result = self.sessions.open_recent()
            return {"opened": result.model_dump(mode="json")}
        if name == "open_bridge_session":
            result = self.sessions.open(self._string(args, "session_id"))
            return {"opened": result.model_dump(mode="json")}
        if name == "security_status":
            return self._security_status()
        if name == "model_status":
            return self._model_status()
        raise ManagerError(f"unsupported management action: {name}")

    def _bridge_status(self) -> dict[str, Any]:
        config = load_config(self.config_path)
        return {
            "process": self.processes.status(),
            "host": config.host,
            "port": config.port,
            "trust_mode": config.trust_mode,
            "tool_profile": config.tool_profile,
            "codex_tasks_enabled": config.enable_codex_tasks,
            "grant_count": len(config.grants),
        }

    def _security_status(self) -> dict[str, Any]:
        config = load_config(self.config_path)
        return {
            "trust_mode": config.trust_mode,
            "tool_profile": config.tool_profile,
            "codex_tasks_enabled": config.enable_codex_tasks,
            "grants": [item.model_dump(mode="json") for item in self.grants.list()],
            "auth_token": "configured" if config.auth_token else "missing",
            "connector_secret": "configured" if config.connector_secret else "missing",
        }

    def _model_status(self) -> dict[str, Any]:
        config = load_config(self.config_path)
        models = [
            {
                "model": model.model,
                "reasoning_efforts": model.reasoning_efforts,
                "routing_hint": model.routing_hint,
            }
            for model in config.model_selection.models
        ]
        sessions = self.sessions.list()
        latest_provenance = sessions[0].model_provenance if sessions else None
        return {
            "policy_valid": config.model_selection_config_valid,
            "policy_error": config.model_selection_config_error,
            "allowed_models": config.model_selection.allowed_models,
            "models": models,
            "latest_session_provenance": latest_provenance,
        }

    @staticmethod
    def _confirmation_prompt(change: GrantChange) -> str:
        current = change.old.model_dump(mode="json") if change.old else None
        desired = change.new.model_dump(mode="json") if change.new else None
        increases = "; ".join(change.delta.increases)
        return (
            f"当前权限: {current}\n拟修改为: {desired}\n变化: {increases}\n"
            "这属于权限提升。是否明确授权此次具体权限提升？"
        )

    @staticmethod
    def _string(arguments: dict[str, Any], key: str) -> str:
        value = arguments.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ManagerError(f"{key} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _optional_string(arguments: dict[str, Any], key: str) -> str | None:
        value = arguments.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ManagerError(f"{key} must be a string")
        return value.strip() or None

    @staticmethod
    def _optional_bool(arguments: dict[str, Any], key: str, default: bool) -> bool:
        value = arguments.get(key, default)
        if not isinstance(value, bool):
            raise ManagerError(f"{key} must be a boolean")
        return value

    @staticmethod
    def _nullable_bool(arguments: dict[str, Any], key: str) -> bool | None:
        value = arguments.get(key)
        if value is not None and not isinstance(value, bool):
            raise ManagerError(f"{key} must be a boolean")
        return value
