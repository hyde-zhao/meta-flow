"""Result codes and exceptions for the R5 Upgrade module (SP-08)."""

from __future__ import annotations

# Result / reason codes shared with the DP-R5-01 domain envelope.
OK = "OK"
NOOP = "NOOP"
PARTIAL = "PARTIAL"
BLOCKED = "BLOCKED"
CONFLICT = "CONFLICT"
STALE = "STALE"
DENIED = "DENIED"
INPUT_GAP = "INPUT_GAP"
BUSY = "BUSY"
UNKNOWN = "UNKNOWN"

# Plan conflict codes.
CONFLICT_SAME_SECTION = "SAME_SECTION_CONFLICT"
CONFLICT_MISSING_BASELINE = "MISSING_BASELINE"
CONFLICT_UNPARSEABLE = "UNPARSEABLE_DOCUMENT"
CONFLICT_STRUCTURE = "STRUCTURE_CONFLICT"
CONFLICT_TOOL_MODIFIED_USER = "TOOL_MODIFIED_USER_SECTION"
CONFLICT_PERMISSION_DIFF = "PERMISSION_DIFF"
CONFLICT_PROTECTED_CUSTOMIZED = "PROTECTED_CUSTOMIZED"
CONFLICT_CUSTOMIZED = "CUSTOMIZED_CONFLICT"
CONFLICT_EXISTING_FILE = "EXISTING_FILE"
CONFLICT_CURRENT_MISSING = "CURRENT_MISSING"
CONFLICT_UNSAFE_PATH = "UNSAFE_PATH"
CONFLICT_UNEXPECTED_TYPE = "UNEXPECTED_TYPE"

# Plan blocker codes.
BLOCKER_NEEDS_MIGRATION = "NEEDS_MIGRATION"
BLOCKER_UNKNOWN_STATE = "UNKNOWN_STATE"
BLOCKER_BINDING_MISMATCH = "BINDING_MISMATCH"
BLOCKER_LOAD_MISMATCH = "LOAD_MISMATCH"
BLOCKER_UNPROVEN_LOAD = "UNPROVEN_LOAD"
BLOCKER_SHARED_UNSUPPORTED = "SHARED_CONSUMER_UNSUPPORTED"
BLOCKER_GLOBAL_FORBIDDEN = "GLOBAL_WRITE_FORBIDDEN"
BLOCKER_BUSINESS_COLLISION = "BUSINESS_ASSET_CONFLICT"
BLOCKER_BUSINESS_LINK = "BUSINESS_ASSET_LINK_BROKEN"
BLOCKER_UNKNOWN_TARGET = "UNKNOWN_TARGET"
BLOCKER_DEPENDENCY_REJECTED = "DEPENDENCY_REJECTED"

# Apply rejection codes.
REJECT_PLAN_STALE = "PLAN_STALE"
REJECT_SCOPE_DENIED = "SCOPE_DENIED"
REJECT_IDENTITY = "IDENTITY_CHANGED"
REJECT_CROSS_PROJECT = "CROSS_PROJECT"
REJECT_GLOBAL_FORBIDDEN = "GLOBAL_WRITE_FORBIDDEN"
REJECT_BINDING_REBOUND = "BINDING_REBOUND"
REJECT_LOAD_MISMATCH = "LOAD_MISMATCH"
REJECT_PATH_UNSAFE = "PATH_UNSAFE"
REJECT_READ_ONLY = "READ_ONLY"
REJECT_INSUFFICIENT_SPACE = "INSUFFICIENT_SPACE"
REJECT_DRIFT = "DIGEST_DRIFT"
REJECT_IMPACT_CHANGED = "IMPACT_CHANGED"
REJECT_BUSY = "BUSY"
REJECT_CONFLICT = "PLAN_CONFLICT"
REJECT_BLOCKER = "PLAN_BLOCKER"
REJECT_DEPENDENCY = "DEPENDENCY_REJECTED"

# Resume / revert codes.
RESUME_THIRD_VALUE = "THIRD_VALUE"
RESUME_CURRENT_MISSING = "CURRENT_MISSING"
REVERT_FORWARD_FIX = "FORWARD_FIX_REQUIRED"
REVERT_BLOCKED_STORE = "STORE_REVERT_REQUIRED"
RELOAD_SESSION_NOT_NEW = "RELOAD_SESSION_NOT_NEW"
RELOAD_MISMATCH = "RELOAD_MISMATCH"
RELOAD_EVIDENCE_MISSING = "EVIDENCE_MISSING"
RELOAD_ANCHOR_MISMATCH = "ANCHOR_MISMATCH"
ROOT_DRIFT = "ROOT_DRIFT"
UNSAFE_IDENTIFIER = "UNSAFE_IDENTIFIER"
UNSAFE_LABEL = "UNSAFE_LABEL"


class UpgradeError(Exception):
    """Base error for invalid requests or unsafe environment states."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


class UnknownPlanError(UpgradeError):
    def __init__(self, plan_id: str):
        super().__init__("UNKNOWN_PLAN", f"plan {plan_id} is not registered", {"plan_id": plan_id})


class UnknownRunError(UpgradeError):
    def __init__(self, run_id: str):
        super().__init__("UNKNOWN_RUN", f"run {run_id} not found", {"run_id": run_id})


class UnknownInventoryError(UpgradeError):
    def __init__(self, inventory_id: str):
        super().__init__(
            "UNKNOWN_INVENTORY",
            f"inventory {inventory_id} not available",
            {"inventory_id": inventory_id},
        )


class UnsafePathError(UpgradeError):
    def __init__(self, path: str, reason: str):
        super().__init__("UNSAFE_PATH", f"{path}: {reason}", {"path": path, "reason": reason})


class UnsafeIdentifierError(UpgradeError):
    """An identifier that enters local state paths is not a safe token."""

    def __init__(self, value: str, reason: str, *, kind: str = "identifier"):
        super().__init__(
            UNSAFE_IDENTIFIER,
            f"unsafe {kind} {value!r}: {reason}",
            {"identifier": value, "kind": kind, "reason": reason},
        )


class ConfigError(UpgradeError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__("CONFIG_ERROR", message, details)
