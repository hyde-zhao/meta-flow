"""Deterministic task catalog inputs for Authority unit verification.

Production integration supplies task snapshots from TaskFlow/StateStore; the
in-memory catalog gives fixed inputs for authority-only tests and fault
doubles as required by SPEC-R5-LEASE.
"""

from __future__ import annotations

from collections.abc import Iterable

from .models import TaskState


class MemoryTaskCatalog:
    def __init__(self, tasks: Iterable[TaskState] = ()) -> None:
        self._tasks: dict[str, TaskState] = {task.task_id: task for task in tasks}

    def get(self, task_id: str) -> TaskState | None:
        return self._tasks.get(task_id)

    def open_tasks(self) -> tuple[TaskState, ...]:
        return tuple(self._tasks[key] for key in sorted(self._tasks) if self._tasks[key].open)

    def upsert(self, task: TaskState) -> TaskState:
        self._tasks[task.task_id] = task
        return task

    def update(self, task_id: str, **changes: object) -> TaskState:
        current = self._tasks[task_id]
        updated = current.replaced(**changes)
        self._tasks[task_id] = updated
        return updated

    def remove(self, task_id: str) -> None:
        self._tasks.pop(task_id, None)

    def all_tasks(self) -> tuple[TaskState, ...]:
        return tuple(self._tasks[key] for key in sorted(self._tasks))
