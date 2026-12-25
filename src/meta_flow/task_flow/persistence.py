"""Durable TaskFlow state on top of the StateStore public commit API.

The production TaskFlow persists task states, events, idempotency receipts,
outcomes and resume ledger entries in the project StateStore.  Each save is a
single StateStore commit (transactional) with expected-revision checks for
existing rows, so concurrent writers cannot silently overwrite each other.
"""

from __future__ import annotations

import enum
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from ..state_store import StateStore
from .errors import TaskFlowError
from .models import canonical_json, jsonable

TASK_FLOW_KINDS: tuple[str, ...] = (
    "task_flow_meta",
    "task_flow_task",
    "task_flow_event",
    "task_flow_idempotency",
    "task_flow_submission_receipt",
    "task_flow_confirm_receipt",
    "task_flow_resume",
    "task_flow_outcome",
)


def decode_model(cls: type, data: Any) -> Any:
    """Decode a jsonable dict back into TaskFlow dataclass models."""
    return _decode(cls, data)


def _decode(hint: Any, value: Any) -> Any:
    if value is None:
        return None
    origin = get_origin(hint)
    args = get_args(hint)
    if hint is Any or hint is object:
        return value
    if origin in (typing.Union, types.UnionType):
        for candidate in args:
            if candidate is type(None):
                continue
            try:
                return _decode(candidate, value)
            except Exception:
                continue
        return value
    if origin in (list, tuple, set, frozenset):
        item_type = args[0] if args else Any
        if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
            item_type = args[0]
        elif origin is tuple and len(args) > 1:
            return tuple(
                _decode(args[i], item) if i < len(args) else item
                for i, item in enumerate(value)
            )
        decoded = [_decode(item_type, item) for item in value]
        if origin is tuple:
            return tuple(decoded)
        if origin is frozenset:
            return frozenset(decoded)
        if origin is set:
            return set(decoded)
        return decoded
    if origin in (dict, Mapping) or hint is dict:
        key_type = args[0] if args else Any
        val_type = args[1] if len(args) > 1 else Any
        return {
            _decode(key_type, k): _decode(val_type, v)
            for k, v in dict(value).items()
        }
    if origin in (typing.Mapping,):
        key_type = args[0] if args else Any
        val_type = args[1] if len(args) > 1 else Any
        return {
            _decode(key_type, k): _decode(val_type, v)
            for k, v in dict(value).items()
        }
    if not isinstance(hint, type):
        return value
    if is_dataclass(hint):
        if isinstance(value, hint):
            return value
        if not isinstance(value, Mapping):
            raise ValueError(f"expected mapping for {hint.__name__}")
        hints = get_type_hints(hint)
        kwargs = {}
        for field in fields(hint):
            if field.name not in value:
                continue
            kwargs[field.name] = _decode(hints.get(field.name, Any), value[field.name])
        return hint(**kwargs)
    if hint is datetime:
        if isinstance(value, datetime):
            return value
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if hint is Path:
        return Path(str(value))
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        if isinstance(value, hint):
            return value
        return hint(value)
    if hint is bool:
        return bool(value)
    if hint is int and not isinstance(value, bool):
        if isinstance(value, str):
            return int(value)
        return int(value)
    if hint is float:
        return float(value)
    return value


def _normalize_rows(
    rows: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    return {key: jsonable(dict(value)) for key, value in rows.items()}


class StateStoreTaskFlowStore:
    """TaskFlow persistent state adapter backed by ``StateStore``."""

    def __init__(
        self,
        store: StateStore,
        project: str | None = None,
        *,
        fault_hook: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.project = project or store.project
        if self.project != store.project:
            raise TaskFlowError(
                "DENIED",
                "task-flow store project does not match the StateStore project",
                target=f"{self.project}->{store.project}",
                rule="project_isolation",
                alternative="open the StateStore for the task-flow project",
            )
        self.fault_hook = fault_hook
        self._revs: dict[tuple[str, str], int] = {}
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}

    def load_rows(self) -> list[dict[str, Any]]:
        try:
            rows = self.store.list_entities(self.project, kinds=TASK_FLOW_KINDS)
        except Exception as exc:
            raise TaskFlowError(
                "UNCERTAIN",
                "persistent task state is unreadable; writes are stopped",
                target=self.project,
                rule="task_state_readable",
                alternative="verify the StateStore and retry before executing task commands",
                details={"store_error": str(exc)},
            ) from exc
        self._revs = {}
        self._rows = {}
        for row in rows:
            key = (str(row["kind"]), str(row["id"]))
            data = jsonable(row["data"])
            self._revs[key] = int(row["rev"])
            self._rows[key] = data
        return rows

    def save(
        self,
        rows: Mapping[tuple[str, str], Mapping[str, Any]],
        *,
        actor: str,
        session: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        desired = _normalize_rows(rows)
        changes: list[dict[str, Any]] = []
        for (kind, ident), data in sorted(desired.items()):
            if self._rows.get((kind, ident)) == data:
                continue
            change: dict[str, Any] = {"kind": kind, "id": ident, "data": data}
            if (kind, ident) in self._revs:
                change["expectedRev"] = self._revs[(kind, ident)]
            changes.append(change)
        if not changes:
            return {"applied": []}
        if self.fault_hook is not None:
            self.fault_hook()
        envelope = {
            "project": self.project,
            "operation": "task_flow.persist",
            "requestId": request_id or f"task-flow-persist-{self._next_request_id()}",
            "payloadDigest": _payload_digest(changes),
            "generation": self.store.generation,
            "actor": actor or "task-flow",
            "session": session or actor or "task-flow",
            "ruleVersion": "task-flow/1",
        }
        receipt = self.store.commit(envelope, changes=changes)
        new_revs = receipt.get("newRev") or {}
        for change in changes:
            kind = str(change["kind"])
            ident = str(change["id"])
            new_rev = new_revs.get(f"{kind}:{ident}")
            if new_rev is not None:
                self._revs[(kind, ident)] = int(new_rev)
            self._rows[(kind, ident)] = jsonable(change["data"])
        return receipt

    @staticmethod
    def _next_request_id() -> str:
        import uuid

        return uuid.uuid4().hex


def _payload_digest(changes: Iterable[Mapping[str, Any]]) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(list(changes)).encode("utf-8")).hexdigest()


def task_flow_store_authorizer(context: dict[str, Any]) -> Any:
    """Explicit authorizer for the production TaskFlow StateStore instance.

    The task authority itself is enforced by Authority leases validated in
    TaskFlow; this policy keeps the task-state store limited to TaskFlow
    persistence commits that carry an actor and a session.
    """
    action = context.get("action")
    if action == "snapshot":
        return True
    if action != "commit":
        return {
            "allowed": False,
            "reason": "task-flow store rejects unknown operations",
            "rule": "task-flow store policy",
            "alternative": "use the task-flow production entry",
        }
    envelope = context.get("envelope") or {}
    operation = str(envelope.get("operation") or "")
    if not operation.startswith("task_flow."):
        return {
            "allowed": False,
            "reason": "task-flow store accepts only task_flow.* commits",
            "rule": "task-flow store operation policy",
            "alternative": "use the task-flow production entry",
        }
    if not envelope.get("actor") or not envelope.get("session"):
        return {
            "allowed": False,
            "reason": "task-flow commits require an actor and a session",
            "rule": "task-flow store actor binding",
            "alternative": "retry through the task-flow production entry",
        }
    return True


__all__ = [
    "TASK_FLOW_KINDS",
    "StateStoreTaskFlowStore",
    "decode_model",
    "task_flow_store_authorizer",
]
