"""Authorize (SP-10, SPEC-R5-RELEASE).

Per-action user authorization scope check.  Every refusal is actionable and
fail-closed: missing freeze, verification evidence or per-action permission
never executes; protection conflicts pause and escalate instead of relaxing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .common import (
    BRANCH_REF_PREFIX,
    KNOWN_ACTIONS,
    TAG_REF_PREFIX,
    DenyReason,
    ProtectionPolicy,
    is_exact_object,
    is_exact_ref,
    iso,
    parse_time,
)


def grant_dialog_hint(detail: str) -> str:
    return (
        f"{detail}。由助手用 AskUserQuestion 或宿主等价工具逐项询问项目、动作、"
        "精确目标和候选，用户明确同意后由助手记录 AuthorizationGrant 并重新核验。"
        "拒绝或未答时停止。"
    )


def _deny(
    code: str,
    message: str,
    *,
    obj: str = "",
    rule: str = "",
    alternative: str = "",
    evidence: str = "",
) -> DenyReason:
    if code.startswith("AUTH_") or code in {
        "GRANT_MISMATCH", "ACTION_NOT_AUTHORIZED", "TARGET_NOT_AUTHORIZED", "TAG_UNLICENSED",
        "OLD_VALUE_MISMATCH", "TARGET_OBJECT_MISMATCH", "CANDIDATE_MISMATCH",
    }:
        alternative = grant_dialog_hint(alternative)
    return DenyReason(
        code=code,
        message=message,
        object=obj,
        rule=rule,
        alternative=alternative,
        evidence=evidence,
    )


@dataclass(frozen=True)
class ActionRequest:
    user: str
    project: str
    actions: tuple[str, ...]
    targets: tuple[str, ...]
    branch: str
    exact_refs: Mapping[str, str | None]
    old_values: Mapping[str, str | None]
    target_objects: Mapping[str, str]
    candidate_id: str
    grant_id: str | None = None
    delete: bool = False
    mirror: bool = False
    all_refs: bool = False
    dynamic_targets: bool = False


@dataclass(frozen=True)
class AuthorizationGrant:
    id: str
    user: str
    project: str
    actions: tuple[str, ...]
    targets: tuple[str, ...]
    branch: str
    exact_refs: Mapping[str, str | None]
    old_values: Mapping[str, str | None]
    target_objects: Mapping[str, str]
    candidate_id: str
    issued_at: str | datetime
    expires_at: str | datetime
    revoked: bool = False
    permit_retry: bool = False
    force: bool = False


@dataclass(frozen=True)
class CurrentState:
    project: str
    branch: str
    refs: Mapping[str, str | None]
    candidate_id: str
    frozen_candidate_id: str | None
    verification_valid: bool
    verification_evidence: str | None
    now: str | datetime
    revocations: tuple[str, ...] = ()
    protections: ProtectionPolicy = field(default_factory=ProtectionPolicy)
    tag_object_targets: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthDecision:
    status: str
    allowed: bool
    reasons: tuple[DenyReason, ...] = ()
    grant_id: str | None = None
    user: str | None = None
    project: str | None = None
    actions: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    branch: str | None = None
    exact_refs: Mapping[str, str | None] = field(default_factory=dict)
    old_values: Mapping[str, str | None] = field(default_factory=dict)
    target_objects: Mapping[str, str] = field(default_factory=dict)
    candidate_id: str | None = None
    expires_at: str | None = None
    permit_retry: bool = False
    revoked: bool = False
    force: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allowed": self.allowed,
            "reasons": [reason.to_dict() for reason in self.reasons],
            "grant_id": self.grant_id,
            "user": self.user,
            "project": self.project,
            "actions": list(self.actions),
            "targets": list(self.targets),
            "branch": self.branch,
            "exact_refs": dict(self.exact_refs),
            "old_values": dict(self.old_values),
            "target_objects": dict(self.target_objects),
            "candidate_id": self.candidate_id,
            "expires_at": self.expires_at,
            "permit_retry": self.permit_retry,
            "revoked": self.revoked,
            "force": self.force,
        }


def _target_is_dynamic(target: Any) -> bool:
    if not isinstance(target, str) or not target.strip():
        return True
    if target in {"HEAD", "all"} or target.startswith("-"):
        return True
    for marker in ("*", "?", "~", "^", " ", "@{", "...", "\\"):
        if marker in target:
            return True
    return False


def _target_is_ref(target: str) -> bool:
    return target.startswith(BRANCH_REF_PREFIX) or target.startswith(TAG_REF_PREFIX)


def _target_is_exact(target: str) -> bool:
    if _target_is_ref(target):
        return is_exact_ref(target)
    if _target_is_dynamic(target):
        return False
    return ":" not in target or target.split(":", 1)[0].isalnum()


def Authorize(
    request: ActionRequest,
    grant: AuthorizationGrant | None,
    state: CurrentState,
    *,
    prerequisites: Any = None,
    require_prerequisites: bool = False,
) -> AuthDecision:
    """Check user, project, per-action scope, exact refs, candidate, freeze,
    evidence, validity, revocation and current protection constraints."""
    reasons: list[DenyReason] = []
    pauses: list[DenyReason] = []

    if grant is not None and not isinstance(grant, AuthorizationGrant):
        reason = _deny(
            "AUTH_MISSING",
            "缺少用户授权记录；任务提交回执、前置证据或其它对象不能充当发布/推送/部署授权",
            obj=type(grant).__name__,
            rule="发布、推送、部署逐动作明示，任务回执不得授予或替代用户授权",
            alternative="任务回执不能替代本次精确授权",
            evidence=f"grant_type={type(grant).__name__}",
        )
        return AuthDecision(status="denied", allowed=False, reasons=(reason,))

    if grant is None:
        reason = _deny(
            "AUTH_MISSING",
            "缺少用户授权记录，不得执行发布/推送/部署",
            obj=f"{request.project}:{','.join(request.targets) or request.candidate_id}",
            rule="发布、推送、部署逐动作明示且缺授权不得执行",
            alternative="不得复用旧授权或伪造批准",
            evidence=f"grant_id={request.grant_id}",
        )
        return AuthDecision(status="denied", allowed=False, reasons=(reason,))

    if request.grant_id is not None and request.grant_id != grant.id:
        reasons.append(
            _deny(
                "GRANT_MISMATCH",
                "请求引用的授权记录 ID 与提供授权不一致",
                obj=str(request.grant_id),
                rule="授权记录必须逐次核对",
                alternative="核对最新授权记录后重新发起",
                evidence=f"grant={grant.id}",
            )
        )

    # Identity, project.
    if not request.user or request.user != grant.user:
        reasons.append(
            _deny(
                "AUTH_USER_MISMATCH",
                "请求用户与授权用户不一致",
                obj=request.user,
                rule="核对授权用户",
                alternative="由被授权用户重新授权",
                evidence=f"grant_user={grant.user}",
            )
        )
    if not request.project or request.project != grant.project or request.project != state.project:
        reasons.append(
            _deny(
                "AUTH_PROJECT_MISMATCH",
                "请求、授权与当前项目不一致",
                obj=request.project,
                rule="授权仅限当前项目",
                alternative="确认项目身份后由当前项目用户重新授权",
                evidence=f"grant={grant.project} state={state.project}",
            )
        )

    # Actions: every requested action must be explicit and known.
    actions = tuple(dict.fromkeys(request.actions))
    grant_actions = set(grant.actions)
    if not actions:
        reasons.append(
            _deny(
                "ACTION_UNKNOWN",
                "请求未声明动作集合",
                obj=request.project,
                rule="发布、推送、部署逐动作明示",
                alternative="明示动作集合（publish/push/deploy/tag）",
                evidence="actions=[]",
            )
        )
    for action in actions:
        if action not in KNOWN_ACTIONS:
            reasons.append(
                _deny(
                    "ACTION_UNKNOWN",
                    f"未知动作 {action}",
                    obj=action,
                    rule="只接受明示的已知动作",
                    alternative="改为 publish/push/deploy/tag 之一并取得授权",
                    evidence=f"actions={list(actions)}",
                )
            )
            continue
        if action not in grant_actions:
            reasons.append(
                _deny(
                    "ACTION_NOT_AUTHORIZED",
                    f"动作 {action} 未在用户授权中逐项明示",
                    obj=action,
                    rule="发布、推送、部署逐动作明示，不得动作混用",
                    alternative=f"由用户补充动作 {action} 的单独授权",
                    evidence=f"requested={list(actions)} granted={list(grant.actions)}",
                )
            )

    # Target shape / dynamic / broad / delete / mirror.
    targets = tuple(dict.fromkeys(request.targets))
    if not targets:
        reasons.append(
            _deny(
                "TARGET_UNKNOWN",
                "未提供明确目标",
                obj=request.project,
                rule="目标不明一律拒绝",
                alternative="提供精确的目标引用（refs/heads/<branch>、refs/tags/<tag> 或精确部署目标）",
                evidence="targets=[]",
            )
        )
    if request.delete:
        reasons.append(
            _deny(
                "TARGET_DELETE",
                "删除引用不被允许",
                obj=",".join(targets),
                rule="删除操作一律拒绝",
                alternative="保留原引用；如确需删除，另立决策并由用户显式确认",
                evidence="delete=true",
            )
        )
    if request.mirror:
        reasons.append(
            _deny(
                "TARGET_MIRROR",
                "镜像推送不被允许",
                obj=",".join(targets),
                rule="全量或镜像操作一律拒绝",
                alternative="改为精确引用单步授权",
                evidence="mirror=true",
            )
        )
    if request.all_refs:
        reasons.append(
            _deny(
                "TARGET_BROAD",
                "全量引用操作不被允许",
                obj=",".join(targets),
                rule="全量或镜像操作一律拒绝",
                alternative="逐个精确引用单独授权",
                evidence="all_refs=true",
            )
        )
    if request.dynamic_targets:
        reasons.append(
            _deny(
                "TARGET_DYNAMIC",
                "动态目标不被允许",
                obj=",".join(targets),
                rule="目标不明或动态一律拒绝",
                alternative="提供精确引用与精确对象 ID",
                evidence="dynamic_targets=true",
            )
        )

    grant_targets = set(grant.targets)
    has_branch_target = any(target.startswith(BRANCH_REF_PREFIX) for target in targets)
    has_tag_target = any(target.startswith(TAG_REF_PREFIX) for target in targets)

    if has_branch_target and not ({"push", "publish"} & set(actions)):
        reasons.append(
            _deny(
                "ACTION_NOT_AUTHORIZED",
                "分支更新目标未声明 push 或 publish 动作",
                obj=",".join(t for t in targets if t.startswith(BRANCH_REF_PREFIX)),
                rule="每个目标步骤都须有明示动作授权",
                alternative="在请求与授权中明示 push 或 publish",
                evidence=f"actions={list(actions)}",
            )
        )

    if has_tag_target and "tag" not in actions:
        reasons.append(
            _deny(
                "TAG_UNLICENSED",
                "标签目标缺少单独许可（tag 动作）",
                obj=",".join(t for t in targets if t.startswith(TAG_REF_PREFIX)),
                rule="无单独许可的标签一律拒绝",
                alternative="由用户单独授权 tag 动作并指定精确标签名",
                evidence=f"actions={list(actions)}",
            )
        )
    if has_tag_target and "tag" not in grant_actions:
        reasons.append(
            _deny(
                "TAG_UNLICENSED",
                "用户授权未包含单独标签许可",
                obj=",".join(t for t in targets if t.startswith(TAG_REF_PREFIX)),
                rule="无单独许可的标签一律拒绝",
                alternative="由用户单独授权 tag 动作",
                evidence=f"granted={list(grant.actions)}",
            )
        )

    if has_branch_target and not ({"push", "publish"} & grant_actions):
        reasons.append(
            _deny(
                "ACTION_NOT_AUTHORIZED",
                "分支更新缺少 push/publish 授权",
                obj=",".join(t for t in targets if t.startswith(BRANCH_REF_PREFIX)),
                rule="每个目标步骤都须有明示动作授权",
                alternative="由用户补充 push 或 publish 授权",
                evidence=f"granted={list(grant.actions)}",
            )
        )

    # Current branch constraint.
    if request.branch != state.branch or grant.branch != state.branch:
        reasons.append(
            _deny(
                "WRONG_BRANCH",
                "目标分支不是当前分支",
                obj=request.branch,
                rule="只允许当前分支（禁止动态或非当前分支）",
                alternative=f"切换到当前分支 {state.branch} 或由用户按当前分支重新授权",
                evidence=f"request={request.branch} grant={grant.branch} current={state.branch}",
            )
        )

    # Exact refs, old values, target objects, grant coverage.
    expected_branch_ref = f"{BRANCH_REF_PREFIX}{request.branch}"
    for target in targets:
        if not _target_is_exact(target):
            reasons.append(
                _deny(
                    "TARGET_DYNAMIC",
                    f"目标不是精确引用：{target}",
                    obj=target,
                    rule="目标不明、动态或通配一律拒绝",
                    alternative="改为 refs/heads/<当前分支> 或 refs/tags/<精确标签>",
                    evidence=f"targets={list(targets)}",
                )
            )
        if target not in grant_targets:
            reasons.append(
                _deny(
                    "TARGET_NOT_AUTHORIZED",
                    "目标未包含在用户授权中",
                    obj=target,
                    rule="授权目标必须逐项匹配",
                    alternative="由用户补充该精确目标的授权",
                    evidence=f"granted={list(grant.targets)}",
                )
            )
        if target in request.exact_refs and target in request.old_values:
            exact_value = request.exact_refs[target]
            old_value = request.old_values[target]
            if exact_value != old_value:
                reasons.append(
                    _deny(
                        "OLD_VALUE_MISMATCH",
                        "精确引用与旧值不一致",
                        obj=target,
                        rule="精确引用和旧值必须一致",
                        alternative="按当前引用重新解析精确对象与旧值",
                        evidence=f"exact={exact_value} old={old_value}",
                    )
                )
            if old_value is not None and not is_exact_object(old_value):
                reasons.append(
                    _deny(
                        "REF_NOT_EXACT",
                        "旧值不是精确对象 ID",
                        obj=target,
                        rule="必须使用 40 位精确对象 ID",
                        alternative="提供完整对象 ID",
                        evidence=f"old_value={old_value}",
                    )
                )
            observed = state.refs.get(target)
            if observed != old_value:
                reasons.append(
                    _deny(
                        "OLD_VALUE_MISMATCH",
                        "当前观察值与授权旧值不一致",
                        obj=target,
                        rule="旧值必须与权威观察一致",
                        alternative="重新观察当前引用并取得新的精确授权",
                        evidence=f"expected_old={old_value} observed={observed}",
                    )
                )
        else:
            reasons.append(
                _deny(
                    "REF_NOT_EXACT",
                    "缺少该目标的精确引用或旧值",
                    obj=target,
                    rule="核对精确引用和旧值",
                    alternative="补充 exact_refs 与 old_values（无旧值用 None）",
                    evidence=f"target={target}",
                )
            )

        target_object = request.target_objects.get(target)
        if not is_exact_object(target_object):
            reasons.append(
                _deny(
                    "TARGET_OBJECT_INVALID",
                    "缺少或非法目标对象 ID",
                    obj=target,
                    rule="目标提交/标签对象必须精确",
                    alternative="提供 40 位目标提交或标签对象 ID",
                    evidence=f"target_object={target_object}",
                )
            )

        if target in grant.exact_refs:
            if grant.exact_refs[target] != request.exact_refs.get(target):
                reasons.append(
                    _deny(
                        "GRANT_MISMATCH",
                        "请求精确引用超出授权",
                        obj=target,
                        rule="请求不得超过授权范围",
                        alternative="由用户按该精确引用重新授权",
                        evidence=f"grant={grant.exact_refs[target]} request={request.exact_refs.get(target)}",
                    )
                )
        else:
            reasons.append(
                _deny(
                    "GRANT_MISMATCH",
                    "授权未覆盖该目标的精确引用",
                    obj=target,
                    rule="请求不得超过授权范围",
                    alternative="由用户补充该精确引用授权",
                    evidence=f"target={target}",
                )
            )
        if target in grant.old_values:
            if grant.old_values[target] != request.old_values.get(target):
                reasons.append(
                    _deny(
                        "GRANT_MISMATCH",
                        "请求旧值超出授权",
                        obj=target,
                        rule="请求不得超过授权范围",
                        alternative="由用户按该旧值重新授权",
                        evidence=f"grant={grant.old_values[target]} request={request.old_values.get(target)}",
                    )
                )
        else:
            reasons.append(
                _deny(
                    "GRANT_MISMATCH",
                    "授权未覆盖该目标的旧值",
                    obj=target,
                    rule="请求不得超过授权范围",
                    alternative="由用户补充旧值授权",
                    evidence=f"target={target}",
                )
            )
        if target in grant.target_objects:
            if grant.target_objects[target] != target_object:
                reasons.append(
                    _deny(
                        "GRANT_MISMATCH",
                        "请求目标对象超出授权",
                        obj=target,
                        rule="请求不得超过授权范围",
                        alternative="由用户按该目标对象重新授权",
                        evidence=f"grant={grant.target_objects[target]} request={target_object}",
                    )
                )
        else:
            reasons.append(
                _deny(
                    "GRANT_MISMATCH",
                    "授权未覆盖该目标对象",
                    obj=target,
                    rule="请求不得超过授权范围",
                    alternative="由用户补充目标对象授权",
                    evidence=f"target={target}",
                )
            )

        if target.startswith(BRANCH_REF_PREFIX) and target != expected_branch_ref:
            reasons.append(
                _deny(
                    "WRONG_BRANCH",
                    "目标分支引用不是当前分支",
                    obj=target,
                    rule="只允许当前分支",
                    alternative=f"使用 {expected_branch_ref}",
                    evidence=f"current_branch={state.branch}",
                )
            )
        if target.startswith(TAG_REF_PREFIX) and is_exact_object(target_object):
            branch_object = request.target_objects.get(expected_branch_ref)
            if is_exact_object(branch_object) and target_object != branch_object:
                # Annotated/non-lightweight tag object: its peel target must be
                # verified against the branch target commit; a missing or
                # invalid peel mapping is an unknown target (fail-closed).
                peeled = state.tag_object_targets.get(target_object)
                if not is_exact_object(peeled):
                    reasons.append(
                        _deny(
                            "TAG_TARGET_UNKNOWN",
                            "标签对象指向的目标提交未知（缺少或非法 peel 映射）",
                            obj=target,
                            rule="目标未明不得放行；标签对象必须核实指向目标提交",
                            alternative=(
                                "查询并核实该标签对象的 peel 目标提交"
                                "（写入 state.tag_object_targets）后重新授权"
                            ),
                            evidence=(
                                f"tag_object={target_object} branch_target={branch_object} "
                                f"peel={peeled!r}"
                            ),
                        )
                    )
                elif peeled != branch_object:
                    reasons.append(
                        _deny(
                            "TARGET_OBJECT_MISMATCH",
                            "标签对象指向的提交偏离目标提交",
                            obj=target,
                            rule="目标提交/标签对象必须一致",
                            alternative="重新确认标签指向并重新授权",
                            evidence=f"tag_peeled={peeled} branch_target={branch_object}",
                        )
                    )

    # Candidate binding, freeze and verification evidence.
    if (
        not request.candidate_id
        or request.candidate_id != state.candidate_id
        or grant.candidate_id != state.candidate_id
    ):
        reasons.append(
            _deny(
                "CANDIDATE_CHANGED",
                "候选身份与冻结/授权候选不一致（换候选后旧批准失效）",
                obj=request.candidate_id,
                rule="候选变更后必须重新验证并重新授权",
                alternative="对新候选重新运行 CheckCandidate 并取得新授权",
                evidence=f"request={request.candidate_id} grant={grant.candidate_id} current={state.candidate_id}",
            )
        )
    if not state.frozen_candidate_id or state.frozen_candidate_id != request.candidate_id:
        reasons.append(
            _deny(
                "FREEZE_MISSING",
                "缺少有效冻结或冻结候选不一致",
                obj=request.candidate_id,
                rule="冻结、核验证据和用户授权缺一不得执行",
                alternative="先完成候选冻结与独立复核",
                evidence=f"frozen={state.frozen_candidate_id}",
            )
        )
    if not state.verification_valid or not state.verification_evidence:
        reasons.append(
            _deny(
                "EVIDENCE_MISSING",
                "缺少有效核验证据",
                obj=request.candidate_id,
                rule="冻结、核验证据和用户授权缺一不得执行",
                alternative="补齐核验证据并重新冻结/授权",
                evidence=f"verification_valid={state.verification_valid} evidence={state.verification_evidence}",
            )
        )

    # Validity window and revocation.
    now_dt: datetime | None = None
    expires_dt: datetime | None = None
    try:
        issued_dt = parse_time(grant.issued_at)
        expires_dt = parse_time(grant.expires_at)
        now_dt = parse_time(state.now)
    except (ValueError, TypeError):
        reasons.append(
            _deny(
                "AUTH_TIME_INVALID",
                "授权有效期或当前时间无法解析",
                obj=grant.id,
                rule="授权有效期必须可核对",
                alternative="使用 ISO-8601 时间重新签发授权",
                evidence=f"issued_at={grant.issued_at} expires_at={grant.expires_at}",
            )
        )
    else:
        if now_dt < issued_dt:
            reasons.append(
                _deny(
                    "AUTH_NOT_YET_VALID",
                    "授权尚未生效",
                    obj=grant.id,
                    rule="核对授权有效期",
                    alternative=f"在 {iso(issued_dt)} 之后执行或重新授权",
                    evidence=f"now={iso(now_dt)} issued_at={iso(issued_dt)}",
                )
            )
        if now_dt > expires_dt:
            reasons.append(
                _deny(
                    "AUTH_EXPIRED",
                    "用户授权已过期",
                    obj=grant.id,
                    rule="过期授权不得复用",
                    alternative="由用户重新签发当前有效期授权",
                    evidence=f"now={iso(now_dt)} expires_at={iso(expires_dt)}",
                )
            )
    if grant.revoked or grant.id in state.revocations:
        reasons.append(
            _deny(
                "AUTH_REVOKED",
                "用户授权已撤销",
                obj=grant.id,
                rule="撤销授权不得复用",
                alternative="由用户重新授权",
                evidence=f"revoked={grant.revoked} in_revocations={grant.id in state.revocations}",
            )
        )

    # Protection conflicts pause and escalate; they never auto-relax.
    if has_branch_target and not state.protections.allow_branch_update:
        pauses.append(
            _deny(
                "PROTECTION_CONFLICT",
                "现行保护不允许更新目标分支",
                obj=",".join(t for t in targets if t.startswith(BRANCH_REF_PREFIX)),
                rule="现行保护不允许所需组合时暂停并上报，禁止自动放宽",
                alternative="由用户或仓库管理员调整保护策略后再执行",
                evidence=f"protections={state.protections.to_dict()}",
            )
        )
    if has_tag_target and not state.protections.allow_tag_create:
        pauses.append(
            _deny(
                "PROTECTION_CONFLICT",
                "现行保护不允许创建目标标签",
                obj=",".join(t for t in targets if t.startswith(TAG_REF_PREFIX)),
                rule="现行保护不允许所需组合时暂停并上报，禁止自动放宽",
                alternative="由用户或仓库管理员调整保护策略后再执行",
                evidence=f"protections={state.protections.to_dict()}",
            )
        )
    if state.protections.requires_force and not grant.force:
        pauses.append(
            _deny(
                "PROTECTION_CONFLICT",
                "现行保护要求强制更新但授权未包含且不得自动放宽",
                obj=",".join(targets),
                rule="现行保护不允许所需组合时暂停并上报，禁止自动放宽",
                alternative="由用户明确决定是否授权强制更新或调整保护",
                evidence=f"protections={state.protections.to_dict()} force={grant.force}",
            )
        )
    if state.protections.require_atomic and not state.protections.atomic_available:
        pauses.append(
            _deny(
                "PROTECTION_CONFLICT",
                "保护要求原子更新但当前后端不支持，不得静默改为分步",
                obj=",".join(targets),
                rule="现行保护不允许所需组合时暂停并上报，禁止自动放宽",
                alternative="恢复原子能力或由用户调整保护策略",
                evidence=f"protections={state.protections.to_dict()}",
            )
        )

    if prerequisites is not None or require_prerequisites:
        from .prerequisites import evaluate_prerequisite_gate

        reasons.extend(
            evaluate_prerequisite_gate(
                prerequisites,
                candidate_id=request.candidate_id,
                project=request.project,
                require=require_prerequisites,
            )
        )

    if reasons:
        return AuthDecision(
            status="denied",
            allowed=False,
            reasons=tuple(reasons + pauses),
            grant_id=grant.id,
            user=request.user,
            project=request.project,
            actions=actions,
            targets=targets,
            branch=request.branch,
            candidate_id=request.candidate_id,
        )
    if pauses:
        return AuthDecision(
            status="paused",
            allowed=False,
            reasons=tuple(pauses),
            grant_id=grant.id,
            user=request.user,
            project=request.project,
            actions=actions,
            targets=targets,
            branch=request.branch,
            candidate_id=request.candidate_id,
        )
    return AuthDecision(
        status="allowed",
        allowed=True,
        grant_id=grant.id,
        user=grant.user,
        project=grant.project,
        actions=actions,
        targets=targets,
        branch=request.branch,
        exact_refs=dict(request.exact_refs),
        old_values=dict(request.old_values),
        target_objects=dict(request.target_objects),
        candidate_id=request.candidate_id,
        expires_at=iso(expires_dt) if expires_dt is not None else str(grant.expires_at),
        permit_retry=grant.permit_retry,
        revoked=False,
        force=grant.force,
    )
