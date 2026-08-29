"""Typed Bridge Manager actions, states, and confirmation records."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ActionName = Literal[
    "bridge_status",
    "bridge_start",
    "bridge_stop",
    "bridge_restart",
    "tunnel_status",
    "tunnel_start",
    "tunnel_stop",
    "tunnel_restart",
    "grant_list",
    "grant_add",
    "grant_modify",
    "grant_revoke",
    "session_list",
    "session_status",
    "open_recent_bridge_session",
    "open_bridge_session",
    "model_status",
    "security_status",
]
ACTION_NAMES = set(ActionName.__args__)


class FrozenModel(BaseModel):
    """Strict immutable value object."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class GrantState(FrozenModel):
    """Canonical state for one Bridge workspace grant."""

    path: str
    name: str | None = None
    read: bool = True
    write: bool = False
    execute: bool = False


class PrivilegeDelta(FrozenModel):
    """Security classification for an exact grant transition."""

    increases: tuple[str, ...] = ()
    decreases: tuple[str, ...] = ()

    @property
    def requires_confirmation(self) -> bool:
        return bool(self.increases)


class GrantChange(FrozenModel):
    """A state-bound deterministic grant mutation plan."""

    action: Literal["add", "modify", "revoke"]
    source_digest: str
    old: GrantState | None
    new: GrantState | None
    delta: PrivilegeDelta

    @property
    def canonical_path(self) -> str:
        state = self.new or self.old
        if state is None:  # pragma: no cover - model invariant
            raise RuntimeError("grant change has no path")
        return state.path


class ConfirmationRequest(FrozenModel):
    """One-shot request bound to an exact privilege-changing plan."""

    request_id: str
    requested_action: ActionName
    canonical_path: str
    current: GrantState | None
    desired: GrantState | None
    increases: tuple[str, ...]
    decreases: tuple[str, ...]
    prompt: str


class ManagementAction(FrozenModel):
    """Structured action emitted by the natural-language adapter."""

    action: ActionName
    arguments: dict[str, Any] = Field(default_factory=dict)


class ManagerResponse(FrozenModel):
    """Safe, serializable response from the Manager agent."""

    status: Literal["ok", "confirmation_required", "rejected", "error"]
    action: ActionName | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    confirmation: ConfirmationRequest | None = None
    message: str | None = None


class BridgeSessionSummary(FrozenModel):
    """Safe projection of one Bridge session record."""

    created_at: str
    updated_at: str
    bridge_session_id: str
    codex_session_id: str | None
    status: str
    cwd: str
    model_provenance: dict[str, Any]
    final_message_summary: str
