from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from codex_chatgpt_bridge.codex_sessions import (
    CodexSessionRecord,
    CodexSessionStore,
    extract_thread_started_id,
)
from codex_chatgpt_bridge.config import BridgeConfig
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway, _CodexJobTimeout
from codex_chatgpt_bridge.mcp import _codex_tool_definitions

SESSION_ID = "019ee9e9-ecb8-72e3-a495-43674e1d7576"


def _gateway(tmp_path: Path, *, sessions_root: Path | None = None) -> LocalGateway:
    return LocalGateway(
        BridgeConfig(trust_mode="full_delegate", enable_codex_tasks=True),
        config_path=tmp_path / "config.toml",
        session_store_path=tmp_path / "sessions.json",
        codex_sessions_root=sessions_root or tmp_path / "rollouts",
    )


def _install_controlled_runner(
    gateway: LocalGateway,
    monkeypatch: pytest.MonkeyPatch,
    *,
    started: asyncio.Event,
    finish: asyncio.Event,
    calls: list[dict[str, Any]],
    returncode: int = 0,
    final_message: str = "done",
    stderr: str = "",
) -> None:
    async def fake_run(
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        cwd: Path,
        prompt: str,
    ) -> tuple[int, str, str]:
        runtime = gateway._job_runtimes[output_path]
        calls.append(
            {
                "command": command,
                "timeout": wait_timeout_s,
                "cwd": cwd,
                "prompt": prompt,
                "early_status": gateway._session_store.resolve(
                    runtime.bridge_session_id
                ).status,
            }
        )
        gateway._update_session(runtime.bridge_session_id, status="running", pid=4242)
        runtime.spawned.set()
        started.set()
        await finish.wait()
        output_path.write_text(final_message, encoding="utf-8")
        stdout = f'{{"type":"thread.started","thread_id":"{SESSION_ID}"}}\n'
        return returncode, stdout, stderr

    monkeypatch.setattr(gateway, "_run_codex_command", fake_run)
    monkeypatch.setattr(gateway, "_codex_path", lambda: "codex")


async def _wait_terminal(gateway: LocalGateway, bridge_session_id: str) -> dict[str, Any]:
    for _ in range(100):
        status = await gateway.codex_session_status(bridge_session_id=bridge_session_id)
        if status["session"]["status"] not in {"starting", "running"}:
            return status["session"]
        await asyncio.sleep(0)
    raise AssertionError("job did not reach a terminal state")


@pytest.mark.asyncio
async def test_background_returns_after_spawn_and_is_immediately_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )

    result = await gateway.codex_session_start(
        prompt="background", cwd=str(tmp_path), execution_mode="background"
    )

    assert result["status"] == "running"
    assert result["execution_mode"] == "background"
    assert result["returncode"] is None
    assert calls[0]["early_status"] == "starting"
    listed = await gateway.codex_session_list()
    assert listed["sessions"][0]["bridge_session_id"] == result["bridge_session_id"]
    finish.set()
    completed = await _wait_terminal(gateway, result["bridge_session_id"])
    assert completed["status"] == "completed"


@pytest.mark.asyncio
async def test_wait_mode_preserves_completed_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )

    request = asyncio.create_task(gateway.codex_session_start(prompt="wait", cwd=str(tmp_path)))
    await started.wait()
    assert not request.done()
    finish.set()
    result = await request

    assert result["status"] == "completed"
    assert result["returncode"] == 0
    assert result["final_message"] == "done"


@pytest.mark.asyncio
async def test_request_cancellation_does_not_cancel_supervised_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    request = asyncio.create_task(gateway.codex_session_start(prompt="wait", cwd=str(tmp_path)))
    await started.wait()
    bridge_session_id = (await gateway.codex_session_list())["sessions"][0]["bridge_session_id"]

    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert bridge_session_id in gateway._jobs
    finish.set()
    completed = await _wait_terminal(gateway, bridge_session_id)
    assert completed["status"] == "completed"


@pytest.mark.asyncio
async def test_background_job_completes_after_call_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    result = await gateway.codex_session_start(
        prompt="background", cwd=str(tmp_path), execution_mode="background"
    )
    finish.set()

    completed = await _wait_terminal(gateway, result["bridge_session_id"])

    assert completed["final_message"] == "done"
    assert completed["codex_session_id"] == SESSION_ID
    assert completed["completed_at"] is not None


@pytest.mark.asyncio
async def test_sequential_idempotency_returns_same_session_without_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    first = await gateway.codex_session_start(
        prompt="same",
        cwd=str(tmp_path),
        execution_mode="background",
        idempotency_key="caller-key",
    )
    second = await gateway.codex_session_start(
        prompt="same",
        cwd=str(tmp_path),
        execution_mode="background",
        idempotency_key="caller-key",
    )

    assert second["bridge_session_id"] == first["bridge_session_id"]
    assert len(calls) == 1
    finish.set()
    await _wait_terminal(gateway, first["bridge_session_id"])


@pytest.mark.asyncio
async def test_concurrent_idempotency_is_single_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )

    first, second = await asyncio.gather(
        gateway.codex_session_start(
            prompt="same",
            cwd=str(tmp_path),
            execution_mode="background",
            idempotency_key="concurrent-key",
        ),
        gateway.codex_session_start(
            prompt="same",
            cwd=str(tmp_path),
            execution_mode="background",
            idempotency_key="concurrent-key",
        ),
    )

    assert first["bridge_session_id"] == second["bridge_session_id"]
    assert len(calls) == 1
    finish.set()
    await _wait_terminal(gateway, first["bridge_session_id"])


@pytest.mark.asyncio
async def test_idempotency_conflict_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    first = await gateway.codex_session_start(
        prompt="first",
        cwd=str(tmp_path),
        execution_mode="background",
        idempotency_key="reused-key",
    )

    with pytest.raises(BridgeError, match="IDEMPOTENCY_KEY_CONFLICT"):
        await gateway.codex_session_start(
            prompt="different",
            cwd=str(tmp_path),
            execution_mode="background",
            idempotency_key="reused-key",
        )
    assert len(calls) == 1
    finish.set()
    await _wait_terminal(gateway, first["bridge_session_id"])


@pytest.mark.asyncio
async def test_original_idempotency_key_survives_a_later_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    first_started, first_finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway,
        monkeypatch,
        started=first_started,
        finish=first_finish,
        calls=calls,
    )
    first_finish.set()
    first = await gateway.codex_session_start(
        prompt="original", cwd=str(tmp_path), idempotency_key="original-key"
    )

    second_started, second_finish = asyncio.Event(), asyncio.Event()
    _install_controlled_runner(
        gateway,
        monkeypatch,
        started=second_started,
        finish=second_finish,
        calls=calls,
        final_message="continued",
    )
    second_finish.set()
    await gateway.codex_session_continue(
        prompt="continue",
        bridge_session_id=first["bridge_session_id"],
        idempotency_key="continue-key",
    )

    repeated = await gateway.codex_session_start(
        prompt="original", cwd=str(tmp_path), idempotency_key="original-key"
    )

    assert repeated["bridge_session_id"] == first["bridge_session_id"]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_without_idempotency_two_requests_spawn_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    first = await gateway.codex_session_start(
        prompt="same", cwd=str(tmp_path), execution_mode="background"
    )
    second = await gateway.codex_session_start(
        prompt="same", cwd=str(tmp_path), execution_mode="background"
    )

    assert first["bridge_session_id"] != second["bridge_session_id"]
    assert len(calls) == 2
    finish.set()
    await asyncio.gather(
        _wait_terminal(gateway, first["bridge_session_id"]),
        _wait_terminal(gateway, second["bridge_session_id"]),
    )


@pytest.mark.asyncio
async def test_wait_timeout_is_persisted_and_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    observed: list[float] = []

    async def timeout_runner(
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        cwd: Path,
        prompt: str,
    ) -> tuple[int, str, str]:
        del command, cwd, prompt
        observed.append(wait_timeout_s)
        gateway._job_runtimes[output_path].spawned.set()
        raise _CodexJobTimeout

    monkeypatch.setattr(gateway, "_run_codex_command", timeout_runner)
    monkeypatch.setattr(gateway, "_codex_path", lambda: "codex")

    with pytest.raises(BridgeError, match="timed out after 37 seconds"):
        await gateway.codex_session_start(prompt="timeout", cwd=str(tmp_path), wait_timeout_s=37)

    session = (await gateway.codex_session_list())["sessions"][0]
    assert observed == [37]
    assert session["status"] == "timed_out"
    assert session["returncode"] is None


@pytest.mark.asyncio
async def test_spawn_failure_is_persisted_before_wait_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)

    async def failed_runner(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        del args, kwargs
        raise OSError("spawn denied")

    monkeypatch.setattr(gateway, "_run_codex_command", failed_runner)
    monkeypatch.setattr(gateway, "_codex_path", lambda: "codex")

    with pytest.raises(BridgeError, match="spawn denied"):
        await gateway.codex_session_start(prompt="fail", cwd=str(tmp_path))

    session = (await gateway.codex_session_list())["sessions"][0]
    assert session["status"] == "failed"
    assert "OSError" in session["error"]


@pytest.mark.asyncio
async def test_nonzero_exit_is_terminal_failed_but_returns_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway,
        monkeypatch,
        started=started,
        finish=finish,
        calls=calls,
        returncode=9,
        stderr="failure",
    )
    finish.set()

    result = await gateway.codex_session_start(prompt="nonzero", cwd=str(tmp_path))

    assert result["status"] == "failed"
    assert result["returncode"] == 9
    assert result["stderr_tail"] == "failure"


@pytest.mark.asyncio
async def test_local_rollout_turn_context_populates_only_local_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollouts = tmp_path / "rollouts" / "2026" / "08" / "28"
    rollouts.mkdir(parents=True)
    rollout = rollouts / f"rollout-test-{SESSION_ID}.jsonl"
    rollout.write_text(
        json.dumps(
            {
                "type": "turn_context",
                "payload": {"model": "gpt-local", "effort": "high"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    gateway = _gateway(tmp_path, sessions_root=tmp_path / "rollouts")
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    finish.set()

    result = await gateway.codex_session_start(prompt="provenance", cwd=str(tmp_path))
    provenance = result["model_selection"]

    assert provenance["local_resolved"] == {
        "model": "gpt-local",
        "reasoning_effort": "high",
        "source": "codex_turn_context",
    }
    assert provenance["provider_reported"] == {"model": None, "source": None}
    assert provenance["effective"] == {
        "model": None,
        "reasoning_effort": None,
        "verification": "unknown",
    }


@pytest.mark.asyncio
async def test_missing_rollout_does_not_infer_local_or_provider_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    finish.set()

    result = await gateway.codex_session_start(prompt="no rollout", cwd=str(tmp_path))

    assert result["model_selection"]["local_resolved"]["source"] is None
    assert result["model_selection"]["provider_reported"]["model"] is None
    assert result["model_selection"]["effective"]["verification"] == "unknown"


def _record(tmp_path: Path, **updates: Any) -> CodexSessionRecord:
    base = CodexSessionRecord(
        bridge_session_id="bridge-1",
        cwd=str(tmp_path),
        created_at="2026-08-28T00:00:00+00:00",
        updated_at="2026-08-28T00:00:00+00:00",
        status="running",
        pid=999999,
        process_executable="codex.CMD",
        process_created_at="2026-08-28T00:00:00+00:00",
    )
    return base.model_copy(update=updates)


@pytest.mark.asyncio
async def test_restart_marks_missing_pid_interrupted(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    gateway._session_store.upsert(_record(tmp_path))

    await gateway.startup()

    record = gateway._session_store.resolve("bridge-1")
    assert record.status == "interrupted"
    assert "did not restart it" not in (record.error or "")


@pytest.mark.asyncio
async def test_restart_marks_matching_live_pid_orphaned_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    gateway._session_store.upsert(_record(tmp_path, pid=4242))
    monkeypatch.setattr("codex_chatgpt_bridge.gateway.process_identity_matches", lambda *args: True)

    await gateway.startup()

    record = gateway._session_store.resolve("bridge-1")
    assert record.status == "orphaned"
    assert "did not restart it" in (record.error or "")
    assert gateway._jobs == {}


@pytest.mark.asyncio
async def test_application_shutdown_terminates_owned_job_and_marks_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started = asyncio.Event()
    finish = asyncio.Event()

    class FakeProcess:
        returncode = None

    class FakeOwner:
        async def terminate(self, process: FakeProcess) -> None:
            assert process.returncode is None
            finish.set()

        def close(self) -> None:
            return None

    async def shutdown_runner(
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        cwd: Path,
        prompt: str,
    ) -> tuple[int, str, str]:
        del command, wait_timeout_s, cwd, prompt
        runtime = gateway._job_runtimes[output_path]
        runtime.process = FakeProcess()  # type: ignore[assignment]
        runtime.tree_owner = FakeOwner()  # type: ignore[assignment]
        gateway._update_session(runtime.bridge_session_id, status="running", pid=4242)
        runtime.spawned.set()
        started.set()
        await finish.wait()
        return 1, "", "terminated"

    monkeypatch.setattr(gateway, "_run_codex_command", shutdown_runner)
    monkeypatch.setattr(gateway, "_codex_path", lambda: "codex")
    result = await gateway.codex_session_start(
        prompt="shutdown", cwd=str(tmp_path), execution_mode="background"
    )
    await started.wait()

    await gateway.shutdown()

    record = gateway._session_store.resolve(result["bridge_session_id"])
    assert record.status == "interrupted"
    assert "shutdown" in (record.error or "")


def test_session_store_accepts_concurrent_atomic_upserts(tmp_path: Path) -> None:
    store = CodexSessionStore(tmp_path / "sessions.json")

    def write(index: int) -> None:
        store.upsert(
            _record(
                tmp_path,
                bridge_session_id=f"bridge-{index}",
                updated_at=f"2026-08-28T00:00:{index:02d}+00:00",
            )
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(write, range(40)))

    assert len(store.list()) == 40
    assert isinstance(json.loads(store.path.read_text(encoding="utf-8")), list)
    assert list(tmp_path.glob(".sessions.json.*.tmp")) == []


def test_legacy_store_fields_migrate_without_losing_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "sessions.json"
    path.write_text(
        json.dumps(
            [
                {
                    "bridge_session_id": "legacy",
                    "codex_session_id": None,
                    "cwd": str(tmp_path),
                    "created_at": "2026-08-28T00:00:00+00:00",
                    "updated_at": "2026-08-28T00:00:00+00:00",
                    "last_prompt": "old",
                    "last_final_message": "old result",
                    "last_returncode": 0,
                }
            ]
        ),
        encoding="utf-8",
    )

    record = CodexSessionStore(path).resolve("legacy")

    assert record.final_message == "old result"
    assert record.returncode == 0
    assert record.status == "completed"


def test_thread_started_parser_ignores_unrelated_item_uuid() -> None:
    unrelated = '{"type":"item.completed","item":{"id":"' + SESSION_ID + '"}}'

    assert extract_thread_started_id(unrelated) is None
    assert (
        extract_thread_started_id(
            f'{{"type":"thread.started","thread_id":"{SESSION_ID}"}}'
        )
        == SESSION_ID
    )


def test_delegate_schema_adds_explicit_lifecycle_contract() -> None:
    delegate = next(
        tool for tool in _codex_tool_definitions() if tool["name"] == "codex_delegate"
    )
    properties = delegate["inputSchema"]["properties"]
    output = delegate["outputSchema"]["properties"]

    assert properties["execution_mode"]["enum"] == ["wait", "background"]
    assert properties["execution_mode"]["default"] == "wait"
    assert properties["idempotency_key"]["maxLength"] == 200
    assert output["returncode"]["type"] == ["integer", "null"]
    assert "status" in output


@pytest.mark.asyncio
async def test_session_status_exposes_nested_model_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    finish.set()
    result = await gateway.codex_session_start(prompt="metadata", cwd=str(tmp_path))

    status = await gateway.codex_session_status(
        bridge_session_id=result["bridge_session_id"]
    )

    assert status["session"]["model_selection"]["requested"]["model"] is None
    assert status["session"]["model_selection"]["provider_reported"]["source"] is None
    assert status["session"]["model_selection"]["effective"]["verification"] == "unknown"


@pytest.mark.asyncio
async def test_running_session_rejects_continue_instead_of_spawning_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    calls: list[dict[str, Any]] = []
    _install_controlled_runner(
        gateway, monkeypatch, started=started, finish=finish, calls=calls
    )
    running = await gateway.codex_session_start(
        prompt="start", cwd=str(tmp_path), execution_mode="background"
    )

    with pytest.raises(BridgeError, match="SESSION_ALREADY_RUNNING"):
        await gateway.codex_session_continue(
            prompt="too soon", bridge_session_id=running["bridge_session_id"]
        )
    assert len(calls) == 1
    finish.set()
    await _wait_terminal(gateway, running["bridge_session_id"])
