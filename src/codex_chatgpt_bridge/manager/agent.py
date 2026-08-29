"""Small, strict natural-language adapter for deterministic Manager actions."""

from __future__ import annotations

import re

from .models import ACTION_NAMES, ManagementAction, ManagerResponse
from .redaction import redact_text
from .service import BridgeManager, PlannedAction

_CONFIRM = {"是", "允许", "确认", "授权", "yes", "confirm", "allow", "authorize"}
_REJECT = {"否", "不允许", "取消", "拒绝", "no", "cancel", "reject", "deny"}


class AgentParseError(ValueError):
    """Natural language request is outside the strict MVP grammar."""


class ManagerAgent:
    """Translate a narrow natural-language grammar into typed actions."""

    def __init__(self, manager: BridgeManager) -> None:
        self.manager = manager
        self._pending: PlannedAction | None = None

    def handle(self, text: str) -> ManagerResponse:
        """Handle a request or an explicit answer to the current confirmation."""

        normalized = text.strip()
        if self._pending is not None:
            answer = normalized.casefold()
            if answer in _CONFIRM:
                planned = self._pending
                self._pending = None
                try:
                    data = self.manager.execute(planned)
                except Exception as exc:
                    return ManagerResponse(
                        status="error",
                        action=planned.action.action,
                        message=redact_text(str(exc)),
                    )
                return ManagerResponse(status="ok", action=planned.action.action, data=data)
            if answer in _REJECT:
                action = self._pending.action.action
                self._pending = None
                return ManagerResponse(
                    status="rejected", action=action, message="权限提升未获授权，未执行 mutation。"
                )
            return ManagerResponse(
                status="confirmation_required",
                action=self._pending.action.action,
                confirmation=self._pending.confirmation,
                message=(
                    "该回答不是明确授权；mutation 未发生。请回答 是/允许/确认/授权，或明确拒绝。"
                ),
            )
        try:
            action = self.parse(normalized)
        except AgentParseError as exc:
            return ManagerResponse(status="error", message=str(exc))
        return self.submit(action)

    def submit(self, action: ManagementAction) -> ManagerResponse:
        """Submit a structured action through the same confirmation gate."""

        try:
            planned = self.manager.plan(action)
            if planned.confirmation is not None:
                self._pending = planned
                return ManagerResponse(
                    status="confirmation_required",
                    action=action.action,
                    confirmation=planned.confirmation,
                )
            data = self.manager.execute(planned)
            return ManagerResponse(status="ok", action=action.action, data=data)
        except Exception as exc:
            return ManagerResponse(
                status="error", action=action.action, message=redact_text(str(exc))
            )

    @staticmethod
    def parse(text: str) -> ManagementAction:
        """Parse supported Chinese operator phrases without producing shell text."""

        compact = " ".join(text.strip().split())
        exact: dict[str, str] = {
            "检查 Bridge": "bridge_status",
            "查看 Bridge 状态": "bridge_status",
            "启动 Bridge": "bridge_start",
            "停止 Bridge": "bridge_stop",
            "重启 Bridge": "bridge_restart",
            "查看 Tunnel 状态": "tunnel_status",
            "启动 Tunnel": "tunnel_start",
            "停止 Tunnel": "tunnel_stop",
            "重启 Tunnel": "tunnel_restart",
            "查看 workspace grants": "grant_list",
            "列出 workspace grants": "grant_list",
            "列出最近 Bridge 会话": "session_list",
            "打开最近的 Bridge 会话": "open_recent_bridge_session",
            "查看模型配置": "model_status",
            "查看 Bridge 安全状态": "security_status",
        }
        if compact in exact:
            return ManagementAction(action=exact[compact])  # type: ignore[arg-type]
        if compact in ACTION_NAMES:
            return ManagementAction(action=compact)  # type: ignore[arg-type]

        match = re.fullmatch(r"把\s+(.+?)\s+加入\s+workspace", compact, re.IGNORECASE)
        if match:
            return ManagementAction(action="grant_add", arguments={"path": _clean(match.group(1))})
        match = re.fullmatch(
            r"把\s+(.+?)\s+的\s+(read|write|execute)\s+(打开|开启|关掉|关闭)",
            compact,
            re.IGNORECASE,
        )
        if match:
            permission = match.group(2).lower()
            enabled = match.group(3) in {"打开", "开启"}
            return ManagementAction(
                action="grant_modify",
                arguments={"path": _clean(match.group(1)), permission: enabled},
            )
        match = re.fullmatch(r"撤销\s+(.+?)\s+的\s+workspace grant", compact, re.IGNORECASE)
        if match:
            return ManagementAction(
                action="grant_revoke", arguments={"path": _clean(match.group(1))}
            )
        match = re.fullmatch(r"查看\s+Bridge\s+会话\s+([^\s]+)", compact, re.IGNORECASE)
        if match:
            return ManagementAction(
                action="session_status", arguments={"session_id": match.group(1)}
            )
        match = re.fullmatch(r"打开\s+Bridge\s+会话\s+([^\s]+)", compact, re.IGNORECASE)
        if match:
            return ManagementAction(
                action="open_bridge_session", arguments={"session_id": match.group(1)}
            )
        raise AgentParseError(
            "无法安全映射该请求；请使用 usage 文档中的固定表达，或提交结构化 ManagementAction。"
        )


def _clean(value: str) -> str:
    return value.strip().strip("\"'")
