"""Production TaskFlow entry: real Authority + durable task state."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..authority import (
    AuthorityService,
    Clock,
    TrustedBinding,
)
from ..authority import TaskState as AuthorityTaskState
from ..state_store import StateStore
from .authority_adapter import AuthorityLeaseAdapter, to_authority_task
from .engine import TaskFlow
from .errors import TaskFlowError
from .models import PreflightResult, TaskState
from .persistence import (
    StateStoreTaskFlowStore,
    decode_model,
    task_flow_store_authorizer,
)

_PENDING_TASKS: ContextVar[dict[str, AuthorityTaskState] | None] = ContextVar(
    "task_flow_pending_catalog_tasks", default=None
)


class TaskFlowTaskCatalog:
    """Authority task catalog backed by the durable TaskFlow store rows."""

    def __init__(self, state_store: StateStore, project: str | None = None) -> None:
        self.store = state_store
        self.project = project or state_store.project
        if self.project != state_store.project:
            raise TaskFlowError(
                "DENIED",
                "task catalog project does not match the StateStore project",
                target=f"{self.project}->{state_store.project}",
                rule="project_isolation",
                alternative="open the StateStore for the task-flow project",
            )

    def _load(self) -> dict[str, AuthorityTaskState]:
        rows = self.store.list_entities(
            self.project, kinds=["task_flow_task", "task_flow_meta"]
        )
        tasks: dict[str, AuthorityTaskState] = {}
        for row in rows:
            if row["kind"] != "task_flow_task":
                continue
            task = decode_model(TaskState, row["data"])
            if task.project != self.project:
                raise TaskFlowError(
                    "CONFLICT",
                    "persisted task belongs to another project",
                    target=f"{task.project}:{task.task_id}",
                    rule="project_isolation",
                    alternative="repair the task state store before issuing rights",
                )
            tasks[task.task_id] = to_authority_task(task)
        return tasks

    def get(self, task_id: str) -> AuthorityTaskState | None:
        pending = _PENDING_TASKS.get() or {}
        if task_id in pending:
            return pending[task_id]
        return self._load().get(task_id)

    def open_tasks(self) -> tuple[AuthorityTaskState, ...]:
        tasks = self._load()
        tasks.update(_PENDING_TASKS.get() or {})
        return tuple(
            tasks[task_id]
            for task_id in sorted(tasks)
            if tasks[task_id].open
        )

    @contextmanager
    def pending(self, task: AuthorityTaskState) -> Iterator[None]:
        current = dict(_PENDING_TASKS.get() or {})
        current[task.task_id] = task
        token = _PENDING_TASKS.set(current)
        try:
            yield
        finally:
            _PENDING_TASKS.reset(token)


@dataclass(frozen=True)
class ProductionTaskFlow:
    project_id: str
    authority: AuthorityService
    catalog: TaskFlowTaskCatalog
    state_store: StateStore
    task_store: StateStoreTaskFlowStore
    lease_port: AuthorityLeaseAdapter
    flow: TaskFlow
    bindings: tuple[TrustedBinding, ...]


def owns_current_lease(
    runtime: ProductionTaskFlow, task: TaskState, binding: TrustedBinding, now: datetime,
) -> bool:
    lease = runtime.lease_port.current_lease(task.key())
    return bool(
        lease and lease.session_id == binding.session_id
        and lease.owner == binding.actor_id and lease.host == binding.host
        and runtime.lease_port.validate_current(
            lease, task_key=task.key(), stage=task.stage, round=task.current_round, now=now,
        ).valid
    )


def execution_preflight(
    runtime: ProductionTaskFlow, task: TaskState, result: PreflightResult,
    binding: TrustedBinding, now: datetime, *, recoverable: bool = False,
) -> dict[str, Any]:
    """Structural readiness never substitutes for a current session-bound lease."""
    stage = result.stage
    assignment = to_authority_task(task)
    ready = bool(assignment.dispatchable and stage == task.stage)
    assigned = (assignment.executor_role == binding.role
                and assignment.owner in (None, binding.actor_id))
    home = runtime.authority.verify_freshness()
    authorized = ready and assigned and owns_current_lease(runtime, task, binding, now)
    state = runtime.authority.lease_state(task.task_id)
    held = state["status"] in {"active", "expired"}
    actionable = bool(ready and assigned and result.actionable and (home.state == "active" or recoverable)
                      and (not held or authorized))
    payload = result.to_dict()
    payload.update(ready=ready, actionable=actionable, writeAuthorized=authorized)
    payload["leaseState"] = state
    if state["status"] == "expired":
        payload["blocking_reasons"] = [{
            "code": "UNCERTAIN", "rule": "expired_lease_needs_reclaim",
            "alternative": f"由 Maintainer 核实隔离和副作用后运行 mf r5 lease reclaim {task.task_id}",
        }, *payload["blocking_reasons"]]
    if not actionable and not payload["blocking_reasons"]:
        payload["blocking_reasons"] = [{"code": "DENIED", "rule": "stage_session_or_home",
                                        "alternative": "核实阶段角色、当前写点和会话租约"}]
    return payload


def open_production_task_flow(
    *,
    project_id: str,
    project_dir: str | Path,
    protected_dir: str | Path,
    state_dir: str | Path,
    machine_id: str,
    bindings: Sequence[TrustedBinding],
    clock: Clock | None = None,
    initialize_home: bool = False,
    authority: AuthorityService | None = None,
    state_store: StateStore | None = None,
    state_authorizer: Callable[[dict[str, Any]], Any] | None = None,
    state_db_name: str = "task_flow.sqlite",
    default_ttl_seconds: float = 300.0,
    execution_roles: Sequence[str] = ("worker", "designer"),
    store_fault_hook: Callable[[], None] | None = None,
) -> ProductionTaskFlow:
    """Explicitly wire a production TaskFlow with real Authority and durability.

    Callers supply the session-start ``bindings`` (trusted identity anchors);
    client self-reported role/session fields are never trusted.  Re-opening
    with the same ``state_dir``/``protected_dir`` restores durable task state
    and re-reads the write point registration without reviving old rights.
    """
    items = tuple(bindings)
    if state_store is None:
        state_path = Path(state_dir)
        state_path.mkdir(parents=True, exist_ok=True)
        state_store = StateStore(
            project_id,
            state_path / state_db_name,
            authorizer=state_authorizer or task_flow_store_authorizer,
        )
    elif state_store.project != project_id:
        raise TaskFlowError(
            "DENIED",
            "StateStore belongs to another project",
            target=f"{state_store.project}->{project_id}",
            rule="project_isolation",
            alternative="open the StateStore for this project",
        )
    catalog = TaskFlowTaskCatalog(state_store, project_id)
    if authority is None:
        authority = AuthorityService(
            project_id,
            project_dir,
            protected_dir,
            machine_id,
            catalog=catalog,
            clock=clock,
            execution_roles=execution_roles,
            default_ttl_seconds=default_ttl_seconds,
        )
    else:
        if authority.project_id != project_id:
            raise TaskFlowError(
                "DENIED",
                "AuthorityService belongs to another project",
                target=f"{authority.project_id}->{project_id}",
                rule="project_isolation",
                alternative="use an AuthorityService for this project",
            )
        if authority.machine_id != machine_id:
            raise TaskFlowError(
                "DENIED",
                "AuthorityService belongs to another machine",
                target=f"{authority.machine_id}->{machine_id}",
                rule="machine_binding",
                alternative="use the local machine AuthorityService",
            )
        authority.catalog = catalog
    if initialize_home:
        if not items:
            raise TaskFlowError(
                "INPUT_GAP",
                "home initialization requires a trusted session binding",
                target="bindings",
                rule="trusted_binding_required",
                alternative="supply the worker session-start binding",
            )
        authority.initialize_new_project(items[0])
    task_store = StateStoreTaskFlowStore(
        state_store, project_id, fault_hook=store_fault_hook
    )
    lease_port = AuthorityLeaseAdapter(authority, bindings=items, clock=clock)
    flow = TaskFlow(authority=lease_port, store=task_store)
    return ProductionTaskFlow(
        project_id=project_id,
        authority=authority,
        catalog=catalog,
        state_store=state_store,
        task_store=task_store,
        lease_port=lease_port,
        flow=flow,
        bindings=items,
    )


__all__ = [
    "ProductionTaskFlow",
    "TaskFlowTaskCatalog",
    "open_production_task_flow",
]
