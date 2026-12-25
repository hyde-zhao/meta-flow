"""TaskFlow error taxonomy and actionable rejection semantics.

Every rejection or blocking reason carries the affected object, the rule that
was applied, an alternative path, and evidence references so that callers can
recover without guessing (DP-R5-01 section 4: DENIED / INPUT_GAP / STALE /
CONFLICT / EXPIRED / UNCERTAIN / MISSING / PARTIAL / UNKNOWN / BUSY).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

ERROR_CODES: frozenset[str] = frozenset(
    {
        "DENIED",
        "INPUT_GAP",
        "STALE",
        "CONFLICT",
        "EXPIRED",
        "UNCERTAIN",
        "MISSING",
        "PARTIAL",
        "UNKNOWN",
        "BUSY",
        "NOT_FOUND",
        "TASK_CLOSED",
        "INTERNAL",
    }
)


@dataclass
class BlockingReason:
    """A structured, actionable reason why an action is blocked."""

    code: str
    message: str
    target: str = ""
    rule: str = ""
    alternative: str = ""
    remediation: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.code not in ERROR_CODES:
            raise ValueError(f"unknown error code: {self.code}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.target,
            "target": self.target,
            "rule": self.rule,
            "alternative": self.alternative,
            "remediation": self.remediation,
            "details": dict(self.details),
        }


class TaskFlowError(Exception):
    """Domain error with machine-readable code and actionable context."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        target: str = "",
        rule: str = "",
        alternative: str = "",
        remediation: str = "",
        details: Mapping[str, Any] | None = None,
        evidence_refs: Iterable[str] = (),
        blocking_reasons: Iterable[BlockingReason] = (),
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.target = target
        self.rule = rule
        self.alternative = alternative
        self.remediation = remediation
        self.details: dict[str, Any] = dict(details or {})
        self.evidence_refs: tuple[str, ...] = tuple(evidence_refs)
        self.blocking_reasons: tuple[BlockingReason, ...] = tuple(blocking_reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.target,
            "target": self.target,
            "rule": self.rule,
            "alternative": self.alternative,
            "remediation": self.remediation,
            "details": dict(self.details),
            "evidence_refs": list(self.evidence_refs),
            "blocking_reasons": [b.to_dict() for b in self.blocking_reasons],
        }

    def __str__(self) -> str:  # pragma: no cover - convenience
        parts = [f"{self.code}: {self.message}"]
        if self.target:
            parts.append(f"object={self.target}")
        if self.rule:
            parts.append(f"rule={self.rule}")
        if self.alternative:
            parts.append(f"alternative={self.alternative}")
        return " | ".join(parts)
