"""Read-side queries: ReadViews, ReadSummary, Search, GetItem, Recommend etc."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .access import (
    decode_cursor,
    encode_cursor,
    filter_decisions,
    filter_gaps,
    filter_goals,
    filter_open_items,
    normalize_filter,
    resolve_viewer,
    strip_evidence_fields,
    strip_task_references,
    strip_technical_fields,
    validate_watermark,
)
from .errors import DENIED, INVALID_ARGUMENT, ViewError
from .models import (
    CAP_DECISIONS,
    CAP_EVIDENCE,
    CAP_GAPS,
    CAP_GOALS,
    CAP_NOTIFY,
    CAP_OPEN_ITEMS,
    CAP_READ,
    CAP_TECHNICAL,
    Viewer,
    ViewSnapshot,
)
from .progress import evaluate_source
from .render import (
    goal_visible,
    next_owner,
    render_decisions,
    render_gap,
    render_goal_entry,
    render_open_items,
    role_label,
)
from .util import deep_copy_json, digest_of

DEFAULT_PAGE_SIZE = 20


class ReadMixin:
    """Read-only user views built on the same fixed snapshot."""

    def _visible_context(
        self,
        viewer: Viewer,
        audience: str,
        source: Any,
        *,
        online: bool,
    ) -> dict[str, Any]:
        progress = evaluate_source(source)
        caps = viewer.capabilities
        customer = audience == "customer"
        technical = CAP_TECHNICAL in caps
        visible_goal_ids = {goal.goal_id for goal in source.goals if goal_visible(goal, audience)}
        goals: list[dict[str, Any]] = []
        if CAP_GOALS in caps:
            for goal in sorted(source.goals, key=lambda item: item.goal_id):
                if not goal_visible(goal, audience):
                    continue
                result = progress["goals"].get(goal.goal_id)
                if result is None:
                    continue
                goals.append(
                    render_goal_entry(
                        result, goal, source=source, progress=progress, audience=audience, viewer=viewer
                    )
                )
        gaps: list[dict[str, Any]] = []
        if CAP_GAPS in caps:
            for gap in progress["gaps"]:
                if gap["goal_id"] and gap["goal_id"] not in visible_goal_ids:
                    continue
                gaps.append(render_gap(gap, audience=audience))
        open_items: list[dict[str, Any]] = []
        if CAP_OPEN_ITEMS in caps and online:
            open_items = render_open_items(source, progress, audience=audience, viewer=viewer, online=online)
            # Open-set intersection: only tasks proven open in this snapshot and visible to the audience.
            open_ids = source.open_task_ids()
            filtered_items = []
            for item in open_items:
                if item.get("kind") == "task" and item.get("itemId") not in open_ids:
                    continue
                filtered_items.append(item)
            open_items = filtered_items
        decisions: list[dict[str, Any]] = []
        if CAP_DECISIONS in caps:
            decisions = render_decisions(source, progress, audience=audience, viewer=viewer, online=online)
        if CAP_EVIDENCE not in caps:
            goals = strip_evidence_fields(goals)
            gaps = strip_evidence_fields(gaps)
            open_items = strip_evidence_fields(open_items)
            decisions = strip_evidence_fields(decisions)
        if customer or not technical:
            goals = strip_technical_fields(goals)
            gaps = strip_technical_fields(gaps)
            open_items = strip_technical_fields(open_items)
            decisions = strip_technical_fields(decisions)
        if not online:
            goals = strip_task_references(goals)
            gaps = strip_task_references(gaps)
            open_items = strip_task_references(open_items)
            decisions = strip_task_references(decisions)
        return {
            "progress": progress,
            "goals": goals,
            "gaps": gaps,
            "openItems": open_items,
            "decisions": decisions,
        }

    @staticmethod
    def _collect_aliases(*sections: Any) -> list[str]:
        found: set[str] = set()

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "evidenceAliases" and isinstance(item, list):
                        found.update(str(entry) for entry in item if str(entry))
                    else:
                        walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        for section in sections:
            walk(section)
        return sorted(found)

    def _read_viewer(
        self, project: str, audience: str, viewer: Viewer | None, required: tuple[str, ...]
    ) -> Viewer:
        if project != self.project:
            raise ViewError(
                DENIED,
                "请求项目与视图绑定不一致",
                obj="project",
                rule="project_boundary",
                alternative="使用对应项目的视图实例",
            )
        return resolve_viewer(self.project, audience, viewer, required_capabilities=required)

    def _prepare(
        self,
        project: str,
        audience: str,
        *,
        viewer: Viewer | None,
        snapshot: Any,
        filter: Any,
        online: bool,
        required_capabilities: tuple[str, ...] = (CAP_READ,),
    ) -> dict[str, Any]:
        resolved = self._read_viewer(project, audience, viewer, required_capabilities)
        current = validate_watermark(snapshot, self.current_snapshot())
        normal = normalize_filter(filter)
        context = self._visible_context(resolved, audience, self._source, online=online)
        return {
            "viewer": resolved,
            "current": current,
            "filter": normal,
            "context": context,
            "online": online,
        }

    @staticmethod
    def _freshness(current: ViewSnapshot, online: bool) -> dict[str, Any]:
        return {
            "state": "fresh" if online else "offline",
            "online": bool(online),
            "provenOpen": bool(online),
            "openSetVersion": current.open_set_version,
            "asOf": current.as_of,
        }

    def _pagination(
        self,
        filtered_items: list[dict[str, Any]],
        *,
        filter_norm: Mapping[str, Any],
        cursor: Any,
        current: ViewSnapshot,
    ) -> dict[str, Any]:
        cursor_filter = {key: value for key, value in filter_norm.items() if key not in {"page", "page_size"}}
        page_size = int(filter_norm.get("page_size", DEFAULT_PAGE_SIZE))
        if cursor is not None:
            offset = decode_cursor(cursor, snapshot=current, filter_norm=cursor_filter)
        else:
            page = int(filter_norm.get("page", 1))
            offset = (page - 1) * page_size
        total = len(filtered_items)
        page_items = filtered_items[offset : offset + page_size]
        next_cursor = None
        if offset + page_size < total:
            next_cursor = encode_cursor(snapshot=current, filter_norm=cursor_filter, offset=offset + page_size)
        return {
            "items": page_items,
            "page": {
                "offset": offset,
                "pageSize": page_size,
                "total": total,
                "hasMore": offset + page_size < total,
                "nextCursor": next_cursor,
            },
            "cursor": next_cursor,
            "total": total,
        }

    @staticmethod
    def _my_queue(
        items: list[dict[str, Any]], viewer: Viewer, audience: str
    ) -> list[dict[str, Any]]:
        matched = []
        for item in items:
            if audience == "customer":
                role = str(item.get("responsibleRole", ""))
                if role and (role == viewer.role or role == viewer.subject or role == role_label(viewer.role)):
                    matched.append(item)
                continue
            owners = {
                str(item.get("owner", "")),
                str(item.get("ownerRole", "")),
                str(item.get("ownerLabel", "")),
                role_label(str(item.get("ownerRole", ""))),
            }
            if viewer.subject in owners or viewer.role in owners or role_label(viewer.role) in owners:
                matched.append(item)
        return matched

    def _build_envelope(
        self,
        *,
        project: str,
        audience: str,
        viewer: Viewer,
        current: ViewSnapshot,
        filter_norm: dict[str, Any],
        filtered_items: list[dict[str, Any]],
        filtered_goals: list[dict[str, Any]],
        filtered_gaps: list[dict[str, Any]],
        filtered_decisions: list[dict[str, Any]],
        page_block: dict[str, Any],
        online: bool,
        next_cursor: str | None,
    ) -> dict[str, Any]:
        freshness = self._freshness(current, online)
        aliases = (
            self._collect_aliases(filtered_goals, filtered_items, filtered_gaps, filtered_decisions)
            if CAP_EVIDENCE in viewer.capabilities
            else []
        )
        my_items = self._my_queue(filtered_items, viewer, audience)
        owner = next_owner(filtered_items, filtered_gaps, filtered_decisions, audience=audience)
        outcomes: list[dict[str, Any]] = []
        for goal in filtered_goals:
            outcomes.extend(goal.get("outcomes", []))
        progress_view = {
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": freshness,
            "goals": filtered_goals,
            "gaps": filtered_gaps,
            "outcomes": outcomes,
            "nextOwner": owner,
            "evidenceAliases": aliases,
        }
        queue_view = {
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": freshness,
            "viewer": viewer.subject,
            "viewerRole": viewer.role,
            "items": my_items,
            "total": len(my_items),
        }
        design_view = {
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": freshness,
            "decisions": filtered_decisions,
            "gaps": filtered_gaps,
            "nextOwner": owner,
            "evidenceAliases": aliases,
        }
        return {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": freshness,
            "goals": filtered_goals,
            "openItems": page_block["items"],
            "decisions": filtered_decisions,
            "gaps": filtered_gaps,
            "nextOwner": owner,
            "evidenceAliases": aliases,
            "views": {
                "progress": progress_view,
                "myQueue": queue_view,
                "designDecisions": design_view,
            },
            "page": page_block["page"],
            "cursor": next_cursor,
            "filtered": bool(filter_norm),
        }

    def ReadViews(
        self,
        project: str,
        audience: str,
        snapshot: Any = None,
        filter: Any = None,
        cursor: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        prepared = self._prepare(
            project,
            audience,
            viewer=viewer,
            snapshot=snapshot,
            filter=filter,
            online=online,
        )
        viewer_obj: Viewer = prepared["viewer"]
        current: ViewSnapshot = prepared["current"]
        normal: dict[str, Any] = prepared["filter"]
        context = prepared["context"]
        cache_key = digest_of(
            {
                "kind": "read_views",
                "snapshotId": current.snapshot_id,
                "audience": audience,
                "viewer": viewer_obj.to_dict(),
                "online": bool(online),
                "filter": normal,
                "cursor": cursor,
            }
        )
        cached = self._read_cache.get(cache_key)
        if cached is not None:
            return deep_copy_json(cached)
        filtered_items = filter_open_items(context["openItems"], normal)
        filtered_goals = filter_goals(context["goals"], normal)
        filtered_gaps = filter_gaps(context["gaps"], normal, audience=audience)
        filtered_decisions = filter_decisions(context["decisions"], normal, audience=audience)
        page_block = self._pagination(filtered_items, filter_norm=normal, cursor=cursor, current=current)
        envelope = self._build_envelope(
            project=project,
            audience=audience,
            viewer=viewer_obj,
            current=current,
            filter_norm=normal,
            filtered_items=filtered_items,
            filtered_goals=filtered_goals,
            filtered_gaps=filtered_gaps,
            filtered_decisions=filtered_decisions,
            page_block=page_block,
            online=online,
            next_cursor=page_block["cursor"],
        )
        envelope["page"] = page_block["page"]
        self._read_cache[cache_key] = deep_copy_json(envelope)
        return envelope

    read_views = ReadViews

    def ReadSummary(
        self,
        project: str,
        audience: str,
        snapshot: Any = None,
        filter: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        prepared = self._prepare(
            project, audience, viewer=viewer, snapshot=snapshot, filter=filter, online=online
        )
        viewer_obj: Viewer = prepared["viewer"]
        current: ViewSnapshot = prepared["current"]
        normal: dict[str, Any] = prepared["filter"]
        context = prepared["context"]
        filtered_items = filter_open_items(context["openItems"], normal)
        filtered_goals = filter_goals(context["goals"], normal)
        filtered_gaps = filter_gaps(context["gaps"], normal, audience=audience)
        filtered_decisions = filter_decisions(context["decisions"], normal, audience=audience)
        by_kind: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for item in filtered_items:
            kind = str(item.get("kind", "unknown"))
            by_kind[kind] = by_kind.get(kind, 0) + 1
            status = str(item.get("status", item.get("result", "unknown")))
            by_status[status] = by_status.get(status, 0) + 1
        goals_by_status: dict[str, int] = {}
        for goal in filtered_goals:
            status = str(goal.get("status", "unknown"))
            goals_by_status[status] = goals_by_status.get(status, 0) + 1
        owner = next_owner(filtered_items, filtered_gaps, filtered_decisions, audience=audience)
        aliases = (
            self._collect_aliases(filtered_goals, filtered_items, filtered_gaps, filtered_decisions)
            if CAP_EVIDENCE in viewer_obj.capabilities
            else []
        )
        return {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": self._freshness(current, online),
            "total": len(filtered_items),
            "openTasks": len([item for item in filtered_items if item.get("kind") == "task"]),
            "byKind": dict(sorted(by_kind.items())),
            "byStatus": dict(sorted(by_status.items())),
            "goals": {"total": len(filtered_goals), "byStatus": dict(sorted(goals_by_status.items()))},
            "gaps": len(filtered_gaps),
            "decisions": len(filtered_decisions),
            "nextOwner": owner,
            "evidenceAliases": aliases,
        }

    read_summary = ReadSummary

    def Search(
        self,
        project: str,
        query: str,
        audience: str,
        snapshot: Any = None,
        filter: Any = None,
        cursor: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip():
            raise ViewError(
                INVALID_ARGUMENT,
                "搜索词不能为空",
                obj="query",
                rule="query_required",
                alternative="提供非空搜索词后重试",
            )
        merged_filter: dict[str, Any]
        if filter is None:
            merged_filter = {}
        elif isinstance(filter, Mapping):
            merged_filter = dict(filter)
        else:
            raise ViewError(
                INVALID_ARGUMENT,
                "filter 必须是字典",
                obj="filter",
                rule="filter_format_invalid",
                alternative="使用字典过滤条件",
            )
        merged_filter["query"] = query
        envelope = self.ReadViews(
            project,
            audience,
            snapshot,
            merged_filter,
            cursor,
            viewer=viewer,
            online=online,
        )
        return {
            "project": envelope["project"],
            "audience": envelope["audience"],
            "generation": envelope["generation"],
            "seq": envelope["seq"],
            "asOf": envelope["asOf"],
            "freshness": envelope["freshness"],
            "query": query,
            "items": envelope["openItems"],
            "total": envelope["page"]["total"],
            "searchHits": envelope["page"]["total"],
            "page": envelope["page"],
            "cursor": envelope["cursor"],
            "goals": envelope["goals"],
            "gaps": envelope["gaps"],
            "decisions": envelope["decisions"],
            "nextOwner": envelope["nextOwner"],
            "evidenceAliases": envelope["evidenceAliases"],
        }

    search = Search

    def GetItem(
        self,
        project: str,
        item_id: str,
        audience: str,
        snapshot: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        prepared = self._prepare(
            project, audience, viewer=viewer, snapshot=snapshot, filter=None, online=online
        )
        current: ViewSnapshot = prepared["current"]
        context = prepared["context"]
        found: dict[str, Any] | None = None
        if isinstance(item_id, str) and item_id:
            for item in context["openItems"]:
                candidates = {
                    str(item.get("itemId", "")),
                    str(item.get("gapId", "")),
                    str(item.get("taskId", "")),
                }
                if item.get("gapId"):
                    candidates.add(f"gap:{item['gapId']}")
                if item_id in candidates and item_id != "":
                    found = item
                    break
        base = {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": self._freshness(current, online),
            "itemId": item_id,
        }
        if found is None:
            return {**base, "found": False, "item": None}
        return {**base, "found": True, "item": found}

    get_item = GetItem

    def Recommend(
        self,
        project: str,
        audience: str,
        snapshot: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        prepared = self._prepare(
            project, audience, viewer=viewer, snapshot=snapshot, filter=None, online=online
        )
        current: ViewSnapshot = prepared["current"]
        context = prepared["context"]
        recommendations = []
        customer = audience == "customer"
        for index, item in enumerate(context["openItems"], start=1):
            if customer:
                recommendations.append(
                    {
                        "rank": index,
                        "recommendationId": item.get("itemId", ""),
                        "kind": item.get("kind", ""),
                        "title": item.get("title", ""),
                        "responsibleRole": item.get("responsibleRole", ""),
                        "nextAction": item.get("nextAction", item.get("status", "")),
                        "reason": item.get("impact", item.get("summary", "")),
                    }
                )
            else:
                recommendations.append(
                    {
                        "rank": index,
                        "recommendationId": item.get("itemId", ""),
                        "kind": item.get("kind", ""),
                        "title": item.get("title", ""),
                        "owner": item.get("owner", ""),
                        "ownerRole": item.get("ownerRole", ""),
                        "nextAction": item.get("nextAction", ""),
                        "reason": item.get("result", item.get("status", "")),
                    }
                )
        return {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": self._freshness(current, online),
            "recommendations": recommendations,
        }

    recommend = Recommend

    def HandoffView(
        self,
        project: str,
        audience: str,
        snapshot: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        prepared = self._prepare(
            project, audience, viewer=viewer, snapshot=snapshot, filter=None, online=online
        )
        viewer_obj: Viewer = prepared["viewer"]
        current: ViewSnapshot = prepared["current"]
        context = prepared["context"]
        customer = audience == "customer"
        open_items = context["openItems"]
        items_out = []
        for item in open_items:
            if customer:
                items_out.append(
                    {
                        "itemId": item.get("itemId", ""),
                        "title": item.get("title", ""),
                        "responsibleRole": item.get("responsibleRole", ""),
                        "nextAction": item.get("nextAction", item.get("status", "")),
                        "impact": item.get("impact", ""),
                    }
                )
            else:
                items_out.append(
                    {
                        "itemId": item.get("itemId", ""),
                        "kind": item.get("kind", ""),
                        "title": item.get("title", ""),
                        "owner": item.get("owner", ""),
                        "ownerRole": item.get("ownerRole", ""),
                        "nextAction": item.get("nextAction", ""),
                        "goalId": item.get("goalId", ""),
                        "capabilityId": item.get("capabilityId", ""),
                        "requiredInputs": item.get("requiredInputs", []),
                        "blockers": item.get("blockers", []),
                        "evidenceAliases": item.get("evidenceAliases", []),
                    }
                )
        outcomes = []
        for goal in context["goals"]:
            for outcome in goal.get("outcomes", []):
                outcomes.append(outcome)
        risks = [
            {
                "label": gap.get("label", ""),
                "impact": gap.get("customer_message", gap.get("message", "")),
                "decisionOwnerRole": gap.get("decisionOwnerRole", gap.get("decisionOwner", "")),
                "nextAction": gap.get("nextAction", ""),
            }
            for gap in context["gaps"]
            if gap.get("type") == "overdue"
        ]
        owner = next_owner(open_items, context["gaps"], context["decisions"], audience=audience)
        aliases = (
            self._collect_aliases(context["goals"], open_items, context["gaps"], context["decisions"])
            if CAP_EVIDENCE in viewer_obj.capabilities
            else []
        )
        return {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": self._freshness(current, online),
            "openResponsibilities": items_out,
            "outcomes": outcomes,
            "risks": risks,
            "nextOwner": owner,
            "necessaryEvidenceRefs": aliases,
            "redactedSensitive": True,
        }

    handoff_view = HandoffView

    def Reminders(
        self,
        project: str,
        audience: str,
        snapshot: Any = None,
        *,
        viewer: Viewer | None = None,
        online: bool = True,
    ) -> dict[str, Any]:
        from .render import notification_payload

        resolved = self._read_viewer(project, audience, viewer, (CAP_READ, CAP_NOTIFY))
        current = validate_watermark(snapshot, self.current_snapshot())
        entries = []
        if online:
            for item in self.reminders_state(resolved, audience):
                entries.append(notification_payload(item, audience, self._source))
        return {
            "project": project,
            "audience": audience,
            "generation": current.generation,
            "seq": current.seq,
            "asOf": current.as_of,
            "freshness": self._freshness(current, online),
            "reminders": entries,
        }

    reminders = Reminders
