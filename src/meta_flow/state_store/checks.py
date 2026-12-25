"""Deterministic authorization / exclusive-binding doubles for SP-01 tests.

SP-01 provides the local transaction interface and an exclusive write point
check socket; real lease evaluation belongs to SP-03 (Authority).  These
doubles make permission and handover checks deterministic in unit tests.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Set, Tuple

from .errors import DENIED, StateStoreError


class DeterministicAuthorizer:
    """Allow/deny table keyed by (actor, session, operation)."""

    def __init__(
        self,
        *,
        allow_all: bool = False,
        read_allow_all: bool = True,
        allowed: Iterable[Tuple[str, str, str]] = (),
        denied: Iterable[Tuple[str, str, str]] = (),
    ) -> None:
        self.allow_all = allow_all
        self.read_allow_all = read_allow_all
        self.allowed: Set[Tuple[str, str, str]] = set(allowed)
        self.denied: Set[Tuple[str, str, str]] = set(denied)

    def allow(self, actor: str, session: str, operation: str = "commit") -> None:
        self.allowed.add((actor, session, operation))
        self.denied.discard((actor, session, operation))

    def deny(self, actor: str, session: str, operation: str = "commit") -> None:
        self.denied.add((actor, session, operation))
        self.allowed.discard((actor, session, operation))

    def __call__(self, context: Dict[str, Any]) -> Any:
        action = context.get("action")
        envelope = context.get("envelope") or {}
        actor = context.get("actor") or envelope.get("actor")
        session = context.get("session") or envelope.get("session")
        if action != "commit":
            if self.read_allow_all:
                return True
            if (actor, session, "read") in self.allowed:
                return True
            return {
                "allowed": False,
                "reason": "read permission not granted for this actor/session",
                "rule": "read authorization",
            }
        operation = context.get("operation") or envelope.get("operation") or "commit"
        key = (str(actor or ""), str(session or ""), str(operation))
        if key in self.denied:
            return {
                "allowed": False,
                "reason": f"denied by policy for {key}",
                "object": f"operation:{operation}",
                "rule": "deterministic authorization double",
                "alternative": "obtain permission for this actor/session/operation",
            }
        if self.allow_all or key in self.allowed:
            return True
        return {
            "allowed": False,
            "reason": "no permission enrolled for this actor/session/operation",
            "object": f"operation:{operation}",
            "rule": "deterministic authorization double",
            "alternative": "enroll the session or use an authorized actor",
        }


class ExclusiveBindingDouble:
    """Single exclusive write-point binding; handover replaces the holder."""

    def __init__(self, actor: Optional[str] = None, session: Optional[str] = None) -> None:
        self.actor = actor
        self.session = session
        self.history = []

    def bind(self, actor: str, session: str) -> Dict[str, Any]:
        previous = {"actor": self.actor, "session": self.session}
        self.actor, self.session = actor, session
        self.history.append({"from": previous, "to": {"actor": actor, "session": session}})
        return {"bound": {"actor": actor, "session": session}, "previous": previous}

    # alias for protocol vocabulary
    handover = bind

    def release(self) -> Dict[str, Any]:
        previous = {"actor": self.actor, "session": self.session}
        self.actor = self.session = None
        return {"released": previous}

    def __call__(self, context: Dict[str, Any]) -> Any:
        current = (self.actor, self.session)
        target = (context.get("actor"), context.get("session"))
        if current == target and current != (None, None):
            return {"allowed": True}
        return {
            "allowed": False,
            "reason": "session does not hold the exclusive write point",
            "rule": "exclusive write point binding",
            "alternative": "hand over the write point to this session first",
            "holder": {"actor": self.actor, "session": self.session},
        }


def registry_authorizer(store: Any) -> Any:
    """Authorizer backed by the store's permission registry.

    A rebuilt store starts with an empty registry, so old tokens remain
    ineffective until a fresh permission is granted for the current
    generation.
    """

    def _authorize(context: Dict[str, Any]) -> Any:
        action = context.get("action")
        project = context.get("project")
        envelope = context.get("envelope") or {}
        actor = context.get("actor") or envelope.get("actor")
        session = context.get("session") or envelope.get("session")
        if action == "snapshot":
            if actor is None and session is None:
                return True
            if store.has_permission(project, str(actor or ""), str(session or ""), "read"):
                return True
            return {
                "allowed": False,
                "reason": "read permission not present for this session",
                "rule": "permission registry",
                "alternative": "bind the session and grant read for the current generation",
            }
        operation = str(envelope.get("operation") or action or "commit")
        if store.has_permission(project, str(actor or ""), str(session or ""), operation):
            return True
        return {
            "allowed": False,
            "reason": "no permission in registry for this session/generation",
            "object": f"operation:{operation}",
            "rule": "permission registry",
            "alternative": "bind the session and grant the operation for the current generation",
        }

    return _authorize


def rebind_session(
    store: Any,
    project: str,
    principal: str,
    session: str,
    operations: Iterable[str] = ("commit", "read"),
) -> Dict[str, Any]:
    """Grant fresh permissions for the current generation after re-binding."""
    granted = []
    for operation in operations:
        granted.append(store.add_permission(project, principal, session, operation))
    return {"principal": principal, "session": session, "generation": store.generation, "granted": granted}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise StateStoreError(DENIED, message, rule="deterministic check")
