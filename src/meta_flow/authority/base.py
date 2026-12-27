"""Shared constructor, identity, clock and credential checks for Authority."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .catalog import MemoryTaskCatalog
from .clock import Clock, SystemClock, ensure_utc, epoch, from_epoch, from_iso, iso
from .errors import (
    AuthorityConflict,
    AuthorityDenied,
    AuthorityExpired,
    Code,
)
from .models import (
    InFlightAction,
    Lease,
    ManagedWriteRequest,
    TaskCatalog,
    TaskState,
    TrustedBinding,
    digest_mapping,
)
from .registry import ProtectedRegistry
from .scope import compute_scope_digest, normalize_paths

_IDENTITY_CLAIMS = {
    "role": "role",
    "session": "session_id",
    "session_id": "session_id",
    "owner": "actor_id",
    "actor_id": "actor_id",
    "host": "host",
    "project": "project_id",
    "project_id": "project_id",
    "machine": "machine_id",
    "machine_id": "machine_id",
}


class AuthorityBase:
    """Shared state and fail-closed helpers for all Authority operations."""

    def __init__(
        self,
        project_id: str,
        project_dir: str | Path,
        protected_dir: str | Path,
        machine_id: str,
        *,
        catalog: TaskCatalog | None = None,
        clock: Clock | None = None,
        execution_roles: Sequence[str] = ("worker",),
        default_ttl_seconds: float = 300.0,
        contact_pending_after_seconds: float = 120.0,
        max_clock_jump_seconds: float | None = None,
        fault_hook: Callable[[str], None] | None = None,
        busy_timeout_ms: int = 5000,
        max_retries: int = 3,
    ) -> None:
        self.project_id = project_id
        self.machine_id = machine_id
        self.project_dir = Path(project_dir).expanduser().resolve()
        self.protected_dir = Path(protected_dir).expanduser().resolve()
        self.catalog: TaskCatalog = catalog or MemoryTaskCatalog()
        self.clock: Clock = clock or SystemClock()
        self.execution_roles = tuple(execution_roles)
        self.default_ttl_seconds = float(default_ttl_seconds)
        self.contact_pending_after_seconds = float(contact_pending_after_seconds)
        self.max_clock_jump_seconds = max_clock_jump_seconds
        self.fault_hook = fault_hook
        self.registry = ProtectedRegistry(
            project_id,
            self.protected_dir,
            machine_id,
            project_dir=self.project_dir,
            busy_timeout_ms=busy_timeout_ms,
            max_retries=max_retries,
        )

    # ------------------------------------------------------------------
    # Paths and helpers
    # ------------------------------------------------------------------

    @property
    def paths(self) -> dict[str, str]:
        return {
            "protected_dir": str(self.protected_dir),
            "db_path": str(self.registry.db_path),
            "key_path": str(self.registry.key_path),
            "marker_path": str(self.registry.marker_path),
            "lock_path": str(self.registry.lock_path),
        }

    @contextmanager
    def hold_writer_lock(self) -> Any:
        with self.registry.writer_lock() as fd:
            yield fd

    def _now(self) -> datetime:
        return ensure_utc(self.clock.now())

    def _check_binding(
        self, binding: TrustedBinding, *, require_role: bool = True
    ) -> TrustedBinding:
        if not isinstance(binding, TrustedBinding):
            raise AuthorityDenied(
                "trusted identity binding is missing",
                code=Code.ANCHOR_INVALID,
                obj="binding",
                rule="commands require a trusted SessionStart binding",
                alternative="resolve the session anchor and retry",
                evidence=f"type={type(binding).__name__}",
            )
        if not binding.anchor_valid or binding.source != "session-start":
            raise AuthorityDenied(
                "identity anchor is not a valid SessionStart anchor",
                code=Code.ANCHOR_INVALID,
                obj=f"session={binding.session_id or '-'}",
                rule="authority commands require a valid SessionStart anchor",
                alternative="start a new session and resolve the anchor again",
                evidence=(f"source={binding.source} anchor_valid={binding.anchor_valid}"),
            )
        if binding.project_id != self.project_id:
            raise AuthorityDenied(
                "trusted binding belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={binding.project_id}",
                rule="authority is project-scoped; cross-project use is refused",
                alternative="use a session bound to the current project",
                evidence=f"current_project={self.project_id}",
            )
        if binding.machine_id != self.machine_id:
            raise AuthorityDenied(
                "trusted binding belongs to another machine",
                code=Code.MACHINE_MISMATCH,
                obj=f"machine={binding.machine_id}",
                rule="the write point binding is not copied with the project",
                alternative="resolve the local machine binding",
                evidence=f"current_machine={self.machine_id}",
            )
        if not binding.session_id or not binding.actor_id or not binding.host:
            raise AuthorityDenied(
                "trusted binding is incomplete",
                code=Code.ANCHOR_INVALID,
                obj=f"session={binding.session_id or '-'}",
                rule="session, actor and host must be present in the anchor",
                alternative="resolve the SessionStart anchor again",
                evidence="binding_fields_missing",
            )
        if require_role and binding.role not in self.execution_roles:
            raise AuthorityDenied(
                "role is not authorized for execution rights",
                code=Code.ROLE_MISMATCH,
                obj=f"role={binding.role}",
                rule=(f"execution rights require a trusted role in {list(self.execution_roles)}"),
                alternative="use an authorized worker session on this host",
                evidence=f"session={binding.session_id}",
            )
        return binding

    def _check_claims(self, binding: TrustedBinding, claims: Mapping[str, Any] | None) -> None:
        if not claims:
            return
        for raw_key, value in claims.items():
            if value is None:
                continue
            attr = _IDENTITY_CLAIMS.get(str(raw_key))
            if attr is None:
                continue
            trusted = getattr(binding, attr)
            if str(value) != str(trusted):
                raise AuthorityDenied(
                    "client self-reported identity conflicts with trusted anchor",
                    code=Code.SELF_REPORTED_IDENTITY,
                    obj=f"field={raw_key}",
                    rule=(
                        "role, session, owner, host, machine and project come "
                        "from the trusted binding, never client self-report"
                    ),
                    alternative=(
                        "drop self-reported identity fields and use the trusted session anchor"
                    ),
                    evidence=f"claimed={value} trusted={trusted}",
                    details={"field": str(raw_key), "claimed": value},
                )

    @staticmethod
    def _claims_from_request(request: ManagedWriteRequest) -> dict[str, Any]:
        values = {
            "role": request.claimed_role,
            "session_id": request.claimed_session,
            "owner": request.claimed_owner,
            "host": request.claimed_host,
            "machine_id": request.claimed_machine,
            "project_id": request.claimed_project,
        }
        return {key: value for key, value in values.items() if value is not None}

    def _precheck_home_active(self) -> None:
        """Fail-closed home state precheck before task/scope validation."""
        with self.registry.transaction(immediate=False) as conn:
            self.registry.require_fresh(conn)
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

    def _check_issuance_clock(self, meta: Mapping[str, str], now: datetime) -> None:
        last_raw = meta.get("last_clock_at", "")
        if not last_raw:
            return
        last = from_iso(last_raw)
        if now < last:
            raise AuthorityDenied(
                "write-point clock moved backwards",
                code=Code.CLOCK_ANOMALY,
                obj=f"now={iso(now)}",
                rule=("the write point stops issuing authority when its own clock is anomalous"),
                alternative="repair the host clock and re-verify before issuing",
                evidence=f"last_issued_at={iso(last)}",
                details={
                    "now": iso(now),
                    "last": iso(last),
                    "direction": "backwards",
                },
            )
        if self.max_clock_jump_seconds is not None:
            delta = (now - last).total_seconds()
            if delta > self.max_clock_jump_seconds:
                raise AuthorityDenied(
                    "write-point clock jumped beyond the allowed bound",
                    code=Code.CLOCK_ANOMALY,
                    obj=f"delta_seconds={delta:.3f}",
                    rule=(
                        "the write point stops issuing authority when its own clock is anomalous"
                    ),
                    alternative="repair the host clock and re-verify before issuing",
                    evidence=(
                        f"max_clock_jump_seconds={self.max_clock_jump_seconds} last={iso(last)}"
                    ),
                    details={"delta": delta, "max": self.max_clock_jump_seconds},
                )

    # ------------------------------------------------------------------
    # Credential helpers
    # ------------------------------------------------------------------

    def _sign_lease(self, lease: Lease) -> Lease:
        signature = self.registry.sign(lease.signing_payload())
        return lease.with_signature(signature)

    def _decode_lease(self, lease: Lease | Mapping[str, Any]) -> Lease:
        if isinstance(lease, Lease):
            obj = lease
        elif isinstance(lease, Mapping):
            try:
                obj = Lease.from_dict(lease)
            except (KeyError, TypeError, ValueError) as exc:
                raise AuthorityDenied(
                    "execution credential is malformed",
                    code=Code.CREDENTIAL_INVALID,
                    obj="lease",
                    rule="credentials must carry the complete bound tuple",
                    alternative="use the credential returned by Acquire or Renew",
                    evidence=f"error={exc}",
                ) from exc
        else:
            raise AuthorityDenied(
                "execution credential is missing",
                code=Code.CREDENTIAL_INVALID,
                obj="lease",
                rule="managed commands require an execution credential",
                alternative="acquire a lease in the current session",
                evidence=f"type={type(lease).__name__}",
            )
        if not self.registry.verify_signature(obj.signing_payload(), obj.signature):
            raise AuthorityDenied(
                "execution credential signature does not match the write point",
                code=Code.CREDENTIAL_INVALID,
                obj=f"lease={obj.lease_id}",
                rule=("credentials must be signed by the current protected write point"),
                alternative="acquire or renew a fresh credential in this session",
                evidence="signature_mismatch",
                details={"lease_id": obj.lease_id},
            )
        return obj

    @staticmethod
    def _lease_from_row(row: Any) -> Lease:
        return Lease.from_dict(json.loads(row["credential_json"]))

    def _task_for(self, task_id: str) -> TaskState:
        task = self.catalog.get(task_id)
        if task is None:
            raise AuthorityDenied(
                "task is not known to the task catalog",
                code=Code.TASK_NOT_FOUND,
                obj=f"task={task_id}",
                rule="authority only issues rights for known tasks",
                alternative="verify the task id or dispatch the task first",
                evidence=f"task={task_id}",
            )
        return task

    def _scope_of(self, task: TaskState) -> tuple[tuple[str, ...], str]:
        paths = normalize_paths(task.scope_paths)
        if not paths:
            raise AuthorityDenied(
                "task scope has no writable paths",
                code=Code.SCOPE_EMPTY,
                obj=f"task={task.task_id}",
                rule="execution right requires a declared non-empty write scope",
                alternative="declare task scope paths before acquisition",
                evidence=f"task={task.task_id}",
            )
        if task.access_context:
            return paths, digest_mapping({"paths": list(paths), "access": list(task.access_context)})
        return paths, compute_scope_digest(paths)

    @staticmethod
    def _check_executor(task: TaskState, binding: TrustedBinding) -> None:
        if task.executor_role != binding.role:
            raise AuthorityDenied(
                "stage executor does not match the trusted session role",
                code=Code.ROLE_MISMATCH, obj=f"task={task.task_id}",
                rule="execution rights require the assigned stage role",
                alternative="use the session assigned to this stage",
                evidence=f"stage={task.stage} role={binding.role}",
            )

    def _check_task_ready(
        self,
        task: TaskState,
        binding: TrustedBinding,
        stage: str,
        round_number: int,
        expected_rev: int,
    ) -> None:
        if task.project_id != self.project_id:
            raise AuthorityDenied(
                "task belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"task={task.task_id}",
                rule="task and authority must belong to the same project",
                alternative="use the task of the current project",
                evidence=f"task_project={task.project_id}",
            )
        if not task.open:
            raise AuthorityDenied(
                "task is not open",
                code=Code.TASK_NOT_OPEN,
                obj=f"task={task.task_id}",
                rule="closed tasks refuse new execution rights",
                alternative="resume open work through the current responsibility",
                evidence=f"task={task.task_id} open={task.open}",
            )
        self._check_executor(task, binding)
        if not task.dispatchable:
            raise AuthorityDenied(
                "task is not dispatchable",
                code=Code.TASK_NOT_DISPATCHABLE,
                obj=f"task={task.task_id}",
                rule="rights are issued only for dispatchable tasks",
                alternative="resolve blocking preconditions before acquisition",
                evidence=f"task={task.task_id} dispatchable={task.dispatchable}",
            )
        if task.stage != stage:
            raise AuthorityDenied(
                "task stage does not match the request",
                code=Code.STAGE_MISMATCH,
                obj=f"task={task.task_id}",
                rule="rights bind the current stage",
                alternative=f"request stage={task.stage}",
                evidence=f"requested={stage} current={task.stage}",
            )
        if task.round != round_number:
            raise AuthorityDenied(
                "task round does not match the request",
                code=Code.ROUND_MISMATCH,
                obj=f"task={task.task_id}",
                rule="rights bind the current round",
                alternative=f"request round={task.round}",
                evidence=f"requested={round_number} current={task.round}",
            )
        if task.revision != expected_rev:
            raise AuthorityConflict(
                "expected revision is stale",
                code=Code.STALE_REV,
                obj=f"task={task.task_id}",
                rule="acquire must present the current task revision",
                alternative="re-read the task and retry with expectedRev",
                evidence=(f"expected_rev={expected_rev} current_rev={task.revision}"),
                details={"expected_rev": expected_rev, "current_rev": task.revision},
            )
        if task.owner is not None and task.owner != binding.actor_id:
            raise AuthorityDenied(
                "task owner does not match the trusted actor",
                code=Code.OWNER_MISMATCH,
                obj=f"task={task.task_id}",
                rule="execution right belongs to the current responsible owner",
                alternative="use the owner session or reassign responsibility",
                evidence=f"owner={task.owner} actor={binding.actor_id}",
            )
        unmet = [dep.ref for dep in task.dependencies if not dep.satisfied]
        if unmet:
            raise AuthorityDenied(
                "task dependencies are not satisfied",
                code=Code.DEPENDENCY_UNMET,
                obj=f"task={task.task_id}",
                rule="required dependencies must be satisfied before acquisition",
                alternative="complete or re-verify the listed dependencies first",
                evidence=f"unmet={unmet}",
                details={"unmet_dependencies": unmet},
            )
        missing_reads = [r.ref for r in task.required_reads if not r.satisfied]
        if missing_reads:
            raise AuthorityDenied(
                "necessary read-only inputs are missing",
                code=Code.READ_SCOPE_INCOMPLETE,
                obj=f"task={task.task_id}",
                rule=("required read-only inputs must be satisfied before acquisition (INPUT_GAP)"),
                alternative=(
                    "obtain the missing inputs or request a task packet supplement before acquiring"
                ),
                evidence=f"missing_reads={missing_reads}",
                details={"missing_reads": missing_reads},
            )

    def _load_active_lease(
        self,
        conn: sqlite3.Connection,
        binding: TrustedBinding,
        lease: Lease,
        now: datetime,
        *,
        ignore_expiry_binding: bool = False,
    ) -> tuple[Any, dict[str, str], TaskState]:
        meta = self.registry.meta(conn)
        state = meta.get("state", "uninitialized")
        if state == "uninitialized":
            raise AuthorityDenied(
                "home is not activated; project is read-only",
                code=Code.HOME_NOT_ACTIVE,
                obj=f"machine={self.machine_id}",
                rule="no execution right exists before home activation",
                alternative=(
                    "activate through a registered MoveHome handoff or a verified recovery"
                ),
                evidence="state=uninitialized",
            )
        if state == "sealed":
            raise AuthorityDenied(
                "home is sealed for handoff; writes are stopped",
                code=Code.HOME_SEALED,
                obj=f"machine={self.machine_id}",
                rule="sealed homes block new actions until handoff completes",
                alternative="complete MoveHome with the bound target/challenge",
                evidence="state=sealed",
            )
        if state == "retired":
            raise AuthorityDenied(
                "home is retired; writes are stopped",
                code=Code.HOME_RETIRED,
                obj=f"machine={self.machine_id}",
                rule="retired homes never resume; there is no timeout rollback",
                alternative="obtain authority on the activated target home",
                evidence="state=retired",
            )
        if lease.project_id != self.project_id:
            raise AuthorityDenied(
                "credential targets another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={lease.project_id}",
                rule="credentials are project-scoped",
                alternative="use a credential of the current project",
                evidence=f"current_project={self.project_id}",
            )
        current_generation = int(meta.get("home_generation", "0"))
        if lease.home_generation != current_generation:
            raise AuthorityDenied(
                "credential belongs to an old home generation",
                code=Code.OLD_GENERATION,
                obj=(f"lease={lease.lease_id} generation={lease.home_generation}"),
                rule="only credentials of the current home generation are valid",
                alternative="acquire a fresh credential on the current home",
                evidence=f"current_generation={current_generation}",
            )
        row = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease.lease_id,)).fetchone()
        if row is None:
            raise AuthorityDenied(
                "lease is not registered at this write point",
                code=Code.CREDENTIAL_UNKNOWN,
                obj=f"lease={lease.lease_id}",
                rule="authority must exist in the protected registration",
                alternative="acquire a fresh lease in this session",
                evidence="lease_not_found",
            )
        if row["status"] != "active":
            if row["status"] == "released":
                code = Code.LEASE_RELEASED
            elif row["status"] in ("reclaimed", "revoked"):
                code = Code.LEASE_REVOKED
            else:
                code = Code.LEASE_RELEASED
            raise AuthorityDenied(
                f"lease is no longer active (status={row['status']})",
                code=code,
                obj=f"lease={lease.lease_id}",
                rule="released, yielded, reclaimed or revoked rights are void",
                alternative=("acquire a fresh lease after the previous right was released"),
                evidence=(f"status={row['status']} reason={row['revoke_reason'] or '-'}"),
            )
        if lease.session_id != binding.session_id or row["session_id"] != binding.session_id:
            raise AuthorityDenied(
                "credential belongs to another session",
                code=Code.OLD_SESSION,
                obj=f"lease={lease.lease_id}",
                rule="reconnected or old sessions cannot use another session's right",
                alternative="acquire a new lease in the current session",
                evidence=(
                    f"credential_session={lease.session_id} "
                    f"registered_session={row['session_id']} "
                    f"binding_session={binding.session_id}"
                ),
            )
        if lease.owner != binding.actor_id or row["owner"] != binding.actor_id:
            raise AuthorityDenied(
                "credential owner does not match the trusted actor",
                code=Code.OWNER_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the owner",
                alternative="use the owner session",
                evidence=f"credential_owner={lease.owner}",
            )
        if lease.host != binding.host or row["host"] != binding.host:
            raise AuthorityDenied(
                "credential host does not match the trusted host",
                code=Code.HOST_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the host",
                alternative="use the bound host session",
                evidence=f"credential_host={lease.host}",
            )
        if lease.role != binding.role or row["role"] != binding.role:
            raise AuthorityDenied(
                "credential role does not match the trusted role",
                code=Code.ROLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credentials are bound to the trusted role",
                alternative="use an authorized worker session",
                evidence=f"credential_role={lease.role}",
            )
        if lease.task_id != row["task_id"]:
            raise AuthorityDenied(
                "credential task does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="task_mismatch",
            )
        if lease.stage != row["stage"]:
            raise AuthorityDenied(
                "credential stage does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="stage_mismatch",
            )
        if lease.round != row["round"]:
            raise AuthorityDenied(
                "credential round does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="round_mismatch",
            )
        if lease.fence != row["fence"]:
            raise AuthorityDenied(
                "credential fence does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="fence_mismatch",
            )
        if lease.scope_digest != row["scope_digest"]:
            raise AuthorityDenied(
                "credential scope digest does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="scope_digest_mismatch",
            )
        if lease.revision != row["revision"]:
            raise AuthorityDenied(
                "credential revision does not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="revision_mismatch",
            )
        if not ignore_expiry_binding and epoch(lease.expires_at) != float(row["expires_at"]):
            raise AuthorityDenied(
                "credential expiry differs from the registered lease",
                code=Code.STALE_CREDENTIAL,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the current registered lease",
                alternative="use the credential returned by the last renew",
                evidence="expires_at_mismatch",
            )
        if epoch(lease.issued_at) != float(row["issued_at"]):
            raise AuthorityDenied(
                "credential issue time differs from the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="issued_at_mismatch",
            )
        if tuple(lease.paths) != tuple(json.loads(row["paths"])):
            raise AuthorityDenied(
                "credential paths do not match the registered lease",
                code=Code.TUPLE_MISMATCH,
                obj=f"lease={lease.lease_id}",
                rule="credential tuple must match the registered lease",
                alternative="use the exact credential returned by Acquire",
                evidence="paths_mismatch",
            )
        self._check_issuance_clock(meta, now)
        issued_dt = from_epoch(float(row["issued_at"]))
        if now < issued_dt:
            raise AuthorityDenied(
                "write-point clock is before credential issuance",
                code=Code.CLOCK_ANOMALY,
                obj=f"lease={lease.lease_id}",
                rule="the write point does not trust an anomalous clock",
                alternative="repair the host clock and re-verify authority",
                evidence=(f"issued_at={iso(issued_dt)} now={iso(now)}"),
            )
        expires_dt = from_epoch(float(row["expires_at"]))
        if now >= expires_dt:
            raise AuthorityExpired(
                "lease expired according to the write-point clock",
                obj=f"lease={lease.lease_id}",
                rule=(
                    "expired leases reject old writes; isolate the old "
                    "execution and verify side effects before re-acquiring"
                ),
                alternative=(
                    "stop old execution, isolate it, verify side effects and "
                    "reclaim the expired lease"
                ),
                evidence=f"expires_at={iso(expires_dt)} now={iso(now)}",
                details={
                    "lease_id": lease.lease_id,
                    "task_id": row["task_id"],
                },
            )
        task = self.catalog.get(row["task_id"])
        if task is None:
            raise AuthorityDenied(
                "task is not known to the task catalog",
                code=Code.TASK_NOT_FOUND,
                obj=f"task={row['task_id']}",
                rule="authority only applies to known tasks",
                alternative="verify the task id",
                evidence=f"task={row['task_id']}",
            )
        if task.project_id != self.project_id:
            raise AuthorityDenied(
                "task belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"task={task.task_id}",
                rule="task and authority must belong to the same project",
                alternative="use the task of the current project",
                evidence=f"task_project={task.project_id}",
            )
        if not task.open:
            raise AuthorityDenied(
                "task is closed; execution rights cannot act",
                code=Code.TASK_NOT_OPEN,
                obj=f"task={task.task_id}",
                rule="closed tasks refuse new business commands",
                alternative="resume open work through current responsibility",
                evidence=f"task={task.task_id} open=False",
            )
        self._check_executor(task, binding)
        if task.stage != row["stage"]:
            raise AuthorityDenied(
                "credential stage is no longer current",
                code=Code.OLD_STAGE,
                obj=f"task={task.task_id} stage={row['stage']}",
                rule="old stage rights are rejected",
                alternative="acquire a lease for the current stage",
                evidence=f"current_stage={task.stage}",
            )
        if task.round != row["round"]:
            raise AuthorityDenied(
                "credential round is no longer current",
                code=Code.OLD_ROUND,
                obj=f"task={task.task_id} round={row['round']}",
                rule="old round rights are rejected",
                alternative="acquire a lease for the current round",
                evidence=f"current_round={task.round}",
            )
        if task.revision != row["revision"]:
            raise AuthorityConflict(
                "task revision changed; credential is stale",
                code=Code.STALE_REV,
                obj=f"task={task.task_id}",
                rule="credentials bind the task revision",
                alternative="re-read the task and acquire a fresh lease",
                evidence=(f"lease_rev={row['revision']} task_rev={task.revision}"),
            )
        if task.owner is not None and task.owner != binding.actor_id:
            raise AuthorityDenied(
                "task owner does not match the trusted actor",
                code=Code.OWNER_MISMATCH,
                obj=f"task={task.task_id}",
                rule="execution right belongs to the current responsible owner",
                alternative="use the owner session",
                evidence=f"owner={task.owner}",
            )
        return row, meta, task

    @staticmethod
    def _check_drained_actions(actions: Sequence[InFlightAction], *, obj_prefix: str) -> None:
        undrained = [action for action in actions if getattr(action, "state", None) != "confirmed"]
        if undrained:
            ids = [getattr(a, "action_id", str(a)) for a in undrained]
            raise AuthorityDenied(
                "issued actions are not drained and confirmed",
                code=Code.NOT_DRAINED,
                obj=obj_prefix,
                rule=(
                    "no new right or handoff is issued until issued actions are checked and drained"
                ),
                alternative=(
                    "confirm each issued action (or record that none are pending) and retry"
                ),
                evidence=f"undrained={ids}",
                details={"undrained_actions": ids},
            )

    def _request_digest(
        self,
        binding: TrustedBinding,
        task_id: str,
        stage: str,
        round_number: int,
        revision: int,
        scope_digest: str,
        paths: Sequence[str],
        ttl: float,
    ) -> str:
        return digest_mapping(
            {
                "project": self.project_id,
                "task": task_id,
                "stage": stage,
                "round": round_number,
                "revision": revision,
                "scope_digest": scope_digest,
                "paths": list(paths),
                "owner": binding.actor_id,
                "role": binding.role,
                "host": binding.host,
                "session": binding.session_id,
                "ttl": ttl,
            }
        )

    def _lease_expiry(self, expires_at: datetime, *, ttl: float) -> datetime:
        return expires_at + timedelta(seconds=ttl)
