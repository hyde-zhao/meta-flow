"""Managed write verification: complete tuple, role, paths and credential."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

from .errors import AuthorityDenied, Code
from .models import (
    Lease,
    ManagedWriteGrant,
    ManagedWriteReceipt,
    ManagedWriteRequest,
    TrustedBinding,
)
from .scope import find_overlaps, normalize_paths, path_in_scope

T = TypeVar("T")


class ManagedWriteMixin:
    """Methods composed into :class:`AuthorityService`."""

    def verify_managed_write(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        request: ManagedWriteRequest,
    ) -> ManagedWriteGrant:
        if not isinstance(request, ManagedWriteRequest):
            raise AuthorityDenied(
                "managed write request is missing",
                code=Code.INPUT_GAP,
                obj="request",
                rule="managed writes must name task, stage, round and scope",
                alternative="supply ManagedWriteRequest",
                evidence=f"type={type(request).__name__}",
            )
        self._check_binding(binding)
        self._check_claims(binding, self._claims_from_request(request))
        lease_obj = self._decode_lease(lease)
        now = self._now()
        with self.registry.transaction(immediate=False) as conn:
            return self._verify_managed_write_conn(conn, binding, lease_obj, request, now)

    def managed_write(
        self,
        binding: TrustedBinding,
        lease: Lease | Mapping[str, Any],
        request: ManagedWriteRequest,
        execute: Callable[[], T],
    ) -> ManagedWriteReceipt:
        if not isinstance(request, ManagedWriteRequest):
            raise AuthorityDenied(
                "managed write request is missing",
                code=Code.INPUT_GAP,
                obj="request",
                rule="managed writes must name task, stage, round and scope",
                alternative="supply ManagedWriteRequest",
                evidence=f"type={type(request).__name__}",
            )
        self._check_binding(binding)
        self._check_claims(binding, self._claims_from_request(request))
        lease_obj = self._decode_lease(lease)
        now = self._now()
        with self.registry.transaction() as conn:
            grant = self._verify_managed_write_conn(conn, binding, lease_obj, request, now)
            self.registry.append_event(
                conn,
                "managed.write.allowed",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "lease_id": grant.lease_id,
                    "task_id": grant.task_id,
                    "stage": grant.stage,
                    "round": grant.round,
                    "fence": grant.fence,
                    "operation": grant.operation,
                    "paths": list(grant.paths),
                    "scope_digest": grant.scope_digest,
                    "request_id": grant.request_id,
                },
            )
            self.registry.refresh_marker(conn, now)
        result = execute()
        return ManagedWriteReceipt(grant=grant, result=result)

    def _verify_managed_write_conn(
        self,
        conn: sqlite3.Connection,
        binding: TrustedBinding,
        lease_obj: Lease,
        request: ManagedWriteRequest,
        now: Any,
    ) -> ManagedWriteGrant:
        self.registry.require_fresh(conn)
        row, meta, task = self._load_active_lease(conn, binding, lease_obj, now)
        if request.project_id != self.project_id or request.project_id != lease_obj.project_id:
            raise AuthorityDenied(
                "write request targets another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={request.project_id}",
                rule="managed writes are project-scoped",
                alternative="use the current project id",
                evidence=f"current_project={self.project_id}",
            )
        if request.task_id != lease_obj.task_id:
            raise AuthorityDenied(
                "write request task does not match the credential",
                code=Code.TUPLE_MISMATCH,
                obj=f"task={request.task_id}",
                rule="managed write tuple must match the credential and registration",
                alternative="use the task bound by the lease",
                evidence=f"credential_task={lease_obj.task_id}",
            )
        if request.stage != lease_obj.stage:
            raise AuthorityDenied(
                "write request stage does not match the credential",
                code=Code.STAGE_MISMATCH,
                obj=f"stage={request.stage}",
                rule="managed write tuple must match stage",
                alternative=f"use stage={lease_obj.stage}",
                evidence=f"credential_stage={lease_obj.stage}",
            )
        if request.round != lease_obj.round:
            raise AuthorityDenied(
                "write request round does not match the credential",
                code=Code.ROUND_MISMATCH,
                obj=f"round={request.round}",
                rule="managed write tuple must match round",
                alternative=f"use round={lease_obj.round}",
                evidence=f"credential_round={lease_obj.round}",
            )
        if request.fence != lease_obj.fence:
            raise AuthorityDenied(
                "write request fence does not match the credential",
                code=Code.FENCE_MISMATCH,
                obj=f"fence={request.fence}",
                rule="managed write tuple must match the monotonic fence",
                alternative=f"use fence={lease_obj.fence}",
                evidence=f"credential_fence={lease_obj.fence}",
            )
        if request.scope_digest != lease_obj.scope_digest:
            raise AuthorityDenied(
                "write request scope digest does not match the credential",
                code=Code.SCOPE_DIGEST_MISMATCH,
                obj=f"scope_digest={request.scope_digest}",
                rule="managed writes bind the canonical scope digest",
                alternative="use the digest bound by the lease",
                evidence=f"credential_scope_digest={lease_obj.scope_digest}",
            )
        if request.revision != lease_obj.revision:
            raise AuthorityDenied(
                "write request revision does not match the credential",
                code=Code.STALE_REV,
                obj=f"revision={request.revision}",
                rule="managed writes bind the task revision",
                alternative="re-read the task and renew the lease",
                evidence=(
                    f"credential_revision={lease_obj.revision} task_revision={task.revision}"
                ),
            )
        task_paths, task_digest = self._scope_of(task)
        if task_digest != lease_obj.scope_digest:
            raise AuthorityDenied(
                "task scope digest no longer matches the credential",
                code=Code.SCOPE_DIGEST_MISMATCH,
                obj=f"task={task.task_id}",
                rule="managed writes verify the current scope digest",
                alternative="acquire a fresh lease for the current scope",
                evidence=(f"task_digest={task_digest} credential_digest={lease_obj.scope_digest}"),
            )
        if lease_obj.role != binding.role or lease_obj.role not in self.execution_roles:
            raise AuthorityDenied(
                "role is not authorized for managed writes",
                code=Code.ROLE_MISMATCH,
                obj=f"role={binding.role}",
                rule="managed writes require the trusted execution role",
                alternative="use an authorized worker session",
                evidence=f"credential_role={lease_obj.role}",
            )
        if not request.paths:
            raise AuthorityDenied(
                "write request names no paths",
                code=Code.SCOPE_EMPTY,
                obj="request.paths",
                rule="managed writes must name the paths they touch",
                alternative="supply the concrete paths inside the granted scope",
                evidence="paths_empty",
            )
        request_paths = normalize_paths(request.paths)
        for path in request_paths:
            if not path_in_scope(path, lease_obj.paths):
                raise AuthorityDenied(
                    "write path is outside the granted scope",
                    code=Code.PATH_OUT_OF_SCOPE,
                    obj=f"path={path}",
                    rule="managed writes must stay inside the granted scope",
                    alternative="request a lease covering this path or amend scope",
                    evidence=f"scope_digest={lease_obj.scope_digest}",
                )
        for other in self.catalog.open_tasks():
            if other.task_id == lease_obj.task_id:
                continue
            try:
                other_paths = normalize_paths(other.scope_paths)
            except AuthorityDenied:
                other_paths = ()
            overlaps = find_overlaps(request_paths, other_paths)
            if overlaps:
                raise AuthorityDenied(
                    "write path conflicts with another open task",
                    code=Code.PATH_CONFLICT,
                    obj=f"task={other.task_id}",
                    rule="managed writes must not overlap other tasks' paths",
                    alternative="wait for the conflicting task to close or adjust scope",
                    evidence=f"overlaps={overlaps}",
                    details={"overlaps": [list(pair) for pair in overlaps]},
                )
        for active in self.registry.active_leases(conn):
            if active["lease_id"] == lease_obj.lease_id:
                continue
            active_paths = tuple(json.loads(active["paths"]))
            overlaps = find_overlaps(request_paths, active_paths)
            if overlaps:
                raise AuthorityDenied(
                    "write path conflicts with another active lease",
                    code=Code.PATH_CONFLICT,
                    obj=f"lease={active['lease_id']}",
                    rule="managed writes must not overlap active lease paths",
                    alternative="wait for the conflicting lease to be yielded",
                    evidence=f"overlaps={overlaps}",
                    details={"overlaps": [list(pair) for pair in overlaps]},
                )
        return ManagedWriteGrant(
            lease_id=lease_obj.lease_id,
            project_id=self.project_id,
            home_generation=int(meta.get("home_generation", "0")),
            task_id=lease_obj.task_id,
            stage=lease_obj.stage,
            round=lease_obj.round,
            fence=lease_obj.fence,
            scope_digest=lease_obj.scope_digest,
            paths=request_paths,
            revision=lease_obj.revision,
            operation=request.operation,
            request_id=request.request_id,
            expires_at=lease_obj.expires_at,
            owner=binding.actor_id,
            role=binding.role,
            host=binding.host,
            session_id=binding.session_id,
        )
