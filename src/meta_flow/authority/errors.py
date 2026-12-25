"""Actionable error and decision-code definitions for the Authority module.

Every failure carries an object, the rule that was violated, an alternative
path, and evidence so callers (and audit logs) can act on the denial without
guessing.
"""

from __future__ import annotations

from typing import Any


class Code:
    """Decision / failure codes used across the Authority API."""

    ALLOW = "ALLOW"

    # Identity, anchor and project boundary.
    ANCHOR_INVALID = "ANCHOR_INVALID"
    PROJECT_MISMATCH = "PROJECT_MISMATCH"
    MACHINE_MISMATCH = "MACHINE_MISMATCH"
    HOST_MISMATCH = "HOST_MISMATCH"
    ROLE_MISMATCH = "ROLE_MISMATCH"
    SELF_REPORTED_IDENTITY = "SELF_REPORTED_IDENTITY"

    # Task, stage and scope checks.
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    TASK_NOT_OPEN = "TASK_NOT_OPEN"
    TASK_NOT_DISPATCHABLE = "TASK_NOT_DISPATCHABLE"
    STAGE_MISMATCH = "STAGE_MISMATCH"
    ROUND_MISMATCH = "ROUND_MISMATCH"
    STALE_REV = "STALE_REV"
    DEPENDENCY_UNMET = "DEPENDENCY_UNMET"
    READ_SCOPE_INCOMPLETE = "READ_SCOPE_INCOMPLETE"
    OWNER_MISMATCH = "OWNER_MISMATCH"
    SCOPE_EMPTY = "SCOPE_EMPTY"
    SCOPE_DIGEST_MISMATCH = "SCOPE_DIGEST_MISMATCH"
    PATH_CONFLICT = "PATH_CONFLICT"
    PATH_OUT_OF_SCOPE = "PATH_OUT_OF_SCOPE"
    PATH_INVALID = "PATH_INVALID"

    # Lease and home state.
    HOME_NOT_ACTIVE = "HOME_NOT_ACTIVE"
    HOME_SEALED = "HOME_SEALED"
    HOME_RETIRED = "HOME_RETIRED"
    LEASE_HELD = "LEASE_HELD"
    CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
    CREDENTIAL_UNKNOWN = "CREDENTIAL_UNKNOWN"
    LEASE_RELEASED = "LEASE_RELEASED"
    LEASE_REVOKED = "LEASE_REVOKED"
    OLD_SESSION = "OLD_SESSION"
    OLD_STAGE = "OLD_STAGE"
    OLD_ROUND = "OLD_ROUND"
    OLD_GENERATION = "OLD_GENERATION"
    OLD_FENCE = "OLD_FENCE"
    TUPLE_MISMATCH = "TUPLE_MISMATCH"
    FENCE_MISMATCH = "FENCE_MISMATCH"
    STALE_CREDENTIAL = "STALE_CREDENTIAL"
    EXPIRED = "EXPIRED"
    CLOCK_ANOMALY = "CLOCK_ANOMALY"

    # Yield, draining and external in-flight actions.
    NOT_DRAINED = "NOT_DRAINED"
    CHECKPOINT_INCOMPLETE = "CHECKPOINT_INCOMPLETE"
    ACTION_ALREADY_RECORDED = "ACTION_ALREADY_RECORDED"
    ACTION_NOT_FOUND = "ACTION_NOT_FOUND"
    ACTION_OWNER_MISMATCH = "ACTION_OWNER_MISMATCH"

    # Concurrency, consistency and registration integrity.
    CONFLICT = "CONFLICT"
    BUSY = "BUSY"
    UNCERTAIN = "UNCERTAIN"
    REGISTRATION_UNSAFE = "REGISTRATION_UNSAFE"
    NO_EXPIRED_LEASE = "NO_EXPIRED_LEASE"
    LEASE_STILL_VALID = "LEASE_STILL_VALID"
    VERIFICATION_MISSING = "VERIFICATION_MISSING"

    # MoveHome.
    CHALLENGE_INVALID = "CHALLENGE_INVALID"
    CHALLENGE_REUSED = "CHALLENGE_REUSED"
    TARGET_INVALID = "TARGET_INVALID"
    TARGET_BINDING_MISMATCH = "TARGET_BINDING_MISMATCH"
    TARGET_ALREADY_ACTIVE = "TARGET_ALREADY_ACTIVE"
    TARGET_RETIRED = "TARGET_RETIRED"
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    WATERMARK_MISMATCH = "WATERMARK_MISMATCH"
    NOT_RETIRED = "NOT_RETIRED"
    TARGET_MISMATCH = "TARGET_MISMATCH"
    SOURCE_NOT_QUIESCENT = "SOURCE_NOT_QUIESCENT"
    NO_ROLLBACK_AFTER_RETIRE = "NO_ROLLBACK_AFTER_RETIRE"

    # Recovery and rebuild.
    READ_ONLY_NO_AUTHORITY_PROOF = "READ_ONLY_NO_AUTHORITY_PROOF"
    INVALID_AUTHORITY_SOURCE = "INVALID_AUTHORITY_SOURCE"
    CREDENTIAL_IN_SNAPSHOT = "CREDENTIAL_IN_SNAPSHOT"
    PROOF_INCOMPLETE = "PROOF_INCOMPLETE"
    HANDOFF_NOT_REGISTERED = "HANDOFF_NOT_REGISTERED"
    REGISTRATION_MISSING = "REGISTRATION_MISSING"
    EXCLUSIVE_WRITER_REQUIRED = "EXCLUSIVE_WRITER_REQUIRED"
    EXCLUSIVE_WRITER_CONFLICT = "EXCLUSIVE_WRITER_CONFLICT"
    INPUT_GAP = "INPUT_GAP"


class AuthorityError(Exception):
    """Base error with actionable (object/rule/alternative/evidence) fields."""

    default_code = "DENIED"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        obj: str = "",
        rule: str = "",
        alternative: str = "",
        evidence: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code or self.default_code
        self.message = message
        self.obj = obj or "-"
        self.rule = rule or "-"
        self.alternative = alternative or "-"
        self.evidence = evidence or "-"
        self.details: dict[str, Any] = dict(details or {})
        super().__init__(self.render())

    def render(self) -> str:
        return (
            f"[{self.code}] object={self.obj} rule={self.rule} "
            f"alternative={self.alternative} evidence={self.evidence}: "
            f"{self.message}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.obj,
            "rule": self.rule,
            "alternative": self.alternative,
            "evidence": self.evidence,
            "details": self.details,
        }


class AuthorityDenied(AuthorityError):
    """A definite, actionable refusal. No state was changed by the call."""

    default_code = Code.CONFLICT


class AuthorityUncertain(AuthorityDenied):
    """Authority cannot be proven; relevant writes are stopped (fail-closed)."""

    default_code = Code.UNCERTAIN

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        obj: str = "",
        rule: str = "",
        alternative: str = "",
        evidence: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        merged["reason"] = reason
        super().__init__(
            message,
            code=Code.UNCERTAIN,
            obj=obj,
            rule=rule,
            alternative=alternative,
            evidence=evidence,
            details=merged,
        )
        self.reason = reason


class AuthorityExpired(AuthorityDenied):
    """A lease has expired according to the write point's own clock."""

    default_code = Code.EXPIRED


class AuthorityConflict(AuthorityDenied):
    """Stale revision or same-key-different-parameters conflict."""

    default_code = Code.CONFLICT


class AuthorityBusy(AuthorityDenied):
    """Bounded retry budget exhausted or exclusive writer is already held."""

    default_code = Code.BUSY
