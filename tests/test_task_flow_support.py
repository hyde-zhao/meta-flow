"""Shared fixtures for TaskFlow unit tests (fixed inputs, fault doubles)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from meta_flow.task_flow import (
    Actor,
    EvidenceRef,
    HeartbeatRecord,
    Lease,
    ProposedWrite,
    ReferenceLeaseAuthority,
    RequiredInput,
    StageState,
    TaskFlow,
    TaskState,
)

T0 = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


def at(hours: int = 0, minutes: int = 0) -> datetime:
    return T0 + timedelta(hours=hours, minutes=minutes)


def worker(
    project: str = "A",
    subject: str = "worker1",
    session_id: str = "sess-w1",
    role: str = "worker",
) -> Actor:
    return Actor(
        project=project,
        subject=subject,
        role=role,
        session_id=session_id,
        host="claude-code",
    )


def manager(
    project: str = "A",
    subject: str = "manager1",
    session_id: str = "sess-mgr",
    internal_audit: bool = False,
) -> Actor:
    return Actor(
        project=project,
        subject=subject,
        role="manager",
        session_id=session_id,
        host="claude-code",
        internal_audit=internal_audit,
    )


def reviewer(
    project: str = "A",
    subject: str = "rev1",
    session_id: str = "sess-r1",
) -> Actor:
    return Actor(
        project=project,
        subject=subject,
        role="reviewer",
        session_id=session_id,
        host="codex",
    )


def evidence(
    evidence_id: str = "e1",
    digest: str = "digest-e1",
    size: int = 10,
    verified: bool = True,
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=evidence_id,
        digest=digest,
        size=size,
        media="text/plain",
        verified=verified,
        verified_at=T0,
    )


def make_task(
    task_id: str = "t1",
    *,
    project: str = "A",
    title: str | None = None,
    allowed_paths: Sequence[str] = ("src/a/**", "tests/test_a*.py"),
    scope_paths: Sequence[str] = ("src/a/**",),
    with_review: bool = True,
    review_required: bool | None = None,
    stage_status: str = "ready",
    review_status: str = "planned",
    verify_scope: Sequence[str] = (),
    verify_commands: Sequence[str] = (),
    stage_kind: str = "implement",
    extra_stage_kind: str | None = None,
    open: bool = True,
    result: str = "in_progress",
    obligations: Sequence[str] = (),
    in_flight: Sequence[Any] = (),
) -> TaskState:
    stages: list[StageState] = [
        StageState(
            stage_id="S1",
            kind=stage_kind,
            owner_role="worker",
            executor_role="worker",
            status=stage_status,
            round=0,
            allowed_paths=tuple(allowed_paths),
            verify_scope=tuple(verify_scope),
            verify_commands=tuple(verify_commands),
        )
    ]
    if with_review:
        stages.append(
            StageState(
                stage_id="S2",
                kind=extra_stage_kind or "review",
                owner_role="worker",
                executor_role="worker",
                status=review_status,
                round=0,
                review_scope=tuple(allowed_paths),
            )
        )
    task = TaskState(
        project=project,
        task_id=task_id,
        title=title or f"Task {task_id}",
        open=open,
        rev=0,
        result=result,
        owner="worker",
        owner_role="worker",
        stage="S1",
        round=0,
        current_round=0,
        stages=stages,
        allowed_paths=tuple(allowed_paths),
        scope_paths=tuple(scope_paths),
        verify_scope=tuple(verify_scope),
        verify_commands=tuple(verify_commands),
        review_required=bool(with_review) if review_required is None else review_required,
        review_mode="independent",
        obligations=tuple(obligations),
        in_flight=tuple(in_flight),
    )
    return task


def make_flow(
    tasks: Sequence[TaskState] = (),
    *,
    authority: ReferenceLeaseAuthority | None = None,
) -> TaskFlow:
    flow = TaskFlow(authority=authority or ReferenceLeaseAuthority())
    for task in tasks:
        flow.register(task)
    return flow


def acquire(
    flow: TaskFlow,
    project: str = "A",
    task_id: str = "t1",
    *,
    stage: str = "S1",
    round_no: int = 0,
    owner: str = "worker1",
    session_id: str = "sess-w1",
    now: datetime | None = None,
) -> Lease:
    return flow.authority.acquire(
        (project, task_id),
        stage=stage,
        round=round_no,
        owner=owner,
        owner_role="worker",
        scope_digest="scope",
        host="claude-code",
        session_id=session_id,
        expected_rev=0,
        now=now or at(),
    )


def write(
    path: str,
    *,
    change: str = "modified",
    tracked: bool = True,
    digest: str | None = "digest-new",
    previous_digest: str | None = "digest-old",
    **kwargs: Any,
) -> ProposedWrite:
    return ProposedWrite(
        path=path,
        change=change,
        tracked=tracked,
        digest=digest,
        previous_digest=previous_digest,
        **kwargs,
    )


def input_item(
    input_id: str = "fixture-1",
    *,
    kind: str = "fixture",
    read_path: str | None = "tests/fixtures/a.json",
    available: bool = True,
    context_kind: str | None = None,
    prerequisite_result: str | None = None,
    applicability: str | None = None,
    **kwargs: Any,
) -> RequiredInput:
    return RequiredInput(
        input_id=input_id,
        kind=kind,
        read_path=read_path,
        available=available,
        context_kind=context_kind,
        prerequisite_result=prerequisite_result,
        applicability=applicability,
        **kwargs,
    )


def submit_ready(
    flow: TaskFlow,
    *,
    project: str = "A",
    task_id: str = "t1",
    stage: str = "S1",
    round_no: int = 0,
    owner: str = "worker1",
    session_id: str = "sess-w1",
    files: Sequence[ProposedWrite] = (),
    inputs: Sequence[Any] = (),
    evidence_refs: Sequence[EvidenceRef] | None = None,
    round_registrations: Sequence[str] = (),
    request_id: str | None = None,
    now: datetime | None = None,
    actor: Actor | None = None,
) -> tuple[Any, Lease]:
    now = now or at()
    lease = acquire(
        flow,
        project,
        task_id,
        stage=stage,
        round_no=round_no,
        owner=owner,
        session_id=session_id,
        now=now,
    )
    task = flow.task(project, task_id)
    receipt = flow.Submit(
        lease,
        task.rev,
        inputs,
        evidence_refs if evidence_refs is not None else (evidence(),),
        files=files,
        round_registrations=round_registrations,
        request_id=request_id,
        actor=actor or worker(project, owner, session_id),
        now=now,
    )
    return receipt, lease


def heartbeat_for(
    lease: Lease,
    *,
    at_time: datetime | None = None,
    state: str = "working",
) -> HeartbeatRecord:
    return HeartbeatRecord(
        project=lease.project,
        task_id=lease.task_id,
        stage=lease.stage,
        round=lease.round,
        owner=lease.owner,
        session_id=lease.session_id,
        fence=lease.fence,
        at=at_time or at(),
        state=state,
    )


def review_and_accept(
    flow: TaskFlow,
    *,
    project: str = "A",
    task_id: str = "t1",
    reviewer_actor: Actor | None = None,
    manager_actor: Actor | None = None,
    basis: str = "review basis: all checks pass",
    accept_basis: str = "acceptance basis: evidence e1 verified",
    now: datetime | None = None,
) -> tuple[Any, Any]:
    now = now or at(minutes=30)
    task = flow.task(project, task_id)
    review_receipt = flow.Resolve(
        task.rev,
        "review_pass",
        basis,
        task_key=(project, task_id),
        actor=reviewer_actor or reviewer(project),
        now=now,
    )
    task = flow.task(project, task_id)
    accept_receipt = flow.Resolve(
        task.rev,
        "accept",
        accept_basis,
        task_key=(project, task_id),
        actor=manager_actor or manager(project),
        now=now,
    )
    return review_receipt, accept_receipt
