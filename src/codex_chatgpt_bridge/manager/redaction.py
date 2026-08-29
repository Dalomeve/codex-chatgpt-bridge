"""Shared secret redaction for every Manager-facing free-text field."""

from __future__ import annotations

import re

_PATTERNS = (
    re.compile(
        r"(?i)\b(?:auth_token|connector_secret|runtime_api_key|api[_-]?key|"
        r"password|cookie|credential|token|secret)\b\s*[:=]\s*[\"']?[^\s\"']+"
    ),
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"(?i)\b(?:sk|rk)-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)(https?://[^\s\"']*/mcp/)[^\s\"']+"),
    re.compile(r"(?i)(/mcp/)[A-Za-z0-9._~-]{12,}"),
)


def redact_text(value: str, *, limit: int = 300) -> str:
    """Collapse and redact common secret-bearing text before returning it."""

    text = " ".join(value.split())
    for pattern in _PATTERNS:
        text = pattern.sub(
            lambda match: f"{match.group(1)}[redacted]" if match.lastindex else "[redacted]",
            text,
        )
    return text[:limit]
