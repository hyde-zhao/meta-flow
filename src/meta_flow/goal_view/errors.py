"""GoalView error codes and actionable error type (SPEC-R5-VIEW)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

DENIED = "DENIED"
REFRESH_REQUIRED = "REFRESH_REQUIRED"
INVALID_CURSOR = "INVALID_CURSOR"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
MISSING_SOURCE = "MISSING_SOURCE"
GENERATION_FAILED = "GENERATION_FAILED"
NOT_FOUND = "NOT_FOUND"
CONFLICT = "CONFLICT"
BLOCKED = "BLOCKED"
CORRUPT_SNAPSHOT = "CORRUPT_SNAPSHOT"

ERROR_CODES = frozenset(
    {
        DENIED,
        REFRESH_REQUIRED,
        INVALID_CURSOR,
        INVALID_ARGUMENT,
        IDEMPOTENCY_CONFLICT,
        MISSING_SOURCE,
        GENERATION_FAILED,
        NOT_FOUND,
        CONFLICT,
        BLOCKED,
        CORRUPT_SNAPSHOT,
    }
)


class ViewError(Exception):
    """Actionable GoalView rejection: object, rule, alternative and evidence."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        obj: str = "",
        rule: str = "",
        alternative: str = "",
        evidence: str = "",
        details: Mapping[str, Any] | None = None,
        missing: Iterable[str] = (),
        suppliers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.obj = obj
        self.rule = rule
        self.alternative = alternative
        self.evidence = evidence
        merged: dict[str, Any] = dict(details or {})
        missing_list = [str(item) for item in missing]
        if missing_list:
            merged["missing"] = missing_list
        if suppliers:
            merged["suppliers"] = dict(suppliers)
        self.details = merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.obj,
            "rule": self.rule,
            "alternative": self.alternative,
            "evidence": self.evidence,
            "details": dict(self.details),
        }

    def __str__(self) -> str:  # pragma: no cover - formatting convenience
        parts = [f"[{self.code}] {self.message}"]
        if self.obj:
            parts.append(f"object={self.obj}")
        if self.rule:
            parts.append(f"rule={self.rule}")
        if self.alternative:
            parts.append(f"下一步: {self.alternative}")
        return " ".join(parts)
