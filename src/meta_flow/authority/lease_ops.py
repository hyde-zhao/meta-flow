"""Lease operations: Acquire, Renew, Yield, heartbeat, actions and reclaim."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from .clock import ensure_utc, epoch, from_epoch, from_iso, iso
from .errors import (
    AuthorityConflict,
    AuthorityDenied,
    AuthorityExpired,
    AuthorityUncertain,
    Code,
)
from .models import (
    ExternalActionRecord,
    HandoffRecord,
    HeartbeatReceipt,
    InFlightAction,
    Lease,
    ObjectRef,
    ReclaimReceipt,
    SideEffectCheck,
    TrustedBinding,
    YieldCheckpoint,
    YieldReceipt,
    canonical_json,
    digest_mapping,
)
from .scope import find_overlaps, normalize_paths


class LeaseOpsMixin:
    """Methods composed into :class:`AuthorityService`."""

    # ------------------------------------------------------------------
    # Acquire
    # ------------------------------------------------------------------

    def acquire(
        self,
        binding: TrustedBinding,
        task: str,
        stage: str,
        round: int,
        expected_rev: int,
        *,
        scope_digest: str | None = None,
        request_id: str | None = None,
        ttl_seconds: float | None = None,
        client_fields: Mapping[str, Any] | None = None,
    ) -> Lease:
        self._check_binding(binding)
        self._check_claims(binding, client_fields)
        self._precheck_home_active()
        ttl = self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise AuthorityDenied(
                "lease ttl must be positive",
                code=Code.INPUT_GAP,
                obj=f"ttl={ttl}",
                rule="lease lifetime must be a positive number of seconds",
                alternative="supply a positive ttl_seconds or use the default",
                evidence="ttl_non_positive",
            )
        task_state = self._task_for(task)
        paths, derived_digest = self._scope_of(task_state)
        if scope_digest is not None and scope_digest != derived_digest:
            raise AuthorityDenied(
                "scope digest does not match the task scope",
                code=Code.SCOPE_DIGEST_MISMATCH,
                obj=f"task={task}",
                rule="execution rights bind the canonical scope digest",
                alternative="use the digest of the current task scope",
                evidence=f"requested={scope_digest} derived={derived_digest}",
            )
        self._check_task_ready(task_state, binding, stage, round, expected_rev)
        conflicts: list[dict[str, Any]] = []
        for other in self.catalog.open_tasks():
            if other.task_id == task_state.task_id:
                continue
            other_paths = self._open_task_paths(other)
            overlaps = find_overlaps(paths, other_paths)
            if overlaps:
                conflicts.append(
                    {
                        "task_id": other.task_id,
                        "overlaps": [list(pair) for pair in overlaps],
                    }
                )
        if conflicts:
            raise AuthorityDenied(
                "requested scope overlaps another open task",
                code=Code.PATH_CONFLICT,
                obj=f"task={task_state.task_id}",
                rule=("different tasks may run in parallel only when paths do not overlap"),
                alternative=("wait for the conflicting task to close or narrow the scope"),
                evidence=f"conflicts={conflicts}",
                details={"conflicts": conflicts},
            )
        now = self._now()
        request_digest = self._request_digest(
            binding,
            task_state.task_id,
            stage,
            round,
            task_state.revision,
            derived_digest,
            paths,
            ttl,
        )
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            if self._task_for(task) != task_state:
                raise AuthorityConflict("task changed while acquiring lease", code=Code.STALE_REV,
                                        obj=task, rule="task_revision", alternative="reload before claiming")
            meta = self.registry.meta(conn)
            state = meta.get("state", "uninitialized")
            if state == "uninitialized":
                raise AuthorityDenied(
                    "home is not activated; project is read-only",
                    code=Code.HOME_NOT_ACTIVE,
                    obj=f"project={self.project_id}",
                    rule="no execution right exists before home activation",
                    alternative=(
                        "rebuild read-only and obtain a registered MoveHome "
                        "handoff or verified recovery before acquiring"
                    ),
                    evidence="state=uninitialized",
                )
            if state == "sealed":
                raise AuthorityDenied(
                    "home is sealed for handoff; issuance is stopped",
                    code=Code.HOME_SEALED,
                    obj=f"machine={self.machine_id}",
                    rule="sealed homes block new actions until handoff completes",
                    alternative="complete MoveHome with the bound target/challenge",
                    evidence="state=sealed",
                )
            if state == "retired":
                raise AuthorityDenied(
                    "home is retired; issuance is stopped",
                    code=Code.HOME_RETIRED,
                    obj=f"machine={self.machine_id}",
                    rule="retired homes never resume; there is no timeout rollback",
                    alternative="use the activated target home",
                    evidence="state=retired",
                )
            if request_id is not None:
                existing = conn.execute(
                    "SELECT * FROM leases WHERE request_id = ?", (request_id,)
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != request_digest:
                        raise AuthorityConflict(
                            "request_id reused with different parameters",
                            code=Code.CONFLICT,
                            obj=f"request_id={request_id}",
                            rule="idempotency keys bind one exact request",
                            alternative="use a fresh request_id for a new claim",
                            evidence="same_key_different_params",
                        )
                    if existing["status"] != "active":
                        raise AuthorityConflict(
                            "request_id was already consumed",
                            code=Code.CONFLICT,
                            obj=f"request_id={request_id}",
                            rule="a consumed claim request is not reissued",
                            alternative="submit a new claim request",
                            evidence=f"status={existing['status']}",
                        )
                    if float(existing["expires_at"]) <= epoch(now):
                        raise AuthorityExpired(
                            "original lease has expired",
                            obj=f"lease={existing['lease_id']}",
                            rule="expired leases reject old writes and retries",
                            alternative="reclaim the expired lease before re-acquiring",
                            evidence=f"expires_at={existing['expires_at']}",
                        )
                    return self._lease_from_row(existing)
            self._check_issuance_clock(meta, now)
            active_rows = self._active_lease_rows(conn)
            expired_same: list[Any] = []
            for row in active_rows:
                if row["task_id"] != task_state.task_id:
                    continue
                if float(row["expires_at"]) <= epoch(now):
                    expired_same.append(row)
                    continue
                raise AuthorityDenied(
                    "task stage already has an active lease",
                    code=Code.LEASE_HELD,
                    obj=f"task={task} stage={stage} round={round}",
                    rule="dual claim only one succeeds; one valid right per stage",
                    alternative=(
                        "renew or yield the existing lease, or wait until it expires and reclaim it"
                    ),
                    evidence=(f"active_lease={row['lease_id']} fence={row['fence']}"),
                    details={"active_lease_id": row["lease_id"]},
                )
            if expired_same:
                ids = [row["lease_id"] for row in expired_same]
                raise AuthorityUncertain(
                    "expired_lease_needs_reclaim",
                    "an expired lease has not been reclaimed; re-acquisition "
                    "is blocked until old execution is isolated and side "
                    "effects are verified",
                    obj=f"task={task}",
                    rule=(
                        "current right is unclear after expiry; stop writing "
                        "and reclaim before issuing a new right"
                    ),
                    alternative=(
                        f"mf r5 lease show {task}；由 Maintainer 核实隔离与副作用后执行 mf r5 lease reclaim {task}。"
                    ),
                    evidence=f"expired_leases={ids}",
                    details={"lease_ids": ids},
                )
            for row in active_rows:
                if row["task_id"] == task_state.task_id:
                    continue
                row_paths = tuple(json.loads(row["paths"]))
                overlaps = find_overlaps(paths, row_paths)
                if overlaps:
                    raise AuthorityDenied(
                        "requested scope overlaps an active lease",
                        code=Code.PATH_CONFLICT,
                        obj=f"task={task_state.task_id}",
                        rule=("parallel tasks must not overlap the paths of active leases"),
                        alternative=(
                            "wait for the conflicting lease to be yielded or narrow the scope"
                        ),
                        evidence=(f"active_lease={row['lease_id']} overlaps={overlaps}"),
                        details={
                            "active_lease_id": row["lease_id"],
                            "overlaps": [list(pair) for pair in overlaps],
                        },
                    )
            generation = int(meta.get("home_generation", "0"))
            fence = int(meta.get("fence", "0")) + 1
            lease_id = f"LS-{uuid.uuid4().hex[:16]}"
            expires_at = now + timedelta(seconds=ttl)
            lease = Lease(
                lease_id=lease_id,
                project_id=self.project_id,
                home_generation=generation,
                task_id=task_state.task_id,
                stage=stage,
                round=round,
                owner=binding.actor_id,
                role=binding.role,
                host=binding.host,
                session_id=binding.session_id,
                scope_digest=derived_digest,
                paths=paths,
                fence=fence,
                revision=task_state.revision,
                issued_at=now,
                expires_at=expires_at,
            )
            lease = self._sign_lease(lease)
            conn.execute(
                "INSERT INTO leases ("
                "lease_id, project_id, home_generation, task_id, stage, round, "
                "owner, role, host, session_id, scope_digest, paths, fence, "
                "revision, issued_at, expires_at, request_id, request_digest, "
                "credential_json, status"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                (
                    lease.lease_id,
                    lease.project_id,
                    lease.home_generation,
                    lease.task_id,
                    lease.stage,
                    lease.round,
                    lease.owner,
                    lease.role,
                    lease.host,
                    lease.session_id,
                    lease.scope_digest,
                    json.dumps(list(lease.paths)),
                    lease.fence,
                    lease.revision,
                    epoch(lease.issued_at),
                    epoch(lease.expires_at),
                    request_id,
                    request_digest if request_id is not None else None,
                    canonical_json(lease.to_dict()),
                ),
            )
            self.registry.set_meta(conn, "fence", str(fence))
            self.registry.set_meta(conn, "last_clock_at", iso(now))
            self.registry.append_event(
                conn,
                "lease.acquired",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "lease_id": lease.lease_id,
                    "task_id": lease.task_id,
                    "stage": lease.stage,
                    "round": lease.round,
                    "owner": lease.owner,
                    "host": lease.host,
                    "session_id": lease.session_id,
                    "scope_digest": lease.scope_digest,
                    "fence": lease.fence,
                    "generation": lease.home_generation,
                    "revision": lease.revision,
                    "expires_at": iso(lease.expires_at),
                    "request_id": request_id,
                },
            )
            self.registry.refresh_marker(conn, now)
            return lease

    @staticmethod
    def _open_task_paths(other: Any) -> tuple[str, ...]:
        try:
            return normalize_paths(other.scope_paths)
        except AuthorityDenied as exc:
            raise AuthorityDenied(
                "another open task has an invalid scope",
                code=Code.PATH_CONFLICT,
                obj=f"task={other.task_id}",
                rule="open task scopes must be valid before parallel acquisition",
                alternative="fix the other task scope or wait for it to close",
                evidence="invalid_scope",
            ) from exc

    @staticmethod
    def _active_lease_rows(conn: sqlite3.Connection) -> list[Any]:
        return conn.execute(
            "SELECT * FROM leases WHERE status = 'active' ORDER BY lease_id"
        ).fetchall()

    # ------------------------------------------------------------------
    # Renew
    # ------------------------------------------------------------------

    def renew(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        expected_rev: int,
        *,
        request_id: str | None = None,
        ttl_seconds: float | None = None,
    ) -> Lease:
        self._check_binding(binding)
        lease_obj = self._decode_lease(lease)
        ttl = self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise AuthorityDenied(
                "lease ttl must be positive",
                code=Code.INPUT_GAP,
                obj=f"ttl={ttl}",
                rule="lease lifetime must be a positive number of seconds",
                alternative="supply a positive ttl_seconds",
                evidence="ttl_non_positive",
            )
        now = self._now()
        renew_digest = digest_mapping(
            {
                "lease_id": lease_obj.lease_id,
                "expected_rev": expected_rev,
                "ttl": ttl,
                "session": binding.session_id,
                "owner": binding.actor_id,
                "host": binding.host,
            }
        )
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            logged = None
            if request_id is not None:
                logged = conn.execute(
                    "SELECT * FROM renew_log WHERE request_id = ?", (request_id,)
                ).fetchone()
            if logged is not None:
                if logged["digest"] != renew_digest:
                    raise AuthorityConflict(
                        "renew request_id reused with different parameters",
                        code=Code.CONFLICT,
                        obj=f"request_id={request_id}",
                        rule="idempotency keys bind one exact renew request",
                        alternative="use a fresh request_id for a new renew",
                        evidence="same_key_different_params",
                    )
                row, meta, task = self._load_active_lease(
                    conn,
                    binding,
                    lease_obj,
                    now,
                    ignore_expiry_binding=True,
                )
                if expected_rev != lease_obj.revision or expected_rev != task.revision:
                    raise AuthorityConflict(
                        "expected revision does not match the current task/lease",
                        code=Code.STALE_REV,
                        obj=f"task={task.task_id}",
                        rule="renew must present the current revision",
                        alternative="re-read the task and retry with expectedRev",
                        evidence=(
                            f"expected_rev={expected_rev} "
                            f"lease_rev={lease_obj.revision} "
                            f"task_rev={task.revision}"
                        ),
                    )
                original_expiry = ensure_utc(from_epoch(float(logged["expires_at"])))
                return self._sign_lease(
                    Lease(
                        lease_id=lease_obj.lease_id,
                        project_id=lease_obj.project_id,
                        home_generation=lease_obj.home_generation,
                        task_id=lease_obj.task_id,
                        stage=lease_obj.stage,
                        round=lease_obj.round,
                        owner=lease_obj.owner,
                        role=lease_obj.role,
                        host=lease_obj.host,
                        session_id=lease_obj.session_id,
                        scope_digest=lease_obj.scope_digest,
                        paths=lease_obj.paths,
                        fence=lease_obj.fence,
                        revision=lease_obj.revision,
                        issued_at=lease_obj.issued_at,
                        expires_at=original_expiry,
                    )
                )
            row, meta, task = self._load_active_lease(conn, binding, lease_obj, now)
            if expected_rev != lease_obj.revision or expected_rev != task.revision:
                raise AuthorityConflict(
                    "expected revision does not match the current task/lease",
                    code=Code.STALE_REV,
                    obj=f"task={task.task_id}",
                    rule="renew must present the current revision",
                    alternative="re-read the task and retry with expectedRev",
                    evidence=(
                        f"expected_rev={expected_rev} "
                        f"lease_rev={lease_obj.revision} "
                        f"task_rev={task.revision}"
                    ),
                )
            current_expiry = ensure_utc(from_epoch(float(row["expires_at"])))
            new_expiry = max(current_expiry, now + timedelta(seconds=ttl))
            updated = Lease(
                lease_id=lease_obj.lease_id,
                project_id=lease_obj.project_id,
                home_generation=lease_obj.home_generation,
                task_id=lease_obj.task_id,
                stage=lease_obj.stage,
                round=lease_obj.round,
                owner=lease_obj.owner,
                role=lease_obj.role,
                host=lease_obj.host,
                session_id=lease_obj.session_id,
                scope_digest=lease_obj.scope_digest,
                paths=lease_obj.paths,
                fence=lease_obj.fence,
                revision=lease_obj.revision,
                issued_at=lease_obj.issued_at,
                expires_at=new_expiry,
            )
            updated = self._sign_lease(updated)
            conn.execute(
                "UPDATE leases SET expires_at = ?, last_renew_at = ?, "
                "last_renew_request_id = ?, last_renew_expires_at = ?, "
                "last_renew_digest = ?, credential_json = ? WHERE lease_id = ?",
                (
                    epoch(new_expiry),
                    epoch(now),
                    request_id,
                    epoch(new_expiry),
                    renew_digest,
                    canonical_json(updated.to_dict()),
                    lease_obj.lease_id,
                ),
            )
            if request_id is not None:
                conn.execute(
                    "INSERT INTO renew_log(request_id, lease_id, digest, "
                    "expires_at, at) VALUES (?, ?, ?, ?, ?)",
                    (
                        request_id,
                        lease_obj.lease_id,
                        renew_digest,
                        epoch(new_expiry),
                        iso(now),
                    ),
                )
            self.registry.set_meta(conn, "last_clock_at", iso(now))
            self.registry.append_event(
                conn,
                "lease.renewed",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "lease_id": lease_obj.lease_id,
                    "task_id": lease_obj.task_id,
                    "stage": lease_obj.stage,
                    "round": lease_obj.round,
                    "fence": lease_obj.fence,
                    "previous_expires_at": iso(current_expiry),
                    "expires_at": iso(new_expiry),
                    "request_id": request_id,
                },
            )
            self.registry.refresh_marker(conn, now)
            return updated

    # ------------------------------------------------------------------
    # Yield
    # ------------------------------------------------------------------

    def _validate_checkpoint(self, checkpoint: YieldCheckpoint) -> None:
        if not isinstance(checkpoint, YieldCheckpoint):
            raise AuthorityDenied(
                "yield checkpoint is missing",
                code=Code.CHECKPOINT_INCOMPLETE,
                obj="checkpoint",
                rule="Yield requires a checkpoint preserving diff and results",
                alternative="supply YieldCheckpoint",
                evidence=f"type={type(checkpoint).__name__}",
            )
        if not isinstance(checkpoint.diff_digest, str) or not checkpoint.diff_digest.strip():
            raise AuthorityDenied(
                "checkpoint is missing the diff digest",
                code=Code.CHECKPOINT_INCOMPLETE,
                obj="checkpoint.diff_digest",
                rule="checkpoint preserves diff, untracked files, object refs and results",
                alternative="supply a digest of the preserved diff",
                evidence="diff_digest_empty",
            )
        try:
            normalize_paths(checkpoint.untracked_files)
        except AuthorityDenied as exc:
            raise AuthorityDenied(
                "checkpoint untracked file path is invalid",
                code=Code.CHECKPOINT_INCOMPLETE,
                obj="checkpoint.untracked_files",
                rule="untracked files must be relative project paths",
                alternative="fix the untracked file list",
                evidence=exc.evidence,
            ) from exc
        for ref in checkpoint.object_refs:
            if (
                not isinstance(ref, ObjectRef)
                or not ref.logical_id.strip()
                or not ref.digest.strip()
            ):
                raise AuthorityDenied(
                    "checkpoint object reference is incomplete",
                    code=Code.CHECKPOINT_INCOMPLETE,
                    obj="checkpoint.object_refs",
                    rule="object references preserve logical id and digest",
                    alternative="supply complete object references",
                    evidence="object_ref_incomplete",
                )
        for result in checkpoint.results:
            if not isinstance(result, str) or not result.strip():
                raise AuthorityDenied(
                    "checkpoint result entry is invalid",
                    code=Code.CHECKPOINT_INCOMPLETE,
                    obj="checkpoint.results",
                    rule="results must be non-empty strings",
                    alternative="fix the result entries",
                    evidence="result_entry_invalid",
                )
        for action in checkpoint.in_flight_actions:
            if not isinstance(action, InFlightAction) or not action.action_id.strip():
                raise AuthorityDenied(
                    "checkpoint in-flight action is incomplete",
                    code=Code.NOT_DRAINED,
                    obj="checkpoint.in_flight_actions",
                    rule="issued actions must be identified and drained",
                    alternative="supply complete action records",
                    evidence="action_incomplete",
                )

    def yield_lease(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        checkpoint: YieldCheckpoint,
        target: str | None = None,
        *,
        request_id: str | None = None,
    ) -> YieldReceipt:
        self._check_binding(binding)
        lease_obj = self._decode_lease(lease)
        self._validate_checkpoint(checkpoint)
        checkpoint_dict = checkpoint.to_dict()
        checkpoint_digest = digest_mapping(checkpoint_dict)
        undrained_checkpoint = [
            action.action_id
            for action in checkpoint.in_flight_actions
            if action.state != "confirmed"
        ]
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            if request_id is not None:
                existing = conn.execute(
                    "SELECT * FROM handoffs WHERE request_id = ?", (request_id,)
                ).fetchone()
                if existing is not None:
                    if (
                        existing["lease_id"] != lease_obj.lease_id
                        or existing["checkpoint_digest"] != checkpoint_digest
                        or existing["target"] != target
                    ):
                        raise AuthorityConflict(
                            "yield request_id reused with different parameters",
                            code=Code.CONFLICT,
                            obj=f"request_id={request_id}",
                            rule="idempotency keys bind one exact yield request",
                            alternative="use a fresh request_id",
                            evidence="same_key_different_params",
                        )
                    self._check_replay_identity(binding, lease_obj)
                    return self._yield_receipt_from_row(existing, conn, idempotent_replay=True)
            row, meta, task = self._load_active_lease(conn, binding, lease_obj, now)
            recorded = conn.execute(
                "SELECT * FROM external_actions WHERE lease_id = ? ORDER BY action_id",
                (lease_obj.lease_id,),
            ).fetchall()
            pending_recorded = [rec["action_id"] for rec in recorded if rec["state"] != "confirmed"]
            if not checkpoint.drain_confirmed or undrained_checkpoint or pending_recorded:
                raise AuthorityDenied(
                    "issued actions are not drained; yield is refused",
                    code=Code.NOT_DRAINED,
                    obj=(f"lease={lease_obj.lease_id} task={lease_obj.task_id}"),
                    rule=(
                        "yield blocks new actions, checks issued actions and "
                        "only releases the right after they are drained"
                    ),
                    alternative=(
                        "confirm each issued external action and resubmit a drained checkpoint"
                    ),
                    evidence=(
                        f"pending_recorded={pending_recorded} "
                        f"undrained_checkpoint={undrained_checkpoint} "
                        f"drain_confirmed={checkpoint.drain_confirmed}"
                    ),
                    details={
                        "pending_recorded": pending_recorded,
                        "undrained_checkpoint": undrained_checkpoint,
                        "drain_confirmed": checkpoint.drain_confirmed,
                    },
                )
            new_fence = int(meta.get("fence", "0")) + 1
            handoff_id = f"HO-{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT INTO handoffs ("
                "handoff_id, project_id, lease_id, task_id, stage, round, "
                "owner, target, checkpoint_json, checkpoint_digest, request_id, "
                "lease_fence, fence, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    handoff_id,
                    self.project_id,
                    lease_obj.lease_id,
                    lease_obj.task_id,
                    lease_obj.stage,
                    lease_obj.round,
                    lease_obj.owner,
                    target,
                    canonical_json(checkpoint_dict),
                    checkpoint_digest,
                    request_id,
                    lease_obj.fence,
                    new_fence,
                    iso(now),
                ),
            )
            conn.execute(
                "UPDATE leases SET status = 'yielded', released_at = ?, "
                "handoff_id = ? WHERE lease_id = ?",
                (epoch(now), handoff_id, lease_obj.lease_id),
            )
            self.registry.set_meta(conn, "fence", str(new_fence))
            self.registry.append_event(
                conn,
                "lease.yielded",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "handoff_id": handoff_id,
                    "lease_id": lease_obj.lease_id,
                    "task_id": lease_obj.task_id,
                    "stage": lease_obj.stage,
                    "round": lease_obj.round,
                    "lease_fence": lease_obj.fence,
                    "fence": new_fence,
                    "checkpoint_digest": checkpoint_digest,
                    "target": target,
                    "confirmed_action_ids": [rec["action_id"] for rec in recorded],
                },
            )
            self.registry.refresh_marker(conn, now)
            created_row = conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
            return self._yield_receipt_from_row(created_row, conn, idempotent_replay=False)

    def _check_replay_identity(self, binding: TrustedBinding, lease: Lease) -> None:
        if lease.project_id != self.project_id:
            raise AuthorityDenied(
                "credential targets another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={lease.project_id}",
                rule="credentials are project-scoped",
                alternative="use a credential of the current project",
                evidence=f"current_project={self.project_id}",
            )
        if lease.session_id != binding.session_id:
            raise AuthorityDenied(
                "credential belongs to another session",
                code=Code.OLD_SESSION,
                obj=f"lease={lease.lease_id}",
                rule="reconnected or old sessions cannot replay another session's request",
                alternative="use the original session or acquire a new lease",
                evidence=f"credential_session={lease.session_id}",
            )
        if lease.owner != binding.actor_id:
            raise AuthorityDenied(
                "credential owner does not match the trusted actor",
                code=Code.OWNER_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the owner",
                alternative="use the owner session",
                evidence=f"credential_owner={lease.owner}",
            )
        if lease.host != binding.host:
            raise AuthorityDenied(
                "credential host does not match the trusted host",
                code=Code.HOST_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the host",
                alternative="use the bound host session",
                evidence=f"credential_host={lease.host}",
            )
        if lease.role != binding.role:
            raise AuthorityDenied(
                "credential role does not match the trusted role",
                code=Code.ROLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the trusted role",
                alternative="use an authorized worker session",
                evidence=f"credential_role={lease.role}",
            )

    def _yield_receipt_from_row(
        self, row: Any, conn: sqlite3.Connection, *, idempotent_replay: bool
    ) -> YieldReceipt:
        checkpoint = json.loads(row["checkpoint_json"])
        object_refs = tuple(
            ObjectRef(
                logical_id=str(ref["logical_id"]),
                digest=str(ref["digest"]),
                location=str(ref.get("location", "")),
                length=ref.get("length"),
            )
            for ref in checkpoint.get("object_refs", [])
        )
        action_rows = conn.execute(
            "SELECT action_id FROM external_actions "
            "WHERE lease_id = ? AND state = 'confirmed' ORDER BY action_id",
            (row["lease_id"],),
        ).fetchall()
        confirmed = {rec["action_id"] for rec in action_rows}
        for action in checkpoint.get("in_flight_actions", []):
            if action.get("state") == "confirmed" and action.get("action_id"):
                confirmed.add(str(action["action_id"]))
        return YieldReceipt(
            handoff_id=row["handoff_id"],
            lease_id=row["lease_id"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            stage=row["stage"],
            round=int(row["round"]),
            lease_fence=int(row["lease_fence"]),
            fence=int(row["fence"]),
            released_at=from_iso(row["created_at"]),
            checkpoint_digest=row["checkpoint_digest"],
            diff_digest=str(checkpoint.get("diff_digest", "")),
            untracked_files=tuple(normalize_paths(checkpoint.get("untracked_files", ()))),
            object_refs=object_refs,
            results=tuple(str(item) for item in checkpoint.get("results", ())),
            confirmed_action_ids=tuple(sorted(confirmed)),
            target=row["target"],
            idempotent_replay=idempotent_replay,
        )

    def lookup_handoff(
        self,
        handoff_id: str | None = None,
        *,
        task_id: str | None = None,
        lease_id: str | None = None,
    ) -> HandoffRecord | None:
        if handoff_id is None and task_id is None and lease_id is None:
            raise AuthorityDenied(
                "handoff lookup needs an id or task/lease reference",
                code=Code.INPUT_GAP,
                obj="handoff",
                rule="lost responses are resolved by handoff number or task",
                alternative="supply handoff_id, task_id or lease_id",
                evidence="lookup_key_missing",
            )
        with self.registry.transaction(immediate=False) as conn:
            if handoff_id is not None:
                row = conn.execute(
                    "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
                ).fetchone()
            elif lease_id is not None:
                row = conn.execute(
                    "SELECT * FROM handoffs WHERE lease_id = ? "
                    "ORDER BY created_at DESC, handoff_id DESC LIMIT 1",
                    (lease_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM handoffs WHERE task_id = ? "
                    "ORDER BY created_at DESC, handoff_id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
            if row is None:
                return None
            return self._handoff_record_from_row(row)

    @staticmethod
    def _handoff_record_from_row(row: Any) -> HandoffRecord:
        return HandoffRecord(
            handoff_id=row["handoff_id"],
            lease_id=row["lease_id"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            stage=row["stage"],
            round=int(row["round"]),
            owner=row["owner"],
            target=row["target"],
            checkpoint_digest=row["checkpoint_digest"],
            checkpoint=json.loads(row["checkpoint_json"]),
            lease_fence=int(row["lease_fence"]),
            fence=int(row["fence"]),
            created_at=row["created_at"],
        )

    # ------------------------------------------------------------------
    # Heartbeat (observation only)
    # ------------------------------------------------------------------

    def heartbeat(
        self,
        binding: TrustedBinding,
        *,
        lease_id: str | None = None,
        task_id: str | None = None,
        stage: str | None = None,
        round: int | None = None,
        observed_at: str | None = None,
    ) -> HeartbeatReceipt:
        self._check_binding(binding, require_role=False)
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            row = None
            if lease_id is not None:
                row = conn.execute(
                    "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
                ).fetchone()
            elif task_id is not None and stage is not None and round is not None:
                row = conn.execute(
                    "SELECT * FROM leases WHERE task_id = ? AND stage = ? "
                    "AND round = ? ORDER BY issued_at DESC LIMIT 1",
                    (task_id, stage, round),
                ).fetchone()
            state = meta.get("state", "uninitialized")
            status = "UNKNOWN_LEASE"
            detail = ""
            active_ok = False
            if row is None:
                status = "HOME_NOT_ACTIVE" if state == "uninitialized" else "UNKNOWN_LEASE"
                detail = "no matching registered lease"
            elif state in ("sealed", "retired"):
                status = f"HOME_{state.upper()}"
                detail = f"home state is {state}"
            elif row["status"] != "active":
                status = str(row["status"]).upper()
                detail = f"lease status is {row['status']}"
            elif int(row["home_generation"]) != int(meta.get("home_generation", "0")):
                status = "OLD_GENERATION"
                detail = "lease belongs to an old home generation"
            elif row["session_id"] != binding.session_id:
                status = "OLD_SESSION"
                detail = "heartbeat came from a different session"
            elif task_id is not None and row["task_id"] != task_id:
                status = "TASK_MISMATCH"
                detail = "lease belongs to another task"
            elif stage is not None and row["stage"] != stage:
                status = "OLD_STAGE"
                detail = "lease belongs to another stage"
            elif round is not None and row["round"] != round:
                status = "OLD_ROUND"
                detail = "lease belongs to another round"
            else:
                task = self.catalog.get(row["task_id"])
                if task is not None and task.stage != row["stage"]:
                    status = "OLD_STAGE"
                    detail = "task advanced to another stage"
                elif task is not None and task.round != row["round"]:
                    status = "OLD_ROUND"
                    detail = "task advanced to another round"
                elif now < from_epoch(float(row["issued_at"])):
                    status = "CLOCK_ANOMALY"
                    detail = "write-point clock is before lease issuance"
                elif now >= from_epoch(float(row["expires_at"])):
                    status = "EXPIRED"
                    detail = "lease expired at the write-point clock"
                else:
                    last_activity = max(
                        float(row["issued_at"]),
                        float(row["last_renew_at"] or row["issued_at"]),
                    )
                    if (
                        now - from_epoch(last_activity)
                    ).total_seconds() >= self.contact_pending_after_seconds:
                        status = "CONTACT_PENDING"
                        detail = "lease valid; contact pending verification"
                    else:
                        status = "ACTIVE"
                        detail = "lease active"
                    active_ok = True
            if active_ok:
                conn.execute(
                    "UPDATE leases SET last_heartbeat_at = ? WHERE lease_id = ?",
                    (epoch(now), row["lease_id"]),
                )
                # Heartbeat never extends expiry; only observation is stored.
            conn.execute(
                "INSERT INTO heartbeats ("
                "lease_id, task_id, stage, round, session_id, host, "
                "observed_at, received_at, status, observation_only"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    row["lease_id"] if row is not None else lease_id,
                    row["task_id"] if row is not None else task_id,
                    row["stage"] if row is not None else stage,
                    row["round"] if row is not None else round,
                    binding.session_id,
                    binding.host,
                    observed_at,
                    iso(now),
                    status,
                ),
            )
            self.registry.append_event(
                conn,
                "heartbeat.observed",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "lease_id": row["lease_id"] if row is not None else lease_id,
                    "status": status,
                    "observation_only": True,
                    "renewed": False,
                },
            )
            self.registry.refresh_marker(conn, now)
            return HeartbeatReceipt(
                project_id=self.project_id,
                lease_id=row["lease_id"] if row is not None else lease_id,
                task_id=row["task_id"] if row is not None else task_id,
                stage=row["stage"] if row is not None else stage,
                round=int(row["round"]) if row is not None else round,
                status=status,
                observation_only=True,
                renewed=False,
                recorded_at=now,
                observed_at=observed_at,
                detail=detail,
            )

    # ------------------------------------------------------------------
    # External in-flight actions
    # ------------------------------------------------------------------

    @staticmethod
    def _action_from_row(row: Any) -> ExternalActionRecord:
        return ExternalActionRecord(
            action_id=row["action_id"],
            op_id=row["op_id"],
            project_id=row["project_id"],
            lease_id=row["lease_id"],
            task_id=row["task_id"],
            stage=row["stage"],
            round=int(row["round"]),
            owner=row["owner"],
            session_id=row["session_id"],
            target=row["target"],
            state=row["state"],
            recorded_at=from_iso(row["recorded_at"]),
            confirmed_at=(from_iso(row["confirmed_at"]) if row["confirmed_at"] else None),
            evidence=row["evidence"],
        )

    def record_external_action(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        action_id: str,
        *,
        target: str | None = None,
    ) -> ExternalActionRecord:
        self._check_binding(binding)
        lease_obj = self._decode_lease(lease)
        if not isinstance(action_id, str) or not action_id.strip():
            raise AuthorityDenied(
                "external action id is required",
                code=Code.INPUT_GAP,
                obj="action_id",
                rule="external in-flight effects are tracked by operation id",
                alternative="supply a stable action_id",
                evidence="action_id_empty",
            )
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            self._load_active_lease(conn, binding, lease_obj, now)
            existing = conn.execute(
                "SELECT * FROM external_actions WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["lease_id"] != lease_obj.lease_id
                    or existing["project_id"] != self.project_id
                    or existing["owner"] != binding.actor_id
                ):
                    raise AuthorityDenied(
                        "external action was already recorded under another lease",
                        code=Code.ACTION_ALREADY_RECORDED,
                        obj=f"action_id={action_id}",
                        rule=("unconfirmed actions cannot be redone by another person or lease"),
                        alternative=(
                            "confirm the original operation id or reclaim the "
                            "old lease after isolating it"
                        ),
                        evidence=(
                            f"existing_lease={existing['lease_id']} "
                            f"existing_state={existing['state']}"
                        ),
                    )
                return self._action_from_row(existing)
            op_id = f"OP-{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT INTO external_actions ("
                "action_id, op_id, project_id, lease_id, task_id, stage, round, "
                "owner, session_id, target, state, recorded_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    action_id,
                    op_id,
                    self.project_id,
                    lease_obj.lease_id,
                    lease_obj.task_id,
                    lease_obj.stage,
                    lease_obj.round,
                    lease_obj.owner,
                    lease_obj.session_id,
                    target,
                    iso(now),
                ),
            )
            self.registry.append_event(
                conn,
                "external_action.recorded",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "action_id": action_id,
                    "op_id": op_id,
                    "lease_id": lease_obj.lease_id,
                    "task_id": lease_obj.task_id,
                    "target": target,
                    "state": "pending",
                },
            )
            self.registry.refresh_marker(conn, now)
            row = conn.execute(
                "SELECT * FROM external_actions WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            return self._action_from_row(row)

    def confirm_external_action(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        action_id: str,
        *,
        evidence: str,
    ) -> ExternalActionRecord:
        self._check_binding(binding)
        lease_obj = self._decode_lease(lease)
        if not isinstance(evidence, str) or not evidence.strip():
            raise AuthorityDenied(
                "confirmation evidence is required",
                code=Code.VERIFICATION_MISSING,
                obj=f"action_id={action_id}",
                rule="confirming an external action needs verification evidence",
                alternative="record the observed receipt or verification digest",
                evidence="evidence_empty",
            )
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            self._load_active_lease(conn, binding, lease_obj, now)
            row = conn.execute(
                "SELECT * FROM external_actions WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if row is None:
                raise AuthorityDenied(
                    "external action is not registered",
                    code=Code.ACTION_NOT_FOUND,
                    obj=f"action_id={action_id}",
                    rule="confirmation applies only to a recorded operation id",
                    alternative="record the action under the active lease first",
                    evidence="action_not_found",
                )
            if (
                row["lease_id"] != lease_obj.lease_id
                or row["round"] != lease_obj.round
                or row["owner"] != binding.actor_id
                or row["session_id"] != binding.session_id
            ):
                raise AuthorityDenied(
                    "external action belongs to another executor",
                    code=Code.ACTION_OWNER_MISMATCH,
                    obj=f"action_id={action_id}",
                    rule=("unconfirmed actions cannot be taken over by another person"),
                    alternative=(
                        "the original executor confirms or the lease is reclaimed after isolation"
                    ),
                    evidence=(
                        f"action_lease={row['lease_id']} "
                        f"action_owner={row['owner']} "
                        f"action_session={row['session_id']}"
                    ),
                )
            if row["state"] == "confirmed":
                return self._action_from_row(row)
            conn.execute(
                "UPDATE external_actions SET state = 'confirmed', "
                "confirmed_at = ?, evidence = ? WHERE action_id = ?",
                (iso(now), evidence, action_id),
            )
            self.registry.append_event(
                conn,
                "external_action.confirmed",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "action_id": action_id,
                    "lease_id": lease_obj.lease_id,
                    "evidence": evidence,
                },
            )
            self.registry.refresh_marker(conn, now)
            updated = conn.execute(
                "SELECT * FROM external_actions WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            return self._action_from_row(updated)

    # ------------------------------------------------------------------
    # Expired lease reclaim
    # ------------------------------------------------------------------

    def lease_state(self, task_id: str) -> dict[str, Any]:
        """Observe the newest registration, including expired rights. Never expose a credential."""
        with self.registry.transaction(immediate=False) as conn:
            rows = conn.execute(
                "SELECT * FROM leases WHERE task_id = ? "
                "ORDER BY (status = 'active') DESC, fence DESC, issued_at DESC LIMIT 2",
                (task_id,),
            ).fetchall()
            if not rows:
                return {"task": task_id, "status": "none"}
            if len(rows) > 1 and rows[1]["status"] == "active":
                raise AuthorityUncertain(
                    "multiple_registrations", "multiple current registrations",
                    obj=task_id, rule="single_current_lease", alternative="verify registry",
                    evidence="multiple active leases",
                )
            row = rows[0]
            status = row["status"]
            if status == "active" and float(row["expires_at"]) <= epoch(self._now()):
                status = "expired"
            if status == "yielded":
                status = "released"
            pending = conn.execute(
                "SELECT count(*) FROM external_actions WHERE lease_id=? AND state!='confirmed'",
                (row["lease_id"],),
            ).fetchone()[0]
            return dict(self._lease_from_row(row).credential_fields(), status=status,
                        pendingExternalActions=pending)

    def reclaim_expired(
        self,
        binding: TrustedBinding,
        task_id: str,
        stage: str,
        round: int,
        *,
        old_execution_isolated: bool,
        side_effects: Sequence[SideEffectCheck] = (),
        verification_digest: str = "",
        request_id: str | None = None,
        expected_lease_id: str | None = None,
    ) -> ReclaimReceipt:
        self._check_home_operator(binding)
        if not isinstance(verification_digest, str) or not verification_digest.strip():
            raise AuthorityDenied(
                "reclaim needs a side-effect verification digest",
                code=Code.VERIFICATION_MISSING,
                obj=f"task={task_id}",
                rule="reclaim requires verified isolation and side-effect checks",
                alternative="record isolation and side-effect verification evidence",
                evidence="verification_digest_empty",
            )
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            state = meta.get("state", "uninitialized")
            if state == "uninitialized":
                raise AuthorityDenied(
                    "home is not activated",
                    code=Code.HOME_NOT_ACTIVE,
                    obj=f"machine={self.machine_id}",
                    rule="no lease can be reclaimed before activation",
                    alternative="verify the project state and obtain authority",
                    evidence="state=uninitialized",
                )
            if state == "sealed":
                raise AuthorityDenied(
                    "home is sealed; reclaim is not allowed during handoff",
                    code=Code.HOME_SEALED,
                    obj=f"machine={self.machine_id}",
                    rule="sealed homes stop all writes",
                    alternative="complete MoveHome with the bound target",
                    evidence="state=sealed",
                )
            if state == "retired":
                raise AuthorityDenied(
                    "home is retired; reclaim is not allowed",
                    code=Code.HOME_RETIRED,
                    obj=f"machine={self.machine_id}",
                    rule="retired homes never resume",
                    alternative="use the activated target home",
                    evidence="state=retired",
                )
            row = conn.execute(
                "SELECT * FROM leases WHERE task_id = ? AND stage = ? "
                "AND round = ? AND status = 'active'",
                (task_id, stage, round),
            ).fetchone()
            if row is not None and expected_lease_id is not None and row["lease_id"] != expected_lease_id:
                raise AuthorityConflict(
                    "lease changed before reclaim", code=Code.CONFLICT, obj=task_id,
                    rule="expected_lease", alternative="read lease state again", evidence=expected_lease_id,
                )
            if row is None:
                raise AuthorityDenied(
                    "no active lease exists for reclaim",
                    code=Code.NO_EXPIRED_LEASE,
                    obj=f"task={task_id} stage={stage} round={round}",
                    rule="reclaim applies to an expired active lease",
                    alternative="verify the task/stage/round or acquire normally",
                    evidence="active_lease_not_found",
                )
            issued = from_epoch(float(row["issued_at"]))
            expires = from_epoch(float(row["expires_at"]))
            if now < issued:
                raise AuthorityDenied(
                    "write-point clock is before lease issuance",
                    code=Code.CLOCK_ANOMALY,
                    obj=f"lease={row['lease_id']}",
                    rule="the write point does not trust an anomalous clock",
                    alternative="repair the host clock and re-verify",
                    evidence=f"issued_at={iso(issued)} now={iso(now)}",
                )
            if now < expires:
                raise AuthorityDenied(
                    "lease has not expired at the write-point clock",
                    code=Code.LEASE_STILL_VALID,
                    obj=f"lease={row['lease_id']}",
                    rule="a still-valid lease is renewed, yielded or left alone",
                    alternative="renew or yield the active lease",
                    evidence=f"expires_at={iso(expires)} now={iso(now)}",
                )
            if not old_execution_isolated:
                raise AuthorityUncertain(
                    "old_execution_not_isolated",
                    "old execution is not proven isolated; reclaim stops writing",
                    obj=f"lease={row['lease_id']}",
                    rule=(
                        "expired lease must be isolated and its side effects "
                        "verified before re-acquiring"
                    ),
                    alternative=(
                        "stop and isolate the old session/host, then reclaim "
                        "with isolation evidence"
                    ),
                    evidence=f"lease={row['lease_id']}",
                )
            recorded = conn.execute(
                "SELECT * FROM external_actions WHERE lease_id = ? "
                "AND state != 'confirmed' ORDER BY action_id",
                (row["lease_id"],),
            ).fetchall()
            checks = {check.action_id: check.state for check in side_effects}
            unconfirmed: list[str] = []
            for rec in recorded:
                state_value = checks.get(rec["action_id"], rec["state"])
                if state_value not in ("confirmed", "none"):
                    unconfirmed.append(rec["action_id"])
            for check in side_effects:
                if check.state not in ("confirmed", "none"):
                    unconfirmed.append(check.action_id)
            if unconfirmed:
                raise AuthorityUncertain(
                    "unconfirmed_side_effects",
                    "side effects of the expired execution are not confirmed",
                    obj=f"lease={row['lease_id']}",
                    rule=(
                        "old external effects must be verified before the "
                        "expired right is reclaimed"
                    ),
                    alternative=(
                        "verify each issued operation id and resubmit confirmed side-effect checks"
                    ),
                    evidence=f"unconfirmed={unconfirmed}",
                    details={"unconfirmed": unconfirmed},
                )
            fence_before = int(meta.get("fence", "0"))
            fence_after = fence_before + 1
            conn.execute(
                "UPDATE leases SET status = 'reclaimed', reclaimed_at = ?, "
                "revoke_reason = ? WHERE lease_id = ?",
                (epoch(now), "expired_lease_reclaimed", row["lease_id"]),
            )
            self.registry.set_meta(conn, "fence", str(fence_after))
            conn.execute(
                "INSERT INTO revocations ("
                "generation, fence_before, fence_after, reason, evidence, at, "
                "actor, session_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(meta.get("home_generation", "0")),
                    fence_before,
                    fence_after,
                    "expired_lease_reclaimed",
                    verification_digest,
                    iso(now),
                    binding.actor_id,
                    binding.session_id,
                ),
            )
            self.registry.append_event(
                conn,
                "lease.reclaimed",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "lease_id": row["lease_id"],
                    "task_id": task_id,
                    "stage": stage,
                    "round": round,
                    "fence_before": fence_before,
                    "fence_after": fence_after,
                    "verification_digest": verification_digest,
                    "isolated": True,
                },
            )
            self.registry.refresh_marker(conn, now)
            return ReclaimReceipt(
                project_id=self.project_id,
                task_id=task_id,
                stage=stage,
                round=round,
                lease_id=row["lease_id"],
                generation=int(meta.get("home_generation", "0")),
                fence_before=fence_before,
                fence_after=fence_after,
                verification_digest=verification_digest,
                reclaimed_at=now,
            )
