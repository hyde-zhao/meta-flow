"""Production Authority adapter for the TaskFlow lease port.

The adapter uses only the public ``meta_flow.authority`` API:

* ``AuthorityService.acquire`` / ``renew`` / ``yield_lease`` for issuance,
  extension and release;
* ``AuthorityService.verify_managed_write`` to prove a presented credential is
  the current registered, unexpired, correctly-bound lease;
* ``AuthorityService.active_leases`` and ``events`` to read the write point's
  protected registration without any in-memory shadow state.

Identity fields always come from explicitly supplied ``TrustedBinding`` values
(session-start anchors), never from caller self-reported role/session fields.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from ..authority import (
    AuthorityBusy,
    AuthorityConflict,
    AuthorityDenied,
    AuthorityError,
    AuthorityExpired,
    AuthorityService,
    AuthorityUncertain,
    Clock,
    Code,
    ManagedWriteRequest,
    TrustedBinding,
    YieldCheckpoint,
)
from ..authority import Lease as AuthorityLease
from .errors import TaskFlowError
from .models import HeartbeatRecord, Lease, LeaseCheck, TaskState, stable_digest
from .paths import effective_allowed_scopes

_ROLE_TOKENS = frozenset({"worker", "reviewer", "manager", "designer", "maintainer"})


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def to_authority_task(task: TaskState) -> Any:
    """Map a TaskFlow task state to the Authority catalog model."""
    from ..authority import TaskState as AuthorityTaskState

    paths = (
        effective_allowed_scopes(task, task.stage)
        or tuple(task.scope_paths)
        or tuple(task.allowed_paths)
    )
    owner: str | None = task.owner
    if owner in _ROLE_TOKENS or owner == "":
        owner = None
    stage_state = task.stage_state(task.stage)
    # Implicit legacy cards are worker-only. Review never grants write scope.
    executor = stage_state.executor_role if stage_state else "worker"
    assigned = (
        task.owner_role == executor
        and (not task.stages or stage_state is not None)
        and (stage_state is None or (
            stage_state.kind in {"implement", "design"}
            and stage_state.status in {"ready", "in_progress"}
            and stage_state.round == task.current_round
            and stage_state.owner_role == executor
        ))
    )
    dispatchable = (
        task.open
        and task.close is None
        and not task.frozen
        and task.result not in {"escalated", "awaiting_user"}
        and assigned
        and not task.superseded_by
    )
    return AuthorityTaskState(
        task_id=task.task_id,
        project_id=task.project,
        stage=task.stage,
        round=task.current_round,
        revision=task.rev,
        scope_paths=tuple(paths),
        open=bool(task.open and task.close is None),
        dispatchable=bool(dispatchable),
        owner=owner,
        executor_role=executor if assigned else "",
        access_context=((task.path_base, *(stage_state.read_paths if stage_state else ()))
                        if task.path_base != "auto" or (stage_state and stage_state.read_paths) else ()),
        title=task.title,
    )


def from_authority_lease(lease: AuthorityLease) -> Lease:
    return Lease(
        lease_id=lease.lease_id,
        project=lease.project_id,
        task_id=lease.task_id,
        stage=lease.stage,
        round=lease.round,
        owner=lease.owner,
        owner_role=lease.role,
        host=lease.host,
        session_id=lease.session_id,
        fence=lease.fence,
        scope_digest=lease.scope_digest,
        issued_at=lease.issued_at,
        expires_at=lease.expires_at,
    )


def _authority_to_taskflow_error(exc: AuthorityError) -> TaskFlowError:
    code = str(exc.code)
    if isinstance(exc, AuthorityExpired) or code in {Code.EXPIRED}:
        tf_code = "EXPIRED"
    elif isinstance(exc, (AuthorityUncertain, AuthorityBusy)) or code in {
        Code.UNCERTAIN,
        Code.BUSY,
    }:
        tf_code = "UNCERTAIN"
    elif code in {Code.STALE_REV}:
        tf_code = "STALE"
    elif code in {Code.LEASE_HELD, Code.PATH_CONFLICT, Code.CONFLICT}:
        tf_code = "CONFLICT"
    elif code in {
        Code.DEPENDENCY_UNMET,
        Code.READ_SCOPE_INCOMPLETE,
        Code.INPUT_GAP,
    }:
        tf_code = "INPUT_GAP"
    else:
        tf_code = "DENIED"
    details = {"authority_code": code}
    details.update(getattr(exc, "details", {}) or {})
    return TaskFlowError(
        tf_code,
        exc.message,
        target=exc.obj if exc.obj != "-" else "",
        rule=exc.rule if exc.rule != "-" else "",
        alternative=exc.alternative if exc.alternative != "-" else "",
        remediation=exc.alternative if exc.alternative != "-" else "",
        details=details,
    )


class AuthorityLeaseAdapter:
    """``LeaseAuthorityPort`` implemented on top of a real AuthorityService."""

    def __init__(
        self,
        service: AuthorityService,
        *,
        binding: TrustedBinding | None = None,
        bindings: Sequence[TrustedBinding] = (),
        clock: Clock | None = None,
    ) -> None:
        if not isinstance(service, AuthorityService):
            raise TaskFlowError(
                "INPUT_GAP",
                "AuthorityLeaseAdapter requires a real AuthorityService",
                target=type(service).__name__,
                rule="production_authority_required",
                alternative="construct AuthorityService with a project write point",
            )
        self.service = service
        items = list(bindings)
        if binding is not None:
            items.insert(0, binding)
        self.bindings: tuple[TrustedBinding, ...] = tuple(items)
        self.clock = clock

    # ------------------------------------------------------------------
    # Trusted identity and clock
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        clock = self.clock or getattr(self.service, "clock", None)
        if clock is not None:
            return _utc(clock.now())
        return datetime.now(UTC)

    def _bindings_for(
        self,
        project: str,
        *,
        owner: str,
        role: str,
        host: str,
        session_id: str,
    ) -> list[TrustedBinding]:
        matches: list[TrustedBinding] = []
        for item in self.bindings:
            if item.project_id != project or item.actor_id != owner:
                continue
            if item.role != role or item.session_id != session_id:
                continue
            if host and item.host != host:
                continue
            matches.append(item)
        return matches

    def _resolve_binding(
        self,
        project: str,
        *,
        owner: str,
        role: str,
        host: str,
        session_id: str,
    ) -> TrustedBinding:
        if not session_id:
            raise TaskFlowError(
                "DENIED",
                "a trusted session binding is required to issue an execution right",
                target=f"{project}:{owner}",
                rule="trusted_binding_required",
                alternative="acquire in a bound session or supply a trusted session anchor",
                details={"owner": owner, "role": role, "session": session_id},
            )
        matches = self._bindings_for(
            project, owner=owner, role=role, host=host, session_id=session_id
        )
        if len(matches) != 1:
            raise TaskFlowError(
                "DENIED",
                "no unique trusted session binding matches the requested lease identity",
                target=f"{project}:{owner}",
                rule="trusted_binding_required",
                alternative="resolve the session-start anchor for this owner/session before acquiring",
                details={
                    "owner": owner,
                    "role": role,
                    "host": host,
                    "session": session_id,
                    "matches": len(matches),
                },
            )
        match = matches[0]
        if match.project_id != self.service.project_id:
            raise TaskFlowError(
                "DENIED",
                "trusted binding belongs to another project",
                target=match.project_id,
                rule="project_isolation",
                alternative="use a session bound to the Authority project",
            )
        if match.machine_id != self.service.machine_id:
            raise TaskFlowError(
                "DENIED",
                "trusted binding belongs to another machine",
                target=match.machine_id,
                rule="machine_binding",
                alternative="use the local machine binding",
            )
        if not match.anchor_valid or match.source != "session-start":
            raise TaskFlowError(
                "DENIED",
                "trusted binding is not a valid SessionStart anchor",
                target=f"{project}:{owner}",
                rule="trusted_binding_required",
                alternative="resolve the session-start anchor again before acquiring",
                details={"source": match.source, "anchor_valid": match.anchor_valid},
            )
        return match

    @staticmethod
    def _registry_binding(service: AuthorityService, lease: AuthorityLease) -> TrustedBinding:
        """Binding proven by the Authority registry's own registered lease tuple.

        Used only by the explicit release-recovery path (revoke/yield); never
        for issuance, renewal or write validation.
        """
        return TrustedBinding(
            project_id=service.project_id,
            actor_id=lease.owner,
            role=lease.role,
            session_id=lease.session_id,
            host=lease.host,
            machine_id=service.machine_id,
            source="session-start",
            anchor_valid=True,
        )

    def _explicit_binding_for_lease(self, lease: AuthorityLease) -> TrustedBinding | None:
        """Unique explicit SessionStart binding matching the registered lease.

        Issuance, renewal and write validation require this explicit match;
        missing/ambiguous/foreign/anchor-invalid bindings fail closed.
        """
        matches = self._bindings_for(
            lease.project_id,
            owner=lease.owner,
            role=lease.role,
            host=lease.host,
            session_id=lease.session_id,
        )
        valid = [
            item
            for item in matches
            if item.machine_id == self.service.machine_id
            and item.host == lease.host
            and item.anchor_valid
            and item.source == "session-start"
        ]
        if len(valid) != 1:
            return None
        return valid[0]

    def _release_binding_for_lease(self, lease: AuthorityLease) -> TrustedBinding:
        """Binding for release-only recovery (revoke/yield).

        The explicit session binding is preferred.  When a runtime was opened
        without that session, release may still use the Authority registration
        tuple so an emergency stop can release a registered lease; issuance,
        renewal and write validation never use this fallback.
        """
        explicit = self._explicit_binding_for_lease(lease)
        if explicit is not None:
            return explicit
        return self._registry_binding(self.service, lease)

    # ------------------------------------------------------------------
    # Pending task overlay for multi-step TaskFlow round transitions
    # ------------------------------------------------------------------
    @contextmanager
    def task_scope(self, task: TaskState) -> Iterator[None]:
        catalog = getattr(self.service, "catalog", None)
        pending = getattr(catalog, "pending", None)
        if callable(pending):
            with pending(to_authority_task(task)):
                yield
        else:
            yield

    # ------------------------------------------------------------------
    # LeaseAuthorityPort
    # ------------------------------------------------------------------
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
        request_id: str | None = None,
        ttl_seconds: float | None = None,
    ) -> Lease:
        project, task_id = task_key
        if project != self.service.project_id:
            raise TaskFlowError(
                "DENIED",
                "cross-project execution right request refused",
                target=f"{project}->{self.service.project_id}",
                rule="project_isolation",
                alternative="use the Authority project",
            )
        binding = self._resolve_binding(
            project,
            owner=owner,
            role=owner_role,
            host=host,
            session_id=session_id,
        )
        _ = scope_digest  # caller digest is advisory; Authority derives canonical scope
        try:
            lease = self.service.acquire(
                binding,
                task_id,
                stage,
                round,
                expected_rev,
                scope_digest=None,
                request_id=request_id,
                ttl_seconds=ttl_seconds,
            )
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        return from_authority_lease(lease)

    def current_lease(
        self,
        task_key: tuple[str, str],
        *,
        now: datetime | None = None,
    ) -> Lease | None:
        """Read-only view of the registered active lease.

        This never authorizes writes: ``validate_current`` and ``renew``
        require an explicit matching ``TrustedBinding``.  Expiry is judged by
        the write-point clock; the caller-supplied ``now`` is not trusted over
        the Authority clock.
        """
        project, task_id = task_key
        current_now = self._now()
        try:
            active = self.service.active_leases()
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        matches = [
            item
            for item in active
            if item.project_id == project and item.task_id == task_id
        ]
        alive = [
            item for item in matches if _utc(item.expires_at) > current_now
        ]
        if not alive:
            return None
        if len(alive) > 1:
            raise TaskFlowError(
                "UNCERTAIN",
                "more than one registered lease is active for this task",
                target=f"{project}:{task_id}",
                rule="single_current_lease",
                alternative="stop writing and verify the write point registration",
                details={"lease_ids": [item.lease_id for item in alive]},
            )
        return from_authority_lease(alive[0])

    @staticmethod
    def _lease_matches(presented: Lease, registered: AuthorityLease) -> bool:
        return (
            presented.lease_id == registered.lease_id
            and presented.project == registered.project_id
            and presented.task_id == registered.task_id
            and presented.stage == registered.stage
            and presented.round == registered.round
            and presented.owner == registered.owner
            and presented.owner_role == registered.role
            and presented.host == registered.host
            and presented.session_id == registered.session_id
            and presented.fence == registered.fence
            and presented.scope_digest == registered.scope_digest
            and presented.issued_at is not None
            and _utc(presented.issued_at) == _utc(registered.issued_at)
            and presented.expires_at is not None
            and _utc(presented.expires_at) == _utc(registered.expires_at)
        )

    def _inactive_status(self, lease: Lease) -> str:
        if lease.revoked:
            return "revoked"
        try:
            events = self.service.events()
        except Exception:
            return "unavailable"
        for event in events:
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            ids: set[str] = set()
            if payload.get("lease_id"):
                ids.add(str(payload["lease_id"]))
            for item in payload.get("revoked_lease_ids") or ():
                ids.add(str(item))
            if lease.lease_id not in ids:
                continue
            kind = str(event.get("kind") or "")
            if kind in (
                "lease.yielded",
                "lease.reclaimed",
                "authority.revoked",
            ):
                return "revoked"
        return "historical"

    def validate_current(
        self,
        lease: Lease,
        *,
        task_key: tuple[str, str],
        stage: str,
        round: int,
        now: datetime,
    ) -> LeaseCheck:
        project, task_id = task_key
        if lease.project != project or lease.task_id != task_id:
            return LeaseCheck(False, False, "wrong_task", "lease belongs to another project/task")
        if lease.revoked:
            return LeaseCheck(False, False, "revoked", lease.revoked_reason or "lease revoked")
        if lease.stage != stage:
            return LeaseCheck(False, False, "wrong_stage", "lease stage mismatch")
        if lease.round != round:
            return LeaseCheck(False, False, "wrong_round", "lease round mismatch")
        try:
            active = self.service.active_leases()
        except AuthorityError as exc:
            return LeaseCheck(False, False, "unavailable", exc.message)
        registered = next(
            (
                item
                for item in active
                if item.lease_id == lease.lease_id
                and item.project_id == project
                and item.task_id == task_id
            ),
            None,
        )
        if registered is None:
            status = self._inactive_status(lease)
            return LeaseCheck(False, False, status, "not the current registered lease")
        if not self._lease_matches(lease, registered):
            return LeaseCheck(
                False,
                False,
                "historical",
                "presented credential does not match the registered lease tuple",
            )
        binding = self._explicit_binding_for_lease(registered)
        if binding is None:
            return LeaseCheck(
                False,
                False,
                "no_binding",
                "no unique trusted session binding matches the registered lease",
            )
        request = ManagedWriteRequest(
            project_id=self.service.project_id,
            task_id=registered.task_id,
            stage=registered.stage,
            round=registered.round,
            fence=registered.fence,
            scope_digest=registered.scope_digest,
            paths=(registered.paths[0],),
            revision=registered.revision,
            operation="task_flow.validate",
            request_id=f"task-flow-validate:{registered.lease_id}",
        )
        try:
            self.service.verify_managed_write(binding, registered, request)
        except AuthorityExpired as exc:
            return LeaseCheck(False, False, "expired", exc.message)
        except AuthorityConflict as exc:
            code = str(exc.code)
            if code in {Code.OLD_ROUND, Code.ROUND_MISMATCH}:
                return LeaseCheck(False, False, "wrong_round", exc.message)
            if code in {Code.OLD_STAGE, Code.STAGE_MISMATCH}:
                return LeaseCheck(False, False, "wrong_stage", exc.message)
            return LeaseCheck(False, False, "historical", exc.message)
        except (AuthorityUncertain, AuthorityBusy) as exc:
            return LeaseCheck(False, False, "unavailable", exc.message)
        except AuthorityDenied as exc:
            code = str(exc.code)
            if code in {Code.OLD_STAGE, Code.STAGE_MISMATCH}:
                return LeaseCheck(False, False, "wrong_stage", exc.message)
            if code in {Code.OLD_ROUND, Code.ROUND_MISMATCH}:
                return LeaseCheck(False, False, "wrong_round", exc.message)
            if code in {Code.LEASE_RELEASED, Code.LEASE_REVOKED}:
                return LeaseCheck(False, False, "revoked", exc.message)
            if code in {Code.OLD_GENERATION}:
                return LeaseCheck(False, False, "revoked", exc.message)
            if code in {
                Code.TASK_NOT_OPEN,
                Code.TASK_NOT_FOUND,
                Code.TASK_NOT_DISPATCHABLE,
                Code.HOME_NOT_ACTIVE,
                Code.HOME_SEALED,
                Code.HOME_RETIRED,
                Code.CLOCK_ANOMALY,
                Code.CREDENTIAL_UNKNOWN,
                Code.CREDENTIAL_INVALID,
            }:
                return LeaseCheck(False, False, "unavailable", exc.message)
            return LeaseCheck(False, False, "historical", exc.message)
        except AuthorityError as exc:
            return LeaseCheck(False, False, "unavailable", exc.message)
        return LeaseCheck(True, True, "valid", "", fence=registered.fence)

    def is_heartbeat_current(
        self,
        heartbeat: HeartbeatRecord,
        *,
        task_key: tuple[str, str],
        now: datetime,
    ) -> bool:
        current = self.current_lease(task_key, now=now)
        if current is None:
            return False
        check = self.validate_current(
            current,
            task_key=task_key,
            stage=current.stage,
            round=current.round,
            now=now,
        )
        if not check.valid:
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

    # ------------------------------------------------------------------
    # Revocation, renewal and yield
    # ------------------------------------------------------------------
    def _active_registered(self, lease: Lease) -> AuthorityLease | None:
        for item in self.service.active_leases():
            if (
                item.lease_id == lease.lease_id
                and item.project_id == lease.project
                and item.task_id == lease.task_id
            ):
                return item
        return None

    def revoke(self, lease: Lease, *, reason: str, now: datetime | None = None) -> None:
        try:
            registered = self._active_registered(lease)
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        if registered is None:
            if self._inactive_status(lease) == "revoked":
                return None
            raise TaskFlowError(
                "UNCERTAIN",
                "lease revocation could not be confirmed; no active registered lease",
                target=lease.lease_id,
                rule="revoke_must_be_confirmed",
                alternative="verify the write point registration before closing or submitting",
            )
        if not self._lease_matches(lease, registered):
            raise TaskFlowError(
                "CONFLICT",
                "presented lease does not match the registered active lease",
                target=lease.lease_id,
                rule="credential_tuple_match",
                alternative="re-read the current lease and retry",
            )
        # Release-only recovery path: releasing a registered lease is allowed
        # via the registry tuple when the current runtime lacks that session
        # binding; write authorization and renewal never use this fallback.
        binding = self._release_binding_for_lease(registered)
        checkpoint = YieldCheckpoint(
            diff_digest=stable_digest(
                {"lease_id": registered.lease_id, "reason": reason}
            ),
            results=(reason or "released",),
            drain_confirmed=True,
        )
        request_id = f"task-flow-revoke:{registered.lease_id}:{reason or 'released'}"
        try:
            self.service.yield_lease(
                binding,
                registered,
                checkpoint,
                target=reason or None,
                request_id=request_id,
            )
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        return None

    def renew(
        self,
        lease: Lease,
        *,
        expected_rev: int | None = None,
        ttl_seconds: float | None = None,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> Lease:
        try:
            registered = self._active_registered(lease)
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        if registered is None or not self._lease_matches(lease, registered):
            raise TaskFlowError(
                "DENIED",
                "only the current registered lease can be renewed",
                target=lease.lease_id,
                rule="lease_not_current",
                alternative="acquire a fresh lease in the bound session",
            )
        binding = self._explicit_binding_for_lease(registered)
        if binding is None:
            raise TaskFlowError(
                "DENIED",
                "renewal requires a unique trusted session binding for the lease identity",
                target=lease.lease_id,
                rule="trusted_binding_required",
                alternative="renew from the bound session or acquire a new lease in a bound session",
                details={
                    "owner": registered.owner,
                    "role": registered.role,
                    "host": registered.host,
                    "session": registered.session_id,
                },
            )
        rev = registered.revision if expected_rev is None else expected_rev
        try:
            refreshed = self.service.renew(
                binding,
                registered,
                rev,
                request_id=request_id,
                ttl_seconds=ttl_seconds,
            )
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        return from_authority_lease(refreshed)

    def yield_lease(
        self,
        lease: Lease,
        checkpoint: Any = None,
        *,
        target: str | None = None,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> Any:
        try:
            registered = self._active_registered(lease)
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc
        if registered is None or not self._lease_matches(lease, registered):
            raise TaskFlowError(
                "DENIED",
                "only the current registered lease can be yielded",
                target=lease.lease_id,
                rule="lease_not_current",
                alternative="verify the current registered lease before yielding",
            )
        binding = self._release_binding_for_lease(registered)
        if checkpoint is None:
            checkpoint = YieldCheckpoint(
                diff_digest=stable_digest(
                    {"lease_id": registered.lease_id, "kind": "task-flow-yield"}
                ),
                results=("yielded",),
                drain_confirmed=True,
            )
        try:
            return self.service.yield_lease(
                binding,
                registered,
                checkpoint,
                target=target,
                request_id=request_id,
            )
        except AuthorityError as exc:
            raise _authority_to_taskflow_error(exc) from exc

    # ------------------------------------------------------------------
    # Heartbeat observation
    # ------------------------------------------------------------------
    def record_heartbeat(self, heartbeat: HeartbeatRecord) -> bool:
        candidates = [
            item
            for item in self.bindings
            if item.project_id == heartbeat.project
            and item.actor_id == heartbeat.owner
            and item.session_id == heartbeat.session_id
            and item.machine_id == self.service.machine_id
            and item.anchor_valid
            and item.source == "session-start"
        ]
        if len(candidates) != 1:
            return False
        observed = heartbeat.at.isoformat() if heartbeat.at is not None else None
        try:
            self.service.heartbeat(
                candidates[0],
                task_id=heartbeat.task_id,
                stage=heartbeat.stage,
                round=heartbeat.round,
                observed_at=observed,
            )
        except AuthorityError:
            return False
        return True


__all__ = [
    "AuthorityLeaseAdapter",
    "from_authority_lease",
    "to_authority_task",
]
