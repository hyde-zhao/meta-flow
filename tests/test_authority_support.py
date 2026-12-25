"""Shared fixed-input fixtures and helpers for Authority tests."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from meta_flow.authority import (
    AuthorityError,
    AuthorityService,
    Dependency,
    Lease,
    ManagedWriteRequest,
    ManualClock,
    MemoryTaskCatalog,
    ObjectRef,
    RequiredRead,
    TaskState,
    TrustedBinding,
    YieldCheckpoint,
)

START = datetime(2026, 12, 24, 8, 0, 0, tzinfo=UTC)


def binding(
    *,
    project_id: str = "proj-A",
    actor_id: str = "worker-1",
    role: str = "worker",
    session_id: str = "sess-1",
    host: str = "claude-code",
    machine_id: str = "machine-a",
    source: str = "session-start",
    anchor_valid: bool = True,
) -> TrustedBinding:
    return TrustedBinding(
        project_id=project_id,
        actor_id=actor_id,
        role=role,
        session_id=session_id,
        host=host,
        machine_id=machine_id,
        source=source,
        anchor_valid=anchor_valid,
    )


def make_task(
    task_id: str = "t1",
    *,
    project_id: str = "proj-A",
    stage: str = "S1",
    round: int = 0,
    revision: int = 1,
    paths: tuple[str, ...] = ("src/a.py",),
    open: bool = True,
    dispatchable: bool = True,
    owner: str | None = None,
    dependencies: tuple[Dependency, ...] = (),
    required_reads: tuple[RequiredRead, ...] = (),
) -> TaskState:
    return TaskState(
        task_id=task_id,
        project_id=project_id,
        stage=stage,
        round=round,
        revision=revision,
        scope_paths=tuple(paths),
        open=open,
        dispatchable=dispatchable,
        owner=owner,
        dependencies=tuple(dependencies),
        required_reads=tuple(required_reads),
    )


@dataclass
class Env:
    authority: AuthorityService
    clock: ManualClock
    catalog: MemoryTaskCatalog
    project_dir: Path
    protected_dir: Path
    binding: TrustedBinding


def make_env(
    base: Path,
    *,
    tasks: Iterable[TaskState] | None = None,
    project_id: str = "proj-A",
    machine_id: str = "machine-a",
    initialize: bool = True,
    clock: ManualClock | None = None,
    session_id: str = "sess-1",
    **kwargs: Any,
) -> Env:
    project_dir = base / "project"
    protected_dir = base / "protected"
    project_dir.mkdir(parents=True, exist_ok=True)
    protected_dir.mkdir(parents=True, exist_ok=True)
    clock = clock or ManualClock(START)
    catalog = MemoryTaskCatalog(tasks or ())
    authority = AuthorityService(
        project_id,
        project_dir,
        protected_dir,
        machine_id,
        catalog=catalog,
        clock=clock,
        **kwargs,
    )
    env_binding = binding(
        project_id=project_id,
        machine_id=machine_id,
        session_id=session_id,
    )
    if initialize:
        authority.initialize_new_project(env_binding)
    return Env(
        authority=authority,
        clock=clock,
        catalog=catalog,
        project_dir=project_dir,
        protected_dir=protected_dir,
        binding=env_binding,
    )


def make_checkpoint(
    *,
    diff_digest: str = "sha256:diff",
    untracked_files: tuple[str, ...] = ("scratch/notes.md",),
    object_refs: tuple[ObjectRef, ...] = (ObjectRef("artifact://A/e1", "sha256:e1"),),
    results: tuple[str, ...] = ("result:t1",),
    in_flight_actions: tuple[Any, ...] = (),
    drain_confirmed: bool = True,
) -> YieldCheckpoint:
    return YieldCheckpoint(
        diff_digest=diff_digest,
        untracked_files=untracked_files,
        object_refs=object_refs,
        results=results,
        in_flight_actions=tuple(in_flight_actions),
        drain_confirmed=drain_confirmed,
    )


def make_write_request(lease: Lease, **overrides: Any) -> ManagedWriteRequest:
    data: dict[str, Any] = {
        "project_id": lease.project_id,
        "task_id": lease.task_id,
        "stage": lease.stage,
        "round": lease.round,
        "fence": lease.fence,
        "scope_digest": lease.scope_digest,
        "paths": (lease.paths[0],),
        "revision": lease.revision,
        "operation": "write",
        "request_id": f"write-{lease.lease_id}",
    }
    data.update(overrides)
    return ManagedWriteRequest(**data)


def assert_denied(
    exc: BaseException,
    code: str,
    *,
    reason: str | None = None,
) -> None:
    assert isinstance(exc, AuthorityError), f"expected AuthorityError, got {exc!r}"
    assert exc.code == code, f"expected code {code}, got {exc.code}: {exc}"
    if reason is not None:
        assert exc.details.get("reason") == reason, (
            f"expected reason {reason}, got {exc.details}: {exc}"
        )
    assert exc.obj != "-"
    assert exc.rule != "-"
    assert exc.alternative != "-"
    assert exc.evidence != "-"
