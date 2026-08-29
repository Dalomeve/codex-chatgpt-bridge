"""Whitelisted lifecycle adapter for one existing tunnel-client runtime alias."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .processes import current_identity, is_sandbox_identity
from .redaction import redact_text

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class TunnelError(RuntimeError):
    """Tunnel runtime operation failed without exposing raw diagnostics."""


def _safe_error(value: str) -> str:
    return redact_text(value)


def _find_value(payload: Any, key: str) -> Any:
    if isinstance(payload, dict):
        if key in payload:
            return payload[key]
        for value in payload.values():
            found = _find_value(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_value(value, key)
            if found is not None:
                return found
    return None


class TunnelManager:
    """Operate an existing local runtime; never create or alter the remote Tunnel."""

    def __init__(
        self,
        alias: str,
        *,
        binary: str | Path | None = None,
        runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        identity_provider: Callable[[], str] = current_identity,
    ) -> None:
        if not _ALIAS_RE.fullmatch(alias):
            raise TunnelError("Tunnel alias contains unsupported characters")
        self.alias = alias
        self.binary = str(binary) if binary else (shutil.which("tunnel-client") or "tunnel-client")
        self.runner = runner or self._run
        self.identity_provider = identity_provider

    def status(self) -> dict[str, object]:
        completed = self.runner([self.binary, "runtimes", "status", self.alias, "--json"])
        payload: dict[str, Any] = {}
        if completed.stdout.strip():
            try:
                parsed = json.loads(completed.stdout)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}
        if completed.returncode != 0:
            return {
                "alias": self.alias,
                "configured": False,
                "process_running": False,
                "healthy": False,
                "ready": False,
                "error": _safe_error(completed.stderr or completed.stdout or "status failed"),
            }
        profile_path = _find_value(payload, "profile_path")
        configured = bool(profile_path or _find_value(payload, "tunnel_id") or payload)
        return {
            "alias": self.alias,
            "configured": configured,
            "process_running": bool(_find_value(payload, "process_running")),
            "healthy": bool(_find_value(payload, "healthy")),
            "ready": bool(_find_value(payload, "ready")),
            "control_plane_poll_healthy": _find_value(payload, "control_plane_poll_health"),
        }

    def start(self) -> dict[str, object]:
        before = self.status()
        if before["process_running"] and before["healthy"] and before["ready"]:
            return before
        if not before["configured"]:
            raise TunnelError("existing Tunnel runtime alias/profile was not found")
        if is_sandbox_identity(self.identity_provider()):
            raise TunnelError(
                "refusing to create a long-lived Tunnel runtime under CodexSandboxOffline"
            )
        completed = self.runner(
            [self.binary, "runtimes", "connect", "--alias", self.alias, "--json"]
        )
        if completed.returncode != 0:
            raise TunnelError(
                _safe_error(completed.stderr or completed.stdout or "Tunnel start failed")
            )
        after = self.status()
        if not (after["process_running"] and after["healthy"] and after["ready"]):
            raise TunnelError(
                "Tunnel runtime started but did not verify as running, healthy, and ready"
            )
        return after

    def stop(self) -> dict[str, object]:
        before = self.status()
        if not before["process_running"]:
            return before
        completed = self.runner([self.binary, "runtimes", "stop", self.alias, "--json"])
        if completed.returncode != 0:
            raise TunnelError(
                _safe_error(completed.stderr or completed.stdout or "Tunnel stop failed")
            )
        after = self.status()
        if after["process_running"]:
            raise TunnelError("Tunnel stop returned but the specified runtime is still running")
        return after

    def restart(self) -> dict[str, object]:
        self.stop()
        return self.start()

    @staticmethod
    def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        # This action never performs admin CRUD; do not lend ambient admin credentials to it.
        environment.pop("OPENAI_ADMIN_KEY", None)
        try:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TunnelError("tunnel-client is unavailable or timed out") from exc
