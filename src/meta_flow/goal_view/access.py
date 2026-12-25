"""Access checks, watermark validation, cursors and filter helpers."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Iterable, Mapping
from typing import Any

from .errors import (
    DENIED,
    INVALID_ARGUMENT,
    INVALID_CURSOR,
    REFRESH_REQUIRED,
    ViewError,
)
from .models import (
    AUDIENCES,
    CAP_AUDIT,
    CAP_READ,
    CAP_TECHNICAL,
    EXTERNAL_BASES,
    Viewer,
    ViewSnapshot,
)
from .render import role_label
from .util import canonical_json, digest_of

ALLOWED_FILTER_KEYS = frozenset(
    {"query", "goal_id", "capability_id", "owner", "status", "kind", "page", "page_size"}
)


def resolve_viewer(
    project: str,
    audience: str,
    viewer: Viewer | None,
    *,
    required_capabilities: Iterable[str] = (CAP_READ,),
    strict_audience: bool = True,
) -> Viewer:
    """Validate project binding, audience entitlement and capabilities (fail-closed)."""

    if audience not in AUDIENCES:
        raise ViewError(
            INVALID_ARGUMENT,
            f"未知受众：{audience!r}",
            obj=str(audience),
            rule="audience_unknown",
            alternative=f"使用以下受众之一：{', '.join(AUDIENCES)}",
        )
    if viewer is None:
        if audience == "local":
            viewer = Viewer.local(project)
        elif audience == "customer":
            raise ViewError(
                DENIED,
                "外部客户访问缺少隔离、隐私或合规依据，未开放",
                obj="audience",
                rule="external_basis_missing",
                alternative="由项目提供隔离、隐私与合规依据后再开放外部访问",
                details={"missing": list(EXTERNAL_BASES)},
            )
        else:
            raise ViewError(
                DENIED,
                "内部审计视图需要授权审计主体",
                obj="audience",
                rule="internal_audit_required",
                alternative="使用获授权的内部审计主体",
            )
    if viewer.project != project:
        raise ViewError(
            DENIED,
            "项目绑定不一致，拒绝跨项目访问",
            obj=str(project),
            rule="project_boundary",
            alternative="在对应项目绑定内访问，不得跨项目读取",
            details={"viewerProject": viewer.project, "project": project},
        )
    if not viewer.authorized:
        raise ViewError(
            DENIED,
            "当前主体未获授权",
            obj=viewer.subject,
            rule="unauthorized",
            alternative="取得当前项目读取授权后重试",
        )
    if not viewer.project_allowed:
        raise ViewError(
            DENIED,
            "当前主体无此项目读取权限",
            obj=str(project),
            rule="project_permission_missing",
            alternative="在获准项目范围内访问",
        )
    if strict_audience and viewer.audience != audience:
        raise ViewError(
            DENIED,
            "主体受众与请求受众不一致",
            obj=str(audience),
            rule="audience_mismatch",
            alternative="使用与主体受众一致的入口",
            details={"viewerAudience": viewer.audience, "audience": audience},
        )
    if audience == "customer":
        missing = viewer.missing_external_bases()
        if missing:
            raise ViewError(
                DENIED,
                "外部客户访问缺少隔离、隐私或合规依据，未开放",
                obj=str(project),
                rule="external_basis_missing",
                alternative="补齐隔离、隐私与合规依据后再开放外部访问",
                details={"missing": missing},
            )
        if CAP_AUDIT in viewer.capabilities or viewer.internal_audit:
            raise ViewError(
                DENIED,
                "内部审计能力不得用于外部客户入口",
                obj=viewer.subject,
                rule="role_confusion",
                alternative="外部客户只使用脱敏成果与角色摘要",
            )
        if CAP_TECHNICAL in viewer.capabilities:
            raise ViewError(
                DENIED,
                "外部客户不得使用技术细节能力",
                obj=viewer.subject,
                rule="role_confusion",
                alternative="外部客户只接收可见成果、影响、责任角色与脱敏摘要",
            )
    if audience == "internal_audit":
        if not viewer.internal_audit or CAP_AUDIT not in viewer.capabilities:
            raise ViewError(
                DENIED,
                "内部审计视图需要授权审计主体",
                obj=viewer.subject,
                rule="internal_audit_required",
                alternative="由获授权的内部审计主体访问",
            )
    for capability in required_capabilities:
        if capability not in viewer.capabilities:
            raise ViewError(
                DENIED,
                f"缺少能力：{capability}",
                obj=viewer.subject,
                rule="capability_missing",
                alternative=f"授予能力 {capability} 或改用获准入口",
                details={"requiredCapability": capability, "capabilities": sorted(viewer.capabilities)},
            )
    return viewer


def coerce_snapshot(value: Any) -> ViewSnapshot:
    if isinstance(value, ViewSnapshot):
        return value
    if isinstance(value, Mapping):
        return ViewSnapshot.from_dict(value)
    raise ViewError(
        INVALID_ARGUMENT,
        "快照参数格式无效",
        obj="snapshot",
        rule="snapshot_format_invalid",
        alternative="传入当前快照字典或 ViewSnapshot",
    )


def validate_watermark(
    supplied: Any, current: ViewSnapshot, *, allow_none: bool = True
) -> ViewSnapshot:
    if supplied is None:
        if allow_none:
            return current
        raise ViewError(
            REFRESH_REQUIRED,
            "缺少快照水位",
            obj="snapshot",
            rule="watermark_missing",
            alternative="重新读取最新视图后重试",
        )
    snapshot = coerce_snapshot(supplied)
    if (
        snapshot.generation != current.generation
        or snapshot.seq != current.seq
        or snapshot.open_set_version != current.open_set_version
    ):
        raise ViewError(
            REFRESH_REQUIRED,
            "水位过旧或已变化，请重新读取最新视图",
            obj=snapshot.snapshot_id or "snapshot",
            rule="stale_watermark",
            alternative="重新读取最新视图后重试；旧快照只准重读",
            details={"supplied": snapshot.to_dict(), "current": current.to_dict()},
        )
    return current


def normalize_filter(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ViewError(
            INVALID_ARGUMENT,
            "filter 必须是字典",
            obj="filter",
            rule="filter_format_invalid",
            alternative="使用 query/goal_id/capability_id/owner/status/kind/page/page_size",
        )
    unknown = sorted(set(raw.keys()) - ALLOWED_FILTER_KEYS)
    if unknown:
        raise ViewError(
            INVALID_ARGUMENT,
            f"未知过滤字段：{', '.join(unknown)}",
            obj="filter",
            rule="filter_key_unknown",
            alternative=f"使用以下字段：{', '.join(sorted(ALLOWED_FILTER_KEYS))}",
            missing=unknown,
        )
    result: dict[str, Any] = {}
    for key in ("query", "goal_id", "capability_id", "owner", "status", "kind"):
        if key in raw and raw[key] is not None:
            value = raw[key]
            if not isinstance(value, str):
                raise ViewError(
                    INVALID_ARGUMENT,
                    f"过滤字段 {key} 必须是字符串",
                    obj=f"filter.{key}",
                    rule="filter_value_invalid",
                    alternative="传入字符串过滤值",
                )
            if value.strip():
                result[key] = value.strip()
    if "page" in raw and raw["page"] is not None:
        result["page"] = _positive_int(raw["page"], "filter.page")
    if "page_size" in raw and raw["page_size"] is not None:
        size = _positive_int(raw["page_size"], "filter.page_size")
        if size > 100:
            raise ViewError(
                INVALID_ARGUMENT,
                "page_size 不得超过 100",
                obj="filter.page_size",
                rule="page_size_limit",
                alternative="缩小 page_size 或使用游标分页",
                details={"max": 100, "actual": size},
            )
        result["page_size"] = size
    return result


def _positive_int(value: Any, obj: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ViewError(
            INVALID_ARGUMENT,
            f"{obj} 必须是正整数",
            obj=obj,
            rule="positive_int_required",
            alternative=f"为 {obj} 传入 >= 1 的整数",
        )
    return value


def _b64encode(data: Mapping[str, Any]) -> str:
    raw = canonical_json(data).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(token: str) -> dict[str, Any]:
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ViewError(
            INVALID_CURSOR,
            "游标格式无效",
            obj="cursor",
            rule="cursor_malformed",
            alternative="重新读取第一页后再翻页",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(value, dict):
        raise ViewError(
            INVALID_CURSOR,
            "游标格式无效",
            obj="cursor",
            rule="cursor_malformed",
            alternative="重新读取第一页后再翻页",
        )
    return value


def encode_cursor(
    *,
    snapshot: ViewSnapshot,
    filter_norm: Mapping[str, Any],
    offset: int,
) -> str:
    material = {
        "generation": snapshot.generation,
        "seq": snapshot.seq,
        "openSetVersion": snapshot.open_set_version,
        "snapshotId": snapshot.snapshot_id,
        "filterDigest": digest_of(dict(filter_norm)),
        "offset": int(offset),
    }
    return _b64encode(material)


def decode_cursor(token: Any, *, snapshot: ViewSnapshot, filter_norm: Mapping[str, Any]) -> int:
    if not isinstance(token, str) or not token.strip():
        raise ViewError(
            INVALID_CURSOR,
            "游标格式无效",
            obj="cursor",
            rule="cursor_malformed",
            alternative="重新读取第一页后再翻页",
        )
    data = _b64decode(token.strip())
    cursor_snapshot = ViewSnapshot(
        generation=int(data.get("generation", -1)),
        seq=int(data.get("seq", -1)),
        open_set_version=int(data.get("openSetVersion", -1)),
        snapshot_id=str(data.get("snapshotId", "")),
        as_of="",
    )
    if (
        cursor_snapshot.generation != snapshot.generation
        or cursor_snapshot.seq != snapshot.seq
        or cursor_snapshot.open_set_version != snapshot.open_set_version
        or (snapshot.snapshot_id and cursor_snapshot.snapshot_id not in {"", snapshot.snapshot_id})
    ):
        raise ViewError(
            REFRESH_REQUIRED,
            "分页水位已变化，旧分页失效",
            obj=str(data.get("snapshotId", "cursor")),
            rule="cursor_stale_watermark",
            alternative="重新读取最新视图第一页后重试",
            details={"cursor": data, "current": snapshot.to_dict()},
        )
    if str(data.get("filterDigest", "")) != digest_of(dict(filter_norm)):
        raise ViewError(
            INVALID_CURSOR,
            "游标与当前过滤条件不一致",
            obj="cursor",
            rule="cursor_filter_mismatch",
            alternative="使用相同过滤条件或重新读取第一页",
        )
    offset = data.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ViewError(
            INVALID_CURSOR,
            "游标偏移无效",
            obj="cursor",
            rule="cursor_offset_invalid",
            alternative="重新读取第一页后再翻页",
        )
    return offset


def _matches_query(value: Any, query: str) -> bool:
    return query in canonical_json(value).lower()


def filter_open_items(items: list[dict[str, Any]], filter_norm: Mapping[str, Any]) -> list[dict[str, Any]]:
    result = []
    query = filter_norm.get("query", "").lower()
    kind = filter_norm.get("kind", "")
    goal_id = filter_norm.get("goal_id", "")
    capability_id = filter_norm.get("capability_id", "")
    owner = filter_norm.get("owner", "")
    status = filter_norm.get("status", "")
    for item in items:
        if kind and item.get("kind") != kind:
            # allow friendly aliases for gap action kinds
            kind_alias = {
                "conflict": "conflict_review",
                "missing_evidence": "evidence_gap",
                "overdue": "overdue_handling",
                "dependency": "dependency_gap",
            }
            if item.get("kind") != kind_alias.get(kind, kind):
                continue
        item_goal = item.get("goalId", "")
        if goal_id and item_goal != goal_id:
            continue
        item_cap = item.get("capabilityId", "")
        if capability_id and item_cap != capability_id:
            continue
        if owner:
            candidates = {
                str(item.get("owner", "")),
                str(item.get("ownerRole", "")),
                str(item.get("ownerLabel", "")),
                str(item.get("responsibleRole", "")),
                role_label(str(item.get("ownerRole", ""))),
            }
            if owner not in candidates and not any(owner in cand for cand in candidates if cand):
                continue
        if status:
            item_status = str(item.get("status", item.get("result", "")))
            if item_status != status:
                continue
        if query and not _matches_query(item, query):
            continue
        result.append(item)
    return result


def filter_goals(goals: list[dict[str, Any]], filter_norm: Mapping[str, Any]) -> list[dict[str, Any]]:
    query = filter_norm.get("query", "").lower()
    goal_id = filter_norm.get("goal_id", "")
    capability_id = filter_norm.get("capability_id", "")
    owner = filter_norm.get("owner", "")
    status = filter_norm.get("status", "")
    result = []
    for goal in goals:
        if goal_id and goal.get("goalId") != goal_id:
            continue
        if capability_id:
            caps = goal.get("capabilities", [])
            if not any(cap.get("capabilityId") == capability_id for cap in caps):
                continue
        if owner:
            roles = {str(goal.get("owner", "")), str(goal.get("ownerRole", "")), str(goal.get("responsibleRole", ""))}
            roles.add(role_label(str(goal.get("ownerRole", ""))))
            if owner not in roles and not any(owner in role for role in roles if role):
                continue
        if status and goal.get("status") != status:
            continue
        if query and not _matches_query(goal, query):
            continue
        result.append(goal)
    return result


def filter_gaps(
    gaps: list[dict[str, Any]], filter_norm: Mapping[str, Any], *, audience: str
) -> list[dict[str, Any]]:
    query = filter_norm.get("query", "").lower()
    goal_id = filter_norm.get("goal_id", "")
    capability_id = filter_norm.get("capability_id", "")
    owner = filter_norm.get("owner", "")
    status = filter_norm.get("status", "")
    result = []
    for gap in gaps:
        if goal_id and gap.get("goalId") != goal_id:
            continue
        if capability_id and gap.get("capabilityId") != capability_id:
            continue
        if owner:
            roles = {
                str(gap.get("owner", "")),
                str(gap.get("ownerRole", "")),
                str(gap.get("responsibleRole", "")),
                role_label(str(gap.get("ownerRole", ""))),
            }
            if owner not in roles and not any(owner in role for role in roles if role):
                continue
        if status and gap.get("type") != status and gap.get("status") != status:
            continue
        if query and not _matches_query(gap, query):
            continue
        result.append(gap)
    return result


def filter_decisions(
    decisions: list[dict[str, Any]], filter_norm: Mapping[str, Any], *, audience: str
) -> list[dict[str, Any]]:
    query = filter_norm.get("query", "").lower()
    goal_id = filter_norm.get("goal_id", "")
    capability_id = filter_norm.get("capability_id", "")
    owner = filter_norm.get("owner", "")
    status = filter_norm.get("status", "")
    result = []
    for decision in decisions:
        if goal_id:
            related = {str(item) for item in decision.get("relatedGoalIds", [])}
            if goal_id not in related and goal_id != decision.get("goalId"):
                continue
        if capability_id:
            related = {str(item) for item in decision.get("relatedCapabilityIds", [])}
            if capability_id not in related and capability_id != decision.get("capabilityId"):
                continue
        if owner:
            roles = {
                str(decision.get("nextOwner", "")),
                str(decision.get("nextOwnerRole", "")),
                str(decision.get("responsibleRole", "")),
                role_label(str(decision.get("nextOwnerRole", ""))),
            }
            if owner not in roles and not any(owner in role for role in roles if role):
                continue
        if status and decision.get("status") != status:
            continue
        if query and not _matches_query(decision, query):
            continue
        result.append(decision)
    return result


def strip_evidence_fields(value: Any) -> Any:
    """Remove evidence references when the viewer lacks view.evidence."""

    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"evidenceAliases", "evidenceIds", "evidenceRefs", "evidence_ids", "evidence_refs", "necessaryEvidenceRefs", "missingEvidence", "conflictEvidence"}:
                continue
            result[key] = strip_evidence_fields(item)
        return result
    if isinstance(value, list):
        return [strip_evidence_fields(item) for item in value]
    return value


def strip_task_references(value: Any) -> Any:
    """Offline: remove task identifiers/links that cannot be proven still open."""

    task_keys = {
        "taskId",
        "task_id",
        "taskIds",
        "task_ids",
        "openTaskIds",
        "itemId",
        "item_id",
        "requiredInputs",
        "allowedPaths",
        "scopePaths",
        "scope_paths",
        "allowed_paths",
    }
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in task_keys:
                continue
            result[key] = strip_task_references(item)
        return result
    if isinstance(value, list):
        return [strip_task_references(item) for item in value]
    return value


def strip_technical_fields(value: Any) -> Any:
    """Remove technical paths/ids when the viewer lacks view.technical_details."""

    technical_keys = {
        "scope",
        "scopePaths",
        "allowedPaths",
        "allowed_paths",
        "scope_paths",
        "evidenceIds",
        "evidence_ids",
        "openTaskIds",
        "taskIds",
        "task_ids",
        "sourcePath",
        "source_path",
        "technical",
    }
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in technical_keys:
                continue
            result[key] = strip_technical_fields(item)
        return result
    if isinstance(value, list):
        return [strip_technical_fields(item) for item in value]
    return value


def viewer_has(viewer: Viewer, capability: str) -> bool:
    return capability in viewer.capabilities
