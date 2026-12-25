"""ProjectViews command: five projections with cache, invalidation and delivery filter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .access import resolve_viewer
from .errors import DENIED, GENERATION_FAILED, MISSING_SOURCE, ViewError
from .models import CAP_AUDIT, CAP_GOALS, CAP_PROJECT, CAP_READ, Viewer
from .projections import (
    PROJECTION_KINDS,
    PROJECTION_READS,
    build_projection_content,
    deliver_projection,
    impact_notice,
    normalize_kind,
    projection_digest,
    projection_key,
    projection_source,
    strip_internal_tags,
    validation_errors_for_sources,
    visible_task_ids,
)
from .util import deep_copy_json


class ProjectionMixin:
    """Generate/rebuild the five read-only projections from contract facts + snapshot."""

    def ProjectViews(
        self,
        kind: str,
        snapshotId: str,
        sourceRevs: Mapping[str, str] | None,
        audience: str,
        templateRev: str = "v1",
        *,
        viewer: Viewer | None = None,
        delivery: bool = True,
    ) -> dict[str, Any]:
        normalized_kind = normalize_kind(kind)
        resolved = resolve_viewer(
            self.project,
            audience,
            viewer,
            required_capabilities=(CAP_READ, CAP_PROJECT, *PROJECTION_READS[normalized_kind]),
            strict_audience=True,
        )
        if not delivery:
            audit_delivery = (
                audience == "internal_audit"
                and resolved.internal_audit
                and CAP_AUDIT in resolved.capabilities
            )
            if not audit_delivery:
                raise ViewError(
                    DENIED,
                    "用户可见与外部客户投影不允许关闭交付再过滤",
                    obj=normalized_kind,
                    rule="delivery_disable_denied",
                    alternative="使用默认 delivery=True 生成投影；仅获授权的内部审计主体可关闭交付过滤",
                    details={"audience": audience},
                )
        snapshot_key = str(snapshotId or "")
        entry = self.snapshot_entry(snapshot_key)
        if entry is None:
            raise ViewError(
                MISSING_SOURCE,
                f"缺少有效快照：{snapshot_key or 'snapshotId'}",
                obj=snapshot_key or "snapshotId",
                rule="projection_snapshot_missing",
                alternative="补齐缺失快照 ID 后重新生成；禁止静默退回较旧版本",
                missing=[snapshot_key or "snapshotId"],
                suppliers={snapshot_key or "snapshotId": "manager"},
                details={"kind": normalized_kind},
            )
        snapshot, source = entry
        if source_revs_raw_missing(sourceRevs):
            normalized_revs: dict[str, str] = {}
        elif not isinstance(sourceRevs, Mapping):
            raise ViewError(
                GENERATION_FAILED,
                "sourceRevs 必须是来源版本字典",
                obj=normalized_kind,
                rule="projection_source_revs_invalid",
                alternative="提供来源键到版本字符串的映射后重新生成",
            )
        else:
            normalized_revs = {str(key): str(value) for key, value in sorted(sourceRevs.items()) if value is not None}
        missing, suppliers = validation_errors_for_sources(normalized_kind, normalized_revs)
        if missing:
            raise ViewError(
                GENERATION_FAILED,
                f"投影生成缺少来源版本：{', '.join(missing)}",
                obj=normalized_kind,
                rule="projection_source_missing",
                alternative="补齐缺失来源 ID 及版本后重新生成；禁止静默退回较旧版本",
                missing=missing,
                suppliers=suppliers,
                details={"kind": normalized_kind, "snapshotId": snapshot.snapshot_id},
            )
        current_source = self._source
        visible = visible_task_ids(source, audience) & visible_task_ids(current_source, audience)
        scoped = (
            source if audience == "internal_audit"
            else projection_source(source, current_source, visible, audience)
        )
        visible.intersection_update(scoped.open_task_ids())
        substantive = {
            req.requirement_id for req in scoped.requirements
            if req.pending_reassessment and CAP_GOALS in resolved.capabilities
        }
        key = projection_key(
            project=self.project,
            kind=normalized_kind,
            snapshot=snapshot,
            source_revs=normalized_revs,
            audience=audience,
            capabilities=resolved.capabilities,
            template_rev=str(templateRev),
            generator_version=self.generator_version,
            current_open_set_version=current_source.open_set_version,
            delivery_snapshot_id=self.current_snapshot().snapshot_id,
        )
        cached = self._projection_cache.get(key)
        if cached is not None:
            content = deep_copy_json(cached["content"])
            from_cache = True
        else:
            content = build_projection_content(
                normalized_kind,
                scoped,
                snapshot,
                normalized_revs,
                resolved,
                audience,
                substantive_changed=substantive,
            )
            notice = impact_notice(normalized_kind, {"substantive": sorted(substantive)})
            if notice is not None:
                content["impactNotices"] = [notice]
                content["gatesPaused"] = sorted(substantive)
            self._projection_cache[key] = {
                "kind": normalized_kind,
                "content": deep_copy_json(content),
            }
            from_cache = False
        snapshot_closed = {
            task.task_id for task in source.tasks if not task.is_open()
        }
        snapshot_reasons = {
            task.close_reason for task in source.tasks if (not task.is_open()) and task.close_reason
        }
        if delivery:
            delivered = deliver_projection(
                content,
                source=source,
                current_source=current_source,
                current_open_ids=visible,
                audience=audience,
                viewer=resolved,
                extra_closed_ids=snapshot_closed,
                extra_closed_reasons=snapshot_reasons,
            )
        else:
            # Internal audit-only path: keep closed items but never expose tags.
            delivered = strip_internal_tags(deep_copy_json(content))
        result = {
            "kind": normalized_kind,
            "project": self.project,
            "snapshotId": snapshot.snapshot_id,
            "sourceRevs": normalized_revs,
            "audience": audience,
            "templateRev": str(templateRev),
            "generatorVersion": self.generator_version,
            "openSetVersion": snapshot.open_set_version,
            "cacheKey": key,
            "fromCache": from_cache,
            "deliveryApplied": bool(delivery),
            "deliveryOpenSetVersion": current_source.open_set_version,
            "digest": projection_digest(delivered),
            "content": delivered,
            "sourceRefs": delivered.get("sourceRefs", {}),
            "impactNotices": delivered.get("impactNotices", []),
            "gatesPaused": delivered.get("gatesPaused", []),
        }
        if audience == "customer":
            # External customers receive only redacted outcomes, impact, roles and summaries.
            result.pop("sourceRevs", None)
            result.pop("sourceRefs", None)
        return result

    project_views = ProjectViews

    def SupportedProjectionKinds(self) -> list[str]:
        return list(PROJECTION_KINDS)


def source_revs_raw_missing(source_revs: Any) -> bool:
    return source_revs is None
