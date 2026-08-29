"""Configuration loading and writing for Codex ChatGPT Bridge."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from secrets import token_urlsafe
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

TrustMode = Literal["restricted", "full_delegate"]
ToolProfile = Literal["full", "delegate"]

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_REASONING_EFFORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class ModelCapabilityConfig(BaseModel):
    """Operator-maintained capability metadata for one policy-allowed model."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(max_length=200)
    reasoning_efforts: list[str]
    routing_hint: str | None = Field(default=None, max_length=1000)

    @field_validator("model")
    @classmethod
    def validate_model_id(cls, value: str) -> str:
        if not _MODEL_ID_RE.fullmatch(value):
            raise ValueError("model must be a non-empty model id without whitespace")
        return value

    @field_validator("reasoning_efforts")
    @classmethod
    def validate_reasoning_efforts(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("reasoning_efforts must not be empty")
        if len(values) != len(set(values)):
            raise ValueError("reasoning_efforts must not contain duplicates")
        if any(not _REASONING_EFFORT_RE.fullmatch(value) for value in values):
            raise ValueError("reasoning efforts must be non-empty ids without whitespace")
        return values


class ModelSelectionConfig(BaseModel):
    """Fail-closed policy and metadata for explicit Codex model selection."""

    model_config = ConfigDict(extra="forbid")

    allowed_models: list[str] = Field(default_factory=list)
    models: list[ModelCapabilityConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_policy(self) -> ModelSelectionConfig:
        if any(not _MODEL_ID_RE.fullmatch(value) for value in self.allowed_models):
            raise ValueError("allowed_models must contain non-empty model ids without whitespace")
        if len(self.allowed_models) != len(set(self.allowed_models)):
            raise ValueError("allowed_models must not contain duplicates")
        capability_ids = [item.model for item in self.models]
        if len(capability_ids) != len(set(capability_ids)):
            raise ValueError("model capability entries must not contain duplicate model ids")
        if set(capability_ids) != set(self.allowed_models):
            raise ValueError("model capability entries must exactly match allowed_models")
        return self


class BridgeGrant(BaseModel):
    """One user-approved local path grant."""

    path: Path
    name: str | None = None
    read: bool = True
    write: bool = False
    execute: bool = False

    @property
    def resolved_path(self) -> Path:
        """Return the expanded, absolute path without requiring it to exist."""

        return self.path.expanduser().resolve(strict=False)


class BridgeConfig(BaseModel):
    """Runtime configuration for the local bridge."""

    host: str = "127.0.0.1"
    port: int = 8766
    auth_token: str = Field(default_factory=lambda: token_urlsafe(32))
    connector_secret: str = Field(default_factory=lambda: token_urlsafe(32))
    trust_mode: TrustMode = "restricted"
    tool_profile: ToolProfile = "full"
    enable_codex_tasks: bool = False
    max_file_chars: int = 200_000
    max_write_chars: int = 400_000
    grants: list[BridgeGrant] = Field(default_factory=list)
    model_selection: ModelSelectionConfig = Field(default_factory=ModelSelectionConfig)
    model_selection_config_valid: bool = Field(default=True, exclude=True)
    model_selection_config_error: str | None = Field(default=None, exclude=True)


def default_config_path() -> Path:
    """Return the per-user config path."""

    return Path.home() / ".codex-chatgpt-bridge" / "config.toml"


def default_config() -> BridgeConfig:
    """Return a secure empty config."""

    return BridgeConfig()


def load_config(path: Path | None = None) -> BridgeConfig:
    """Load bridge config from TOML, returning the secure default if missing."""

    config_path = path or default_config_path()
    if not config_path.exists():
        return default_config()
    with config_path.open("rb") as handle:
        data = tomllib.load(handle)
    model_selection_data = data.pop("model_selection", None)
    config = BridgeConfig.model_validate(data)
    if model_selection_data is None:
        return config
    try:
        model_selection = ModelSelectionConfig.model_validate(model_selection_data)
    except ValidationError:
        return config.model_copy(
            update={
                "model_selection": ModelSelectionConfig(),
                "model_selection_config_valid": False,
                "model_selection_config_error": "invalid_model_selection_config",
            }
        )
    return config.model_copy(update={"model_selection": model_selection})


def save_config(config: BridgeConfig, path: Path | None = None) -> Path:
    """Write bridge config as TOML and return the path."""

    config_path = path or default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(_to_toml(config), encoding="utf-8")
    config_path.chmod(0o600)
    return config_path


def add_grant(
    config: BridgeConfig,
    *,
    path: Path,
    name: str | None,
    read: bool,
    write: bool,
    execute: bool,
) -> BridgeConfig:
    """Return a config with a grant added or replaced by resolved path."""

    grant = BridgeGrant(path=path, name=name, read=read, write=write, execute=execute)
    grant_path = grant.resolved_path
    grants = [item for item in config.grants if item.resolved_path != grant_path]
    grants.append(grant)
    return config.model_copy(update={"grants": grants})


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _string_array(values: list[str]) -> str:
    return "[" + ", ".join(_quote(value) for value in values) + "]"


def _to_toml(config: BridgeConfig) -> str:
    lines = [
        f"host = {_quote(config.host)}",
        f"port = {config.port}",
        f"auth_token = {_quote(config.auth_token)}",
        f"connector_secret = {_quote(config.connector_secret)}",
        f"trust_mode = {_quote(config.trust_mode)}",
        f"tool_profile = {_quote(config.tool_profile)}",
        f"enable_codex_tasks = {str(config.enable_codex_tasks).lower()}",
        f"max_file_chars = {config.max_file_chars}",
        f"max_write_chars = {config.max_write_chars}",
        "",
        "[model_selection]",
        f"allowed_models = {_string_array(config.model_selection.allowed_models)}",
        "",
    ]
    for model in config.model_selection.models:
        lines.append("[[model_selection.models]]")
        lines.append(f"model = {_quote(model.model)}")
        lines.append(f"reasoning_efforts = {_string_array(model.reasoning_efforts)}")
        if model.routing_hint:
            lines.append(f"routing_hint = {_quote(model.routing_hint)}")
        lines.append("")
    for grant in config.grants:
        lines.append("[[grants]]")
        lines.append(f"path = {_quote(str(grant.resolved_path))}")
        if grant.name:
            lines.append(f"name = {_quote(grant.name)}")
        lines.append(f"read = {str(grant.read).lower()}")
        lines.append(f"write = {str(grant.write).lower()}")
        lines.append(f"execute = {str(grant.execute).lower()}")
        lines.append("")
    return "\n".join(lines)
