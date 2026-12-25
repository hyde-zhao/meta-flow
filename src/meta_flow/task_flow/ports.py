"""Ports TaskFlow uses for execution rights (Authority, SP-03).

TaskFlow never mints execution rights on its own.  In production the concrete
adapter is supplied by Authority (SP-03); unit tests use fixed inputs and
fault doubles.  ``ReferenceLeaseAuthority`` below is a deterministic in-memory
reference adapter for unit tests and local fault injection, not a production
authority implementation.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

from .errors import TaskFlowError
from .models import HeartbeatRecord, Lease, LeaseCheck, ensure_aware, is_expired, utcnow


@runtime_checkable
class LeaseAuthorityPort(Protocol):
    def validate_current(
        self,
        lease: Lease,
        *,
        task_key: tuple[str, str],
        stage: str,
        round: int,
        now: datetime,
    ) -> LeaseCheck: ...

    def current_lease(
        self,
        task_key: tuple[str, str],
        *,
        now: datetime | None = None,
    ) -> Lease | None: ...

    def acquire(
        self,
        task_key: tuple[str, str],
        *,
        stage: str,
        round: int,
        owner: str,
        owner_role: str = "worker",
        scope_digest: str = "",
        host: str = "",
        session_id: str = "",
        expected_rev: int = 0,
        now: datetime | None = None,
    ) -> Lease: ...

    def revoke(self, lease: Lease, *, reason: str, now: datetime | None = None) -> None: ...

    def is_heartbeat_current(
        self,
        heartbeat: HeartbeatRecord,
        *,
        task_key: tuple[str, str],
        now: datetime,
    ) -> bool: ...


class ReferenceLeaseAuthority:
    """Deterministic in-memory reference adapter for TaskFlow unit tests."""

    def __init__(
        self,
        *,
        ttl: timedelta = timedelta(hours=1),
        fail_acquire: bool = False,
        fail_revoke: bool = False,
    ) -> None:
        self.ttl = ttl
        self.fail_acquire = fail_acquire
        self.fail_revoke = fail_revoke
        self._current: dict[tuple[str, str], Lease] = {}
        self._fence: dict[tuple[str, str], int] = {}
        self._history: list[Lease] = []
        self._heartbeats: list[HeartbeatRecord] = []

    def history(self) -> list[Lease]:
        return list(self._history)

    def heartbeats(self) -> list[HeartbeatRecord]:
        return list(self._heartbeats)

    def record_heartbeat(self, heartbeat: HeartbeatRecord) -> None:
        self._heartbeats.append(heartbeat)

    def validate_current(
        self,
        lease: Lease,
        *,
        task_key: tuple[str, str],
        stage: str,
        round: int,
        now: datetime,
    ) -> LeaseCheck:
        cur = ensure_aware(now) or utcnow()
        if lease.project != task_key[0] or lease.task_id != task_key[1]:
            return LeaseCheck(False, False, "wrong_task", "lease belongs to another project/task")
        stored = self._current.get(task_key)
        if stored is None or stored.lease_id != lease.lease_id or stored.fence != lease.fence:
            return LeaseCheck(False, False, "historical", "not the current registered lease")
        if stored.revoked:
            return LeaseCheck(False, False, "revoked", stored.revoked_reason or "lease revoked")
        if is_expired(stored.expires_at, cur):
            return LeaseCheck(False, False, "expired", "lease expired at write point clock")
        if stored.stage != stage:
            return LeaseCheck(False, False, "wrong_stage", "lease stage mismatch")
        if stored.round != round:
            return LeaseCheck(False, False, "wrong_round", "lease round mismatch")
        return LeaseCheck(True, True, "valid", "", fence=stored.fence)

    def current_lease(
        self,
        task_key: tuple[str, str],
        *,
        now: datetime | None = None,
    ) -> Lease | None:
        cur = ensure_aware(now) or utcnow()
        stored = self._current.get(task_key)
        if stored is None or stored.revoked or is_expired(stored.expires_at, cur):
            return None
        return stored

    def acquire(
        self,
        task_key: tuple[str, str],
        *,
        stage: str,
        round: int,
        owner: str,
        owner_role: str = "worker",
        scope_digest: str = "",
        host: str = "",
        session_id: str = "",
        expected_rev: int = 0,
        now: datetime | None = None,
    ) -> Lease:
        if self.fail_acquire:
            raise TaskFlowError(
                "UNCERTAIN",
                "authority unavailable while acquiring lease",
                target=f"{task_key[0]}:{task_key[1]}",
                rule="single_writer_unknown",
                remediation="stop writing and verify the write point before retrying",
            )
        cur = ensure_aware(now) or utcnow()
        existing = self.current_lease(task_key, now=cur)
        if existing is not None:
            raise TaskFlowError(
                "CONFLICT",
                "an active lease already exists for this task",
                target=f"{task_key[0]}:{task_key[1]}",
                rule="single_writer",
                alternative="reuse the current holder or yield before acquiring",
            )
        fence = self._fence.get(task_key, 0) + 1
        self._fence[task_key] = fence
        lease = Lease(
            lease_id=f"lease-{task_key[0]}-{task_key[1]}-{fence}",
            project=task_key[0],
            task_id=task_key[1],
            stage=stage,
            round=round,
            owner=owner,
            owner_role=owner_role,
            host=host,
            session_id=session_id,
            fence=fence,
            scope_digest=scope_digest,
            issued_at=cur,
            expires_at=cur + self.ttl,
        )
        self._current[task_key] = lease
        self._history.append(lease)
        return lease

    def revoke(self, lease: Lease, *, reason: str, now: datetime | None = None) -> None:
        if self.fail_revoke:
            raise TaskFlowError(
                "UNCERTAIN",
                "authority unavailable while revoking lease",
                target=lease.lease_id,
                rule="revoke_must_be_confirmed",
                remediation="verify in-flight actions and revoke before closing",
            )
        key = lease.key()
        stored = self._current.get(key)
        if stored is not None and stored.lease_id == lease.lease_id:
            revoked = replace(stored, revoked=True, revoked_reason=reason)
            self._current[key] = revoked
            self._history.append(revoked)

    def is_heartbeat_current(
        self,
        heartbeat: HeartbeatRecord,
        *,
        task_key: tuple[str, str],
        now: datetime,
    ) -> bool:
        cur = ensure_aware(now) or utcnow()
        current = self.current_lease(task_key, now=cur)
        if current is None:
            return False
        return (
            heartbeat.project == current.project
            and heartbeat.task_id == current.task_id
            and heartbeat.stage == current.stage
            and heartbeat.round == current.round
            and heartbeat.fence == current.fence
            and heartbeat.owner == current.owner
            and heartbeat.session_id == current.session_id
        )


class DenyAllAuthority:
    """Fail-closed authority used when no Authority adapter is wired."""

    def validate_current(self, lease: Lease, *, task_key, stage, round, now) -> LeaseCheck:
        return LeaseCheck(False, False, "unavailable", "authority not configured")

    def current_lease(self, task_key, *, now=None) -> Lease | None:
        return None

    def acquire(self, task_key, **kwargs) -> Lease:
        raise TaskFlowError(
            "UNCERTAIN",
            "authority not configured",
            target=f"{task_key[0]}:{task_key[1]}",
            rule="authority_required",
            remediation="wire the Authority adapter before issuing execution rights",
        )

    def revoke(self, lease: Lease, *, reason: str, now: datetime | None = None) -> None:
        return None

    def is_heartbeat_current(self, heartbeat, *, task_key, now) -> bool:
        return False
