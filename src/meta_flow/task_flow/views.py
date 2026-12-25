"""Open-set filtering and user-visible views (CHG-0040 / REQ-0034 A2).

All user-facing entries (list, search, detail, count, summary, progress,
pending, reminders/notifications, recommendations, handoff) filter the open
set FIRST, before permission, aggregation, pagination, notification and
sorting.  Closed tasks never appear, regardless of close reason.  Outcomes
remain traceable through outcome aliases; close reason, original task id,
successor chain and confirmation proof are available only to authorized
internal audit.  Old snapshots/caches/async notifications re-validate the
current open set and return nothing when validation is impossible.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import TaskFlowError
from .models import (
    Actor,
    CloseCategory,
    NotificationRecord,
    OpenSnapshot,
    OutcomeRecord,
    TaskState,
    make_alias,
)

CLOSED_RESULTS = frozenset(
    {
        "rejected_final",
        "transferred",
        "superseded",
        "abnormal_terminated",
        "cancelled",
    }
)


def is_visible_open(task: TaskState) -> bool:
    if task.close is not None:
        return False
    if not task.open:
        return False
    if task.result in CLOSED_RESULTS:
        return False
    return True


def open_tasks(tasks: Iterable[TaskState]) -> list[TaskState]:
    return [t for t in tasks if is_visible_open(t)]


def open_ids(tasks: Iterable[TaskState]) -> frozenset[str]:
    return frozenset(f"{t.project}:{t.task_id}" for t in open_tasks(tasks))


def make_open_snapshot(tasks: Iterable[TaskState], version: int = 0) -> OpenSnapshot:
    return OpenSnapshot(version=version, open_ids=open_ids(tasks))


@dataclass(frozen=True)
class ViewItem:
    project: str
    task_id: str
    title: str
    owner: str
    owner_role: str
    next_action: str
    result: str
    stage: str
    round: int
    rev: int = 0
    evidence_refs: tuple[str, ...] = ()
    pending_decision: bool = False

    @classmethod
    def from_task(cls, task: TaskState) -> ViewItem:
        pending = task.result == "awaiting_user" or (
            task.pending_exception is not None
            and task.pending_exception.status == "pending"
        )
        return cls(
            project=task.project,
            task_id=task.task_id,
            title=task.title,
            owner=task.owner,
            owner_role=task.owner_role,
            next_action=task.next_action,
            result=task.result,
            stage=task.stage,
            round=task.current_round,
            rev=task.rev,
            evidence_refs=tuple(task.evidence_refs),
            pending_decision=pending,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "task_id": self.task_id,
            "title": self.title,
            "owner": self.owner,
            "owner_role": self.owner_role,
            "next_action": self.next_action,
            "result": self.result,
            "stage": self.stage,
            "round": self.round,
            "rev": self.rev,
            "evidence_refs": list(self.evidence_refs),
            "pending_decision": self.pending_decision,
        }


@dataclass
class ViewResult:
    items: tuple[ViewItem, ...] = ()
    total: int = 0
    page: int = 1
    page_size: int = 20
    search_hits: int = 0
    revalidation_required: bool = False
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [i.to_dict() for i in self.items],
            "total": self.total,
            "page": self.page,
            "page_size": self.page_size,
            "search_hits": self.search_hits,
            "revalidation_required": self.revalidation_required,
            "reason": self.reason,
        }


def _normalize_query(query: str | None) -> str | None:
    if query is None:
        return None
    q = query.strip().lower()
    return q or None


def _matches_query(task: TaskState, q: str) -> bool:
    haystack = " ".join(
        [
            task.task_id,
            task.title,
            task.owner,
            task.next_action,
            task.result,
            task.stage,
        ]
    ).lower()
    return q in haystack


class TaskViews:
    """Snapshot-consistent view facade over tasks and outcomes."""

    def __init__(
        self,
        tasks: Sequence[TaskState],
        *,
        outcomes: Sequence[OutcomeRecord] = (),
        notifications: Sequence[NotificationRecord] = (),
        open_set_version: int = 0,
    ) -> None:
        self.tasks: list[TaskState] = list(tasks)
        self.outcomes: list[OutcomeRecord] = list(outcomes)
        self.notification_records: list[NotificationRecord] = list(notifications)
        self.open_set_version = open_set_version

    def refresh(
        self,
        tasks: Sequence[TaskState],
        *,
        outcomes: Sequence[OutcomeRecord] | None = None,
        notifications: Sequence[NotificationRecord] | None = None,
        open_set_version: int | None = None,
    ) -> TaskViews:
        self.tasks = list(tasks)
        if outcomes is not None:
            self.outcomes = list(outcomes)
        if notifications is not None:
            self.notification_records = list(notifications)
        if open_set_version is not None:
            self.open_set_version = open_set_version
        return self

    def current_snapshot(self) -> OpenSnapshot:
        return OpenSnapshot(version=self.open_set_version, open_ids=open_ids(self.tasks))

    def _stale_reason(
        self,
        snapshot: OpenSnapshot | None,
        validate_current: bool,
    ) -> str | None:
        if not validate_current:
            return "cannot_validate_current_open_set"
        if snapshot is not None:
            cur = open_ids(self.tasks)
            if snapshot.version != self.open_set_version:
                return "stale_snapshot_version"
            if set(snapshot.open_ids) != set(cur):
                return "stale_snapshot_open_set"
        return None

    def _visible_open(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
    ) -> list[TaskState]:
        # Open-set filter happens FIRST, before permission/aggregation.
        tasks = open_tasks(self.tasks)
        if not project_allowed:
            return []
        return [t for t in tasks if t.project == viewer_project]

    # --- list / search / detail / count -------------------------------
    def list_tasks(
        self,
        viewer_project: str,
        *,
        viewer: str | None = None,
        project_allowed: bool = True,
        query: str | None = None,
        page: int = 1,
        page_size: int = 20,
        sort: str = "task_id",
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> ViewResult:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return ViewResult(
                items=(),
                total=0,
                page=page,
                page_size=page_size,
                search_hits=0,
                revalidation_required=True,
                reason=reason,
            )
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        q = _normalize_query(query)
        if q is not None:
            matched = [t for t in visible if _matches_query(t, q)]
        else:
            matched = list(visible)
        search_hits = len(matched)
        if viewer is not None:
            # "my" filtered list still starts from the open set; we keep all
            # open tasks for viewers with project access unless user filter is
            # requested through my_queue.
            pass
        sort_key = sort or "task_id"
        if sort_key == "owner":
            matched.sort(key=lambda t: (t.owner, t.task_id))
        elif sort_key == "result":
            matched.sort(key=lambda t: (t.result, t.task_id))
        elif sort_key == "stage":
            matched.sort(key=lambda t: (t.stage, t.task_id))
        else:
            matched.sort(key=lambda t: t.task_id)
        total = len(matched)
        page_no = max(1, int(page or 1))
        size = max(1, int(page_size or 20))
        start = (page_no - 1) * size
        items = tuple(ViewItem.from_task(t) for t in matched[start : start + size])
        return ViewResult(
            items=items,
            total=total,
            page=page_no,
            page_size=size,
            search_hits=search_hits,
        )

    def search_tasks(
        self,
        viewer_project: str,
        query: str,
        *,
        viewer: str | None = None,
        project_allowed: bool = True,
        page: int = 1,
        page_size: int = 20,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> ViewResult:
        return self.list_tasks(
            viewer_project,
            viewer=viewer,
            project_allowed=project_allowed,
            query=query,
            page=page,
            page_size=page_size,
            snapshot=snapshot,
            validate_current=validate_current,
        )

    def count(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        query: str | None = None,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> int:
        return self.list_tasks(
            viewer_project,
            project_allowed=project_allowed,
            query=query,
            page=1,
            page_size=1,
            snapshot=snapshot,
            validate_current=validate_current,
        ).total

    def detail(
        self,
        task_id: str,
        *,
        viewer_project: str,
        actor: Actor | None = None,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> ViewItem | None:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return None
        if actor is not None and actor.project != viewer_project:
            return None
        for task in open_tasks(self.tasks):
            if task.project == viewer_project and task.task_id == task_id and project_allowed:
                return ViewItem.from_task(task)
        return None

    # --- pending / reminders / notifications --------------------------
    def pending_decisions(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> ViewResult:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return ViewResult(revalidation_required=True, reason=reason)
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        pending = [
            t
            for t in visible
            if t.result == "awaiting_user"
            or (t.pending_exception is not None and t.pending_exception.status == "pending")
        ]
        pending.sort(key=lambda t: t.task_id)
        return ViewResult(
            items=tuple(ViewItem.from_task(t) for t in pending),
            total=len(pending),
            search_hits=len(pending),
        )

    def my_queue(
        self,
        viewer_project: str,
        viewer: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> ViewResult:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return ViewResult(revalidation_required=True, reason=reason)
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        mine = [
            t
            for t in visible
            if t.owner == viewer
            or t.owner_role == viewer
            or t.next_action in ("await-user-confirmation", "reapply-exception-request")
        ]
        mine.sort(key=lambda t: t.task_id)
        return ViewResult(
            items=tuple(ViewItem.from_task(t) for t in mine),
            total=len(mine),
            search_hits=len(mine),
        )

    def revoke_closed_notifications(self, viewer_project: str | None = None) -> int:
        cur = open_ids(self.tasks)
        revoked = 0
        for note in self.notification_records:
            if viewer_project is not None and note.project != viewer_project:
                continue
            key = f"{note.project}:{note.task_id}"
            if key not in cur and not note.revoked:
                note.revoked = True
                note.active = False
                revoked += 1
        return revoked

    def notifications(
        self,
        viewer_project: str,
        *,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> list[dict[str, Any]]:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return []
        self.revoke_closed_notifications(viewer_project)
        cur = open_ids(self.tasks)
        out: list[dict[str, Any]] = []
        for note in self.notification_records:
            if note.project != viewer_project:
                continue
            if not note.active or note.revoked:
                continue
            if f"{note.project}:{note.task_id}" not in cur:
                note.revoked = True
                note.active = False
                continue
            out.append(
                {
                    "notification_id": note.notification_id,
                    "task_id": note.task_id,
                    "message": note.message,
                }
            )
        return out

    def dequeue_notification(
        self,
        notification_id: str,
        *,
        viewer_project: str | None = None,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> dict[str, Any] | None:
        if self._stale_reason(snapshot, validate_current) is not None:
            return None
        note = next(
            (n for n in self.notification_records if n.notification_id == notification_id),
            None,
        )
        if note is None:
            return None
        if viewer_project is not None and note.project != viewer_project:
            return None
        if note.revoked or not note.active or note.dequeued:
            return None
        cur = open_ids(self.tasks)
        key = f"{note.project}:{note.task_id}"
        if key not in cur:
            note.revoked = True
            note.active = False
            note.dequeued = True
            return None
        note.dequeued = True
        note.active = False
        return {
            "notification_id": note.notification_id,
            "task_id": note.task_id,
            "message": note.message,
        }

    # --- recommendations / handoff / summary --------------------------
    def recommendations(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
    ) -> list[dict[str, Any]]:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return []
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        recs = [
            {
                "task_id": t.task_id,
                "title": t.title,
                "next_action": t.next_action,
                "owner": t.owner,
                "reason": f"open task ({t.result})",
            }
            for t in sorted(visible, key=lambda t: t.task_id)
        ]
        return recs

    def _closed_terms(self, viewer_project: str) -> tuple[str, ...]:
        terms: list[str] = []
        for t in self.tasks:
            if t.project != viewer_project:
                continue
            if not is_visible_open(t):
                if t.task_id:
                    terms.append(t.task_id)
                if t.title:
                    terms.append(t.title)
        return tuple(terms)

    def redact(self, text: str, viewer_project: str) -> str:
        return redact_closed_references(text, self._closed_terms(viewer_project))

    def customer_outcomes(self, viewer_project: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for outcome in self.outcomes:
            if outcome.project != viewer_project:
                continue
            out.append(
                {
                    "outcome_alias": outcome.alias,
                    "status": outcome.result,
                    "evidence_aliases": [
                        "artifact-alias-"
                        + hashlib.sha256(
                            f"{outcome.project}:{outcome.outcome_id}:{ev}".encode()
                        ).hexdigest()[:10]
                        for ev in outcome.evidence_refs
                    ],
                    "verified_at": outcome.verified_at.isoformat()
                    if outcome.verified_at
                    else None,
                    "evidence_available": outcome.evidence_available,
                    "note": None
                    if outcome.evidence_available
                    else "原件不可用，未重新验证",
                }
            )
        return out

    def _user_outcomes(self, viewer_project: str) -> list[dict[str, Any]]:
        closed_terms = self._closed_terms(viewer_project)
        out: list[dict[str, Any]] = []
        for outcome in self.outcomes:
            if outcome.project != viewer_project:
                continue
            title = redact_closed_references(outcome.title, closed_terms)
            out.append(
                {
                    "outcome_alias": outcome.alias,
                    "title": title,
                    "result": outcome.result,
                    "evidence_refs": list(outcome.evidence_refs),
                    "evidence_available": outcome.evidence_available,
                    "verified_at": outcome.verified_at.isoformat()
                    if outcome.verified_at
                    else None,
                    "note": None
                    if outcome.evidence_available
                    else "原件不可用，未重新验证",
                }
            )
        return out

    def _risks(
        self,
        viewer_project: str,
        *,
        audience: str = "user",
    ) -> list[dict[str, Any]]:
        risks: list[dict[str, Any]] = []
        closed_terms = self._closed_terms(viewer_project)
        for task in self.tasks:
            if task.project != viewer_project:
                continue
            if is_visible_open(task):
                if task.result == "awaiting_user" or (
                    task.pending_exception is not None
                    and task.pending_exception.status == "pending"
                ):
                    req = task.pending_exception
                    gap = req.loss if req is not None else "异常关闭待用户确认"
                    risk = {
                        "risk_alias": make_alias(viewer_project, task.task_id, "risk"),
                        "task_id": task.task_id,
                        "gap": gap,
                        "owner": task.owner,
                        "status": "awaiting_user_confirmation",
                    }
                    risks.append(risk)
            else:
                close = task.close
                if close is None:
                    continue
                if close.category == CloseCategory.ABNORMAL_USER_CONFIRMED.value:
                    gap = close.close_reason or "异常关闭缺口保留"
                    if audience == "customer":
                        gap = redact_closed_references(gap, closed_terms)
                        risks.append(
                            {
                                "risk_alias": make_alias(viewer_project, task.task_id, "risk"),
                                "gap": gap,
                                "owner": close.last_responsible,
                                "status": "retained_with_risk",
                            }
                        )
                    else:
                        gap = redact_closed_references(gap, closed_terms)
                        risks.append(
                            {
                                "risk_alias": make_alias(viewer_project, task.task_id, "risk"),
                                "gap": gap,
                                "owner": close.last_responsible,
                                "status": "retained_with_risk",
                            }
                        )
        return risks

    def handoff(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
        audience: str = "user",
    ) -> dict[str, Any]:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return {
                "open_tasks": [],
                "outcomes": [],
                "risks": [],
                "revalidation_required": True,
                "reason": reason,
            }
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        outcomes = (
            self.customer_outcomes(viewer_project)
            if audience == "customer"
            else self._user_outcomes(viewer_project)
        )
        return {
            "open_tasks": [ViewItem.from_task(t).to_dict() for t in sorted(visible, key=lambda t: t.task_id)],
            "outcomes": outcomes,
            "risks": self._risks(viewer_project, audience=audience),
        }

    def summary(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
        audience: str = "user",
    ) -> dict[str, Any]:
        reason = self._stale_reason(snapshot, validate_current)
        if reason is not None:
            return {
                "open_count": 0,
                "open_tasks": [],
                "pending_decisions": [],
                "outcomes": [],
                "risks": [],
                "revalidation_required": True,
                "reason": reason,
            }
        visible = self._visible_open(viewer_project, project_allowed=project_allowed)
        pending = [
            ViewItem.from_task(t).to_dict()
            for t in visible
            if t.result == "awaiting_user"
            or (t.pending_exception is not None and t.pending_exception.status == "pending")
        ]
        outcomes = (
            self.customer_outcomes(viewer_project)
            if audience == "customer"
            else self._user_outcomes(viewer_project)
        )
        return {
            "open_count": len(visible),
            "open_tasks": [
                ViewItem.from_task(t).to_dict()
                for t in sorted(visible, key=lambda t: t.task_id)
            ],
            "pending_decisions": pending,
            "outcomes": outcomes,
            "risks": self._risks(viewer_project, audience=audience),
            "revalidation_required": False,
            "reason": None,
        }

    def progress(
        self,
        viewer_project: str,
        *,
        project_allowed: bool = True,
        snapshot: OpenSnapshot | None = None,
        validate_current: bool = True,
        audience: str = "user",
    ) -> dict[str, Any]:
        return self.summary(
            viewer_project,
            project_allowed=project_allowed,
            snapshot=snapshot,
            validate_current=validate_current,
            audience=audience,
        )

    # --- internal audit ----------------------------------------------
    def internal_audit(self, actor: Actor) -> dict[str, Any]:
        if not actor.internal_audit:
            raise TaskFlowError(
                "DENIED",
                "internal audit requires an authorized internal actor",
                target=actor.subject,
                rule="internal_audit_authorized",
                alternative="close reasons, original ids, successor chains and confirmation proof are internal only",
            )
        tasks = [t for t in self.tasks if t.project == actor.project]
        closed: list[dict[str, Any]] = []
        for t in tasks:
            if is_visible_open(t):
                continue
            close = t.close
            successor_chain: list[str] = []
            seen: set[tuple[str, str]] = set()
            current: TaskState | None = t
            while current is not None and current.key() not in seen:
                seen.add(current.key())
                if current.successor:
                    succ_key = (current.successor_project or current.project, current.successor)
                    successor_chain.append(f"{succ_key[0]}:{succ_key[1]}")
                    current = next((x for x in tasks if x.key() == succ_key), None)
                else:
                    break
            closed.append(
                {
                    "project": t.project,
                    "task_id": t.task_id,
                    "title": t.title,
                    "open": False,
                    "result": t.result,
                    "close": close.to_dict() if close else None,
                    "close_reason": close.close_reason if close else None,
                    "successor_chain": successor_chain,
                    "pending_exception": t.pending_exception.to_dict()
                    if t.pending_exception
                    else None,
                    "exception_requests": [r.to_dict() for r in t.exception_requests],
                    "submissions": [s.to_dict() for s in t.submissions],
                    "evidence_refs": list(t.evidence_refs),
                }
            )
        return {
            "project": actor.project,
            "closed_tasks": closed,
            "outcomes": [
                o.to_dict() for o in self.outcomes if o.project == actor.project
            ],
        }


def redact_closed_references(text: str, closed_terms: Iterable[str]) -> str:
    if not text:
        return text
    redacted = text
    terms = sorted({t for t in closed_terms if t}, key=len, reverse=True)
    for term in terms:
        if term and term in redacted:
            redacted = redacted.replace(term, "[已关闭]")
    return redacted


def deidentify_receipt(
    receipt: Any,
    *,
    audience: str = "user",
    actor: Actor | None = None,
) -> dict[str, Any]:
    """Convert a Receipt into a user-facing (de-identified) or internal dict.

    Only an authorized internal actor (``audience='internal'`` and
    ``actor.internal_audit``) receives close reason, original task id,
    successor chain and confirmation proof.
    """
    data: Mapping[str, Any]
    if isinstance(receipt, Mapping):
        data = receipt
    elif hasattr(receipt, "to_dict"):
        data = receipt.to_dict()
    else:
        data = dict(receipt)
    if audience == "internal" and actor is not None and actor.internal_audit:
        return dict(data)
    if audience == "internal" and actor is None:
        # Fail closed: no actor means no internal authorization proof.
        pass
    project = str(data.get("project", ""))
    task_id = str(data.get("task_id", ""))
    status = str(data.get("status") or "")
    result = str(data.get("result") or status)
    alias = make_alias(project, task_id, result or status)
    op_id = data.get("operation_id")
    deid_op_id = (
        "op-"
        + hashlib.sha256(str(op_id).encode("utf-8")).hexdigest()[:12]
        if op_id is not None
        else None
    )
    return {
        "operation": data.get("operation"),
        "operation_id": deid_op_id,
        "status": status,
        "result": result,
        "open": bool(data.get("open", False)),
        "closed": bool(data.get("closed", False)),
        "replayed": bool(data.get("replayed", False)),
        "outcome_alias": alias,
        "next_owner": data.get("next_owner"),
        "next_action": data.get("next_action"),
        "escalated": bool(data.get("escalated", False)),
    }


def outcome_from_task(
    task: TaskState,
    *,
    evidence_available: bool = True,
    next_step: str | None = None,
) -> OutcomeRecord:
    alias = make_alias(task.project, task.task_id, task.result)
    return OutcomeRecord(
        outcome_id=f"outcome:{task.project}:{task.task_id}",
        alias=alias,
        project=task.project,
        task_id=task.task_id,
        title=task.title,
        result=task.result,
        evidence_refs=tuple(task.evidence_refs),
        evidence_available=evidence_available,
        verified_at=None,
        next_step=next_step,
    )
