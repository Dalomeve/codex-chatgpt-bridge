from __future__ import annotations

from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, add_grant, load_config, save_config
from codex_chatgpt_bridge.manager.agent import ManagerAgent
from codex_chatgpt_bridge.manager.grants import (
    GrantError,
    GrantRepository,
    classify_grant_change,
)
from codex_chatgpt_bridge.manager.models import GrantState, ManagementAction
from codex_chatgpt_bridge.manager.service import BridgeManager


class UnusedComponent:
    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected component call: {name}")


def _manager(path: Path, repository: GrantRepository | None = None) -> BridgeManager:
    return BridgeManager(
        path,
        grants=repository or GrantRepository(path),
        sessions=UnusedComponent(),  # type: ignore[arg-type]
        processes=UnusedComponent(),  # type: ignore[arg-type]
        tunnel=UnusedComponent(),  # type: ignore[arg-type]
    )


def _config_with_grant(
    config_path: Path,
    grant_path: Path,
    *,
    read: bool = True,
    write: bool = False,
    execute: bool = False,
) -> None:
    config = add_grant(
        BridgeConfig(auth_token="auth-secret", connector_secret="connector-secret"),
        path=grant_path,
        name="study",
        read=read,
        write=write,
        execute=execute,
    )
    save_config(config, config_path)


def test_new_grant_defaults_to_read_only_and_preserves_secrets(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    save_config(
        BridgeConfig(auth_token="auth-secret", connector_secret="connector-secret"), config_path
    )
    repository = GrantRepository(config_path)

    change = repository.plan_add(str(tmp_path / "paper"))
    assert change.delta.requires_confirmation is False
    result = repository.apply(change)

    assert result is not None
    assert result.read is True
    assert result.write is False
    assert result.execute is False
    loaded = load_config(config_path)
    assert loaded.auth_token == "auth-secret"
    assert loaded.connector_secret == "connector-secret"


def test_grant_mutation_preserves_unknown_toml_and_comments(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """# operator comment
host = "127.0.0.1"
port = 8766
auth_token = "auth-secret"
connector_secret = "connector-secret"
trust_mode = "restricted"
tool_profile = "delegate"
enable_codex_tasks = true
max_file_chars = 200000
max_write_chars = 400000
operator_extension = "keep-me"

[model_selection]
allowed_models = []
""",
        encoding="utf-8",
    )
    repository = GrantRepository(config_path)

    repository.apply(repository.plan_add(str(tmp_path / "paper")))
    result = config_path.read_text(encoding="utf-8")

    assert "# operator comment" in result
    assert 'operator_extension = "keep-me"' in result
    assert 'auth_token = "auth-secret"' in result
    assert 'connector_secret = "connector-secret"' in result


def test_read_only_to_same_state_is_not_escalation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    project = tmp_path / "study"
    _config_with_grant(config_path, project)

    change = GrantRepository(config_path).plan_modify("study", read=True)

    assert change.delta.requires_confirmation is False
    assert change.delta.decreases == ()


@pytest.mark.parametrize(
    ("permission", "expected"),
    [("write", "write: false -> true"), ("execute", "execute: false -> true")],
)
def test_permission_false_to_true_is_escalation(
    tmp_path: Path, permission: str, expected: str
) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")

    change = GrantRepository(config_path).plan_modify("study", **{permission: True})

    assert change.delta.requires_confirmation is True
    assert expected in change.delta.increases


def test_read_false_to_true_is_escalation_for_existing_grant(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study", read=False)

    change = GrantRepository(config_path).plan_modify("study", read=True)

    assert change.delta.increases == ("read: false -> true",)


def test_new_write_grant_is_escalation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)

    change = GrantRepository(config_path).plan_add(str(tmp_path / "paper"), write=True)

    assert change.delta.increases == ("write: false -> true",)


def test_scope_widening_is_escalation_and_narrowing_is_decrease(tmp_path: Path) -> None:
    wide = GrantState(path=str(tmp_path / "project"))
    narrow = GrantState(path=str(tmp_path / "project" / "a"))

    widening = classify_grant_change(narrow, wide)
    narrowing = classify_grant_change(wide, narrow)

    assert any(item.startswith("scope widened") for item in widening.increases)
    assert any(item.startswith("scope narrowed") for item in narrowing.decreases)
    assert narrowing.requires_confirmation is False


@pytest.mark.parametrize("permission", ["write", "execute"])
def test_permission_true_to_false_is_decrease(tmp_path: Path, permission: str) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study", write=True, execute=True)

    change = GrantRepository(config_path).plan_modify("study", **{permission: False})

    assert change.delta.requires_confirmation is False
    assert f"{permission}: true -> false" in change.delta.decreases


def test_revoke_is_decrease(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")

    change = GrantRepository(config_path).plan_revoke("study")

    assert change.delta.increases == ()
    assert change.delta.decreases == ("grant revoked",)


def test_unconfirmed_and_ambiguous_answers_do_not_mutate(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")
    agent = ManagerAgent(_manager(config_path))

    proposed = agent.handle("把 study 的 write 打开")
    ambiguous = agent.handle("继续")

    assert proposed.status == "confirmation_required"
    assert ambiguous.status == "confirmation_required"
    assert GrantRepository(config_path).resolve("study").write is False


def test_explicit_confirmation_is_one_shot(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")
    agent = ManagerAgent(_manager(config_path))

    assert agent.handle("把 study 的 write 打开").status == "confirmation_required"
    confirmed = agent.handle("确认")
    replay = agent.handle("确认")

    assert confirmed.status == "ok"
    assert GrantRepository(config_path).resolve("study").write is True
    assert replay.status == "error"


def test_confirmation_cannot_cross_path_or_permission_change(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")
    agent = ManagerAgent(_manager(config_path))
    proposed = agent.handle("把 study 的 write 打开")
    assert proposed.status == "confirmation_required"

    # A separate writer changes the exact confirmed state before execution.
    repository = GrantRepository(config_path)
    execute_change = repository.plan_modify("study", execute=True)
    repository.apply(execute_change)

    confirmed = agent.handle("确认")
    current = GrantRepository(config_path).resolve("study")
    assert confirmed.status == "error"
    assert current.write is False
    assert current.execute is True


def test_read_back_mismatch_fails_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    repository = GrantRepository(config_path)
    change = repository.plan_add(str(tmp_path / "paper"))
    monkeypatch.setattr(repository, "list", lambda: [])

    with pytest.raises(GrantError, match="read-back"):
        repository.apply(change)


def test_default_add_via_agent_mutates_without_confirmation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    save_config(BridgeConfig(), config_path)
    agent = ManagerAgent(_manager(config_path))

    response = agent.handle(f"把 {tmp_path / 'paper'} 加入 workspace")

    assert response.status == "ok"
    grant = GrantRepository(config_path).resolve(str(tmp_path / "paper"))
    assert (grant.read, grant.write, grant.execute) == (True, False, False)


def test_structured_grant_escalation_uses_same_confirmation_gate(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    _config_with_grant(config_path, tmp_path / "study")
    agent = ManagerAgent(_manager(config_path))

    response = agent.submit(
        ManagementAction(action="grant_modify", arguments={"path": "study", "execute": True})
    )

    assert response.status == "confirmation_required"
    assert response.confirmation is not None
    assert response.confirmation.canonical_path == str((tmp_path / "study").resolve())
