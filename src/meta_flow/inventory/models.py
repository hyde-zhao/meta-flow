"""Data models for the R5/SP-07 Inventory module (SPEC-R5-SCAN).

The module models a read-only inventory of tool/role/installation sources and a
per-directory compatibility comparison.  Everything is JSON-serialisable and
safely copyable across machines: reports carry stable project IDs and relative
paths only, never raw absolute user paths.
"""

from __future__ import annotations

from dataclasses import dataclass, field, is_dataclass
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "r5-inventory-1"
COMPARE_SCHEMA_VERSION = "r5-inventory-compare-1"
SPEC_VERSION = "SPEC-R5-SCAN"

ROLES = ("manager", "designer", "worker", "maintainer")
HOSTS = ("claude-code", "codex")
ROLE_LABELS = {
    "manager": "Manager",
    "designer": "Designer",
    "worker": "Worker",
    "maintainer": "Maintainer",
}
# Role install directories relative to the workspace root (CHG-0041 layout).
ROLE_DIRS = {
    "manager": ".",
    "designer": "meta-contract",
    "worker": "meta-flow",
    "maintainer": ".meta-flow/maintainer",
}

# Five inventory conclusions (SPEC-R5-SCAN).
CONFLICT = "conflict"
UNKNOWN = "unknown"
DIRECT_UPGRADE = "direct_upgrade"
MIGRATION_REQUIRED = "migration_required"
SATISFIED = "satisfied"
CONCLUSIONS = (CONFLICT, UNKNOWN, DIRECT_UPGRADE, MIGRATION_REQUIRED, SATISFIED)
CONCLUSION_LABELS = {
    CONFLICT: "冲突",
    UNKNOWN: "未知",
    DIRECT_UPGRADE: "直升",
    MIGRATION_REQUIRED: "需迁移",
    SATISFIED: "已满足",
}

# Per-field confidence labels required by SPEC-R5-SCAN.
OBSERVED = "observed"
STATIC = "static"
MISSING = "missing"
MISMATCHED = "mismatched"
STALE_COPY = "stale_copy"
UNPROVEN = "unproven"
CONFIDENCES = (OBSERVED, STATIC, MISSING, MISMATCHED, STALE_COPY, UNPROVEN)

# Next-action codes.
ACTION_REBIND_RETEST = "rebind_retest"
ACTION_WAIT_EVIDENCE = "wait_for_operator_evidence"
ACTION_OBTAIN_MATRIX = "obtain_support_matrix"
ACTION_PAUSE = "pause"
ACTION_WAIT_LOAD_EVIDENCE = "wait_for_load_evidence"
ACTION_DO_NOT_MODIFY_SHARED = "do_not_modify_shared_item"
ACTION_RESOLVE_PROVENANCE = "resolve_provenance"
ACTION_GENERATE_PREVIEW = "generate_preview"
ACTION_LIST_GAPS_MIGRATE = "list_gaps_and_migrate"
ACTION_KEEP = "keep"


def utc_now(now: datetime | str | None = None) -> datetime:
    """Return an aware UTC datetime from an optional fixed value."""
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=UTC)
    parsed = parse_iso(now)
    if parsed is None:
        raise ValueError(f"invalid timestamp: {now!r}")
    return parsed


def iso(dt: datetime) -> str:
    """ISO-8601 UTC string with second precision."""
    dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp, returning None when invalid."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def as_plain(obj: Any) -> Any:
    """Recursively convert dataclasses to plain JSON-compatible values."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: as_plain(v) for k, v in obj.__dict__.items() if not k.startswith("_")}
    if isinstance(obj, dict):
        return {str(k): as_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [as_plain(v) for v in obj]
    return obj


@dataclass
class FieldEvidence:
    """A single observed field with provenance and confidence."""

    field: str
    value: Any = None
    confidence: str = UNPROVEN
    source: str = ""
    detail: str = ""


@dataclass
class Finding:
    """A concrete anomaly found while collecting inventory."""

    code: str
    detail: str = ""
    severity: str = "warning"
    path: str = ""
    host: str = ""
    role: str = ""


@dataclass
class EntryReference:
    """A reference found inside an entry file or skill file."""

    ref: str
    resolved: str = ""
    exists: bool | None = None
    broken: bool = False
    kind: str = "file"
    note: str = ""


@dataclass
class AnchorObservation:
    """Session anchor state for one role directory."""

    present: bool = False
    role: str | None = None
    project_id: str | None = None
    session_id: str | None = None
    source: str | None = None
    updated_at: str | None = None
    age_seconds: float | None = None
    fresh: bool | None = None
    status: str = "missing"  # fresh|stale|mismatch|old_path|missing|unproven
    reasons: list[str] = field(default_factory=list)
    path: str | None = None
    confidence: str = UNPROVEN
    selection_source: str | None = None
    session_file_expected: str | None = None
    static_anchor_present: bool = False
    static_anchor: dict[str, Any] | None = None
    static_anchor_path: str | None = None
    root_bound: bool | None = None
    workspace_bound: bool | None = None
    host: str | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class EntryObservation:
    """One host entry (instructions, role rules, settings, hooks) of a role."""

    role: str
    host: str
    kind: str  # instructions|agent|settings|hooks|override|config
    path: str
    present: bool = False
    static: bool = True
    digest: str | None = None
    bytes: int | None = None
    role_rule_version: str | None = None
    role_inferred: str | None = None
    loaded_digest: str | None = None
    loaded_version: str | None = None
    loaded_from: str | None = None
    old_copy: bool = False
    default_agent: str | None = None
    references: list[EntryReference] = field(default_factory=list)
    confidence: str = MISSING
    findings: list[str] = field(default_factory=list)
    legacy_format: bool = False
    legacy_pending_upgrade: bool = False
    managed_digest: str | None = None
    managed_region_kind: str | None = None
    managed_problem: str | None = None
    user_section_present: bool = False


@dataclass
class SkillObservation:
    """One skill candidate for a host and scope."""

    name: str
    scope: str  # distribution|global|project_managed|project|parent
    host: str | None = None
    path: str = ""
    present: bool = False
    digest: str | None = None
    version: str | None = None
    effective: bool = False
    overridden_by: str | None = None
    shadowed: list[str] = field(default_factory=list)
    parent_shadowing: bool = False
    broken_references: list[EntryReference] = field(default_factory=list)
    confidence: str = OBSERVED


@dataclass
class BoundaryObservation:
    """CHG-0042 inventory boundary: text baseline, snapshot, local area, archive."""

    text_baseline: dict[str, Any] = field(default_factory=dict)
    effective_snapshot: dict[str, Any] = field(default_factory=dict)
    local_process_area: dict[str, Any] = field(default_factory=dict)
    archive: dict[str, Any] = field(default_factory=dict)
    missing_continuation_inputs: list[dict[str, Any]] = field(default_factory=list)
    affected_evidence_ids: list[str] = field(default_factory=list)
    missing_old_logs: bool = False
    state_format_version: int | None = None
    state_format_required: int | None = None
    evidence_index: dict[str, str] = field(default_factory=dict)


@dataclass
class DirectoryObservation:
    """Inventory observation for one role install directory."""

    role: str
    relative_path: str
    project_id: str
    project_type: str = "unknown"
    install_scope: str = "unknown"
    delivery: str | None = None
    hosts_installed: list[str] = field(default_factory=list)
    entries: list[EntryObservation] = field(default_factory=list)
    skills: list[SkillObservation] = field(default_factory=list)
    anchor: AnchorObservation = field(default_factory=AnchorObservation)
    boundary: BoundaryObservation = field(default_factory=BoundaryObservation)
    load_order: list[str] = field(default_factory=list)
    parent_entries: list[dict[str, Any]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    confidence: dict[str, str] = field(default_factory=dict)
    directory_digest_before: str = ""
    directory_digest_after: str = ""
    install_schema: str | None = None
    identity_format: str | None = None
    legacy_identity: bool = False


@dataclass
class SharedItem:
    """A shared installation item with its consumers."""

    item_id: str
    kind: str = "shared"
    path: str = ""
    consumers: list[dict[str, Any]] = field(default_factory=list)
    uninspected_consumers: list[str] = field(default_factory=list)
    impact_known: bool = True
    modify_allowed: bool = True
    read_write: str = "unknown"
    reason: str = ""


@dataclass
class InventoryReport:
    """Sanitised, machine-independent result of Inspect."""

    schema_version: str = SCHEMA_VERSION
    spec_version: str = SPEC_VERSION
    generated_at: str = ""
    machine_alias: str = ""
    project_binding: str | None = None
    project_id: str = ""
    project_type: str = "unknown"
    install_scope: str = "unknown"
    delivery: str | None = None
    requested_scope: str = "project"
    requested_host: str = "auto"
    hosts_detected: list[str] = field(default_factory=list)
    reachable: bool = True
    capabilities: dict[str, Any] = field(default_factory=dict)
    command: dict[str, Any] = field(default_factory=dict)
    package: dict[str, Any] = field(default_factory=dict)
    template: dict[str, Any] = field(default_factory=dict)
    fields: list[FieldEvidence] = field(default_factory=list)
    directories: list[DirectoryObservation] = field(default_factory=list)
    shared_items: list[SharedItem] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    directory_digest_before: str = ""
    directory_digest_after: str = ""
    read_only_verified: bool = True
    redaction: dict[str, Any] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    install_schema: str | None = None
    identity_format: str | None = None
    legacy_identity: bool = False
    # Transient raw roots used only for deep sanitisation; never serialised.
    _raw_roots: list[str] = field(default_factory=list, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return as_plain(self)


@dataclass
class Basis:
    """One reason supporting a directory conclusion."""

    code: str
    detail: str = ""
    evidence: str = ""


@dataclass
class NextAction:
    """Actionable next step for a conclusion."""

    code: str
    text: str = ""


@dataclass
class DirectoryConclusion:
    """Per-directory Compare result."""

    machine_alias: str
    project_id: str
    directory: str
    role: str
    hosts: list[str] = field(default_factory=list)
    conclusion: str = UNKNOWN
    label: str = ""
    basis: list[Basis] = field(default_factory=list)
    affected: list[str] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    next_action: NextAction = field(default_factory=NextAction)
    evidence_refs: list[str] = field(default_factory=list)
    shared_item_guards: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def basis_codes(self) -> list[str]:
        return [b.code for b in self.basis]


@dataclass
class MatchedDirectory:
    """Cross-machine match by stable project ID and relative path."""

    project_id: str
    relative_path: str
    role: str
    machines: list[str] = field(default_factory=list)
    digest_match: bool | None = None


@dataclass
class CompareReport:
    """Result of Compare(observations, candidateManifest, supportMatrix)."""

    schema_version: str = COMPARE_SCHEMA_VERSION
    spec_version: str = SPEC_VERSION
    generated_at: str = ""
    candidate_version: str = ""
    project_id: str = ""
    conclusions: list[DirectoryConclusion] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    shared_item_guards: list[dict[str, Any]] = field(default_factory=list)
    matched: list[MatchedDirectory] = field(default_factory=list)
    unmatched: list[dict[str, Any]] = field(default_factory=list)
    redaction: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return as_plain(self)
