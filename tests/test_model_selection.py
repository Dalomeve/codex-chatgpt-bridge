from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from codex_chatgpt_bridge.config import (
    BridgeConfig,
    ModelCapabilityConfig,
    ModelSelectionConfig,
    load_config,
)
from codex_chatgpt_bridge.gateway import BridgeError, LocalGateway
from codex_chatgpt_bridge.mcp import _codex_tool_definitions

SESSION_ID = "019ee9e9-ecb8-72e3-a495-43674e1d7576"


def model_policy(*models: str) -> ModelSelectionConfig:
    return ModelSelectionConfig(
        allowed_models=list(models),
        models=[
            ModelCapabilityConfig(
                model=model,
                reasoning_efforts=["low", "high"],
                routing_hint=f"hint for {model}",
            )
            for model in models
        ],
    )


def gateway_with_policy(tmp_path: Path, *models: str) -> LocalGateway:
    return LocalGateway(
        BridgeConfig(
            enable_codex_tasks=True,
            trust_mode="full_delegate",
            model_selection=model_policy(*models),
        ),
        config_path=tmp_path / "config.toml",
        session_store_path=tmp_path / "sessions.json",
    )


def install_fake_codex(
    gateway: LocalGateway,
    monkeypatch: pytest.MonkeyPatch,
    commands: list[list[str]],
    *,
    returncode: int = 0,
) -> None:
    async def fake_run_codex_command(
        command: list[str],
        output_path: Path,
        wait_timeout_s: float,
        cwd: Path,
        prompt: str,
    ) -> tuple[int, str, str]:
        del wait_timeout_s, cwd, prompt
        commands.append(command)
        output_path.write_text("done", encoding="utf-8")
        return returncode, f'{{"session_id":"{SESSION_ID}"}}', "failed" if returncode else ""

    monkeypatch.setattr(gateway, "_run_codex_command", fake_run_codex_command)
    monkeypatch.setattr(gateway, "_codex_path", lambda: "codex")


@pytest.mark.asyncio
async def test_legacy_delegate_is_default_without_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    result = await gateway.codex_delegate(task="legacy", cwd=str(tmp_path))

    assert "--model" not in commands[0]
    assert "model_reasoning_effort" not in " ".join(commands[0])
    assert result["model_selection"] == {
        "model_mode": "default",
        "requested": {"model": None, "reasoning_effort": None},
        "local_resolved": {"model": None, "reasoning_effort": None, "source": None},
        "provider_reported": {"model": None, "source": None},
        "effective": {"model": None, "reasoning_effort": None, "verification": "unknown"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "reasoning_effort"),
    [("gpt-test", None), (None, "high")],
)
async def test_default_rejects_explicit_values_before_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    reasoning_effort: str | None,
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    with pytest.raises(BridgeError, match="default mode forbids"):
        await gateway.codex_delegate(
            task="invalid",
            cwd=str(tmp_path),
            model_mode="default",
            model=model,
            reasoning_effort=reasoning_effort,
        )

    assert commands == []


@pytest.mark.asyncio
async def test_manual_model_and_optional_reasoning_use_exact_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    first = await gateway.codex_delegate(
        task="model only", cwd=str(tmp_path), model_mode="manual", model="gpt-test"
    )
    second = await gateway.codex_delegate(
        task="with effort",
        cwd=str(tmp_path),
        model_mode="manual",
        model="gpt-test",
        reasoning_effort="high",
    )

    assert commands[0][commands[0].index("--model") + 1] == "gpt-test"
    assert "--config" not in commands[0]
    assert commands[1][commands[1].index("--model") + 1] == "gpt-test"
    assert commands[1][commands[1].index("--config") + 1] == ('model_reasoning_effort="high"')
    assert first["model_selection"]["requested"]["reasoning_effort"] is None
    assert second["model_selection"]["effective"]["model"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "model", "effort", "message"),
    [
        ("manual", None, None, "manual mode requires model"),
        ("auto", None, "high", "auto mode requires both"),
        ("auto", "gpt-test", None, "auto mode requires both"),
        ("auto", None, None, "auto mode requires both"),
    ],
)
async def test_incomplete_explicit_requests_are_rejected_without_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    model: str | None,
    effort: str | None,
    message: str,
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    with pytest.raises(BridgeError, match=message):
        await gateway.codex_delegate(
            task="invalid",
            cwd=str(tmp_path),
            model_mode=mode,  # type: ignore[arg-type]
            model=model,
            reasoning_effort=effort,
        )

    assert commands == []


@pytest.mark.asyncio
async def test_auto_complete_request_executes_without_second_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    result = await gateway.codex_delegate(
        task="routed",
        cwd=str(tmp_path),
        model_mode="auto",
        model="gpt-test",
        reasoning_effort="low",
    )

    assert commands[0][commands[0].index("--model") + 1] == "gpt-test"
    assert commands[0][commands[0].index("--config") + 1] == ('model_reasoning_effort="low"')
    assert result["model_selection"]["model_mode"] == "auto"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "effort", "message"),
    [
        ("not-allowed", None, "MODEL_NOT_ALLOWED"),
        ("gpt-test", "max", "REASONING_EFFORT_NOT_SUPPORTED"),
    ],
)
async def test_policy_rejections_happen_before_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    effort: str | None,
    message: str,
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    with pytest.raises(BridgeError, match=message):
        await gateway.codex_delegate(
            task="rejected",
            cwd=str(tmp_path),
            model_mode="manual",
            model=model,
            reasoning_effort=effort,
        )

    assert commands == []


@pytest.mark.asyncio
async def test_allowed_alias_is_passed_without_canonicalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-5.6")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    result = await gateway.codex_delegate(
        task="alias",
        cwd=str(tmp_path),
        model_mode="manual",
        model="gpt-5.6",
    )

    assert commands[0][commands[0].index("--model") + 1] == "gpt-5.6"
    assert result["model_selection"]["requested"]["model"] == "gpt-5.6"
    assert result["model_selection"]["effective"]["model"] is None


@pytest.mark.asyncio
async def test_allowed_unknown_availability_executes_and_provenance_stays_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    status = await gateway.bridge_status()
    metadata = status["model_selection"]["models"]["gpt-test"]
    assert metadata["allowed"] is True
    assert metadata["allowed_source"] == "config"
    assert metadata["verified_available"] == "unknown"
    assert metadata["availability_source"] is None
    assert metadata["capability_source"] == "config"
    assert metadata["routing_hint_source"] == "config"

    await gateway.codex_delegate(
        task="attempt unknown availability",
        cwd=str(tmp_path),
        model_mode="manual",
        model="gpt-test",
    )
    assert len(commands) == 1


@pytest.mark.asyncio
async def test_nonzero_codex_result_has_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test", "fallback-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands, returncode=1)

    result = await gateway.codex_delegate(
        task="fail once", cwd=str(tmp_path), model_mode="manual", model="gpt-test"
    )

    assert result["returncode"] == 1
    assert len(commands) == 1
    assert "fallback-test" not in commands[0]
    assert result["model_selection"]["requested"]["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_model_selection_does_not_raise_permission_or_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    result = await gateway.codex_delegate(
        task="inspect only",
        cwd=str(tmp_path),
        permission_level="read_only",
        model_mode="manual",
        model="gpt-test",
        reasoning_effort="high",
    )

    assert result["permission_level"] == "read_only"
    assert result["sandbox_mode"] == "read_only"
    assert commands[0][commands[0].index("--sandbox") + 1] == "read-only"
    assert "--dangerously-bypass-approvals-and-sandbox" not in commands[0]


@pytest.mark.asyncio
async def test_session_start_persists_requested_not_effective_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    started = await gateway.codex_session_start(
        prompt="start",
        cwd=str(tmp_path),
        model_mode="auto",
        model="gpt-test",
        reasoning_effort="high",
    )
    status = await gateway.codex_session_status(bridge_session_id=started["bridge_session_id"])
    session = status["session"]

    assert session["model_mode"] == "auto"
    assert session["requested_model"] == "gpt-test"
    assert session["requested_reasoning_effort"] == "high"
    assert session["effective_model"] is None
    assert session["effective_reasoning_effort"] is None
    assert session["effective_verification"] == "unknown"
    assert session["continue_model_override_supported"] is False
    assert session["continue_reasoning_override_supported"] is False


@pytest.mark.asyncio
async def test_delegate_continue_rejects_override_without_restart_or_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)
    started = await gateway.codex_delegate(task="start", cwd=str(tmp_path))

    with pytest.raises(BridgeError, match="SESSION_MODEL_OVERRIDE_UNSUPPORTED"):
        await gateway.codex_delegate(
            task="switch",
            bridge_session_id=started["bridge_session_id"],
            model_mode="manual",
            model="gpt-test",
        )

    assert len(commands) == 1


@pytest.mark.asyncio
async def test_direct_session_continue_returns_explicit_unsupported_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)

    with pytest.raises(BridgeError, match="SESSION_MODEL_OVERRIDE_UNSUPPORTED"):
        await gateway.codex_session_continue(
            prompt="do not switch",
            model="gpt-test",
            reasoning_effort="high",
        )

    assert commands == []


@pytest.mark.asyncio
async def test_default_continue_preserves_session_creation_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = gateway_with_policy(tmp_path, "gpt-test")
    commands: list[list[str]] = []
    install_fake_codex(gateway, monkeypatch, commands)
    started = await gateway.codex_session_start(
        prompt="start",
        cwd=str(tmp_path),
        model_mode="manual",
        model="gpt-test",
    )

    await gateway.codex_session_continue(
        prompt="continue", bridge_session_id=started["bridge_session_id"]
    )
    status = await gateway.codex_session_status(bridge_session_id=started["bridge_session_id"])

    assert commands[1][1:3] == ["exec", "resume"]
    assert "--model" not in commands[1]
    assert status["session"]["requested_model"] == "gpt-test"


@pytest.mark.parametrize(
    "model_section",
    [
        'allowed_models = "gpt-test"',
        'allowed_models = ["gpt-test"]\nunknown_field = true',
        (
            'allowed_models = ["gpt-test"]\n'
            '[[model_selection.models]]\nmodel = "other"\nreasoning_efforts = ["high"]'
        ),
        (
            'allowed_models = ["gpt-test"]\n'
            '[[model_selection.models]]\nmodel = "gpt-test"\nreasoning_efforts = []'
        ),
    ],
)
def test_malformed_model_config_fails_closed_without_breaking_default(
    tmp_path: Path, model_section: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'trust_mode = "full_delegate"\nenable_codex_tasks = true\n[model_selection]\n'
        + model_section
        + "\n",
        encoding="utf-8",
    )

    config = load_config(path)
    gateway = LocalGateway(config, config_path=path, session_store_path=tmp_path / "sessions.json")

    assert config.model_selection_config_valid is False
    assert config.model_selection.allowed_models == []
    assert (
        gateway._validate_model_selection(model_mode="default", model=None, reasoning_effort=None)[
            "model_mode"
        ]
        == "default"
    )
    with pytest.raises(BridgeError, match="MODEL_SELECTION_POLICY_ERROR"):
        gateway._validate_model_selection(
            model_mode="manual", model="gpt-test", reasoning_effort=None
        )


def test_empty_allowed_models_means_default_only(tmp_path: Path) -> None:
    gateway = gateway_with_policy(tmp_path)

    assert (
        gateway._validate_model_selection(model_mode="default", model=None, reasoning_effort=None)[
            "model_mode"
        ]
        == "default"
    )
    with pytest.raises(BridgeError, match="MODEL_NOT_ALLOWED"):
        gateway._validate_model_selection(
            model_mode="manual", model="gpt-test", reasoning_effort=None
        )


def test_session_continue_schema_does_not_claim_override_support() -> None:
    tools: list[dict[str, Any]] = _codex_tool_definitions()
    start = next(tool for tool in tools if tool["name"] == "codex_session_start")
    continuation = next(tool for tool in tools if tool["name"] == "codex_session_continue")

    assert {"model_mode", "model", "reasoning_effort"} <= set(start["inputSchema"]["properties"])
    assert "model" not in continuation["inputSchema"]["properties"]
    assert "reasoning_effort" not in continuation["inputSchema"]["properties"]
