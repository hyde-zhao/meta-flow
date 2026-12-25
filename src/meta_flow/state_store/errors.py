"""Typed domain errors for the StateStore (SPEC-R5-STORE).

Every rejection carries an actionable code, the object involved, the rule that
refused the operation, an alternative path and the evidence/context needed to
resolve it (PROC safety summary: rejection semantics must be actionable).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# Status / error codes shared across the store surface.
DENIED = "DENIED"
INPUT_GAP = "INPUT_GAP"
STALE = "STALE"
STALE_BODY = "STALE_BODY"
STALE_GENERATION = "STALE_GENERATION"
STALE_EXPORT = "STALE_EXPORT"
STALE_SEQ = "STALE_SEQ"
CONFLICT = "CONFLICT"
CONFLICT_OWNER_DECISION = "CONFLICT_OWNER_DECISION"
QUARANTINE = "QUARANTINE"
CORRUPT_CHECKPOINT = "CORRUPT_CHECKPOINT"
UNKNOWN_SCHEMA = "UNKNOWN_SCHEMA"
PROJECT_MISMATCH = "PROJECT_MISMATCH"
BUSY = "BUSY"
SEALED = "SEALED"
READ_ONLY = "READ_ONLY"
MISSING = "MISSING"
MANAGED_FIELD_MODIFIED = "MANAGED_FIELD_MODIFIED"
CURSOR_WATERMARK_MISMATCH = "CURSOR_WATERMARK_MISMATCH"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
TARGET_NOT_EMPTY = "TARGET_NOT_EMPTY"
RECOVERY_POINT_PENDING = "RECOVERY_POINT_PENDING"
EXPIRED = "EXPIRED"
UNCERTAIN = "UNCERTAIN"
PARTIAL = "PARTIAL"
UNKNOWN = "UNKNOWN"
INVALID_REQUEST = "INVALID_REQUEST"
PATH_NOT_APPROVED = "PATH_NOT_APPROVED"
CONSUMER_GAP = "CONSUMER_GAP"
NO_SUCH_ENTITY = "NO_SUCH_ENTITY"


class StateStoreError(Exception):
    """A domain rejection with structured, actionable details."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        obj: Optional[str] = None,
        rule: Optional[str] = None,
        alternative: Optional[str] = None,
        evidence: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.obj = obj
        self.rule = rule
        self.alternative = alternative
        self.evidence = evidence
        self.details: Dict[str, Any] = dict(details or {})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.obj,
            "rule": self.rule,
            "alternative": self.alternative,
            "evidence": self.evidence,
            "details": self.details,
        }

    def __str__(self) -> str:  # pragma: no cover - trivial formatting
        parts = [f"{self.code}: {self.message}"]
        if self.obj:
            parts.append(f"object={self.obj}")
        if self.rule:
            parts.append(f"rule={self.rule}")
        if self.alternative:
            parts.append(f"alternative={self.alternative}")
        return "; ".join(parts)
