from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from codex_chatgpt_bridge.config import (
    BridgeConfig,
    BridgeGrant,
    ModelCapabilityConfig,
    ModelSelectionConfig,
)
from codex_chatgpt_bridge.gateway import LocalGateway
from codex_chatgpt_bridge.process_tree import ProcessIdentity

SESSION_ID = "019ee9e9-ecb8-72e3-a495-43674e1d7576"
EXPECTED_MESSAGES = (
    "DEFAULT DELEGATION TEST OK",
    "MANUAL DELEGATION TEST OK",
    "AUTO DELEGATION TEST OK",
    "START SESSION TEST OK",
    "CONTINUE SESSION TEST OK",
)


def _gateway(tmp_path: Path) -> LocalGateway:
    return LocalGateway(
        BridgeConfig(
            trust_mode="restricted",
            tool_profile="delegate",
            enable_codex_tasks=True,
            grants=[BridgeGrant(path=tmp_path, read=True, write=False, execute=True)],
            model_selection=ModelSelectionConfig(
                allowed_models=["gpt-test"],
                models=[
                    ModelCapabilityConfig(
                        model="gpt-test",
                        reasoning_efforts=["low"],
                    )
                ],
            ),
        ),
        config_path=tmp_path / "config.toml",
        session_store_path=tmp_path / "sessions.json",
    )


def _install_subprocess_spy(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict[str, Any]],
) -> None:
    class FakeWriter:
        def __init__(self, process: FakeProcess) -> None:
            self.process = process
            self.data = bytearray()

        def write(self, data: bytes) -> None:
            self.data.extend(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            prompt = self.data.decode("utf-8")
            calls.append(
                {
                    "argv": list(self.process.command),
                    "stdin": bytes(self.data),
                    "stdin_config": self.process.kwargs.get("stdin"),
                }
            )
            output_path = Path(
                self.process.command[self.process.command.index("--output-last-message") + 1]
            )
            final_message = next(
                (message for message in EXPECTED_MESSAGES if message in prompt),
                "Ready. Please provide the specific task you want me to execute.",
            )
            output_path.write_text(final_message, encoding="utf-8")

        async def wait_closed(self) -> None:
            return None

    class FakeProcess:
        returncode = 0
        pid = 4242

        def __init__(self, command: tuple[str, ...], kwargs: dict[str, Any]) -> None:
            self.command = command
            self.kwargs = kwargs
            self.stdin = FakeWriter(self)
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            stdout = f'{{"type":"thread.started","thread_id":"{SESSION_ID}"}}\n'
            self.stdout.feed_data(stdout.encode())
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            raise AssertionError("the prompt transport test must not time out")

    async def fake_create_subprocess_exec(*command: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(command, kwargs)

    class FakeTreeOwner:
        @staticmethod
        def subprocess_kwargs() -> dict[str, object]:
            return {}

        def attach(self, pid: int) -> ProcessIdentity:
            return ProcessIdentity(pid=pid, executable="codex", created_at="fake-created")

        async def terminate(self, process: FakeProcess) -> None:
            raise AssertionError("the prompt transport test must not time out")

        def close(self) -> None:
            return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr("codex_chatgpt_bridge.gateway.ProcessTreeOwner", FakeTreeOwner)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode_args", "expected_message"),
    [
        ({}, "DEFAULT DELEGATION TEST OK"),
        (
            {
                "model_mode": "manual",
                "model": "gpt-test",
                "reasoning_effort": "low",
            },
            "MANUAL DELEGATION TEST OK",
        ),
        (
            {
                "model_mode": "auto",
                "model": "gpt-test",
                "reasoning_effort": "low",
            },
            "AUTO DELEGATION TEST OK",
        ),
    ],
)
async def test_delegate_sends_complete_prompt_as_explicit_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode_args: dict[str, str],
    expected_message: str,
) -> None:
    gateway = _gateway(tmp_path)
    calls: list[dict[str, Any]] = []
    _install_subprocess_spy(monkeypatch, calls)
    task = (
        f"仅返回：\n{expected_message}\n"
        'Windows 路径: "D:\\agentstart\\study"\n'
        "说明: 保留中文、多行、冒号与引号。"
    )

    result = await gateway.codex_delegate(
        task=task,
        permission_level="read_only",
        target_paths=[str(tmp_path)],
        cwd=str(tmp_path),
        **mode_args,
    )

    assert result["returncode"] == 0
    assert result["final_message"] == expected_message
    assert len(calls) == 1
    assert calls[0]["argv"][-1] == "-"
    assert calls[0]["stdin_config"] == asyncio.subprocess.PIPE
    transported_prompt = calls[0]["stdin"].decode("utf-8")
    assert task in transported_prompt
    assert "Task:\n" + task in transported_prompt
    assert task not in calls[0]["argv"]


@pytest.mark.asyncio
async def test_persistent_start_and_continue_each_send_their_prompt_as_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _gateway(tmp_path)
    calls: list[dict[str, Any]] = []
    _install_subprocess_spy(monkeypatch, calls)

    started = await gateway.codex_session_start(
        prompt="仅返回：\nSTART SESSION TEST OK",
        cwd=str(tmp_path),
        sandbox_mode="read_only",
    )
    continued = await gateway.codex_session_continue(
        prompt="仅返回：\nCONTINUE SESSION TEST OK",
        bridge_session_id=started["bridge_session_id"],
        sandbox_mode="read_only",
    )

    assert started["final_message"] == "START SESSION TEST OK"
    assert continued["final_message"] == "CONTINUE SESSION TEST OK"
    assert calls[0]["argv"][-1] == "-"
    assert calls[0]["stdin"] == "仅返回：\nSTART SESSION TEST OK".encode()
    assert calls[1]["argv"][1:3] == ["exec", "resume"]
    assert calls[1]["argv"][-1] == "-"
    assert calls[1]["stdin"] == "仅返回：\nCONTINUE SESSION TEST OK".encode()
