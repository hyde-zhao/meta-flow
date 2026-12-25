"""Structured, actionable errors for the RoadmapExit module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

ERROR_CODES = frozenset(
    {
        "INVALID_ARGUMENT",
        "INVALID_RECEIPT",
        "INPUT_GAP",
        "ITEM_NOT_FOUND",
        "NO_SUCH_EXIT",
        "EXIT_NOT_CLOSING",
        "EXIT_NOT_PREPARED",
        "EXIT_ALREADY_CLOSED",
        "EXIT_CANCELLED",
        "FROZEN",
        "UNRESOLVED_RESPONSIBILITY",
        "ACTION_NOT_ALLOWED",
        "ITEM_ALREADY_DISPOSED",
        "STALE_ITEM_REV",
        "STALE_MANIFEST",
        "OLD_DECISION",
        "PHASE_MISMATCH",
        "PROJECT_MISMATCH",
        "REV_CONFLICT",
        "USER_CONFIRMATION_REQUIRED",
        "USER_CONFIRMATION_DENIED",
        "USER_CONFIRMATION_INVALID",
        "RECIPIENT_INVALID",
        "RECIPIENT_NOT_CONFIRMED",
        "RECIPIENT_NOT_AUTHORIZED",
        "SUCCESSOR_INVALID",
        "TRANSFER_SCOPE_INCOMPLETE",
        "CYCLE_DETECTED",
        "ACTIVE_EXECUTION_RIGHT",
        "UNKNOWN_EXTERNAL_EFFECT",
        "NO_RESPONSIBILITY_DESTINATION",
        "EVIDENCE_MISSING",
        "RELEASE_UNKNOWN",
        "RELEASE_UNVERIFIED",
        "NO_FIRST_RELEASE_PROOF",
        "UNCONTAINED_REMEDIATION",
        "BRANCH_UNVERIFIED",
        "PILOT_UNRESOLVED",
        "MAIN_HANDOFF_INCOMPLETE",
        "LEGACY_UNRESOLVED",
        "LEGACY_REPLACEMENT_UNVERIFIED",
        "LEGACY_ACCEPTANCE_NOT_ALLOWED",
        "UNVERIFIED_EXTERNAL_FACT",
        "EXIT_BLOCKED",
        "DISPOSITION_FAILED",
        "UNSUPPORTED_EXIT_KIND",
        "CONNECTION_LOST",
        "CONFLICT",
    }
)


class ExitError(Exception):
    """Error carrying actionable context (object, rule, alternative, evidence)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        obj: str | None = None,
        rule: str | None = None,
        alternative: str | None = None,
        remediation: str | None = None,
        evidence: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown ExitError code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.obj = obj
        self.rule = rule
        self.alternative = alternative
        self.remediation = remediation
        self.evidence = evidence
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.obj,
            "rule": self.rule,
            "alternative": self.alternative,
            "remediation": self.remediation,
            "evidence": self.evidence,
            "details": self.details,
        }

    def render(self) -> str:
        parts = [f"[{self.code}] {self.message}"]
        if self.obj:
            parts.append(f"对象={self.obj}")
        if self.rule:
            parts.append(f"规则={self.rule}")
        if self.alternative:
            parts.append(f"替代路径={self.alternative}")
        if self.remediation:
            parts.append(f"重试动作={self.remediation}")
        if self.evidence:
            parts.append(f"证据={self.evidence}")
        return "；".join(parts)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.render()


class SimulatedDisconnect(RuntimeError):
    """Raised by fault hooks to simulate a lost response/connection."""
