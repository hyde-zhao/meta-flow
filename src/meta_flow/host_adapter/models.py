"""Shared result models for the HostAdapter adapters.

All public functions are fail-closed: an outcome that cannot be proven safe
returns ``ok=False`` together with a structured :class:`Denial` carrying who,
task/role, scope, target, why, next step and documentation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Denial:
    """Structured, actionable refusal (standards/SECURITY.md §5)."""

    reason: str
    message: str
    suggested_channel: str
    docs: str
    context: Mapping[str, Any] = field(default_factory=dict)
    retryable: bool = False
    recovery: str = ""
    next_owner: str = "manager"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RenderResult:
    ok: bool
    status: str
    rule_version: str = ""
    role: str = ""
    host: str = ""
    project_kind: str = ""
    entry: str = ""
    file_content: str = ""
    config_selection: Mapping[str, Any] = field(default_factory=dict)
    rule_ids: tuple[str, ...] = ()
    rule_digests: Mapping[str, str] = field(default_factory=dict)
    skill_triggers: tuple[dict[str, Any], ...] = ()
    source_summary: Mapping[str, Any] = field(default_factory=dict)
    managed_region: Mapping[str, Any] = field(default_factory=dict)
    host_adaptation: Mapping[str, Any] = field(default_factory=dict)
    local_restrictions: tuple[dict[str, Any], ...] = ()
    deny: Denial | None = None
    next_owner: str | None = None
    version_header: str = ""
    permissions: tuple[str, ...] = ()
    rule_manifest: tuple[dict[str, Any], ...] = ()
    entry_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BindResult:
    ok: bool
    status: str
    host: str = ""
    role: str = ""
    project_id: str = ""
    project_kind: str = ""
    rule_version: str = ""
    root: str = ""
    cwd: str = ""
    directory_selection: Mapping[str, Any] = field(default_factory=dict)
    effective_entries: tuple[dict[str, Any], ...] = ()
    declared_only_entries: tuple[dict[str, Any], ...] = ()
    entry_resolution: Mapping[str, Any] = field(default_factory=dict)
    actual_load: Mapping[str, Any] = field(default_factory=dict)
    role_rules: Mapping[str, Any] = field(default_factory=dict)
    skill_versions: Mapping[str, str] = field(default_factory=dict)
    skill_override_order: tuple[str, ...] = ()
    effective_skills: tuple[dict[str, Any], ...] = ()
    custom_protected: tuple[str, ...] = ()
    unresolved_skill_references: tuple[str, ...] = ()
    session_start: Mapping[str, Any] = field(default_factory=dict)
    effective_scope: Mapping[str, Any] = field(default_factory=dict)
    dropped_task_paths: tuple[str, ...] = ()
    local_restrictions: tuple[dict[str, Any], ...] = ()
    deny: Denial | None = None
    next_owner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status: str
    host: str = ""
    role: str = ""
    project_kind: str = ""
    rule_version: str = ""
    expected_rule_version: str = ""
    static: Mapping[str, Any] = field(default_factory=dict)
    obligations_checked: tuple[str, ...] = ()
    behavior: Mapping[str, Any] = field(default_factory=dict)
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    findings: tuple[dict[str, Any], ...] = ()
    gaps: tuple[dict[str, Any], ...] = ()
    refusal_reason: str | None = None
    remediation: Mapping[str, Any] | None = None
    handoff: Mapping[str, Any] | None = None
    real_host_verified: bool = False
    evidence_level: str = ""
    disclosure: str = ""
    deny: Denial | None = None
    next_owner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HandoffResult:
    ok: bool
    status: str
    sheet: Mapping[str, Any] = field(default_factory=dict)
    receipt: Mapping[str, Any] | None = None
    dropped: tuple[dict[str, Any], ...] = ()
    gaps: tuple[dict[str, Any], ...] = ()
    paused_operations: tuple[str, ...] = ()
    required_checks: Mapping[str, Any] = field(default_factory=dict)
    target_state: Mapping[str, Any] = field(default_factory=dict)
    deny: Denial | None = None
    next_owner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReceiptVerificationResult:
    ok: bool
    status: str
    receipt_id: str = ""
    digest: str = ""
    consumed: bool = False
    deny: Denial | None = None
    next_owner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReferenceCheckResult:
    ok: bool
    status: str
    reference: str = ""
    project_id: str = ""
    reason: str = ""
    message: str = ""
    paused_operations: tuple[str, ...] = ()
    unrelated_continue: bool = True
    suggested_channel: str = ""
    next_owner: str | None = None
    evidence_backend: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
