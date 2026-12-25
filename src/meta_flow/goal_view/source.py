"""Source adapters: snapshot payloads, StateStore snapshots, TaskFlow and ArtifactStore.

All adapters are read-only and deterministic. They convert upstream public
outputs into the immutable :class:`ViewSource` consumed by GoalView.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .errors import CORRUPT_SNAPSHOT, INVALID_ARGUMENT, ViewError
from .models import (
    Acceptance,
    Capability,
    ConflictRecord,
    DecisionRecord,
    DependencyRecord,
    EvidenceItem,
    Goal,
    Increment,
    NotificationItem,
    OverdueRecord,
    Requirement,
    RightRecord,
    SpecRecord,
    TaskItem,
    TraceEntry,
    ViewSource,
)
from .util import as_str_tuple, canonical_json, digest_of, parse_time, utc_now

SNAPSHOT_SCHEMA = "meta-flow-goal-view/1"

_ARTIFACT_UNAVAILABLE_CODES = frozenset(
    {"MISSING", "NOT_CONFIGURED", "UNAVAILABLE", "TIMEOUT", "STATE_INVALID", "CONFIG_INVALID", "STALE"}
)

_LEGACY_AUTHORITY_KEYS = frozenset(
    {"leases", "tokens", "heartbeats", "events", "sessions", "credentials", "grants", "authority"}
)


# ---------------------------------------------------------------------------
# Snapshot payload (rebuild without history)
# ---------------------------------------------------------------------------


def build_snapshot_payload(source: ViewSource) -> dict[str, Any]:
    """Serialize the valid snapshot only: no leases, tokens, events or logs."""

    body = source.to_dict()
    body.pop("notifications", None)
    payload = {
        "schema": SNAPSHOT_SCHEMA,
        "project": source.project,
        "source": body,
        "generation": source.generation,
        "seq": source.seq,
        "asOf": source.as_of,
        "openSetVersion": source.open_set_version,
    }
    payload["digest"] = digest_of(payload)
    return payload


def verify_snapshot_payload(payload: Any, *, project: str | None = None) -> ViewSource:
    """Validate and load a snapshot payload. Corrupt or drifted payloads fail closed."""

    if not isinstance(payload, Mapping):
        raise ViewError(
            CORRUPT_SNAPSHOT,
            "快照格式无效，拒绝激活",
            obj="snapshot",
            rule="snapshot_mapping_required",
            alternative="从有效正文与有效快照重新导出后再重建",
        )
    schema = payload.get("schema")
    if schema != SNAPSHOT_SCHEMA:
        raise ViewError(
            CORRUPT_SNAPSHOT,
            f"未知快照模式：{schema!r}",
            obj="snapshot.schema",
            rule="snapshot_schema_unknown",
            alternative="使用当前版本导出的有效快照",
        )
    expected_digest = payload.get("digest")
    check_body = {key: value for key, value in payload.items() if key != "digest"}
    actual_digest = digest_of(check_body)
    if not expected_digest or str(expected_digest) != actual_digest:
        raise ViewError(
            CORRUPT_SNAPSHOT,
            "快照摘要不符，拒绝激活",
            obj="snapshot.digest",
            rule="snapshot_digest_mismatch",
            alternative="重新导出有效快照；禁止使用损坏或篡改的快照",
            details={"expected": expected_digest, "actual": actual_digest},
        )
    raw_source = payload.get("source")
    if not isinstance(raw_source, Mapping):
        raise ViewError(
            CORRUPT_SNAPSHOT,
            "快照缺少有效业务正文",
            obj="snapshot.source",
            rule="snapshot_source_missing",
            alternative="从有效正文与有效快照重新导出",
        )
    ignored = sorted(_LEGACY_AUTHORITY_KEYS.intersection(raw_source.keys()))
    source = ViewSource.from_dict(raw_source)
    if project is not None and source.project != project:
        raise ViewError(
            CORRUPT_SNAPSHOT,
            "快照项目绑定不一致，拒绝激活",
            obj="snapshot.project",
            rule="snapshot_project_mismatch",
            alternative="核对项目身份后重新导出有效快照",
            details={"expected": project, "actual": source.project},
        )
    if ignored:
        # Legacy authority material is explicitly not restored; rebuild starts
        # without execution rights and drops tokens/leases from old payloads.
        source = _source_without_legacy_authority(source)
    elif source.notifications:
        source = ViewSource(
            project=source.project,
            generation=source.generation,
            seq=source.seq,
            as_of=source.as_of,
            open_set_version=source.open_set_version,
            goals=source.goals,
            capabilities=source.capabilities,
            increments=source.increments,
            requirements=source.requirements,
            acceptances=source.acceptances,
            evidence=source.evidence,
            specs=source.specs,
            tasks=source.tasks,
            decisions=source.decisions,
            conflicts=source.conflicts,
            overdues=source.overdues,
            dependencies=source.dependencies,
            rights=source.rights,
            traces=source.traces,
            notifications=(),
            sources=dict(source.sources),
        )
    return source


def _source_without_legacy_authority(source: ViewSource) -> ViewSource:
    rights = tuple(
        RightRecord(
            right_id=item.right_id,
            task_id=item.task_id,
            state="unknown",
            owner_role=item.owner_role,
            holder="",
            next_action="重新核实唯一执行权",
            note="旧权利不随快照恢复",
            token="",
        )
        for item in source.rights
    )
    return ViewSource(
        project=source.project,
        generation=source.generation,
        seq=source.seq,
        as_of=source.as_of,
        open_set_version=source.open_set_version,
        goals=source.goals,
        capabilities=source.capabilities,
        increments=source.increments,
        requirements=source.requirements,
        acceptances=source.acceptances,
        evidence=source.evidence,
        specs=source.specs,
        tasks=source.tasks,
        decisions=source.decisions,
        conflicts=source.conflicts,
        overdues=source.overdues,
        dependencies=source.dependencies,
        rights=rights,
        traces=source.traces,
        notifications=(),
        sources=dict(source.sources),
    )


# ---------------------------------------------------------------------------
# StateStore snapshot adapter
# ---------------------------------------------------------------------------

_KIND_MODELS: dict[str, Any] = {
    "goal": Goal,
    "capability": Capability,
    "increment": Increment,
    "requirement": Requirement,
    "acceptance": Acceptance,
    "evidence": EvidenceItem,
    "spec": SpecRecord,
    "spec_record": SpecRecord,
    "task": TaskItem,
    "decision": DecisionRecord,
    "conflict": ConflictRecord,
    "overdue": OverdueRecord,
    "dependency": DependencyRecord,
    "right": RightRecord,
    "trace": TraceEntry,
    "trace_entry": TraceEntry,
    "notification": NotificationItem,
    "notification_item": NotificationItem,
}


def _row_identity(kind: str, row: Mapping[str, Any]) -> str:
    return str(row.get("id", ""))


def _normalize_row(kind: str, row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row.get("data") or {})
    row_id = _row_identity(kind, row)
    key_map = {
        "goal": "goalId",
        "capability": "capabilityId",
        "increment": "incrementId",
        "requirement": "requirementId",
        "acceptance": "acceptanceId",
        "evidence": "evidenceId",
        "spec": "specId",
        "spec_record": "specId",
        "task": "taskId",
        "decision": "decisionId",
        "conflict": "conflictId",
        "overdue": "overdueId",
        "dependency": "depId",
        "right": "rightId",
        "trace": "entryId",
        "trace_entry": "entryId",
        "notification": "eventId",
        "notification_item": "eventId",
    }
    id_key = key_map.get(kind, "id")
    if id_key and id_key not in data and row_id:
        data[id_key] = row_id
    if kind in {"spec", "spec_record"} and "version" not in data and "version" not in data:
        data["version"] = "v1"
    if kind in {"goal", "capability", "task"} and "project" not in data and row.get("project"):
        data["project"] = row.get("project")
    return data


def source_from_state_snapshot(
    state_snapshot: Mapping[str, Any],
    *,
    project: str,
    as_of: str | None = None,
    sources: Mapping[str, str] | None = None,
    extra: ViewSource | None = None,
) -> ViewSource:
    """Build a ViewSource from a real StateStore ``Snapshot`` dict (rows by kind)."""

    rows = list(state_snapshot.get("rows") or [])
    buckets: dict[str, list[Any]] = {kind: [] for kind in _KIND_MODELS}
    unknown_kinds: list[str] = []
    for row in rows:
        kind = str(row.get("kind", ""))
        if row.get("project") not in (None, "", project):
            raise ViewError(
                INVALID_ARGUMENT,
                "快照行属于其他项目，拒绝混入",
                obj=str(row.get("id", "")),
                rule="cross_project_row",
                alternative="仅加载当前项目的快照行",
                details={"expected": project, "actual": row.get("project")},
            )
        model = _KIND_MODELS.get(kind)
        if model is None:
            unknown_kinds.append(kind)
            continue
        data = _normalize_row(kind, row)
        buckets[kind].append(model.from_dict(data))
    goals = tuple(buckets["goal"])
    capabilities = tuple(buckets["capability"])
    increments = tuple(buckets["increment"])
    requirements = tuple(buckets["requirement"])
    acceptances = tuple(buckets["acceptance"])
    evidence = tuple(buckets["evidence"])
    specs = tuple(buckets["spec"]) + tuple(buckets["spec_record"])
    tasks = tuple(buckets["task"])
    decisions = tuple(buckets["decision"])
    conflicts = tuple(buckets["conflict"])
    overdues = tuple(buckets["overdue"])
    dependencies = tuple(buckets["dependency"])
    rights = tuple(buckets["right"])
    traces = tuple(buckets["trace"]) + tuple(buckets["trace_entry"])
    notifications = tuple(buckets["notification"]) + tuple(buckets["notification_item"])
    source = ViewSource(
        project=project,
        generation=int(state_snapshot.get("generation", 1)),
        seq=int(state_snapshot.get("seq", 0)),
        as_of=as_of or utc_now(),
        open_set_version=int(state_snapshot.get("seq", 0)) + 1 if state_snapshot.get("seq") else 1,
        goals=goals,
        capabilities=capabilities,
        increments=increments,
        requirements=requirements,
        acceptances=acceptances,
        evidence=evidence,
        specs=specs,
        tasks=tasks,
        decisions=decisions,
        conflicts=conflicts,
        overdues=overdues,
        dependencies=dependencies,
        rights=rights,
        traces=traces,
        notifications=notifications,
        sources=dict(sources or {}),
    )
    if extra is not None:
        source = merge_sources(source, extra)
    return source


def merge_sources(base: ViewSource, extra: ViewSource) -> ViewSource:
    """Merge additional domain records (keeps base snapshot watermark)."""

    def _merge(left: tuple[Any, ...], right: tuple[Any, ...], attr: str) -> tuple[Any, ...]:
        merged = {getattr(item, attr): item for item in left}
        for item in right:
            merged.setdefault(getattr(item, attr), item)
        return tuple(merged[key] for key in sorted(merged))

    return ViewSource(
        project=base.project,
        generation=base.generation,
        seq=base.seq,
        as_of=base.as_of or extra.as_of,
        open_set_version=base.open_set_version,
        goals=_merge(base.goals, extra.goals, "goal_id"),
        capabilities=_merge(base.capabilities, extra.capabilities, "capability_id"),
        increments=_merge(base.increments, extra.increments, "increment_id"),
        requirements=_merge(base.requirements, extra.requirements, "requirement_id"),
        acceptances=_merge(base.acceptances, extra.acceptances, "acceptance_id"),
        evidence=_merge(base.evidence, extra.evidence, "evidence_id"),
        specs=_merge(base.specs, extra.specs, "spec_id"),
        tasks=_merge(base.tasks, extra.tasks, "task_id"),
        decisions=_merge(base.decisions, extra.decisions, "decision_id"),
        conflicts=_merge(base.conflicts, extra.conflicts, "conflict_id"),
        overdues=_merge(base.overdues, extra.overdues, "overdue_id"),
        dependencies=_merge(base.dependencies, extra.dependencies, "dep_id"),
        rights=_merge(base.rights, extra.rights, "right_id"),
        traces=_merge(base.traces, extra.traces, "entry_id"),
        notifications=_merge(base.notifications, extra.notifications, "event_id"),
        sources={**base.sources, **extra.sources},
    )


# ---------------------------------------------------------------------------
# TaskFlow adapter (real upstream SP-04)
# ---------------------------------------------------------------------------


def tasks_from_task_flow(
    task_flow: Any,
    *,
    links: Mapping[str, Mapping[str, Any]] | None = None,
    required_inputs: Mapping[str, Iterable[Any]] | None = None,
    customer_visibility: Mapping[str, bool] | None = None,
    customer_summaries: Mapping[str, str] | None = None,
) -> tuple[TaskItem, ...]:
    tasks = list(task_flow.tasks())
    result: list[TaskItem] = []
    input_map = dict(required_inputs or {})
    for task in tasks:
        task_id = str(getattr(task, "task_id", ""))
        raw_inputs = []
        for item in input_map.get(task_id, ()) or ():
            if isinstance(item, Mapping):
                raw_inputs.append(item)
            else:
                raw_inputs.append(
                    {
                        "inputId": getattr(item, "input_id", str(item)),
                        "available": getattr(item, "available", True),
                        "required": getattr(item, "required", True),
                        "supplementOwner": getattr(item, "supplement_owner", "manager"),
                        "reverifyMethod": getattr(item, "reverify_method", "补齐后由负责人按当前门重新验证"),
                    }
                )
        from .models import RequiredInput

        normalized_inputs = tuple(
            item if isinstance(item, RequiredInput) else RequiredInput.from_dict(item)
            for item in raw_inputs
        )
        result.append(
            TaskItem.from_task_flow(
                task,
                links=links,
                required_inputs=normalized_inputs,
                customer_visible=bool((customer_visibility or {}).get(task_id, True)),
                customer_summary=str((customer_summaries or {}).get(task_id, "")),
            )
        )
    return tuple(sorted(result, key=lambda item: item.task_id))


def acceptances_from_task_flow_outcomes(
    task_flow: Any,
    *,
    links: Mapping[str, Mapping[str, Any]] | None = None,
    evidence_aliases: Mapping[str, str] | None = None,
) -> tuple[tuple[Acceptance, ...], tuple[EvidenceItem, ...]]:
    """Map TaskFlow OutcomeRecord public output to acceptance + evidence models."""

    acceptances: list[Acceptance] = []
    evidence: dict[str, EvidenceItem] = {}
    for outcome in task_flow.list_outcomes():
        raw = outcome.to_dict() if hasattr(outcome, "to_dict") else dict(outcome)
        task_id = str(raw.get("taskId", raw.get("task_id", "")))
        link = dict((links or {}).get(task_id, {}))
        refs = as_str_tuple(raw.get("evidenceRefs", raw.get("evidence_refs", ())))
        result = str(raw.get("result", "")).lower()
        if result not in {"accepted", "accepted_closed", "verified"} and not raw.get("verifiedAt"):
            continue
        available = bool(raw.get("evidenceAvailable", raw.get("evidence_available", True)))
        for ref in refs:
            evidence.setdefault(
                ref,
                EvidenceItem(
                    evidence_id=ref,
                    alias=(evidence_aliases or {}).get(ref, ""),
                    available=available,
                    verified=available,
                    supplier="maintainer",
                ),
            )
        acceptances.append(
            Acceptance(
                acceptance_id=str(raw.get("outcomeId", raw.get("outcome_id", task_id))),
                capability_id=str(link.get("capability_id", link.get("capabilityId", ""))),
                requirement_id=str(link.get("requirement_id", "")),
                decision="accepted",
                applicable_version=str(link.get("applicable_version", "v1")),
                effective=True,
                evidence_refs=refs,
                reverify_required=bool(link.get("reverify_required", False)),
                verified_at=raw.get("verifiedAt", raw.get("verified_at")),
                outcome_alias=str(raw.get("alias") or ""),
            )
        )
    return tuple(acceptances), tuple(sorted(evidence.values(), key=lambda item: item.evidence_id))


# ---------------------------------------------------------------------------
# ArtifactStore adapter (real upstream SP-02)
# ---------------------------------------------------------------------------


def evidence_from_artifact_store(
    artifact_store: Any,
    evidence_ids: Iterable[str],
    *,
    aliases: Mapping[str, str] | None = None,
    summaries: Mapping[str, str] | None = None,
    redacted_summaries: Mapping[str, str] | None = None,
    suppliers: Mapping[str, str] | None = None,
    actor: str | None = None,
    purpose: str | None = None,
) -> tuple[EvidenceItem, ...]:
    """Read evidence availability from a real ArtifactStore without copying bytes."""

    items: list[EvidenceItem] = []
    for evidence_id in sorted({str(e) for e in evidence_ids if str(e)}):
        alias = (aliases or {}).get(evidence_id, "")
        summary = (summaries or {}).get(evidence_id, "")
        redacted = (redacted_summaries or {}).get(evidence_id, summary)
        supplier = (suppliers or {}).get(evidence_id, "maintainer")
        try:
            state = artifact_store.evidence_state(evidence_id, actor=actor, purpose=purpose)
        except Exception as exc:  # upstream ArtifactError
            code = str(getattr(exc, "code", ""))
            if code in _ARTIFACT_UNAVAILABLE_CODES:
                items.append(
                    EvidenceItem(
                        evidence_id=evidence_id,
                        alias=alias,
                        available=False,
                        verified=False,
                        summary=summary,
                        redacted_summary=redacted,
                        supplier=supplier,
                        verification_reason=code or "unavailable",
                    )
                )
                continue
            raise
        metadata = dict(state.get("metadata") or {})
        verified = bool(state.get("verified", state.get("status") == "verified"))
        items.append(
            EvidenceItem(
                evidence_id=evidence_id,
                alias=alias,
                digest=str(metadata.get("digest", "")),
                available=verified,
                verified=verified,
                summary=summary or str(metadata.get("summary", "")),
                redacted_summary=redacted or str(metadata.get("summary", "")),
                media=str(metadata.get("media", "")),
                supplier=supplier,
                verification_reason=state.get("verificationReason"),
            )
        )
    return tuple(items)


def coerce_time(value: Any) -> str:
    parsed = parse_time(value)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else ""


def canonical_source_key(value: Mapping[str, Any]) -> str:
    return canonical_json(dict(sorted((str(k), str(v)) for k, v in value.items())))
