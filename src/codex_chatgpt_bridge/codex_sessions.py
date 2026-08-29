"""Persistent metadata for local Codex sessions started by the bridge."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

JsonObject = dict[str, Any]

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
ACTIVE_SESSION_STATUSES = {"starting", "running"}
TERMINAL_SESSION_STATUSES = {
    "completed",
    "failed",
    "timed_out",
    "cancelled",
    "interrupted",
    "orphaned",
}


class CodexSessionRecord(BaseModel):
    """A bridge-visible handle for one supervised Codex job/session."""

    bridge_session_id: str
    codex_session_id: str | None = None
    cwd: str
    created_at: str
    updated_at: str
    started_at: str | None = None
    completed_at: str | None = None
    status: str = "completed"
    execution_mode: str = "wait"
    pid: int | None = None
    process_executable: str | None = None
    process_created_at: str | None = None
    sandbox_mode: str | None = None
    permission_level: str | None = None
    target_paths: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    request_fingerprint: str | None = None
    idempotency_fingerprints: dict[str, str] = Field(default_factory=dict)
    last_prompt: str = ""
    final_message: str = ""
    returncode: int | None = None
    error: str | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""

    # Compatibility fields retained for existing stores and callers.
    last_final_message: str = ""
    last_returncode: int | None = None

    model_mode: str = "default"
    requested_model: str | None = None
    requested_reasoning_effort: str | None = None
    local_resolved_model: str | None = None
    local_resolved_reasoning_effort: str | None = None
    local_resolved_source: str | None = None
    provider_reported_model: str | None = None
    provider_reported_source: str | None = None
    effective_model: str | None = None
    effective_reasoning_effort: str | None = None
    effective_verification: str = "unknown"
    continue_model_override_supported: bool = False
    continue_reasoning_override_supported: bool = False


class CodexSessionStore:
    """Concurrent-safe, atomically replaced JSON registry for bridge jobs."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def list(self) -> list[CodexSessionRecord]:
        """Return records sorted by newest update first."""

        with self._lock:
            return sorted(self._read_unlocked(), key=lambda record: record.updated_at, reverse=True)

    def upsert(self, record: CodexSessionRecord) -> None:
        """Insert or replace a record without exposing a partial JSON document."""

        with self._lock:
            records = [
                existing
                for existing in self._read_unlocked()
                if existing.bridge_session_id != record.bridge_session_id
            ]
            records.append(record)
            self._write_unlocked(records)

    def resolve(self, identifier: str) -> CodexSessionRecord:
        """Resolve latest, bridge session id, or Codex session id."""

        records = self.list()
        if identifier == "latest":
            if not records:
                raise KeyError("no Codex sessions have been recorded")
            return records[0]
        for record in records:
            if identifier in {record.bridge_session_id, record.codex_session_id}:
                return record
        raise KeyError(f"unknown Codex session: {identifier}")

    def find_idempotency_key(self, idempotency_key: str) -> CodexSessionRecord | None:
        """Return the record owned by a caller-supplied idempotency key."""

        with self._lock:
            return next(
                (
                    record
                    for record in self._read_unlocked()
                    if record.idempotency_key == idempotency_key
                    or idempotency_key in record.idempotency_fingerprints
                ),
                None,
            )

    def _read_unlocked(self) -> list[CodexSessionRecord]:
        if not self._path.exists():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        records: list[CodexSessionRecord] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            migrated = dict(item)
            if "final_message" not in migrated:
                migrated["final_message"] = migrated.get("last_final_message", "")
            if "returncode" not in migrated:
                migrated["returncode"] = migrated.get("last_returncode")
            records.append(CodexSessionRecord.model_validate(migrated))
        return records

    def _write_unlocked(self, records: list[CodexSessionRecord]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [record.model_dump(mode="json") for record in records]
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.", suffix=".tmp", dir=self._path.parent
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary_path.chmod(0o600)
            os.replace(temporary_path, self._path)
            self._path.chmod(0o600)
        finally:
            temporary_path.unlink(missing_ok=True)


def default_session_store_path(config_path: Path) -> Path:
    """Return the session store path next to the bridge config."""

    return config_path.parent / "codex_sessions.json"


def extract_codex_session_id(stdout: str) -> str | None:
    """Extract a Codex session id from JSONL stdout or plain text."""

    for line in stdout.splitlines():
        found = extract_thread_started_id(line)
        if found:
            return found
    match = _UUID_RE.search(stdout)
    return match.group(0) if match else None


def extract_thread_started_id(line: str) -> str | None:
    """Extract only a thread/session id event, avoiding unrelated item UUIDs."""

    stripped = line.strip()
    if not stripped:
        return None
    try:
        item = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(item, dict):
        return None
    event_type = item.get("type")
    if event_type == "thread.started":
        return _find_uuid_in_json(item.get("thread_id"))
    if event_type == "session_configured":
        return _find_uuid_in_json(item.get("session_id"))
    return None


def read_turn_context_provenance(rollout_path: Path) -> tuple[str | None, str | None]:
    """Read the latest local model/effort recorded by a rollout turn_context event."""

    model: str | None = None
    effort: str | None = None
    for line in rollout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn_context":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if isinstance(payload.get("model"), str):
            model = payload["model"]
        if isinstance(payload.get("effort"), str):
            effort = payload["effort"]
    return model, effort


def _find_uuid_in_json(value: Any) -> str | None:
    if isinstance(value, str):
        match = _UUID_RE.search(value)
        return match.group(0) if match else None
    if isinstance(value, dict):
        preferred_keys = ("session_id", "sessionId", "thread_id", "id")
        for key in preferred_keys:
            found = _find_uuid_in_json(value.get(key))
            if found:
                return found
        for child in value.values():
            found = _find_uuid_in_json(child)
            if found:
                return found
    if isinstance(value, list):
        for child in value:
            found = _find_uuid_in_json(child)
            if found:
                return found
    return None
