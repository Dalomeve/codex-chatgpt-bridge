"""Exact-PID Bridge listener lifecycle management."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.error import URLError
from urllib.request import urlopen

import psutil

from ..config import load_config


class ProcessError(RuntimeError):
    """Bridge process could not be identified or safely controlled."""


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    username: str
    executable: str
    cmdline: tuple[str, ...]


class ProcessBackend(Protocol):
    def listeners(self, port: int) -> list[ProcessInfo]: ...

    def terminate(self, pid: int, timeout_s: float) -> None: ...


class PsutilProcessBackend:
    """Inspect TCP listeners and terminate one verified process only."""

    def listeners(self, port: int) -> list[ProcessInfo]:
        found: list[ProcessInfo] = []
        for connection in psutil.net_connections(kind="tcp"):
            if connection.status != psutil.CONN_LISTEN or not connection.laddr:
                continue
            if int(connection.laddr.port) != port or connection.pid is None:
                continue
            try:
                process = psutil.Process(connection.pid)
                found.append(
                    ProcessInfo(
                        pid=process.pid,
                        username=process.username(),
                        executable=process.exe(),
                        cmdline=tuple(process.cmdline()),
                    )
                )
            except (psutil.AccessDenied, psutil.NoSuchProcess) as exc:
                raise ProcessError(f"cannot inspect listener PID {connection.pid}") from exc
        return found

    def terminate(self, pid: int, timeout_s: float) -> None:
        process = psutil.Process(pid)
        process.terminate()
        try:
            process.wait(timeout=timeout_s)
        except psutil.TimeoutExpired as exc:
            raise ProcessError(
                f"Bridge PID {pid} did not stop; refusing broad or forced kill"
            ) from exc


def current_identity() -> str:
    """Return the effective Windows identity without interpolating shell input."""

    if os.name == "nt":
        completed = subprocess.run(
            ["whoami.exe"], capture_output=True, text=True, check=False, timeout=5
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    return getpass.getuser()


def is_sandbox_identity(identity: str) -> bool:
    return (
        identity.strip().casefold().endswith("\\codexsandboxoffline")
        or identity.strip().casefold() == "codexsandboxoffline"
    )


class BridgeProcessManager:
    """Start and stop only the verified Bridge listener for the configured port."""

    def __init__(
        self,
        config_path: Path,
        *,
        backend: ProcessBackend | None = None,
        identity_provider: Callable[[], str] = current_identity,
        launcher: Callable[[list[str], Path, Path, Path], None] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config_path = config_path.resolve(strict=False)
        self.backend = backend or PsutilProcessBackend()
        self.identity_provider = identity_provider
        self.launcher = launcher or self._launch
        self.sleeper = sleeper

    def status(self) -> dict[str, object]:
        config = load_config(self.config_path)
        listeners = self.backend.listeners(config.port)
        if not listeners:
            return {"state": "stopped", "pid": None, "owner": None, "healthy": False}
        if len(listeners) != 1 or not self._is_bridge(listeners[0]):
            return {
                "state": "conflict",
                "pid": listeners[0].pid if len(listeners) == 1 else None,
                "owner": listeners[0].username if len(listeners) == 1 else None,
                "healthy": False,
                "error": "configured port is owned by an unverified or ambiguous process",
            }
        info = listeners[0]
        return {
            "state": "running",
            "pid": info.pid,
            "owner": info.username,
            "sandbox_identity": is_sandbox_identity(info.username),
            "healthy": self._health(config.host, config.port),
        }

    def start(self, *, timeout_s: float = 10.0) -> dict[str, object]:
        state = self.status()
        if state["state"] == "running":
            if state.get("sandbox_identity"):
                raise ProcessError(
                    "Bridge is running under CodexSandboxOffline; "
                    "stop it from a normal user session"
                )
            return state
        if state["state"] == "conflict":
            raise ProcessError(str(state.get("error")))
        identity = self.identity_provider()
        if is_sandbox_identity(identity):
            raise ProcessError("refusing to create a long-lived Bridge under CodexSandboxOffline")
        executable = shutil.which("codex-chatgpt-bridge")
        command = [executable] if executable else [sys.executable, "-m", "codex_chatgpt_bridge.cli"]
        command.extend(["--config", str(self.config_path), "run"])
        log_dir = self.config_path.parent / "manager-logs"
        self.launcher(
            command, self.config_path.parent, log_dir / "bridge.out.log", log_dir / "bridge.err.log"
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            state = self.status()
            if state["state"] == "running" and state.get("healthy"):
                return state
            self.sleeper(0.1)
        raise ProcessError("Bridge start did not produce a verified healthy listener")

    def stop(self, *, timeout_s: float = 10.0) -> dict[str, object]:
        state = self.status()
        if state["state"] == "stopped":
            return state
        if state["state"] != "running" or not isinstance(state.get("pid"), int):
            raise ProcessError("refusing to stop an unverified listener")
        self.backend.terminate(int(state["pid"]), timeout_s)
        stopped = self.status()
        if stopped["state"] != "stopped":
            raise ProcessError(
                "verified Bridge process stopped but configured port is still occupied"
            )
        return stopped

    def restart(self) -> dict[str, object]:
        self.stop()
        return self.start()

    def _is_bridge(self, info: ProcessInfo) -> bool:
        parts = [part.casefold() for part in info.cmdline]
        joined = " ".join(parts)
        marker = "codex-chatgpt-bridge" in joined or "codex_chatgpt_bridge.cli" in joined
        run_command = "run" in parts
        config_marker = str(self.config_path).casefold() in parts
        return marker and run_command and config_marker

    @staticmethod
    def _health(host: str, port: int) -> bool:
        if host not in {"127.0.0.1", "localhost", "::1"}:
            return False
        try:
            with urlopen(f"http://{host}:{port}/healthz", timeout=1.0) as response:
                return response.status == 200
        except (OSError, URLError):
            return False

    @staticmethod
    def _launch(command: list[str], cwd: Path, stdout_path: Path, stderr_path: Path) -> None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
            subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                close_fds=True,
                creationflags=creationflags,
            )
