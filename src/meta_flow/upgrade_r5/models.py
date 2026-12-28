"""Data models for the R5 Upgrade module (SPEC-R5-UPGRADE)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any

from .. import __version__
from .digest import digest_bytes, object_digest

# File policies.
MANAGED = "managed"
CUSTOMIZABLE = "customizable"
PROTECTED = "protected"
SHARED = "shared"
BUSINESS = "business"
BINDING = "binding"

LONG_TERM_KINDS = {
    "architecture",
    "design",
    "adr",
    "spec",
    "interface",
    "ops",
}

TARGET_VERSION = __version__

# Result status strings.
STATUS_EMPTY = "empty"
STATUS_BLOCKED = "blocked"
STATUS_PARTIAL = "partial"
STATUS_APPLIED = "applied_pending_reload"
STATUS_STALE = "stale"


@dataclass(frozen=True)
class Actor:
    """Caller identity resolved from a trusted binding."""

    role: str
    project_id: str
    project_kind: str
    session_id: str
    host: str = "claude-code"
    can_write_global: bool = False

    @property
    def is_global_maintainer(self) -> bool:
        # Only the maintainer of the meta-flow tool project may update global
        # templates; production maintainers never acquire global write rights.
        return self.role == "maintainer" and self.project_kind == "meta-flow"

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "project_id": self.project_id,
            "project_kind": self.project_kind,
            "session_id": self.session_id,
            "host": self.host,
            "can_write_global": self.can_write_global,
        }


@dataclass(frozen=True)
class Scope:
    """Optional restriction of an Apply call."""

    directories: tuple[str, ...] | None = None
    paths: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "directories": list(self.directories) if self.directories is not None else None,
            "paths": list(self.paths) if self.paths is not None else None,
        }


# ---------------------------------------------------------------------------
# Inventory (SP-07) normalized observation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SharedConsumer:
    project_id: str
    installed_version: str | None
    status: str = "observed"  # observed | left_old | unknown
    target_compatible: bool = False

    def can_follow(self, target_version: str) -> bool:
        if not self.project_id or self.status != "observed" or not self.target_compatible:
            return False
        if self.installed_version == target_version:
            return True
        return self.installed_version in {"1.3.7", "1.3.8", "1.5.0", "1.5.1", TARGET_VERSION}

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "installed_version": self.installed_version,
            "status": self.status,
            "target_compatible": self.target_compatible,
        }


@dataclass(frozen=True)
class RequiredInput:
    input_id: str
    present: bool
    owner: str
    revalidate: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_id": self.input_id,
            "present": self.present,
            "owner": self.owner,
            "revalidate": self.revalidate,
        }


@dataclass(frozen=True)
class OpenItem:
    item_id: str
    title: str
    required_inputs: tuple[RequiredInput, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "title": self.title,
            "required_inputs": [i.to_dict() for i in self.required_inputs],
        }


@dataclass(frozen=True)
class InventoryEntryRecord:
    path: str
    kind: str = "managed"
    policy: str = MANAGED
    baseline_version: str | None = None
    load_status: str = "observed"  # observed|static|missing|mismatch|stale|unproven
    loaded_path: str | None = None
    shared_id: str | None = None
    observed_path: str | None = None  # relative path in a sanitized remote report

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "policy": self.policy,
            "baseline_version": self.baseline_version,
            "load_status": self.load_status,
            "loaded_path": self.loaded_path,
            "shared_id": self.shared_id,
            "observed_path": self.observed_path,
        }


@dataclass(frozen=True)
class AssetRoot:
    path: str
    kind: str = "mixed"  # a concrete kind or "mixed" (derived from subdirectory)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "kind": self.kind}


@dataclass(frozen=True)
class BusinessAssetRecord:
    path: str
    kind: str
    digest: str | None
    exists: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "digest": self.digest,
            "exists": self.exists,
        }


@dataclass
class InventoryDirectory:
    directory_id: str
    root: str
    role: str
    host: str = "both"
    project_id: str = "meta-flow"
    project_kind: str = "meta-flow"
    install_scope: str = "subproject"
    installed_version: str | None = None
    conclusion: str | None = None  # direct|needs_migration|conflict|unknown|satisfied
    binding_ok: bool = True
    binding_target: str | None = None
    capabilities: dict[str, bool] = field(default_factory=dict)
    load_status: str = "observed"
    entries: dict[str, InventoryEntryRecord] = field(default_factory=dict)
    shared_deps: list[str] = field(default_factory=list)
    asset_roots: list[AssetRoot] = field(default_factory=list)
    asset_records: dict[str, BusinessAssetRecord] = field(default_factory=dict)
    open_items: list[OpenItem] = field(default_factory=list)
    historical_artifacts: list[str] = field(default_factory=list)
    dependency_group: str | None = None

    @property
    def can_bind_local_template(self) -> bool:
        return bool(self.capabilities.get("local_template_binding", False))

    def matches_dependencies(self, groups: list[str]) -> bool:
        """Compare the planned global and project-local edges by template ID."""
        local = f"local:{self.project_id}:"
        shared = {
            group.removeprefix(prefix)
            for group in groups
            for prefix in ("shared:", local)
            if group.startswith(prefix)
        }
        explicit = {group for group in groups if group.startswith("explicit:")}
        current = {f"explicit:{self.dependency_group}"} if self.dependency_group else set()
        return shared == set(self.shared_deps) and explicit == current

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "root": self.root,
            "role": self.role,
            "host": self.host,
            "project_id": self.project_id,
            "project_kind": self.project_kind,
            "install_scope": self.install_scope,
            "installed_version": self.installed_version,
            "conclusion": self.conclusion,
            "binding_ok": self.binding_ok,
            "binding_target": self.binding_target,
            "capabilities": dict(self.capabilities),
            "load_status": self.load_status,
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
            "shared_deps": list(self.shared_deps),
            "asset_roots": [r.to_dict() for r in self.asset_roots],
            "asset_records": {k: v.to_dict() for k, v in sorted(self.asset_records.items())},
            "open_items": [i.to_dict() for i in self.open_items],
            "historical_artifacts": list(self.historical_artifacts),
            "dependency_group": self.dependency_group,
        }


@dataclass
class Inventory:
    inventory_id: str
    directories: dict[str, InventoryDirectory]
    machine_alias: str = "machine-local"
    shared_root: str | None = None
    shared_consumers: dict[str, list[SharedConsumer]] = field(default_factory=dict)
    source_confidence: dict[str, str] = field(default_factory=dict)
    # Provenance of an adapted Inventory/Compare report; empty for explicit input.
    source_provenance: dict[str, Any] = field(default_factory=dict)

    def shared_impact_drift(
        self, shared_id: str, root: str, project_ids: set[str], target_version: str
    ) -> str | None:
        if not self.shared_root or str(self.shared_root) != root:
            return f"shared root changed for {shared_id}"
        consumers = self.shared_consumers.get(shared_id, [])
        if {c.project_id for c in consumers} != project_ids:
            return f"shared template consumer set changed for {shared_id}"
        if not consumers or not all(c.can_follow(target_version) for c in consumers):
            return f"shared template consumers cannot follow {shared_id}"
        return None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "inventory_id": self.inventory_id,
            "machine_alias": self.machine_alias,
            "shared_root": self.shared_root,
            "directories": {k: v.to_dict() for k, v in sorted(self.directories.items())},
            "shared_consumers": {
                k: [c.to_dict() for c in v] for k, v in sorted(self.shared_consumers.items())
            },
            "source_confidence": dict(sorted(self.source_confidence.items())),
        }
        if self.source_provenance:
            payload["source_provenance"] = self.source_provenance
        return payload


# ---------------------------------------------------------------------------
# Distribution manifests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileSpec:
    path: str
    kind: str
    policy: str
    content: bytes
    mode: int = 0o644
    shared_id: str | None = None
    version: str = TARGET_VERSION

    @property
    def digest(self) -> str:
        return digest_bytes(self.content)

    def identity(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "policy": self.policy,
            "digest": self.digest,
            "mode": self.mode,
            "shared_id": self.shared_id,
        }


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


@dataclass
class PlannedOperation:
    op_id: str
    directory_id: str
    path: str
    abs_path: str
    kind: str
    policy: str
    action: str  # replace | merge | create | mode_update | shared_copy | binding_update
    baseline_digest: str | None
    original_digest: str | None
    target_digest: str
    baseline_mode: int | None
    original_mode: int | None
    target_mode: int
    target_content: bytes
    merged: bool = False
    user_section_digest: str | None = None
    upgrade_steps: tuple[dict[str, Any], ...] = ()
    shared_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "directory_id": self.directory_id,
            "path": self.path,
            "abs_path": self.abs_path,
            "kind": self.kind,
            "policy": self.policy,
            "action": self.action,
            "baseline_digest": self.baseline_digest,
            "original_digest": self.original_digest,
            "target_digest": self.target_digest,
            "baseline_mode": self.baseline_mode,
            "original_mode": self.original_mode,
            "target_mode": self.target_mode,
            "target_content_b64": base64.b64encode(self.target_content).decode("ascii"),
            "merged": self.merged,
            "user_section_digest": self.user_section_digest,
            "upgrade_steps": [dict(s) for s in self.upgrade_steps],
            "shared_id": self.shared_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlannedOperation:
        return cls(
            op_id=data["op_id"],
            directory_id=data["directory_id"],
            path=data["path"],
            abs_path=data["abs_path"],
            kind=data["kind"],
            policy=data["policy"],
            action=data["action"],
            baseline_digest=data["baseline_digest"],
            original_digest=data["original_digest"],
            target_digest=data["target_digest"],
            baseline_mode=data["baseline_mode"],
            original_mode=data["original_mode"],
            target_mode=data["target_mode"],
            target_content=base64.b64decode(data["target_content_b64"]),
            merged=bool(data.get("merged", False)),
            user_section_digest=data.get("user_section_digest"),
            upgrade_steps=tuple(data.get("upgrade_steps", ())),
            shared_id=data.get("shared_id"),
        )


@dataclass
class Conflict:
    directory_id: str
    path: str
    code: str
    message: str
    baseline_digest: str | None = None
    current_digest: str | None = None
    target_digest: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    next_action: str = "owner_decision"

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "path": self.path,
            "code": self.code,
            "message": self.message,
            "baseline_digest": self.baseline_digest,
            "current_digest": self.current_digest,
            "target_digest": self.target_digest,
            "detail": self.detail,
            "next_action": self.next_action,
        }


@dataclass
class Blocker:
    directory_id: str | None
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)
    next_action: str = "resolve_blocker"

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
            "next_action": self.next_action,
        }


@dataclass
class PreservedEntry:
    directory_id: str
    path: str
    reason: str
    digest: str | None = None
    kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "path": self.path,
            "reason": self.reason,
            "digest": self.digest,
            "kind": self.kind,
        }


@dataclass
class AssetCheck:
    directory_id: str
    path: str
    kind: str
    exists: bool
    digest: str | None
    location: str
    changed_since_inventory: bool = False
    links_ok: bool = True
    links: list[dict[str, Any]] = field(default_factory=list)
    in_inventory: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "path": self.path,
            "kind": self.kind,
            "exists": self.exists,
            "digest": self.digest,
            "location": self.location,
            "changed_since_inventory": self.changed_since_inventory,
            "links_ok": self.links_ok,
            "links": self.links,
            "in_inventory": self.in_inventory,
        }


@dataclass
class InputGap:
    directory_id: str
    item_id: str
    input_id: str
    owner: str
    revalidate: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "item_id": self.item_id,
            "input_id": self.input_id,
            "owner": self.owner,
            "revalidate": self.revalidate,
            "message": self.message,
        }


@dataclass
class SharedDecision:
    shared_id: str
    mode: str  # global | local_copy | blocked
    reason: str
    consumers: list[dict[str, Any]]
    target_files: list[str] = field(default_factory=list)
    binding_files: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "shared_id": self.shared_id,
            "mode": self.mode,
            "reason": self.reason,
            "consumers": self.consumers,
            "target_files": self.target_files,
            "binding_files": self.binding_files,
            "directories": self.directories,
        }


@dataclass
class DirectoryPlan:
    directory_id: str
    root: str
    role: str
    host: str
    project_id: str
    project_kind: str
    from_version: str | None
    target_version: str
    upgrade_path: list[str] = field(default_factory=list)
    operations: list[PlannedOperation] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    blockers: list[Blocker] = field(default_factory=list)
    keeps: list[PreservedEntry] = field(default_factory=list)
    business_assets: list[AssetCheck] = field(default_factory=list)
    asset_roots: list[dict[str, str]] = field(default_factory=list)
    input_gaps: list[InputGap] = field(default_factory=list)
    shared_consumers: list[dict[str, Any]] = field(default_factory=list)
    dependency_groups: list[str] = field(default_factory=list)
    expected_write_set: list[str] = field(default_factory=list)
    original_manifest: dict[str, dict[str, Any]] = field(default_factory=dict)
    target_manifest: dict[str, dict[str, Any]] = field(default_factory=dict)
    backup_location: str | None = None
    recovery_point: str | None = None
    planned_run_number: int = 1
    policy: str = "managed"
    shared_mode: str | None = None
    binding_target: str | None = None

    @property
    def has_work(self) -> bool:
        return bool(self.operations)

    @property
    def is_blocked(self) -> bool:
        return bool(self.blockers or self.conflicts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory_id": self.directory_id,
            "root": self.root,
            "role": self.role,
            "host": self.host,
            "project_id": self.project_id,
            "project_kind": self.project_kind,
            "from_version": self.from_version,
            "target_version": self.target_version,
            "upgrade_path": list(self.upgrade_path),
            "operations": [o.to_dict() for o in self.operations],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "blockers": [b.to_dict() for b in self.blockers],
            "keeps": [k.to_dict() for k in self.keeps],
            "business_assets": [a.to_dict() for a in self.business_assets],
            "asset_roots": [dict(r) for r in self.asset_roots],
            "input_gaps": [g.to_dict() for g in self.input_gaps],
            "shared_consumers": list(self.shared_consumers),
            "dependency_groups": list(self.dependency_groups),
            "expected_write_set": list(self.expected_write_set),
            "original_manifest": dict(sorted(self.original_manifest.items())),
            "target_manifest": dict(sorted(self.target_manifest.items())),
            "backup_location": self.backup_location,
            "recovery_point": self.recovery_point,
            "planned_run_number": self.planned_run_number,
            "policy": self.policy,
            "shared_mode": self.shared_mode,
            "binding_target": self.binding_target,
        }


@dataclass
class PlanResult:
    plan_id: str
    inventory_id: str
    target_version: str
    target_digest: str
    directories: dict[str, DirectoryPlan] = field(default_factory=dict)
    input_gaps: list[InputGap] = field(default_factory=list)
    shared_decisions: list[SharedDecision] = field(default_factory=list)
    dependency_groups: dict[str, list[str]] = field(default_factory=dict)
    expected_manifest_digest: str = ""
    ignored_history: list[dict[str, Any]] = field(default_factory=list)
    plan_digest_input: dict[str, Any] | None = None
    filtered_directories: list[dict[str, Any]] = field(default_factory=list)
    # Source digest of an adapted Inventory report (not part of plan identity).
    source_digest: str | None = None

    @property
    def write_set(self) -> list[str]:
        result: list[str] = []
        for dp in self.directories.values():
            result.extend(dp.expected_write_set)
        return sorted(set(result))

    @property
    def has_operations(self) -> bool:
        return any(dp.operations for dp in self.directories.values())

    @property
    def has_conflicts_or_blockers(self) -> bool:
        return any(dp.is_blocked for dp in self.directories.values())

    @property
    def is_empty(self) -> bool:
        return not self.has_operations

    def to_dict(self, *, include_plan_id: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "inventory_id": self.inventory_id,
            "target_version": self.target_version,
            "target_digest": self.target_digest,
            "directories": {k: v.to_dict() for k, v in sorted(self.directories.items())},
            "input_gaps": [g.to_dict() for g in self.input_gaps],
            "shared_decisions": [s.to_dict() for s in self.shared_decisions],
            "dependency_groups": {k: list(v) for k, v in sorted(self.dependency_groups.items())},
            "expected_manifest_digest": self.expected_manifest_digest,
            "ignored_history": list(self.ignored_history),
            "filtered_directories": list(self.filtered_directories),
        }
        if include_plan_id:
            payload["plan_id"] = self.plan_id
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanResult:
        directories: dict[str, DirectoryPlan] = {}
        for dir_id, raw in data.get("directories", {}).items():
            ops = [PlannedOperation.from_dict(o) for o in raw.get("operations", [])]
            conflicts = [Conflict(**c) for c in raw.get("conflicts", [])]
            blockers = [Blocker(**b) for b in raw.get("blockers", [])]
            keeps = [PreservedEntry(**k) for k in raw.get("keeps", [])]
            assets = [AssetCheck(**a) for a in raw.get("business_assets", [])]
            dir_gaps = [InputGap(**g) for g in raw.get("input_gaps", [])]
            directories[dir_id] = DirectoryPlan(
                directory_id=raw["directory_id"],
                root=raw["root"],
                role=raw["role"],
                host=raw["host"],
                project_id=raw["project_id"],
                project_kind=raw["project_kind"],
                from_version=raw.get("from_version"),
                target_version=raw["target_version"],
                upgrade_path=list(raw.get("upgrade_path", [])),
                operations=ops,
                conflicts=conflicts,
                blockers=blockers,
                keeps=keeps,
                business_assets=assets,
                asset_roots=list(raw.get("asset_roots", [])),
                input_gaps=dir_gaps,
                shared_consumers=list(raw.get("shared_consumers", [])),
                dependency_groups=list(raw.get("dependency_groups", [])),
                expected_write_set=list(raw.get("expected_write_set", [])),
                original_manifest=dict(raw.get("original_manifest", {})),
                target_manifest=dict(raw.get("target_manifest", {})),
                backup_location=raw.get("backup_location"),
                recovery_point=raw.get("recovery_point"),
                planned_run_number=raw.get("planned_run_number", 1),
                policy=raw.get("policy", MANAGED),
                shared_mode=raw.get("shared_mode"),
                binding_target=raw.get("binding_target"),
            )
        gaps = [InputGap(**g) for g in data.get("input_gaps", [])]
        decisions = [
            SharedDecision(
                shared_id=s["shared_id"],
                mode=s["mode"],
                reason=s["reason"],
                consumers=list(s.get("consumers", [])),
                target_files=list(s.get("target_files", [])),
                binding_files=list(s.get("binding_files", [])),
                directories=list(s.get("directories", [])),
            )
            for s in data.get("shared_decisions", [])
        ]
        plan = cls(
            plan_id=data.get("plan_id", ""),
            inventory_id=data["inventory_id"],
            target_version=data["target_version"],
            target_digest=data["target_digest"],
            directories=directories,
            input_gaps=gaps,
            shared_decisions=decisions,
            dependency_groups={
                k: list(v) for k, v in data.get("dependency_groups", {}).items()
            },
            expected_manifest_digest=data.get("expected_manifest_digest", ""),
            ignored_history=list(data.get("ignored_history", [])),
            filtered_directories=list(data.get("filtered_directories", [])),
        )
        return plan


def compute_plan_id(payload_without_id: dict[str, Any]) -> str:
    return "plan-" + object_digest(payload_without_id).split(":", 1)[-1][:24]


# ---------------------------------------------------------------------------
# Apply / Resume / Revert / Reload results
# ---------------------------------------------------------------------------


@dataclass
class ApplyResult:
    status: str
    plan_id: str
    message: str = ""
    run_id: str | None = None
    applied_directories: list[str] = field(default_factory=list)
    rejected_directories: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    write_set_expected: list[str] = field(default_factory=list)
    write_set_actual: list[str] = field(default_factory=list)
    write_set_outside: list[str] = field(default_factory=list)
    backup_location: str | None = None
    ledger_path: str | None = None
    authority_granted: bool = False
    reload_required: bool = False
    input_gaps: list[dict[str, Any]] = field(default_factory=list)
    business_asset_changes: list[dict[str, Any]] = field(default_factory=list)
    shared_decisions: list[dict[str, Any]] = field(default_factory=list)
    next_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ResumeResult:
    status: str
    run_id: str
    message: str = ""
    redone: list[str] = field(default_factory=list)
    reconciled: list[str] = field(default_factory=list)
    preserved: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    authority_granted: bool = False
    reload_required: bool = False
    ledger_path: str | None = None
    next_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class RevertResult:
    status: str
    run_id: str
    message: str = ""
    reverted: list[dict[str, Any]] = field(default_factory=list)
    already_original: list[str] = field(default_factory=list)
    preserved: list[dict[str, Any]] = field(default_factory=list)
    merge_proposals: list[dict[str, Any]] = field(default_factory=list)
    business_assets: list[dict[str, Any]] = field(default_factory=list)
    read_only: bool = False
    authority_granted: bool = False
    reload_required: bool = False
    ledger_path: str | None = None
    next_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ReloadResult:
    status: str
    run_id: str
    new_session_id: str
    effective_versions: dict[str, str | None] = field(default_factory=dict)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    authority_granted: bool = False
    block_cleared: bool = False
    message: str = ""
    next_action: str = ""
    evidence_source: str = ""
    evidence_digest: str | None = None
    anchor_checks: list[dict[str, Any]] = field(default_factory=list)
    store_checks: list[dict[str, Any]] = field(default_factory=list)
    write_manifest_checks: list[dict[str, Any]] = field(default_factory=list)
    disk_host_checks: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class RevertCompatibility:
    """Result of the STORE adapter check before a revert."""

    can_represent: bool = True
    reason: str = ""
    before_bytes: bytes | None = None
    after_bytes: bytes | None = None
    current_bytes: bytes | None = None
    before_label: str = "business-head.before"
    after_label: str = "business-head.after"
    current_label: str = "business-head.current"

    def to_dict(self) -> dict[str, Any]:
        return {
            "can_represent": self.can_represent,
            "reason": self.reason,
            "before_label": self.before_label,
            "after_label": self.after_label,
            "current_label": self.current_label,
            "has_current": self.current_bytes is not None,
        }
