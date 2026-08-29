"""Read-only Bridge session discovery and safe Codex Desktop opening."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from ..codex_sessions import CodexSessionRecord, CodexSessionStore, default_session_store_path
from .models import BridgeSessionSummary
from .redaction import redact_text


class SessionError(RuntimeError):
    """Session lookup or Desktop open failed closed."""


def _uuid(value: str) -> str:
    try:
        return str(UUID(value.strip()))
    except (ValueError, AttributeError) as exc:
        raise SessionError("session id must be a canonical UUID") from exc


def _default_open(uri: str) -> None:
    if os.name != "nt" or not hasattr(os, "startfile"):
        raise SessionError("Codex Desktop deep links are supported by this Manager only on Windows")
    os.startfile(uri)  # type: ignore[attr-defined]


class SessionManager:
    """Project the existing Bridge session store without creating another index."""

    def __init__(
        self,
        config_path: Path,
        *,
        session_store_path: Path | None = None,
        opener: Callable[[str], None] | None = None,
    ) -> None:
        self.store = CodexSessionStore(
            session_store_path or default_session_store_path(config_path.resolve(strict=False))
        )
        self._opener = opener or _default_open

    def list(self) -> list[BridgeSessionSummary]:
        """List safe summaries in the store's newest-update-first order."""

        return [self._summary(record) for record in self.store.list()]

    def status(self, identifier: str) -> BridgeSessionSummary:
        """Resolve only a validated Bridge or Codex UUID from the authoritative store."""

        validated = _uuid(identifier)
        try:
            record = self.store.resolve(validated)
        except KeyError as exc:
            raise SessionError(f"unknown Bridge session: {validated}") from exc
        return self._summary(record)

    def open_recent(self) -> BridgeSessionSummary:
        """Open the newest-updated record that contains a valid Codex session id."""

        for record in self.store.list():
            if not record.codex_session_id:
                continue
            try:
                codex_id = _uuid(record.codex_session_id)
            except SessionError:
                continue
            self._opener(f"codex://threads/{codex_id}")
            return self._summary(record)
        raise SessionError("no Bridge session has a valid codex_session_id")

    def open(self, identifier: str) -> BridgeSessionSummary:
        """Resolve a validated Bridge/Codex id, then open its validated Codex id."""

        validated = _uuid(identifier)
        try:
            record = self.store.resolve(validated)
        except KeyError as exc:
            raise SessionError(f"unknown Bridge session: {validated}") from exc
        if not record.codex_session_id:
            raise SessionError(f"Bridge session has no codex_session_id: {validated}")
        codex_id = _uuid(record.codex_session_id)
        self._opener(f"codex://threads/{codex_id}")
        return self._summary(record)

    @staticmethod
    def _summary(record: CodexSessionRecord) -> BridgeSessionSummary:
        return BridgeSessionSummary(
            created_at=record.created_at,
            updated_at=record.updated_at,
            bridge_session_id=record.bridge_session_id,
            codex_session_id=record.codex_session_id,
            status=record.status,
            cwd=record.cwd,
            model_provenance={
                "requested": {
                    "model": record.requested_model,
                    "reasoning_effort": record.requested_reasoning_effort,
                },
                "local_resolved": {
                    "model": record.local_resolved_model,
                    "reasoning_effort": record.local_resolved_reasoning_effort,
                    "source": record.local_resolved_source,
                },
                "provider_reported": {
                    "model": record.provider_reported_model,
                    "source": record.provider_reported_source,
                },
                "effective": {
                    "model": record.effective_model,
                    "reasoning_effort": record.effective_reasoning_effort,
                    "verification": record.effective_verification,
                },
            },
            final_message_summary=redact_text(
                record.final_message or record.last_final_message, limit=240
            ),
        )
