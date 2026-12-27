"""Public data contract for the Authority module (SPEC-R5-LEASE)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .clock import ensure_utc, from_iso, iso


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def digest_mapping(value: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json(value))


# ---------------------------------------------------------------------------
# Trusted identity and task inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrustedBinding:
    """Identity resolved by the host from the SessionStart anchor.

    Role, session and host always come from this binding; client supplied
    identity fields are never trusted (security card INV-3 / N5).
    """

    project_id: str
    actor_id: str
    role: str
    session_id: str
    host: str
    machine_id: str
    source: str = "session-start"
    anchor_valid: bool = True


@dataclass(frozen=True)
class Dependency:
    ref: str
    satisfied: bool = False


@dataclass(frozen=True)
class RequiredRead:
    ref: str
    satisfied: bool = False


@dataclass(frozen=True)
class TaskState:
    task_id: str
    project_id: str
    stage: str
    round: int
    revision: int
    scope_paths: tuple[str, ...]
    open: bool = True
    dispatchable: bool = True
    owner: str | None = None
    dependencies: tuple[Dependency, ...] = ()
    required_reads: tuple[RequiredRead, ...] = ()
    title: str = ""
    executor_role: str = "worker"
    access_context: tuple[str, ...] = ()

    def replaced(self, **changes: Any) -> TaskState:
        return replace(self, **changes)


class TaskCatalog(Protocol):
    def get(self, task_id: str) -> TaskState | None: ...

    def open_tasks(self) -> tuple[TaskState, ...]: ...


# ---------------------------------------------------------------------------
# Execution credential (lease)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Lease:
    """Execution credential bound to the complete tuple in SPEC-R5-LEASE."""

    lease_id: str
    project_id: str
    home_generation: int
    task_id: str
    stage: str
    round: int
    owner: str
    role: str
    host: str
    session_id: str
    scope_digest: str
    paths: tuple[str, ...]
    fence: int
    revision: int
    issued_at: datetime
    expires_at: datetime
    signature: str = ""

    def credential_fields(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "project": self.project_id,
            "homeGeneration": self.home_generation,
            "task": self.task_id,
            "stage": self.stage,
            "round": self.round,
            "owner": self.owner,
            "role": self.role,
            "host": self.host,
            "session": self.session_id,
            "scopeDigest": self.scope_digest,
            "paths": list(self.paths),
            "fence": self.fence,
            "revision": self.revision,
            "issuedAt": iso(self.issued_at),
            "expiresAt": iso(self.expires_at),
        }

    def signing_payload(self) -> bytes:
        return canonical_json(self.credential_fields()).encode("utf-8")

    def with_signature(self, signature: str) -> Lease:
        return replace(self, signature=signature)

    def to_dict(self) -> dict[str, Any]:
        data = self.credential_fields()
        data["signature"] = self.signature
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Lease:
        return cls(
            lease_id=str(data["lease_id"]),
            project_id=str(data["project"]),
            home_generation=int(data["homeGeneration"]),
            task_id=str(data["task"]),
            stage=str(data["stage"]),
            round=int(data["round"]),
            owner=str(data["owner"]),
            role=str(data["role"]),
            host=str(data["host"]),
            session_id=str(data["session"]),
            scope_digest=str(data["scopeDigest"]),
            paths=tuple(str(p) for p in data.get("paths", ())),
            fence=int(data["fence"]),
            revision=int(data["revision"]),
            issued_at=ensure_utc(from_iso(str(data["issuedAt"]))),
            expires_at=ensure_utc(from_iso(str(data["expiresAt"]))),
            signature=str(data.get("signature", "")),
        )


# ---------------------------------------------------------------------------
# Yield, heartbeat, reclaim and external actions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InFlightAction:
    action_id: str
    state: str = "confirmed"
    operation_id: str | None = None
    target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "state": self.state,
            "operation_id": self.operation_id,
            "target": self.target,
        }


@dataclass(frozen=True)
class ObjectRef:
    logical_id: str
    digest: str
    location: str = ""
    length: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "logical_id": self.logical_id,
            "digest": self.digest,
            "location": self.location,
            "length": self.length,
        }


@dataclass(frozen=True)
class YieldCheckpoint:
    diff_digest: str
    untracked_files: tuple[str, ...] = ()
    object_refs: tuple[ObjectRef, ...] = ()
    results: tuple[str, ...] = ()
    in_flight_actions: tuple[InFlightAction, ...] = ()
    drain_confirmed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "diff_digest": self.diff_digest,
            "untracked_files": list(self.untracked_files),
            "object_refs": [ref.to_dict() for ref in self.object_refs],
            "results": list(self.results),
            "in_flight_actions": [a.to_dict() for a in self.in_flight_actions],
            "drain_confirmed": self.drain_confirmed,
        }


@dataclass(frozen=True)
class YieldReceipt:
    handoff_id: str
    lease_id: str
    project_id: str
    task_id: str
    stage: str
    round: int
    lease_fence: int
    fence: int
    released_at: datetime
    checkpoint_digest: str
    diff_digest: str
    untracked_files: tuple[str, ...]
    object_refs: tuple[ObjectRef, ...]
    results: tuple[str, ...]
    confirmed_action_ids: tuple[str, ...]
    target: str | None = None
    idempotent_replay: bool = False


@dataclass(frozen=True)
class HeartbeatReceipt:
    project_id: str
    lease_id: str | None
    task_id: str | None
    stage: str | None
    round: int | None
    status: str
    observation_only: bool = True
    renewed: bool = False
    recorded_at: datetime | None = None
    observed_at: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class ExternalActionRecord:
    action_id: str
    op_id: str
    project_id: str
    lease_id: str
    task_id: str
    stage: str
    round: int
    owner: str
    session_id: str
    target: str | None
    state: str
    recorded_at: datetime
    confirmed_at: datetime | None = None
    evidence: str | None = None


@dataclass(frozen=True)
class SideEffectCheck:
    action_id: str
    state: str


@dataclass(frozen=True)
class ReclaimReceipt:
    project_id: str
    task_id: str
    stage: str
    round: int
    lease_id: str
    generation: int
    fence_before: int
    fence_after: int
    verification_digest: str
    reclaimed_at: datetime


# ---------------------------------------------------------------------------
# MoveHome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HomeBinding:
    project_id: str
    machine_id: str
    generation: int


@dataclass(frozen=True)
class Watermark:
    revision: int
    digest: str


@dataclass(frozen=True)
class TargetBinding:
    project_id: str
    machine_id: str
    protected_dir: Path
    project_dir: Path | None = None
    observed_watermark: Watermark | None = None


@dataclass(frozen=True)
class RetireCredential:
    move_id: str
    retire_id: str
    project_id: str
    source_machine_id: str
    source_generation: int
    target_machine_id: str
    target_digest: str
    watermark_revision: int
    watermark_digest: str
    retired_at: str
    challenge_digest: str
    signature: str = ""

    def signing_fields(self) -> dict[str, Any]:
        return {
            "move_id": self.move_id,
            "retire_id": self.retire_id,
            "project": self.project_id,
            "source_machine": self.source_machine_id,
            "source_generation": self.source_generation,
            "target_machine": self.target_machine_id,
            "target_digest": self.target_digest,
            "watermark_revision": self.watermark_revision,
            "watermark_digest": self.watermark_digest,
            "retired_at": self.retired_at,
            "challenge_digest": self.challenge_digest,
        }

    def signing_payload(self) -> bytes:
        return canonical_json(self.signing_fields()).encode("utf-8")

    def with_signature(self, signature: str) -> RetireCredential:
        return replace(self, signature=signature)

    def to_dict(self) -> dict[str, Any]:
        data = self.signing_fields()
        data["signature"] = self.signature
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RetireCredential:
        return cls(
            move_id=str(data["move_id"]),
            retire_id=str(data["retire_id"]),
            project_id=str(data["project"]),
            source_machine_id=str(data["source_machine"]),
            source_generation=int(data["source_generation"]),
            target_machine_id=str(data["target_machine"]),
            target_digest=str(data["target_digest"]),
            watermark_revision=int(data["watermark_revision"]),
            watermark_digest=str(data["watermark_digest"]),
            retired_at=str(data["retired_at"]),
            challenge_digest=str(data["challenge_digest"]),
            signature=str(data.get("signature", "")),
        )


@dataclass(frozen=True)
class MoveReceipt:
    move_id: str
    seal_id: str
    retire_id: str
    project_id: str
    source_machine_id: str
    source_generation: int
    target_machine_id: str
    activated_generation: int
    watermark: Watermark
    state: str
    activated_at: datetime
    idempotent_replay: bool = False
    resumed: bool = False
    retire_credential: RetireCredential | None = None


# ---------------------------------------------------------------------------
# Managed write
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManagedWriteRequest:
    project_id: str
    task_id: str
    stage: str
    round: int
    fence: int
    scope_digest: str
    paths: tuple[str, ...]
    revision: int
    operation: str = "write"
    request_id: str | None = None
    claimed_role: str | None = None
    claimed_session: str | None = None
    claimed_owner: str | None = None
    claimed_host: str | None = None
    claimed_machine: str | None = None
    claimed_project: str | None = None


@dataclass(frozen=True)
class ManagedWriteGrant:
    lease_id: str
    project_id: str
    home_generation: int
    task_id: str
    stage: str
    round: int
    fence: int
    scope_digest: str
    paths: tuple[str, ...]
    revision: int
    operation: str
    request_id: str | None
    expires_at: datetime
    owner: str
    role: str
    host: str
    session_id: str


@dataclass(frozen=True)
class ManagedWriteReceipt:
    grant: ManagedWriteGrant
    result: Any
    executed: bool = True


# ---------------------------------------------------------------------------
# Recovery and rebuild
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveryEvidence:
    mode: str = "fresh_machine"
    business_manifest_digest: str = ""
    observed_marker_digest: str | None = None
    exclusive_writer: bool = False
    unknown_external_actions: tuple[str, ...] = ()
    side_effects: tuple[SideEffectCheck, ...] = ()
    proof_kind: str | None = None
    proof: str | None = None
    handoff_id: str | None = None
    source_generation: int | None = None
    old_leases: tuple[Any, ...] = ()
    old_heartbeats: tuple[Any, ...] = ()
    old_events: tuple[Any, ...] = ()
    old_snapshot: Mapping[str, Any] | None = None
    git_commit: str | None = None


@dataclass(frozen=True)
class RecoveryReceipt:
    project_id: str
    mode: str
    read_only: bool
    authority_granted: bool
    generation_before: int
    generation_after: int
    fence_before: int
    fence_after: int
    revoked_lease_ids: tuple[str, ...] = ()
    business_manifest_digest: str = ""
    marker_digest: str = ""
    ignored_old_records: tuple[str, ...] = ()
    proof_kind: str | None = None
    note: str = ""


@dataclass(frozen=True)
class RebuildReceipt:
    project_id: str
    snapshot_digest: str
    read_only: bool = True
    authority_granted: bool = False
    leases: tuple[()] = ()
    requires_handoff: bool = True
    ignored_authority_fields: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class ManifestCheckReceipt:
    project_id: str
    business_manifest_digest: str
    read_only: bool = True
    authority_granted: bool = False
    marker_digest: str = ""
    note: str = ""


@dataclass(frozen=True)
class InitReceipt:
    project_id: str
    machine_id: str
    home_generation: int
    fence: int
    marker_digest: str
    initialized_at: str
    note: str = ""


@dataclass(frozen=True)
class FreshnessReceipt:
    fresh: bool
    marker_digest: str
    state: str
    home_generation: int
    fence: int
    last_event_seq: int


@dataclass(frozen=True)
class RegistrationStatus:
    project_id: str
    machine_id: str
    state: str
    home_generation: int
    fence: int
    last_event_seq: int
    revocation_count: int
    active_lease_ids: tuple[str, ...] = ()
    expired_lease_ids: tuple[str, ...] = ()
    marker_digest: str = ""
    db_path: str = ""
    marker_path: str = ""
    lock_path: str = ""


@dataclass(frozen=True)
class HandoffRecord:
    handoff_id: str
    lease_id: str
    project_id: str
    task_id: str
    stage: str
    round: int
    owner: str
    target: str | None
    checkpoint_digest: str
    checkpoint: dict[str, Any] = field(default_factory=dict)
    lease_fence: int = 0
    fence: int = 0
    created_at: str = ""
