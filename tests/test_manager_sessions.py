from __future__ import annotations

from pathlib import Path

import pytest

from codex_chatgpt_bridge.codex_sessions import CodexSessionRecord, CodexSessionStore
from codex_chatgpt_bridge.manager.sessions import SessionError, SessionManager

BRIDGE_1 = "11111111-1111-4111-8111-111111111111"
BRIDGE_2 = "22222222-2222-4222-8222-222222222222"
CODEX_1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _record(
    bridge_id: str,
    *,
    codex_id: str | None,
    updated_at: str,
    final_message: str = "done",
) -> CodexSessionRecord:
    return CodexSessionRecord(
        bridge_session_id=bridge_id,
        codex_session_id=codex_id,
        cwd="D:\\project",
        created_at="2026-08-29T01:00:00+00:00",
        updated_at=updated_at,
        final_message=final_message,
    )


def test_open_recent_falls_back_to_next_session_with_codex_id(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    store = CodexSessionStore(store_path)
    store.upsert(_record(BRIDGE_1, codex_id=CODEX_1, updated_at="2026-08-29T01:00:00Z"))
    store.upsert(_record(BRIDGE_2, codex_id=None, updated_at="2026-08-29T02:00:00Z"))
    opened: list[str] = []
    manager = SessionManager(
        tmp_path / "config.toml", session_store_path=store_path, opener=opened.append
    )

    result = manager.open_recent()

    assert result.bridge_session_id == BRIDGE_1
    assert opened == [f"codex://threads/{CODEX_1}"]


def test_open_recent_without_codex_id_fails(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    CodexSessionStore(store_path).upsert(
        _record(BRIDGE_1, codex_id=None, updated_at="2026-08-29T01:00:00Z")
    )
    manager = SessionManager(
        tmp_path / "config.toml", session_store_path=store_path, opener=lambda _: None
    )

    with pytest.raises(SessionError, match="no Bridge session"):
        manager.open_recent()


def test_bridge_and_codex_id_lookup_open_same_thread(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    CodexSessionStore(store_path).upsert(
        _record(BRIDGE_1, codex_id=CODEX_1, updated_at="2026-08-29T01:00:00Z")
    )
    opened: list[str] = []
    manager = SessionManager(
        tmp_path / "config.toml", session_store_path=store_path, opener=opened.append
    )

    assert manager.open(BRIDGE_1).codex_session_id == CODEX_1
    assert manager.open(CODEX_1).bridge_session_id == BRIDGE_1
    assert opened == [f"codex://threads/{CODEX_1}", f"codex://threads/{CODEX_1}"]


@pytest.mark.parametrize(
    "identifier",
    ["not-a-uuid", f"{BRIDGE_1};Start-Process calc", f"{BRIDGE_1}/../../evil"],
)
def test_malformed_or_injected_session_id_never_reaches_opener(
    tmp_path: Path, identifier: str
) -> None:
    opened: list[str] = []
    manager = SessionManager(
        tmp_path / "config.toml",
        session_store_path=tmp_path / "sessions.json",
        opener=opened.append,
    )

    with pytest.raises(SessionError, match="canonical UUID"):
        manager.open(identifier)
    assert opened == []


def test_session_summary_redacts_secret_like_final_message(tmp_path: Path) -> None:
    store_path = tmp_path / "sessions.json"
    CodexSessionStore(store_path).upsert(
        _record(
            BRIDGE_1,
            codex_id=CODEX_1,
            updated_at="2026-08-29T01:00:00Z",
            final_message="token=supersecretvalue /mcp/abcdefghijklmnop",
        )
    )
    manager = SessionManager(
        tmp_path / "config.toml", session_store_path=store_path, opener=lambda _: None
    )

    summary = manager.list()[0].final_message_summary

    assert "supersecretvalue" not in summary
    assert "abcdefghijklmnop" not in summary
    assert "[redacted]" in summary
