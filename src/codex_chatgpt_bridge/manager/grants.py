"""Privilege policy and stale-safe TOML adapter for workspace grants."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import tomlkit
from tomlkit.container import Container
from tomlkit.items import AoT, Table

from ..security import is_relative_to, is_sensitive_path, resolve_user_path
from .models import GrantChange, GrantState, PrivilegeDelta


class GrantError(RuntimeError):
    """Grant plan or mutation failed closed."""


def canonical_path(raw_path: str | Path) -> Path:
    """Resolve a path using the same identity rule as Bridge authorization."""

    return resolve_user_path(str(raw_path))


def _contains_reparse_point(raw_path: str | Path) -> bool:
    """Reject existing symlink/junction components before canonicalization."""

    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path.home() / path
    parts = path.parts
    if not parts:
        return False
    current = Path(parts[0])
    for part in parts[1:]:
        current /= part
        try:
            stat = current.lstat()
        except OSError:
            continue
        attributes = int(getattr(stat, "st_file_attributes", 0))
        if current.is_symlink() or attributes & 0x400:
            return True
    return False


def _path_identity(path: str | Path) -> str:
    return os.path.normcase(str(canonical_path(path)))


def classify_grant_change(old: GrantState | None, new: GrantState | None) -> PrivilegeDelta:
    """Classify the exact privilege increase/decrease between two states."""

    increases: list[str] = []
    decreases: list[str] = []
    if old is None and new is not None:
        # A new read-only grant is the one explicit non-escalating creation case.
        if new.write:
            increases.append("write: false -> true")
        if new.execute:
            increases.append("execute: false -> true")
        return PrivilegeDelta(increases=tuple(increases), decreases=())
    if old is not None and new is None:
        return PrivilegeDelta(decreases=("grant revoked",))
    if old is None or new is None:  # pragma: no cover - exhaustive guard
        return PrivilegeDelta()

    for permission in ("read", "write", "execute"):
        before = bool(getattr(old, permission))
        after = bool(getattr(new, permission))
        if not before and after:
            increases.append(f"{permission}: false -> true")
        elif before and not after:
            decreases.append(f"{permission}: true -> false")

    old_path = canonical_path(old.path)
    new_path = canonical_path(new.path)
    if _path_identity(old_path) != _path_identity(new_path):
        if is_relative_to(old_path, new_path):
            increases.append(f"scope widened: {old_path} -> {new_path}")
        elif is_relative_to(new_path, old_path):
            decreases.append(f"scope narrowed: {old_path} -> {new_path}")
        else:
            increases.append(f"scope changed: {old_path} -> {new_path}")
            decreases.append(f"old scope removed: {old_path}")
    return PrivilegeDelta(increases=tuple(increases), decreases=tuple(decreases))


class GrantRepository:
    """Read and mutate only the grants array in an existing Bridge TOML config."""

    def __init__(self, config_path: Path, *, lock_timeout_s: float = 3.0) -> None:
        self.config_path = config_path.resolve(strict=False)
        self.lock_timeout_s = lock_timeout_s

    def list(self) -> list[GrantState]:
        """Return all grants without exposing any other configuration value."""

        document, _ = self._read_document()
        return self._states(document)

    def resolve(self, identifier: str) -> GrantState:
        """Resolve an exact path, grant name, or unique final path segment."""

        grants = self.list()
        raw = identifier.strip().strip("\"'")
        by_name = [
            grant for grant in grants if grant.name and grant.name.casefold() == raw.casefold()
        ]
        if len(by_name) == 1:
            return by_name[0]
        by_leaf = [grant for grant in grants if Path(grant.path).name.casefold() == raw.casefold()]
        if len(by_leaf) == 1:
            return by_leaf[0]
        resolved = _path_identity(raw)
        by_path = [grant for grant in grants if _path_identity(grant.path) == resolved]
        if len(by_path) == 1:
            return by_path[0]
        if len(by_name) + len(by_leaf) + len(by_path) > 1:
            raise GrantError(f"ambiguous grant identifier: {identifier}")
        raise GrantError(f"grant not found: {identifier}")

    def plan_add(
        self,
        path: str,
        *,
        name: str | None = None,
        read: bool = True,
        write: bool = False,
        execute: bool = False,
    ) -> GrantChange:
        """Plan a new grant; defaults are always read-only."""

        if _contains_reparse_point(path):
            raise GrantError("refusing grant path that traverses a symlink or reparse point")
        resolved = canonical_path(path)
        if is_sensitive_path(resolved):
            raise GrantError(f"refusing sensitive-looking grant path: {resolved}")
        document, digest = self._read_document()
        new = GrantState(path=str(resolved), name=name, read=read, write=write, execute=execute)
        old = self._find_exact(self._states(document), resolved)
        action = "modify" if old else "add"
        return GrantChange(
            action=action,
            source_digest=digest,
            old=old,
            new=new,
            delta=classify_grant_change(old, new),
        )

    def plan_modify(
        self,
        identifier: str,
        *,
        new_path: str | None = None,
        name: str | None = None,
        read: bool | None = None,
        write: bool | None = None,
        execute: bool | None = None,
    ) -> GrantChange:
        """Plan an exact modification from the current live state."""

        document, digest = self._read_document()
        old = self._resolve_from_states(self._states(document), identifier)
        if new_path is not None and _contains_reparse_point(new_path):
            raise GrantError("refusing grant path that traverses a symlink or reparse point")
        resolved = canonical_path(new_path or old.path)
        candidate = GrantState(
            path=str(resolved),
            name=old.name if name is None else name,
            read=old.read if read is None else read,
            write=old.write if write is None else write,
            execute=old.execute if execute is None else execute,
        )
        delta = classify_grant_change(old, candidate)
        if is_sensitive_path(resolved) and delta.requires_confirmation:
            raise GrantError(f"refusing privilege increase for sensitive-looking path: {resolved}")
        return GrantChange(
            action="modify",
            source_digest=digest,
            old=old,
            new=candidate,
            delta=delta,
        )

    def plan_revoke(self, identifier: str) -> GrantChange:
        """Plan removal of one exact grant."""

        document, digest = self._read_document()
        old = self._resolve_from_states(self._states(document), identifier)
        return GrantChange(
            action="revoke",
            source_digest=digest,
            old=old,
            new=None,
            delta=classify_grant_change(old, None),
        )

    def apply(self, change: GrantChange) -> GrantState | None:
        """Apply a previously planned change after exact live-state revalidation."""

        with self._lock():
            original = self.config_path.read_bytes()
            document, digest = self._read_document()
            if digest != change.source_digest:
                raise GrantError("stale grant plan: Bridge config changed after planning")
            current_states = self._states(document)
            current_old = (
                self._find_exact(current_states, canonical_path(change.old.path))
                if change.old
                else None
            )
            if current_old != change.old:
                raise GrantError(
                    "stale grant plan: current grant no longer matches confirmed state"
                )
            if (
                change.old is None
                and change.new is not None
                and self._find_exact(current_states, canonical_path(change.new.path)) is not None
            ):
                raise GrantError("stale grant plan: target grant now exists")

            grants = self._grant_array(document, create=True)
            if change.old is not None:
                self._remove_exact(grants, canonical_path(change.old.path))
            if change.new is not None:
                grants.append(self._state_table(change.new))

            encoded = tomlkit.dumps(document).encode("utf-8")
            self._atomic_replace(encoded, expected_digest=digest)
            read_back = self.list()
            actual = (
                self._find_exact(read_back, canonical_path(change.new.path)) if change.new else None
            )
            if actual != change.new:
                self._restore_if_unchanged(
                    original, expected_digest=hashlib.sha256(encoded).hexdigest()
                )
                raise GrantError("grant read-back did not match desired state")
            if change.old and change.new is None:
                removed = self._find_exact(read_back, canonical_path(change.old.path))
                if removed is not None:
                    self._restore_if_unchanged(
                        original, expected_digest=hashlib.sha256(encoded).hexdigest()
                    )
                    raise GrantError("grant read-back shows revoked grant still present")
            return actual

    def _read_document(self) -> tuple[Container, str]:
        if not self.config_path.exists():
            raise GrantError(f"Bridge config does not exist: {self.config_path}")
        raw = self.config_path.read_bytes()
        try:
            document = tomlkit.parse(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GrantError("Bridge config is not valid UTF-8 TOML") from exc
        return document, hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _grant_array(document: Container, *, create: bool) -> AoT:
        grants = document.get("grants")
        if grants is None and create:
            grants = tomlkit.aot()
            document["grants"] = grants
        if grants is None:
            return tomlkit.aot()
        if not isinstance(grants, AoT):
            raise GrantError("Bridge config grants must be an array of tables")
        return grants

    def _states(self, document: Container) -> list[GrantState]:
        states: list[GrantState] = []
        for item in self._grant_array(document, create=False):
            raw_path = item.get("path")
            if not isinstance(raw_path, str):
                raise GrantError("every grant must contain a string path")
            states.append(
                GrantState(
                    path=str(canonical_path(raw_path)),
                    name=item.get("name"),
                    read=bool(item.get("read", True)),
                    write=bool(item.get("write", False)),
                    execute=bool(item.get("execute", False)),
                )
            )
        return states

    @staticmethod
    def _find_exact(states: list[GrantState], path: Path) -> GrantState | None:
        identity = _path_identity(path)
        return next((state for state in states if _path_identity(state.path) == identity), None)

    def _resolve_from_states(self, states: list[GrantState], identifier: str) -> GrantState:
        raw = identifier.strip().strip("\"'")
        candidates = [
            state
            for state in states
            if (state.name and state.name.casefold() == raw.casefold())
            or Path(state.path).name.casefold() == raw.casefold()
        ]
        if not candidates:
            resolved = _path_identity(raw)
            candidates = [state for state in states if _path_identity(state.path) == resolved]
        unique = {state.path: state for state in candidates}
        if len(unique) != 1:
            reason = "ambiguous" if unique else "not found"
            raise GrantError(f"grant {reason}: {identifier}")
        return next(iter(unique.values()))

    @staticmethod
    def _state_table(state: GrantState) -> Table:
        item = tomlkit.table()
        item["path"] = state.path
        if state.name:
            item["name"] = state.name
        item["read"] = state.read
        item["write"] = state.write
        item["execute"] = state.execute
        return item

    @staticmethod
    def _remove_exact(grants: AoT, path: Path) -> None:
        identity = _path_identity(path)
        for index in range(len(grants) - 1, -1, -1):
            raw_path = grants[index].get("path")
            if isinstance(raw_path, str) and _path_identity(raw_path) == identity:
                del grants[index]

    def _atomic_replace(self, encoded: bytes, *, expected_digest: str) -> None:
        current = self.config_path.read_bytes()
        if hashlib.sha256(current).hexdigest() != expected_digest:
            raise GrantError("stale grant plan: config changed immediately before write")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.config_path.name}.", suffix=".tmp", dir=self.config_path.parent
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary_path.chmod(0o600)
            if hashlib.sha256(self.config_path.read_bytes()).hexdigest() != expected_digest:
                raise GrantError("stale grant plan: config changed during write preparation")
            os.replace(temporary_path, self.config_path)
            self.config_path.chmod(0o600)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _restore_if_unchanged(self, original: bytes, *, expected_digest: str) -> None:
        """Roll back a failed read-back only if no third party changed the new file."""

        if hashlib.sha256(self.config_path.read_bytes()).hexdigest() != expected_digest:
            return
        self._atomic_replace(original, expected_digest=expected_digest)

    @contextmanager
    def _lock(self) -> Iterator[None]:
        lock_path = self.config_path.with_suffix(f"{self.config_path.suffix}.manager.lock")
        deadline = time.monotonic() + self.lock_timeout_s
        descriptor: int | None = None
        while descriptor is None:
            try:
                descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                if time.monotonic() >= deadline:
                    raise GrantError(
                        "another Bridge Manager grant mutation is in progress"
                    ) from exc
                time.sleep(0.05)
        try:
            os.write(descriptor, str(os.getpid()).encode("ascii"))
            yield
        finally:
            os.close(descriptor)
            lock_path.unlink(missing_ok=True)
