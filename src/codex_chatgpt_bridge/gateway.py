"""Local gateway used by MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .codex_sessions import (
    ACTIVE_SESSION_STATUSES,
    CodexSessionRecord,
    CodexSessionStore,
    default_session_store_path,
    extract_codex_session_id,
    extract_thread_started_id,
    read_turn_context_provenance,
)
from .config import (
    BridgeConfig,
    BridgeGrant,
    TrustMode,
    add_grant,
    default_config_path,
    save_config,
)
from .process_tree import ProcessTreeOwner, process_identity_matches
from .security import is_relative_to, is_sensitive_path, resolve_user_path

SandboxMode = Literal["read_only", "workspace_write"]
CodexSessionSandboxMode = Literal["read_only", "workspace_write", "danger_full_access"]
ModelMode = Literal["default", "auto", "manual"]
ExecutionMode = Literal["wait", "background"]
DelegatePermissionLevel = Literal[
    "read_only",
    "local_file_write",
    "repo_edit",
    "shell_command",
    "gui_control",
    "full_local",
]
JsonObject = dict[str, Any]
DELEGATE_PERMISSION_LEVELS: set[str] = {
    "read_only",
    "local_file_write",
    "repo_edit",
    "shell_command",
    "gui_control",
    "full_local",
}
DELEGATE_DEFAULT_SANDBOX: dict[str, CodexSessionSandboxMode] = {
    "read_only": "read_only",
    "local_file_write": "workspace_write",
    "repo_edit": "workspace_write",
    "shell_command": "danger_full_access",
    "gui_control": "danger_full_access",
    "full_local": "danger_full_access",
}
SANDBOX_RANK: dict[str, int] = {
    "read_only": 0,
    "workspace_write": 1,
    "danger_full_access": 2,
}


@dataclass
class _JobRuntime:
    bridge_session_id: str
    command: list[str]
    output_path: Path
    spawned: asyncio.Event = field(default_factory=asyncio.Event)
    process: asyncio.subprocess.Process | None = None
    tree_owner: ProcessTreeOwner | None = None
    stdout: str = ""
    stderr: str = ""


class BridgeError(RuntimeError):
    """User-facing bridge error."""


class _CodexJobTimeout(TimeoutError):
    """Internal marker for a supervised local runtime timeout."""


class LocalGateway:
    """Authorize local actions and execute them for the MCP layer."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        config_path: Path | None = None,
        session_store_path: Path | None = None,
        codex_sessions_root: Path | None = None,
    ) -> None:
        self._config = config
        self._config_path = config_path or default_config_path()
        self._session_store = CodexSessionStore(
            session_store_path or default_session_store_path(self._config_path)
        )
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        self._codex_sessions_root = codex_sessions_root or codex_home / "sessions"
        self._jobs: dict[str, asyncio.Task[None]] = {}
        self._job_runtimes: dict[Path, _JobRuntime] = {}
        self._job_lock: asyncio.Lock | None = None
        self._shutdown_requested = False

    @property
    def config(self) -> BridgeConfig:
        """Return runtime config."""

        return self._config

    async def startup(self) -> None:
        """Reconcile records that were active when a previous bridge stopped."""

        self._shutdown_requested = False
        now = self._now()
        for record in self._session_store.list():
            if record.status not in ACTIVE_SESSION_STATUSES:
                continue
            status = "interrupted"
            error = "bridge restarted before the supervised job reached a terminal state"
            if record.pid and process_identity_matches(
                record.pid, record.process_executable, record.process_created_at
            ):
                status = "orphaned"
                error = (
                    "process is still alive after bridge restart, but its stdout/stderr pipes "
                    "cannot be safely reclaimed; the bridge did not restart it"
                )
            self._session_store.upsert(
                record.model_copy(
                    update={
                        "status": status,
                        "updated_at": now,
                        "completed_at": now,
                        "error": error,
                    }
                )
            )

    async def shutdown(self) -> None:
        """Stop only process trees owned by this gateway and mark them interrupted."""

        self._shutdown_requested = True
        runtimes = list(self._job_runtimes.values())
        for runtime in runtimes:
            if runtime.process is not None and runtime.tree_owner is not None:
                await runtime.tree_owner.terminate(runtime.process)
        tasks = list(self._jobs.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _get_job_lock(self) -> asyncio.Lock:
        if self._job_lock is None:
            self._job_lock = asyncio.Lock()
        return self._job_lock

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    async def bridge_status(self) -> JsonObject:
        """Return basic bridge status without leaking file contents."""

        return {
            "status": "ok",
            "host": self._config.host,
            "port": self._config.port,
            "trust_mode": self._config.trust_mode,
            "tool_profile": self._config.tool_profile,
            "grant_count": len(self._config.grants),
            "auth_required": True,
            "codex_tasks_enabled": self._config.enable_codex_tasks,
            "tools": self._visible_tool_names(),
            "model_selection": self._model_selection_status(),
        }

    def _model_selection_status(self) -> JsonObject:
        models: JsonObject = {}
        for capability in self._config.model_selection.models:
            models[capability.model] = {
                "allowed": True,
                "allowed_source": "config",
                "verified_available": "unknown",
                "availability_source": None,
                "reasoning_efforts": capability.reasoning_efforts,
                "capability_source": "config",
                "routing_hint": capability.routing_hint,
                "routing_hint_source": "config" if capability.routing_hint else None,
            }
        return {
            "supported": True,
            "modes": ["default", "auto", "manual"],
            "policy_valid": self._config.model_selection_config_valid,
            "policy_error": self._config.model_selection_config_error,
            "models": models,
            "persistent_sessions": {
                "start_model_override_supported": True,
                "start_reasoning_override_supported": True,
                "continue_model_override_supported": False,
                "continue_reasoning_override_supported": False,
                "continue_override_reason": (
                    "Codex CLI accepts resume override flags, but effective switch semantics "
                    "are not reliably verified; start a new Codex session to change model or "
                    "reasoning effort."
                ),
            },
        }

    def _visible_tool_names(self) -> list[str]:
        if self._config.tool_profile == "delegate":
            return [
                "bridge_status",
                *(
                    [
                        "codex_delegate",
                        "codex_session_list",
                        "codex_session_status",
                    ]
                    if self._config.enable_codex_tasks
                    else []
                ),
            ]
        return [
            "bridge_status",
            "set_bridge_mode",
            "grant_path",
            "revoke_grant",
            "list_grants",
            "search_files",
            "read_file",
            "write_file",
            *(["codex_task_run"] if self._config.enable_codex_tasks else []),
            *(
                [
                    "codex_delegate",
                    "codex_session_start",
                    "codex_session_continue",
                    "codex_session_list",
                    "codex_session_status",
                ]
                if self._config.enable_codex_tasks
                else []
            ),
        ]

    async def list_grants(self) -> JsonObject:
        """List configured grants."""

        return {
            "trust_mode": self._config.trust_mode,
            "full_delegate": self._config.trust_mode == "full_delegate",
            "grants": [
                {
                    "name": grant.name,
                    "path": str(grant.resolved_path),
                    "read": grant.read,
                    "write": grant.write,
                    "execute": grant.execute,
                }
                for grant in self._config.grants
            ],
        }

    async def set_bridge_mode(self, *, mode: TrustMode) -> JsonObject:
        """Set and persist the bridge trust mode."""

        if mode not in {"restricted", "full_delegate"}:
            raise BridgeError("mode must be restricted or full_delegate")
        self._config = self._config.model_copy(update={"trust_mode": mode})
        self._save_runtime_config()
        return {
            "trust_mode": self._config.trust_mode,
            "full_delegate": self._config.trust_mode == "full_delegate",
        }

    async def grant_path(
        self,
        *,
        path: str,
        name: str | None = None,
        read: bool = True,
        write: bool = False,
        execute: bool = False,
    ) -> JsonObject:
        """Grant a local path at runtime and persist the config."""

        self._config = add_grant(
            self._config,
            path=Path(path),
            name=name,
            read=read,
            write=write,
            execute=execute,
        )
        self._save_runtime_config()
        grant = self._matching_grant(resolve_user_path(path))
        if grant is None:
            raise BridgeError(f"failed to persist grant: {path}")
        return {
            "grant": {
                "name": grant.name,
                "path": str(grant.resolved_path),
                "read": grant.read,
                "write": grant.write,
                "execute": grant.execute,
            }
        }

    async def revoke_grant(self, *, path: str) -> JsonObject:
        """Remove a local path grant at runtime and persist the config."""

        resolved = resolve_user_path(path)
        before = len(self._config.grants)
        grants = [grant for grant in self._config.grants if grant.resolved_path != resolved]
        self._config = self._config.model_copy(update={"grants": grants})
        self._save_runtime_config()
        return {"path": str(resolved), "removed": len(grants) < before}

    async def read_file(self, *, path: str, max_chars: int | None = None) -> JsonObject:
        """Read an approved UTF-8 file."""

        resolved = self._authorize(path, read=True)
        limit = max_chars or self._config.max_file_chars
        if limit <= 0 or limit > self._config.max_file_chars:
            raise BridgeError(f"max_chars must be between 1 and {self._config.max_file_chars}")
        if not resolved.exists() or not resolved.is_file():
            raise BridgeError(f"file does not exist: {resolved}")
        text = await asyncio.to_thread(resolved.read_text, encoding="utf-8", errors="replace")
        truncated = len(text) > limit
        return {
            "path": str(resolved),
            "text": text[:limit],
            "truncated": truncated,
            "chars": min(len(text), limit),
        }

    async def write_file(
        self,
        *,
        path: str,
        content: str,
        create_parents: bool = False,
    ) -> JsonObject:
        """Write UTF-8 text to an approved path."""

        if len(content) > self._config.max_write_chars:
            raise BridgeError(f"content exceeds max_write_chars={self._config.max_write_chars}")
        resolved = self._authorize(path, write=True)
        if create_parents:
            await asyncio.to_thread(resolved.parent.mkdir, parents=True, exist_ok=True)
        if not resolved.parent.exists():
            raise BridgeError(f"parent directory does not exist: {resolved.parent}")
        await asyncio.to_thread(resolved.write_text, content, encoding="utf-8")
        return {"path": str(resolved), "bytes": len(content.encode("utf-8"))}

    async def search_files(
        self,
        *,
        query: str,
        root: str | None = None,
        max_results: int = 50,
    ) -> JsonObject:
        """Search approved readable grants with ripgrep."""

        if not query.strip():
            raise BridgeError("query must not be empty")
        if max_results <= 0 or max_results > 200:
            raise BridgeError("max_results must be between 1 and 200")
        if shutil.which("rg") is None:
            raise BridgeError("ripgrep is required for search_files")
        roots = [self._authorize(root, read=True)] if root else self._readable_roots()
        matches: list[JsonObject] = []
        for search_root in roots:
            if not search_root.exists():
                continue
            matches.extend(
                await self._run_rg(
                    query=query,
                    root=search_root,
                    remaining=max_results - len(matches),
                )
            )
            if len(matches) >= max_results:
                break
        return {"query": query, "matches": matches, "truncated": len(matches) >= max_results}

    async def codex_session_start(
        self,
        *,
        prompt: str,
        cwd: str,
        sandbox_mode: CodexSessionSandboxMode = "danger_full_access",
        wait_timeout_s: float = 600.0,
        model_mode: ModelMode = "default",
        model: str | None = None,
        reasoning_effort: str | None = None,
        execution_mode: ExecutionMode = "wait",
        idempotency_key: str | None = None,
        _permission_level: str | None = None,
        _target_paths: list[str] | None = None,
    ) -> JsonObject:
        """Start a persisted local Codex session and return its bridge handle."""

        if not self._config.enable_codex_tasks:
            raise BridgeError(
                "codex session tools are disabled; enable codex tasks in the bridge config"
            )
        if not prompt.strip():
            raise BridgeError("prompt must not be empty")
        self._validate_execution(execution_mode, idempotency_key)
        model_selection = self._validate_model_selection(
            model_mode=model_mode,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        resolved_cwd = self._authorize_codex_cwd(cwd, sandbox_mode)
        output_path = self._new_output_path()
        command = [
            self._codex_path(),
            "exec",
            "--cd",
            str(resolved_cwd),
            "--skip-git-repo-check",
            "--json",
            "--output-last-message",
            str(output_path),
            *self._codex_model_args(model_selection),
            *self._codex_permission_args(sandbox_mode),
            "-",
        ]
        return await self._finish_codex_session_run(
            command=command,
            output_path=output_path,
            wait_timeout_s=wait_timeout_s,
            prompt=prompt,
            cwd=resolved_cwd,
            existing_record=None,
            sandbox_mode=sandbox_mode,
            model_selection=model_selection,
            execution_mode=execution_mode,
            idempotency_key=idempotency_key,
            permission_level=_permission_level,
            target_paths=_target_paths or [],
        )

    async def codex_delegate(
        self,
        *,
        task: str | None = None,
        prompt: str | None = None,
        permission_level: DelegatePermissionLevel = "full_local",
        target_paths: list[str] | None = None,
        expected_result: str | None = None,
        cwd: str | None = None,
        bridge_session_id: str | None = None,
        sandbox_mode: CodexSessionSandboxMode | None = None,
        wait_timeout_s: float = 600.0,
        model_mode: ModelMode = "default",
        model: str | None = None,
        reasoning_effort: str | None = None,
        execution_mode: ExecutionMode = "wait",
        idempotency_key: str | None = None,
    ) -> JsonObject:
        """Delegate one whole local task to Codex through a single MCP call."""

        task_text = self._delegate_task_text(task=task, prompt=prompt)
        model_selection = self._validate_model_selection(
            model_mode=model_mode,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        self._validate_execution(execution_mode, idempotency_key)
        if permission_level not in DELEGATE_PERMISSION_LEVELS:
            raise BridgeError("permission_level must be a supported delegate permission level")
        resolved_sandbox_mode = self._resolve_delegate_sandbox_mode(
            permission_level=permission_level,
            sandbox_mode=sandbox_mode,
        )
        normalized_paths = self._normalize_delegate_target_paths(target_paths)
        effective_prompt = self._build_delegate_prompt(
            task=task_text,
            permission_level=permission_level,
            target_paths=normalized_paths,
            expected_result=expected_result,
        )
        if bridge_session_id:
            if model_selection["model_mode"] != "default":
                raise BridgeError(
                    "SESSION_MODEL_OVERRIDE_UNSUPPORTED: start a new Codex session to use "
                    "another model or reasoning effort"
                )
            result = await self.codex_session_continue(
                prompt=effective_prompt,
                bridge_session_id=bridge_session_id,
                sandbox_mode=resolved_sandbox_mode,
                wait_timeout_s=wait_timeout_s,
                execution_mode=execution_mode,
                idempotency_key=idempotency_key,
            )
            result["delegation_mode"] = "continue"
        else:
            result = await self.codex_session_start(
                prompt=effective_prompt,
                cwd=cwd or str(Path.home()),
                sandbox_mode=resolved_sandbox_mode,
                wait_timeout_s=wait_timeout_s,
                model_mode=model_mode,
                model=model,
                reasoning_effort=reasoning_effort,
                execution_mode=execution_mode,
                idempotency_key=idempotency_key,
                _permission_level=permission_level,
                _target_paths=normalized_paths,
            )
            result["delegation_mode"] = "start"
        result["permission_level"] = permission_level
        result["target_paths"] = normalized_paths
        return result

    def _validate_execution(
        self, execution_mode: str, idempotency_key: str | None
    ) -> None:
        if execution_mode not in {"wait", "background"}:
            raise BridgeError("execution_mode must be wait or background")
        if idempotency_key is not None:
            if not idempotency_key.strip():
                raise BridgeError("idempotency_key must not be empty")
            if len(idempotency_key) > 200:
                raise BridgeError("idempotency_key must not exceed 200 characters")

    def _validate_model_selection(
        self,
        *,
        model_mode: str,
        model: str | None,
        reasoning_effort: str | None,
    ) -> JsonObject:
        if model_mode not in {"default", "auto", "manual"}:
            raise BridgeError(
                "MODEL_SELECTION_VALIDATION_ERROR: model_mode must be default, auto, or manual"
            )
        if model_mode == "default":
            if model is not None or reasoning_effort is not None:
                raise BridgeError(
                    "MODEL_SELECTION_VALIDATION_ERROR: default mode forbids model and "
                    "reasoning_effort"
                )
            return self._model_selection_result(model_mode, None, None)
        if model_mode == "auto" and (model is None or reasoning_effort is None):
            raise BridgeError(
                "MODEL_SELECTION_VALIDATION_ERROR: auto mode requires both model and "
                "reasoning_effort"
            )
        if model_mode == "manual" and model is None:
            raise BridgeError("MODEL_SELECTION_VALIDATION_ERROR: manual mode requires model")
        if not self._config.model_selection_config_valid:
            raise BridgeError(
                "MODEL_SELECTION_POLICY_ERROR: explicit model override is disabled because "
                "model-selection configuration is invalid"
            )
        if model not in self._config.model_selection.allowed_models:
            raise BridgeError(f"MODEL_NOT_ALLOWED: requested model is not allowed: {model}")
        capability = next(
            item for item in self._config.model_selection.models if item.model == model
        )
        if reasoning_effort is not None and reasoning_effort not in capability.reasoning_efforts:
            raise BridgeError(
                "REASONING_EFFORT_NOT_SUPPORTED: requested reasoning effort is not allowed "
                f"for model {model}: {reasoning_effort}"
            )
        return self._model_selection_result(model_mode, model, reasoning_effort)

    def _model_selection_result(
        self,
        model_mode: str,
        model: str | None,
        reasoning_effort: str | None,
    ) -> JsonObject:
        return {
            "model_mode": model_mode,
            "requested": {
                "model": model,
                "reasoning_effort": reasoning_effort,
            },
            "local_resolved": {
                "model": None,
                "reasoning_effort": None,
                "source": None,
            },
            "provider_reported": {
                "model": None,
                "source": None,
            },
            "effective": {
                "model": None,
                "reasoning_effort": None,
                "verification": "unknown",
            },
        }

    def _codex_model_args(self, model_selection: JsonObject) -> list[str]:
        requested = model_selection["requested"]
        arguments: list[str] = []
        if requested["model"] is not None:
            arguments.extend(["--model", requested["model"]])
        if requested["reasoning_effort"] is not None:
            override = f"model_reasoning_effort={json.dumps(requested['reasoning_effort'])}"
            arguments.extend(["--config", override])
        return arguments

    def _delegate_task_text(self, *, task: str | None, prompt: str | None) -> str:
        raw_task = task if task is not None else prompt
        if raw_task is None or not raw_task.strip():
            raise BridgeError("task must not be empty")
        return raw_task.strip()

    def _normalize_delegate_target_paths(self, target_paths: list[str] | None) -> list[str]:
        if target_paths is None:
            return []
        normalized: list[str] = []
        for raw_path in target_paths:
            if not raw_path.strip():
                raise BridgeError("target_paths must not contain empty paths")
            normalized.append(str(resolve_user_path(raw_path)))
        return normalized

    def _resolve_delegate_sandbox_mode(
        self,
        *,
        permission_level: DelegatePermissionLevel,
        sandbox_mode: CodexSessionSandboxMode | None,
    ) -> CodexSessionSandboxMode:
        default_sandbox = DELEGATE_DEFAULT_SANDBOX[permission_level]
        if sandbox_mode is None:
            return default_sandbox
        if sandbox_mode not in SANDBOX_RANK:
            raise BridgeError(
                "sandbox_mode must be read_only, workspace_write, or danger_full_access"
            )
        if SANDBOX_RANK[sandbox_mode] > SANDBOX_RANK[default_sandbox]:
            raise BridgeError(
                f"sandbox_mode={sandbox_mode} exceeds permission_level={permission_level}"
            )
        return sandbox_mode

    def _build_delegate_prompt(
        self,
        *,
        task: str,
        permission_level: DelegatePermissionLevel,
        target_paths: list[str],
        expected_result: str | None,
    ) -> str:
        path_block = (
            "\n".join(f"- {path}" for path in target_paths)
            if target_paths
            else "Not specified by ChatGPT."
        )
        result_block = (
            expected_result.strip()
            if expected_result and expected_result.strip()
            else ("Complete the delegated task and report the outcome.")
        )
        return "\n\n".join(
            [
                "You are local Codex executing a task delegated from ChatGPT web.",
                "Act as the local device agent for this machine.",
                f"Permission level: {permission_level}",
                f"Target paths:\n{path_block}",
                f"Expected result:\n{result_block}",
                f"Task:\n{task}",
                (
                    "When finished, summarize the actual local actions taken, changed files "
                    "or apps touched, commands or checks run, and any exact blocker if the task "
                    "could not be completed."
                ),
            ]
        )

    async def codex_session_continue(
        self,
        *,
        prompt: str,
        bridge_session_id: str = "latest",
        sandbox_mode: CodexSessionSandboxMode = "danger_full_access",
        wait_timeout_s: float = 600.0,
        model_mode: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        execution_mode: ExecutionMode = "wait",
        idempotency_key: str | None = None,
    ) -> JsonObject:
        """Continue a persisted local Codex session."""

        if model_mode not in {None, "default"} or model is not None or reasoning_effort is not None:
            raise BridgeError(
                "SESSION_MODEL_OVERRIDE_UNSUPPORTED: start a new Codex session to use another "
                "model or reasoning effort"
            )
        if not self._config.enable_codex_tasks:
            raise BridgeError(
                "codex session tools are disabled; enable codex tasks in the bridge config"
            )
        if not prompt.strip():
            raise BridgeError("prompt must not be empty")
        self._validate_execution(execution_mode, idempotency_key)
        try:
            record = self._session_store.resolve(bridge_session_id)
        except KeyError as exc:
            raise BridgeError(str(exc)) from exc
        active = self._jobs.get(record.bridge_session_id)
        if active is not None and not active.done():
            raise BridgeError("SESSION_ALREADY_RUNNING: wait for the current job to finish")
        if not record.codex_session_id:
            raise BridgeError(f"record has no Codex session id: {record.bridge_session_id}")
        resolved_cwd = self._authorize_codex_cwd(record.cwd, sandbox_mode)
        output_path = self._new_output_path()
        command = [
            self._codex_path(),
            "exec",
            "resume",
            "--skip-git-repo-check",
            "--json",
            "--output-last-message",
            str(output_path),
            *self._codex_resume_permission_args(sandbox_mode),
            record.codex_session_id,
            "-",
        ]
        return await self._finish_codex_session_run(
            command=command,
            output_path=output_path,
            wait_timeout_s=wait_timeout_s,
            prompt=prompt,
            cwd=resolved_cwd,
            existing_record=record,
            sandbox_mode=sandbox_mode,
            model_selection=self._model_selection_result("default", None, None),
            execution_mode=execution_mode,
            idempotency_key=idempotency_key,
            permission_level=record.permission_level,
            target_paths=record.target_paths,
        )

    async def codex_session_list(self) -> JsonObject:
        """List Codex sessions known to the bridge."""

        return {
            "sessions": [self._session_metadata(record) for record in self._session_store.list()]
        }

    async def codex_session_status(self, *, bridge_session_id: str = "latest") -> JsonObject:
        """Return one Codex session record."""

        try:
            record = self._session_store.resolve(bridge_session_id)
        except KeyError as exc:
            raise BridgeError(str(exc)) from exc
        return {"session": self._session_metadata(record)}

    async def codex_task_run(
        self,
        *,
        prompt: str,
        cwd: str,
        sandbox_mode: SandboxMode = "read_only",
        wait_timeout_s: float = 120.0,
    ) -> JsonObject:
        """Run a bounded local Codex task in an approved executable directory."""

        if not self._config.enable_codex_tasks:
            raise BridgeError(
                "codex_task_run is disabled; enable it explicitly in the bridge config"
            )
        if not prompt.strip():
            raise BridgeError("prompt must not be empty")
        if sandbox_mode not in {"read_only", "workspace_write"}:
            raise BridgeError("sandbox_mode must be read_only or workspace_write")
        resolved_cwd = self._authorize(cwd, read=True, execute=True)
        if sandbox_mode == "workspace_write":
            self._authorize(str(resolved_cwd), write=True)
        codex_path = shutil.which("codex")
        if codex_path is None:
            raise BridgeError("codex CLI was not found on PATH")
        with tempfile.NamedTemporaryFile(
            prefix="codex-chatgpt-bridge-",
            suffix=".txt",
            delete=False,
        ) as handle:
            output_path = Path(handle.name)
        sandbox = "workspace-write" if sandbox_mode == "workspace_write" else "read-only"
        command = [
            codex_path,
            "exec",
            "--cd",
            str(resolved_cwd),
            "--sandbox",
            sandbox,
            "--output-last-message",
            str(output_path),
            prompt,
        ]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(),
                timeout=wait_timeout_s,
            )
        except TimeoutError as exc:
            process.kill()
            await process.communicate()
            await asyncio.to_thread(output_path.unlink, missing_ok=True)
            raise BridgeError(f"codex task timed out after {wait_timeout_s} seconds") from exc
        final_message = ""
        if output_path.exists():
            final_message = await asyncio.to_thread(
                output_path.read_text,
                encoding="utf-8",
                errors="replace",
            )
            await asyncio.to_thread(output_path.unlink, missing_ok=True)
        return {
            "cwd": str(resolved_cwd),
            "sandbox_mode": sandbox_mode,
            "returncode": process.returncode,
            "final_message": final_message,
            "stdout_tail": stdout_bytes.decode("utf-8", errors="replace")[-8000:],
            "stderr_tail": stderr_bytes.decode("utf-8", errors="replace")[-8000:],
        }

    def _authorize_codex_cwd(self, cwd: str, sandbox_mode: CodexSessionSandboxMode) -> Path:
        if sandbox_mode not in {"read_only", "workspace_write", "danger_full_access"}:
            raise BridgeError(
                "sandbox_mode must be read_only, workspace_write, or danger_full_access"
            )
        resolved_cwd = self._authorize(cwd, read=True, execute=True)
        if sandbox_mode in {"workspace_write", "danger_full_access"}:
            self._authorize(str(resolved_cwd), write=True)
        return resolved_cwd

    def _codex_path(self) -> str:
        codex_path = shutil.which("codex")
        if codex_path is None:
            raise BridgeError("codex CLI was not found on PATH")
        return codex_path

    def _codex_permission_args(self, sandbox_mode: CodexSessionSandboxMode) -> list[str]:
        if sandbox_mode == "danger_full_access":
            return ["--dangerously-bypass-approvals-and-sandbox"]
        sandbox = "workspace-write" if sandbox_mode == "workspace_write" else "read-only"
        return ["--sandbox", sandbox]

    def _codex_resume_permission_args(self, sandbox_mode: CodexSessionSandboxMode) -> list[str]:
        if sandbox_mode == "danger_full_access":
            return ["--dangerously-bypass-approvals-and-sandbox"]
        return []

    def _new_output_path(self) -> Path:
        with tempfile.NamedTemporaryFile(
            prefix="codex-chatgpt-bridge-",
            suffix=".txt",
            delete=False,
        ) as handle:
            return Path(handle.name)

    async def _finish_codex_session_run(
        self,
        *,
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        prompt: str,
        cwd: Path,
        existing_record: CodexSessionRecord | None,
        sandbox_mode: CodexSessionSandboxMode,
        model_selection: JsonObject,
        execution_mode: ExecutionMode,
        idempotency_key: str | None,
        permission_level: str | None,
        target_paths: list[str],
    ) -> JsonObject:
        fingerprint = self._request_fingerprint(
            prompt=prompt,
            cwd=cwd,
            sandbox_mode=sandbox_mode,
            model_selection=model_selection,
            existing_record=existing_record,
        )
        async with self._get_job_lock():
            if idempotency_key is not None:
                duplicate = self._session_store.find_idempotency_key(idempotency_key)
                if duplicate is not None:
                    await asyncio.to_thread(output_path.unlink, missing_ok=True)
                    previous_fingerprint = duplicate.idempotency_fingerprints.get(
                        idempotency_key, duplicate.request_fingerprint
                    )
                    if previous_fingerprint != fingerprint:
                        raise BridgeError(
                            "IDEMPOTENCY_KEY_CONFLICT: key was already used for another request"
                        )
                    return self._session_result(duplicate)

            if (
                existing_record is not None
                and existing_record.bridge_session_id in self._jobs
                and not self._jobs[existing_record.bridge_session_id].done()
            ):
                await asyncio.to_thread(output_path.unlink, missing_ok=True)
                raise BridgeError("SESSION_ALREADY_RUNNING: wait for the current job to finish")

            now = self._now()
            bridge_session_id = (
                existing_record.bridge_session_id if existing_record is not None else str(uuid4())
            )
            idempotency_fingerprints = (
                dict(existing_record.idempotency_fingerprints) if existing_record else {}
            )
            if (
                existing_record
                and existing_record.idempotency_key
                and existing_record.request_fingerprint
            ):
                idempotency_fingerprints.setdefault(
                    existing_record.idempotency_key, existing_record.request_fingerprint
                )
            if idempotency_key is not None:
                idempotency_fingerprints[idempotency_key] = fingerprint
            record = CodexSessionRecord(
                bridge_session_id=bridge_session_id,
                codex_session_id=(existing_record.codex_session_id if existing_record else None),
                cwd=str(cwd),
                created_at=existing_record.created_at if existing_record is not None else now,
                updated_at=now,
                started_at=now,
                completed_at=None,
                status="starting",
                execution_mode=execution_mode,
                sandbox_mode=sandbox_mode,
                permission_level=permission_level,
                target_paths=target_paths,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                idempotency_fingerprints=idempotency_fingerprints,
                last_prompt=prompt,
                final_message="",
                returncode=None,
                error=None,
                stdout_tail="",
                stderr_tail="",
                last_final_message="",
                last_returncode=None,
                model_mode=(
                    existing_record.model_mode
                    if existing_record is not None
                    else model_selection["model_mode"]
                ),
                requested_model=(
                    existing_record.requested_model
                    if existing_record is not None
                    else model_selection["requested"]["model"]
                ),
                requested_reasoning_effort=(
                    existing_record.requested_reasoning_effort
                    if existing_record is not None
                    else model_selection["requested"]["reasoning_effort"]
                ),
                local_resolved_model=(
                    existing_record.local_resolved_model if existing_record else None
                ),
                local_resolved_reasoning_effort=(
                    existing_record.local_resolved_reasoning_effort if existing_record else None
                ),
                local_resolved_source=(
                    existing_record.local_resolved_source if existing_record else None
                ),
                provider_reported_model=(
                    existing_record.provider_reported_model if existing_record else None
                ),
                provider_reported_source=(
                    existing_record.provider_reported_source if existing_record else None
                ),
                effective_model=(existing_record.effective_model if existing_record else None),
                effective_reasoning_effort=(
                    existing_record.effective_reasoning_effort if existing_record else None
                ),
                effective_verification=(
                    existing_record.effective_verification if existing_record else "unknown"
                ),
            )
            self._session_store.upsert(record)
            runtime = _JobRuntime(
                bridge_session_id=bridge_session_id,
                command=command,
                output_path=output_path,
            )
            self._job_runtimes[output_path] = runtime
            task = asyncio.create_task(
                self._execute_codex_session_job(
                    runtime=runtime,
                    wait_timeout_s=wait_timeout_s,
                    prompt=prompt,
                    cwd=cwd,
                ),
                name=f"codex-bridge-job-{bridge_session_id}",
            )
            self._jobs[bridge_session_id] = task
            task.add_done_callback(
                lambda completed, session_id=bridge_session_id: self._job_done(
                    session_id, completed
                )
            )

        if execution_mode == "background":
            await runtime.spawned.wait()
            return self._session_result(self._session_store.resolve(bridge_session_id))

        await asyncio.shield(task)
        completed = self._session_store.resolve(bridge_session_id)
        if completed.status == "timed_out":
            raise BridgeError(completed.error or "codex session timed out")
        if completed.status == "failed" and completed.returncode is None:
            raise BridgeError(completed.error or "codex session failed before starting")
        return self._session_result(completed)

    def _job_done(self, bridge_session_id: str, task: asyncio.Task[None]) -> None:
        current = self._jobs.get(bridge_session_id)
        if current is task:
            self._jobs.pop(bridge_session_id, None)
        with suppress(asyncio.CancelledError, Exception):
            task.exception()

    async def _execute_codex_session_job(
        self,
        *,
        runtime: _JobRuntime,
        wait_timeout_s: float,
        prompt: str,
        cwd: Path,
    ) -> None:
        returncode: int | None = None
        status = "failed"
        error: str | None = None
        try:
            returncode, stdout, stderr = await self._run_codex_command(
                runtime.command,
                runtime.output_path,
                wait_timeout_s,
                cwd,
                prompt,
            )
            runtime.stdout = stdout
            runtime.stderr = stderr
            codex_session_id = extract_codex_session_id(stdout)
            updates: JsonObject = {
                "stdout_tail": stdout[-8000:],
                "stderr_tail": stderr[-8000:],
            }
            if codex_session_id:
                updates["codex_session_id"] = codex_session_id
            self._update_session(runtime.bridge_session_id, **updates)
            if self._shutdown_requested:
                status = "interrupted"
                error = "bridge shutdown interrupted the supervised Codex job"
            else:
                status = "completed" if returncode == 0 else "failed"
            if returncode != 0 and error is None:
                error = f"Codex exited with return code {returncode}"
        except _CodexJobTimeout:
            status = "timed_out"
            error = f"codex session timed out after {wait_timeout_s} seconds"
        except asyncio.CancelledError:
            status = "interrupted" if self._shutdown_requested else "cancelled"
            error = "bridge shutdown interrupted the supervised Codex job"
            if runtime.process is not None and runtime.tree_owner is not None:
                await runtime.tree_owner.terminate(runtime.process)
        except Exception as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
        finally:
            runtime.spawned.set()
            final_message = ""
            if runtime.output_path.exists():
                final_message = await asyncio.to_thread(
                    runtime.output_path.read_text,
                    encoding="utf-8",
                    errors="replace",
                )
            await asyncio.to_thread(runtime.output_path.unlink, missing_ok=True)
            record = self._session_store.resolve(runtime.bridge_session_id)
            codex_session_id = record.codex_session_id or extract_codex_session_id(runtime.stdout)
            provenance = self._local_rollout_provenance(codex_session_id)
            now = self._now()
            terminal_updates: JsonObject = {
                "status": status,
                "updated_at": now,
                "completed_at": now,
                "codex_session_id": codex_session_id,
                "returncode": returncode,
                "last_returncode": returncode,
                "final_message": final_message,
                "last_final_message": final_message,
                "error": error,
                "stdout_tail": runtime.stdout[-8000:],
                "stderr_tail": runtime.stderr[-8000:],
            }
            if any(value is not None for value in provenance):
                terminal_updates.update(
                    {
                        "local_resolved_model": provenance[0],
                        "local_resolved_reasoning_effort": provenance[1],
                        "local_resolved_source": "codex_turn_context",
                    }
                )
            self._update_session(
                runtime.bridge_session_id,
                **terminal_updates,
            )
            if runtime.tree_owner is not None:
                runtime.tree_owner.close()
            self._job_runtimes.pop(runtime.output_path, None)

    async def _run_codex_command(
        self,
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        cwd: Path,
        prompt: str,
    ) -> tuple[int, str, str]:
        runtime = self._job_runtimes[output_path]
        tree_owner = ProcessTreeOwner()
        runtime.tree_owner = tree_owner
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            **tree_owner.subprocess_kwargs(),
        )
        runtime.process = process
        try:
            identity = tree_owner.attach(process.pid)
        except Exception:
            process.kill()
            await process.wait()
            raise
        self._update_session(
            runtime.bridge_session_id,
            status="running",
            updated_at=self._now(),
            pid=process.pid,
            process_executable=identity.executable or command[0],
            process_created_at=identity.created_at,
        )
        runtime.spawned.set()

        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise RuntimeError("Codex subprocess pipes were not created")
        process.stdin.write(prompt.encode("utf-8"))
        await process.stdin.drain()
        process.stdin.close()
        if hasattr(process.stdin, "wait_closed"):
            await process.stdin.wait_closed()

        stdout_reader = asyncio.create_task(
            self._drain_codex_stream(runtime, process.stdout, stream_name="stdout")
        )
        stderr_reader = asyncio.create_task(
            self._drain_codex_stream(runtime, process.stderr, stream_name="stderr")
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=wait_timeout_s)
        except TimeoutError as exc:
            await tree_owner.terminate(process)
            await asyncio.gather(stdout_reader, stderr_reader, return_exceptions=True)
            raise _CodexJobTimeout from exc
        await asyncio.gather(stdout_reader, stderr_reader)
        return (
            process.returncode if process.returncode is not None else -1,
            runtime.stdout,
            runtime.stderr,
        )

    async def _drain_codex_stream(
        self,
        runtime: _JobRuntime,
        stream: asyncio.StreamReader,
        *,
        stream_name: str,
    ) -> None:
        while True:
            chunk = await stream.readline()
            if not chunk:
                return
            text = chunk.decode("utf-8", errors="replace")
            if stream_name == "stdout":
                runtime.stdout = (runtime.stdout + text)[-65536:]
                thread_id = extract_thread_started_id(text)
                updates: JsonObject = {"stdout_tail": runtime.stdout[-8000:]}
                if thread_id:
                    updates["codex_session_id"] = thread_id
                self._update_session(runtime.bridge_session_id, **updates)
            else:
                runtime.stderr = (runtime.stderr + text)[-65536:]
                self._update_session(
                    runtime.bridge_session_id, stderr_tail=runtime.stderr[-8000:]
                )

    def _update_session(self, bridge_session_id: str, **updates: Any) -> CodexSessionRecord:
        record = self._session_store.resolve(bridge_session_id)
        if "updated_at" not in updates:
            updates["updated_at"] = self._now()
        updated = record.model_copy(update=updates)
        self._session_store.upsert(updated)
        return updated

    def _local_rollout_provenance(
        self, codex_session_id: str | None
    ) -> tuple[str | None, str | None]:
        if not codex_session_id or not self._codex_sessions_root.exists():
            return None, None
        candidates = sorted(
            self._codex_sessions_root.rglob(f"*{codex_session_id}*.jsonl"),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        if not candidates:
            return None, None
        return read_turn_context_provenance(candidates[0])

    def _request_fingerprint(
        self,
        *,
        prompt: str,
        cwd: Path,
        sandbox_mode: str,
        model_selection: JsonObject,
        existing_record: CodexSessionRecord | None,
    ) -> str:
        payload = {
            "prompt": prompt,
            "cwd": str(cwd),
            "sandbox_mode": sandbox_mode,
            "model_mode": model_selection["model_mode"],
            "requested": model_selection["requested"],
            "resume": existing_record.codex_session_id if existing_record else None,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _session_result(self, record: CodexSessionRecord) -> JsonObject:
        return {
            "bridge_session_id": record.bridge_session_id,
            "codex_session_id": record.codex_session_id,
            "cwd": record.cwd,
            "sandbox_mode": record.sandbox_mode,
            "execution_mode": record.execution_mode,
            "status": record.status,
            "started_at": record.started_at,
            "updated_at": record.updated_at,
            "completed_at": record.completed_at,
            "pid": record.pid,
            "returncode": record.returncode,
            "final_message": record.final_message,
            "error": record.error,
            "stdout_tail": record.stdout_tail,
            "stderr_tail": record.stderr_tail,
            "model_selection": self._model_provenance(record),
        }

    def _session_metadata(self, record: CodexSessionRecord) -> JsonObject:
        metadata = record.model_dump(mode="json")
        metadata["model_selection"] = self._model_provenance(record)
        return metadata

    @staticmethod
    def _model_provenance(record: CodexSessionRecord) -> JsonObject:
        return {
            "model_mode": record.model_mode,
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
        }

    def _readable_roots(self) -> list[Path]:
        return [grant.resolved_path for grant in self._config.grants if grant.read]

    def _authorize(
        self,
        raw_path: str,
        *,
        read: bool = False,
        write: bool = False,
        execute: bool = False,
    ) -> Path:
        resolved = resolve_user_path(raw_path)
        if self._config.trust_mode == "full_delegate":
            return resolved
        if is_sensitive_path(resolved):
            raise BridgeError(f"refusing sensitive-looking path: {resolved}")
        grant = self._matching_grant(resolved)
        if grant is None:
            raise BridgeError(f"path is not inside an approved grant: {resolved}")
        if read and not grant.read:
            raise BridgeError(f"read is not allowed for grant: {grant.resolved_path}")
        if write and not grant.write:
            raise BridgeError(f"write is not allowed for grant: {grant.resolved_path}")
        if execute and not grant.execute:
            raise BridgeError(f"execute is not allowed for grant: {grant.resolved_path}")
        return resolved

    def _matching_grant(self, path: Path) -> BridgeGrant | None:
        matches = [
            grant for grant in self._config.grants if is_relative_to(path, grant.resolved_path)
        ]
        if not matches:
            return None
        return max(matches, key=lambda grant: len(grant.resolved_path.parts))

    def _save_runtime_config(self) -> None:
        save_config(self._config, self._config_path)

    async def _run_rg(self, *, query: str, root: Path, remaining: int) -> list[JsonObject]:
        command = [
            "rg",
            "--line-number",
            "--column",
            "--no-heading",
            "--color",
            "never",
            "--glob",
            "!.git/**",
            "--glob",
            "!.venv/**",
            "--glob",
            "!node_modules/**",
            query,
            str(root),
        ]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await process.communicate()
        if process.returncode not in {0, 1}:
            raise BridgeError(stderr_bytes.decode("utf-8", errors="replace")[-2000:])
        matches: list[JsonObject] = []
        for line in stdout_bytes.decode("utf-8", errors="replace").splitlines():
            if len(matches) >= remaining:
                break
            parts = line.split(":", 3)
            if len(parts) != 4:
                continue
            path, line_no, column, text = parts
            candidate = Path(path).resolve(strict=False)
            if is_sensitive_path(candidate):
                continue
            matches.append(
                {
                    "path": str(candidate),
                    "line": int(line_no),
                    "column": int(column),
                    "text": text[:500],
                }
            )
        return matches
