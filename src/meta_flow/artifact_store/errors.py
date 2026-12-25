"""错误语义与后端失败分类（SPEC-R5-BLOB）。

所有对外错误均包含可操作信息：对象/引用、规则、替代路径与证据摘要。
错误与回执中不写入本机绝对路径、端点、桶、密钥或临时地址。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# 稳定错误码：调用方与测试按 code/rule 区分失败语义。
INVALID_ARGUMENT = "INVALID_ARGUMENT"
INVALID_REF = "INVALID_REF"
CROSS_PROJECT = "CROSS_PROJECT"
DENIED = "DENIED"
STALE = "STALE"
CONFLICT = "CONFLICT"
MISSING = "MISSING"
UNAVAILABLE = "UNAVAILABLE"
TIMEOUT = "TIMEOUT"
NOT_CONFIGURED = "NOT_CONFIGURED"
WRITE_FAILED = "WRITE_FAILED"
LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
UNSAFE_TARGET = "UNSAFE_TARGET"
CONFIG_INVALID = "CONFIG_INVALID"
STATE_INVALID = "STATE_INVALID"

# 敏感字段键（详情/回执防御性过滤）。
_SENSITIVE_KEY_FRAGMENTS = (
    "path",
    "endpoint",
    "bucket",
    "secret",
    "credential",
    "token",
    "password",
    "tmp",
    "temp",
)


def _sanitize_details(details: Mapping[str, Any]) -> dict[str, Any]:
    """过滤可能泄漏本机路径、端点、桶或凭据的详情字段。"""
    safe: dict[str, Any] = {}
    for key, value in details.items():
        lowered = str(key).lower()
        if any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS):
            continue
        if isinstance(value, Mapping):
            safe[key] = _sanitize_details(value)
        elif isinstance(value, (list, tuple)):
            safe[key] = [
                _sanitize_details(item) if isinstance(item, Mapping) else item
                for item in value
            ]
        else:
            safe[key] = value
    return safe


class ArtifactError(Exception):
    """面向调用方的可操作错误；不回显本机路径、端点、桶或密钥。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        rule: str | None = None,
        alternative: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.rule = rule
        self.alternative = alternative
        self.details = _sanitize_details(details or {})
        super().__init__(self._render())

    def _render(self) -> str:
        parts = [f"[{self.code}] {self.message}"]
        if self.rule:
            parts.append(f"(rule={self.rule})")
        if self.details:
            rendered = ", ".join(f"{key}={value!r}" for key, value in self.details.items())
            parts.append(f"details: {rendered}")
        if self.alternative:
            parts.append(f"下一步: {self.alternative}")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "rule": self.rule,
            "details": dict(self.details),
        }
        if self.alternative:
            data["alternative"] = self.alternative
        return data


class BackendFailure(Exception):
    """后端内部失败分类；由 store 转成带对象上下文的 ArtifactError。"""

    def __init__(self, kind: str, reason: str | None = None) -> None:
        self.kind = kind  # missing | denied | unavailable | timeout | conflict
        self.reason = reason
        super().__init__(f"{kind}:{reason or ''}")
