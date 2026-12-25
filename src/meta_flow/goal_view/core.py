"""Core state management for GoalView: snapshots, rebuild and upstream adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from .errors import INVALID_ARGUMENT, ViewError
from .models import (
    NotificationItem,
    Viewer,
    ViewSnapshot,
    ViewSource,
)
from .progress import evaluate_source
from .projections import normalize_kind, requirement_change_summary
from .render import task_customer_visible
from .source import (
    acceptances_from_task_flow_outcomes,
    build_snapshot_payload,
    evidence_from_artifact_store,
    merge_sources,
    source_from_state_snapshot,
    tasks_from_task_flow,
)
from .util import digest_of, utc_now

GENERATOR_VERSION = "goal-view/1.5.0/1"


class CoreMixin:
    """State, snapshot registry, caches and upstream adapters."""

    project: str
    generator_version: str
    _source: ViewSource
    _current: ViewSnapshot
    _snapshots: dict[str, tuple[ViewSnapshot, ViewSource]]
    _snapshot_order: list[str]
    _notifications: dict[str, NotificationItem]
    _read_cache: dict[str, dict[str, Any]]
    _projection_cache: dict[str, dict[str, Any]]
    _decide_receipts: dict[str, tuple[str, dict[str, Any]]]
    _notify_receipts: dict[str, tuple[str, dict[str, Any]]]
    _clock: Callable[[], str]

    def _init_core(
        self,
        project: str,
        source: ViewSource | None,
        *,
        generator_version: str = GENERATOR_VERSION,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        if not isinstance(project, str) or not project.strip():
            raise ViewError(
                INVALID_ARGUMENT,
                "缺少项目 ID",
                obj="project",
                rule="project_required",
                alternative="传入当前项目 ID 后重试",
            )
        if source is None:
            source = ViewSource(project=project, generation=1, seq=0, as_of=clock(), open_set_version=1)
        if source.project != project:
            raise ViewError(
                INVALID_ARGUMENT,
                "数据源项目与视图项目不一致",
                obj=str(source.project),
                rule="project_mismatch",
                alternative="仅使用当前项目的数据源",
                details={"expected": project, "actual": source.project},
            )
        self.project = project
        self.generator_version = generator_version
        self._clock = clock
        self._snapshots = {}
        self._snapshot_order = []
        self._read_cache = {}
        self._projection_cache = {}
        self._decide_receipts = {}
        self._notify_receipts = {}
        normalized = replace(source, as_of=source.as_of or clock())
        self._source = normalized
        self._current = self._make_snapshot(normalized)
        self._register_snapshot(self._current, normalized)
        self._notifications = {item.event_id: item for item in normalized.notifications}

    # -- snapshots ---------------------------------------------------------

    @staticmethod
    def _business_payload(source: ViewSource) -> dict[str, Any]:
        data = source.to_dict()
        data.pop("notifications", None)
        return data

    def _make_snapshot(self, source: ViewSource) -> ViewSnapshot:
        digest = digest_of(self._business_payload(source))
        snapshot_id = f"snap-{source.generation}-{source.seq}-{digest[:12]}"
        return ViewSnapshot(
            generation=source.generation,
            seq=source.seq,
            as_of=source.as_of,
            open_set_version=source.open_set_version,
            snapshot_id=snapshot_id,
            digest=digest,
        )

    def _register_snapshot(self, snapshot: ViewSnapshot, source: ViewSource) -> None:
        self._snapshots[snapshot.snapshot_id] = (snapshot, source)
        if snapshot.snapshot_id not in self._snapshot_order:
            self._snapshot_order.append(snapshot.snapshot_id)

    def current_snapshot(self) -> ViewSnapshot:
        return self._current

    def snapshots(self) -> list[dict[str, Any]]:
        return [self._snapshots[sid][0].to_dict() for sid in self._snapshot_order]

    def snapshot_source(self, snapshot_id: str) -> ViewSource | None:
        entry = self._snapshots.get(snapshot_id)
        return entry[1] if entry else None

    def snapshot_entry(self, snapshot_id: str) -> tuple[ViewSnapshot, ViewSource] | None:
        return self._snapshots.get(snapshot_id)

    # -- source updates ----------------------------------------------------

    def _install_source(self, new_source: ViewSource, *, as_of: str | None = None) -> ViewSnapshot:
        if new_source.project != self.project:
            raise ViewError(
                INVALID_ARGUMENT,
                "数据源项目与视图项目不一致",
                obj=str(new_source.project),
                rule="project_mismatch",
                alternative="仅使用当前项目的数据源",
                details={"expected": self.project, "actual": new_source.project},
            )
        current = self._source
        # Preserve outstanding S08 impacts in the effective business facts.
        # A new substantive edit always wins over an earlier assessment.
        changed = set(requirement_change_summary(current, new_source)["substantive"])
        pending = {req.requirement_id for req in current.requirements if req.pending_reassessment}
        requirements = tuple(
            replace(req, pending_reassessment=True)
            if req.requirement_id in changed
            or (req.requirement_id in pending and req.pending_reassessment is not False)
            else req
            for req in new_source.requirements
        )
        open_changed = new_source.open_task_ids() != current.open_task_ids()
        seq = new_source.seq if new_source.seq > current.seq else current.seq + 1
        generation = max(new_source.generation, current.generation)
        if open_changed:
            open_set_version = (
                new_source.open_set_version
                if new_source.open_set_version > current.open_set_version
                else current.open_set_version + 1
            )
        else:
            open_set_version = max(new_source.open_set_version, current.open_set_version)
        timestamp = as_of or new_source.as_of or self._clock()
        notifications = self._merge_notifications(new_source.notifications)
        installed = replace(
            new_source,
            requirements=requirements,
            generation=generation,
            seq=seq,
            as_of=timestamp,
            open_set_version=open_set_version,
            notifications=notifications,
        )
        self._source = installed
        self._current = self._make_snapshot(installed)
        self._register_snapshot(self._current, installed)
        self._notifications = {item.event_id: item for item in notifications}
        self._read_cache.clear()
        self._projection_cache.clear()
        self._sync_notifications()
        return self._current

    def _merge_notifications(
        self, incoming: Iterable[NotificationItem]
    ) -> tuple[NotificationItem, ...]:
        """Merge source notifications while preserving terminal delivery state.

        Once an event+audience has been delivered/suppressed/revoked, a later
        source update carrying the original notification row must not reset
        dequeued/revoked flags and cause duplicate delivery.
        """

        merged: dict[str, NotificationItem] = {}
        for item in incoming:
            previous = self._notifications.get(item.event_id)
            if previous is not None:
                item = replace(
                    item,
                    dequeued=item.dequeued or previous.dequeued,
                    revoked=item.revoked or previous.revoked,
                )
            merged[item.event_id] = item
        for event_id, previous in self._notifications.items():
            if event_id not in merged and (previous.dequeued or previous.revoked):
                merged[event_id] = previous
        return tuple(merged[event_id] for event_id in sorted(merged))

    def apply_source(self, source: ViewSource, *, as_of: str | None = None) -> ViewSnapshot:
        """Install an updated business source; caches invalidate and open set is re-checked."""

        if source.project != self.project:
            raise ViewError(
                INVALID_ARGUMENT,
                "数据源项目与视图项目不一致",
                obj=str(source.project),
                rule="project_mismatch",
                alternative="仅使用当前项目的数据源",
            )
        decisions = source.decisions if source.decisions else self._source.decisions
        notifications = source.notifications if source.notifications else tuple(self._notifications.values())
        merged = replace(source, decisions=decisions, notifications=notifications)
        return self._install_source(merged, as_of=as_of)

    ApplySource = apply_source

    def ApplyTaskFlow(
        self,
        task_flow: Any,
        *,
        links: Mapping[str, Mapping[str, Any]] | None = None,
        required_inputs: Mapping[str, Iterable[Any]] | None = None,
        customer_visibility: Mapping[str, bool] | None = None,
        customer_summaries: Mapping[str, str] | None = None,
        evidence_aliases: Mapping[str, str] | None = None,
        as_of: str | None = None,
    ) -> ViewSnapshot:
        """Sync tasks and accepted outcomes from a real TaskFlow (SP-04)."""

        tasks = tasks_from_task_flow(
            task_flow,
            links=links,
            required_inputs=required_inputs,
            customer_visibility=customer_visibility,
            customer_summaries=customer_summaries,
        )
        acceptances, evidence = acceptances_from_task_flow_outcomes(
            task_flow, links=links, evidence_aliases=evidence_aliases
        )
        evidence_map = {item.evidence_id: item for item in evidence}
        for item in self._source.evidence:
            evidence_map.setdefault(item.evidence_id, item)
        acceptance_map = {item.acceptance_id: item for item in acceptances}
        for item in self._source.acceptances:
            acceptance_map.setdefault(item.acceptance_id, item)
        task_ids = {task.task_id for task in tasks}
        active_notifications = tuple(
            item for item in self._notifications.values() if not item.task_id or item.task_id in task_ids
        )
        if not active_notifications:
            active_notifications = self._source.notifications
        notifications = self._merge_notifications(active_notifications)
        self._notifications = {item.event_id: item for item in notifications}
        merged = merge_sources(
            self._source,
            ViewSource(
                project=self.project,
                tasks=tasks,
                acceptances=tuple(acceptance_map[key] for key in sorted(acceptance_map)),
                evidence=tuple(evidence_map[key] for key in sorted(evidence_map)),
            ),
        )
        merged = replace(merged, tasks=tasks, notifications=notifications)
        return self._install_source(merged, as_of=as_of)

    apply_task_flow = ApplyTaskFlow

    def ApplyStateSnapshot(
        self,
        state_snapshot: Mapping[str, Any],
        *,
        sources: Mapping[str, str] | None = None,
        as_of: str | None = None,
        extra: ViewSource | None = None,
    ) -> ViewSnapshot:
        """Sync domain rows from a real StateStore Snapshot dict (SP-01)."""

        if str(state_snapshot.get("project", self.project)) not in {"", self.project}:
            raise ViewError(
                INVALID_ARGUMENT,
                "快照属于其他项目，拒绝混入",
                obj=str(state_snapshot.get("project")),
                rule="cross_project_snapshot",
                alternative="仅加载当前项目的快照",
            )
        incoming = source_from_state_snapshot(
            state_snapshot,
            project=self.project,
            as_of=as_of or self._source.as_of or self._clock(),
            sources=sources,
            extra=extra,
        )
        merged = merge_sources(self._source, incoming)
        # Incoming rows replace existing records with the same stable IDs.
        merged = _overlay_records(incoming, merged)
        return self._install_source(merged, as_of=as_of)

    apply_state_snapshot = ApplyStateSnapshot

    def AddEvidenceFromArtifactStore(
        self,
        artifact_store: Any,
        evidence_ids: Iterable[str],
        *,
        aliases: Mapping[str, str] | None = None,
        summaries: Mapping[str, str] | None = None,
        redacted_summaries: Mapping[str, str] | None = None,
        suppliers: Mapping[str, str] | None = None,
        actor: str | None = None,
        purpose: str | None = None,
        as_of: str | None = None,
    ) -> ViewSnapshot:
        """Load evidence availability from a real ArtifactStore (SP-02)."""

        items = evidence_from_artifact_store(
            artifact_store,
            evidence_ids,
            aliases=aliases,
            summaries=summaries,
            redacted_summaries=redacted_summaries,
            suppliers=suppliers,
            actor=actor,
            purpose=purpose,
        )
        evidence_map = {item.evidence_id: item for item in self._source.evidence}
        for item in items:
            evidence_map[item.evidence_id] = item
        new_source = replace(
            self._source,
            evidence=tuple(evidence_map[key] for key in sorted(evidence_map)),
        )
        return self._install_source(new_source, as_of=as_of)

    add_evidence_from_artifact_store = AddEvidenceFromArtifactStore

    # -- payloads ----------------------------------------------------------

    def export_snapshot(self) -> dict[str, Any]:
        return build_snapshot_payload(self._source)

    ExportSnapshot = export_snapshot

    def snapshot_digest(self) -> str:
        return str(self.export_snapshot()["digest"])

    def ClearReadCache(self) -> None:
        self._read_cache.clear()

    def ClearProjectionCache(self) -> None:
        self._projection_cache.clear()

    clear_projection_cache = ClearProjectionCache

    def InvalidateProjections(self, kind: str | None = None) -> int:
        if kind is None:
            removed = len(self._projection_cache)
            self._projection_cache.clear()
            return removed
        normalized = normalize_kind(kind)
        removed = 0
        for key in list(self._projection_cache):
            if self._projection_cache[key].get("kind") == normalized:
                removed += 1
                del self._projection_cache[key]
        return removed

    invalidate_projections = InvalidateProjections

    # -- notifications bookkeeping ----------------------------------------

    def _progress(self, source: ViewSource | None = None) -> dict[str, Any]:
        return evaluate_source(source or self._source)

    def _notification_visible(self, item: NotificationItem, audience: str) -> bool:
        if item.project != self.project or not item.addressed_to(audience):
            return False
        if audience != "customer":
            return True
        if not (item.customer_message or "").strip():
            return False
        if item.task_id:
            task = self._source.task_map().get(item.task_id)
            if task is None or not task.is_open() or not task_customer_visible(task):
                return False
        if item.decision_id:
            decision = self._source.decision_map().get(item.decision_id)
            if not decision or not decision.customer_visible or not decision.audience_visible:
                return False
        return True

    def _notification_status(self, item: NotificationItem, *, progress: dict[str, Any] | None = None) -> str:
        """Re-check current open status of a queued notification target."""

        if not item.active:
            return "inactive"
        if item.project != self.project:
            return "missing"
        source = self._source
        if item.task_id:
            task = source.task_map().get(item.task_id)
            if task is None:
                return "missing"
            if not task.is_open():
                return "closed"
            return "revoked" if item.revoked else "open"
        if item.decision_id:
            decision = source.decision_map().get(item.decision_id)
            if decision is None:
                return "missing"
            if decision.closed:
                return "closed"
            if decision.status == "decided":
                return "resolved"
            return "revoked" if item.revoked else "open"
        if item.kind == "evidence_gap":
            progress = progress or self._progress()
            for gap in progress["gaps"]:
                if gap["type"] == "missing_evidence" and (
                    not item.capability_id or gap["capability_id"] == item.capability_id
                ):
                    return "revoked" if item.revoked else "open"
            return "resolved"
        if item.capability_id:
            cap = source.capability_map().get(item.capability_id)
            if cap is None:
                return "missing"
        if item.revoked:
            return "revoked"
        return "open"

    def _sync_notifications(self) -> None:
        progress = None
        for event_id, item in list(self._notifications.items()):
            if item.revoked:
                continue
            status = self._notification_status(item, progress=progress)
            if status in {"closed", "resolved", "missing", "inactive"}:
                self._notifications[event_id] = replace(item, revoked=True)

    def reminders_state(self, viewer: Viewer, audience: str) -> list[NotificationItem]:
        result = []
        progress = None
        for event_id in sorted(self._notifications):
            item = self._notifications[event_id]
            if item.dequeued:
                continue
            if not self._notification_visible(item, audience):
                continue
            status = self._notification_status(item, progress=progress)
            if status != "open":
                continue
            result.append(item)
        return result


def _overlay_records(incoming: ViewSource, base: ViewSource) -> ViewSource:
    """Overlay incoming rows over base rows; incoming wins on stable ID collisions."""

    def _merge(attr: str, key: str, incoming_items: tuple[Any, ...], base_items: tuple[Any, ...]) -> tuple[Any, ...]:
        merged = {getattr(item, key): item for item in base_items}
        for item in incoming_items:
            merged[getattr(item, key)] = item
        return tuple(merged[name] for name in sorted(merged))

    return ViewSource(
        project=incoming.project,
        generation=max(incoming.generation, base.generation),
        seq=max(incoming.seq, base.seq),
        as_of=incoming.as_of or base.as_of,
        open_set_version=incoming.open_set_version,
        goals=_merge("goals", "goal_id", incoming.goals, base.goals),
        capabilities=_merge("capabilities", "capability_id", incoming.capabilities, base.capabilities),
        increments=_merge("increments", "increment_id", incoming.increments, base.increments),
        requirements=_merge("requirements", "requirement_id", incoming.requirements, base.requirements),
        acceptances=_merge("acceptances", "acceptance_id", incoming.acceptances, base.acceptances),
        evidence=_merge("evidence", "evidence_id", incoming.evidence, base.evidence),
        specs=_merge("specs", "spec_id", incoming.specs, base.specs),
        tasks=_merge("tasks", "task_id", incoming.tasks, base.tasks),
        decisions=_merge("decisions", "decision_id", incoming.decisions, base.decisions),
        conflicts=_merge("conflicts", "conflict_id", incoming.conflicts, base.conflicts),
        overdues=_merge("overdues", "overdue_id", incoming.overdues, base.overdues),
        dependencies=_merge("dependencies", "dep_id", incoming.dependencies, base.dependencies),
        rights=_merge("rights", "right_id", incoming.rights, base.rights),
        traces=_merge("traces", "entry_id", incoming.traces, base.traces),
        notifications=_merge("notifications", "event_id", incoming.notifications, base.notifications),
        sources={**base.sources, **incoming.sources},
    )
