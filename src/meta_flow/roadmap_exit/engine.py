"""RoadmapExit engine: PrepareExit, EnterClosing, Settle, EndRoadmap, Inspect."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from .adapters import (
    DispositionPort,
    ExitFactsSource,
    InMemorySnapshotPort,
    LocalDispositionPort,
    SnapshotPort,
    StaticFactsSource,
    WatermarkingFactsSource,
)
from .checks import (
    evaluate_branch,
    evaluate_evidence,
    evaluate_execution_right,
    evaluate_external_fact,
    evaluate_in_flight,
    evaluate_legacy,
    evaluate_main_handoff,
    evaluate_pilot,
    evaluate_release,
    evaluate_responsibility,
)
from .compat import (
    CompatibilityDecision,
    check_exit_compatibility,
    rollback_preview,
)
from .errors import ExitError
from .ledger import ExitLedger
from .models import (
    CANCEL_EVENT_KIND,
    ENTER_CLOSING_EVENT_KIND,
    EXIT_EVENT_KIND,
    EXIT_KINDS,
    PHASES,
    PREPARE_EVENT_KIND,
    SETTLE_EVENT_KIND,
    AdmissionDecision,
    BlockingReason,
    DispositionRecommendation,
    EndRoadmapResult,
    ExecutionRight,
    ExitWorldSnapshot,
    InspectResult,
    MainHandoff,
    ManifestItem,
    PrepareExitResult,
    ReleaseRecord,
    SettleResult,
    release_receipts,
)
from .receipts import parse_item_revision, validate_action
from .util import digest_of, get_field, iso, jsonable, refs, text, utc_now


class RoadmapExit:
    """Any-phase roadmap exit engine (SPEC-R5-EXIT)."""

    def __init__(
        self,
        project: str,
        *,
        facts_source: ExitFactsSource | ExitWorldSnapshot | None = None,
        ledger: ExitLedger | str | Path | None = None,
        snapshot_port: SnapshotPort | None = None,
        disposition_port: DispositionPort | None = None,
        clock: Callable[[], Any] | None = None,
        fault_hook: Callable[[str], None] | None = None,
        authorized_user: str | None = None,
        default_steward: str = "manager",
    ) -> None:
        if not project or not project.strip():
            raise ExitError(
                "INVALID_ARGUMENT",
                "project 不能为空",
                obj="project",
                rule="退出必须绑定项目",
            )
        self.project = project
        if facts_source is None:
            raise ExitError(
                "INVALID_ARGUMENT",
                "缺少事实来源 facts_source",
                obj="facts_source",
                rule="PrepareExit 需要项目事实来源",
                alternative="传入 ExitWorldSnapshot、StaticFactsSource 或 TaskFlowFactsSource",
            )
        if isinstance(facts_source, ExitWorldSnapshot):
            facts_source = StaticFactsSource(facts_source)
        self.snapshot_port: SnapshotPort = snapshot_port or InMemorySnapshotPort()
        self.facts_source: ExitFactsSource = WatermarkingFactsSource(
            facts_source, self.snapshot_port
        )
        if isinstance(ledger, ExitLedger):
            self.ledger = ledger
        else:
            self.ledger = ExitLedger(ledger if ledger is not None else ":memory:")
        self.disposition_port: DispositionPort = (
            disposition_port or LocalDispositionPort()
        )
        self.clock = clock or utc_now
        self.fault_hook = fault_hook
        self.authorized_user = authorized_user
        self.default_steward = default_steward

    # --- helpers -----------------------------------------------------------

    def _at(self, now: Any = None) -> str:
        return iso(now if now is not None else self.clock()) or iso(utc_now()) or ""

    def _load_world(self, roadmap: str, rev: int, phase: str) -> ExitWorldSnapshot:
        if phase not in PHASES:
            raise ExitError(
                "INVALID_ARGUMENT",
                f"未知阶段：{phase!r}",
                obj="phase",
                rule="阶段必须是 P1–P6 之一",
                alternative="提供 P1–P6 中的真实阶段",
            )
        world = self.facts_source.snapshot(roadmap, rev, phase)
        if not isinstance(world, ExitWorldSnapshot):
            raise ExitError(
                "INVALID_ARGUMENT",
                "事实来源未返回 ExitWorldSnapshot",
                obj="facts_source",
                rule="事实来源契约",
            )
        if world.project != self.project:
            raise ExitError(
                "PROJECT_MISMATCH",
                f"事实来源项目 {world.project} 与当前项目 {self.project} 不一致",
                obj="project",
                rule="项目隔离 fail-closed",
                alternative="使用与当前项目绑定的来源",
                details={"expected": self.project, "actual": world.project},
            )
        if world.roadmap != roadmap:
            raise ExitError(
                "INVALID_ARGUMENT",
                f"事实来源路标 {world.roadmap} 与请求路标 {roadmap} 不一致",
                obj="roadmap",
                rule="路标身份必须一致",
                alternative="使用对应路标的事实来源",
            )
        if int(world.rev) != int(rev):
            raise ExitError(
                "REV_CONFLICT",
                f"路标修订 {rev} 与最新读取修订 {world.rev} 不一致",
                obj="rev",
                rule="以最新读取修订核对，避免沿用过时水位",
                alternative="重新读取最新修订后再调用",
                evidence=str(world.watermark.digest) if world.watermark else None,
                details={"requested": rev, "actual": world.rev},
            )
        actual_phase = world.current_phase or world.phase
        if actual_phase != phase or world.phase != actual_phase:
            raise ExitError(
                "PHASE_MISMATCH",
                f"请求阶段 {phase} 与真实阶段 {actual_phase} 不一致，不能虚构阶段",
                obj="phase",
                rule="SPEC-R5-EXIT 记录实际退出阶段，不能补空阶段",
                alternative=f"以真实阶段 {actual_phase} 重新发起",
                details={"requested": phase, "actual": actual_phase},
            )
        return world

    def _merged_dispositions(
        self,
        conn: Any,
        exit_id: str,
        project: str,
        roadmap: str,
    ) -> dict[str, dict[str, Any]]:
        merged = dict(self.ledger.project_dispositions(conn, project, roadmap))
        merged.update(self.ledger.dispositions_for_exit(conn, exit_id))
        return merged

    @staticmethod
    def _get_disposition(
        dispositions: Mapping[str, dict[str, Any]],
        item_id: str,
        base_revision: int,
    ) -> dict[str, Any] | None:
        row = dispositions.get(item_id)
        if not row:
            return None
        try:
            base = int(row.get("base_revision", -1))
        except (TypeError, ValueError):
            return None
        if base != int(base_revision):
            return None
        return row.get("disposition")

    def _call_disposition_port(
        self,
        *,
        action: str,
        item: ManifestItem,
        request: dict[str, Any],
        validated: Mapping[str, Any],
        receipt: Any,
    ) -> Any:
        override = returned = validated.get("override") or {}
        if action == "keep":
            enriched = dict(request)
            enriched.update(
                {
                    "receiver": override.get("receiver"),
                    "due_date": override.get("due_date"),
                    "queue": override.get("queue"),
                    "evidence_refs": override.get("evidence_refs"),
                }
            )
            returned = self.disposition_port.register_responsibility(enriched)
            if get_field(returned, "registered") is not True:
                raise ExitError(
                    "DISPOSITION_FAILED",
                    f"责任登记未确认：{item.item_id}",
                    obj=item.item_id,
                    rule="保留调用责任登记",
                    alternative="补齐接收人/期限后重试",
                    remediation="核实登记结果后重新 Settle",
                )
            return returned
        if action == "transfer":
            enriched = dict(request)
            for name in (
                "successor_id",
                "successor_project",
                "recipient",
                "recipient_confirmed",
                "recipient_valid",
                "scope_complete",
            ):
                enriched[name] = override.get(name, True)
            returned = self.disposition_port.confirm_recipient(enriched)
            if get_field(returned, "recipient_valid") is not True:
                raise ExitError(
                    "RECIPIENT_INVALID",
                    f"接收人未通过确认：{item.item_id}",
                    obj=item.item_id,
                    rule="转交调用接收确认",
                    alternative="更换有效接收人并重新确认",
                    remediation="重新取得接收确认后 Settle",
                )
            if get_field(returned, "confirmed") is not True:
                raise ExitError(
                    "RECIPIENT_NOT_CONFIRMED",
                    f"接收确认未通过：{item.item_id}",
                    obj=item.item_id,
                    rule="转交调用接收确认",
                    alternative="取得明确接收确认",
                    remediation="补充接收确认后重试",
                )
            return returned
        if action == "terminate":
            enriched = dict(request)
            enriched["confirmed"] = True
            proof = get_field(receipt, "confirmation") or receipt
            enriched["confirmation_proof"] = jsonable(proof)
            returned = self.disposition_port.confirm_individual_exception(enriched)
            if get_field(returned, "confirmed") is not True:
                raise ExitError(
                    "USER_CONFIRMATION_DENIED",
                    f"异常单项确认未通过：{item.item_id}",
                    obj=item.item_id,
                    rule="终止调用异常单项确认",
                    alternative="保留该事项或重新取得用户确认",
                    remediation="核实用户确认后重新 Settle",
                )
            return returned
        if action == "revoke":
            enriched = dict(request)
            enriched.update(
                {
                    "right_inactive": override.get("right_inactive") is True,
                    "in_flight_checked": override.get("in_flight_checked") is True,
                    "in_flight_unknown": list(override.get("in_flight_unknown") or ()),
                    "revoked_by": override.get("revoked_by"),
                }
            )
            returned = self.disposition_port.revoke_right(enriched)
            if get_field(returned, "revoked") is not True:
                raise ExitError(
                    "ACTIVE_EXECUTION_RIGHT",
                    f"撤权未被确认：{item.item_id}",
                    obj=item.item_id,
                    rule="撤权并核对在途",
                    alternative="核实权利失效后重试",
                    remediation="完成撤权后重新 Settle",
                )
            if get_field(returned, "in_flight_checked") is not True or refs(
                get_field(returned, "in_flight_unknown")
            ):
                raise ExitError(
                    "UNKNOWN_EXTERNAL_EFFECT",
                    f"在途核对未完成：{item.item_id}",
                    obj=item.item_id,
                    rule="撤权须核对在途",
                    alternative="先查证在途效果",
                    remediation="核实在途后重试",
                )
            return returned
        if action == "verify":
            enriched = dict(request)
            enriched["verified"] = True
            returned = self.disposition_port.verify_fact(enriched)
            if get_field(returned, "verified") is not True:
                code = (
                    item.blocking_reasons[0].code
                    if item.blocking_reasons
                    else "INVALID_RECEIPT"
                )
                raise ExitError(
                    code,
                    f"核验端口未确认：{item.item_id}",
                    obj=item.item_id,
                    rule="缺证据不得声明通过",
                    alternative="补充核实依据后重试",
                    remediation="核实事实后再提交 verify",
                )
            return returned
        raise ExitError(
            "ACTION_NOT_ALLOWED",
            f"无对应处置端口：{action}",
            obj=item.item_id,
            rule="只开放指定收尾动作",
        )

    # --- effective facts ---------------------------------------------------

    @staticmethod
    def _skipped(phase: str) -> tuple[str, ...]:
        idx = PHASES.index(phase)
        return PHASES[idx + 1 :]

    @staticmethod
    def _exit_kind(phase: str, release_state: str) -> str:
        if not RoadmapExit._skipped(phase):
            return "normal"
        if release_state == "unpublished":
            return "prelaunch"
        return "early"

    def _release_state_and_facts(
        self, world: ExitWorldSnapshot, dispositions: Mapping[str, dict[str, Any]],
        evaluations: Mapping[str, dict[str, Any]],
    ) -> tuple[str, tuple[dict[str, Any], ...]]:
        statuses: list[str] = []
        facts: list[dict[str, Any]] = []
        releases = list(world.releases)
        if world.release_manifest_missing:
            releases.append(ReleaseRecord(
                "release-manifest", "", status="unknown",
                revision=int(world.details.get("release_manifest_revision", 1) or 1),
            ))
        for rel in releases:
            if evaluations[rel.release_id]["blocking"]:
                statuses.append("unknown")
                continue
            disp = self._get_disposition(dispositions, rel.release_id, rel.revision)
            override = dict((disp or {}).get("override") or {})
            status = override.get("status", rel.status)
            statuses.append(status)
            if status not in {"published", "partial"}:
                continue
            partial = status == "partial"
            facts.append({
                "release_id": override.get("release_id", rel.release_id),
                "version": override.get("version", rel.version),
                "status": status,
                "manifest_digest": override.get("manifest_digest", rel.manifest_digest),
                "candidate_id": override.get("candidate_id", rel.candidate_id),
                "verified": True,
                "first_release": override.get("first_release", rel.first_release),
                "steps": jsonable(override.get("steps", rel.steps)),
                "receipts": list(release_receipts(override.get("receipts", rel.receipts))),
                "evidence_refs": list(override.get("evidence_refs", rel.evidence_refs)),
                "remediation_owner": (
                    override.get("remediation_owner", rel.remediation_owner) if partial else None
                ),
                "remediation_deadline": (
                    override.get("remediation_deadline", rel.remediation_deadline) if partial else None
                ),
            })
        if not statuses:
            state = "unpublished"
        elif "unknown" in statuses:
            state = "unknown"
        elif "partial" in statuses:
            state = "partial"
        elif "published" in statuses:
            state = "published"
        else:
            state = "unpublished"
        facts.sort(key=lambda r: (str(r.get("version")), r.get("release_id") or ""))
        return state, tuple(facts)

    def _main_receipt_data(
        self, world: ExitWorldSnapshot, dispositions: Mapping[str, dict[str, Any]]
    ) -> dict[str, Any]:
        base = world.main_handoff or MainHandoff(steward=self.default_steward)
        disp = self._get_disposition(dispositions, "main-handoff", base.revision)
        override = dict((disp or {}).get("override") or {})
        return {
            "recipient": override.get("recipient", base.recipient),
            "commit": override.get("commit", base.commit),
            "confirmed": override.get("confirmed", base.confirmed) is True,
            "confirmed_at": iso(override.get("confirmed_at", base.confirmed_at)),
            "steward": override.get(
                "steward", base.steward or self.default_steward
            ),
            "evidence_refs": list(
                override.get("evidence_refs", base.evidence_refs) or ()
            ),
        }

    def _evidence_index(
        self, world: ExitWorldSnapshot, dispositions: Mapping[str, dict[str, Any]]
    ) -> tuple[dict[str, Any], ...]:
        out: list[dict[str, Any]] = []
        for ev in world.evidence:
            disp = self._get_disposition(dispositions, ev.evidence_id, ev.revision)
            override = dict((disp or {}).get("override") or {})
            preserved = override.get("preserved", ev.preserved) is True
            verified = override.get("verified", ev.verified) is True
            if (not (preserved and verified) or (disp or {}).get("action") == "terminate"
                    or not ev.has_reference(override)):
                continue
            out.append(
                {
                    "evidence_id": ev.evidence_id,
                    "alias": override.get("alias") or ev.alias or ev.evidence_id,
                    "digest": override.get("digest", ev.digest),
                    "media": ev.media,
                    "preserved": True,
                    "verified": True,
                    "logical_ref": f"artifact://{world.project}/{ev.evidence_id}",
                    "evidence_refs": list(
                        override.get("evidence_refs", ev.evidence_refs) or ()
                    ),
                }
            )
        out.sort(key=lambda e: e["evidence_id"])
        return tuple(out)

    @staticmethod
    def _remaining_owners(
        items: tuple[ManifestItem, ...],
        *,
        include_unresolved: bool,
        include_legacy_ids: bool,
    ) -> tuple[dict[str, Any], ...]:
        out: list[dict[str, Any]] = []
        for item in items:
            disp = item.disposition
            if disp:
                action = disp.get("action")
                override = dict(disp.get("override") or {})
                if action == "keep":
                    entry: dict[str, Any] = {
                        "kind": item.kind,
                        "status": "kept",
                        "owner": override.get("receiver") or disp.get("owner"),
                        "due_date": override.get("due_date"),
                        "queue": override.get("queue", "ongoing"),
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                    if item.kind == "legacy_card":
                        entry["kind"] = "legacy_ongoing"
                    else:
                        entry["item_id"] = item.item_id
                        entry["responsibility"] = item.title
                        entry["next_action"] = item.next_action
                    out.append(entry)
                elif action == "transfer":
                    entry = {
                        "kind": item.kind,
                        "status": "transferred",
                        "owner": override.get("recipient") or disp.get("owner"),
                        "successor": override.get("successor_id"),
                        "successor_project": override.get("successor_project"),
                        "next_action": override.get("successor_next_action")
                        or item.next_action,
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                    if item.kind == "legacy_card":
                        entry["kind"] = "legacy_transferred"
                    else:
                        entry["item_id"] = item.item_id
                        entry["responsibility"] = item.title
                    out.append(entry)
                elif (
                    action == "verify"
                    and item.kind == "pilot"
                    and str(override.get("status")).lower() == "continued"
                ):
                    out.append(
                        {
                            "item_id": item.item_id,
                            "kind": "pilot",
                            "status": "continued",
                            "owner": override.get("continuation_receiver")
                            or item.owner,
                            "confirmed_at": override.get("confirmed_at"),
                            "responsibility": item.title,
                            "evidence_refs": list(
                                override.get("evidence_refs")
                                or item.evidence_refs
                            ),
                        }
                    )
            if include_unresolved and not item.resolved and item.disposition is None:
                entry = {
                    "kind": item.kind,
                    "status": "blocked" if item.blocking else "unresolved",
                    "owner": item.owner,
                    "blocking_codes": [r.code for r in item.blocking_reasons],
                    "impact": item.impact,
                }
                if include_legacy_ids or item.kind != "legacy_card":
                    entry["item_id"] = item.item_id
                    entry["next_action"] = item.next_action
                else:
                    entry["next_action"] = "处理未决历史记录"
                out.append(entry)
        out.sort(
            key=lambda e: (
                str(e.get("status", "")),
                str(e.get("kind", "")),
                str(e.get("item_id") or e.get("owner") or ""),
            )
        )
        return tuple(out)

    @staticmethod
    def _delivery_gaps(items: tuple[ManifestItem, ...]) -> tuple[dict[str, Any], ...]:
        skipped_kinds = {
            "release",
            "release_manifest",
            "branch",
            "execution_right",
            "evidence",
            "main_handoff",
            "external_fact",
            "in_flight",
            "legacy_card",
        }
        out: list[dict[str, Any]] = []
        for item in items:
            disp = item.disposition
            if item.kind == "evidence" and disp and disp.get("action") == "terminate":
                override = disp.get("override") or {}
                alias = str(item.details.get("alias") or "缺失证据").replace(item.item_id, "缺失证据")
                loss = str(override.get("loss_description") or "证据无法恢复")
                out.append({
                    "kind": "evidence", "alias": alias, "disposition": "terminated_with_confirmation",
                    "confirmed_by": override.get("confirmed_by"), "accepted_loss": True,
                    "loss_description": loss.replace(item.item_id, alias),
                })
            if not disp or item.kind in skipped_kinds:
                continue
            action = disp.get("action")
            override = dict(disp.get("override") or {})
            if (
                action == "verify"
                and item.kind == "pilot"
                and str(override.get("status")).lower() == "continued"
            ):
                out.append(
                    {
                        "item_id": item.item_id,
                        "kind": item.kind,
                        "title": item.title,
                        "disposition": "continued",
                        "owner": override.get("continuation_receiver"),
                        "impact": item.impact or "试点续管",
                        "next_action": item.next_action,
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                )
                continue
            if action == "keep":
                out.append(
                    {
                        "item_id": item.item_id,
                        "kind": item.kind,
                        "title": item.title,
                        "disposition": "kept",
                        "owner": override.get("receiver") or disp.get("owner"),
                        "due_date": override.get("due_date"),
                        "impact": item.impact or "保留未完成责任",
                        "next_action": item.next_action,
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                )
            elif action == "transfer":
                out.append(
                    {
                        "item_id": item.item_id,
                        "kind": item.kind,
                        "title": item.title,
                        "disposition": "transferred",
                        "owner": override.get("recipient") or disp.get("owner"),
                        "successor": override.get("successor_id"),
                        "impact": item.impact or "责任已转交开放后继",
                        "next_action": override.get("successor_next_action")
                        or item.next_action,
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                )
            elif action == "terminate":
                out.append(
                    {
                        "item_id": item.item_id,
                        "kind": item.kind,
                        "title": item.title,
                        "disposition": "terminated_with_confirmation",
                        "owner": "user-confirmed",
                        "accepted_loss": True,
                        "confirmed_by": override.get("confirmed_by"),
                        "loss_description": override.get("loss_description")
                        or item.impact,
                        "impact": item.impact or "用户确认终止并接受损失",
                        "evidence_refs": list(
                            override.get("evidence_refs") or item.evidence_refs
                        ),
                    }
                )
        out.sort(
            key=lambda e: (
                str(e.get("disposition")),
                str(e.get("kind")),
                str(e.get("item_id") or e.get("title") or ""),
            )
        )
        return tuple(out)

    # --- manifest ----------------------------------------------------------

    def _make_item(
        self,
        *,
        item_id: str,
        kind: str,
        title: str,
        owner: str,
        base_revision: int,
        evaluated: Mapping[str, Any],
        disposition: dict[str, Any] | None,
    ) -> ManifestItem:
        resolved = bool(evaluated.get("resolved"))
        blocking = bool(evaluated.get("blocking"))
        status = str(
            evaluated.get("status")
            or ("resolved" if resolved else "blocking" if blocking else "open")
        )
        revision = base_revision + 1 if disposition is not None else base_revision
        classification = (
            (disposition or {}).get("classification")
            or evaluated.get("classification")
        )
        original_result = evaluated.get("original_result") or (
            evaluated.get("details") or {}
        ).get("original_result") or (
            disposition or {}
        ).get("original_result")
        user_visible = bool(evaluated.get("user_visible", True))
        if disposition is not None and resolved:
            user_visible = False
            if kind == "evidence":
                user_visible = False
        details = dict(evaluated.get("details") or {})
        return ManifestItem(
            item_id=item_id,
            kind=kind,
            title=title,
            owner=str(evaluated.get("owner") or owner or ""),
            revision=revision,
            status=status,
            resolved=resolved,
            blocking=blocking,
            blocking_reasons=tuple(evaluated.get("blocking_reasons") or ()),
            allowed_actions=tuple(evaluated.get("allowed_actions") or ()),
            recommendation=str(evaluated.get("recommendation") or ""),
            recommendable=bool(evaluated.get("recommendable", True)),
            impact=str(evaluated.get("impact") or ""),
            next_action=str(evaluated.get("next_action") or ""),
            deadline=evaluated.get("deadline"),
            evidence_refs=tuple(evaluated.get("evidence_refs") or ()),
            disposition=disposition,
            details=details,
            user_visible=user_visible,
            classification=classification,
            original_result=original_result,
        )

    def _build_manifest(
        self,
        world: ExitWorldSnapshot,
        dispositions: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any]:
        items: list[ManifestItem] = []
        records: dict[str, dict[str, Any]] = {}
        evaluations: dict[str, dict[str, Any]] = {}
        ignored_old: set[str] = set()
        legacy_authorizations = world.details.get("legacy_authorizations") or ()
        if isinstance(legacy_authorizations, str):
            legacy_authorizations = (legacy_authorizations,)
        ignored_old.update(str(x) for x in legacy_authorizations if str(x).strip())

        unverified_facts: set[str] = set()
        for fact in world.external_facts:
            disp = self._get_disposition(
                dispositions, fact.fact_id, fact.revision
            )
            override = dict((disp or {}).get("override") or {})
            status = str(override.get("status", fact.status))
            if status != "verified":
                unverified_facts.add(fact.fact_id)

        synthetic_rights: list[ExecutionRight] = []
        for item in world.responsibilities:
            if item.active_right:
                synthetic_rights.append(
                    ExecutionRight(
                        right_id=f"right:{item.item_id}",
                        title=f"执行权：{item.title}",
                        owner=item.owner,
                        kind="lease",
                        task_ref=item.item_id,
                        active=True,
                        revision=item.revision,
                        scope=item.obligation,
                    )
                )
            old_auth = item.details.get("old_authorization")
            if old_auth:
                ignored_old.add(str(old_auth))
        for pilot in world.pilots:
            if pilot.active_right:
                synthetic_rights.append(
                    ExecutionRight(
                        right_id=f"right:{pilot.pilot_id}",
                        title=f"执行权：{pilot.title}",
                        owner=pilot.owner,
                        kind="lease",
                        task_ref=pilot.pilot_id,
                        active=True,
                        revision=pilot.revision,
                    )
                )
            old_auth = pilot.details.get("old_authorization")
            if old_auth:
                ignored_old.add(str(old_auth))
        for card in world.legacy_cards:
            old_auth = card.details.get("old_authorization")
            if old_auth:
                ignored_old.add(str(old_auth))

        rights_by_id: dict[str, ExecutionRight] = {}
        for right in world.execution_rights:
            rights_by_id[right.right_id] = right
        for right in synthetic_rights:
            rights_by_id.setdefault(right.right_id, right)

        # Responsibilities
        for item in sorted(world.responsibilities, key=lambda r: r.item_id):
            base_rev = item.revision
            disp = self._get_disposition(dispositions, item.item_id, base_rev)
            synthetic_id = f"right:{item.item_id}"
            right_disp = self._get_disposition(
                dispositions, synthetic_id, item.revision
            )
            eval_item = (
                replace(item, active_right=False)
                if item.active_right and right_disp is not None
                else item
            )
            deps = tuple(d for d in item.depends_on if d in unverified_facts)
            evaluated = evaluate_responsibility(
                eval_item,
                disposition=disp,
                unverified_dependencies=deps,
            )
            manifest_item = self._make_item(
                item_id=item.item_id,
                kind=item.kind,
                title=item.title,
                owner=item.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[item.item_id] = evaluated
            records[item.item_id] = {
                "kind": item.kind,
                "record": item,
                "base_revision": base_rev,
            }

        # Legacy cards
        for card in sorted(world.legacy_cards, key=lambda c: c.card_id):
            base_rev = card.revision
            disp = self._get_disposition(dispositions, card.card_id, base_rev)
            evaluated = evaluate_legacy(card, disposition=disp)
            manifest_item = self._make_item(
                item_id=card.card_id,
                kind="legacy_card",
                title=card.title,
                owner=card.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[card.card_id] = evaluated
            records[card.card_id] = {
                "kind": "legacy_card",
                "record": card,
                "base_revision": base_rev,
            }

        # Pilots
        for pilot in sorted(world.pilots, key=lambda p: p.pilot_id):
            base_rev = pilot.revision
            disp = self._get_disposition(dispositions, pilot.pilot_id, base_rev)
            right_disp = self._get_disposition(
                dispositions, f"right:{pilot.pilot_id}", base_rev
            )
            active_right = pilot.active_right and right_disp is None
            evaluated = evaluate_pilot(
                pilot,
                disposition=disp,
                override=(disp or {}).get("override"),
                active_right=active_right,
            )
            manifest_item = self._make_item(
                item_id=pilot.pilot_id,
                kind="pilot",
                title=pilot.title,
                owner=pilot.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[pilot.pilot_id] = evaluated
            records[pilot.pilot_id] = {
                "kind": "pilot",
                "record": pilot,
                "base_revision": base_rev,
            }

        # Execution rights (explicit + synthetic)
        for right in sorted(rights_by_id.values(), key=lambda r: r.right_id):
            base_rev = right.revision
            disp = self._get_disposition(dispositions, right.right_id, base_rev)
            evaluated = evaluate_execution_right(right, disposition=disp)
            if evaluated.get("classification") == "ignored_old_authorization":
                ignored_old.add(right.right_id)
            manifest_item = self._make_item(
                item_id=right.right_id,
                kind="execution_right",
                title=right.title,
                owner=right.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[right.right_id] = evaluated
            records[right.right_id] = {
                "kind": "execution_right",
                "record": right,
                "base_revision": base_rev,
            }

        # In-flight effects
        for effect in sorted(world.in_flight_effects, key=lambda e: e.effect_id):
            base_rev = effect.revision
            disp = self._get_disposition(dispositions, effect.effect_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            evaluated = evaluate_in_flight(
                effect, disposition=disp, override=override or None
            )
            manifest_item = self._make_item(
                item_id=effect.effect_id,
                kind="in_flight",
                title=effect.title,
                owner=effect.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[effect.effect_id] = evaluated
            records[effect.effect_id] = {
                "kind": "in_flight",
                "record": effect,
                "base_revision": base_rev,
            }

        # Maintenance branches
        for branch in sorted(world.branches, key=lambda b: b.branch_id):
            base_rev = branch.revision
            disp = self._get_disposition(dispositions, branch.branch_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            evaluated = evaluate_branch(
                branch, disposition=disp, override=override or None
            )
            manifest_item = self._make_item(
                item_id=branch.branch_id,
                kind="branch",
                title=f"维护分支 {branch.branch_id}",
                owner="manager",
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[branch.branch_id] = evaluated
            records[branch.branch_id] = {
                "kind": "branch",
                "record": branch,
                "base_revision": base_rev,
            }

        # Releases
        for rel in sorted(world.releases, key=lambda r: r.release_id):
            base_rev = rel.revision
            disp = self._get_disposition(dispositions, rel.release_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            evaluated = evaluate_release(
                rel, disposition=disp, override=override or None
            )
            manifest_item = self._make_item(
                item_id=rel.release_id,
                kind="release",
                title=f"发布 {rel.version}",
                owner=rel.remediation_owner or "manager",
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[rel.release_id] = evaluated
            records[rel.release_id] = {
                "kind": "release",
                "record": rel,
                "base_revision": base_rev,
            }

        # Missing release manifest (rebuilt/imported)
        if world.release_manifest_missing:
            item_id = "release-manifest"
            base_rev = int(world.details.get("release_manifest_revision", 1) or 1)
            disp = self._get_disposition(dispositions, item_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            if disp is not None:
                evaluated = evaluate_release(
                    ReleaseRecord(item_id, "", status="unknown"), disposition=disp, override=override
                )
                evaluated["details"] = override
                evaluated["classification"] = disp.get("classification")
            else:
                reason = BlockingReason(
                    code="RELEASE_UNKNOWN",
                    message="导入项目缺少当前发布清单，不能推定未发布",
                    target=item_id,
                    rule="CHG-0042 不能因缺旧清单推定未发布，先查证",
                    alternative="核实真实发布状态并提交 verify（unpublished/published/partial）",
                    remediation="由发布负责人核实并补充清单或查证结果",
                    details={"release_manifest_missing": True},
                )
                evaluated = {
                    "status": "blocking",
                    "resolved": False,
                    "blocking": True,
                    "blocking_reasons": (reason,),
                    "allowed_actions": ("verify",),
                    "recommendation": "缺少发布清单不能推定未发布，先查证",
                    "recommendable": False,
                    "recommended_action": None,
                    "alternatives": ("verify",),
                    "next_action": "核实真实发布状态",
                    "owner": world.details.get("release_owner") or "manager",
                    "impact": "发布状态未知",
                    "evidence_refs": (),
                    "user_visible": True,
                    "details": {"release_manifest_missing": True},
                }
            manifest_item = self._make_item(
                item_id=item_id,
                kind="release_manifest",
                title="当前发布清单",
                owner=str(evaluated.get("owner") or "manager"),
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[item_id] = evaluated
            records[item_id] = {
                "kind": "release_manifest",
                "record": None,
                "base_revision": base_rev,
            }

        # Evidence
        for ev in sorted(world.evidence, key=lambda e: e.evidence_id):
            base_rev = ev.revision
            disp = self._get_disposition(dispositions, ev.evidence_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            evaluated = evaluate_evidence(
                ev, disposition=disp, override=override or None
            )
            manifest_item = self._make_item(
                item_id=ev.evidence_id,
                kind="evidence",
                title=ev.title or ev.evidence_id,
                owner=ev.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[ev.evidence_id] = evaluated
            records[ev.evidence_id] = {
                "kind": "evidence",
                "record": ev,
                "base_revision": base_rev,
            }

        # External facts
        for fact in sorted(world.external_facts, key=lambda f: f.fact_id):
            base_rev = fact.revision
            disp = self._get_disposition(dispositions, fact.fact_id, base_rev)
            override = dict((disp or {}).get("override") or {})
            evaluated = evaluate_external_fact(
                fact, disposition=disp, override=override or None
            )
            manifest_item = self._make_item(
                item_id=fact.fact_id,
                kind="external_fact",
                title=fact.title,
                owner=fact.owner,
                base_revision=base_rev,
                evaluated=evaluated,
                disposition=disp,
            )
            items.append(manifest_item)
            evaluations[fact.fact_id] = evaluated
            records[fact.fact_id] = {
                "kind": "external_fact",
                "record": fact,
                "base_revision": base_rev,
            }

        # Main handoff (always required for a close)
        main_item_id = "main-handoff"
        main_record = world.main_handoff or MainHandoff(
            steward=self.default_steward
        )
        main_base_rev = main_record.revision
        main_disp = self._get_disposition(
            dispositions, main_item_id, main_base_rev
        )
        main_override = dict((main_disp or {}).get("override") or {})
        main_eval = evaluate_main_handoff(
            world.main_handoff,
            disposition=main_disp,
            override=main_override or None,
            default_steward=self.default_steward,
        )
        main_manifest = self._make_item(
            item_id=main_item_id,
            kind="main_handoff",
            title="main 交接",
            owner=str(
                main_override.get("recipient")
                or (world.main_handoff.recipient if world.main_handoff else None)
                or self.default_steward
            ),
            base_revision=main_base_rev,
            evaluated=main_eval,
            disposition=main_disp,
        )
        items.append(main_manifest)
        evaluations[main_item_id] = main_eval
        records[main_item_id] = {
            "kind": "main_handoff",
            "record": world.main_handoff,
            "base_revision": main_base_rev,
        }

        # Reuse the revision-aware right/effect results, including prior settlements.
        linked: dict[str, list[BlockingReason]] = {}
        effect_tasks: dict[str, set[str]] = {}
        for right in rights_by_id.values():
            if right.task_ref:
                linked.setdefault(right.task_ref, []).extend(
                    evaluations[right.right_id]["blocking_reasons"]
                )
                for effect_id in right.in_flight:
                    effect_tasks.setdefault(effect_id, set()).add(right.task_ref)
        for effect in world.in_flight_effects:
            targets = effect_tasks.get(effect.effect_id, set())
            if effect.reference:
                parent = rights_by_id.get(effect.reference)
                if parent is None:
                    targets.add(effect.reference)
                elif parent.task_ref:
                    targets.add(parent.task_ref)
            for target in targets:
                linked.setdefault(target, []).extend(
                    evaluations[effect.effect_id]["blocking_reasons"]
                )
        for index, item in enumerate(items):
            if "terminate" not in item.allowed_actions or not linked.get(item.item_id):
                continue
            existing = {r.code for r in item.blocking_reasons}
            extra = tuple(r for r in linked[item.item_id] if r.code not in existing)
            if extra:
                advice = extra[0].remediation
                items[index] = replace(
                    item, blocking_reasons=item.blocking_reasons + extra,
                    recommendable=False, recommendation=advice,
                )
                evaluations[item.item_id].update(
                    recommendable=False, recommended_action=None, recommendation=advice,
                )
        items.sort(key=lambda i: (i.item_id, i.kind))
        items_tuple = tuple(items)
        blockers: list[BlockingReason] = []
        for item in items_tuple:
            if item.blocking:
                blockers.extend(evaluations[item.item_id].get("blocking_reasons", ()))
        blockers_tuple = tuple(blockers)
        non_recommendable = tuple(
            sorted(
                item.item_id
                for item in items_tuple
                if not evaluations[item.item_id].get("recommendable", True)
            )
        )
        recommendations = tuple(
            DispositionRecommendation(
                item_id=item.item_id,
                recommended_action=evaluations[item.item_id].get(
                    "recommended_action"
                ),
                reason=str(evaluations[item.item_id].get("recommendation") or ""),
                alternatives=tuple(
                    evaluations[item.item_id].get("alternatives") or ()
                ),
                recommendable=bool(
                    evaluations[item.item_id].get("recommendable", True)
                ),
                blocking_codes=tuple(
                    sorted({r.code for r in item.blocking_reasons})
                ),
            )
            for item in items_tuple
        )
        release_state, release_facts = self._release_state_and_facts(
            world, dispositions, evaluations
        )
        main_receipt = self._main_receipt_data(world, dispositions)
        evidence_index = self._evidence_index(world, dispositions)
        remaining_owners = self._remaining_owners(
            items_tuple, include_unresolved=True, include_legacy_ids=True
        )
        delivery_gaps = self._delivery_gaps(items_tuple)
        skipped = self._skipped(world.phase)
        exit_kind = self._exit_kind(world.phase, release_state)
        watermark = world.watermark.to_dict() if world.watermark else None
        manifest_digest = digest_of(
            {
                "project": world.project,
                "roadmap": world.roadmap,
                "rev": world.rev,
                "phase": world.phase,
                "world": world,
                "items": [item.to_dict() for item in items_tuple],
            }
        )
        source_recommendations = tuple(world.recommendations or ())
        return {
            "items": items_tuple,
            "blockers": blockers_tuple,
            "recommendations": recommendations,
            "non_recommendable": non_recommendable,
            "manifest_digest": manifest_digest,
            "release_state": release_state,
            "releases": release_facts,
            "main_receipt": main_receipt,
            "evidence_index": evidence_index,
            "remaining_owners": remaining_owners,
            "delivery_gaps": delivery_gaps,
            "skipped": skipped,
            "exit_kind": exit_kind,
            "watermark": watermark,
            "records": records,
            "evaluations": evaluations,
            "ignored_old_authorizations": tuple(sorted(ignored_old)),
            "source_recommendations": source_recommendations,
        }

    def _manifest_payload(self, built: Mapping[str, Any]) -> dict[str, Any]:
        return jsonable(
            {
                "items": [item.to_dict() for item in built["items"]],
                "blockers": [b.to_dict() for b in built["blockers"]],
                "recommendations": [
                    r.__dict__ for r in built["recommendations"]
                ],
                "non_recommendable": list(built["non_recommendable"]),
                "manifest_digest": built["manifest_digest"],
                "release_state": built["release_state"],
                "releases": list(built["releases"]),
                "main_receipt": built["main_receipt"],
                "evidence_index": list(built["evidence_index"]),
                "remaining_owners": list(built["remaining_owners"]),
                "delivery_gaps": list(built["delivery_gaps"]),
                "skipped": list(built["skipped"]),
                "exit_kind": built["exit_kind"],
                "watermark": built["watermark"],
                "ignored_old_authorizations": list(
                    built["ignored_old_authorizations"]
                ),
                "source_recommendations": list(
                    built["source_recommendations"]
                ),
            }
        )

    def _manifest_summary(self, built: Mapping[str, Any], world: ExitWorldSnapshot) -> dict[str, Any]:
        by_kind: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for item in built["items"]:
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
            by_status[item.status] = by_status.get(item.status, 0) + 1
        return {
            "project": world.project,
            "roadmap": world.roadmap,
            "rev": world.rev,
            "phase": world.phase,
            "item_count": len(built["items"]),
            "blocking_count": sum(1 for i in built["items"] if i.blocking),
            "unresolved_count": sum(1 for i in built["items"] if not i.resolved),
            "non_recommendable_count": len(built["non_recommendable"]),
            "by_kind": by_kind,
            "by_status": by_status,
            "skipped": list(built["skipped"]),
            "release_state": built["release_state"],
            "source_recommendation_count": len(
                built["source_recommendations"]
            ),
        }

    def _inspect_result(
        self, row: Mapping[str, Any], built: Mapping[str, Any]
    ) -> InspectResult:
        return InspectResult(
            exit_id=row["exit_id"],
            project=row["project"],
            roadmap=row["roadmap"],
            rev=int(row["rev"]),
            phase=row["phase"],
            status=row["status"],
            frozen=bool(row["frozen"]),
            manifest_digest=built["manifest_digest"],
            watermark=built["watermark"],
            items=built["items"],
            recommendations=built["recommendations"],
            non_recommendable=built["non_recommendable"],
            blockers=built["blockers"],
            remaining_owners=built["remaining_owners"],
            main_receipt=built["main_receipt"],
            release_state=built["release_state"],
            skipped=built["skipped"],
            closable=not built["blockers"],
            source_recommendations=built["source_recommendations"],
            ignored_old_authorizations=built["ignored_old_authorizations"],
        )

    @staticmethod
    def _decision_fields(value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        names = (
            "user_identity",
            "decision",
            "quote_or_selection",
            "basis",
            "at",
            "credential_valid",
            "manifest_digest",
            "credential_ref",
            "item_id",
            "item_revision",
            "accepted_loss",
            "loss_description",
        )
        out: dict[str, Any] = {}
        for name in names:
            if isinstance(value, Mapping):
                out[name] = value.get(name, None)
            else:
                out[name] = getattr(value, name, None)
        out["decision"] = text(out["decision"]).lower()
        return out

    def _validate_decision_common(
        self,
        decision: Mapping[str, Any],
        *,
        authorized_user: str | None,
        require_digest: bool = False,
    ) -> None:
        if not decision:
            raise ExitError(
                "USER_CONFIRMATION_REQUIRED",
                "需要用户明确决定，禁止默认同意",
                obj="userDecision",
                rule="SPEC-R5-EXIT 最终单独取得用户路标关闭决定",
                alternative="取得明确用户决定后重试",
                remediation="提供含用户身份、原话/选择与时间的决定",
            )
        if decision.get("credential_valid") is not True:
            raise ExitError(
                "USER_CONFIRMATION_INVALID",
                "用户决定凭据无效，需重提",
                obj="userDecision",
                rule="SPEC-R5-EXIT 凭据无效需重提",
                alternative="重新取得有效用户决定",
                remediation="刷新凭据后重新提交",
            )
        user_identity = text(decision.get("user_identity"))
        quote = text(decision.get("quote_or_selection"))
        if not user_identity or not quote:
            raise ExitError(
                "USER_CONFIRMATION_INVALID",
                "用户决定缺少身份或原话/选择",
                obj="userDecision",
                rule="SPEC-R5-EXIT 记录用户身份、原话或选择、时间及依据",
                alternative="补齐用户身份与 quote_or_selection",
                remediation="重新取得完整用户决定",
            )
        if not authorized_user or user_identity != authorized_user:
            raise ExitError(
                "USER_CONFIRMATION_INVALID",
                f"决定人 {user_identity} 与授权用户 {authorized_user} 不一致（禁止代签）",
                obj="userDecision",
                rule="SPEC-R5-EXIT 禁止代签",
                alternative="由授权用户本人决定",
                remediation="取得授权用户本人的决定",
                details={"expected": authorized_user, "actual": user_identity},
            )
        if require_digest and not decision.get("manifest_digest"):
            raise ExitError(
                "USER_CONFIRMATION_INVALID",
                "最终关闭决定必须绑定当前清单摘要",
                obj="userDecision",
                rule="SPEC-R5-EXIT 按最新清单单独取得用户关闭决定",
                alternative="按 Inspect/Settle 返回的最新 manifestDigest 重新取得决定",
                remediation="在决定中提供 manifest_digest",
            )

    @staticmethod
    def _new_exit_id(project: str, roadmap: str, phase: str) -> str:
        clean = lambda s: re_sub_nonword(s)  # noqa: E731
        return f"exit-{clean(project)}-{clean(roadmap)}-{phase.lower()}-{uuid.uuid4().hex[:10]}"

    # --- public operations -------------------------------------------------

    def _check_roadmap(self, conn, roadmap: str, exit_id: str | None = None) -> None:
        closed_id = self.snapshot_port.closed_exit_id(self.project, roadmap)
        if closed_id and closed_id != exit_id:
            raise ExitError(
                "EXIT_ALREADY_CLOSED", f"路标 {roadmap} 已有退出摘要", obj=roadmap,
                rule="不可重新关闭已退出路标", alternative="核对有效快照并读取原回执",
                details={"exit_id": closed_id},
            )
        for active in self.ledger.exits_for_roadmap(conn, self.project, roadmap):
            if active["exit_id"] != exit_id:
                raise ExitError(
                    "EXIT_ALREADY_CLOSED" if active["status"] == "closed" else "CONFLICT",
                    f"路标 {roadmap} 已有收尾或关闭记录", obj=roadmap,
                    rule="同一项目和路标只能有一次有效退出",
                    alternative="按已有 exitId 核对收尾或读取原回执",
                    details={"exit_id": active["exit_id"]},
                )

    def PrepareExit(
        self,
        roadmap: str,
        rev: int,
        phase: str,
        *,
        actor: str | None = None,
        now: Any = None,
    ) -> PrepareExitResult:
        if phase not in PHASES:
            raise ExitError(
                "INVALID_ARGUMENT",
                f"未知阶段：{phase!r}",
                obj="phase",
                rule="阶段必须是 P1–P6 之一",
                alternative="提供真实阶段",
            )
        world = self._load_world(roadmap, int(rev), phase)
        at = self._at(now)
        exit_id = self._new_exit_id(self.project, roadmap, phase)
        with self.ledger.transaction() as conn:
            self._check_roadmap(conn, roadmap)
            dispositions = self._merged_dispositions(
                conn, exit_id, self.project, roadmap
            )
            built = self._build_manifest(world, dispositions)
            watermark = world.watermark.to_dict() if world.watermark else None
            self.ledger.insert_exit(
                conn,
                exit_id=exit_id,
                project=self.project,
                roadmap=roadmap,
                phase=phase,
                rev=int(rev),
                manifest=self._manifest_payload(built),
                manifest_digest=built["manifest_digest"],
                watermark=watermark,
                at=at,
            )
            self.ledger.append_event(
                conn,
                exit_id,
                PREPARE_EVENT_KIND,
                {
                    "roadmap": roadmap,
                    "rev": int(rev),
                    "phase": phase,
                    "manifest_digest": built["manifest_digest"],
                    "actor": actor,
                },
                at,
            )
        return PrepareExitResult(
            exit_id=exit_id,
            project=self.project,
            roadmap=roadmap,
            rev=int(rev),
            phase=phase,
            manifest_digest=built["manifest_digest"],
            snapshot_watermark=watermark,
            items=built["items"],
            recommendations=built["recommendations"],
            non_recommendable=built["non_recommendable"],
            blockers=built["blockers"],
            delivered=tuple(jsonable(world.delivered) or ()),
            skipped=built["skipped"],
            manifest_summary=self._manifest_summary(built, world),
            status="prepared",
            frozen=False,
            source_recommendations=built["source_recommendations"],
            ignored_old_authorizations=built["ignored_old_authorizations"],
        )

    def EnterClosing(
        self,
        exit_id: str,
        user_choice: Any,
        *,
        actor: str | None = None,
        now: Any = None,
    ) -> InspectResult:
        at = self._at(now)
        with self.ledger.transaction() as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row is None:
                raise ExitError(
                    "NO_SUCH_EXIT",
                    f"退出记录不存在：{exit_id}",
                    obj=exit_id,
                    rule="已提交断线按 exitId 取回",
                    alternative="使用 PrepareExit 返回的 exitId",
                )
            if row["status"] == "closed":
                raise ExitError(
                    "EXIT_ALREADY_CLOSED",
                    f"退出 {exit_id} 已关闭，重试只读原回执",
                    obj=exit_id,
                    rule="重试只读原退出回执",
                    alternative="调用 EndRoadmap 或 Inspect 读取原回执",
                )
            if row["status"] == "cancelled":
                raise ExitError(
                    "EXIT_CANCELLED",
                    f"退出 {exit_id} 已取消，需按新租约重新准备",
                    obj=exit_id,
                    rule="取消收尾后按新租约继续",
                    alternative="重新 PrepareExit",
                )
            if row["status"] == "closing":
                raise ExitError(
                    "CONFLICT",
                    f"退出 {exit_id} 已进入收尾",
                    obj=exit_id,
                    rule="收尾已开始并冻结新增工作",
                    alternative="继续 Settle 或 EndRoadmap",
                )
            self._check_roadmap(conn, row["roadmap"], exit_id)
            if row["status"] != "prepared":
                raise ExitError(
                    "EXIT_NOT_PREPARED",
                    f"退出 {exit_id} 状态不可进入收尾：{row['status']}",
                    obj=exit_id,
                    rule="PrepareExit 后可选择进入收尾",
                )
            world = self._load_world(row["roadmap"], int(row["rev"]), row["phase"])
            decision = self._decision_fields(user_choice)
            self._validate_decision_common(
                decision or {}, authorized_user=self.authorized_user or world.authorized_user,
                require_digest=True,
            )
            assert decision is not None
            raw_decision = decision["decision"]
            if raw_decision in {"reject", "rejected", "deny", "denied", "continue", "cancel", "no"}:
                raise ExitError(
                    "USER_CONFIRMATION_DENIED",
                    "用户选择继续，不进入收尾，未冻结新增工作",
                    obj=exit_id,
                    rule="SPEC-R5-EXIT 用户选择继续或进入收尾",
                    alternative="继续当前阶段工作；需要时重新发起退出",
                    remediation="按当前阶段继续，后续再次 PrepareExit",
                )
            if raw_decision not in {"enter_closing", "approve", "approved", "yes", "confirmed"}:
                raise ExitError(
                    "USER_CONFIRMATION_INVALID",
                    f"收尾选择不可识别：{raw_decision or '缺失'}",
                    obj=exit_id,
                    rule="SPEC-R5-EXIT 用户选择进入收尾",
                    alternative="提交 enter_closing 决定",
                    remediation="重新取得用户进入收尾的决定",
                )
            dispositions = self._merged_dispositions(
                conn, exit_id, row["project"], row["roadmap"]
            )
            built = self._build_manifest(world, dispositions)
            if decision["manifest_digest"] != built["manifest_digest"]:
                raise ExitError(
                    "OLD_DECISION",
                    "进入收尾决定针对旧清单摘要，需按最新清单重新选择",
                    obj=exit_id,
                    rule="受影响的决定需重取",
                    alternative="重新 Inspect 并取得最新清单上的用户选择",
                    remediation="按最新 manifestDigest 重新取得收尾选择",
                    details={
                        "decision_digest": decision.get("manifest_digest"),
                        "current_digest": built["manifest_digest"],
                    },
                )
            watermark = world.watermark.to_dict() if world.watermark else None
            self.ledger.update_manifest(
                conn,
                exit_id,
                manifest=self._manifest_payload(built),
                manifest_digest=built["manifest_digest"],
                watermark=watermark,
                at=at,
            )
            self.ledger.mark_closing(
                conn,
                exit_id,
                user={
                    "user_identity": decision.get("user_identity"),
                    "credential_ref": decision.get("credential_ref"),
                    "decision": decision.get("decision"),
                    "quote_or_selection": decision.get("quote_or_selection"),
                    "basis": decision.get("basis"),
                    "at": iso(decision.get("at")) or at,
                    "manifest_digest": built["manifest_digest"],
                },
                at=at,
            )
            self.ledger.append_event(
                conn,
                exit_id,
                ENTER_CLOSING_EVENT_KIND,
                {
                    "user_choice": jsonable(decision),
                    "manifest_digest": built["manifest_digest"],
                    "frozen": True,
                    "actor": actor,
                },
                at,
            )
            updated_row = dict(row)
            updated_row["status"] = "closing"
            updated_row["frozen"] = 1
            return self._inspect_result(updated_row, built)

    def Settle(
        self,
        exit_id: str,
        item_rev: Any,
        action: str,
        receipt: Any = None,
        *,
        actor: str | None = None,
        request_id: str | None = None,
        now: Any = None,
    ) -> SettleResult:
        revision_token = parse_item_revision(item_rev)
        at = self._at(now)
        with self.ledger.transaction() as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row is None:
                raise ExitError(
                    "NO_SUCH_EXIT",
                    f"退出记录不存在：{exit_id}",
                    obj=exit_id,
                    rule="已提交断线按 exitId 取回",
                    alternative="使用 PrepareExit 返回的 exitId",
                )
            if row["status"] == "closed":
                raise ExitError(
                    "EXIT_ALREADY_CLOSED",
                    f"退出 {exit_id} 已关闭，不能继续处置",
                    obj=exit_id,
                    rule="提交后不可编辑，重试只读原回执",
                    alternative="读取原退出回执",
                )
            if row["status"] == "cancelled":
                raise ExitError(
                    "EXIT_CANCELLED",
                    f"退出 {exit_id} 已取消，需按新租约重新准备",
                    obj=exit_id,
                    rule="取消收尾后按新租约继续",
                    alternative="重新 PrepareExit",
                )
            if (self.ledger.get_intent(conn, exit_id)
                    and self.snapshot_port.read_exit_summary(self.project, exit_id) is not None):
                raise ExitError(
                    "CONFLICT", "待核对关闭回执，暂不能处置", obj=exit_id,
                    rule="已提交的关闭决定不得倒带", alternative="先按 exitId 重试 EndRoadmap",
                )
            if row["status"] != "closing":
                raise ExitError(
                    "EXIT_NOT_CLOSING",
                    f"退出 {exit_id} 尚未进入收尾，不能处置清单项",
                    obj=exit_id,
                    rule="SPEC-R5-EXIT 用户选择进入收尾后才冻结新增工作并处置",
                    alternative="先调用 EnterClosing 取得用户进入收尾的决定",
                    remediation="EnterClosing 后重试 Settle",
                )
            world = self._load_world(row["roadmap"], int(row["rev"]), row["phase"])
            dispositions = self._merged_dispositions(
                conn, exit_id, row["project"], row["roadmap"]
            )
            built = self._build_manifest(world, dispositions)
            item = next(
                (
                    i
                    for i in built["items"]
                    if i.item_id == revision_token.item_id
                ),
                None,
            )
            if item is None:
                raise ExitError(
                    "ITEM_NOT_FOUND",
                    f"清单项不存在：{revision_token.item_id}",
                    obj=revision_token.item_id,
                    rule="只处置当前清单开放项",
                    alternative="使用 Inspect 查看当前清单项",
                    details={
                        "available": [i.item_id for i in built["items"]]
                    },
                )
            if item.disposition is not None:
                raise ExitError(
                    "ITEM_ALREADY_DISPOSED",
                    f"清单项 {item.item_id} 已处置",
                    obj=item.item_id,
                    rule="每一步重算清单，已处置项不可重复处置",
                    alternative="查看 remaining 并处置其他项，或进入 EndRoadmap",
                    details={"revision": item.revision},
                )
            if item.revision != revision_token.revision:
                raise ExitError(
                    "STALE_ITEM_REV",
                    f"清单项 {item.item_id} 修订已变化：提供 {revision_token.revision}，当前 {item.revision}",
                    obj=item.item_id,
                    rule="每一步重算清单，受影响的决定需重取",
                    alternative=f"使用 ItemRevision('{item.item_id}', {item.revision})",
                    remediation="Inspect 后按当前修订重新处置",
                    details={
                        "provided": revision_token.revision,
                        "current": item.revision,
                    },
                )
            if action not in item.allowed_actions:
                raise ExitError(
                    "ACTION_NOT_ALLOWED",
                    f"事项 {item.item_id} 不开放动作 {action}",
                    obj=item.item_id,
                    rule="SPEC-R5-EXIT 只开放指定收尾动作",
                    alternative=f"可用动作：{list(item.allowed_actions)}",
                    details={
                        "allowed_actions": list(item.allowed_actions),
                        "resolved": item.resolved,
                    },
                )
            record_info = built["records"].get(item.item_id) or {}
            record = record_info.get("record")
            validated = validate_action(
                item=item,
                record=record,
                action=action,
                receipt=receipt,
                world=world,
                project=row["project"],
                roadmap=row["roadmap"],
                exit_id=exit_id,
                authorized_user=self.authorized_user or world.authorized_user,
                default_steward=self.default_steward,
                now=at,
            )
            request = {
                "project": row["project"],
                "roadmap": row["roadmap"],
                "exit_id": exit_id,
                "item_id": item.item_id,
                "kind": item.kind,
                "action": action,
                "item_revision": item.revision,
                "receipt": jsonable(receipt),
                "override": jsonable(validated["override"]),
                "world_rev": world.rev,
                "watermark": world.watermark.digest if world.watermark else None,
                "actor": actor,
            }
            port_result = self._call_disposition_port(
                action=action,
                item=item,
                request=request,
                validated=validated,
                receipt=receipt,
            )
            disposition_payload = {
                "action": action,
                "receipt": jsonable(receipt),
                "override": jsonable(validated["override"]),
                "classification": validated["classification"],
                "owner": validated["owner"],
                "recommendation": validated["recommendation"],
                "at": at,
                "actor": actor,
                "request_id": request_id,
                "port_result": jsonable(port_result),
            }
            new_revision = item.revision + 1
            self.ledger.record_disposition(
                conn,
                exit_id=exit_id,
                project=row["project"],
                roadmap=row["roadmap"],
                item_id=item.item_id,
                base_revision=item.revision,
                revision=new_revision,
                action=action,
                disposition=disposition_payload,
                at=at,
            )
            self.ledger.append_event(
                conn,
                exit_id,
                SETTLE_EVENT_KIND,
                {
                    "item_id": item.item_id,
                    "action": action,
                    "item_revision": item.revision,
                    "new_revision": new_revision,
                    "classification": validated["classification"],
                    "override": jsonable(validated["override"]),
                    "actor": actor,
                },
                at,
            )
            updated_dispositions = self._merged_dispositions(
                conn, exit_id, row["project"], row["roadmap"]
            )
            built2 = self._build_manifest(world, updated_dispositions)
            watermark = world.watermark.to_dict() if world.watermark else None
            self.ledger.update_manifest(
                conn,
                exit_id,
                manifest=self._manifest_payload(built2),
                manifest_digest=built2["manifest_digest"],
                watermark=watermark,
                at=at,
            )
            remaining = tuple(
                i for i in built2["items"] if not i.resolved
            )
            blocking_codes = tuple(
                sorted(
                    {
                        r.code
                        for i in built2["items"]
                        if i.blocking
                        for r in i.blocking_reasons
                    }
                )
            )
            return SettleResult(
                exit_id=exit_id,
                item_id=item.item_id,
                action=action,
                item_revision=new_revision,
                manifest_digest=built2["manifest_digest"],
                remaining=remaining,
                status="closing",
                settled=True,
                blocking_codes=blocking_codes,
            )

    def _stored_end_result(self, data: Mapping[str, Any]) -> EndRoadmapResult:
        return EndRoadmapResult(
            exit_id=data["exit_id"],
            project=data["project"],
            roadmap=data["roadmap"],
            status=data["status"],
            closed=bool(data["closed"]),
            actual_phase=data.get("actual_phase"),
            skipped=tuple(data.get("skipped") or ()),
            exit_kind=data.get("exit_kind"),
            delivery_gaps=tuple(data.get("delivery_gaps") or ()),
            releases=tuple(data.get("releases") or ()),
            remaining_owners=tuple(data.get("remaining_owners") or ()),
            main_receipt=data.get("main_receipt"),
            evidence_index=tuple(data.get("evidence_index") or ()),
            closed_at=data.get("closed_at"),
            release_state=data.get("release_state") or "unpublished",
            unpublished=bool(data.get("unpublished")),
            user_decision=data.get("user_decision"),
            replayed=bool(data.get("replayed")),
            new_lease_required=bool(data.get("new_lease_required")),
            reason=data.get("reason"),
        )

    def _finish_close(self, conn, intent, receipt, *, replayed):
        exit_id, at = intent["exit_id"], intent["at"]
        payload = intent["result"]
        self.ledger.update_manifest(
            conn, exit_id, manifest=intent["manifest"],
            manifest_digest=intent["manifest_digest"], watermark=intent["watermark"], at=at,
        )
        self.ledger.mark_closed(conn, exit_id, result=payload, at=at)
        event = intent["audit"]
        event["internal_audit"]["snapshot_receipt"] = jsonable(receipt)
        event.update(exit_id=exit_id, result=payload, snapshot_receipt=jsonable(receipt))
        self.ledger.append_event(conn, exit_id, EXIT_EVENT_KIND, event, at)
        self.ledger.delete_intent(conn, exit_id)
        return replace(self._stored_end_result(payload), replayed=replayed)

    def _confirmed_summary(self, intent):
        exit_id = intent["exit_id"]
        row = self.snapshot_port.read_exit_summary(self.project, exit_id)
        if row is None:
            return None
        if (not isinstance(row, Mapping) or row.get("data") != intent["summary"]
                or type(row.get("seq")) is not int
                or row["seq"] != intent["watermark"]["seq"] + 1):
            raise ExitError(
                "CONFLICT", "快照与持久化关闭意图不一致", obj=exit_id,
                rule="按原摘要和水位核对唯一回执", alternative="核查原始提交，禁止覆盖",
            )
        return row

    def _recover_close(self, conn, intent):
        # A committed summary wins even if unrelated facts have since changed.
        exit_id = intent["exit_id"]
        row = self._confirmed_summary(intent)
        if row is None:
            self.ledger.delete_intent(conn, exit_id)
            return None
        receipt = {
            "requestId": intent["request_id"], "sequence": row["seq"], "seq": row["seq"],
            "status": "COMMITTED", "reconciled": True, "replayed": True,
        }
        return self._finish_close(conn, intent, receipt, replayed=True)

    def _commit_close(self, exit_id, manifest_digest):
        with self.ledger.transaction() as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row["status"] == "closed":
                return replace(self._stored_end_result(json.loads(row["final_result_json"])), replayed=True)
            intent = self.ledger.get_intent(conn, exit_id)
            if not intent or intent["manifest_digest"] != manifest_digest:
                raise ExitError(
                    "CONFLICT", "关闭意图已变化", obj=exit_id,
                    rule="仅提交本次复核的决定", alternative="重新核对退出状态",
                )
            self._check_roadmap(conn, row["roadmap"], exit_id)
            world = self._load_world(row["roadmap"], int(row["rev"]), row["phase"])
            dispositions = self._merged_dispositions(conn, exit_id, self.project, row["roadmap"])
            built = self._build_manifest(world, dispositions)
            if built["manifest_digest"] != manifest_digest or built["blockers"]:
                raise ExitError(
                    "STALE_MANIFEST", "持久化意图后清单已变化", obj=exit_id,
                    rule="提交前须排他复核最新责任与水位", alternative="重新 Inspect 并取得决定",
                )
            receipt = self.snapshot_port.commit_exit_summary(
                self.project, exit_id, intent["summary"], intent["request_id"],
                expected_watermark=intent["watermark"],
            )
            committed = self._confirmed_summary(intent)
            # StateStore reports result.status, the local port reports status.
            # When both are present they must agree.
            nested = get_field(receipt, "result", {})
            status = get_field(receipt, "status", get_field(nested, "status"))
            if (committed is None or not isinstance(receipt, Mapping)
                    or status != "COMMITTED"
                    or get_field(nested, "status", status) != status
                    or receipt.get("requestId") != intent["request_id"]
                    or type(receipt.get("seq")) is not int
                    or receipt["seq"] != committed["seq"]
                    or receipt.get("sequence", committed["seq"]) != committed["seq"]):
                raise ExitError(
                    "CONFLICT", "关闭回执或对应快照尚未核实", obj=exit_id,
                    rule="不得推定提交成功", alternative="按 exitId 核对原提交",
                )
            return self._finish_close(conn, intent, receipt, replayed=False)

    def EndRoadmap(
        self,
        exit_id: str,
        manifest_digest: str,
        user_decision: Any,
        *,
        actor: str | None = None,
        request_id: str | None = None,
        now: Any = None,
    ) -> EndRoadmapResult:
        at = self._at(now)
        replay_result: EndRoadmapResult | None = None
        result: EndRoadmapResult | None = None
        with self.ledger.transaction() as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row is None:
                raise ExitError(
                    "NO_SUCH_EXIT",
                    f"退出记录不存在：{exit_id}",
                    obj=exit_id,
                    rule="已提交断线按 exitId 取回",
                    alternative="使用 PrepareExit 返回的 exitId",
                )
            if row["status"] == "closed":
                stored = json.loads(row["final_result_json"]) if row["final_result_json"] else {}
                replay_result = replace(
                    self._stored_end_result(stored), replayed=True
                )
            elif row["status"] == "cancelled":
                raise ExitError(
                    "EXIT_CANCELLED",
                    f"退出 {exit_id} 已取消，需重新 PrepareExit 并按新租约继续",
                    obj=exit_id,
                    rule="取消收尾后按新租约继续",
                    alternative="重新 PrepareExit",
                    details={"reason": row.get("cancel_reason")},
                )
            else:
                if row["status"] != "closing":
                    raise ExitError(
                        "EXIT_NOT_CLOSING",
                        f"退出 {exit_id} 尚未进入收尾，不能关闭",
                        obj=exit_id,
                        rule="SPEC-R5-EXIT 用户选择进入收尾后才冻结新增工作；最终关闭需单独决定",
                        alternative="先 EnterClosing 并完成逐项处置",
                    )
                self._check_roadmap(conn, row["roadmap"], exit_id)
                intent = self.ledger.get_intent(conn, exit_id)
                if intent:
                    recovered = self._recover_close(conn, intent)
                    if recovered:
                        return recovered
                world = self._load_world(
                    row["roadmap"], int(row["rev"]), row["phase"]
                )
                dispositions = self._merged_dispositions(
                    conn, exit_id, row["project"], row["roadmap"]
                )
                built = self._build_manifest(world, dispositions)
                decision = self._decision_fields(user_decision)
                self._validate_decision_common(
                    decision or {},
                    authorized_user=self.authorized_user or world.authorized_user,
                )
                assert decision is not None
                raw_decision = decision["decision"]
                if raw_decision in {"reject", "rejected", "deny", "denied", "cancel", "no"}:
                    result = self._build_cancel_result(
                        row, built, decision
                    )
                    payload = result.to_dict()
                    self.ledger.update_manifest(
                        conn,
                        exit_id,
                        manifest=self._manifest_payload(built),
                        manifest_digest=built["manifest_digest"],
                        watermark=built["watermark"],
                        at=at,
                    )
                    self.ledger.mark_cancelled(
                        conn,
                        exit_id,
                        result=payload,
                        reason="user_rejected",
                        at=at,
                    )
                    self.ledger.append_event(
                        conn,
                        exit_id,
                        CANCEL_EVENT_KIND,
                        {
                            "user_decision": jsonable(decision),
                            "reason": "user_rejected",
                            "manifest_digest": built["manifest_digest"],
                            "preserved_dispositions": [
                                i.item_id
                                for i in built["items"]
                                if i.disposition is not None
                            ],
                        },
                        at,
                    )
                else:
                    entry = json.loads(row["closing_user_json"] or "{}")
                    entry_ref = text(entry.get("credential_ref"))
                    if (raw_decision != "close"
                            or (entry_ref and entry_ref == text(decision.get("credential_ref")))
                            or (entry.get("decision") == raw_decision
                                and entry.get("quote_or_selection") == decision["quote_or_selection"]
                                and entry.get("manifest_digest") == decision["manifest_digest"])):
                        raise ExitError(
                            "USER_CONFIRMATION_INVALID",
                            "须取得独立的 close 决定，不能复用收尾选择或凭据",
                            obj="userDecision",
                            rule="SPEC-R5-EXIT 最终单独取得用户路标关闭决定",
                            alternative="提交 close 或 reject",
                            remediation="重新取得明确用户决定",
                        )
                    if not decision.get("manifest_digest"):
                        raise ExitError(
                            "USER_CONFIRMATION_INVALID",
                            "最终关闭决定必须绑定当前清单摘要",
                            obj="userDecision",
                            rule="SPEC-R5-EXIT 按最新清单单独取得用户路标关闭决定",
                            alternative="按最新 manifestDigest 重新取得决定",
                            remediation="在决定中提供 manifest_digest",
                        )
                    if decision["manifest_digest"] != built["manifest_digest"]:
                        raise ExitError(
                            "OLD_DECISION",
                            "用户关闭决定针对旧清单摘要，需按最新清单重取",
                            obj=exit_id,
                            rule="每一步重算清单，受影响的决定需重取",
                            alternative="Inspect 获取最新 manifestDigest 后重新取得用户决定",
                            remediation="按最新清单重新确认",
                            details={
                                "decision_digest": decision["manifest_digest"],
                                "current_digest": built["manifest_digest"],
                                "stored_digest": row.get("manifest_digest"),
                            },
                        )
                    if str(manifest_digest) != built["manifest_digest"]:
                        raise ExitError(
                            "STALE_MANIFEST",
                            "提交的清单摘要与事务内重算清单不一致",
                            obj=exit_id,
                            rule="SPEC-R5-EXIT 以项目排他事务复查最新水位和责任",
                            alternative="Inspect 获取最新清单摘要并重新确认",
                            remediation="按最新清单重算处置与决定",
                            details={
                                "provided": manifest_digest,
                                "current": built["manifest_digest"],
                                "stored": row.get("manifest_digest"),
                            },
                        )
                    if built["blockers"]:
                        blocking = [b.to_dict() for b in built["blockers"]]
                        raise ExitError(
                            "EXIT_BLOCKED",
                            f"路标退出仍被 {len(built['blockers'])} 项阻塞，不能关闭",
                            obj=exit_id,
                            rule="SPEC-R5-EXIT 事务核对无悬空责任与有效权利；未决留在当前阶段",
                            alternative="逐项 Settle 解除阻塞；未决项列阻塞原因、负责人和重试动作",
                            remediation="按 blocking_reasons 逐项处置后重新确认清单与决定",
                            details={
                                "blocking_reasons": blocking,
                                "remaining_owners": list(
                                    built["remaining_owners"]
                                ),
                                "manifest_digest": built["manifest_digest"],
                                "exit_id": exit_id,
                            },
                        )
                    result = self._build_closed_result(
                        row, world, built, decision, at
                    )
                    if self.fault_hook is not None:
                        self.fault_hook("before_commit")
                    summary = {
                        "exitId": exit_id,
                        "project": row["project"],
                        "roadmap": row["roadmap"],
                        "actualPhase": row["phase"],
                        "skipped": list(built["skipped"]),
                        "exitKind": built["exit_kind"],
                        "deliveryGaps": list(built["delivery_gaps"]),
                        "remainingOwners": list(built["remaining_owners"]),
                        "mainReceipt": built["main_receipt"],
                        "evidenceIndex": list(built["evidence_index"]),
                        "releaseState": built["release_state"],
                        "releases": list(built["releases"]),
                        "userDecision": jsonable(decision),
                        "closedAt": at,
                    }
                    self.ledger.save_intent(
                        conn, exit_id=exit_id, project=self.project, roadmap=row["roadmap"],
                        manifest_digest=built["manifest_digest"], request_id=f"exit-summary:{exit_id}",
                        summary=summary, result=result.to_dict(),
                        audit={
                            "internal_audit": self._internal_audit(row, world, built, decision, at, None),
                            "request_id": request_id, "actor": actor,
                        },
                        manifest=self._manifest_payload(built), watermark=built["watermark"], at=at,
                    )
        if replay_result is not None:
            return replay_result
        assert result is not None
        if result.closed:
            result = self._commit_close(exit_id, manifest_digest)
        if self.fault_hook is not None:
            self.fault_hook("after_commit")
        return result

    def _build_closed_result(
        self,
        row: Mapping[str, Any],
        world: ExitWorldSnapshot,
        built: Mapping[str, Any],
        decision: Mapping[str, Any],
        at: str,
    ) -> EndRoadmapResult:
        remaining_owners = self._remaining_owners(
            built["items"], include_unresolved=True, include_legacy_ids=False
        )
        return EndRoadmapResult(
            exit_id=row["exit_id"],
            project=row["project"],
            roadmap=row["roadmap"],
            status="closed",
            closed=True,
            actual_phase=row["phase"],
            skipped=built["skipped"],
            exit_kind=built["exit_kind"],
            delivery_gaps=built["delivery_gaps"],
            releases=built["releases"],
            remaining_owners=remaining_owners,
            main_receipt=built["main_receipt"],
            evidence_index=built["evidence_index"],
            closed_at=at,
            release_state=built["release_state"],
            unpublished=built["release_state"] == "unpublished",
            user_decision=jsonable(decision),
            replayed=False,
            new_lease_required=False,
            reason=None,
        )

    def _build_cancel_result(
        self,
        row: Mapping[str, Any],
        built: Mapping[str, Any],
        decision: Mapping[str, Any],
    ) -> EndRoadmapResult:
        remaining_owners = self._remaining_owners(
            built["items"], include_unresolved=True, include_legacy_ids=False
        )
        return EndRoadmapResult(
            exit_id=row["exit_id"],
            project=row["project"],
            roadmap=row["roadmap"],
            status="cancelled",
            closed=False,
            actual_phase=row["phase"],
            skipped=built["skipped"],
            exit_kind=None,
            delivery_gaps=built["delivery_gaps"],
            releases=built["releases"],
            remaining_owners=remaining_owners,
            main_receipt=built["main_receipt"],
            evidence_index=built["evidence_index"],
            closed_at=None,
            release_state=built["release_state"],
            unpublished=built["release_state"] == "unpublished",
            user_decision=jsonable(decision),
            replayed=False,
            new_lease_required=True,
            reason="user_rejected",
        )

    @staticmethod
    def _internal_audit(
        row: Mapping[str, Any],
        world: ExitWorldSnapshot,
        built: Mapping[str, Any],
        decision: Mapping[str, Any],
        at: str,
        snapshot_receipt: Any,
    ) -> dict[str, Any]:
        return jsonable(
            {
                "exit_id": row["exit_id"],
                "project": row["project"],
                "roadmap": row["roadmap"],
                "actual_phase": row["phase"],
                "rev": row["rev"],
                "skipped": list(built["skipped"]),
                "exit_kind": built["exit_kind"],
                "release_state": built["release_state"],
                "watermark": built["watermark"],
                "items": [item.to_dict() for item in built["items"]],
                "original_release_steps": {
                    rel.release_id: jsonable(rel.steps) for rel in world.releases if rel.steps
                },
                "dispositions": [
                    item.disposition
                    for item in built["items"]
                    if item.disposition is not None
                ],
                "delivery_gaps": list(built["delivery_gaps"]),
                "releases": list(built["releases"]),
                "remaining_owners": list(built["remaining_owners"]),
                "main_receipt": built["main_receipt"],
                "evidence_index": list(built["evidence_index"]),
                "user_decision": decision,
                "ignored_old_authorizations": list(
                    built["ignored_old_authorizations"]
                ),
                "source_recommendations": list(
                    built["source_recommendations"]
                ),
                "snapshot_receipt": snapshot_receipt,
                "closed_at": at,
            }
        )

    def Inspect(
        self,
        exit_id: str,
        *,
        audience: str = "internal",
        refresh: bool = True,
        now: Any = None,
    ) -> InspectResult:
        at = self._at(now)
        with self.ledger.transaction(write=refresh) as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row is None:
                raise ExitError(
                    "NO_SUCH_EXIT",
                    f"退出记录不存在：{exit_id}",
                    obj=exit_id,
                    rule="已提交断线按 exitId 取回",
                    alternative="使用 PrepareExit 返回的 exitId",
                )
            if row["status"] in {"closed", "cancelled"}:
                stored = (
                    json.loads(row["final_result_json"])
                    if row["final_result_json"]
                    else {}
                )
                audit = None
                if audience == "internal":
                    for ev in self.ledger.events_for_exit(conn, exit_id):
                        if ev["kind"] == EXIT_EVENT_KIND:
                            audit = ev["payload"].get("internal_audit")
                            break
                return InspectResult(
                    exit_id=row["exit_id"],
                    project=row["project"],
                    roadmap=row["roadmap"],
                    rev=int(row["rev"]),
                    phase=row["phase"],
                    status=row["status"],
                    frozen=bool(row["frozen"]),
                    manifest_digest=row["manifest_digest"],
                    watermark=json.loads(row["watermark_json"])
                    if row["watermark_json"]
                    else None,
                    items=(),
                    recommendations=(),
                    non_recommendable=(),
                    blockers=(),
                    remaining_owners=tuple(
                        stored.get("remaining_owners") or ()
                    ),
                    main_receipt=stored.get("main_receipt"),
                    release_state=str(
                        stored.get("release_state") or "unpublished"
                    ),
                    skipped=tuple(stored.get("skipped") or ()),
                    closable=row["status"] == "closed",
                    result=stored,
                    internal_audit=audit,
                    replayed=row["status"] == "closed",
                )
            world = self._load_world(
                row["roadmap"], int(row["rev"]), row["phase"]
            )
            dispositions = self._merged_dispositions(
                conn, exit_id, row["project"], row["roadmap"]
            )
            built = self._build_manifest(world, dispositions)
            if refresh and row["status"] in {"prepared", "closing"}:
                self.ledger.update_manifest(
                    conn,
                    exit_id,
                    manifest=self._manifest_payload(built),
                    manifest_digest=built["manifest_digest"],
                    watermark=built["watermark"],
                    at=at,
                )
            return self._inspect_result(row, built)

    def CheckAdmission(
        self,
        roadmap: str,
        operation: str,
        *,
        project: str | None = None,
    ) -> AdmissionDecision:
        project_id = self.project if project is None else project
        if project_id != self.project:
            raise ExitError(
                "PROJECT_MISMATCH", "准入查询项目与绑定项目不一致", obj=project_id,
                rule="禁止跨项目查询", alternative="使用本项目实例",
            )
        allowed_operations = {
            "settle",
            "keep",
            "transfer",
            "terminate",
            "revoke",
            "verify",
            "end_roadmap",
            "inspect",
            "enter_closing",
            "cancel_exit",
            "audit",
            "query",
        }
        with self.ledger.transaction(write=False) as conn:
            active = self.ledger.active_closing(conn, project_id, roadmap)
            if not active:
                return AdmissionDecision(
                    allowed=True,
                    operation=operation,
                    reason="no frozen closing exit",
                    frozen=False,
                )
            active_exit = active[0]
            if operation in allowed_operations:
                return AdmissionDecision(
                    allowed=True,
                    operation=operation,
                    reason="audited closing action allowed while frozen",
                    exit_id=active_exit["exit_id"],
                    frozen=True,
                )
            return AdmissionDecision(
                allowed=False,
                operation=operation,
                reason=(
                    "进入收尾后冻结新派发和发布，只允许有审计的收尾动作"
                ),
                exit_id=active_exit["exit_id"],
                frozen=True,
            )

    def IsFrozen(self, roadmap: str, *, project: str | None = None) -> bool:
        decision = self.CheckAdmission(
            roadmap, "inspect", project=project
        )
        return bool(decision.frozen)

    def Audit(self, exit_id: str) -> list[dict[str, Any]]:
        with self.ledger.transaction(write=False) as conn:
            row = self.ledger.get_exit(conn, exit_id)
            if row is None:
                raise ExitError(
                    "NO_SUCH_EXIT",
                    f"退出记录不存在：{exit_id}",
                    obj=exit_id,
                    rule="已提交断线按 exitId 取回",
                )
            return self.ledger.events_for_exit(conn, exit_id)

    def CheckCompatibility(
        self, exit_kind: str, supported_kinds: Any
    ) -> CompatibilityDecision:
        return check_exit_compatibility(exit_kind, supported_kinds)

    def RollbackPreview(self, exit_id: str) -> dict[str, Any]:
        events = self.Audit(exit_id)
        closed = next(
            (ev for ev in events if ev["kind"] == EXIT_EVENT_KIND), None
        )
        if closed is None:
            raise ExitError(
                "EXIT_NOT_CLOSING",
                f"退出 {exit_id} 尚无已关闭退出事件，仍处收尾状态",
                obj=exit_id,
                rule="旧工具无法解释退出类型则只读，回退保留新事件和撤权",
                alternative="Inspect 当前收尾状态并完成或取消收尾",
            )
        payload = closed.get("payload") or {}
        audit = payload.get("internal_audit") or {}
        preview = rollback_preview(payload)
        compat = check_exit_compatibility(
            str(audit.get("exit_kind") or ""), EXIT_KINDS
        )
        preview["compatible_with_current"] = compat.compatible
        return preview


def re_sub_nonword(value: str) -> str:
    import re

    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    return cleaned.strip("-") or "x"
