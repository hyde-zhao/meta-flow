"""Write-side commands: Decide, Notify and author-registered requirement edits."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from .access import resolve_viewer
from .errors import (
    BLOCKED,
    CONFLICT,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    NOT_FOUND,
    REFRESH_REQUIRED,
    ViewError,
)
from .models import (
    CAP_DECIDE,
    CAP_NOTIFY,
    CAP_READ,
    DecisionBinding,
    DecisionRecord,
    Viewer,
)
from .progress import evaluate_source
from .render import notification_payload
from .util import deep_copy_json, digest_of, parse_time


def _next_rev(value: str) -> str:
    text = str(value or "r1")
    if text.startswith("r") and text[1:].isdigit():
        return f"r{int(text[1:]) + 1}"
    if text.isdigit():
        return str(int(text) + 1)
    return f"{text}.1"


def _parse_actor_proof(proof: Any, option_id: str, *, project: str) -> dict[str, Any]:
    if isinstance(proof, Mapping):
        data = dict(proof)
    elif hasattr(proof, "to_dict"):
        data = dict(proof.to_dict())
    else:
        keys = (
            "user_identity",
            "userIdentity",
            "decision",
            "choice",
            "optionId",
            "quote_or_selection",
            "quoteOrSelection",
            "basis",
            "credential_valid",
            "credentialValid",
            "credential_ref",
            "credentialRef",
            "at",
            "project",
        )
        data = {key: getattr(proof, key) for key in keys if hasattr(proof, key)}

    def pick(*names: str) -> Any:
        for name in names:
            if name in data and data[name] is not None:
                return data[name]
        return None

    user_identity = str(pick("user_identity", "userIdentity", "user", "actor") or "").strip()
    choice = str(pick("decision", "choice", "optionId", "selected") or "").strip()
    quote = str(pick("quote_or_selection", "quoteOrSelection", "quote", "selection") or "").strip()
    basis = str(pick("basis", "reason") or "").strip()
    credential_valid = pick("credential_valid", "credentialValid", "valid")
    credential_ref = str(pick("credential_ref", "credentialRef") or "").strip()
    at_raw = pick("at", "time")
    proof_project = str(pick("project", "projectId") or "").strip()

    def reject(reason: str, message: str) -> ViewError:
        return ViewError(
            DENIED,
            message,
            obj=option_id,
            rule=reason,
            alternative="提供当前用户的明确选择、原话/选项、依据与有效凭据后重试",
            details={"missing": [name for name, value in {
                "user_identity": user_identity,
                "choice": choice,
                "quote_or_selection": quote,
                "basis": basis,
            }.items() if not value]},
        )

    if not user_identity:
        raise reject("proof_identity_missing", "actorProof 缺少用户身份")
    if not choice:
        raise reject("proof_choice_missing", "actorProof 缺少明确选择")
    if choice != option_id:
        raise ViewError(
            DENIED,
            "actorProof 的选择与 optionId 不一致",
            obj=option_id,
            rule="proof_choice_mismatch",
            alternative="按实际选择重新提交 optionId 与 actorProof",
            details={"optionId": option_id, "choice": choice},
        )
    if not quote:
        raise reject("proof_quote_missing", "actorProof 缺少用户原话或选项")
    if not basis:
        raise reject("proof_basis_missing", "actorProof 缺少决定依据")
    if credential_valid is not True:
        raise ViewError(
            DENIED,
            "actorProof 凭据无效，拒绝绑定决定",
            obj=option_id,
            rule="proof_credential_invalid",
            alternative="重新取得有效用户确认凭据后重试",
            details={"credentialValid": credential_valid},
        )
    if proof_project and proof_project != project:
        raise ViewError(
            DENIED,
            "actorProof 项目绑定不一致",
            obj=option_id,
            rule="proof_project_mismatch",
            alternative="在对应项目会话内重新确认",
            details={"expected": project, "actual": proof_project},
        )
    # Explicit proof time only participates in the idempotency digest. A missing
    # time must not default to wall-clock seconds, otherwise an identical replay
    # across a second boundary would be misclassified as an idempotency conflict.
    at_value = ""
    if at_raw is not None and str(at_raw).strip() != "":
        parsed = parse_time(at_raw)
        if parsed is None:
            raise ViewError(
                DENIED,
                "actorProof 时间格式无效",
                obj=option_id,
                rule="proof_time_invalid",
                alternative="提供 ISO-8601 时间后重试",
                details={"at": str(at_raw)},
            )
        at_value = parsed.isoformat().replace("+00:00", "Z")
    return {
        "user_identity": user_identity,
        "choice": choice,
        "quote_or_selection": quote,
        "basis": basis,
        "credential_valid": True,
        "credential_ref": credential_ref,
        "at": at_value,
    }


class CommandMixin:
    """Decide, Notify and RegisterRequirementEdit."""

    def Decide(
        self,
        optionId: str,
        scopeRev: Any,
        actorProof: Any,
        *,
        viewer: Viewer | None = None,
        request_id: str | None = None,
        project: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        if project is not None and project != self.project:
            raise ViewError(
                DENIED,
                "项目绑定不一致，拒绝跨项目决定",
                obj=str(project),
                rule="project_boundary",
                alternative="在对应项目内执行决定",
                details={"expected": self.project, "actual": project},
            )
        resolved = resolve_viewer(self.project, "local", viewer, required_capabilities=(CAP_DECIDE,))
        if isinstance(scopeRev, bool) or not isinstance(scopeRev, int):
            raise ViewError(
                INVALID_ARGUMENT,
                "scopeRev 必须是整数",
                obj=str(scopeRev),
                rule="scope_rev_invalid",
                alternative="传入读取视图得到的 scopeRev 整数",
            )
        proof = _parse_actor_proof(actorProof, str(optionId), project=self.project)
        proof_at = proof["at"]
        digest_proof = {key: value for key, value in proof.items() if key != "at" or value}
        params_digest = digest_of(
            {
                "optionId": optionId,
                "scopeRev": scopeRev,
                "proof": digest_proof,
                "viewer": resolved.subject,
            }
        )
        if request_id:
            key = f"decide:{request_id}"
            if key in self._decide_receipts:
                stored_digest, receipt = self._decide_receipts[key]
                if stored_digest != params_digest:
                    raise ViewError(
                        IDEMPOTENCY_CONFLICT,
                        "同一请求号下参数不同，拒绝重复绑定",
                        obj=str(request_id),
                        rule="idempotency_conflict",
                        alternative="使用新请求号或按原请求核对回执",
                    )
                replayed = deep_copy_json(receipt)
                replayed["replayed"] = True
                return replayed
        decision: DecisionRecord | None = None
        option = None
        for candidate in sorted(self._source.decisions, key=lambda item: item.decision_id):
            for item in candidate.options:
                if item.option_id == optionId:
                    decision = candidate
                    option = item
                    break
            if decision is not None:
                break
        if decision is None or option is None or decision.closed or not decision.audience_visible or not option.audience_visible:
            raise ViewError(
                NOT_FOUND,
                "未找到对应决策选项",
                obj=str(optionId),
                rule="option_not_found",
                alternative="核对当前设计与决策视图后重试",
            )
        if scopeRev < decision.scope_rev:
            raise ViewError(
                REFRESH_REQUIRED,
                "旧快照只准重读，scopeRev 已过期",
                obj=decision.decision_id,
                rule="stale_scope_rev",
                alternative="重新读取最新视图后使用当前 scopeRev 再决定",
                details={"supplied": scopeRev, "current": decision.scope_rev},
            )
        if scopeRev > decision.scope_rev:
            raise ViewError(
                CONFLICT,
                "scopeRev 超出当前决定范围",
                obj=decision.decision_id,
                rule="scope_rev_unknown",
                alternative="使用读取视图返回的当前 scopeRev",
                details={"supplied": scopeRev, "current": decision.scope_rev},
            )
        if decision.status == "decided":
            raise ViewError(
                CONFLICT,
                "该决定已绑定，旧快照只准重读",
                obj=decision.decision_id,
                rule="decision_already_bound",
                alternative="重新读取最新视图，确认是否仍有待决范围",
                details={"selectedOptionId": decision.selected_option_id, "scopeRev": decision.scope_rev},
            )
        if decision.status in {"informational", "deferred"}:
            raise ViewError(
                CONFLICT,
                "该决策当前不在可决定状态",
                obj=decision.decision_id,
                rule="decision_not_open",
                alternative="按当前状态重新读取设计与决策视图",
                details={"status": decision.status},
            )
        progress = evaluate_source(self._source)
        related_gaps = []
        for gap in progress["gaps"]:
            if (
                gap["gap_id"] in decision.related_gap_ids
                or decision.decision_id in gap["affected_decision_ids"]
                or (gap["capability_id"] and gap["capability_id"] in decision.related_capability_ids)
                or (gap["goal_id"] and gap["goal_id"] in decision.related_goal_ids)
            ):
                related_gaps.append(gap)
        blocked = [gap for gap in related_gaps if gap["type"] == "missing_evidence"]
        if blocked:
            raise ViewError(
                BLOCKED,
                "依赖证据缺失，暂缓决定",
                obj=decision.decision_id,
                rule="decision_deferred_by_evidence",
                alternative="先补证或核对证据后重新读取视图再决定",
                details={"gaps": [gap["gap_id"] for gap in blocked]},
            )
        bound_at = parse_time(now) if now else None
        decided_at = bound_at.isoformat().replace("+00:00", "Z") if bound_at else self._clock()
        binding = DecisionBinding(
            option_id=optionId,
            cost=option.cost,
            impact=option.impact,
            deadline=option.deadline or decision.deadline,
            alternatives=option.alternatives,
            user_identity=proof["user_identity"],
            quote_or_selection=proof["quote_or_selection"],
            basis=proof["basis"],
            decided_at=decided_at,
            scope_rev=decision.scope_rev,
            credential_ref=proof["credential_ref"],
        )
        old_scope_rev = decision.scope_rev
        updated_decision = replace(
            decision,
            status="decided",
            selected_option_id=optionId,
            binding=binding,
            scope_rev=old_scope_rev + 1,
        )
        updated_decisions = tuple(
            sorted(
                (
                    updated_decision if item.decision_id == decision.decision_id else item
                    for item in self._source.decisions
                ),
                key=lambda item: item.decision_id,
            )
        )
        new_source = replace(self._source, decisions=updated_decisions)
        snapshot = self._install_source(new_source, as_of=decided_at)
        receipt = {
            "operation": "Decide",
            "operationId": f"decide-{params_digest[:12]}",
            "project": self.project,
            "decisionId": decision.decision_id,
            "optionId": optionId,
            "scopeRev": old_scope_rev,
            "newScopeRev": updated_decision.scope_rev,
            "status": "decided",
            "binding": binding.to_dict(),
            "proof": {
                "userIdentity": proof["user_identity"],
                "quoteOrSelection": proof["quote_or_selection"],
                "basis": proof["basis"],
                "credentialRef": proof["credential_ref"],
                "at": proof_at or decided_at,
            },
            "nextOwner": updated_decision.owner,
            "nextOwnerRole": updated_decision.owner_role,
            "seq": snapshot.seq,
            "snapshot": snapshot.to_dict(),
            "time": decided_at,
            "replayed": False,
        }
        if request_id:
            self._decide_receipts[f"decide:{request_id}"] = (params_digest, deep_copy_json(receipt))
        return receipt

    decide = Decide

    def Notify(
        self,
        eventId: str,
        audience: str,
        *,
        viewer: Viewer | None = None,
        request_id: str | None = None,
        online: bool = True,
        project: str | None = None,
    ) -> dict[str, Any]:
        if project is not None and project != self.project:
            raise ViewError(
                DENIED,
                "项目绑定不一致，拒绝跨项目投递",
                obj=str(project),
                rule="project_boundary",
                alternative="在对应项目内投递通知",
                details={"expected": self.project, "actual": project},
            )
        resolved = resolve_viewer(
            self.project,
            audience,
            viewer,
            required_capabilities=(CAP_READ, CAP_NOTIFY),
        )
        now = self._clock()
        params_digest = digest_of(
            {
                "eventId": eventId,
                "audience": audience,
                "viewer": resolved.to_dict(),
                "online": bool(online),
            }
        )
        key = f"notify:{request_id}"
        event_key = f"notify-event:{eventId}:{audience}"
        previous = self._notify_receipts.get(key) if request_id else None
        if previous and previous[0] != params_digest:
            raise ViewError(
                IDEMPOTENCY_CONFLICT,
                "同一请求号下通知参数不同",
                obj=str(request_id),
                rule="idempotency_conflict",
                alternative="使用新请求号或按原请求核对回执",
            )
        previous = previous or self._notify_receipts.get(event_key)

        def _terminal(receipt: dict[str, Any]) -> dict[str, Any]:
            entry = (params_digest, deep_copy_json(receipt))
            if request_id:
                self._notify_receipts.setdefault(key, entry)
            self._notify_receipts.setdefault(event_key, entry)
            return receipt

        item = self._notifications.get(str(eventId))
        not_found = {
            "operation": "Notify",
            "operationId": f"notify-{params_digest[:12]}",
            "project": self.project,
            "eventId": str(eventId),
            "audience": audience,
            "delivered": False,
            "status": "not_found",
            "reason": "not_found",
            "item": None,
            "seq": self._current.seq,
            "time": now,
            "replayed": False,
        }
        if item is None or not self._notification_visible(item, audience):
            return _terminal(not_found)
        if not online:
            return {
                "operation": "Notify",
                "operationId": f"notify-{params_digest[:12]}",
                "project": self.project,
                "eventId": str(eventId),
                "audience": audience,
                "delivered": False,
                "status": "held",
                "reason": "offline_unverified",
                "item": None,
                "seq": self._current.seq,
                "time": now,
                "replayed": False,
            }
        status = self._notification_status(item)
        # Replays still need current visibility and a live target. Never emit
        # a cached message after closure, revocation or a redaction change.
        if previous and status == "open":
            replayed = deep_copy_json(previous[1])
            replayed["replayed"] = True
            if replayed["item"] != notification_payload(item, audience, self._source):
                replayed["item"] = None
            return _terminal(replayed)
        if status == "open" and item.dequeued:
            status = "dequeued"
        if status != "open":
            if status != "dequeued":
                self._notifications[item.event_id] = replace(item, revoked=True)
            suppressed = {
                "operation": "Notify",
                "operationId": f"notify-{params_digest[:12]}",
                "project": self.project,
                "eventId": str(eventId),
                "audience": audience,
                "delivered": False,
                "status": "suppressed",
                "reason": "already_delivered" if status == "dequeued" else status,
                "item": None,
                "seq": self._current.seq,
                "time": now,
                "replayed": False,
            }
            return _terminal(suppressed)
        payload = notification_payload(item, audience, self._source)
        self._notifications[item.event_id] = replace(item, dequeued=True)
        receipt = {
            "operation": "Notify",
            "operationId": f"notify-{params_digest[:12]}",
            "project": self.project,
            "eventId": str(eventId),
            "audience": audience,
            "delivered": True,
            "status": "delivered",
            "reason": "",
            "item": payload,
            "seq": self._current.seq,
            "time": now,
            "replayed": False,
        }
        return _terminal(receipt)

    notify = Notify

    def RegisterRequirementEdit(
        self,
        requirement_id: str,
        editor: str,
        *,
        description: str | None = None,
        clauses: Any = None,
        title: str | None = None,
        business_decision_id: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(editor, str) or not editor.strip():
            raise ViewError(
                DENIED,
                "正文版本须由作者登记",
                obj=str(requirement_id),
                rule="author_required",
                alternative="提供登记作者标识后重试",
            )
        requirement = self._source.requirement_map().get(str(requirement_id))
        if requirement is None:
            raise ViewError(
                NOT_FOUND,
                "未找到对应需求正文",
                obj=str(requirement_id),
                rule="requirement_not_found",
                alternative="核对当前快照中的需求 ID 后重试",
            )
        if description is None and clauses is None and title is None:
            raise ViewError(
                INVALID_ARGUMENT,
                "未提供任何正文修改",
                obj=requirement.requirement_id,
                rule="no_edit_fields",
                alternative="提供 description、clauses 或 title 之一",
            )
        new_clauses = requirement.clauses if clauses is None else tuple(str(item) for item in clauses)
        new_title = requirement.title if title is None else str(title)
        new_description = requirement.description if description is None else str(description)
        substantive = new_clauses != requirement.clauses or new_title != requirement.title
        description_changed = new_description != requirement.description
        if not substantive and not description_changed:
            raise ViewError(
                INVALID_ARGUMENT,
                "修改内容与当前正文相同",
                obj=requirement.requirement_id,
                rule="no_effective_change",
                alternative="提供与当前不同的说明文字，或登记实质条款变更",
            )
        if substantive and not str(business_decision_id or "").strip():
            raise ViewError(
                DENIED,
                "实质条款变更须由带业务决定的命令登记",
                obj=requirement.requirement_id,
                rule="business_decision_required",
                alternative="提供关联业务决定 ID，或仅修改不改变语义的说明文字",
            )
        description_rev = _next_rev(requirement.description_rev) if description_changed or substantive else requirement.description_rev
        substantive_rev = _next_rev(requirement.substantive_rev) if substantive else requirement.substantive_rev
        updated = replace(
            requirement,
            description=new_description,
            clauses=new_clauses,
            title=new_title,
            description_rev=description_rev,
            substantive_rev=substantive_rev,
        )
        updated_requirements = tuple(
            sorted(
                (
                    updated if item.requirement_id == requirement.requirement_id else item
                    for item in self._source.requirements
                ),
                key=lambda item: item.requirement_id,
            )
        )
        new_source = replace(self._source, requirements=updated_requirements)
        snapshot = self._install_source(new_source, as_of=now)
        return {
            "operation": "RegisterRequirementEdit",
            "project": self.project,
            "requirementId": requirement.requirement_id,
            "editor": editor.strip(),
            "descriptionRev": description_rev,
            "substantiveRev": substantive_rev,
            "substantive": substantive,
            "businessDecisionId": business_decision_id or "",
            "descriptionChanged": description_changed,
            "seq": snapshot.seq,
            "snapshot": snapshot.to_dict(),
            "time": snapshot.as_of,
        }

    register_requirement_edit = RegisterRequirementEdit
