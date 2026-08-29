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
from urllib.parse import urlsplit

from .processes import current_identity, is_sandbox_identity
from .redaction import redact_text

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TUNNEL_ID_RE = re.compile(r"^tunnel_[A-Za-z0-9]+$")
_FILE_REFERENCE_RE = re.compile(r"^file:[^\r\n]+$")


class TunnelError(RuntimeError):
    """Tunnel runtime operation failed without exposing raw diagnostics."""


def _safe_error(value: str) -> str:
    return redact_text(value)


def _safe_command_error(
    completed: subprocess.CompletedProcess[str], *, fallback: str
) -> str:
    """Project structured client errors without returning full runtime/profile JSON."""

    for raw in (completed.stderr, completed.stdout):
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return _safe_error(raw)
        for key in ("error", "remote_error", "last_error", "reason"):
            found = _find_value(payload, key)
            if isinstance(found, str) and found.strip():
                return _safe_error(found)
        return fallback
    return fallback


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
        runtime_api_key: str | None = None,
        runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        identity_provider: Callable[[], str] = current_identity,
    ) -> None:
        if not _ALIAS_RE.fullmatch(alias):
            raise TunnelError("Tunnel alias contains unsupported characters")
        self.alias = alias
        if runtime_api_key is not None and not _FILE_REFERENCE_RE.fullmatch(runtime_api_key):
            raise TunnelError("Tunnel runtime key must use a file: reference")
        self.binary = str(binary) if binary else (shutil.which("tunnel-client") or "tunnel-client")
        self.runtime_api_key = runtime_api_key
        self.runner = runner or self._run
        self.identity_provider = identity_provider
        self._existing_mcp_server_url: str | None = None
        self._existing_tunnel_id: str | None = None

    def status(self) -> dict[str, object]:
        completed = self.runner([self.binary, "runtimes", "status", self.alias, "--json"])
        payload: dict[str, Any] = {}
        self._existing_mcp_server_url = None
        self._existing_tunnel_id = None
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
        self._existing_mcp_server_url = self._validated_existing_server_url(payload)
        raw_tunnel_id = _find_value(payload, "tunnel_id")
        if isinstance(raw_tunnel_id, str) and _TUNNEL_ID_RE.fullmatch(raw_tunnel_id):
            self._existing_tunnel_id = raw_tunnel_id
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
        if self._existing_mcp_server_url is None:
            raise TunnelError(
                "existing Tunnel runtime has no reusable local MCP server URL"
            )
        if self._existing_tunnel_id is None:
            raise TunnelError("existing Tunnel runtime has no reusable tunnel id")
        if self.runtime_api_key is None:
            raise TunnelError("existing Tunnel runtime key file was not found")
        completed = self.runner(
            [
                self.binary,
                "runtimes",
                "connect",
                "--alias",
                self.alias,
                "--tunnel-id",
                self._existing_tunnel_id,
                "--mcp-server-url",
                self._existing_mcp_server_url,
                "--runtime-api-key",
                self.runtime_api_key,
                "--json",
            ]
        )
        if completed.returncode != 0:
            raise TunnelError(
                _safe_command_error(completed, fallback="Tunnel start failed")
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
                _safe_command_error(completed, fallback="Tunnel stop failed")
            )
        after = self.status()
        if after["process_running"]:
            raise TunnelError("Tunnel stop returned but the specified runtime is still running")
        return after

    def restart(self) -> dict[str, object]:
        self.stop()
        return self.start()

    @staticmethod
    def _validated_existing_server_url(payload: dict[str, Any]) -> str | None:
        """Reuse only an existing loopback HTTP MCP target without exposing it in status."""

        target_kind = _find_value(payload, "target_kind")
        target_value = _find_value(payload, "target_value")
        if target_kind not in {"server_url", "url"} or not isinstance(target_value, str):
            return None
        parsed = urlsplit(target_value)
        if parsed.scheme not in {"http", "https"}:
            return None
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return None
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            return None
        if not parsed.path.startswith("/mcp/"):
            return None
        return target_value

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
