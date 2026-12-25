"""Reconcile (SP-10, SPEC-R5-RELEASE).

Durable operation journal, atomic-preferred ref updates, stepwise verification
and interruption recovery based on authoritative observation.  Local ports are
injected; no real remote or publish action is performed by this module.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .authorize import AuthDecision
from .common import (
    BRANCH_REF_PREFIX,
    TAG_REF_PREFIX,
    DenyReason,
    ProtectionPolicy,
    is_exact_object,
    iso,
    parse_time,
    utc_now,
)

JOURNAL_SCHEMA = "release-r5-journal-v1"


class ReceiptLost(Exception):
    """Side effect may have happened but the receipt was not observed."""


class PortUnavailable(Exception):
    """The backend could not be queried or reached."""


class StepRejected(Exception):
    """The backend refused a step without performing a side effect."""


class JournalConflict(Exception):
    """The operationId already exists with a different intent."""


def _deny(
    code: str,
    message: str,
    *,
    obj: str = "",
    rule: str = "",
    alternative: str = "",
    evidence: str = "",
) -> DenyReason:
    return DenyReason(
        code=code,
        message=message,
        object=obj,
        rule=rule,
        alternative=alternative,
        evidence=evidence,
    )


@dataclass(frozen=True)
class BackendCapabilities:
    atomic: bool = False
    authoritative_observation: bool = True


@dataclass(frozen=True)
class Observation:
    available: bool
    refs: Mapping[str, str | None]
    authoritative: bool = True
    tag_targets: Mapping[str, str] = field(default_factory=dict)
    other_steps: Mapping[str, str] = field(default_factory=dict)
    note: str = "authoritative"


@dataclass(frozen=True)
class RefUpdate:
    kind: str  # branch | tag
    ref: str
    old_value: str | None
    new_value: str
    target_commit: str | None = None

    def step_key(self) -> str:
        return f"{self.kind}:{self.ref}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "target_commit": self.target_commit,
        }


class RefPort(Protocol):
    """Injected local/remote reference port (test doubles implement this)."""

    def capabilities(self) -> BackendCapabilities: ...

    def observe(self) -> Observation: ...

    def apply_atomic(self, updates: Sequence[RefUpdate]) -> Mapping[str, Any] | None: ...

    def apply_branch(self, update: RefUpdate) -> Mapping[str, Any] | None: ...

    def apply_tag(self, update: RefUpdate) -> Mapping[str, Any] | None: ...


class Journal:
    """Persistent local operation journal (atomic replace on every write)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._data: dict[str, Any] = {"schema": JOURNAL_SCHEMA, "operations": {}}
        if self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or loaded.get("schema") != JOURNAL_SCHEMA:
                raise ValueError(f"unsupported journal schema in {self.path}")
            operations = loaded.get("operations")
            if not isinstance(operations, dict):
                raise ValueError(f"invalid journal operations in {self.path}")
            self._data = loaded

    def operation_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._data["operations"]))

    def get(self, operation_id: str) -> dict[str, Any] | None:
        record = self._data["operations"].get(operation_id)
        if record is None:
            return None
        return json.loads(json.dumps(record))

    def _append(self, record: dict[str, Any], kind: str, data: Mapping[str, Any], at: str, actor: str) -> None:
        record["events"].append(
            {
                "seq": len(record["events"]) + 1,
                "at": at,
                "kind": kind,
                "actor": actor,
                "data": json.loads(json.dumps(data, ensure_ascii=False, default=str)),
            }
        )

    def register_intent(
        self,
        operation_id: str,
        authorization: Mapping[str, Any],
        intent: Mapping[str, Any],
        at: str,
        actor: str,
        *,
        prerequisite_evidence_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if operation_id in self._data["operations"]:
            raise JournalConflict(f"operation already registered: {operation_id}")
        record: dict[str, Any] = {
            "operation_id": operation_id,
            "authorization": json.loads(json.dumps(dict(authorization), ensure_ascii=False, default=str)),
            "intent": json.loads(json.dumps(dict(intent), ensure_ascii=False, default=str)),
            "status": "intent",
            "events": [],
        }
        if prerequisite_evidence_ids is not None:
            record["prerequisite_evidence_ids"] = [
                str(item) for item in prerequisite_evidence_ids
            ]
        self._append(record, "intent", intent, at, actor)
        self._data["operations"][operation_id] = record
        self.save()
        return json.loads(json.dumps(record))

    def append_event(
        self,
        operation_id: str,
        kind: str,
        data: Mapping[str, Any],
        at: str,
        actor: str,
    ) -> None:
        record = self._data["operations"][operation_id]
        self._append(record, kind, data, at, actor)
        self.save()

    def set_status(
        self,
        operation_id: str,
        status: str,
        at: str,
        actor: str,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        record = self._data["operations"][operation_id]
        record["status"] = status
        payload: dict[str, Any] = {"status": status}
        if data:
            payload.update(data)
        self._append(record, "status", payload, at, actor)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, ensure_ascii=False, sort_keys=True, indent=2)
        fd, tmp_path = tempfile.mkstemp(dir=str(self.path.parent), prefix=".journal-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


@dataclass(frozen=True)
class ReconcileResult:
    operation_id: str
    status: str
    mode: str | None
    overall_complete: bool
    steps: Mapping[str, str]
    other_steps: Mapping[str, str]
    verified_after_loss: bool = False
    resumed: bool = False
    replayed: bool = False
    executed_steps: tuple[str, ...] = ()
    reasons: tuple[DenyReason, ...] = ()
    raw_receipts: Mapping[str, Mapping[str, Any] | None] = field(default_factory=dict)
    recorded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "status": self.status,
            "mode": self.mode,
            "overall_complete": self.overall_complete,
            "steps": dict(self.steps),
            "other_steps": dict(self.other_steps),
            "verified_after_loss": self.verified_after_loss,
            "resumed": self.resumed,
            "replayed": self.replayed,
            "executed_steps": list(self.executed_steps),
            "reasons": [reason.to_dict() for reason in self.reasons],
            "raw_receipts": {key: dict(value) if value is not None else None for key, value in self.raw_receipts.items()},
            "recorded": self.recorded,
        }


class Reconcile:
    """Plan, execute and recover release ref operations against a RefPort."""

    def __init__(
        self,
        port: RefPort,
        journal: Journal,
        *,
        verifier: str = "worker",
        protection: ProtectionPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.port = port
        self.journal = journal
        self.verifier = verifier
        self.protection = protection or ProtectionPolicy()
        self._clock = clock or utc_now

    # -- time ---------------------------------------------------------------
    def _now_dt(self) -> datetime:
        return self._clock()

    def _now(self) -> str:
        return iso(self._now_dt())

    # -- validation ---------------------------------------------------------
    def _validate_run(
        self,
        authorization: AuthDecision,
        current_candidate_id: str | None,
        revoked: bool | None,
    ) -> list[DenyReason]:
        if not authorization.allowed:
            reasons = list(authorization.reasons)
            if reasons:
                return reasons
            return [
                _deny(
                    "AUTH_MISSING",
                    "没有有效授权，不得执行",
                    obj=str(authorization.grant_id),
                    rule="冻结、核验证据和用户授权缺一不得执行",
                    alternative="先通过 Authorize 取得允许决定",
                    evidence="allowed=false",
                )
            ]
        reasons: list[DenyReason] = []
        if authorization.revoked or revoked is True:
            reasons.append(
                _deny(
                    "AUTH_REVOKED",
                    "授权已撤销，不得继续执行",
                    obj=str(authorization.grant_id),
                    rule="撤销授权不得复用",
                    alternative="由用户重新授权",
                    evidence=f"revoked={authorization.revoked} current_revoked={revoked}",
                )
            )
        if not authorization.candidate_id or (
            current_candidate_id is not None and current_candidate_id != authorization.candidate_id
        ):
            reasons.append(
                _deny(
                    "CANDIDATE_CHANGED",
                    "候选已变更或缺失，旧批准失效",
                    obj=str(authorization.candidate_id),
                    rule="换候选使旧批准失效，必须重新验证并授权",
                    alternative="对新候选重跑 CheckCandidate 并重新 Authorize",
                    evidence=f"authorized={authorization.candidate_id} current={current_candidate_id}",
                )
            )
        if not authorization.expires_at:
            reasons.append(
                _deny(
                    "AUTH_TIME_INVALID",
                    "授权缺少有效期",
                    obj=str(authorization.grant_id),
                    rule="授权有效期必须可核对",
                    alternative="重新签发包含有效期的授权",
                    evidence="expires_at=None",
                )
            )
        else:
            try:
                expires = parse_time(authorization.expires_at)
            except (ValueError, TypeError):
                reasons.append(
                    _deny(
                        "AUTH_TIME_INVALID",
                        "授权有效期无法解析",
                        obj=str(authorization.grant_id),
                        rule="授权有效期必须可核对",
                        alternative="使用 ISO-8601 时间重新授权",
                        evidence=f"expires_at={authorization.expires_at}",
                    )
                )
            else:
                now = self._now_dt()
                if now > expires:
                    reasons.append(
                        _deny(
                            "AUTH_EXPIRED",
                            "授权已过期，不得执行或续作",
                            obj=str(authorization.grant_id),
                            rule="过期授权不得复用",
                            alternative="由用户重新签发当前授权",
                            evidence=f"now={iso(now)} expires_at={iso(expires)}",
                        )
                    )
        return reasons

    def _updates_from_authorization(
        self, authorization: AuthDecision
    ) -> tuple[tuple[RefUpdate, ...], list[DenyReason]]:
        reasons: list[DenyReason] = []
        targets = tuple(dict.fromkeys(authorization.targets))
        branch_refs = [t for t in targets if t.startswith(BRANCH_REF_PREFIX)]
        tag_refs = sorted(t for t in targets if t.startswith(TAG_REF_PREFIX))
        other = [t for t in targets if not t.startswith(BRANCH_REF_PREFIX) and not t.startswith(TAG_REF_PREFIX)]
        for target in other:
            reasons.append(
                _deny(
                    "TARGET_UNKNOWN",
                    f"Reconcile 仅处理本地分支/标签引用目标：{target}",
                    obj=target,
                    rule="目标必须为精确引用",
                    alternative="部署等其它动作单独记录与核实",
                    evidence=f"targets={list(targets)}",
                )
            )
        if len(branch_refs) > 1:
            reasons.append(
                _deny(
                    "TARGET_UNKNOWN",
                    "一次操作只允许一个当前分支引用",
                    obj=",".join(branch_refs),
                    rule="只允许当前分支",
                    alternative="拆分操作",
                    evidence=f"targets={list(targets)}",
                )
            )
        if not branch_refs and not tag_refs:
            reasons.append(
                _deny(
                    "TARGET_UNKNOWN",
                    "没有可核实的引用目标",
                    obj=",".join(targets),
                    rule="目标不明一律拒绝",
                    alternative="提供精确分支/标签引用",
                    evidence=f"targets={list(targets)}",
                )
            )
            return (), reasons

        updates: list[RefUpdate] = []
        branch_new: str | None = None
        if branch_refs:
            ref = branch_refs[0]
            old = authorization.old_values.get(ref)
            new = authorization.target_objects.get(ref)
            if old is not None and not is_exact_object(old):
                reasons.append(
                    _deny(
                        "REF_NOT_EXACT",
                        "分支旧值不是精确对象 ID",
                        obj=ref,
                        rule="精确引用与旧值必须为 40 位对象 ID",
                        alternative="重新解析精确旧值并授权",
                        evidence=f"old_value={old}",
                    )
                )
            if not is_exact_object(new):
                reasons.append(
                    _deny(
                        "TARGET_OBJECT_INVALID",
                        "分支目标对象无效",
                        obj=ref,
                        rule="目标提交必须精确",
                        alternative="提供 40 位目标提交 ID",
                        evidence=f"target_object={new}",
                    )
                )
            else:
                branch_new = new
                updates.append(RefUpdate(kind="branch", ref=ref, old_value=old, new_value=new))
        for ref in tag_refs:
            old = authorization.old_values.get(ref)
            new = authorization.target_objects.get(ref)
            if old is not None and not is_exact_object(old):
                reasons.append(
                    _deny(
                        "REF_NOT_EXACT",
                        "标签旧值不是精确对象 ID",
                        obj=ref,
                        rule="精确引用与旧值必须为 40 位对象 ID",
                        alternative="重新解析精确旧值并授权",
                        evidence=f"old_value={old}",
                    )
                )
            if not is_exact_object(new):
                reasons.append(
                    _deny(
                        "TARGET_OBJECT_INVALID",
                        "标签目标对象无效",
                        obj=ref,
                        rule="目标标签对象必须精确",
                        alternative="提供 40 位目标标签对象 ID",
                        evidence=f"target_object={new}",
                    )
                )
                continue
            updates.append(
                RefUpdate(
                    kind="tag",
                    ref=ref,
                    old_value=old,
                    new_value=new,
                    target_commit=branch_new,
                )
            )
        return tuple(updates), reasons

    def _plan(
        self, authorization: AuthDecision, updates: Sequence[RefUpdate]
    ) -> tuple[str | None, str, list[DenyReason]]:
        step_reasons: list[DenyReason] = []
        for update in updates:
            if update.kind == "branch":
                covered = bool({"push", "publish"} & set(authorization.actions))
            else:
                covered = "tag" in authorization.actions
            if not covered:
                step_reasons.append(
                    _deny(
                        "STEP_NOT_AUTHORIZED",
                        f"步骤 {update.step_key()} 未获逐项授权",
                        obj=update.ref,
                        rule="分步执行需覆盖每步授权，不得静默改变授权方式",
                        alternative="由用户补充该步骤动作授权或改用覆盖全步骤的原子授权",
                        evidence=f"actions={list(authorization.actions)}",
                    )
                )
        if step_reasons:
            return None, "denied", step_reasons
        caps = self.port.capabilities()
        protection = self.protection
        has_branch = any(update.kind == "branch" for update in updates)
        has_tag = any(update.kind == "tag" for update in updates)
        if protection.require_atomic and not (caps.atomic and protection.allow_atomic):
            return (
                None,
                "paused",
                [
                    _deny(
                        "PROTECTION_CONFLICT",
                        "现行保护要求原子更新，但后端或保护不允许，禁止静默改分步",
                        obj=",".join(update.ref for update in updates),
                        rule="现行保护不允许所需组合时暂停并上报，禁止自动放宽",
                        alternative="恢复原子能力或由用户调整保护策略",
                        evidence=f"caps.atomic={caps.atomic} protection={protection.to_dict()}",
                    )
                ],
            )
        if has_branch and has_tag and caps.atomic and protection.allow_atomic:
            return (
                "atomic",
                "后端与保护允许且分支和标签同属精确授权，优先原子更新",
                [],
            )
        if has_branch and has_tag and not caps.atomic:
            reason = "后端不支持原子更新，逐步核实（需覆盖每步授权）"
        elif has_branch and has_tag and not protection.allow_atomic:
            reason = "现行保护不允许原子更新，逐步核实（需覆盖每步授权）"
        else:
            reason = "单一引用按步骤执行"
        return "stepwise", reason, []

    # -- observation & classification --------------------------------------
    def _observe(self) -> tuple[Observation | None, DenyReason | None]:
        try:
            obs = self.port.observe()
        except PortUnavailable as exc:
            return None, _deny(
                "OBSERVATION_UNAVAILABLE",
                "权威观察不可用",
                obj="refs",
                rule="查询不可用返回 unknown 并暂停，禁止覆盖或盲重试",
                alternative="恢复查询或交独立核查后重试",
                evidence=str(exc),
            )
        if not obs.available:
            return None, _deny(
                "OBSERVATION_UNAVAILABLE",
                "权威观察不可用",
                obj="refs",
                rule="查询不可用返回 unknown 并暂停，禁止覆盖或盲重试",
                alternative="恢复查询或交独立核查后重试",
                evidence=obs.note or "available=false",
            )
        if not obs.authoritative:
            return None, _deny(
                "OBSERVATION_UNAVAILABLE",
                "观察来源非权威",
                obj="refs",
                rule="必须核实权威目标和来源",
                alternative="切换到权威观察后重试",
                evidence=obs.note or "authoritative=false",
            )
        return obs, None

    def _assess(self, updates: Sequence[RefUpdate], obs: Observation) -> dict[str, str]:
        states: dict[str, str] = {}
        for update in updates:
            observed = obs.refs.get(update.ref)
            if observed == update.new_value:
                if (
                    update.kind == "tag"
                    and update.target_commit is not None
                    and update.new_value != update.target_commit
                ):
                    # Annotated/non-lightweight tag: the observable ref value is
                    # the tag object, not the target commit.  Only a verified
                    # peel mapping can establish that the tag reaches the
                    # target; a missing/invalid mapping is target-unknown.
                    peeled = obs.tag_targets.get(update.ref)
                    if not is_exact_object(peeled):
                        states[update.step_key()] = "tag_target_unknown"
                        continue
                    if peeled != update.target_commit:
                        states[update.step_key()] = "deviated"
                        continue
                states[update.step_key()] = "target"
            elif observed == update.old_value:
                states[update.step_key()] = "old"
            else:
                states[update.step_key()] = "deviated"
        return states

    def _classify(self, updates: Sequence[RefUpdate], states: Mapping[str, str], mode: str) -> str:
        values = [states.get(update.step_key(), "deviated") for update in updates]
        if any(value in {"deviated", "tag_target_unknown"} for value in values):
            return "conflict"
        branch = next((update for update in updates if update.kind == "branch"), None)
        if branch is not None:
            branch_state = states.get(branch.step_key())
            has_tag_target = any(
                states.get(update.step_key()) == "target" for update in updates if update.kind == "tag"
            )
            if branch_state == "old" and has_tag_target:
                return "conflict"
        if mode == "atomic" and any(value == "target" for value in values) and any(value == "old" for value in values):
            return "conflict"
        if all(value == "target" for value in values):
            return "complete_refs"
        if any(value == "target" for value in values):
            return "partial"
        return "not_applied"

    def _conflict_reason(
        self,
        updates: Sequence[RefUpdate],
        states: Mapping[str, str],
        *,
        heading: str,
    ) -> DenyReason:
        tag_unknown = any(value == "tag_target_unknown" for value in states.values())
        if tag_unknown:
            message = f"{heading}：标签对象目标提交未知（缺少或非法 peel 映射），暂停并交独立核查，禁止覆盖和强退"
            rule = "标签已达但分支不符、目标偏离、目标未明或查询不可用时不得覆盖，不得误报成功"
            alternative = (
                "提供该标签的 peel 目标映射（tag_targets）后重新观察；"
                "或保留现场交独立核查确认标签指向"
            )
        else:
            message = f"{heading}，暂停并交独立核查，禁止覆盖和强退"
            rule = "标签已达但分支不符、目标偏离或查询异常时不得覆盖"
            alternative = "保留现场，由独立核查确认实际引用与授权"
        return _deny(
            "CONFLICT",
            message,
            obj=",".join(update.ref for update in updates),
            rule=rule,
            alternative=alternative,
            evidence=f"states={dict(states)}",
        )

    @staticmethod
    def _normalize_other(other: Mapping[str, Any] | None) -> dict[str, str]:
        if not other:
            return {}
        return {str(key): str(value) for key, value in other.items()}

    def _persisted_other(self, record: dict[str, Any] | None) -> dict[str, str]:
        """Merge persisted other_steps facts from all status events (oldest first).

        Reading the whole history preserves unfinished facts even if an older
        writer persisted an empty map after previously recording other steps.
        """
        persisted: dict[str, str] = {}
        if not record:
            return persisted
        for event in record.get("events", []):
            if event.get("kind") != "status":
                continue
            data = event.get("data")
            if not isinstance(data, Mapping):
                continue
            stored = data.get("other_steps")
            if isinstance(stored, Mapping):
                persisted.update(self._normalize_other(stored))
        return persisted

    def _missing_other_facts(
        self, record: dict[str, Any] | None, other: Mapping[str, str]
    ) -> bool:
        if other:
            return False
        if not record:
            return False
        if record.get("status") == "incomplete":
            return True
        return any(
            event.get("kind") == "status"
            and isinstance(event.get("data"), Mapping)
            and event.get("data", {}).get("status") == "incomplete"
            for event in record.get("events", [])
        )

    def _other_incomplete_reason(
        self, other: Mapping[str, str], *, missing_facts: bool
    ) -> DenyReason:
        if not other and missing_facts:
            return _deny(
                "OTHER_STEPS_MISSING",
                "其他发布步骤缺少可信事实，不能推断完成",
                obj="other_steps",
                rule="遗漏输入不得清空未完成事实；缺证或冲突不可推断完成",
                alternative="补齐各其他发布步骤的完整事实后重试，或交独立核查",
                evidence="persisted other_steps facts missing",
            )
        if any(value == "conflict" for value in other.values()):
            keys = ",".join(
                sorted(key for key, value in other.items() if value == "conflict")
            )
            return _deny(
                "OTHER_STEPS_CONFLICT",
                f"其他发布步骤事实冲突：{keys}",
                obj=keys,
                rule="缺证或冲突不可推断完成",
                alternative="核实冲突来源并补齐一致事实后重试；不得覆盖未核实结果",
                evidence=f"other_steps={dict(other)}",
            )
        known = {"complete", "failed", "missing", "rejected", "pending"}
        unknown = sorted(key for key, value in other.items() if value not in known)
        if unknown:
            return _deny(
                "OTHER_STEPS_UNKNOWN",
                f"其他发布步骤状态未知：{','.join(unknown)}",
                obj=",".join(unknown),
                rule="缺证或冲突不可推断完成",
                alternative="补齐可核状态后重试，或交独立核查",
                evidence=f"other_steps={dict(other)}",
            )
        unresolved = sorted(
            key for key, value in other.items() if value != "complete"
        )
        return _deny(
            "OTHER_STEPS_INCOMPLETE",
            f"其他发布步骤未完成：{','.join(unresolved)}",
            obj=",".join(unresolved),
            rule="遗漏输入不得清空未完成事实；缺证或冲突不可推断完成",
            alternative="补齐全部其他发布步骤事实后重试",
            evidence=f"other_steps={dict(other)}",
        )

    def _merge_other(
        self,
        obs: Observation | None,
        other_steps: Mapping[str, str] | None,
        record: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Merge persisted, observed and caller-supplied other_steps facts.

        Persisted facts are never dropped by omission.  Authoritative
        observation and explicit caller resupply may update facts; when both
        current sources disagree for one step the conflict is never treated as
        completion.
        """
        merged = self._persisted_other(record)
        observed = self._normalize_other(obs.other_steps if obs is not None else None)
        supplied = self._normalize_other(other_steps)
        conflicts = {
            key
            for key in observed.keys() & supplied.keys()
            if observed[key] != supplied[key]
        }
        for source in (observed, supplied):
            for key, value in source.items():
                if key in conflicts:
                    continue
                merged[key] = value
        for key in conflicts:
            merged[key] = "conflict"
        return merged

    # -- receipts & audit helpers -------------------------------------------
    def _raw_receipts(self, record: dict[str, Any] | None, steps: Sequence[str]) -> dict[str, Mapping[str, Any] | None]:
        result: dict[str, Mapping[str, Any] | None] = {}
        events = record.get("events", []) if record else []
        for step in steps:
            receipts = [
                event
                for event in events
                if event.get("kind") == "receipt" and event.get("data", {}).get("step") == step
            ]
            if not receipts:
                result[step] = None
                continue
            last = receipts[-1]["data"]
            raw = last.get("raw")
            if last.get("lost") or raw is None:
                result[step] = None
            else:
                result[step] = dict(raw)
        return result

    def _missing_receipts(self, record: dict[str, Any] | None, steps: Sequence[str]) -> tuple[str, ...]:
        if record is None:
            return ()
        events = record.get("events", [])
        missing: list[str] = []
        for step in steps:
            started = any(
                event.get("kind") == "started" and event.get("data", {}).get("step") == step
                for event in events
            )
            if not started:
                continue
            receipts = [
                event
                for event in events
                if event.get("kind") == "receipt" and event.get("data", {}).get("step") == step
            ]
            has_raw = any(
                not event.get("data", {}).get("lost") and event.get("data", {}).get("raw") is not None
                for event in receipts
            )
            if not has_raw:
                missing.append(step)
        return tuple(missing)

    def _has_verification(self, record: dict[str, Any] | None) -> bool:
        if record is None:
            return False
        return any(event.get("kind") == "verification" for event in record.get("events", []))

    def _intent_mismatch(
        self,
        existing: dict[str, Any],
        authorization: AuthDecision,
        mode: str,
        updates: Sequence[RefUpdate],
    ) -> DenyReason | None:
        stored_auth = existing.get("authorization") or {}
        stored_intent = existing.get("intent") or {}
        for name in ("grant_id", "user", "project", "branch", "candidate_id"):
            if stored_auth.get(name) != getattr(authorization, name):
                return _deny(
                    "OPERATION_MISMATCH",
                    f"同 operationId 的授权字段 {name} 与已登记意图不一致",
                    obj=existing.get("operation_id", ""),
                    rule="同键异参拒绝，避免重复或错配操作",
                    alternative="核对原操作号与参数；如确需新操作，使用新的 operationId 并重新授权",
                    evidence=f"stored={stored_auth.get(name)} current={getattr(authorization, name)}",
                )
        for name in ("actions", "targets"):
            if list(stored_auth.get(name) or []) != list(getattr(authorization, name)):
                return _deny(
                    "OPERATION_MISMATCH",
                    f"同 operationId 的 {name} 与已登记意图不一致",
                    obj=existing.get("operation_id", ""),
                    rule="同键异参拒绝",
                    alternative="使用新的 operationId 或核对原意图",
                    evidence=f"stored={stored_auth.get(name)} current={list(getattr(authorization, name))}",
                )
        for name in ("exact_refs", "old_values", "target_objects"):
            if dict(stored_auth.get(name) or {}) != dict(getattr(authorization, name)):
                return _deny(
                    "OPERATION_MISMATCH",
                    f"同 operationId 的 {name} 与已登记意图不一致",
                    obj=existing.get("operation_id", ""),
                    rule="同键异参拒绝",
                    alternative="使用新的 operationId 或核对原意图",
                    evidence=f"field={name}",
                )
        if stored_intent.get("mode") != mode:
            return _deny(
                "OPERATION_MISMATCH",
                "同 operationId 的执行方式与已登记意图不一致",
                obj=existing.get("operation_id", ""),
                rule="不得静默改变授权/执行方式",
                alternative="核对原意图或使用新的 operationId",
                evidence=f"stored={stored_intent.get('mode')} current={mode}",
            )
        current_updates = [update.to_dict() for update in updates]
        if stored_intent.get("updates") != current_updates:
            return _deny(
                "OPERATION_MISMATCH",
                "同 operationId 的预期前后值与已登记意图不一致",
                obj=existing.get("operation_id", ""),
                rule="同键异参拒绝",
                alternative="使用新的 operationId 或核对原意图",
                evidence="updates differ",
            )
        return None

    # -- execution ----------------------------------------------------------
    def _execute(
        self,
        operation_id: str,
        mode: str,
        pending: Sequence[RefUpdate],
    ) -> tuple[str, ...]:
        executed: list[str] = []
        if not pending:
            return ()
        if mode == "atomic":
            steps = [update.step_key() for update in pending]
            at = self._now()
            for update in pending:
                self.journal.append_event(
                    operation_id,
                    "started",
                    {
                        "step": update.step_key(),
                        "mode": "atomic",
                        "ref": update.ref,
                        "old_value": update.old_value,
                        "new_value": update.new_value,
                        "target_commit": update.target_commit,
                    },
                    at,
                    self.verifier,
                )
            try:
                receipt = self.port.apply_atomic(tuple(pending))
            except ReceiptLost as exc:
                for step in steps:
                    self.journal.append_event(
                        operation_id,
                        "receipt",
                        {"step": step, "lost": True, "raw": None, "note": str(exc)},
                        self._now(),
                        self.verifier,
                    )
            except StepRejected as exc:
                for step in steps:
                    self.journal.append_event(
                        operation_id,
                        "receipt",
                        {"step": step, "lost": False, "raw": None, "rejected": True, "note": str(exc)},
                        self._now(),
                        self.verifier,
                    )
            except PortUnavailable as exc:
                for step in steps:
                    self.journal.append_event(
                        operation_id,
                        "receipt",
                        {"step": step, "lost": True, "raw": None, "unavailable": True, "note": str(exc)},
                        self._now(),
                        self.verifier,
                    )
            else:
                raw = dict(receipt) if receipt is not None else None
                for step in steps:
                    self.journal.append_event(
                        operation_id,
                        "receipt",
                        {"step": step, "lost": raw is None, "raw": raw},
                        self._now(),
                        self.verifier,
                    )
            return tuple(steps)

        for update in pending:
            step = update.step_key()
            at = self._now()
            self.journal.append_event(
                operation_id,
                "started",
                {
                    "step": step,
                    "mode": "stepwise",
                    "kind": update.kind,
                    "ref": update.ref,
                    "old_value": update.old_value,
                    "new_value": update.new_value,
                    "target_commit": update.target_commit,
                },
                at,
                self.verifier,
            )
            executed.append(step)
            try:
                if update.kind == "branch":
                    receipt = self.port.apply_branch(update)
                else:
                    receipt = self.port.apply_tag(update)
            except ReceiptLost as exc:
                self.journal.append_event(
                    operation_id,
                    "receipt",
                    {"step": step, "lost": True, "raw": None, "note": str(exc)},
                    self._now(),
                    self.verifier,
                )
                break
            except StepRejected as exc:
                self.journal.append_event(
                    operation_id,
                    "receipt",
                    {"step": step, "lost": False, "raw": None, "rejected": True, "note": str(exc)},
                    self._now(),
                    self.verifier,
                )
                break
            except PortUnavailable as exc:
                self.journal.append_event(
                    operation_id,
                    "receipt",
                    {"step": step, "lost": True, "raw": None, "unavailable": True, "note": str(exc)},
                    self._now(),
                    self.verifier,
                )
                break
            raw = dict(receipt) if receipt is not None else None
            self.journal.append_event(
                operation_id,
                "receipt",
                {"step": step, "lost": raw is None, "raw": raw},
                self._now(),
                self.verifier,
            )
            if raw is None:
                break
            after_obs, after_reason = self._observe()
            if after_obs is None:
                self.journal.append_event(
                    operation_id,
                    "observation",
                    {"phase": "step", "available": False, "note": after_reason.message if after_reason else ""},
                    self._now(),
                    self.verifier,
                )
                break
            step_states = self._assess(tuple(pending), after_obs)
            self.journal.append_event(
                operation_id,
                "observation",
                {
                    "phase": "step",
                    "available": True,
                    "step": step,
                    "refs": dict(after_obs.refs),
                    "states": step_states,
                    "authoritative": after_obs.authoritative,
                },
                self._now(),
                self.verifier,
            )
            if step_states.get(step) != "target":
                break
        return tuple(executed)

    # -- result builders ----------------------------------------------------
    def _denied_result(
        self,
        operation_id: str,
        reasons: Sequence[DenyReason],
        *,
        mode: str | None = None,
        status: str | None = None,
    ) -> ReconcileResult:
        if status is None:
            status = "paused" if reasons and all(reason.code == "PROTECTION_CONFLICT" for reason in reasons) else "denied"
        return ReconcileResult(
            operation_id=operation_id,
            status=status,
            mode=mode,
            overall_complete=False,
            steps={},
            other_steps={},
            reasons=tuple(reasons),
        )

    def _unknown_result(
        self,
        operation_id: str,
        mode: str | None,
        updates: Sequence[RefUpdate],
        other_steps: Mapping[str, str] | None,
        reason: DenyReason,
        *,
        record: dict[str, Any] | None = None,
        executed: Sequence[str] = (),
        resumed: bool = False,
    ) -> ReconcileResult:
        if record is not None:
            self.journal.append_event(
                operation_id,
                "observation",
                {"available": False, "note": reason.message},
                self._now(),
                self.verifier,
            )
            self.journal.set_status(operation_id, "unknown", self._now(), self.verifier, {"reason": reason.code})
            record = self.journal.get(operation_id)
        steps = {update.step_key(): "unknown" for update in updates}
        return ReconcileResult(
            operation_id=operation_id,
            status="unknown",
            mode=mode,
            overall_complete=False,
            steps=steps,
            other_steps=self._merge_other(None, other_steps, record),
            resumed=resumed,
            executed_steps=tuple(executed),
            reasons=(reason,),
            raw_receipts=self._raw_receipts(record, list(steps)),
            recorded=record is not None,
        )

    def _complete_result(
        self,
        operation_id: str,
        record: dict[str, Any],
        mode: str,
        updates: Sequence[RefUpdate],
        states: Mapping[str, str],
        other_steps: Mapping[str, str],
        *,
        verified_after_loss: bool,
        executed: Sequence[str],
        resumed: bool,
        replayed: bool = False,
    ) -> ReconcileResult:
        other = dict(other_steps)
        missing_facts = self._missing_other_facts(record, other)
        if other:
            other_ok = all(value == "complete" for value in other.values())
        else:
            other_ok = not missing_facts
        status = "complete" if other_ok else "incomplete"
        reasons: tuple[DenyReason, ...] = ()
        if not other_ok:
            reasons = (
                self._other_incomplete_reason(other, missing_facts=missing_facts),
            )
        self.journal.set_status(
            operation_id,
            status,
            self._now(),
            self.verifier,
            {
                "states": dict(states),
                "other_steps": other,
                "verified_after_loss": verified_after_loss,
                "mode": mode,
            },
        )
        record = self.journal.get(operation_id)
        return ReconcileResult(
            operation_id=operation_id,
            status=status,
            mode=mode,
            overall_complete=other_ok,
            steps={update.step_key(): states.get(update.step_key(), "unknown") for update in updates},
            other_steps=other,
            verified_after_loss=verified_after_loss,
            resumed=resumed,
            replayed=replayed,
            executed_steps=tuple(executed),
            reasons=reasons,
            raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]),
            recorded=True,
        )

    def _finish_after_execution(
        self,
        operation_id: str,
        mode: str,
        updates: Sequence[RefUpdate],
        other_steps: Mapping[str, str] | None,
        *,
        executed: Sequence[str],
        resumed: bool,
    ) -> ReconcileResult:
        # Post-execution non-terminal outcomes are recorded and returned;
        # recovery/retry requires an explicit subsequent call.
        obs, obs_reason = self._observe()
        record = self.journal.get(operation_id)
        if obs is None:
            assert obs_reason is not None
            return self._unknown_result(
                operation_id,
                mode,
                updates,
                other_steps,
                obs_reason,
                record=record,
                executed=executed,
                resumed=resumed,
            )
        states = self._assess(updates, obs)
        base = self._classify(updates, states, mode)
        self.journal.append_event(
            operation_id,
            "observation",
            {
                "phase": "post",
                "available": True,
                "refs": dict(obs.refs),
                "states": states,
                "authoritative": obs.authoritative,
            },
            self._now(),
            self.verifier,
        )
        other = self._merge_other(obs, other_steps, record)
        if base == "complete_refs":
            record = self.journal.get(operation_id)
            missing = self._missing_receipts(record, [update.step_key() for update in updates])
            if missing and not self._has_verification(record):
                self.journal.append_event(
                    operation_id,
                    "verification",
                    {
                        "verified_after_loss": True,
                        "authoritative": obs.authoritative,
                        "source": obs.note,
                        "refs": dict(obs.refs),
                        "missing_receipts": list(missing),
                        "note": "核实权威目标与来源；不重复执行，不伪造原回执",
                    },
                    self._now(),
                    self.verifier,
                )
            record = self.journal.get(operation_id)
            verified = bool(missing) or self._has_verification(record)
            return self._complete_result(
                operation_id,
                record,
                mode,
                updates,
                states,
                other,
                verified_after_loss=verified,
                executed=executed,
                resumed=resumed,
            )
        status = "conflict" if base == "conflict" else base
        self.journal.set_status(
            operation_id,
            status,
            self._now(),
            self.verifier,
            {"states": states, "other_steps": other},
        )
        reasons: tuple[DenyReason, ...] = ()
        if status == "conflict":
            reasons = (self._conflict_reason(updates, states, heading="观察与预期冲突"),)
        return ReconcileResult(
            operation_id=operation_id,
            status=status,
            mode=mode,
            overall_complete=False,
            steps={update.step_key(): states.get(update.step_key(), "unknown") for update in updates},
            other_steps=other,
            resumed=resumed,
            executed_steps=tuple(executed),
            reasons=reasons,
            raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]) if record else {},
            recorded=True,
        )

    # -- public run ---------------------------------------------------------
    def _prerequisite_gate(
        self,
        operation_id: str,
        authorization: AuthDecision,
        prerequisites: Any,
        *,
        require: bool,
    ) -> list[DenyReason]:
        from .prerequisites import PrerequisiteVerdict, evaluate_prerequisite_gate

        existing = self.journal.get(operation_id)
        stored_intent = existing.get("intent") if isinstance(existing, Mapping) else None
        stored_payload: Mapping[str, Any] | None = None
        if isinstance(stored_intent, Mapping) and isinstance(
            stored_intent.get("prerequisites"), Mapping
        ):
            stored_payload = stored_intent["prerequisites"]
        has_stored = bool(
            (
                isinstance(stored_intent, Mapping)
                and "prerequisite_evidence_ids" in stored_intent
            )
            or (
                isinstance(existing, Mapping)
                and "prerequisite_evidence_ids" in existing
            )
        )
        if prerequisites is None:
            if require or has_stored:
                return evaluate_prerequisite_gate(
                    None,
                    candidate_id=authorization.candidate_id or "",
                    project=authorization.project or "",
                    require=True,
                )
            return []
        reasons = evaluate_prerequisite_gate(
            prerequisites,
            candidate_id=authorization.candidate_id or "",
            project=authorization.project or "",
            require=require,
        )
        if reasons:
            return reasons
        if not isinstance(prerequisites, PrerequisiteVerdict):
            return reasons
        current_ids = [item.evidence_id for item in prerequisites.evidence]
        if existing is not None:
            if not has_stored:
                return [
                    _deny(
                        "OPERATION_MISMATCH",
                        "已登记操作未包含前置证据，不得中途追加或绕过证据核验",
                        obj=operation_id,
                        rule="同键异参拒绝；受控发布入口不可省略证据",
                        alternative="使用新的 operationId 重新预检并授权",
                        evidence="stored_prerequisites=[]",
                    )
                ]
            stored_ids: list[str] = []
            if stored_payload is not None:
                raw_ids = stored_payload.get("evidence_ids")
                if isinstance(raw_ids, list):
                    stored_ids = [str(item) for item in raw_ids]
            if not stored_ids:
                top = existing.get("prerequisite_evidence_ids")
                if isinstance(top, list):
                    stored_ids = [str(item) for item in top]
            if stored_ids != current_ids:
                return [
                    _deny(
                        "OPERATION_MISMATCH",
                        "同 operationId 的前置证据与已登记意图不一致",
                        obj=operation_id,
                        rule="同键异参拒绝，不得更换或省略前置证据",
                        alternative="核对原证据或使用新的 operationId",
                        evidence=f"stored={stored_ids} current={current_ids}",
                    )
                ]
        return []

    def run(
        self,
        operation_id: str,
        authorization: AuthDecision,
        *,
        permit_retry: bool | None = None,
        current_candidate_id: str | None = None,
        other_steps: Mapping[str, str] | None = None,
        revoked: bool | None = None,
        prerequisites: Any = None,
        require_prerequisites: bool = False,
    ) -> ReconcileResult:
        if not isinstance(authorization, AuthDecision):
            return self._denied_result(
                operation_id,
                [
                    _deny(
                        "AUTH_MISSING",
                        "缺少用户授权决定；任务提交回执或前置证据不能充当发布授权",
                        obj=type(authorization).__name__,
                        rule="发布动作必须由独立用户授权，任务回执不得授予发布权限",
                        alternative="先由用户签发 AuthorizationGrant 并通过 Authorize 取得允许决定",
                        evidence=f"authorization_type={type(authorization).__name__}",
                    )
                ],
            )
        validation_reasons = self._validate_run(authorization, current_candidate_id, revoked)
        if validation_reasons:
            return self._denied_result(operation_id, validation_reasons)
        prerequisite_reasons = self._prerequisite_gate(
            operation_id,
            authorization,
            prerequisites,
            require=require_prerequisites,
        )
        if prerequisite_reasons:
            return self._denied_result(operation_id, prerequisite_reasons)
        prerequisite_ids: list[str] | None = None
        prerequisite_payload: dict[str, Any] | None = None
        if prerequisites is not None:
            prerequisite_ids = [item.evidence_id for item in prerequisites.evidence]
            prerequisite_payload = {
                "ok": prerequisites.ok,
                "candidate_id": prerequisites.candidate_id,
                "version": prerequisites.version,
                "evidence_ids": prerequisite_ids,
                "receipt_ids": [item.receipt_id for item in prerequisites.evidence],
                "source_digests": [item.source_digest for item in prerequisites.evidence],
            }

        updates, update_reasons = self._updates_from_authorization(authorization)
        if update_reasons:
            return self._denied_result(operation_id, update_reasons)

        mode, mode_reason, plan_reasons = self._plan(authorization, updates)
        if plan_reasons:
            return self._denied_result(operation_id, plan_reasons, mode=mode)

        effective_retry = authorization.permit_retry and (permit_retry is not False)
        existing = self.journal.get(operation_id)
        if existing is not None:
            mismatch = self._intent_mismatch(existing, authorization, mode, updates)
            if mismatch is not None:
                return self._denied_result(operation_id, [mismatch], mode=mode)
            if existing.get("status") == "complete":
                return self._replay_complete(existing, mode, updates, other_steps)
            return self._resume(
                operation_id,
                existing,
                authorization,
                mode,
                updates,
                other_steps,
                effective_retry,
            )

        # Fresh operation: observe first (read-only), then persist intent
        # before any authorized action.
        obs, obs_reason = self._observe()
        if obs is None:
            assert obs_reason is not None
            return self._unknown_result(operation_id, mode, updates, other_steps, obs_reason)
        pre_states = self._assess(updates, obs)
        pre_status = self._classify(updates, pre_states, mode)
        now = self._now()
        intent = {
            "mode": mode,
            "mode_reason": mode_reason,
            "updates": [update.to_dict() for update in updates],
            "steps": [update.step_key() for update in updates],
            "expected_before": {update.ref: update.old_value for update in updates},
            "expected_after": {update.ref: update.new_value for update in updates},
            "created_at": now,
            "verifier": self.verifier,
        }
        if prerequisite_payload is not None:
            intent["prerequisites"] = prerequisite_payload
            intent["prerequisite_evidence_ids"] = prerequisite_ids
        try:
            self.journal.register_intent(
                operation_id,
                authorization.to_dict(),
                intent,
                now,
                self.verifier,
                prerequisite_evidence_ids=prerequisite_ids,
            )
        except JournalConflict:
            return self._denied_result(
                operation_id,
                [
                    _deny(
                        "OPERATION_MISMATCH",
                        "同 operationId 已存在不同操作意图",
                        obj=operation_id,
                        rule="同键异参拒绝",
                        alternative="使用新的 operationId 或核对原意图",
                        evidence="journal conflict",
                    )
                ],
                mode=mode,
            )
        self.journal.append_event(
            operation_id,
            "observation",
            {
                "phase": "pre",
                "available": True,
                "refs": dict(obs.refs),
                "states": pre_states,
                "authoritative": obs.authoritative,
                "source": obs.note,
            },
            self._now(),
            self.verifier,
        )
        record = self.journal.get(operation_id)
        assert record is not None
        if pre_status == "conflict":
            self.journal.set_status(
                operation_id,
                "conflict",
                self._now(),
                self.verifier,
                {"states": pre_states, "other_steps": self._merge_other(obs, other_steps, record)},
            )
            return ReconcileResult(
                operation_id=operation_id,
                status="conflict",
                mode=mode,
                overall_complete=False,
                steps=pre_states,
                other_steps=self._merge_other(obs, other_steps, record),
                reasons=(self._conflict_reason(updates, pre_states, heading="预观察与预期冲突"),),
                raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]),
                recorded=True,
            )
        if pre_status == "complete_refs":
            return self._complete_result(
                operation_id,
                record,
                mode,
                updates,
                pre_states,
                self._merge_other(obs, other_steps, record),
                verified_after_loss=False,
                executed=(),
                resumed=False,
            )
        pending = (
            tuple(updates)
            if pre_status == "not_applied"
            else tuple(update for update in updates if pre_states.get(update.step_key()) != "target")
        )
        if pre_status == "partial" and mode == "atomic":
            # atomic mode must not leave partial state; treat as conflict
            self.journal.set_status(
                operation_id,
                "conflict",
                self._now(),
                self.verifier,
                {"states": pre_states, "other_steps": self._merge_other(obs, other_steps, record)},
            )
            return ReconcileResult(
                operation_id=operation_id,
                status="conflict",
                mode=mode,
                overall_complete=False,
                steps=pre_states,
                other_steps=self._merge_other(obs, other_steps, record),
                reasons=(
                    _deny(
                        "CONFLICT",
                        "原子模式下观察到部分状态，暂停并交独立核查",
                        obj=",".join(update.ref for update in updates),
                        rule="原子模式失败不得出现部分更新",
                        alternative="保留现场，由独立核查确认实际引用",
                        evidence=f"states={pre_states}",
                    ),
                ),
                raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]),
                recorded=True,
            )
        executed = self._execute(operation_id, mode, pending)
        return self._finish_after_execution(
            operation_id,
            mode,
            updates,
            other_steps,
            executed=executed,
            resumed=False,
        )

    def _resume(
        self,
        operation_id: str,
        existing: dict[str, Any],
        authorization: AuthDecision,
        mode: str,
        updates: Sequence[RefUpdate],
        other_steps: Mapping[str, str] | None,
        effective_retry: bool,
    ) -> ReconcileResult:
        obs, obs_reason = self._observe()
        if obs is None:
            assert obs_reason is not None
            return self._unknown_result(
                operation_id,
                mode,
                updates,
                other_steps,
                obs_reason,
                record=existing,
                resumed=True,
            )
        states = self._assess(updates, obs)
        base = self._classify(updates, states, mode)
        self.journal.append_event(
            operation_id,
            "observation",
            {
                "phase": "resume",
                "available": True,
                "refs": dict(obs.refs),
                "states": states,
                "authoritative": obs.authoritative,
                "source": obs.note,
            },
            self._now(),
            self.verifier,
        )
        record = self.journal.get(operation_id)
        assert record is not None
        if base == "conflict":
            self.journal.set_status(
                operation_id,
                "conflict",
                self._now(),
                self.verifier,
                {"states": states, "other_steps": self._merge_other(obs, other_steps, record)},
            )
            return ReconcileResult(
                operation_id=operation_id,
                status="conflict",
                mode=mode,
                overall_complete=False,
                steps=states,
                other_steps=self._merge_other(obs, other_steps, record),
                resumed=True,
                reasons=(self._conflict_reason(updates, states, heading="恢复观察与预期冲突"),),
                raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]),
                recorded=True,
            )
        if base == "complete_refs":
            missing = self._missing_receipts(record, [update.step_key() for update in updates])
            if missing and not self._has_verification(record):
                self.journal.append_event(
                    operation_id,
                    "verification",
                    {
                        "verified_after_loss": True,
                        "authoritative": obs.authoritative,
                        "source": obs.note,
                        "refs": dict(obs.refs),
                        "missing_receipts": list(missing),
                        "note": "核实权威目标与来源；不重复执行，不伪造原回执",
                    },
                    self._now(),
                    self.verifier,
                )
            record = self.journal.get(operation_id)
            assert record is not None
            verified = bool(missing) or self._has_verification(record)
            return self._complete_result(
                operation_id,
                record,
                mode,
                updates,
                states,
                self._merge_other(obs, other_steps, record),
                verified_after_loss=verified,
                executed=(),
                resumed=True,
            )
        if base == "not_applied":
            if not effective_retry:
                reason = _deny(
                    "RETRY_NOT_AUTHORIZED",
                    "观察确认尚未实施，但原许可未包含重试许可，不得继续",
                    obj=operation_id,
                    rule="目标未明或未获重试许可时不重试",
                    alternative="由用户在原授权中明确包含 permit_retry 或按精确目标/旧值重新授权",
                    evidence=f"states={states}",
                )
                self.journal.set_status(
                    operation_id,
                    "not_applied",
                    self._now(),
                    self.verifier,
                    {
                        "states": states,
                        "retry_allowed": False,
                        "other_steps": self._merge_other(obs, other_steps, record),
                    },
                )
                record = self.journal.get(operation_id)
                assert record is not None
                return ReconcileResult(
                    operation_id=operation_id,
                    status="not_applied",
                    mode=mode,
                    overall_complete=False,
                    steps=states,
                    other_steps=self._merge_other(obs, other_steps, record),
                    resumed=True,
                    reasons=(reason,),
                    raw_receipts=self._raw_receipts(record, [update.step_key() for update in updates]),
                    recorded=True,
                )
            executed = self._execute(operation_id, mode, updates)
            return self._finish_after_execution(
                operation_id,
                mode,
                updates,
                other_steps,
                executed=executed,
                resumed=True,
            )
        # base == "partial": re-verify target and authorization, then only
        # complete the missing step(s); keep existing raw receipts.
        missing_updates = tuple(update for update in updates if states.get(update.step_key()) != "target")
        for update in missing_updates:
            covered = bool({"push", "publish"} & set(authorization.actions)) if update.kind == "branch" else "tag" in authorization.actions
            if not covered:
                reason = _deny(
                    "STEP_NOT_AUTHORIZED",
                    f"补缺步骤 {update.step_key()} 未获授权",
                    obj=update.ref,
                    rule="补缺步骤需覆盖授权，不得静默改变授权方式",
                    alternative="由用户补充该步骤授权后再补缺",
                    evidence=f"actions={list(authorization.actions)}",
                )
                return self._denied_result(operation_id, [reason], mode=mode)
        self.journal.set_status(
            operation_id,
            "partial",
            self._now(),
            self.verifier,
            {
                "states": states,
                "missing_steps": [update.step_key() for update in missing_updates],
                "other_steps": self._merge_other(obs, other_steps, record),
            },
        )
        executed = self._execute(operation_id, mode, missing_updates)
        return self._finish_after_execution(
            operation_id,
            mode,
            updates,
            other_steps,
            executed=executed,
            resumed=True,
        )

    def _replay_complete(
        self,
        existing: dict[str, Any],
        mode: str,
        updates: Sequence[RefUpdate],
        other_steps: Mapping[str, str] | None,
    ) -> ReconcileResult:
        other = self._merge_other(None, other_steps, existing)
        missing_facts = self._missing_other_facts(existing, other)
        if other:
            other_ok = all(value == "complete" for value in other.values())
        else:
            other_ok = not missing_facts
        status = "complete" if other_ok else "incomplete"
        steps = {update.step_key(): "target" for update in updates}
        verified = self._has_verification(existing)
        reasons: tuple[DenyReason, ...] = ()
        if not other_ok:
            reasons = (
                self._other_incomplete_reason(other, missing_facts=missing_facts),
            )
            if existing.get("status") == "complete":
                operation_id = str(existing.get("operation_id", ""))
                self.journal.set_status(
                    operation_id,
                    "incomplete",
                    self._now(),
                    self.verifier,
                    {
                        "states": steps,
                        "other_steps": other,
                        "verified_after_loss": verified,
                        "mode": mode,
                        "repaired_from_complete": True,
                    },
                )
                existing = self.journal.get(operation_id) or existing
        return ReconcileResult(
            operation_id=existing.get("operation_id", ""),
            status=status,
            mode=mode,
            overall_complete=other_ok,
            steps=steps,
            other_steps=other,
            verified_after_loss=verified,
            resumed=False,
            replayed=True,
            executed_steps=(),
            reasons=reasons,
            raw_receipts=self._raw_receipts(existing, [update.step_key() for update in updates]),
            recorded=True,
        )
