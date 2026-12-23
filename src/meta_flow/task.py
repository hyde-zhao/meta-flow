"""任务卡、评审任务、提示词与验收状态机。

0146：任务卡路径字段存 ``workspace:<子项目 id>`` 可移植引用（或 workspace
根相对路径），由本地注册解析；legacy 绝对路径可读，doctor 只 warning，
``mf task rebase-paths`` 默认 dry-run、apply 需真实用户授权并写 ledger。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from . import bug, identity, knowledge, roles, superseded, widp
from . import doctor as process_doctor
from .state import ledger_append, ledger_record, refresh_current, review_needs_rework, task_summary
from .workspace import (
    delivery_project_dir,
    load_current_state,
    portable_project_ref,
    registered_subprojects,
    resolve_contract,
    resolve_portable_ref,
    resolve_task_path_field,
    task_path_warnings,
)
from .yaml_io import read_yaml

TASK_ID_RE = re.compile(r"^(R\d+)-(P\d+)-T(\d{3})$")
RISKS = ("low", "medium", "high", "critical")
KINDS = ("implement", "design", "verify", "document", "review", "fix", "decision")
# BUG-0009 A1：manager 可执行的非实现类任务；executor_role 必须为 manager。
MANAGER_EXECUTABLE_KINDS = frozenset({"review", "verify", "document", "decision"})
ACTIVE_STATUSES = {
    "draft",
    "ready",
    "in_progress",
    "submitted",
    "blocked",
    "rework",
    "rejected",
}
DEFAULT_REVIEW = {
    "low": "manager",
    "medium": "independent",
    "high": "independent",
    "critical": "user",
}
CHECKLIST = ["requirements", "design", "contracts", "tests", "security", "scope", "maintainability"]
RELEASE_STEP_FIELDS = ("step", "executor", "next_owner", "evidence", "gate")
SCOPE_MODES = ("single_subproject", "cross_subproject", "workspace")
SCOPE_OPERATIONS = {"read", "test", "release", "sync", "doctor"}
# TASK-CARD/MFP-0033：安全类任务负向矩阵必须覆盖的攻击面分组。
SECURITY_MATRIX_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("命令首词", ("命令首词", "首词", "首个可执行", "first token")),
    ("前缀命令", ("前缀命令", "前缀", "前置命令", "prefix")),
    ("参数伪装", ("参数伪装", "参数", "argument")),
    ("操作符/替换", ("操作符", "替换", "substitution", "&&", "$(")),
    ("跨项目", ("跨项目", "跨子项目", "其他子项目", "cross")),
    ("越界", ("越界", "越出", "outside")),
    ("module/subprocess/list", ("module", "subprocess", "list", "列表", "python -m")),
    ("alias/importlib/getattr/拼接", ("alias", "importlib", "getattr", "拼接")),
    ("cd/嵌套 shell/env/session_id", ("cd", "嵌套", "nested", "env", "环境变量", "session_id")),
)
SECURITY_NEGATIVE_WORDS = ("不", "禁", "拒绝", "不得", "不能", "only", "仅")
# 任务包预算档位（MFP-0007 A4）：按 effort 提供匹配档位，TASK.yaml 的
# packet_budget 显式值优先。
PACKET_BUDGET_TIERS: dict[str, dict[str, int]] = {
    "XS": {"files": 8, "bytes": 32768},
    "S": {"files": 10, "bytes": 65536},
    "M": {"files": 30, "bytes": 262144},
    "L": {"files": 50, "bytes": 524288},
    "XL": {"files": 60, "bytes": 1048576},
}


def _default_owner_for(kind: str) -> str:
    """任务默认责任主体：design=designer，decision=manager，其余=worker。"""
    if kind == "design":
        return "designer"
    if kind == "decision":
        return "manager"
    return "worker"


# ---------------------------------------------------------------------------
# 任务链（pipeline）与阶段执行单元（R3-P4-T050 / DP-R3-P4-1.3.3 §C）
#
# 链 = 验收/用户可见单位（仍是单个任务 ID）；阶段 = session/lease/
# allowed_paths/证据单位。`pipeline` 可选：缺失 = single（旧行为不变）。
# 阶段 gate 不是新 acceptance；任务 acceptance 唯一。
# ---------------------------------------------------------------------------
PIPELINE_STAGE_STATUSES = (
    "planned",
    "ready",
    "in_progress",
    "submitted",
    "passed",
    "failed",
    "blocked",
    "skipped",
)
PIPELINE_STAGE_KINDS = (
    "implement",
    "fix",
    "design",
    "review",
    "verify",
    "prepare",
    "publish",
    "smoke",
    "final-review",
)
# review/verify/final-review 阶段只读实现产物（写路径仅流程文件），
# 阶段并集不放行。
PIPELINE_READONLY_KINDS = frozenset({"review", "verify", "final-review"})
PIPELINE_IMPLEMENT_KINDS = frozenset({"implement", "fix", "design"})
PIPELINE_STAGE_EXECUTORS = {
    "implement": "worker",
    "fix": "worker",
    "design": "designer",
    "review": "worker",
    "verify": "worker",
    "prepare": "worker",
    "publish": "maintainer",
    "smoke": "worker",
    "final-review": "manager",
}
# M4：阶段 kind → 允许的 executor_role。防止自定义阶段把 design 配给
# worker、把 publish 配给非 maintainer，破坏角色/发布职责分离。
PIPELINE_STAGE_EXECUTOR_ALLOWED: dict[str, frozenset[str]] = {
    "implement": frozenset({"worker"}),
    "fix": frozenset({"worker"}),
    "design": frozenset({"designer"}),
    "review": frozenset({"worker", "manager"}),
    "verify": frozenset({"worker", "manager"}),
    "prepare": frozenset({"worker"}),
    "publish": frozenset({"maintainer"}),
    "smoke": frozenset({"worker"}),
    "final-review": frozenset({"manager"}),
}
# 任务链模板（R3-P4-T056 / DP-R3-P4-1.3.3 §C.5–C.8）：阶段 = session/lease/
# allowed_paths/证据单位；阶段 gate 只是执行门，不是新的任务 acceptance。
# 默认 single（不建链、不机械建 review）；显式 --pipeline 选择以下模板。
# legacy 一版兼容：--legacy-separate-review 恢复旧行为（中高风险自动建独立
# review 任务），回滚方式见 docs/PIPELINE-1.3.3.md。
PIPELINE_TEMPLATE_NAMES = (
    "single",
    "implement-review",
    "fix-verify",
    "design-review",
    "release",
)
PIPELINE_TEMPLATES: dict[str, list[dict[str, Any]]] = {
    "implement-review": [
        {
            "id": "S1",
            "kind": "implement",
            "gate": {
                "criteria": ["实现与自验 L1 完成", "dev-record/handoff/证据齐全"],
                "evidence": ["dev-record.md", "handoff.md", "evidence/diff.patch"],
            },
        },
        {
            "id": "S2",
            "kind": "review",
            "review_scope": "task",
            "gate": {
                "criteria": ["评审结论 PASS|PASS_WITH_RISK", "本轮 review 文件已更新"],
                "evidence": ["review.md", "review-handoff.md"],
            },
        },
    ],
    "fix-verify": [
        {
            "id": "S1",
            "kind": "fix",
            "gate": {
                "criteria": ["根因/修复/回归证据齐全"],
                "evidence": ["dev-record.md", "handoff.md", "evidence/diff.patch"],
            },
        },
        {
            "id": "S2",
            "kind": "verify",
            "review_scope": "task",
            "gate": {
                "criteria": ["独立验证结论 PASS|PASS_WITH_RISK", "验证者非实现者"],
                "evidence": ["review.md", "review-handoff.md"],
            },
        },
    ],
    "design-review": [
        {
            "id": "S1",
            "kind": "design",
            "gate": {
                "criteria": ["设计包/SPEC/映射产出完整"],
                "evidence": ["dev-record.md", "handoff.md", "specs/"],
            },
        },
        {
            "id": "S2",
            "kind": "review",
            "executor_role": "manager",
            "review_scope": "task",
            "gate": {
                "criteria": [
                    "manager 设计评审（必须与设计阶段不同会话，禁止自审）",
                    "结论 PASS|PASS_WITH_RISK",
                ],
                "evidence": ["review.md", "review-handoff.md"],
            },
        },
    ],
    "release": [
        {
            "id": "S1",
            "kind": "prepare",
            "gate": {
                "criteria": ["release task 步骤表/版本/发布说明准备完成"],
                "evidence": ["dev-record.md", "handoff.md"],
            },
        },
        {
            "id": "S2",
            "kind": "review",
            "executor_role": "manager",
            "review_scope": "task",
            "gate": {
                "criteria": ["发布评审结论 PASS|PASS_WITH_RISK", "用户发布授权记录"],
                "evidence": ["review.md", "review-handoff.md"],
            },
        },
        {
            "id": "S3",
            "kind": "publish",
            "gate": {
                "criteria": ["freeze/smoke/tag/push 完成", "只推当前分支"],
                "evidence": ["RELEASE manifest", "smoke log"],
            },
        },
        {
            "id": "S4",
            "kind": "smoke",
            "gate": {
                "criteria": ["安装/升级 smoke 通过"],
                "evidence": ["evidence/smoke.log"],
            },
        },
        {
            "id": "S5",
            "kind": "final-review",
            "gate": {
                "criteria": ["manager 终审通过", "发布≠关闭（P6 关闭）"],
                "evidence": ["review.md", "review-handoff.md"],
            },
        },
    ],
}


def _pipeline_of(data: dict[str, Any]) -> dict[str, Any] | None:
    """读取 TASK.yaml pipeline；缺失 = single；存在但非法 fail-closed。"""
    raw = data.get("pipeline")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TaskError("pipeline 必须是映射（旧任务无此字段视为 single）")
    stages = raw.get("stages")
    if not isinstance(stages, list) or not stages:
        raise TaskError("pipeline.stages 必须是非空列表")
    return raw


def _pipeline_stages(pipeline: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in pipeline.get("stages") or [] if isinstance(item, dict)]


def _stage_by_id(pipeline: dict[str, Any], stage_id: Any) -> dict[str, Any] | None:
    text = str(stage_id or "")
    for stage in _pipeline_stages(pipeline):
        if str(stage.get("id") or "") == text:
            return stage
    return None


def _current_stage(pipeline: dict[str, Any]) -> dict[str, Any] | None:
    stage = _stage_by_id(pipeline, pipeline.get("current_stage"))
    if stage is not None:
        return stage
    stages = _pipeline_stages(pipeline)
    return stages[0] if stages else None


def _stage_executor(stage: dict[str, Any]) -> str:
    kind = str(stage.get("kind") or "")
    return str(
        stage.get("executor_role")
        or stage.get("owner_role")
        or PIPELINE_STAGE_EXECUTORS.get(kind)
        or "worker"
    )


def _stage_readonly(stage: dict[str, Any]) -> bool:
    return str(stage.get("kind") or "") in PIPELINE_READONLY_KINDS


def _stage_allowed_paths(stage: dict[str, Any]) -> list[str]:
    return [str(item) for item in stage.get("allowed_paths") or [] if str(item)]


def _stage_review_scope(stage: dict[str, Any]) -> list[str]:
    return [str(item) for item in stage.get("review_scope") or [] if str(item)]


def _stage_before(pipeline: dict[str, Any], stage: dict[str, Any]) -> list[dict[str, Any]]:
    """返回阶段之前的阶段列表（顺序推进语义）。"""
    items: list[dict[str, Any]] = []
    for item in _pipeline_stages(pipeline):
        if str(item.get("id")) == str(stage.get("id")):
            break
        items.append(item)
    return items


def _stage_after(pipeline: dict[str, Any], stage: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen = False
    for item in _pipeline_stages(pipeline):
        if seen:
            items.append(item)
        if str(item.get("id")) == str(stage.get("id")):
            seen = True
    return items


def _pipeline_previous_paths(
    pipeline: dict[str, Any], stage: dict[str, Any]
) -> list[str]:
    """阶段之前的已执行阶段 allowed_paths（review/verify 只读实现产物）。"""
    paths: list[str] = []
    for item in _stage_before(pipeline, stage):
        paths.extend(_stage_allowed_paths(item))
    return list(dict.fromkeys(paths))


def _stage_scope_paths(
    pipeline: dict[str, Any], stage: dict[str, Any]
) -> list[str]:
    """阶段可读范围：本阶段 review_scope + 之前实现阶段 allowed_paths。"""
    paths = _stage_review_scope(stage)
    if _stage_readonly(stage):
        paths.extend(_pipeline_previous_paths(pipeline, stage))
    return list(dict.fromkeys(item for item in paths if item))


def _pipeline_sequence_errors(data: dict[str, Any]) -> list[str]:
    """阶段 schema/顺序/current_stage 一致性（validate/start/accept 共用）。"""
    pipeline = _pipeline_of(data)
    if pipeline is None:
        return []
    stages = _pipeline_stages(pipeline)
    errors: list[str] = []
    if not stages:
        return ["pipeline.stages 为空"]
    ids: list[str] = []
    for item in stages:
        stage_id = str(item.get("id") or "").strip()
        if not stage_id:
            errors.append("pipeline.stages 条目缺少 id")
            continue
        if stage_id in ids:
            errors.append(f"pipeline.stages id 重复: {stage_id}")
        ids.append(stage_id)
        if re.fullmatch(r"S\d+", stage_id) is None:
            errors.append(f"阶段 id 必须形如 S1: {stage_id}")
        kind = str(item.get("kind") or "")
        if kind not in PIPELINE_STAGE_KINDS:
            errors.append(f"阶段 {stage_id} kind 非法: {kind}")
        status = str(item.get("status") or "")
        if status not in PIPELINE_STAGE_STATUSES:
            errors.append(f"阶段 {stage_id} status 非法: {status}")
        executor = _stage_executor(item)
        if executor not in roles.ROLE_NAMES:
            errors.append(f"阶段 {stage_id} executor_role 非法: {executor}")
        allowed_executors = PIPELINE_STAGE_EXECUTOR_ALLOWED.get(kind)
        if allowed_executors and executor not in allowed_executors:
            errors.append(
                f"阶段 {stage_id} kind={kind} 的 executor_role 必须为 "
                f"{'/'.join(sorted(allowed_executors))}: {executor}"
            )
        if _stage_readonly(item) and _stage_allowed_paths(item):
            errors.append(f"review/verify 阶段 {stage_id} allowed_paths 必须为空（只读）")
    if not ids:
        return errors
    current_id = str(pipeline.get("current_stage") or "")
    if current_id not in ids:
        errors.append(f"pipeline.current_stage={current_id!r} 不在 stages 中")
    else:
        current_index = ids.index(current_id)
        for index, item in enumerate(stages):
            status = str(item.get("status") or "")
            if index < current_index and status not in {"passed", "skipped"}:
                errors.append(
                    f"阶段 {ids[index]} 在 current_stage {current_id} 之前但 "
                    f"status={status}（应为 passed/skipped）"
                )
            if index == current_index and status not in {
                "planned",
                "ready",
                "in_progress",
                "submitted",
                "blocked",
                "failed",
            }:
                errors.append(f"当前阶段 {ids[index]} status={status} 非法")
            if index > current_index and status not in {
                "planned",
                "ready",
                "skipped",
                "failed",
                "blocked",
            }:
                errors.append(
                    f"阶段 {ids[index]} 在 current_stage 之后但 status={status}"
                    "（应为 planned/ready/skipped；failed/blocked 视为回退痕迹）"
                )
    active = [
        item
        for item in stages
        if str(item.get("status") or "") in {"in_progress", "submitted"}
    ]
    if len(active) > 1:
        errors.append(
            "pipeline 同时存在多个 in_progress/submitted 阶段: "
            + ", ".join(str(item.get("id")) for item in active)
        )
    return errors


def _pipeline_scope_errors(data: dict[str, Any]) -> list[str]:
    """INV-1/0139：阶段不得扩大任务 allowed_paths；写阶段必须声明或显式继承。

    写阶段（prepare/publish/smoke/implement/fix/design）缺 ``allowed_paths`` 且
    未声明 ``inherit_task_paths: true`` 时 fail-closed；显式空 ``allowed_paths``
    在 executor=worker/designer 时同样 fail-closed（会被全拒），maintainer/manager
    写阶段允许空写域；只读阶段（review/verify/final-review）不要求路径，也不得
    声明写路径。
    """
    pipeline = _pipeline_of(data)
    if pipeline is None:
        return []
    task_allowed = [str(item) for item in data.get("allowed_paths") or [] if str(item)]
    errors: list[str] = []
    for stage in _pipeline_stages(pipeline):
        stage_id = stage.get("id")
        stage_kind = str(stage.get("kind") or "")
        paths = _stage_allowed_paths(stage)
        if _stage_readonly(stage):
            if paths:
                errors.append(f"阶段 {stage_id} 只读但声明 allowed_paths")
            continue
        inherit = stage.get("inherit_task_paths") is True
        if paths:
            # 显式/物化路径都必须不超出任务级 allowed_paths（inherit 也不豁免）。
            for path in paths:
                if task_allowed and _matches(path, task_allowed):
                    continue
                errors.append(
                    f"阶段 {stage_id} allowed_paths={path} 超出任务 allowed_paths"
                )
                break
            continue
        if inherit:
            if (
                not task_allowed
                and _stage_executor(stage) in {"worker", "designer"}
            ):
                errors.append(
                    f"阶段 {stage_id}（{stage_kind}，写阶段）声明 "
                    "inherit_task_paths=true 但任务 allowed_paths 为空；"
                    "worker 会被全拒。请补充任务级 allowed_paths（或在阶段显式声明）"
                )
            continue
        if "allowed_paths" in stage:
            # 显式空列表 = 该阶段不写交付库：maintainer/manager 写阶段允许空写域；
            # worker/designer 写阶段会被 guard 全拒，按 0139 fail-closed。
            if _stage_executor(stage) in {"worker", "designer"}:
                errors.append(
                    f"阶段 {stage_id}（{stage_kind}，写阶段）显式声明空 "
                    "allowed_paths；executor="
                    f"{_stage_executor(stage)} 会被全拒（0139 fail-closed）。"
                    "请声明实际写路径，或加 inherit_task_paths: true 继承"
                    "任务级路径（仅 maintainer/manager 写阶段允许空写域）"
                )
            continue
        errors.append(
            f"阶段 {stage_id}（{stage_kind}，写阶段）缺少 allowed_paths 且未声明 "
            "inherit_task_paths: true（0139 fail-closed）；修复：在阶段声明 "
            "allowed_paths，或加 inherit_task_paths: true 继承任务级路径"
        )
    return errors


def _pipeline_errors(data: dict[str, Any]) -> list[str]:
    errors = _pipeline_sequence_errors(data)
    if errors:
        return errors
    return _pipeline_scope_errors(data)


def _build_pipeline(
    template: str,
    *,
    task_allowed: list[str],
    kind: str,
) -> dict[str, Any] | None:
    """按内置模板生成阶段结构（single/None 返回 None；gate 为执行门）。"""
    name = str(template or "single").strip() or "single"
    if name == "single":
        return None
    definitions = PIPELINE_TEMPLATES.get(name)
    if definitions is None:
        raise TaskError(
            f"未知 pipeline 模板 {name!r}；可选: "
            + ", ".join(PIPELINE_TEMPLATE_NAMES)
        )
    if not definitions:
        return None
    stages: list[dict[str, Any]] = []
    for index, spec in enumerate(definitions):
        stage_kind = str(spec["kind"])
        executor = str(
            spec.get("executor_role")
            or PIPELINE_STAGE_EXECUTORS.get(stage_kind)
            or "worker"
        )
        readonly = stage_kind in PIPELINE_READONLY_KINDS
        allowed = [] if readonly else list(task_allowed)
        if stage_kind == "design" and "executor_role" not in spec:
            executor = "designer"
        gate_def = spec.get("gate") if isinstance(spec.get("gate"), dict) else {}
        stage: dict[str, Any] = {
            "id": str(spec["id"]),
            "kind": stage_kind,
            "owner_role": executor,
            "executor_role": executor,
            "status": "ready" if index == 0 else "planned",
            "allowed_paths": allowed,
            # 0139：写阶段默认继承任务级 allowed_paths；只读阶段不写。
            "inherit_task_paths": not readonly,
            "review_scope": (
                list(task_allowed)
                if stage_kind in {"review", "verify"} and spec.get("review_scope") == "task"
                else []
            ),
            "gate": {
                "criteria": [str(item) for item in gate_def.get("criteria") or []],
                "evidence": [str(item) for item in gate_def.get("evidence") or []],
            },
            "lease": None,
            "evidence": [],
            "verdict": None,
            "round": 0,
        }
        stages.append(stage)
    return {
        "template": name,
        "current_stage": stages[0]["id"],
        "stages": stages,
        "rounds": [],
    }


def _stage_actor_allowed(task_id: str, data: dict[str, Any], stage: dict[str, Any]) -> None:
    """阶段执行者角色校验：review/verify 归 worker，设计评审 manager，
    publish 归 maintainer；任何角色不得冒充其他执行者。"""
    role = _actor_role()
    executor = _stage_executor(stage)
    if role == "maintainer":
        return
    if role == "manager":
        if executor != "manager":
            raise TaskError(
                f"任务 {task_id} 阶段 {stage.get('id')} 的执行者是 {executor}；"
                "manager 只能执行阶段 executor_role=manager 的评审/验证/决策",
                3,
            )
        return
    if executor == "manager":
        raise TaskError(
            f"任务 {task_id} 阶段 {stage.get('id')} 由 manager 执行；"
            f"{role} 不得冒充 manager 评审/验收",
            3,
        )
    if executor == "designer" and role != "designer":
        raise TaskError(
            f"阶段 {stage.get('id')} 执行者是 designer；{role} 不得冒充 designer",
            3,
        )
    if role == "designer" and executor != "designer":
        raise TaskError(
            f"阶段 {stage.get('id')} 执行者是 {executor}；designer 只能执行 design 阶段",
            3,
        )
    if executor == "maintainer":
        raise TaskError(
            f"任务 {task_id} 阶段 {stage.get('id')} 由 maintainer 执行"
            "（publish/发布职责）；"
            f"{role} 不得冒充 maintainer，发布阶段必须在 maintainer 会话执行",
            3,
        )
    if role != executor:
        raise TaskError(
            f"任务 {task_id} 阶段 {stage.get('id')} 执行者是 {executor}；"
            f"{role} 不得冒充 {executor} 执行阶段",
            3,
        )


def _stage_identity(task: dict[str, Any], stage: dict[str, Any]) -> dict[str, Any]:
    return {
        "reviewer_role": _stage_executor(stage),
        "owner": str(os.environ.get("MF_WORKER_ID") or "").strip() or None,
        "session_id": roles.current_session_id(),
        "implemented_by": task.get("implemented_by"),
        "implemented_session_id": task.get("implemented_session_id"),
        "checked_at": _now(),
    }


def _stage_independence_errors(
    task: dict[str, Any],
    stage: dict[str, Any],
    *,
    owner: str | None = None,
) -> list[str]:
    """INV-2：review/verify 阶段必须非实现者、不同会话；身份缺失 fail-closed。

    R3-P4-T056（T051 R4）：design-review 模板允许 manager 做设计评审，但
    manager 不得与前置设计/实现阶段同一会话或同一 owner（禁止自审）；
    即 manager 评审也必须与设计/实现者会话分离。
    """
    if not _stage_readonly(stage):
        return []
    if _stage_executor(stage) == "manager":
        # 设计文档/规格评审由 manager 执行（ROLE-R13），不套用 worker 实现者
        # 规则；但必须与前置实现/设计阶段不同会话（禁止 manager 自审）。
        pipeline = (
            task.get("pipeline") if isinstance(task.get("pipeline"), dict) else None
        )
        if pipeline is None:
            return []
        errors: list[str] = []
        session_id = roles.current_session_id()
        identity_owner = str(owner or os.environ.get("MF_WORKER_ID") or "").strip()
        for item in _stage_before(pipeline, stage):
            if str(item.get("kind") or "") not in PIPELINE_IMPLEMENT_KINDS:
                continue
            previous_session, previous_owner = _stage_identity_session(item)
            if session_id and previous_session and session_id == previous_session:
                errors.append(
                    f"manager 评审阶段 {stage.get('id')} 与前置阶段 "
                    f"{item.get('id')}（{item.get('kind')}）是同一会话；"
                    "设计评审禁止自审（/clear 不改变 session_id），"
                    "请在独立 manager 会话评审"
                )
            if identity_owner and previous_owner and identity_owner == previous_owner:
                errors.append(
                    f"manager 评审阶段 {stage.get('id')} 与前置阶段 "
                    f"{item.get('id')}（{item.get('kind')}）的 owner 相同"
                    f"（{identity_owner}）；设计评审禁止自审"
                )
        return errors
    errors: list[str] = []
    identity_owner = str(owner or os.environ.get("MF_WORKER_ID") or "").strip()
    session_id = roles.current_session_id()
    implemented_by = str(task.get("implemented_by") or "").strip()
    implemented_session = str(task.get("implemented_session_id") or "").strip()
    if not implemented_by and not implemented_session:
        errors.append(
            "被评审任务缺少实现者身份（implemented_session_id/implemented_by 缺失）；"
            "评审阶段 start 拒绝（fail-closed）：先由实现阶段提交并记录实现者"
        )
    if implemented_by and identity_owner and identity_owner == implemented_by:
        errors.append(f"评审者 {identity_owner} 是实现者，不能自评审")
    if implemented_session:
        if not session_id:
            errors.append(
                "被评审任务记录了实现会话，但评审阶段缺少 session_id（fail-closed）："
                "请在独立会话运行，或由宿主提供 CLAUDE_CODE_SESSION_ID 或 CODEX_THREAD_ID"
            )
        elif session_id == implemented_session:
            errors.append(
                "评审者与实现者是同一会话（/clear 不改变 session_id），不算独立"
            )
    return errors


def _stage_identity_session(
    stage: dict[str, Any],
) -> tuple[str, str]:
    """阶段身份 (session_id, owner)：review/verify 认 independence，
    其他阶段认阶段 lease；缺失返回空串由调用方 fail-closed。"""
    if _stage_readonly(stage):
        identity = stage.get("independence")
        identity = identity if isinstance(identity, dict) else {}
        owner = identity.get("reviewer_owner") or identity.get("owner") or ""
        return str(identity.get("session_id") or "").strip(), str(owner).strip()
    lease = stage.get("lease")
    lease = lease if isinstance(lease, dict) else {}
    owner = lease.get("actor_id") or lease.get("owner") or ""
    return str(lease.get("session_id") or "").strip(), str(owner).strip()


def _stage_identity_errors(
    task_id: str,
    stage: dict[str, Any],
    *,
    actor: str | None,
    session_id: str | None,
    action: str,
) -> list[str]:
    """M2：阶段命令与阶段身份绑定；session/owner 缺失或不一致 fail-closed。

    review/verify 阶段只认 start 时记录的 independence（评审会话/owner）；
    实现等其他阶段只认阶段 lease（start 会话）。/clear 不改 session_id，
    实现者或其他 worker 会话无法代提交/代撤回/接管评审阶段。
    """
    expected_session, expected_owner = _stage_identity_session(stage)
    stage_id = stage.get("id")
    errors: list[str] = []
    if not expected_session:
        errors.append(
            f"阶段 {stage_id} 缺少阶段身份 session（fail-closed）："
            "必须由阶段执行者在 start 的会话内操作；lease 过期请 mf task release "
            "后重新 start"
        )
    actual_session = str(session_id or "").strip()
    if not actual_session:
        errors.append(f"阶段 {stage_id} {action} 缺少当前 session_id（fail-closed）")
    elif expected_session and actual_session != expected_session:
        errors.append(
            f"阶段 {stage_id} 由会话 {expected_session} 启动；"
            f"当前会话 {actual_session} 不得{action}"
        )
    actual_owner = str(actor or "").strip()
    if expected_owner and actual_owner and actual_owner != expected_owner:
        errors.append(
            f"阶段 {stage_id} 由 {expected_owner} 启动；{actual_owner} 不得{action}"
        )
    return errors


class TaskError(Exception):
    """任务操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _lease_expired(data: dict[str, Any]) -> bool:
    lease = data.get("lease") or {}
    raw = lease.get("expires_at")
    if not raw:
        return True
    try:
        return datetime.fromisoformat(str(raw)) <= datetime.now(UTC)
    except ValueError:
        return True


def _packet_budget(contract: Path, effort: str) -> dict[str, int]:
    """按任务 effort 选择任务包预算；CONTEXT-POLICY 可覆盖档位。"""
    key = str(effort or "M").upper()
    tiers = dict(PACKET_BUDGET_TIERS)
    policy_path = contract / "policies" / "CONTEXT-POLICY.yaml"
    if policy_path.is_file():
        try:
            policy_data = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            policy_data = {}
        if isinstance(policy_data, dict):
            for name, value in (policy_data.get("packet_budget_tiers") or {}).items():
                if isinstance(value, dict):
                    tiers[str(name).upper()] = {
                        "files": int(value.get("files", 10)),
                        "bytes": int(value.get("bytes", 65536)),
                    }
    return tiers.get(key, tiers["M"])


def _new_lease(owner: str = "worker", task_id: str | None = None, wave: str = "W1") -> dict[str, Any]:
    return {
        "owner": owner,
        "actor_id": os.environ.get("MF_WORKER_ID") or owner,
        # R3-P4-T012：lease 记录启动会话，guard/context 只认当前会话的
        # in_progress 任务，避免用其他任务/其他会话的 review_scope 扩大读取。
        "session_id": roles.current_session_id(),
        "host": roles.current_host(),
        "task": task_id,
        "wave": wave,
        "started_at": _now(),
        "expires_at": (datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)).isoformat(),
    }


def _git_observation(path: Path | None) -> dict[str, Any]:
    """只读观察 worktree 分支/HEAD；task start/rework 记录 branch/base_commit。"""
    if path is None or not (path / ".git").exists():
        return {
            "is_repo": False,
            "branch": None,
            "commit": None,
            "detached": False,
        }
    branch_result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    raw = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    detached = raw == "HEAD"
    commit_result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    commit = commit_result.stdout.strip() if commit_result.returncode == 0 else None
    return {
        "is_repo": True,
        "branch": None if detached else raw,
        "commit": commit,
        "detached": detached,
    }


def _task_project_path(contract: Path, data: dict[str, Any]) -> Path:
    """任务观察目录：project_dir（含 workspace 引用/legacy 回退）> delivery > contract。"""
    resolved = resolve_task_path_field(contract, data, "project_dir")
    if resolved is not None:
        return resolved
    return contract


def _record_task_branch(data: dict[str, Any], contract: Path) -> list[str]:
    """start/rework 观察并写入 branch/base_commit/branch_history；不一致 warning+ledger。"""
    target = _task_project_path(contract, data)
    observed = _git_observation(target)
    previous = str(data.get("branch") or "") or None
    data["branch"] = observed["branch"]
    data["base_commit"] = observed["commit"]
    history = list(data.get("branch_history") or [])
    history.append(
        {"branch": observed["branch"], "commit": observed["commit"], "at": _now()}
    )
    data["branch_history"] = history[-50:]
    warnings: list[str] = []
    if observed["is_repo"]:
        if observed["detached"]:
            warnings.append("detached HEAD：branch=null（需切回 main/维护分支）")
    else:
        warnings.append(f"无法观察 git 分支（{target} 不是 git 仓库）；branch=null")
    if previous and observed["branch"] and previous != observed["branch"]:
        warning = f"任务记录 branch={previous} 与当前观察 {observed['branch']} 不一致"
        warnings.append(warning)
        ledger_append(
            contract,
            {
                "event": "task.branch.mismatch",
                "task": data.get("id"),
                "recorded": previous,
                "observed": observed["branch"],
                "source": "start",
            },
        )
    if warnings:
        data["branch_warnings"] = warnings
        ledger_append(
            contract,
            {
                "event": "task.branch.warning",
                "task": data.get("id"),
                "branch": observed["branch"],
                "warnings": warnings,
            },
        )
    return warnings


def _task_roadmap_version(contract: Path, data: dict[str, Any]) -> str:
    """当前任务的 roadmap version_target（只读 ROADMAP.yaml；缺失返回 -）。"""
    roadmap = str(data.get("roadmap") or "")
    try:
        raw = (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
        roadmap_data = yaml.safe_load(raw) or {}
    except (OSError, yaml.YAMLError):
        return "-"
    for item in roadmap_data.get("roadmaps") or []:
        if isinstance(item, dict) and str(item.get("id")) == roadmap:
            return str(item.get("version_target") or item.get("version_range") or "-")
    return "-"


def _branch_display(contract: Path, data: dict[str, Any]) -> dict[str, Any]:
    """show/prompt/packet 显示记录与当前观察；不一致 warning+ledger（不静默）。"""
    target = _task_project_path(contract, data)
    observed = _git_observation(target)
    recorded = str(data.get("branch") or "") or None
    warning: str | None = None
    if observed["is_repo"]:
        if observed["detached"]:
            warning = "当前 worktree 为 detached HEAD（无当前分支）"
        elif recorded and observed["branch"] and recorded != observed["branch"]:
            warning = (
                f"任务记录 branch={recorded} 与当前观察 {observed['branch']} 不一致"
            )
        elif recorded is None and observed["branch"]:
            warning = f"任务未记录 branch（legacy/start 前），当前观察 {observed['branch']}"
    if warning:
        ledger_append(
            contract,
            {
                "event": "task.branch.mismatch",
                "task": data.get("id"),
                "recorded": recorded,
                "observed": observed["branch"],
                "detached": observed["detached"],
                "source": "display",
            },
        )
        data["branch_warning"] = warning
    return {
        "recorded": recorded,
        "observed": observed["branch"],
        "detached": observed["detached"],
        "warning": warning,
    }


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise TaskError(f"缺少文件: {path}")
    try:
        data = read_yaml(path)
    except yaml.YAMLError as exc:
        raise TaskError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise TaskError(f"{path} 顶层必须是映射")
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    data["updated_at"] = _now()
    # 0146：load_task 视图返回本机解析后的绝对路径；落盘时保留任务卡原存储形态
    # （workspace 引用/legacy 绝对路径），避免 start/submit 静默改写路径字段。
    stored = _load(path) if path.is_file() else {}
    for field in ("project_dir", "allowed_paths_base"):
        raw = stored.get(field)
        if raw:
            data[field] = raw
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _bundle(contract: Path, task_id: str) -> Path:
    match = TASK_ID_RE.fullmatch(task_id)
    if not match:
        raise TaskError(f"任务 ID 非法: {task_id}；应为 R1-P3-T001")
    roadmap, phase, num = match.groups()
    return contract / "roadmap" / roadmap / "phases" / phase / "tasks" / f"T{num}"


def _task_path(contract: Path, task_id: str) -> Path:
    return _bundle(contract, task_id) / "TASK.yaml"


def _next_num(tasks_dir: Path) -> int:
    numbers = [
        int(match.group(1))
        for path in tasks_dir.glob("T[0-9][0-9][0-9]")
        if (match := re.fullmatch(r"T(\d{3})", path.name))
    ]
    return max(numbers, default=0) + 1


def _task_scope(data: dict[str, Any]) -> dict[str, Any]:
    scope = data.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    return {
        "mode": str(scope.get("mode") or "single_subproject"),
        "projects": [str(item) for item in scope.get("projects") or []],
        "operations": [str(item) for item in scope.get("operations") or []],
        "justification": scope.get("justification"),
    }


def _security_applies(data: dict[str, Any]) -> bool:
    security = data.get("security")
    return isinstance(security, dict) and bool(security.get("applies"))


# TASK-CARD:53：命中 guard/权限/白名单/路径策略/hook/发布门禁的任务即使
# 未声明 security.applies 也属于安全类任务（R3，防止自报制绕过）。
SECURITY_REQUIRED_KEYWORDS = (
    "guard",
    "权限",
    "白名单",
    "路径策略",
    "path policy",
    "hook",
    "发布门禁",
    "release gate",
    "permission",
    "whitelist",
    "security",
    "安全",
)


def release_task_errors(data: dict[str, Any]) -> list[str]:
    """A8：release task 发布步骤表、next_owner 与证据完整性。"""
    version = str(data.get("release_version") or "").strip()
    if not version:
        return []
    steps = data.get("release_steps")
    if not isinstance(steps, list) or not steps:
        return [
            f"release task {version} 必须填写 release_steps 发布步骤表"
            "（step、executor、next_owner、evidence、gate）"
        ]
    errors: list[str] = []
    for index, item in enumerate(steps, 1):
        if not isinstance(item, dict):
            errors.append(f"release_steps[{index}] 必须是映射")
            continue
        for field in RELEASE_STEP_FIELDS:
            if not str(item.get(field) or "").strip():
                errors.append(f"release_steps[{index}] 缺少 {field}")
    evidence = data.get("evidence") or []
    if isinstance(evidence, str):
        evidence = [evidence]
    if not [item for item in evidence if str(item).strip()]:
        errors.append("release task 缺少 evidence 发布证据清单")
    return errors


def release_task_warnings(data: dict[str, Any]) -> list[str]:
    """0141 A3/receipt：release task 证据规范提醒（工具化延后，不阻断）。

    1.3.6 要求候选发布 commit 一次全量验证并产出 receipt
    （``verification/RECEIPT-<version>-<commit>.yaml``）；此处只做 warning，
    避免在工具化前新增硬门。
    """
    version = str(data.get("release_version") or "").strip()
    if not version:
        return []
    evidence = data.get("evidence") or []
    if isinstance(evidence, str):
        evidence = [evidence]
    tokens = " ".join(str(item) for item in evidence).lower()
    if "receipt" in tokens:
        return []
    return [
        f"release task {version} evidence 未引用 receipt；1.3.6 证据规范要求"
        "候选发布 commit 一次全量验证并记录 "
        "verification/RECEIPT-<version>-<commit>.yaml（当前 warning，工具化延后）"
    ]


def _security_required(data: dict[str, Any]) -> bool:
    """任务是否命中安全类范围（含显式 security.applies: true）。"""
    if _security_applies(data):
        return True
    if str(data.get("kind") or "") == "review":
        return False
    parts = [str(data.get("title") or ""), str(data.get("module") or "")]
    parts.extend(str(item) for item in data.get("allowed_paths") or [])
    text = " ".join(parts).lower()
    return any(keyword.lower() in text for keyword in SECURITY_REQUIRED_KEYWORDS)


def task_scope_errors(contract: str | Path, data: dict[str, Any]) -> list[str]:
    """校验任务子项目作用域（T033 A2）；兼容旧任务默认 single_subproject。"""
    scope = _task_scope(data)
    mode = scope["mode"]
    errors: list[str] = []
    if mode not in SCOPE_MODES:
        return [f"scope.mode 非法: {mode}"]
    registered = registered_subprojects(contract)
    known = {
        item["id"] for item in registered
    } | {
        str(item.get("delivery") or item["id"]) for item in registered
    }
    delivery = str(data.get("delivery") or "").strip()
    if mode == "single_subproject":
        if not delivery:
            # 兼容未注册子项目的单项目/历史工作区、design/review 合同层任务；
            # 注册了子项目的实现类任务必须绑定。
            if registered and data.get("kind") not in {"design", "review", "decision"}:
                errors.append("single_subproject 任务必须绑定 delivery")
        elif known and delivery not in known:
            errors.append(
                f"delivery={delivery} 未注册；已注册子项目: {', '.join(sorted(known))}"
            )
    elif mode == "cross_subproject":
        if not scope["projects"]:
            errors.append("cross_subproject 任务必须声明 scope.projects")
        unknown = [item for item in scope["projects"] if known and item not in known]
        if unknown:
            errors.append(f"scope.projects 含未注册子项目: {', '.join(unknown)}")
        if not scope["operations"]:
            errors.append("cross_subproject 任务必须声明 scope.operations")
        invalid = [item for item in scope["operations"] if item not in SCOPE_OPERATIONS]
        if invalid:
            errors.append(f"scope.operations 非法: {', '.join(invalid)}")
        if not str(scope["justification"] or "").strip():
            errors.append("cross_subproject 任务必须写 scope.justification")
    elif mode == "workspace":
        if not str(scope["justification"] or "").strip():
            errors.append("workspace 任务必须写 scope.justification")
    for field in ("project_dir", "allowed_paths_base"):
        raw = data.get(field)
        if not raw:
            continue
        # 0146：workspace 引用/相对路径按本地注册解析；legacy 绝对路径在本机
        # 不存在时按 delivery 注册回退，保证跨 PC 的 ready 任务可 start。
        resolved = resolve_task_path_field(contract, data, field)
        if resolved is None or not resolved.is_dir():
            errors.append(f"{field} 不是有效目录: {raw}")
    return errors


def task_path_errors(contract: str | Path, data: dict[str, Any]) -> list[str]:
    """0146：start/rework 前校验路径字段可在本机解析（fail-closed）。

    doctor 对外来 legacy 路径只给 warning + remap 指引（不 FAIL）；执行入口
    （start/rework/validate）必须解析到本机目录才能继续，避免在错误基座执行。
    """
    errors: list[str] = []
    for field in ("project_dir", "allowed_paths_base"):
        raw = str(data.get(field) or "").strip()
        if not raw:
            continue
        resolved = resolve_task_path_field(contract, data, field)
        if resolved is None or not resolved.is_dir():
            errors.append(
                f"{field} 无法在本机解析为目录: {raw}"
                "（先用 mf task rebase-paths --dry-run 检查 remap）"
            )
    return errors


def _record_path_fallback(
    contract: Path, data: dict[str, Any], path: Path | None = None
) -> None:
    """start/rework 记录 legacy 绝对路径按本机注册回退（不静默改写任务卡）。

    读取落盘原文（path）而非 load_task 解析视图，确保 legacy/canonical 一致时
    不产生误报；无法解析时由调用方 fail-closed。
    """
    task_id = str(data.get("id") or "")
    source = _load(path) if path is not None and path.is_file() else data
    events: list[dict[str, Any]] = []
    for field in ("project_dir", "allowed_paths_base"):
        raw = str(source.get(field) or "").strip()
        if not raw or raw.startswith("workspace:"):
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            continue
        resolved = resolve_task_path_field(contract, source, field)
        if resolved is None:
            continue
        try:
            same = candidate.resolve() == resolved.resolve()
        except OSError:
            same = False
        if same:
            continue
        events.append({"field": field, "recorded": raw, "local": str(resolved)})
    if events:
        ledger_append(
            contract,
            {
                "event": "task.paths.legacy_fallback",
                "task": task_id,
                "paths": events,
                "reason": "legacy 绝对路径按本机 delivery 注册解析（不静默改写任务卡）",
            },
        )


def task_security_warnings(data: dict[str, Any]) -> list[str]:
    """安全类任务的非阻断项：负向矩阵攻击面覆盖不足/含正向期望。

    历史任务与新框架任务（如 WP-F2F3 流程安全）可能不覆盖全部 shell 攻击面；
    按 TASK-CARD“缺项时 validate/doctor 警告或拒绝”，作为 warning 输出。
    """
    if not _security_applies(data):
        return []
    security = data.get("security") or {}
    matrix = security.get("negative_matrix")
    if not isinstance(matrix, list) or not matrix:
        return []
    warnings: list[str] = []
    text = " ".join(
        " ".join(
            str(item.get(key) or "")
            for key in ("id", "category", "command", "expected", "evidence")
        )
        if isinstance(item, dict)
        else str(item)
        for item in matrix
    ).lower()
    missing = [
        label
        for label, keywords in SECURITY_MATRIX_GROUPS
        if not any(keyword.lower() in text for keyword in keywords)
    ]
    if missing:
        warnings.append("security.negative_matrix 覆盖不足: " + "、".join(missing))
    for item in matrix:
        if not isinstance(item, dict):
            continue
        expected = str(item.get("expected") or "").strip().lower()
        if expected in {"allow", "permit", "放行"}:
            warnings.append(
                f"security.negative_matrix.{item.get('id') or '?'} 期望为 allow（负向矩阵应为拒绝）"
            )
    if security.get("schema") != 2 or security.get("compat") != "v2":
        warnings.append(
            "安全卡 v2 迁移提示：建议 security.schema: 2 与 compat: v2"
            "（活跃任务 fail-closed 字段已校验；历史任务仅 warning，见 MIGRATION-R1）"
        )
    return warnings


def task_security_errors(data: dict[str, Any]) -> list[str]:
    """校验安全类任务卡字段（TASK-CARD/MFP-0033/T033 A3/R3）。

    命中 guard/权限/白名单/路径策略/hook/发布门禁的任务即使未声明
    `security.applies: true` 也必须补齐安全字段；历史 accepted 任务由
    doctor 转为 warning。返回缺失/不满足项的人读说明。
    """
    if not _security_applies(data):
        if str(data.get("kind") or "") == "design":
            # M3/MIGRATION-R1：design 任务用可验证引用或豁免，不强制安全卡 v2。
            return []
        if _security_required(data):
            return [
                "任务命中安全类范围（guard/权限/白名单/路径策略/hook/发布门禁），"
                "必须声明 security.applies: true 并填写威胁模型/负面不变量/负向矩阵"
                "（可用 mf task create --security <file|yaml>）"
            ]
        return []
    security = data.get("security") or {}
    errors: list[str] = []
    threat = security.get("threat_model")
    if not isinstance(threat, dict):
        errors.append("security.threat_model 缺失")
        threat = {}
    for key, label in (
        ("assets", "资产"),
        ("attackers", "攻击者"),
        ("entry_points", "入口"),
        ("trust_boundary", "信任边界"),
        ("attacker_capabilities", "攻击者能力"),
    ):
        value = threat.get(key)
        if not isinstance(value, list) or not [item for item in value if str(item).strip()]:
            errors.append(f"security.threat_model.{key}（{label}）为空")
    uncovered = security.get("uncovered")
    if not isinstance(uncovered, list) or not [
        item for item in uncovered if str(item).strip()
    ]:
        errors.append("security.uncovered 必须明确不可防范围")
    if not str(security.get("risk_acceptor") or "").strip():
        errors.append("security.risk_acceptor 缺失")
    invariants = security.get("invariants")
    if not isinstance(invariants, list) or not invariants:
        errors.append("security.invariants 至少一条负面不变量")
    else:
        texts = " ".join(
            str(item.get("text") if isinstance(item, dict) else item)
            for item in invariants
        )
        if not any(word in texts for word in SECURITY_NEGATIVE_WORDS):
            errors.append("security.invariants 缺少负面不变量（不得/拒绝/不能等）")
        for item in invariants:
            if isinstance(item, dict) and not str(item.get("id") or "").strip():
                errors.append("security.invariants 条目缺少 id")
    matrix = security.get("negative_matrix")
    if not isinstance(matrix, list) or not matrix:
        errors.append("security.negative_matrix 为空")
    else:
        for item in matrix:
            if not isinstance(item, dict):
                errors.append("security.negative_matrix 条目必须是映射")
                continue
            for key in ("id", "category", "command", "expected", "evidence"):
                if not str(item.get(key) or "").strip():
                    errors.append(f"security.negative_matrix 条目缺少 {key}")
    if security.get("fail_closed") is not True:
        errors.append("security.fail_closed 必须为 true（仅限可证明范围）")
    if not str(security.get("fail_closed_scope") or "").strip():
        errors.append("security.fail_closed_scope 缺失（写明可证明范围）")
    # 安全卡 v2（MFP-0046 / SPEC-005 R4）：活跃任务 fail-closed。
    schema = security.get("schema")
    compat = security.get("compat")
    if schema != 2 or compat != "v2":
        errors.append(
            "安全卡 v2 未完成：活跃安全任务必须 security.schema: 2 且 compat: v2"
            f"（当前 schema={schema!r}, compat={compat!r}）；"
            "历史 accepted/cancelled 由 validate 转为 warning，manager 按 MIGRATION-R1 补卡"
        )
    matrix = security.get("negative_matrix")
    matrix_evidence = (
        isinstance(matrix, list)
        and matrix
        and all(str(item.get("evidence") or "").strip() for item in matrix if isinstance(item, dict))
    )
    evidence = security.get("evidence")
    evidence_ok = isinstance(evidence, list) and any(
        str(item).strip() for item in evidence
    )
    if not evidence_ok and not matrix_evidence:
        errors.append(
            "security.evidence 为空（安全卡 v2 要求可执行证据：测试节点/命令/矩阵证据）"
        )
    return errors


def _bind_task_delivery(
    contract: str | Path,
    delivery: str | None,
    mode: str,
    cwd: Path,
    *,
    kind: str = "implement",
) -> tuple[str | None, Path | None]:
    """解析/自动绑定任务 delivery 与工作目录（T033 A2）。"""
    registered = registered_subprojects(contract)
    known = {
        item["id"] for item in registered
    } | {
        str(item.get("delivery") or item["id"]) for item in registered
    }
    if delivery:
        if known and delivery not in known:
            raise TaskError(
                f"未知子项目 delivery={delivery}；已注册: {', '.join(sorted(known))}"
            )
        return delivery, delivery_project_dir(contract, delivery)
    if kind in {"design", "review", "decision"}:
        # design 在设计区/合同层执行，review 继承目标，decision 记录 manager 决策；
        # 不强制子项目工作目录。
        return None, None
    if mode != "single_subproject":
        return None, None
    if not registered:
        # 兼容单项目/历史工作区：未注册子项目时保留旧行为。
        return None, None
    cwd_path = cwd.expanduser().resolve()
    matches = [
        item
        for item in registered
        if cwd_path == item["path"] or item["path"] in cwd_path.parents
    ]
    if matches:
        selected = max(matches, key=lambda item: len(Path(item["path"]).parts))
        return selected["id"], Path(selected["path"])
    raise TaskError(
        "未指定 --delivery，且当前目录不在已注册子项目内；"
        f"已注册子项目: {', '.join(sorted(known))}"
    )


def _task_data(
    task_id: str,
    title: str,
    kind: str,
    roadmap: str,
    phase: str,
    *,
    delivery: str | None,
    risk: str,
    effort: str,
    review_mode: str,
    reviews: str | None,
    review_scope: list[str],
    allowed_paths: list[str],
    acceptance: list[Any],
    inputs: dict[str, Any],
    status: str,
    next_owner: str,
    owner_role: str | None = None,
    executor_role: str | None = None,
    deliverables: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "title": title,
        "kind": kind,
        "status": status,
        "owner_role": owner_role or _default_owner_for(kind),
        "executor_role": executor_role or owner_role or _default_owner_for(kind),
        "next_owner": next_owner,
        "roadmap": roadmap,
        "phase": phase,
        "delivery": delivery,
        "scope": {
            "mode": "single_subproject",
            "projects": [],
            "operations": [],
            "justification": None,
        },
        "project_dir": None,
        "allowed_paths_base": None,
        # 0142：standalone verify 的 evidence 基座是任务 bundle，不是交付库。
        "evidence_base": "bundle" if kind == "verify" else "project",
        "security": {},
        "wave": "W1",
        "depends_on": [],
        "fixes": [],
        "lease": None,
        # SPEC-R2-VERSION §S4.1/§S8.3：branch 只在 start/rework 观察写入。
        "branch": None,
        "base_commit": None,
        "branch_history": [],
        "effort": effort,
        # SPEC-R1-VERSION V1/V2/V8：VU/工作量估计、切片与 verify 命令（legacy 可缺省）
        "estimate": {},
        "slice": None,
        "verify": None,
        "risk": {
            "level": risk,
            "score": None,
            "factors": {},
            "rationale": "",
        },
        "review": {
            "mode": review_mode,
            "scope": review_scope,
            "checklist": CHECKLIST,
        },
        "reviews": reviews,
        "reviewed_by_task": None,
        "review_verdict": None,
        # MFP-0020：任务卡最小机器字段（module/spec_ids/verification/evidence）
        "module": None,
        "spec_ids": [],
        "spec_package": None,
        "spec_lite": None,
        "verification": {},
        "evidence": [],
        "release_steps": [],
        "inputs": inputs,
        "allowed_paths": allowed_paths,
        # 流程写入路径独立于 allowed_paths/forbidden；bundle 内文件由 guard 白名单授权
        "process_paths": ["handoff.md", "dev-record.md", "evidence/"],
        # 只约束交付工作区路径；contract bundle 流程文件由 process_paths 白名单授权
        "forbidden": ["contracts/**", "deliveries/**"],
        "deliverables": list(deliverables or []),
        "acceptance": acceptance,
        "handoff": "required",
        "dev_record": "required" if kind != "review" else "optional",
        "created_at": _now(),
        "updated_at": _now(),
        "started_at": None,
        "submitted_at": None,
        "accepted_at": None,
        "rejection_reason": None,
    }


_READINESS_GATED_KINDS = ("implement", "fix")
_INPUT_PATH_SKIP_PREFIXES = ("http://", "https://")
_REQUIRED_FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _looks_like_input_path(value: Any) -> bool:
    """inputs 值是否像文件路径（ID/短名如 REQ-0001 不检查）。"""
    text = str(value).strip()
    if not text or len(text) > 512:
        return False
    if text.startswith(_INPUT_PATH_SKIP_PREFIXES):
        return False
    if any(char.isspace() for char in text):
        return False
    if "/" in text or "\\" in text:
        return True
    return bool(_REQUIRED_FILE_EXT_RE.search(text))


def _path_tokens(text: str) -> list[str]:
    """从 verify/acceptance.command 中提取相对文件路径 token。"""
    tokens: list[str] = []
    for raw in re.split(r"[\s;|&()]+", str(text or "")):
        token = raw.strip("\"'`,:=")
        if not token or token.startswith(("-", "$", "~", "!")):
            continue
        if "=" in token or token.startswith(_INPUT_PATH_SKIP_PREFIXES):
            continue
        token = token.split("::", 1)[0]
        normalized = token.replace("\\", "/")
        # 系统可执行/绝对路径不算任务卡必须覆盖的交付文件
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
            continue
        if "/" in normalized or _REQUIRED_FILE_EXT_RE.search(normalized):
            tokens.append(normalized)
    return tokens


def _task_required_paths(data: dict[str, Any]) -> list[str]:
    """verify/acceptance/deliverables 要求 allowed_paths 覆盖的文件。"""
    required: list[str] = []
    for item in data.get("deliverables") or []:
        raw = item.get("path") if isinstance(item, dict) else item
        text = str(raw or "").strip()
        if text:
            required.append(text)
    required.extend(_path_tokens(str(data.get("verify") or "")))
    for item in data.get("acceptance") or []:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "").strip()
        # 只把路径型 target 视为必需文件；人工说明文本（如“通过”）不参与覆盖校验
        if target and _looks_like_input_path(target):
            required.append(target)
        required.extend(_path_tokens(str(item.get("command") or "")))
    return list(dict.fromkeys(required))


def _is_evidence_scoped_pattern(value: Any) -> bool:
    """0142：路径是否属于任务 bundle evidence/（bundle 基座，不是交付库）。"""
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text == "evidence" or text.startswith("evidence/")


def _verify_evidence_base_errors(data: dict[str, Any]) -> list[str]:
    """0142：verify 任务的 evidence 路径按任务 bundle 解释，不得逃逸 bundle。

    standalone verify 的 allowed_paths/deliverables/acceptance 中出现 ``evidence/``
    时，基座是任务 bundle（写仍由 process paths 授权），不得用 ``..`` 指向交付库
    或其他目录；非 evidence 路径仍按 allowed_paths_base（交付库）解释。
    """
    if str(data.get("kind") or "") != "verify":
        return []
    acceptance_targets = [
        item.get("target")
        for item in data.get("acceptance") or []
        if isinstance(item, dict)
    ]
    errors: list[str] = []
    for label, values in (
        ("allowed_paths", data.get("allowed_paths") or []),
        ("deliverables", data.get("deliverables") or []),
        ("acceptance", acceptance_targets),
    ):
        for item in values:
            raw = item.get("path") if isinstance(item, dict) else item
            if not _is_evidence_scoped_pattern(raw):
                continue
            normalized = str(raw).replace("\\", "/").strip()
            if ".." in Path(normalized).parts:
                errors.append(
                    f"{label} 中 evidence 路径不得逃逸任务 bundle: {raw}"
                    "（verify evidence 基座是任务 bundle，不是交付库）"
                )
    return errors


def task_readiness_errors(contract: str | Path, data: dict[str, Any]) -> list[str]:
    """MFP-0123：fix/implement 任务 allowed_paths 非空且覆盖必需文件。

    返回人读 error 列表；空列表表示就绪。create（--from）/validate/start 共用，
    避免静默生成必然 BLOCKED 的任务卡。
    """
    kind = str(data.get("kind") or "")
    if kind not in _READINESS_GATED_KINDS:
        return []
    allowed = [
        str(item).strip()
        for item in data.get("allowed_paths") or []
        if str(item).strip()
    ]
    if not allowed:
        return [
            f"{kind} 任务必须提供非空 allowed_paths（--from 输入需保留 allowed_paths；"
            "手工卡请补全可写路径），否则 worker 无法实施"
        ]
    process_paths = [str(item) for item in data.get("process_paths") or []]
    # 0146：allowed_paths_base 可能是 workspace 引用/相对路径；先按本机注册解析。
    base = resolve_task_path_field(contract, data, "allowed_paths_base")
    missing: list[str] = []
    for required in _task_required_paths(data):
        normalized = required.replace("\\", "/")
        if _matches(normalized, allowed, base=base):
            continue
        if _matches(normalized, process_paths):
            continue
        missing.append(required)
    if missing:
        return [
            "allowed_paths 未覆盖 verify/acceptance 所需文件: "
            + ", ".join(missing)
            + "；请补充 allowed_paths（或修正 acceptance/verify 中的文件引用）"
        ]
    return []


def task_inputs_warnings(contract: str | Path, data: dict[str, Any]) -> list[str]:
    """MFP-0123 A3：inputs 声明但文件不可读时给出可修复的 warning。"""
    contract_path = Path(contract).expanduser()
    # 0146：inputs 的交付库相对基座同样按本机注册解析 workspace 引用。
    project_base = resolve_task_path_field(contract, data, "allowed_paths_base")
    refs: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for nested in value.values():
                collect(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                collect(nested)
        elif isinstance(value, str) and _looks_like_input_path(value):
            refs.append(value.strip())

    collect(data.get("inputs") or {})
    warnings: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        candidate = Path(ref).expanduser()
        resolved: Path | None = None
        if candidate.is_absolute():
            if candidate.exists() and os.access(candidate, os.R_OK):
                resolved = candidate
        else:
            for base in (contract_path, project_base):
                if base is None:
                    continue
                item = Path(base) / candidate
                if item.exists() and os.access(item, os.R_OK):
                    resolved = item
                    break
        if resolved is not None:
            continue
        tried = (
            str(candidate)
            if candidate.is_absolute()
            else " 或 ".join(
                str(Path(base) / candidate)
                for base in (contract_path, project_base)
                if base is not None
            )
        )
        warnings.append(
            f"inputs 声明但不可读: {ref}（期望路径: {tried}）；"
            "请创建该文件或修正 inputs 路径"
        )
    return warnings


def create_task(
    project: str | Path,
    title: str,
    *,
    kind: str = "implement",
    delivery: str | None = None,
    risk: str = "medium",
    effort: str = "M",
    review_mode: str | None = None,
    reviews: str | None = None,
    review_scope: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    deliverables: list[Any] | None = None,
    acceptance: list[Any] | None = None,
    inputs: dict[str, Any] | None = None,
    wave: str = "W1",
    depends_on: list[str] | None = None,
    fixes: list[str] | None = None,
    module: str | None = None,
    spec_ids: list[str] | None = None,
    spec_package: str | None = None,
    spec_lite: dict[str, Any] | None = None,
    verification: dict[str, Any] | None = None,
    evidence: list[str] | None = None,
    owner_role: str | None = None,
    executor_role: str | None = None,
    owner_confirmed_by: str | None = None,
    scope_mode: str | None = None,
    scope_projects: list[str] | None = None,
    scope_operations: list[str] | None = None,
    scope_justification: str | None = None,
    security: dict[str, Any] | None = None,
    actor_role: str | None = None,
    cwd: str | Path | None = None,
    with_review: bool = True,
    from_data: dict[str, Any] | None = None,
    estimate: dict[str, Any] | None = None,
    slice: str | None = None,
    verify: str | None = None,
    release_version: str | None = None,
    release_steps: list[dict[str, Any]] | None = None,
    pipeline: str | None = None,
    legacy_separate_review: bool = False,
) -> dict[str, Any]:
    """创建任务卡；默认 single 且不机械自动建 review（R3-P4-T056）。

    review 任务只在显式 `--review-mode independent|user` 或一版兼容开关
    `--legacy-separate-review` 下创建（旧行为）；pipeline 链由阶段承载评审。
    """
    contract = resolve_contract(project)
    state = load_current_state(contract)
    roadmap = str(state.get("roadmap") or "R1")
    phase = str(state.get("phase") or "P1")
    structured = widp.structured_roadmap(contract, roadmap)
    if structured and bool(state.get("phase_empty")):
        raise TaskError(
            f"当前阶段 {phase} 为空阶段（--empty），不得创建任务；"
            f"如增量已获批准，先运行 mf phase enter {phase} --reason <原因> 转非空；"
            "否则用 mf phase exit --empty 退出当前阶段"
        )
    if structured and phase == "P3":
        gate = state.get("last_phase_gate") or {}
        if gate.get("phase") == "P2" and gate.get("empty"):
            raise TaskError("P2 为空阶段，P3 必须为空，不得创建任务（WIDP）")

    data = dict(from_data or {})
    forged_branch = [
        key for key in ("branch", "base_commit", "branch_history") if key in data
    ]
    if forged_branch:
        raise TaskError(
            "branch/base_commit/branch_history 只能由 task start/rework 从 git 观察写入，"
            "禁止任务创建时传入: " + ", ".join(forged_branch)
        )
    title = str(data.get("title") or title)
    kind = str(data.get("kind") or kind)
    risk = str(data.get("risk", {}).get("level") if isinstance(data.get("risk"), dict) else data.get("risk") or risk)
    if kind not in KINDS:
        raise TaskError(f"kind 只能是 {'|'.join(KINDS)}")
    if risk not in RISKS:
        raise TaskError(f"risk 只能是 {'|'.join(RISKS)}")

    default_mode = "manager" if kind == "decision" else DEFAULT_REVIEW[risk]
    explicit_review_mode = review_mode is not None or (
        isinstance(data.get("review"), dict)
        and bool((data.get("review") or {}).get("mode"))
    )
    mode = review_mode or (data.get("review") or {}).get("mode") or default_mode
    if mode not in {"manager", "independent", "user"}:
        raise TaskError("review.mode 只能是 manager|independent|user")
    if kind != "review" and risk in {"high", "critical"}:
        if not with_review:
            raise TaskError(f"{risk} 风险任务必须保留独立评审，不能 --no-review")
        if mode == "manager":
            raise TaskError(f"{risk} 风险任务不能降级为 manager 自审；使用 independent 或 user")
    scope = review_scope or (data.get("review") or {}).get("scope") or []
    acceptance = acceptance if acceptance is not None else data.get("acceptance") or []
    inputs = inputs if inputs is not None else data.get("inputs") or {}
    allowed = allowed_paths if allowed_paths is not None else data.get("allowed_paths") or []
    deliverables_value = (
        deliverables if deliverables is not None else data.get("deliverables") or []
    )
    if not isinstance(deliverables_value, list):
        raise TaskError("deliverables 必须是列表（path/note 或字符串）")
    effort = str(data.get("effort") or effort)
    wave = str(data.get("wave") or wave or "W1")
    depends_on = [str(item) for item in (data.get("depends_on") or depends_on or [])]
    fixes = [str(item) for item in (data.get("fixes") or fixes or [])]
    module = str(data.get("module") or module or "") or None
    spec_ids = [str(item) for item in (data.get("spec_ids") or spec_ids or [])]
    spec_package_value = (
        str(data.get("spec_package") or spec_package or "").strip() or None
    )
    if spec_package_value is not None and not widp.SP_ID_RE.fullmatch(
        spec_package_value
    ):
        raise TaskError(
            f"spec_package 必须形如 SP-01（WIDP SP id）: {spec_package_value}"
        )
    spec_lite_value = spec_lite if spec_lite is not None else data.get("spec_lite")
    if spec_lite_value is not None and not isinstance(spec_lite_value, dict):
        raise TaskError(
            "spec_lite 必须是映射（scope、interfaces、acceptance、dependencies）"
        )
    if verification is None and isinstance(data.get("verification"), dict):
        verification = data["verification"]
    verification = verification or {}
    evidence = [str(item) for item in (data.get("evidence") or evidence or [])]
    estimate_data = estimate if estimate is not None else data.get("estimate") or {}
    if not isinstance(estimate_data, dict):
        raise TaskError("estimate 必须是映射: {vu, effort_hours, confidence}")
    if estimate_data:
        try:
            if int(estimate_data.get("vu") or 0) <= 0:
                raise TaskError("estimate.vu 必须是正整数")
            if float(estimate_data.get("effort_hours") or 0) <= 0:
                raise TaskError("estimate.effort_hours 必须大于 0")
        except (TypeError, ValueError) as exc:
            raise TaskError("estimate.vu/effort_hours 必须是数字") from exc
        if str(estimate_data.get("confidence") or "low") not in {"low", "medium", "high"}:
            raise TaskError("estimate.confidence 只能是 low|medium|high")
    slice_value = str(data.get("slice") or slice or "") or None
    verify_value = str(data.get("verify") or verify or "") or None
    release_version_value = (
        str(data.get("release_version") or release_version or "").strip() or None
    )
    if release_version_value is not None and re.fullmatch(
        r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", release_version_value
    ) is None:
        raise TaskError(
            f"release_version 必须形如 x.y.z[-pre]: {release_version_value}"
        )
    release_steps_value = (
        release_steps
        if release_steps is not None
        else data.get("release_steps") or []
    )
    if not isinstance(release_steps_value, list):
        raise TaskError("release_steps 必须是列表")

    # R3-P4-T050：任务链（pipeline）可选；默认 single 行为不变。
    pipeline_data: dict[str, Any] | None = None
    raw_pipeline = data.get("pipeline")
    if pipeline is not None and str(pipeline).strip() not in {"", "single"}:
        pipeline_data = _build_pipeline(
            str(pipeline),
            task_allowed=[str(item) for item in allowed or []],
            kind=kind,
        )
    elif isinstance(raw_pipeline, dict):
        pipeline_data = dict(raw_pipeline)
    elif raw_pipeline is not None:
        raise TaskError("pipeline 必须是映射或 single")
    if pipeline_data is not None:
        if kind == "review":
            raise TaskError(
                "review task 不使用 pipeline；请用 --pipeline implement-review/fix-verify"
                " 或单任务 kind=implement + --review-mode"
            )
        pipeline_errors = _pipeline_errors(
            {
                "allowed_paths": [str(item) for item in allowed or []],
                "pipeline": pipeline_data,
            }
        )
        if pipeline_errors:
            raise TaskError("pipeline 不完整: " + "；".join(pipeline_errors))

    # T033 A2：任务必须绑定子项目作用域；旧任务缺 scope 时按 single_subproject 兼容。
    raw_scope = data.get("scope")
    raw_scope = raw_scope if isinstance(raw_scope, dict) else {}
    scope_mode_value = str(
        scope_mode or raw_scope.get("mode") or "single_subproject"
    )
    projects = [
        str(item)
        for item in (scope_projects or raw_scope.get("projects") or [])
    ]
    operations = [
        str(item)
        for item in (scope_operations or raw_scope.get("operations") or [])
    ]
    justification = scope_justification or raw_scope.get("justification")
    if scope_mode_value not in SCOPE_MODES:
        raise TaskError(f"scope.mode 只能是 {'|'.join(SCOPE_MODES)}")
    if scope_mode_value != "single_subproject" and actor_role not in {None, "manager"}:
        raise TaskError("cross_subproject/workspace 作用域只能由 manager 创建")
    if delivery is None:
        delivery = str(data.get("delivery") or "").strip() or None
    delivery, project_dir = _bind_task_delivery(
        contract,
        delivery,
        scope_mode_value,
        Path(cwd) if cwd is not None else Path.cwd(),
        kind=kind,
    )
    scope_data = {
        "mode": scope_mode_value,
        "projects": projects,
        "operations": operations,
        "justification": justification,
    }
    scope_probe = {
        "delivery": delivery,
        "kind": kind,
        "scope": scope_data,
        "project_dir": str(project_dir) if project_dir else None,
        "allowed_paths_base": str(project_dir) if project_dir else None,
    }
    scope_errors = task_scope_errors(contract, scope_probe)
    if scope_errors:
        raise TaskError("任务子项目作用域不完整: " + "；".join(scope_errors))

    # T033 A3：安全类任务在创建时即拒绝缺威胁模型/负向矩阵的卡。
    security_data = security if security is not None else data.get("security") or {}
    if security_data and not isinstance(security_data, dict):
        raise TaskError("security 必须是映射")
    security_errors = task_security_errors(
        {
            "title": title,
            "kind": kind,
            "module": module,
            "allowed_paths": allowed,
            "security": security_data,
        }
    )
    if security_errors:
        raise TaskError(
            "安全类任务缺少必要字段: " + "；".join(security_errors)
        )

    # WP-F1/T033：责任主体与执行者分离（MFP-0035/ADR-007）。
    # design 默认 designer；implement/fix/document/verify 默认 worker；
    # review 由独立评审者（worker 身份）执行。非默认主责需 manager 显式确认。
    default_owner = _default_owner_for(kind)
    requested_owner = str(data.get("owner_role") or owner_role or default_owner)
    requested_executor = str(
        data.get("executor_role") or executor_role or requested_owner
    )
    if requested_owner not in roles.ROLE_NAMES:
        raise TaskError(
            f"owner_role 只能是 {'|'.join(roles.ROLE_NAMES)}: {requested_owner}"
        )
    if requested_executor not in roles.ROLE_NAMES:
        raise TaskError(
            f"executor_role 只能是 {'|'.join(roles.ROLE_NAMES)}: {requested_executor}"
        )
    confirmed_by = str(
        data.get("owner_confirmed_by") or owner_confirmed_by or ""
    ).strip()
    owner_confirmation = None
    if requested_owner != default_owner:
        if not confirmed_by:
            raise TaskError(
                f"{kind} 任务责任主体默认为 {default_owner}；"
                f"改为 {requested_owner} 需 manager 显式确认（--owner-confirmed-by <manager/记录>）"
            )
        owner_confirmation = {
            "kind": kind,
            "owner_role": requested_owner,
            "executor_role": requested_executor,
            "confirmed_by": confirmed_by,
        }
    if requested_executor == "designer" and requested_owner != "designer":
        raise TaskError("designer 执行者只能对应 designer 责任主体")
    if kind == "review" and reviews:
        review_target = _load(_task_path(contract, str(reviews)))
        expected_reviewer = reviewer_role(review_target)
        if requested_owner != expected_reviewer or requested_executor != expected_reviewer:
            raise TaskError(
                f"评审任务执行者/责任主体必须是 {expected_reviewer}"
                f"（被评审任务 {reviews} kind={review_target.get('kind')}）；"
                f"当前 owner_role={requested_owner}, executor_role={requested_executor}；"
                "设计文档/规格评审=manager，实现/verify 评审=未参与实现的独立 worker"
            )

    # MFP-0127 §3.3C：--fixes 记录态门禁（pending/deferred/rejected fail-closed）；
    # 旧 BUG 补写 derived 并返回 warning；普通任务（无 --fixes）不受影响。
    fix_warnings = bug.check_fixes_gate(contract, fixes)

    tasks_dir = contract / "roadmap" / roadmap / "phases" / phase / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    num = _next_num(tasks_dir)
    task_id = f"{roadmap}-{phase}-T{num:03d}"
    bundle = _bundle(contract, task_id)
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)

    status = "ready" if acceptance else "draft"
    next_owner = requested_owner if status == "ready" else "manager"
    task = _task_data(
        task_id,
        title,
        kind,
        roadmap,
        phase,
        delivery=delivery,
        risk=risk,
        effort=effort,
        review_mode=mode,
        reviews=reviews,
        review_scope=scope,
        allowed_paths=allowed,
        deliverables=deliverables_value,
        acceptance=acceptance,
        inputs=inputs,
        status=status,
        next_owner=next_owner,
        owner_role=requested_owner,
        executor_role=requested_executor,
    )
    if isinstance(data.get("risk"), dict):
        task["risk"].update(data["risk"])
    task["wave"] = wave
    task["depends_on"] = depends_on
    task["fixes"] = fixes
    task["module"] = module
    task["spec_ids"] = spec_ids
    task["spec_package"] = spec_package_value
    task["spec_lite"] = spec_lite_value
    task["verification"] = verification
    task["evidence"] = evidence
    task["estimate"] = estimate_data
    task["slice"] = slice_value
    task["verify"] = verify_value
    if release_version_value:
        release_errors = release_task_errors(
            {
                "release_version": release_version_value,
                "release_steps": release_steps_value,
                "evidence": evidence,
                "kind": kind,
            }
        )
        if release_errors:
            raise TaskError("release task 不完整: " + "；".join(release_errors))

    if release_version_value:
        # SPEC-R2-VERSION §7.3/§8.3：release task 记录目标版本，freeze 链接校验。
        task["release_version"] = release_version_value
    task["release_steps"] = release_steps_value
    task["scope"] = scope_data
    # 0146/A1：新任务卡存可移植引用（workspace:<子项目 id>），由本地注册解析；
    # 路径不在 workspace 根内时保留绝对路径（legacy 兼容）。
    portable_ref = portable_project_ref(contract, project_dir) if project_dir else None
    stored_path = portable_ref or (str(project_dir) if project_dir else None)
    task["project_dir"] = stored_path
    task["allowed_paths_base"] = stored_path
    task["security"] = security_data
    task["owner_role"] = requested_owner
    task["executor_role"] = requested_executor
    if pipeline_data is not None:
        task["pipeline"] = pipeline_data
    if owner_confirmation is not None:
        task["owner_confirmation"] = owner_confirmation
    # WIDP（CHG-0013/DP-R2-01 §8.6）：IT 必须引用 accepted SP；未 accepted 拒绝派发。
    spec_issues = widp.dispatch_issues(contract, task, require_missing=True)
    if spec_issues["errors"]:
        raise TaskError("SP→IT 派发校验失败: " + "；".join(spec_issues["errors"]))
    spec_warnings = list(spec_issues["warnings"])
    reused_by = widp.same_sp_package_usage(contract, task)
    if reused_by and spec_package_value:
        spec_warnings.append(
            f"1 SP = 1 IT 默认：{spec_package_value} 已被 {', '.join(reused_by)} 引用；"
            "合并需 manager 在计划/任务卡记录理由"
        )
    if spec_warnings:
        task["spec_package_warnings"] = spec_warnings
    if not task.get("packet_budget"):
        # 按 effort 档位分配；显式 packet_budget 优先（MFP-0007 A4）
        task["packet_budget"] = _packet_budget(contract, effort)

    # MFP-0123：fix/implement 任务卡就绪校验。
    # --from 是批量建卡入口，缺 allowed_paths/inputs 直接拒绝（不静默 ready）；
    # 直接 API/CLI 建卡保留兼容，warning 交给 validate/start 兜底拒绝。
    # 0142：verify 任务 evidence 基座固定为任务 bundle，禁止 .. 逃逸。
    verify_base_errors = _verify_evidence_base_errors(task)
    if verify_base_errors:
        raise TaskError("任务 evidence 基座不合法: " + "；".join(verify_base_errors))
    readiness_errors = task_readiness_errors(contract, task)
    inputs_warnings = task_inputs_warnings(contract, task)
    if from_data is not None and readiness_errors:
        raise TaskError(
            "任务卡就绪校验失败（--from）: " + "；".join(readiness_errors)
        )
    if from_data is not None and inputs_warnings:
        raise TaskError(
            "inputs 声明但不可读（--from）: " + "；".join(inputs_warnings)
        )

    review_id = None
    # R3-P4-T056：默认不再机械自动建 review 任务。
    # - 显式 --review-mode independent|user：按请求创建独立评审卡；
    # - --legacy-separate-review：一版兼容旧行为（默认模式=independent/user 时建卡）；
    # - pipeline 任务由 S2 review/verify 阶段承载，不另建 review 卡。
    separate_review = bool(
        kind != "review"
        and with_review
        and pipeline_data is None
        and (
            legacy_separate_review
            or (explicit_review_mode and mode in {"independent", "user"})
        )
    )
    if separate_review:
        review_num = num + 1
        review_id = f"{roadmap}-{phase}-T{review_num:03d}"
        review_bundle = _bundle(contract, review_id)
        (review_bundle / "evidence").mkdir(parents=True, exist_ok=True)
        review_executor = reviewer_role(task)
        review_task = _task_data(
            review_id,
            f"Review {task_id}: {title}",
            "review",
            roadmap,
            phase,
            delivery=delivery,
            risk=risk,
            effort="S",
            review_mode="manager" if review_executor == "manager" else "independent",
            reviews=task_id,
            review_scope=scope,
            allowed_paths=[],
            acceptance=[
                {
                    "id": "R1",
                    "method": "artifact",
                    "target": "review-handoff.md",
                    "expect": "结论与必须整改项完整",
                }
            ],
            inputs={"tasks": [task_id]},
            status="draft",
            next_owner="manager",
            owner_role=review_executor,
            executor_role=review_executor,
        )
        review_task["review"]["reviewer_role"] = review_executor
        review_task["depends_on"] = [task_id]
        review_task["wave"] = wave
        review_task["scope"] = scope_data
        review_task["project_dir"] = task["project_dir"]
        review_task["allowed_paths_base"] = task["allowed_paths_base"]
        _save(_task_path(contract, review_id), review_task)
        task["reviewed_by_task"] = review_id

    # 审计/回滚：记录是否创建独立 review 卡与一版兼容开关状态。
    review_meta = task.get("review") if isinstance(task.get("review"), dict) else {}
    review_meta["separate"] = review_id is not None
    review_meta["legacy_separate_review"] = bool(legacy_separate_review)
    task["review"] = review_meta

    _save(_task_path(contract, task_id), task)
    ledger_append(
        contract,
        {
            "event": "task.create",
            "task": task_id,
            "review_task": review_id,
            "status": status,
            "from": None,
            "to": status,
            "wave": wave,
            "risk": risk,
            "owner_role": requested_owner,
            "executor_role": requested_executor,
            "spec_package": spec_package_value,
            "spec_lite": bool(spec_lite_value),
            "review_mode": mode,
            "separate_review": review_id is not None,
            "legacy_separate_review": bool(legacy_separate_review),
        },
    )
    if spec_warnings:
        ledger_append(
            contract,
            {
                "event": "task.spec_package.warning",
                "task": task_id,
                "spec_package": spec_package_value,
                "warnings": spec_warnings,
            },
        )
    if pipeline_data is not None:
        ledger_append(
            contract,
            {
                "event": "pipeline.created",
                "task": task_id,
                "template": pipeline_data.get("template"),
                "stages": [
                    {
                        "id": item.get("id"),
                        "kind": item.get("kind"),
                        "status": item.get("status"),
                    }
                    for item in _pipeline_stages(pipeline_data)
                ],
                "from": None,
                "to": "ready",
            },
        )
    if owner_confirmation is not None:
        ledger_append(
            contract,
            {
                "event": "task.owner.confirm",
                "task": task_id,
                "kind": kind,
                "owner_role": requested_owner,
                "executor_role": requested_executor,
                "confirmed_by": confirmed_by,
            },
        )
    refresh_current(contract)
    return {
        "task": task_id,
        "review_task": review_id,
        "bundle": str(bundle),
        "status": status,
        "risk": risk,
        "review_mode": mode,
        "warnings": readiness_errors + inputs_warnings + fix_warnings,
    }


def validate_task(project: str | Path, task_id: str) -> dict[str, Any]:
    """校验任务卡作用域、责任映射与安全字段（T033 A2/A3）。

    活跃任务缺项为 error；已 accepted/cancelled 的历史任务为 warning，
    与 TASK-CARD“历史任务警告并登记”一致。
    """
    contract = resolve_contract(project)
    path, data = load_task(project, task_id)
    # 0146：路径 warning 以落盘原文为准（load_task 视图会把引用解析为绝对路径，
    # 无法区分 legacy 存储形态）。
    raw_data = _load(path) if path.is_file() else data
    active = data.get("status") in ACTIVE_STATUSES
    errors: list[str] = []
    warnings: list[str] = []
    scope_messages = task_scope_errors(contract, data)
    security_messages = (
        task_security_errors(data) if data.get("kind") != "review" else []
    )
    security_warnings = (
        task_security_warnings(data) if data.get("kind") != "review" else []
    )
    # MFP-0123：fix/implement 任务就绪门禁（draft 草稿只警告，不阻断）。
    readiness_messages = task_readiness_errors(contract, data)
    inputs_warnings = task_inputs_warnings(contract, data)
    # 0142：verify 任务 evidence 基座为任务 bundle；活跃卡逃逸为 error，历史卡 warning。
    verify_base_messages = _verify_evidence_base_errors(data)
    # R3-P4-T050：pipeline 阶段 schema/顺序/INV-1 校验；旧任务无 pipeline 不报错。
    pipeline_messages: list[str] = []
    try:
        pipeline_messages = _pipeline_errors(data)
    except TaskError as exc:
        pipeline_messages = [str(exc)]
    owner = data.get("owner_role")
    executor = data.get("executor_role")
    mapping: list[str] = []
    next_owner = data.get("next_owner")
    if next_owner is not None and next_owner not in {
        "worker",
        "designer",
        "manager",
        "maintainer",
    }:
        mapping.append(f"next_owner 非法: {next_owner}")
    if owner is not None and owner not in roles.ROLE_NAMES:
        mapping.append(f"owner_role 非法: {owner}")
    if executor is not None and executor not in roles.ROLE_NAMES:
        mapping.append(f"executor_role 非法: {executor}")
    if (
        data.get("kind") == "design"
        and executor is not None
        and owner
        and owner != "designer"
        and not data.get("owner_confirmation")
    ):
        mapping.append("design 责任主体非 designer 但缺少 manager 确认审计")
    if data.get("kind") == "review" and data.get("reviews"):
        target = _find_task_data(contract, str(data["reviews"]))
        if target is None:
            mapping.append(f"review 目标不存在: {data.get('reviews')}")
        else:
            expected = reviewer_role(target)
            if str(executor or "") != expected:
                mapping.append(
                    f"review 执行者应为 {expected}"
                    f"（目标 kind={target.get('kind')}），当前 owner_role={owner}, "
                    f"executor_role={executor}；不得生成无人可执行的评审卡"
                )
    for message in scope_messages + security_messages + mapping + pipeline_messages:
        (errors if active else warnings).append(message)
    if readiness_messages:
        if active and data.get("status") != "draft":
            errors.extend(readiness_messages)
        else:
            warnings.extend(readiness_messages)
    warnings.extend(inputs_warnings)
    if verify_base_messages:
        (errors if active else warnings).extend(verify_base_messages)
    if active and data.get("release_version"):
        errors.extend(release_task_errors(data))
        warnings.extend(release_task_warnings(data))
    warnings.extend(security_warnings)
    # 0146/A2：legacy 绝对路径/失效引用给 warning + remap 指引（不阻断 validate）。
    for message in task_path_warnings(contract, raw_data):
        if message not in warnings:
            warnings.append(message)
    if active and data.get("kind") in {"implement", "fix", "verify"}:
        missing = [
            label
            for label, value in (
                ("estimate", data.get("estimate")),
                ("verify", data.get("verify")),
            )
            if not value
        ]
        if missing:
            warnings.append(
                "正式实施任务缺 " + ", ".join(missing) + "（SPEC-R1-VERSION V1/V8；legacy warning）"
            )
    if data.get("kind") not in {"design", "review"}:
        number = widp.roadmap_number(str(data.get("roadmap") or ""))
        require_missing = number is not None and number >= 3
        spec_issues = widp.dispatch_issues(
            contract, data, require_missing=require_missing
        )
        for message in spec_issues["errors"]:
            (errors if active else warnings).append(message)
        warnings.extend(spec_issues["warnings"])
        if active and data.get("spec_package"):
            reused = widp.same_sp_package_usage(contract, data)
            if reused:
                warnings.append(
                    f"1 SP = 1 IT 默认：{data.get('spec_package')} 已被 "
                    f"{', '.join(reused)} 引用"
                )
    return {
        "task": task_id,
        "status": data.get("status"),
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
    }


# 0146/A3：rebase-paths 命令级用户授权（与 archive move 口径一致）。
REBASE_PATH_ROLES = frozenset({"manager", "maintainer"})
REBASE_AUTHORIZATION_DENY = frozenset(
    {
        "ai",
        "agent",
        "assistant",
        "bot",
        "claude",
        "codex",
        "claude-code",
        "system",
        "mf",
        "meta-flow",
        "metaflow",
        "worker",
        "designer",
        "manager",
        "maintainer",
    }
)
REBASE_PATH_FIELDS = ("project_dir", "allowed_paths_base")


def _rebase_replace(raw: str, from_ref: str, to_ref: str) -> str | None:
    """路径字段前缀替换；不匹配返回 None（只用于 project_dir/allowed_paths_base）。"""
    old = str(raw or "").replace("\\", "/")
    source = str(from_ref or "").strip().replace("\\", "/").rstrip("/")
    target = str(to_ref or "").strip().replace("\\", "/").rstrip("/")
    if not old or not source or not target:
        return None
    if old == source:
        return target
    prefix = source + "/"
    if old.startswith(prefix):
        return target + old[len(source):]
    return None


def _rebase_validate_target(contract: str | Path, to_ref: str) -> Path:
    text = str(to_ref or "").strip()
    if not text or "\x00" in text or "\n" in text:
        raise TaskError("rebase 目标路径不能为空/含换行")
    target = resolve_portable_ref(contract, text)
    if target is None or not target.is_dir():
        raise TaskError(
            f"rebase 目标无法在本机解析为目录: {text}；"
            "先用 mf workspace add-project 注册子项目或修正 --to"
        )
    return target


def _rebase_denied_ledger(
    contract: Path,
    *,
    role: str,
    from_ref: str,
    to_ref: str,
    task_id: str | None,
    authorized_by: str | None,
    reason: str | None,
    detail: str,
) -> None:
    ledger_append(
        contract,
        {
            "event": "task.rebase_paths.denied",
            "task": task_id,
            "from": from_ref,
            "to": to_ref,
            "authorized_by": authorized_by,
            "reason": reason,
            "role": role,
            "detail": detail,
        },
    )


def rebase_task_paths(
    project: str | Path,
    *,
    from_ref: str,
    to_ref: str,
    apply: bool = False,
    authorized_by: str | None = None,
    reason: str | None = None,
    task_id: str | None = None,
    actor_role: str | None = None,
) -> dict[str, Any]:
    """受控重写任务卡路径字段（0146/A3；默认 dry-run）。

    - 只允许 manager/maintainer；worker/designer 一律 deny（写 ledger）。
    - 只重写 ``project_dir`` / ``allowed_paths_base``；acceptance/verify/证据原文
      与其他字段保持不变（不调用 _save，不更新 updated_at）。
    - apply 需要真实用户 ``--authorized-by``（不得为角色/AI/系统身份）与
      ``--reason``，写 ``task.rebase_paths.applied`` ledger；默认 dry-run 只预览。
    - 目标路径必须能在本机解析为目录（workspace 引用按本地注册解析）。
    """
    contract = resolve_contract(project)
    role = str(actor_role or _actor_role() or "").strip()
    source = str(from_ref or "").strip()
    target_ref = str(to_ref or "").strip()
    if role not in REBASE_PATH_ROLES:
        _rebase_denied_ledger(
            contract,
            role=role,
            from_ref=source,
            to_ref=target_ref,
            task_id=task_id,
            authorized_by=authorized_by,
            reason=reason,
            detail="role",
        )
        raise TaskError(
            "task rebase-paths 只允许 manager/maintainer（命令级用户授权）；"
            f"当前角色 {role or '-'} 不得改写任务路径字段",
            3,
        )
    if not source or "\x00" in source or "\n" in source:
        raise TaskError("rebase --from 不能为空/含换行")
    if source.replace("\\", "/").rstrip("/") == target_ref.replace("\\", "/").rstrip("/"):
        raise TaskError("rebase --from 与 --to 相同，无改写")
    target_path = _rebase_validate_target(contract, target_ref)
    if apply:
        user = str(authorized_by or "").strip()
        why = str(reason or "").strip()
        if not user or user.lower() in REBASE_AUTHORIZATION_DENY:
            _rebase_denied_ledger(
                contract,
                role=role,
                from_ref=source,
                to_ref=target_ref,
                task_id=task_id,
                authorized_by=authorized_by,
                reason=reason,
                detail="authorization",
            )
            raise TaskError(
                "task rebase-paths --apply 需要真实用户确认 --authorized-by"
                "（不得为角色/AI/系统身份）与 --reason；默认 dry-run",
                3,
            )
        if not why:
            _rebase_denied_ledger(
                contract,
                role=role,
                from_ref=source,
                to_ref=target_ref,
                task_id=task_id,
                authorized_by=authorized_by,
                reason=reason,
                detail="reason",
            )
            raise TaskError("task rebase-paths --apply 必须提供 --reason", 3)

    task_paths = (
        [_task_path(contract, task_id)]
        if task_id
        else sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml"))
    )
    changes: list[dict[str, Any]] = []
    files: list[str] = []
    for path in task_paths:
        data = _load(path)
        current_id = str(data.get("id") or path.parent.name)
        changed_fields: list[dict[str, Any]] = []
        for field in REBASE_PATH_FIELDS:
            old = str(data.get(field) or "")
            new = _rebase_replace(old, source, target_ref)
            if new is None or new == old:
                continue
            data[field] = new
            changed_fields.append({"field": field, "from": old, "to": new})
        if not changed_fields:
            continue
        files.append(str(path))
        changes.extend({"task": current_id, **item} for item in changed_fields)
        if apply:
            # 只重写路径字段；保留其他字段与 updated_at（不静默扩大改写面）。
            path.write_text(
                yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )
    event = "task.rebase_paths.applied" if apply else "task.rebase_paths.dry_run"
    ledger_append(
        contract,
        {
            "event": event,
            "task": task_id,
            "from": source,
            "to": target_ref,
            "target_path": str(target_path),
            "files": files,
            "changes": changes,
            "authorized_by": str(authorized_by or "").strip() or None,
            "reason": str(reason or "").strip() or None,
            "role": role,
        },
    )
    return {
        "from": source,
        "to": target_ref,
        "target_path": str(target_path),
        "apply": bool(apply),
        "dry_run": not bool(apply),
        "task": task_id,
        "files": files,
        "changes": changes,
    }


def list_tasks(
    project: str | Path,
    *,
    status: str | None = None,
    delivery: str | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    contract = resolve_contract(project)
    items = []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            data = _load(path)
        except TaskError:
            continue
        if status and data.get("status") != status:
            continue
        if active_only and data.get("status") not in ACTIVE_STATUSES:
            continue
        if delivery and data.get("delivery") and data.get("delivery") != delivery:
            continue
        data["_path"] = str(path)
        if relation := superseded.exclusion(contract, path, data):
            data["_exclusion"] = relation
        items.append(data)
    return items


def _resolve_path_fields_for_view(contract: Path, data: dict[str, Any]) -> None:
    """0146：load_task 视图把可移植引用解析为本机绝对路径（存储形态不变）。

    兼容既有 API/测试对 ``project_dir``/``allowed_paths_base`` 绝对路径的假设；
    落盘由 ``_save`` 保留原引用，rebase 走 ``_load`` 原文。无法解析时保留原值，
    由 validate/start 的 fail-closed 门处理。
    """
    for field in ("project_dir", "allowed_paths_base"):
        raw = data.get(field)
        if not raw:
            continue
        resolved = resolve_task_path_field(contract, data, field)
        if resolved is not None:
            data[field] = str(resolved)


def load_task(project: str | Path, task_id: str) -> tuple[Path, dict[str, Any]]:
    contract = resolve_contract(project)
    path = _task_path(contract, task_id)
    data = _load(path)
    _resolve_path_fields_for_view(contract, data)
    return path, data


def _task_display_dirs(
    contract: str | Path | None, data: dict[str, Any]
) -> tuple[str | None, str | None]:
    """返回任务显示用的工作目录与 allowed_paths 基准（0146：按本机解析引用）。"""
    if contract is None:
        base = data.get("allowed_paths_base") or data.get("project_dir")
        project_dir = data.get("project_dir") or base
        return (str(project_dir) if project_dir else None, str(base) if base else None)
    project_path = resolve_task_path_field(contract, data, "project_dir")
    base_path = resolve_task_path_field(contract, data, "allowed_paths_base")
    project_dir = project_path or base_path
    base = base_path or project_path
    return (
        str(project_dir) if project_dir is not None else None,
        str(base) if base is not None else None,
    )


def summary_text(data: dict[str, Any], contract: str | Path | None = None) -> str:
    """生成任务人读摘要（MFP-0020）；不要求手工维护第二份状态。"""
    risk = (data.get("risk") or {}).get("level") or "-"
    acceptance = data.get("acceptance") or []
    modules = data.get("module") or "-"
    specs = ", ".join(str(item) for item in data.get("spec_ids") or []) or "-"
    spec_package = data.get("spec_package") or "-"
    if spec_package == "-" and isinstance(data.get("spec_lite"), dict):
        spec_package = "spec_lite"
    lease = data.get("lease") or {}
    project_dir, base = _task_display_dirs(contract, data)
    scope = _task_scope(data)
    scope_text = scope["mode"]
    if scope["projects"]:
        scope_text += " [" + ", ".join(scope["projects"]) + "]"
    contract_path = Path(contract) if contract else None
    version = _task_roadmap_version(contract_path, data) if contract_path else "-"
    project_ident = (
        identity.contract_identity(contract_path) if contract_path else None
    ) or {}
    branch_state = (
        _branch_display(contract_path, data)
        if contract_path
        else {
            "recorded": data.get("branch"),
            "observed": None,
            "detached": False,
            "warning": None,
        }
    )
    branch_line = (
        f"roadmap/version/branch: {data.get('roadmap') or '-'} / {version} / "
        f"{branch_state['recorded'] or '-'}"
    )
    if branch_state["observed"] or branch_state["detached"]:
        branch_line += f"（当前 {branch_state['observed'] or 'detached'}）"
    pipeline_data = (
        data.get("pipeline") if isinstance(data.get("pipeline"), dict) else None
    )
    pipeline_lines: list[str] = []
    if pipeline_data is not None:
        stages_text = ", ".join(
            f"{item.get('id')}:{item.get('status')}"
            for item in pipeline_data.get("stages") or []
            if isinstance(item, dict)
        )
        pipeline_lines.append(
            f"pipeline: {pipeline_data.get('template') or '-'} "
            f"current={pipeline_data.get('current_stage') or '-'} stages={stages_text}"
        )
        current_stage = _current_stage(pipeline_data)
        if current_stage is not None:
            pipeline_lines.append(
                f"stage: {current_stage.get('id')} "
                f"kind={current_stage.get('kind')} "
                f"executor={_stage_executor(current_stage)} "
                f"round={current_stage.get('round') or 0} "
                f"status={current_stage.get('status')}"
            )
    return "\n".join(
        [
            f"任务: {data.get('id')} [{data.get('status')}] kind={data.get('kind')} risk={risk}",
            f"标题: {data.get('title')}",
            f"模块/规格: {modules} / {specs}",
            f"规格包: {spec_package}",
            branch_line,
            *(
                [f"branch warning: {branch_state['warning']}"]
                if branch_state["warning"]
                else []
            ),
            f"交付库: {data.get('delivery') or '-'} wave={data.get('wave') or '-'}",
            f"项目: project_id={project_ident.get('project_id') or '-'} "
            f"kind={project_ident.get('project_kind') or '-'} "
            f"scope={project_ident.get('install_scope') or '-'}",
            f"子项目: delivery={data.get('delivery') or '-'} scope={scope_text}",
            f"工作目录: {project_dir or '-'}",
            f"allowed_paths 基准: {base or '-'}",
            f"责任: next_owner={data.get('next_owner')} "
            f"owner_role={data.get('owner_role') or '-'} "
            f"executor_role={data.get('executor_role') or '-'} "
            f"lease={lease.get('expires_at') or '-'}",
            f"验收: {len(acceptance)} 项"
            + (
                "（" + ", ".join(str(item.get('id')) for item in acceptance) + "）"
                if acceptance
                else ""
            ),
            *pipeline_lines,
            f"关联: review={data.get('reviewed_by_task') or '-'} "
            f"fixes={', '.join(str(item) for item in data.get('fixes') or []) or '-'}",
        ]
    )


def _require_executable(contract: Path, path: Path, data: dict[str, Any]) -> None:
    if relation := superseded.exclusion(contract, path, data):
        raise TaskError(superseded.explain(relation), 3)
    if data.get("kind") == "review" and data.get("reviews"):
        target_path = _task_path(contract, str(data["reviews"]))
        if relation := superseded.exclusion(contract, target_path, _load(target_path)):
            raise TaskError(superseded.explain(relation), 3)


def _check_dependencies(contract: Path, task: dict[str, Any]) -> None:
    for dep in task.get("depends_on") or []:
        other = _find_task_data(contract, str(dep))
        if other is None:
            raise TaskError(f"依赖任务不存在: {dep}")
        _require_executable(contract, _task_path(contract, str(dep)), other)
        if task.get("kind") == "review" and str(dep) == str(task.get("reviews")):
            if other.get("status") not in {"submitted", "accepted"}:
                raise TaskError(f"被评审任务 {dep} 尚未 submitted")
        elif other.get("status") != "accepted":
            raise TaskError(f"依赖任务 {dep} 尚未 accepted")


def _check_wave_conflicts(contract: Path, task: dict[str, Any]) -> None:
    wave = str(task.get("wave") or "W1")
    delivery = task.get("delivery")
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        other = _load(path)
        if other.get("id") == task.get("id") or other.get("status") != "in_progress":
            continue
        if str(other.get("wave") or "W1") != wave:
            continue
        if delivery and other.get("delivery") and other.get("delivery") != delivery:
            continue
        if _paths_conflict(task, other):
            raise TaskError(
                f"同 wave {wave} 有写路径冲突：{task.get('id')} <-> {other.get('id')}；先串行化"
            )


def _actor_role() -> str:
    """当前执行者角色（CLI main 会注入 MF_ROLE；直接 API 默认 worker）。"""
    return roles.normalize_role(os.environ.get("MF_ROLE")) or "worker"


def _ensure_task_actor(task_id: str, data: dict[str, Any]) -> None:
    """任务执行者角色校验（BUG-0009 A1/A4）。

    - manager 只能执行 owner_role/executor_role=manager 的
      review/verify/document/decision 任务；实现/设计任务保持 worker/designer；
    - 任何角色不得冒充其他角色的执行者（worker 不能冒充 manager 评审）；
    - 独立评审（worker/designer executor）manager 只验收，不执行。
    """
    role = _actor_role()
    kind = str(data.get("kind") or "")
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    owner = str(data.get("owner_role") or executor)
    if role == "maintainer":
        # maintainer 是 meta-flow 内 root（DP-ROLE-01），保留审计不做角色拒绝。
        return
    if role == "manager":
        if executor != "manager" or owner != "manager":
            raise TaskError(
                f"任务 {task_id} 的执行者是 {executor}；manager 只能执行 "
                "owner_role/executor_role=manager 的评审/验证/文档/决策任务，"
                "实现/设计任务由对应执行者完成，manager 只评审/验收",
                3,
            )
        if kind not in MANAGER_EXECUTABLE_KINDS:
            raise TaskError(
                f"任务 {task_id} 是 {kind} 任务；manager 不得执行实现/设计任务"
                "（实现类任务 worker-only，manager 不得执行或自验收实现）",
                3,
            )
        return
    if executor == "manager":
        raise TaskError(
            f"任务 {task_id} 的执行者是 manager；{role} 不得冒充 manager 评审/验收",
            3,
        )
    if executor == "designer":
        if role != "designer":
            raise TaskError(
                f"design 任务 {task_id} 的执行者是 designer；{role} 不得冒充 designer"
                "（请在用户终端 mf role --as designer --reason <原因>）",
                3,
            )
    elif role == "designer":
        raise TaskError(
            f"任务 {task_id} 的执行者是 {executor}；designer 只能执行 design 任务",
            3,
        )


def _task_project_identity_guard(
    project: str | Path, contract: Path, *, action: str
) -> None:
    """ROLE-R04：锚点 project_id 与任务所属 contract 不一致时拒绝（rc=3）。

    旧锚点/安装记录缺身份时按安装记录/workspace 推导（N7 兼容）；不得按 cwd
    静默切换项目。
    """
    anchor = roles.read_anchor(Path.cwd())
    if anchor is None:
        return
    anchor_identity = roles._anchor_identity(anchor)
    contract_ident = identity.contract_identity(contract)
    mismatch = identity.project_mismatch(anchor_identity, contract_ident)
    if mismatch is not None:
        raise TaskError(f"任务 {action} 拒绝：{mismatch}", 3)


def reviewer_role(target: dict[str, Any]) -> str:
    """评审责任主体按被评审对象推导（DP-ORCH-01 / SPEC-R1-PROCESS R2）。

    - 设计文档/规格（kind=design）评审 = manager（manager 设计评审正例）；
    - 实现/verify/fix 评审 = 未参与实现的独立 worker（D2 只约束实现/verify）。
    """
    if str(target.get("kind") or "") == "design":
        return "manager"
    return "worker"


def _review_identity(owner: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    return {
        "owner": str(owner or os.environ.get("MF_WORKER_ID") or "").strip() or None,
        "session_id": roles.current_session_id(session_id),
    }


def _resolve_contract_input(
    contract: Path, ref: str | Path | None
) -> tuple[str, Path] | None:
    """把任务 inputs 引用解析为 contract 内的相对路径/文件（只读继承）。

    只接受显式的 contract 相对路径或 ``standards/<ref>.md``；不做模糊搜索，
    避免 review/verify 读取链借 inputs 扩展到无关文档。
    """
    text = str(ref or "").strip()
    if not text or text.startswith(("http://", "https://")):
        return None
    contract_root = contract.resolve()
    candidate = Path(text).expanduser()
    candidates = (
        [candidate]
        if candidate.is_absolute()
        else [
            contract / candidate,
            contract / "standards" / f"{text}.md",
        ]
    )
    for item in candidates:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(contract_root) or not resolved.is_file():
            continue
        return resolved.relative_to(contract_root).as_posix(), resolved
    return None


def _contract_input_records(
    contract: Path, data: dict[str, Any], *, source_prefix: str
) -> list[dict[str, Any]]:
    """任务 inputs 中可解析的契约库输入（review_inputs 索引）。"""
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    inputs = data.get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    for category, refs in inputs.items():
        values = refs if isinstance(refs, list) else [refs]
        for ref in values:
            resolved = _resolve_contract_input(contract, ref)
            if resolved is None:
                continue
            relative, path = resolved
            if relative in seen:
                continue
            seen.add(relative)
            records.append(
                {
                    "path": relative,
                    "source": f"{source_prefix}.{category}" if source_prefix else str(category),
                    "mode": "read-only",
                    "bytes": path.stat().st_size,
                    "digest": _content_hash(path),
                }
            )
    return records


def _record_paths(records: Any) -> list[str]:
    paths: list[str] = []
    for item in records or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("path") or "").strip()
        if text:
            paths.append(text)
    return paths


def _review_input_records(
    contract: Path, target: dict[str, Any]
) -> list[dict[str, Any]]:
    """review 任务读取继承：目标 inputs + review_scope + allowed_paths（只读）。

    返回记录用于 review-packet 索引；guard/context 读取 review.scope 白名单。
    """
    records = _contract_input_records(
        contract, target, source_prefix="target.inputs"
    )
    seen = {str(item.get("path") or "") for item in records}
    target_review = target.get("review")
    target_review = target_review if isinstance(target_review, dict) else {}
    target_scope = target_review.get("scope")
    target_scope = target_scope if isinstance(target_scope, list) else []
    for pattern in target_scope:
        text = str(pattern or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        records.append(
            {
                "path": text,
                "source": "target.review.scope",
                "mode": "read-only",
            }
        )
    for pattern in target.get("allowed_paths") or []:
        text = str(pattern or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        records.append(
            {
                "path": text,
                "source": "target.allowed_paths",
                "mode": "read-only",
            }
        )
    return records


def verify_scope_records(
    contract: Path, data: dict[str, Any]
) -> list[dict[str, Any]]:
    """verify 任务可读取/执行的被验证对象（verify_scope 索引）。

    来源：``verifies`` 指向任务的 allowed_paths + 任务 verify/acceptance 命令
    显式引用的路径；写仍只允许 evidence/** 与任务 allowed_paths。
    """
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(text: Any, source: str) -> None:
        value = str(text or "").strip()
        if not value or value in seen:
            return
        seen.add(value)
        record: dict[str, Any] = {
            "path": value,
            "source": source,
            "mode": "read-only",
        }
        resolved = _resolve_contract_input(contract, value)
        if resolved is not None:
            relative, path = resolved
            record["path"] = relative
            record["bytes"] = path.stat().st_size
            record["digest"] = _content_hash(path)
        records.append(record)

    for target_id in data.get("verifies") or []:
        target = _find_task_data(contract, str(target_id))
        if target is None:
            continue
        for pattern in target.get("allowed_paths") or []:
            add(pattern, f"target.{target_id}.allowed_paths")
    command_refs: list[str] = []
    if data.get("verify"):
        command_refs.append(str(data["verify"]))
    for item in data.get("acceptance") or []:
        if isinstance(item, dict) and item.get("command"):
            command_refs.append(str(item["command"]))
    for ref in command_refs:
        for token in _path_tokens(ref):
            add(token, "acceptance.command")
    return records


def verify_scope_paths(contract: Path, data: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(_record_paths(verify_scope_records(contract, data))))


def _verify_independence_errors(
    contract: Path,
    data: dict[str, Any],
    *,
    owner: str | None = None,
    session_id: str | None = None,
) -> list[str]:
    """verify 任务不得由被验证对象的实现者执行（按 session/owner）。"""
    identity = _review_identity(owner, session_id)
    errors: list[str] = []
    session = str(identity.get("session_id") or "").strip()
    actor = str(identity.get("owner") or "").strip()
    for target_id in data.get("verifies") or []:
        target = _find_task_data(contract, str(target_id))
        if target is None:
            continue
        implemented_by = str(target.get("implemented_by") or "").strip()
        implemented_session = str(target.get("implemented_session_id") or "").strip()
        if not implemented_by and not implemented_session:
            # R8 返工：verify 目标缺实现者身份时不得静默放行（legacy 也需
            # manager 在任务卡补录实现者/会话后再验证）。
            errors.append(
                f"被验证任务 {target_id} 缺少实现者身份"
                "（implemented_by/implemented_session_id 缺失）；验证拒绝"
                "（fail-closed）：由 manager 在任务卡补录实现者后重试，"
                "不得静默放行 legacy 目标"
            )
            continue
        if actor and implemented_by and actor == implemented_by:
            errors.append(
                f"验证者 {actor} 是实现者 {target_id}，不能自验证"
            )
        if implemented_session:
            if not session:
                errors.append(
                    f"被验证任务 {target_id} 记录了实现会话，但验证者缺少 session_id"
                    "（fail-closed）：请在独立会话运行"
                )
            elif session == implemented_session:
                errors.append(
                    f"验证者与实现者 {target_id} 是同一会话（/clear 不改变 session_id），"
                    "不算独立"
                )
    return errors


def _review_independence_errors(
    target: dict[str, Any],
    *,
    owner: str | None = None,
    session_id: str | None = None,
) -> list[str]:
    """实现/verify 评审独立性：非实现者、不同会话；身份缺失 fail-closed。"""
    identity = _review_identity(owner, session_id)
    errors: list[str] = []
    implemented_by = str(target.get("implemented_by") or "").strip()
    implemented_session = str(target.get("implemented_session_id") or "").strip()
    if not implemented_by and not implemented_session:
        errors.append(
            "被评审任务缺少实现者身份（implemented_session_id/implemented_by 缺失）；"
            "评审拒绝（fail-closed）：先由实现阶段提交并记录实现者"
        )
    if implemented_by and identity["owner"] == implemented_by:
        errors.append(f"评审者 {identity['owner']} 是实现者，不能自评审")
    if implemented_session:
        if not identity["session_id"]:
            errors.append(
                "被评审任务记录了实现会话，但评审者缺少 session_id（fail-closed）："
                "请在独立会话运行，或由宿主提供 CLAUDE_CODE_SESSION_ID 或 CODEX_THREAD_ID"
            )
        elif identity["session_id"] == implemented_session:
            errors.append("评审者与实现者是同一会话（/clear 不改变 session_id），不算独立")
    return errors


def _pipeline_stage_snapshot(stage: dict[str, Any] | None) -> dict[str, Any] | None:
    if stage is None:
        return None
    return {
        "id": stage.get("id"),
        "kind": stage.get("kind"),
        "status": stage.get("status"),
        "round": stage.get("round"),
        "verdict": stage.get("verdict"),
    }


def _start_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    """启动当前阶段：顺序推进、阶段 lease、review/verify 独立性（INV-2）。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 start: " + "；".join(pipeline_errors))
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段，拒绝 start")
    _stage_actor_allowed(task_id, data, stage)
    _task_project_identity_guard(project, contract, action="start")
    # 0146/A2：路径字段必须能在本机解析（workspace 引用/legacy 回退）；
    # legacy 绝对路径回退只写 ledger，不改写任务卡。
    path_errors = task_path_errors(contract, data)
    if path_errors:
        raise TaskError(
            "任务路径字段无法在本机解析，拒绝 start: " + "；".join(path_errors)
        )
    _record_path_fallback(contract, data, path)
    # F3/0142：verify evidence 基座逃逸在阶段 start 同样 fail-closed。
    evidence_base_errors = _verify_evidence_base_errors(data)
    if evidence_base_errors:
        raise TaskError(
            "verify evidence 基座校验失败，拒绝 start: "
            + "；".join(evidence_base_errors)
        )
    status = str(data.get("status") or "")
    stage_status = str(stage.get("status") or "")
    stage_kind = str(stage.get("kind") or "")
    if status == "rework":
        raise TaskError(
            f"任务 {task_id} 处于返工状态；请用 mf task rework {task_id} 开始阶段返工"
        )
    if status not in {"ready", "rejected", "in_progress"}:
        raise TaskError(f"任务 {task_id} 当前状态 {status} 不能 start 阶段")
    lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
    if stage_status == "in_progress":
        if not _lease_expired(data):
            raise TaskError(
                f"任务 {task_id} 阶段 {stage.get('id')} 已被占用"
                f"（lease 到 {lease.get('expires_at')}）"
            )
    elif stage_status not in {"planned", "ready"}:
        raise TaskError(
            f"阶段 {stage.get('id')} 当前状态 {stage_status} 不能 start；"
            "阶段必须处于 ready（上一阶段已 passed）"
        )
    if status == "in_progress" and not _lease_expired(data):
        if stage_status != "in_progress":
            raise TaskError(
                "任务卡与阶段状态不一致（任务 in_progress 但当前阶段不是 in_progress）；"
                "先 mf task validate / mf state rebuild"
            )
    for item in _stage_before(pipeline, stage):
        if str(item.get("status")) not in {"passed", "skipped"}:
            raise TaskError(
                f"不能跳过阶段 {item.get('id')}（status={item.get('status')}）；"
                "阶段只能按顺序推进（fail-closed）"
            )
    if _stage_readonly(stage):
        independence_errors = _stage_independence_errors(data, stage, owner=owner)
        if independence_errors:
            raise TaskError("；".join(independence_errors))
    spec_start_warnings: list[str] = []
    if stage_kind in PIPELINE_IMPLEMENT_KINDS:
        readiness_errors = task_readiness_errors(contract, data)
        if readiness_errors:
            raise TaskError(
                "任务卡未就绪，拒绝 start: "
                + "；".join(readiness_errors)
                + "；先 mf task validate 并补全（MFP-0123）"
            )
        inputs_warnings = task_inputs_warnings(contract, data)
        if inputs_warnings:
            raise TaskError(
                "inputs 声明但不可读，拒绝 start: "
                + "；".join(inputs_warnings)
            )
        security_errors = task_security_errors(data)
        if security_errors:
            raise TaskError(
                "安全类任务缺少必要字段，拒绝 start（先 mf task validate）: "
                + "；".join(security_errors)
            )
        number = widp.roadmap_number(str(data.get("roadmap") or ""))
        spec_issues = widp.dispatch_issues(
            contract, data, require_missing=number is not None and number >= 3
        )
        if spec_issues["errors"]:
            raise TaskError(
                "SP→IT 派发校验失败，拒绝 start: " + "；".join(spec_issues["errors"])
            )
        spec_start_warnings = list(spec_issues["warnings"])
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
    _attach_prerequisite_verify_inputs(contract, data)
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    if stage_kind in PIPELINE_IMPLEMENT_KINDS:
        _save_worktree_snapshot(
            project_path, path.parent / "evidence" / "worktree-start.json", exclude
        )
    executor = _stage_executor(stage)
    inherited_paths = False
    if not _stage_readonly(stage) and "allowed_paths" not in stage:
        # 0139：显式 inherit_task_paths 的阶段在 start 时物化任务级路径，
        # 保证 guard/后续提交看到有效写域（validate 已拒绝任务级为空的情况）。
        if stage.get("inherit_task_paths") is True:
            stage["allowed_paths"] = [
                str(item) for item in data.get("allowed_paths") or [] if str(item)
            ]
            inherited_paths = True
    lease = _new_lease(owner or executor, task_id, str(data.get("wave") or "W1"))
    previous_task_status = status
    previous_stage_status = stage_status
    stage["status"] = "in_progress"
    stage["lease"] = lease
    stage["started_at"] = _now()
    stage["round"] = int(stage.get("round") or 0)
    if _stage_readonly(stage):
        identity = _stage_identity(data, stage)
        stage["independence"] = identity
        stage["reviewer_owner"] = identity["owner"]
        # R3-P4-T075/F4：review/verify 阶段只读继承任务 inputs/被验证对象；
        # 只读路径进 review_scope，写路径仍为空（guard 对只读阶段只认 scope）。
        inherited_records = _contract_input_records(
            contract, data, source_prefix="task.inputs"
        )
        if str(stage.get("kind") or "") == "verify":
            inherited_records.extend(verify_scope_records(contract, data))
        if inherited_records:
            scope_items = [str(item) for item in stage.get("review_scope") or []]
            seen_scope = set(scope_items)
            for record in inherited_records:
                value = str(record.get("path") or "").strip()
                if value and value not in seen_scope:
                    seen_scope.add(value)
                    scope_items.append(value)
            stage["review_scope"] = scope_items
            stage["review_inputs"] = inherited_records
        # T051 R2：记录本轮 review 文件基线，submit 时校验本轮已更新。
        stage["review_baseline"] = _review_files_baseline(path.parent)
    data["status"] = "in_progress"
    data["next_owner"] = executor
    data["started_at"] = _now()
    data["lease"] = lease
    if spec_start_warnings:
        data["spec_package_warnings"] = spec_start_warnings
        ledger_append(
            contract,
            {
                "event": "task.spec_package.warning",
                "task": task_id,
                "spec_package": data.get("spec_package"),
                "warnings": spec_start_warnings,
            },
        )
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "stage.started",
            "task": task_id,
            "stage": stage.get("id"),
            "kind": stage.get("kind"),
            "round": stage.get("round"),
            "executor_role": executor,
            "session_id": lease.get("session_id"),
            "lease": lease.get("expires_at"),
            "from": previous_stage_status,
            "to": "in_progress",
        },
    )
    if inherited_paths:
        ledger_append(
            contract,
            {
                "event": "stage.paths.inherited",
                "task": task_id,
                "stage": stage.get("id"),
                "paths": list(stage.get("allowed_paths") or []),
                "source": "inherit_task_paths",
            },
        )
    ledger_append(
        contract,
        {
            "event": "task.start",
            "task": task_id,
            "stage": stage.get("id"),
            "lease": lease.get("expires_at"),
            "owner": lease.get("owner"),
            "branch": data.get("branch"),
            "base_commit": data.get("base_commit"),
            "from": previous_task_status,
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


def _submit_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    handoff: str | Path | None = None,
    dev_record: str | Path | None = None,
    owner: str | None = None,
    blocked: bool | None = None,
) -> dict[str, Any]:
    """提交当前阶段：review/verify 阶段只读并校验独立性证据；BLOCKED 转 manager。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 submit: " + "；".join(pipeline_errors))
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段")
    _stage_actor_allowed(task_id, data, stage)
    _task_project_identity_guard(project, contract, action="submit")
    if str(data.get("status")) != "in_progress" or str(stage.get("status")) != "in_progress":
        raise TaskError(
            f"任务 {task_id} 状态 {data.get('status')} / 阶段 "
            f"{stage.get('status')} 不能 submit；先 mf task start"
        )
    lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
    if owner and lease.get("owner") and lease.get("owner") != owner:
        raise TaskError(
            f"任务 {task_id} lease owner={lease.get('owner')}，与提交者 {owner} 不一致"
        )
    actor = (
        owner
        or os.environ.get("MF_WORKER_ID")
        or lease.get("actor_id")
        or lease.get("owner")
    )
    identity_errors = _stage_identity_errors(
        task_id,
        stage,
        actor=actor,
        session_id=roles.current_session_id(),
        action="submit",
    )
    if identity_errors:
        raise TaskError("；".join(identity_errors))
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    bundle = path.parent
    readonly = _stage_readonly(stage)
    stage_kind = str(stage.get("kind") or "")
    handoff_path: Path | None = None
    stage_verdict: str | None = None
    if readonly:
        for name in ("review.md", "review-handoff.md"):
            item = bundle / name
            if not item.is_file() or not item.read_text(encoding="utf-8").strip():
                raise TaskError(f"评审阶段 {stage.get('id')} 缺少 {name}")
        # T051 R2：多轮/多阶段模板必须在本轮更新评审文件，不能沿用旧轮。
        round_errors = _review_round_errors(
            bundle,
            stage.get("review_baseline"),
            label=f"阶段 {stage.get('id')} round={stage.get('round')}",
        )
        if round_errors:
            raise TaskError("；".join(round_errors))
        stage_verdict = _read_review_verdict(bundle)
        if stage_verdict is None:
            raise TaskError(
                f"评审阶段 {stage.get('id')} 缺少 verdict：在 review-handoff.md 写明结论"
            )
        if stage_verdict == "NEEDS_REWORK":
            _, summary_missing = _read_rework_summary(bundle)
            if summary_missing:
                raise TaskError(
                    "review-handoff.md 结论 NEEDS_REWORK 时必须包含 rework_summary "
                    "人话说明：reason/risk/impact/expectation；当前缺少 "
                    + ", ".join(summary_missing)
                )
    else:
        handoff_path = _process_file(
            project_path, bundle, task_id, handoff, "handoff.md", "handoffs"
        )
        if not handoff_path.is_file() or not handoff_path.read_text(
            encoding="utf-8"
        ).strip():
            raise TaskError(f"缺少有效交接文件: {handoff_path}")
        if data.get("dev_record") == "required":
            dev_path = _process_file(
                project_path, bundle, task_id, dev_record, "dev-record.md", "dev-records"
            )
            if not dev_path.is_file() or not dev_path.read_text(
                encoding="utf-8"
            ).strip():
                raise TaskError(f"缺少开发记录: {dev_path}")
    is_blocked = False
    if not readonly:
        is_blocked = (
            bool(blocked) if blocked is not None else _handoff_blocked(handoff_path)
        )
    stage_view = dict(data)
    stage_view["allowed_paths"] = _stage_allowed_paths(stage)
    owned: list[str] | None = None
    attributed: dict[str, str] = {}
    violations: list[str] = []
    if stage_kind in PIPELINE_IMPLEMENT_KINDS:
        snapshot_context: dict[str, Any] = {}
        owned, attributed, violations = _partition_changes(
            contract, project_path, stage_view, bundle, exclude, context=snapshot_context
        )
        snapshot_warnings = [
            str(item) for item in snapshot_context.get("warnings") or [] if str(item)
        ]
        if snapshot_warnings:
            data["snapshot_warnings"] = snapshot_warnings[:10]
            ledger_append(
                contract,
                {
                    "event": "task.snapshot.warning",
                    "task": task_id,
                    "stage": stage.get("id"),
                    "warnings": snapshot_warnings[:10],
                },
            )
        if violations and not is_blocked:
            raise TaskError(
                "变更超出阶段 allowed_paths/forbidden，拒绝提交：\n  - "
                + "\n  - ".join(violations)
            )
        if attributed:
            ownership = bundle / "evidence" / "ownership.json"
            ownership.parent.mkdir(parents=True, exist_ok=True)
            ownership.write_text(
                json.dumps(
                    {
                        "task": task_id,
                        "stage": stage.get("id"),
                        "isolated_from": attributed,
                        "owned": owned or [],
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        evidence_paths = _task_diff_paths(project_path, stage_view, contract)
        _capture_diff(
            project_path, bundle / "evidence" / "diff.patch", paths=evidence_paths
        )
        _record_submitted_files(
            bundle, task_id, Path(snapshot_context.get("root") or project_path), owned
        )
    if is_blocked:
        stage["status"] = "blocked"
        stage["blocked_at"] = _now()
        stage["verdict"] = "BLOCKED"
        data["status"] = "blocked"
        data["submitted_at"] = _now()
        if actor:
            data["implemented_by"] = actor
        data["implemented_session_id"] = roles.current_session_id()
        data["next_owner"] = "manager"
        data["lease"] = None
        _save(path, data)
        ledger_append(
            contract,
            {
                "event": "stage.submitted",
                "task": task_id,
                "stage": stage.get("id"),
                "kind": stage.get("kind"),
                "round": stage.get("round"),
                "blocked": True,
                "from": "in_progress",
                "to": "blocked",
            },
        )
        ledger_append(
            contract,
            {
                "event": "task.blocked",
                "task": task_id,
                "stage": stage.get("id"),
                "next_owner": "manager",
                "from": "in_progress",
                "to": "blocked",
                "violations": violations,
                "isolated": attributed,
            },
        )
        refresh_current(contract)
        return data
    stage["status"] = "submitted"
    stage["submitted_at"] = _now()
    if readonly:
        stage["verdict"] = stage_verdict
    data["status"] = "submitted"
    data["submitted_at"] = _now()
    data["next_owner"] = "manager"
    data["lease"] = None
    if actor:
        if readonly:
            data["reviewed_by"] = actor
            data["reviewed_session_id"] = roles.current_session_id()
        else:
            data["implemented_by"] = actor
            data["implemented_session_id"] = roles.current_session_id()
    data["evidence_summary"] = _evidence_summary(bundle)
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "stage.submitted",
            "task": task_id,
            "stage": stage.get("id"),
            "kind": stage.get("kind"),
            "round": stage.get("round"),
            "verdict": stage.get("verdict"),
            "evidence_digest": _evidence_digest(bundle),
            "evidence_tree_digest": data["evidence_summary"]["tree_digest"],
            "from": "in_progress",
            "to": "submitted",
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.submit",
            "task": task_id,
            "stage": stage.get("id"),
            "next_owner": "manager",
            "from": "in_progress",
            "to": "submitted",
            "evidence_digest": _evidence_digest(bundle),
            "evidence_tree_digest": data["evidence_summary"]["tree_digest"],
        },
    )
    refresh_current(contract)
    return data


def _stage_rework_target(
    pipeline: dict[str, Any], stage: dict[str, Any]
) -> dict[str, Any] | None:
    """NEEDS_REWORK 回退目标：当前阶段之前最近的实现类阶段。"""
    for item in reversed(_stage_before(pipeline, stage)):
        if str(item.get("kind") or "") in PIPELINE_IMPLEMENT_KINDS:
            return item
    return None


def _mark_task_fixes(contract: Path, data: dict[str, Any], task_id: str) -> None:
    """0138：fix 任务验收时推进关联 BUG 并写 fix_owner/fix_session（INV-3）。

    归属来源：任务提交时记录的 implemented_by / implemented_session_id
    （来自阶段/任务 lease.session_id）。缺失时不得自动 mark_fixed
    （verification BUG 缺 fix_owner 无法由 viewer 复验），只写 ledger
    供 manager 处置。
    """
    fix_owner = str(data.get("implemented_by") or "").strip() or None
    fix_session = str(data.get("implemented_session_id") or "").strip() or None
    for raw_id in data.get("fixes") or []:
        bug_id = str(raw_id or "").strip()
        if not bug_id:
            continue
        if not fix_owner and not fix_session:
            ledger_append(
                contract,
                {
                    "event": "bug.fixed.skipped",
                    "bug": bug_id,
                    "task": task_id,
                    "reason": (
                        "缺少 implemented_by/implemented_session_id；"
                        "INV-3 不得自动 mark_fixed"
                    ),
                },
            )
            continue
        bug.mark_fixed(
            contract,
            bug_id,
            task_id,
            fix_owner=fix_owner,
            fix_session=fix_session,
        )


def _accept_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    verdict: str = "PASS",
    note: str | None = None,
    user_approved_by: str | None = None,
) -> dict[str, Any]:
    """接受当前阶段：推进下一阶段或完成链；NEEDS_REWORK 回到实现阶段 round+1。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 accept: " + "；".join(pipeline_errors))
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段")
    if str(data.get("status")) != "submitted" or str(stage.get("status")) != "submitted":
        raise TaskError(
            f"任务 {task_id} 状态 {data.get('status')} / 阶段 "
            f"{stage.get('status')} 不能 accept"
        )
    if verdict not in {"PASS", "PASS_WITH_RISK", "NEEDS_REWORK", "BLOCKED"}:
        raise TaskError("verdict 非法")
    readonly = _stage_readonly(stage)
    if readonly:
        recorded = _read_review_verdict(path.parent)
        if recorded is None:
            raise TaskError("评审阶段缺少 verdict：在 review-handoff.md 写明结论")
        if recorded != verdict:
            raise TaskError(
                f"评审文件结论为 {recorded}，与 accept verdict {verdict} 不一致"
            )
    if verdict == "NEEDS_REWORK":
        target = _stage_rework_target(pipeline, stage)
        if target is None:
            raise TaskError(
                "NEEDS_REWORK 没有可回退的实现阶段；阶段 gate 不能替代任务 acceptance，"
                "manager 应 reject/开新卡处理"
            )
        scope = _read_rework_scope(path.parent)
        items = scope.get("items") or []
        stage["status"] = "failed"
        stage["verdict"] = "NEEDS_REWORK"
        stage["accepted_at"] = _now()
        target_id = str(target.get("id"))
        target_round = int(target.get("round") or 0) + 1
        target["status"] = "ready"
        target["round"] = target_round
        target["verdict"] = None
        target["lease"] = None
        pipeline["current_stage"] = target_id
        rework_count = int(data.get("rework_count") or 0) + 1
        data["rework_count"] = rework_count
        rounds = list(pipeline.get("rounds") or [])
        rounds.append(
            {
                "stage": stage.get("id"),
                "round": target_round,
                "verdict": "NEEDS_REWORK",
                "items": items,
                "at": _now(),
            }
        )
        pipeline["rounds"] = rounds
        data["rework"] = {
            "review_task": None,
            "review_verdict": "NEEDS_REWORK",
            "review_status": "accepted",
            "stage": stage.get("id"),
            "target_stage": target_id,
            "scope": scope.get("scope"),
            "requires": scope.get("requires") or [],
            "items": items,
            "allowed_paths": _stage_allowed_paths(target),
            "decision": "auto",
            "auto": True,
            "reason": None,
            "rework_count": rework_count,
            "opened_at": _now(),
            "notify": ["manager"],
        }
        escalated = rework_count >= 3
        if escalated:
            data["status"] = "blocked"
            data["next_owner"] = "manager"
            data["rework"]["escalated"] = True
            data["rework"]["reason"] = (
                f"第 {rework_count} 次 NEEDS_REWORK：停止自动循环，升级 manager/user；"
                "需输出轮次摘要/根因假设/选项，人工决定前不再自动推进"
            )
        else:
            data["status"] = "rework"
            data["next_owner"] = _stage_executor(target)
        data["lease"] = None
        _save(path, data)
        ledger_append(
            contract,
            {
                "event": "stage.verdict",
                "task": task_id,
                "stage": stage.get("id"),
                "round": stage.get("round"),
                "verdict": "NEEDS_REWORK",
                "from": "submitted",
                "to": "failed",
            },
        )
        ledger_append(
            contract,
            {
                "event": "stage.rework",
                "task": task_id,
                "stage": stage.get("id"),
                "target_stage": target_id,
                "round": target_round,
                "items": items,
                "rework_count": rework_count,
                "escalated": escalated,
                "next_owner": data.get("next_owner"),
                "from": "submitted",
                "to": "blocked" if escalated else "ready",
            },
        )
        ledger_append(
            contract,
            {
                "event": "stage.reset",
                "task": task_id,
                "stage": target_id,
                "round": target_round,
                "reason": "review NEEDS_REWORK 回退实现阶段",
                "from": "passed",
                "to": "blocked" if escalated else "ready",
            },
        )
        ledger_append(
            contract,
            {
                "event": "task.rework.open",
                "task": task_id,
                "stage": target_id,
                "review_task": None,
                "decision": "auto",
                "items": items,
                "rework_count": rework_count,
                "escalated": escalated,
                "notify": ["manager"],
                "from": "submitted",
                "to": data.get("status"),
            },
        )
        if escalated:
            ledger_append(
                contract,
                {
                    "event": "review.rework.escalate",
                    "task": task_id,
                    "stage": stage.get("id"),
                    "rework_count": rework_count,
                    "rounds": rounds,
                    "next_owner": "manager",
                    "notify": ["manager", "user"],
                },
            )
        refresh_current(contract)
        return data
    if verdict == "BLOCKED":
        stage["status"] = "blocked"
        stage["verdict"] = "BLOCKED"
        stage["accepted_at"] = _now()
        data["status"] = "blocked"
        data["next_owner"] = "manager"
        data["lease"] = None
        _save(path, data)
        ledger_append(
            contract,
            {
                "event": "stage.verdict",
                "task": task_id,
                "stage": stage.get("id"),
                "round": stage.get("round"),
                "verdict": "BLOCKED",
                "from": "submitted",
                "to": "blocked",
            },
        )
        ledger_append(
            contract,
            {"event": "task.blocked", "task": task_id, "stage": stage.get("id"),
             "next_owner": "manager", "from": "submitted", "to": "blocked"},
        )
        refresh_current(contract)
        return data
    task_acceptance = [
        item for item in data.get("acceptance") or [] if isinstance(item, dict)
    ]
    following_stages = _stage_after(pipeline, stage)
    if not following_stages and not task_acceptance:
        raise TaskError(
            "链完成验收必须基于任务 acceptance（阶段 gate 不是新 acceptance）；"
            "请先在任务卡补全 acceptance，不得由阶段 gate 冒充验收（INV-3）"
        )
    stage["status"] = "passed"
    stage["verdict"] = verdict
    stage["accepted_at"] = _now()
    stage["acceptance_note"] = note
    if following_stages:
        following = following_stages[0]
        if str(following.get("status")) not in {"planned", "skipped", "failed"}:
            raise TaskError(
                f"下一阶段 {following.get('id')} 状态为 {following.get('status')}，"
                "拒绝推进（阶段状态被篡改或未按顺序推进，fail-closed）"
            )
        # failed 是上一轮返工痕迹：返工后重新打开为 ready（round 保留）。
        following["status"] = "ready"
        following["verdict"] = None
        following["lease"] = None
        following["submitted_at"] = None
        pipeline["current_stage"] = following.get("id")
        data["status"] = "in_progress"
        data["next_owner"] = _stage_executor(following)
        data["lease"] = None
        _save(path, data)
        # M3：阶段间 in_progress（当前阶段 ready、无任务 lease）合法；补
        # task.* 事件，避免 state reconcile 把 task.submit 与 in_progress 误对账。
        ledger_append(
            contract,
            {
                "event": "task.advance",
                "task": task_id,
                "stage": following.get("id"),
                "next_owner": data.get("next_owner"),
                "from": "submitted",
                "to": "in_progress",
            },
        )
        ledger_append(
            contract,
            {
                "event": "stage.verdict",
                "task": task_id,
                "stage": stage.get("id"),
                "round": stage.get("round"),
                "verdict": verdict,
                "next_stage": following.get("id"),
                "next_owner": data.get("next_owner"),
                "from": "submitted",
                "to": "passed",
            },
        )
        refresh_current(contract)
        return data
    risk_level = str((data.get("risk") or {}).get("level"))
    if risk_level == "critical" and not user_approved_by:
        raise TaskError("critical 任务需要用户验收：--user-approved-by <用户/记录>")
    if user_approved_by:
        data["user_approved_by"] = user_approved_by
        data["user_approved_at"] = _now()
    data["status"] = "accepted"
    data["next_owner"] = "manager"
    data["accepted_at"] = _now()
    data["acceptance_note"] = note
    data["acceptance_verdict"] = verdict
    _save(path, data)
    _mark_task_fixes(contract, data, task_id)
    ledger_append(
        contract,
        {
            "event": "stage.verdict",
            "task": task_id,
            "stage": stage.get("id"),
            "round": stage.get("round"),
            "verdict": verdict,
            "from": "submitted",
            "to": "passed",
        },
    )
    ledger_append(
        contract,
        {
            "event": "pipeline.accepted",
            "task": task_id,
            "template": pipeline.get("template"),
            "verdict": verdict,
            "stages": len(_pipeline_stages(pipeline)),
            "from": "submitted",
            "to": "accepted",
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.accept",
            "task": task_id,
            "verdict": verdict,
            "stage": stage.get("id"),
            "fixes": data.get("fixes") or [],
            "from": "submitted",
            "to": "accepted",
        },
    )
    refresh_current(contract)
    return data


def _rework_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    owner: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """开始阶段返工：仅 review NEEDS_REWORK 后的目标实现阶段。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 rework: " + "；".join(pipeline_errors))
    status = str(data.get("status") or "")
    if status == "rejected":
        raise TaskError(
            f"任务 {task_id} 状态 rejected：worker 不得自行 rework；"
            "pipeline 任务由 manager 在阶段流程内裁决（mf task start/accept/release）",
            3,
        )
    if status != "rework":
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不能 rework；"
            "阶段返工仅在 review NEEDS_REWORK 自动回流后使用"
        )
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段")
    stage_status = str(stage.get("status") or "")
    if stage_status not in {"ready", "failed"}:
        raise TaskError(
            f"阶段 {stage.get('id')} 状态 {stage_status} 不能 rework；"
            "返工目标阶段必须 ready（accept NEEDS_REWORK 已回退）"
        )
    if str(stage.get("kind") or "") not in PIPELINE_IMPLEMENT_KINDS:
        raise TaskError(
            f"阶段 {stage.get('id')} kind={stage.get('kind')} 不是实现阶段；"
            "NEEDS_REWORK 只能回到实现/修复阶段"
        )
    _stage_actor_allowed(task_id, data, stage)
    _task_project_identity_guard(project, contract, action="rework")
    # 0146/A2：返工同样要求路径字段可在本机解析（legacy 回退只写 ledger）。
    path_errors = task_path_errors(contract, data)
    if path_errors:
        raise TaskError(
            "任务路径字段无法在本机解析，拒绝 rework: " + "；".join(path_errors)
        )
    _record_path_fallback(contract, data, path)
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
    _attach_prerequisite_verify_inputs(contract, data)
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    _save_worktree_snapshot(
        project_path, path.parent / "evidence" / "worktree-start.json", exclude
    )
    executor = _stage_executor(stage)
    lease = _new_lease(owner or executor, task_id, str(data.get("wave") or "W1"))
    previous_lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
    if not previous_lease:
        stage_lease = stage.get("lease")
        previous_lease = stage_lease if isinstance(stage_lease, dict) else {}
    _reset_heartbeat_for_rework(
        contract,
        data,
        bundle=path.parent,
        previous_lease=previous_lease,
        new_lease=lease,
    )
    previous = data.get("status")
    stage["status"] = "in_progress"
    stage["lease"] = lease
    stage["started_at"] = _now()
    data["status"] = "in_progress"
    data["next_owner"] = executor
    data["started_at"] = _now()
    data["lease"] = lease
    rework = data.get("rework") if isinstance(data.get("rework"), dict) else {}
    rework.update(
        {
            "started_at": _now(),
            "lease": lease.get("expires_at"),
            "lease_owner": lease.get("owner"),
            "note": note or rework.get("note"),
        }
    )
    data["rework"] = rework
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "stage.started",
            "task": task_id,
            "stage": stage.get("id"),
            "kind": stage.get("kind"),
            "round": stage.get("round"),
            "rework": True,
            "session_id": lease.get("session_id"),
            "lease": lease.get("expires_at"),
            "from": stage_status,
            "to": "in_progress",
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.rework",
            "task": task_id,
            "stage": stage.get("id"),
            "review_task": None,
            "items": rework.get("items") or [],
            "allowed_paths": _stage_allowed_paths(stage),
            "lease": lease.get("expires_at"),
            "lease_owner": lease.get("owner"),
            "notify": ["manager"],
            "from": previous,
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


def _release_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    reason: str = "lease 释放",
    force: bool = False,
) -> dict[str, Any]:
    """释放当前阶段 lease 并回到 ready（manager 回收/裁决）。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 release: " + "；".join(pipeline_errors))
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段")
    status = str(data.get("status") or "")
    if status not in {"ready", "rejected", "in_progress", "blocked"}:
        raise TaskError(f"任务 {task_id} 当前状态 {status} 不能 release")
    stage_status = str(stage.get("status") or "")
    if stage_status == "submitted":
        raise TaskError(
            f"阶段 {stage.get('id')} 已提交；先 accept 或由 manager reject/withdraw"
        )
    if status == "in_progress" and not _lease_expired(data) and not force:
        raise TaskError(f"任务 {task_id} lease 未过期；manager 回收需 --force")
    previous = status
    previous_stage = stage_status
    stage["status"] = "ready"
    stage["lease"] = None
    data["status"] = "ready"
    data["next_owner"] = _stage_executor(stage)
    data["lease"] = None
    data["release_reason"] = reason
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "stage.reset",
            "task": task_id,
            "stage": stage.get("id"),
            "reason": reason,
            "from": previous_stage,
            "to": "ready",
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.release",
            "task": task_id,
            "stage": stage.get("id"),
            "reason": reason,
            "from": previous,
            "to": "ready",
        },
    )
    refresh_current(contract)
    return data


def _withdraw_pipeline_stage(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    reason: str,
    owner: str | None = None,
) -> dict[str, Any]:
    """撤回当前 submitted 阶段（下游阶段未开始时）；回到 in_progress。"""
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    if pipeline is None:
        raise TaskError(f"任务 {task_id} 没有 pipeline")
    pipeline_errors = _pipeline_errors(data)
    if pipeline_errors:
        raise TaskError("pipeline 校验失败，拒绝 withdraw: " + "；".join(pipeline_errors))
    if not str(reason or "").strip():
        raise TaskError("withdraw 必须提供 --reason")
    stage = _current_stage(pipeline)
    if stage is None:
        raise TaskError(f"任务 {task_id} pipeline 缺少当前阶段")
    if str(data.get("status")) != "submitted" or str(stage.get("status")) != "submitted":
        raise TaskError(
            f"任务 {task_id} 状态 {data.get('status')} / 阶段 "
            f"{stage.get('status')} 不能 withdraw；只有 submitted 且下游未处理时可撤回"
        )
    for item in _stage_after(pipeline, stage):
        if str(item.get("status")) not in {"planned", "skipped"}:
            raise TaskError(
                f"下游阶段 {item.get('id')} 已开始（{item.get('status')}），不得 withdraw"
            )
    executor = _stage_executor(stage)
    role = _actor_role()
    if role not in {executor, "maintainer"}:
        raise TaskError(f"阶段 {stage.get('id')} 执行者是 {executor}；{role} 不得撤回")
    actor = str(owner or os.environ.get("MF_WORKER_ID") or "").strip() or None
    if role != "maintainer":
        # M2：withdraw 按阶段类型取提交者（review/verify=reviewed_*，
        # 实现=implemented_*）；会话必须一致，缺失 fail-closed。
        if _stage_readonly(stage):
            expected_session = str(data.get("reviewed_session_id") or "").strip()
            expected_owner = str(data.get("reviewed_by") or "").strip()
        else:
            expected_session = str(data.get("implemented_session_id") or "").strip()
            expected_owner = str(data.get("implemented_by") or "").strip()
        if not expected_session:
            fallback_session, fallback_owner = _stage_identity_session(stage)
            expected_session = fallback_session
            expected_owner = expected_owner or fallback_owner
        if not expected_session:
            raise TaskError(
                f"阶段 {stage.get('id')} 未记录提交会话（fail-closed），不能 withdraw；"
                "请由阶段执行者会话提交，或由 manager 裁决"
            )
        actual_session = roles.current_session_id()
        if not actual_session:
            raise TaskError("withdraw 缺少当前 session_id（fail-closed）", 3)
        if actual_session != expected_session:
            raise TaskError(
                f"阶段 {stage.get('id')} 由会话 {expected_session} 提交；"
                f"当前会话 {actual_session} 不得代撤回"
            )
        if expected_owner and actor and actor != expected_owner:
            raise TaskError(
                f"阶段 {stage.get('id')} 由 {expected_owner} 提交；{actor} 不得代撤回"
            )
    previous_stage = str(stage.get("status"))
    lease = _new_lease(owner or executor, task_id, str(data.get("wave") or "W1"))
    count = int(data.get("withdraw_count") or 0) + 1
    withdrawals = data.get("withdrawals")
    withdrawals = list(withdrawals) if isinstance(withdrawals, list) else []
    withdrawals.append({"reason": str(reason).strip(), "at": _now(), "by": role, "count": count})
    stage["status"] = "in_progress"
    stage["lease"] = lease
    stage["submitted_at"] = None
    stage["verdict"] = None
    data["status"] = "in_progress"
    data["next_owner"] = executor
    data["withdraw_count"] = count
    data["withdrawals"] = withdrawals
    data["withdrawn_at"] = _now()
    data["lease"] = lease
    data["started_at"] = _now()
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "stage.reset",
            "task": task_id,
            "stage": stage.get("id"),
            "reason": str(reason).strip(),
            "from": previous_stage,
            "to": "in_progress",
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.withdraw",
            "task": task_id,
            "stage": stage.get("id"),
            "reason": str(reason).strip(),
            "withdraw_count": count,
            "lease": lease.get("expires_at"),
            "from": "submitted",
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


def start_task(
    project: str | Path,
    task_id: str,
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    if _pipeline_of(data) is not None:
        return _start_pipeline_stage(project, task_id, path, data, owner=owner)
    _ensure_task_actor(task_id, data)
    _task_project_identity_guard(project, resolve_contract(project), action="start")
    # 0146/A2：路径字段必须能在本机解析；legacy 绝对路径按注册回退并写 ledger。
    _path_contract = resolve_contract(project)
    path_errors = task_path_errors(_path_contract, data)
    if path_errors:
        raise TaskError(
            "任务路径字段无法在本机解析，拒绝 start: " + "；".join(path_errors)
        )
    _record_path_fallback(_path_contract, data, path)
    # F3/0142：verify evidence 基座逃逸在 start 同样 fail-closed（与 create/validate
    # 一致）；acceptance.target 一并纳入口径。
    evidence_base_errors = _verify_evidence_base_errors(data)
    if evidence_base_errors:
        raise TaskError(
            "verify evidence 基座校验失败，拒绝 start: "
            + "；".join(evidence_base_errors)
        )
    # MFP-0123：fix/implement 任务卡就绪门禁；不静默 start 必然 BLOCKED 的卡。
    readiness_errors = task_readiness_errors(resolve_contract(project), data)
    if readiness_errors:
        raise TaskError(
            "任务卡未就绪，拒绝 start: "
            + "；".join(readiness_errors)
            + "；先 mf task validate 并补全（MFP-0123）"
        )
    inputs_warnings = task_inputs_warnings(resolve_contract(project), data)
    if inputs_warnings:
        raise TaskError(
            "inputs 声明但不可读，拒绝 start: "
            + "；".join(inputs_warnings)
            + "；先修正 inputs 或创建文件（MFP-0123）"
        )
    spec_start_warnings: list[str] = []
    if data.get("kind") != "review":
        # T033 A3：安全类任务缺威胁模型/负向矩阵不得进入实施。
        security_errors = task_security_errors(data)
        if security_errors:
            raise TaskError(
                "安全类任务缺少必要字段，拒绝 start（先 mf task validate）: "
                + "；".join(security_errors)
            )
        # WIDP：IT 必须引用 accepted SP；R3+ 缺省 spec_package 拒绝启动。
        number = widp.roadmap_number(str(data.get("roadmap") or ""))
        spec_issues = widp.dispatch_issues(
            resolve_contract(project),
            data,
            require_missing=number is not None and number >= 3,
        )
        if spec_issues["errors"]:
            raise TaskError(
                "SP→IT 派发校验失败，拒绝 start: " + "；".join(spec_issues["errors"])
            )
        spec_start_warnings = list(spec_issues["warnings"])
    status = data.get("status")
    stale_event: dict[str, Any] | None = None
    if status in {"rework", "rejected"}:
        needs_rework, _, _ = _needs_rework_link(project, data)
        if needs_rework:
            raise TaskError(
                f"任务 {task_id} 的关联 review 结论为 NEEDS_REWORK；"
                f"请用 mf task rework {task_id} 开始返工"
            )
        if status == "rework" or data.get("review_verdict") or isinstance(
            data.get("rework"), dict
        ):
            # R2：旧卡或中途 reject 可能残留 NEEDS_REWORK；以关联 review 当前状态为准，
            # 清理陈旧 verdict，避免 start/rework 双拒绝。
            previous = status
            if status == "rework":
                data["status"] = "rejected"
            data["next_owner"] = str(
                data.get("executor_role") or data.get("owner_role") or "worker"
            )
            data["lease"] = None
            reason = "关联 review 已不在 NEEDS_REWORK；start 清理陈旧 verdict"
            _clear_stale_rework(data, reason)
            status = str(data["status"])
            stale_event = {
                "event": "task.rework.stale",
                "task": task_id,
                "review_task": data.get("reviewed_by_task"),
                "reason": reason,
                "from": previous,
                "to": status,
            }
    if status == "in_progress" and not _lease_expired(data):
        lease = data.get("lease") or {}
        raise TaskError(f"任务 {task_id} 已被占用（lease 到 {lease.get('expires_at')}）")
    if status == "draft":
        # MFP-0130：review 卡 draft 允许评审者显式启动（目标须 submitted，
        # 由下方 review 分支校验）；不自动推进，其他 kind 仍不可启动。
        if data.get("kind") != "review" or not data.get("reviews"):
            raise TaskError(
                f"任务 {task_id} 状态 draft（草稿）；只有关联被评审任务的 review 卡"
                "可被评审者显式 start，其他任务需 manager 补全后激活"
            )
    elif status not in {"ready", "rejected", "in_progress"}:
        raise TaskError(f"任务 {task_id} 当前状态 {status} 不能 start")
    if data.get("kind") == "review" and data.get("reviews"):
        _, target = load_task(project, str(data["reviews"]))
        if target.get("status") != "submitted":
            raise TaskError(f"被评审任务 {data['reviews']} 尚未 submitted")
        expected = reviewer_role(target)
        actor_role = _actor_role()
        if actor_role != expected:
            raise TaskError(
                f"评审角色错误：{target.get('kind')} 任务 {data['reviews']} 的评审执行者应为 "
                f"{expected}，当前角色 {actor_role}；设计文档/规格评审=manager，"
                "实现/verify 评审=未参与实现的独立 worker"
            )
        if expected in {"worker", "manager"}:
            # R3-P4-T056（T051 R4）：manager 设计评审同样不得与作者/实现者
            # 同一会话或同一 owner（禁止自审）；/clear 不改变 session_id。
            independence_errors = _review_independence_errors(
                target, owner=owner, session_id=roles.current_session_id()
            )
            if independence_errors:
                raise TaskError("；".join(independence_errors))
        contract = resolve_contract(project)
        review = data.get("review") if isinstance(data.get("review"), dict) else {}
        current_scope = review.get("scope")
        if isinstance(current_scope, str):
            current_scope = [current_scope]
        inherited = list(current_scope or [])
        inherited.extend(
            str(item) for item in target.get("allowed_paths") or []
        )
        # F4/0129：评审读取继承目标 must_read（inputs）与 review_scope，只读；
        # 写入仍为空（review 任务 allowed_paths 为空，submit 只校验评审文件）。
        input_records = _review_input_records(contract, target)
        inherited.extend(_record_paths(input_records))
        review["scope"] = list(dict.fromkeys(item for item in inherited if item))
        review["inputs"] = input_records
        review["scope_inherited_from"] = str(data.get("reviews") or "")
        identity = _review_identity(owner)
        review["independence"] = {
            "reviewer_role": expected,
            "owner": identity["owner"],
            "session_id": identity["session_id"],
            "implemented_by": target.get("implemented_by"),
            "implemented_session_id": target.get("implemented_session_id"),
            "checked_at": _now(),
        }
        data["review"] = review
        # T051 R2：记录本轮 review 文件基线；submit 时校验本轮已更新。
        data["review_baseline"] = _review_files_baseline(path.parent)
        if expected == "manager":
            # 设计评审由 manager 执行；记录 manager 身份供审计
            data["reviewed_by"] = identity["owner"] or "manager"
    if data.get("kind") == "verify":
        # F4/本地 0005：verify 任务只读继承被验证对象（verifies）与验收命令
        # 引用路径；写仍只允许 evidence/** 与任务 allowed_paths。
        contract = resolve_contract(project)
        verify_records = verify_scope_records(contract, data)
        data["verify_scope"] = verify_records
        review = data.get("review") if isinstance(data.get("review"), dict) else {}
        scope_items = review.get("scope")
        if isinstance(scope_items, str):
            scope_items = [scope_items]
        merged = list(scope_items or [])
        merged.extend(_record_paths(verify_records))
        review["scope"] = list(dict.fromkeys(item for item in merged if item))
        data["review"] = review
        independence_errors = _verify_independence_errors(
            contract,
            data,
            owner=owner,
            session_id=roles.current_session_id(),
        )
        if independence_errors:
            raise TaskError("；".join(independence_errors), 3)
    contract = resolve_contract(project)
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
    _attach_prerequisite_verify_inputs(contract, data)
    if spec_start_warnings:
        data["spec_package_warnings"] = spec_start_warnings
        ledger_append(
            contract,
            {
                "event": "task.spec_package.warning",
                "task": task_id,
                "spec_package": data.get("spec_package"),
                "warnings": spec_start_warnings,
            },
        )
    if stale_event is not None:
        ledger_append(contract, stale_event)
    if data.get("kind") != "review":
        project_path = Path(project).expanduser().resolve()
        exclude = contract if contract.is_relative_to(project_path) else None
        _save_worktree_snapshot(
            project_path,
            path.parent / "evidence" / "worktree-start.json",
            exclude,
        )
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    data["status"] = "in_progress"
    data["next_owner"] = executor
    data["started_at"] = _now()
    lease = _new_lease(owner or executor, task_id, str(data.get("wave") or "W1"))
    data["lease"] = lease
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "task.start",
            "task": task_id,
            "lease": lease["expires_at"],
            "owner": lease["owner"],
            "branch": data.get("branch"),
            "base_commit": data.get("base_commit"),
            "from": status,
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


CHECK_TOOL_PROGRAMS = {"pytest", "ruff", "py.test", "pytest.exe"}
CHECK_SHELL_META_RE = re.compile(r"&&|\|\||[;|<>]|`|\$\(|\n|\r|&>")
CHECK_LOG_TAIL_BYTES = 20000
# MFP-0137：acceptance 链（`cmd1 && cmd2` / `cmd1; cmd2`）按段匹配，
# 由用户逐段用 mf task check 执行；整串仍拒绝 shell 透传。
CHECK_CHAIN_RE = re.compile(r"\s*(?:&&|;)\s*")
# docs/doctor 只读段：只允许已证明只读的子命令与选项。
CHECK_MF_READONLY_OPTIONS: dict[tuple[str, ...], set[str]] = {
    ("docs", "check"): {"--project-dir", "--roadmap", "--json"},
    ("doctor",): {"--path", "--scope", "--json", "--global"},
}


def _check_command_parts(command: Any) -> list[str]:
    if isinstance(command, str):
        text = command.strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError as exc:
            # MFP-0137：非法引号/转义给出明确错误，不向上抛 ValueError/traceback。
            raise TaskError(
                f"check 命令解析失败（引号/转义非法）: {exc}", 3
            ) from exc
    return [str(item) for item in command or [] if str(item)]


def _check_readonly_mf(parts: list[str]) -> bool:
    """Bash 不可 shell 透传；这里只识别已证明只读的 mf docs check / mf doctor。"""
    if not parts or Path(parts[0]).name != "mf":
        return False
    rest = parts[1:]
    if len(rest) >= 2 and rest[0] == "docs" and rest[1] == "check":
        command_key = ("docs", "check")
        options = rest[2:]
    elif rest and rest[0] == "doctor":
        command_key = ("doctor",)
        options = rest[1:]
    else:
        return False
    allowed = CHECK_MF_READONLY_OPTIONS[command_key]
    for item in options:
        if not item.startswith("-"):
            continue
        name = item.split("=", 1)[0]
        if name not in allowed:
            return False
    return True


def _check_program_allowed(parts: list[str]) -> bool:
    if not parts:
        return False
    if _check_readonly_mf(parts):
        return True
    program = Path(parts[0]).name
    if program in CHECK_TOOL_PROGRAMS:
        return True
    if program == "uv" and len(parts) >= 3 and parts[1] == "run":
        remaining = [Path(item).name for item in parts[2:] if not item.startswith("-")]
        if remaining and remaining[0] in CHECK_TOOL_PROGRAMS:
            return True
        if remaining and remaining[0] == "python":
            return "-m" in parts and any(
                Path(item).name in CHECK_TOOL_PROGRAMS for item in parts
            )
    if re.fullmatch(r"python[0-9.]*", program) and "-m" in parts:
        index = parts.index("-m")
        if index + 1 < len(parts) and Path(parts[index + 1]).name in CHECK_TOOL_PROGRAMS:
            return True
    return False


def _acceptance_command_values(data: dict[str, Any]) -> list[str]:
    values: list[str] = []
    if data.get("verify"):
        values.append(str(data["verify"]))
    for item in data.get("acceptance") or []:
        if isinstance(item, dict) and item.get("command"):
            values.append(str(item["command"]))
    return values


def _acceptance_command_segments(raw: Any) -> list[str]:
    """acceptance/verify 命令按 `&&`/`;` 拆段（MFP-0137）；无链时返回原命令。"""
    text = str(raw or "").strip()
    if not text:
        return []
    return [segment.strip() for segment in CHECK_CHAIN_RE.split(text) if segment.strip()]


def _check_acceptance_match(parts: list[str], data: dict[str, Any]) -> bool:
    command = " ".join(parts).strip()
    for raw in _acceptance_command_values(data):
        for segment in _acceptance_command_segments(raw):
            try:
                normalized = " ".join(shlex.split(segment)).strip()
            except ValueError:
                normalized = segment.strip()
            if normalized and command == normalized:
                return True
    return False


def _check_scope_paths(
    contract: Path, data: dict[str, Any], pipeline: dict[str, Any] | None
) -> list[str]:
    scope: list[str] = []
    if pipeline is not None:
        stage = _current_stage(pipeline)
        if stage is not None:
            scope.extend(_stage_scope_paths(pipeline, stage))
    scope.extend(verify_scope_paths(contract, data))
    scope.extend(
        _record_paths(_contract_input_records(contract, data, source_prefix="task.inputs"))
    )
    return list(dict.fromkeys(item for item in scope if item))


def _check_command_path_tokens(parts: list[str], cwd: Path) -> list[str]:
    tokens: list[str] = []
    for item in parts[1:]:
        if item.startswith("-") or item in {"uv", "run", "python", "pytest", "ruff"}:
            continue
        token = item.split("::", 1)[0]
        if not token or token.startswith(("http://", "https://")):
            continue
        candidate = Path(cwd, token)
        if (
            "/" in token
            or token.startswith(".")
            or _REQUIRED_FILE_EXT_RE.search(token)
            or candidate.exists()
        ):
            tokens.append(token)
    return tokens


def _check_path_in_scope(token: str, scope: list[str], cwd: Path) -> bool:
    if _matches(token, scope, base=cwd):
        return True
    cleaned = token.replace("\\", "/").rstrip("/")
    for pattern in scope:
        raw = str(pattern).replace("\\", "/").strip().rstrip("/")
        if raw.endswith("/**"):
            raw = raw[:-3]
        if raw and (raw == cleaned or raw.startswith(cleaned + "/")):
            return True
    return False


def _append_read_log(contract: Path, record: dict[str, Any]) -> None:
    """受控执行命令审计（READ-LOG，和 guard/context 同一文件）。"""
    try:
        path = contract / "state" / "READ-LOG.ndjson"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": _now(), **record}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        return


def check_task(
    project: str | Path,
    task_id: str,
    command: Any,
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    """``mf task check``：verify 任务/阶段的受控执行通道（D2-8）。

    - 只接受 kind=verify（或当前 pipeline 阶段 kind=verify）的 in_progress 任务；
    - 命令必须是任务 acceptance/verify 命令，或 pytest/ruff/uv run 验证命令；
    - 非 exact acceptance 命令的路径参数必须落在 verify_scope 内；
    - 不经过 shell（拒绝操作符/重定向/替换），执行后写 evidence + READ-LOG；
    - 写边界不变：本命令只写任务 bundle evidence。
    """
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    contract = resolve_contract(project)
    pipeline = _pipeline_of(data)
    scope: list[str]
    if pipeline is not None:
        stage = _current_stage(pipeline)
        if stage is None or str(stage.get("kind") or "") != "verify":
            raise TaskError(
                "mf task check 只用于 pipeline verify 阶段；当前阶段不是 verify", 3
            )
        if (
            str(data.get("status")) != "in_progress"
            or str(stage.get("status")) != "in_progress"
        ):
            raise TaskError(
                f"任务/阶段未 in_progress（{data.get('status')}/"
                f"{stage.get('status')}）；先 mf task start",
                3,
            )
        _stage_actor_allowed(task_id, data, stage)
        identity_errors = _stage_identity_errors(
            task_id,
            stage,
            actor=owner or os.environ.get("MF_WORKER_ID"),
            session_id=roles.current_session_id(),
            action="执行 task check",
        )
        if identity_errors:
            raise TaskError("；".join(identity_errors), 3)
        scope = _check_scope_paths(contract, data, pipeline)
    else:
        if str(data.get("kind") or "") != "verify":
            raise TaskError("mf task check 只用于 verify 任务或 verify 阶段", 3)
        _ensure_task_actor(task_id, data)
        if str(data.get("status")) != "in_progress":
            raise TaskError(
                f"任务 {task_id} 当前状态 {data.get('status')} 不能执行 check；先 mf task start",
                3,
            )
        if _lease_expired(data):
            raise TaskError(f"任务 {task_id} lease 已失效；先 mf task start", 3)
        lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
        lease_session = str(lease.get("session_id") or "").strip()
        current_session = roles.current_session_id()
        if lease_session:
            if not current_session:
                raise TaskError("缺少当前 session_id（fail-closed）", 3)
            if current_session != lease_session:
                raise TaskError(
                    f"任务 {task_id} 由会话 {lease_session} 启动；"
                    f"当前会话 {current_session} 不得代执行 check",
                    3,
                )
        scope = _check_scope_paths(contract, data, None)

    parts = _check_command_parts(command)
    if not parts:
        raise TaskError("check 命令为空；用法: mf task check <id> -- <command>", 3)
    if any(CHECK_SHELL_META_RE.search(item) for item in parts):
        raise TaskError(
            "check 命令不接受 shell 操作符/重定向/命令替换（不做任意 shell 透传）", 3
        )
    acceptance_match = _check_acceptance_match(parts, data)
    readonly_mf = _check_readonly_mf(parts)
    if not acceptance_match and not _check_program_allowed(parts):
        raise TaskError(
            "check 只允许任务 acceptance/verify 命令或 pytest/ruff/uv run 验证命令；"
            "docs/doctor 只读段与越界命令按白名单处理（fail-closed）",
            3,
        )
    cwd = _task_project_path(contract, data)
    if not cwd.is_dir():
        raise TaskError(f"验证工作目录不存在: {cwd}", 3)
    if not acceptance_match and not readonly_mf:
        # docs/doctor 只读段读取 contract 元数据，不套 verify_scope 路径校验；
        # 写边界仍由 guard 负责（MFP-0137）。
        for token in _check_command_path_tokens(parts, cwd):
            if not _check_path_in_scope(token, scope, cwd):
                raise TaskError(
                    f"check 路径不在 verify_scope 内: {token}；"
                    "先由 manager 补 verify_scope/任务 allowed_paths",
                    3,
                )
    evidence_dir = path.parent / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    log_path = evidence_dir / f"check-{stamp}.log"
    try:
        result = subprocess.run(
            parts,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise TaskError(f"check 命令无法执行: {exc}", 3) from exc
    body = (
        "$ " + " ".join(parts) + f"\nexit={result.returncode}\n"
        "--- stdout ---\n" + (result.stdout or "") + "\n"
        "--- stderr ---\n" + (result.stderr or "") + "\n"
    )
    raw = body.encode("utf-8")
    if len(raw) > CHECK_LOG_TAIL_BYTES:
        body = "...（日志截断，保留尾部）\n" + raw[-CHECK_LOG_TAIL_BYTES:].decode(
            "utf-8", "ignore"
        )
    log_path.write_text(body, encoding="utf-8")
    summary = (result.stdout or result.stderr or "").strip().splitlines()
    summary_text = "\n".join(summary[-5:])[:1000]
    actor = _actor_role()
    _append_read_log(
        contract,
        {
            "event": "task.check",
            "actor": actor,
            "role": actor,
            "task": task_id,
            "tool": "mf task check",
            "decision": "allow" if result.returncode == 0 else "fail",
            "command": " ".join(parts)[:500],
            "exit_code": result.returncode,
            "path": str(log_path),
            "scope": scope[:20],
        },
    )
    ledger_append(
        contract,
        {
            "event": "task.check",
            "task": task_id,
            "command": " ".join(parts)[:500],
            "exit_code": result.returncode,
            "evidence": str(log_path),
        },
    )
    return {
        "task": task_id,
        "command": " ".join(parts),
        "exit_code": result.returncode,
        "evidence": str(log_path),
        "summary": summary_text,
        "acceptance_match": acceptance_match,
        "scope": scope,
    }


def rework_task(
    project: str | Path,
    task_id: str,
    *,
    owner: str | None = None,
    note: str | None = None,
    manager_decision: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    """开始 review NEEDS_REWORK 的返工（MFP-0015 E3；R3-P4-T074）。

    默认仅允许 status=rework（review NEEDS_REWORK 已自动回流）；rejected
    对 worker fail-closed，需 manager 用 ``--manager-decision --reason``
    显式裁决恢复（DP-R3-P4-1.3.5 §3.2 B）。worker 不得直接从 submitted 编辑/开始。
    """
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    status = str(data.get("status") or "")
    role = _actor_role()
    if manager_decision:
        if role not in {"manager", "maintainer"}:
            raise TaskError(
                f"--manager-decision 只允许 manager 使用（当前 {role}）；"
                "worker 只能对 status=rework 的任务执行 mf task rework",
                3,
            )
        if not str(reason or "").strip():
            raise TaskError(
                "--manager-decision 必须提供 --reason（写入 task.rework.override ledger）",
                3,
            )
        if status != "rejected":
            raise TaskError(
                f"任务 {task_id} 当前状态 {status}；"
                "--manager-decision 仅用于 rejected → rework 恢复",
                3,
            )
    if _pipeline_of(data) is not None:
        if manager_decision:
            raise TaskError(
                f"任务 {task_id} 是 pipeline 任务；rejected 恢复不支持 "
                "--manager-decision，请在阶段流程内由 manager 处理",
                3,
            )
        return _rework_pipeline_stage(
            project, task_id, path, data, owner=owner, note=note
        )
    if not manager_decision:
        _ensure_task_actor(task_id, data)
    _task_project_identity_guard(project, resolve_contract(project), action="rework")
    status = str(data.get("status"))
    if status == "submitted":
        raise TaskError(
            f"任务 {task_id} 处于 submitted；worker 不得直接开始；"
            "review 接受后 NEEDS_REWORK 会自动回流（所有风险级别）；"
            "若未自动回流，等 reviewer 补齐 rework_summary/范围声明，"
            "或由 manager 处理范围外事项"
        )
    if status not in {"rework", "rejected"}:
        raise TaskError(f"任务 {task_id} 当前状态 {status} 不能 rework")
    review_id = data.get("reviewed_by_task")
    if not review_id:
        raise TaskError(f"任务 {task_id} 没有关联 review 任务，不能走 rework；请用 mf task start")
    review_path, review_task = load_task(project, str(review_id))
    if not _review_task_needs_rework(review_task, review_path):
        raise TaskError(
            f"评审任务 {review_id} 当前状态 {review_task.get('status')}/"
            f"{review_task.get('review_verdict')}，不是 NEEDS_REWORK；"
            "请用 mf task start（会清理陈旧 verdict）或等待 review 裁决"
        )
    if status == "rejected" and not manager_decision:
        # DP-R3-P4-1.3.5 §3.2 B：review NEEDS_REWORK 的 rejected 任务只能由
        # manager 显式裁决恢复；worker 不得自行开始。
        raise TaskError(
            f"任务 {task_id} 状态 rejected：worker 不得自行 rework；"
            "需 manager 显式裁决后恢复（mf task rework "
            f"{task_id} --manager-decision --reason <原因>），"
            "或由 manager 另开 CHG/BUG/MFP/新卡",
            3,
        )
    contract = resolve_contract(project)
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
    # F1/0133：非 pipeline 返工与 start/pipeline rework 一致，刷新 depends_on
    # verify evidence 到 inputs/must_read（前置任务新增证据在返工时可见）。
    _attach_prerequisite_verify_inputs(contract, data)
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    _save_worktree_snapshot(
        project_path,
        path.parent / "evidence" / "worktree-start.json",
        exclude,
    )
    scope = _read_rework_scope(review_path.parent)
    if manager_decision and (
        scope.get("scope") != "in-scope" or not scope.get("items")
    ):
        # DP-R3-P4-1.3.5 §3.2 B.2：manager 恢复复用 review 范围门；
        # 范围外事项由 manager 另开 CHG/BUG/MFP/新卡，不在此恢复。
        raise TaskError(
            "manager 恢复 rejected 需 review-handoff 声明 rework_scope: in-scope "
            "并列出必须整改项；范围外事项另开 CHG/BUG/MFP/新卡",
            3,
        )
    summary, summary_missing = _read_rework_summary(review_path.parent)
    existing = data.get("rework") if isinstance(data.get("rework"), dict) else {}
    lease = _new_lease(
        owner or str(data.get("executor_role") or data.get("owner_role") or "worker"),
        task_id,
        str(data.get("wave") or "W1"),
    )
    _reset_heartbeat_for_rework(
        contract,
        data,
        bundle=path.parent,
        previous_lease=(
            data.get("lease") if isinstance(data.get("lease"), dict) else {}
        ),
        new_lease=lease,
    )
    items = existing.get("items") or scope.get("items") or []
    data["rework"] = {
        "review_task": str(review_id),
        "review_verdict": "NEEDS_REWORK",
        "review_status": review_task.get("status"),
        "scope": existing.get("scope") or scope.get("scope"),
        "requires": existing.get("requires") or scope.get("requires") or [],
        "items": items,
        "allowed_paths": list(data.get("allowed_paths") or []),
        "rework_summary": existing.get("rework_summary") or summary,
        "summary_missing": existing.get("summary_missing") or summary_missing,
        "decision": existing.get("decision") or "manager",
        "auto": bool(existing.get("auto")),
        "reason": existing.get("reason"),
        "opened_at": existing.get("opened_at") or _now(),
        "started_at": _now(),
        "lease": lease["expires_at"],
        "lease_owner": lease["owner"],
        "notify": ["manager"],
        "note": note or existing.get("note"),
    }
    if manager_decision:
        # 记录 manager 显式裁决（不改写历史 review；review 真值保持只读）。
        data["rework"]["override"] = {
            "by": role,
            "reason": str(reason).strip(),
            "at": _now(),
        }
    data["status"] = "in_progress"
    data["next_owner"] = str(
        data.get("executor_role") or data.get("owner_role") or "worker"
    )
    data["started_at"] = _now()
    data["lease"] = lease
    _save(path, data)
    if manager_decision:
        ledger_append(
            contract,
            {
                "event": "task.rework.override",
                "task": task_id,
                "review_task": str(review_id),
                "actor": role,
                "reason": str(reason).strip(),
                "at": _now(),
                "from": "rejected",
                "to": "rework",
            },
        )
    ledger_append(
        contract,
        {
            "event": "task.rework",
            "task": task_id,
            "review_task": str(review_id),
            "review_status": review_task.get("status"),
            "branch": data.get("branch"),
            "base_commit": data.get("base_commit"),
            "decision": data["rework"]["decision"],
            "items": items,
            "allowed_paths": data["rework"]["allowed_paths"],
            "lease": lease["expires_at"],
            "lease_owner": lease["owner"],
            "notify": ["manager"],
            "from": status,
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


def withdraw_task(
    project: str | Path,
    task_id: str,
    *,
    reason: str,
    owner: str | None = None,
) -> dict[str, Any]:
    """提交后自撤回（DP-ORCH-01 §3.5 / SPEC-R1-PROCESS R12）。

    仅当下游尚未处理：review 任务仍为 draft/ready、父任务未验收、依赖未开始。
    撤回 submitted→in_progress（作者 lease），取消/挂起未开始的 review，
    保留证据并追加 withdraw 记录；已处理一律拒绝（改用 rework/CHG/BUG/新任务）。
    """
    path, data = load_task(project, task_id)
    if data.get("status") not in {"ready", "draft"}:
        _require_executable(resolve_contract(project), path, data)
    if _pipeline_of(data) is not None:
        return _withdraw_pipeline_stage(
            project, task_id, path, data, reason=reason, owner=owner
        )
    if not str(reason or "").strip():
        raise TaskError("withdraw 必须提供 --reason")
    role = _actor_role()
    if data.get("status") in {"ready", "draft"}:
        # MFP-0130：manager 取消 ready/draft 卡（含 review）不要求 executor 一致；
        # 先于 _ensure_task_actor，避免 manager 无法回退独立评审卡。
        return _cancel_ready_owned_task(
            project, task_id, path, data, reason=reason, action="withdraw", role=role
        )
    _ensure_task_actor(task_id, data)
    if data.get("status") != "submitted":
        raise TaskError(
            f"任务 {task_id} 当前状态 {data.get('status')} 不能 withdraw；"
            "只有 submitted 且下游未处理时可以撤回；ready/draft 只允许 manager "
            "取消自己拥有的 review/verify/document/decision 任务"
        )
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    if role != executor and role != "maintainer":
        raise TaskError(
            f"任务 {task_id} 执行者是 {executor}；{role} 不得撤回他人在审/已处理任务"
        )
    actor = str(owner or os.environ.get("MF_WORKER_ID") or "").strip() or None
    implemented_by = str(data.get("implemented_by") or "")
    if (
        implemented_by
        and not actor
        and role != "maintainer"
    ):
        raise TaskError(
            "withdraw 需要 --owner（或 MF_WORKER_ID）与提交者一致，"
            "防止同子项目其他 worker 代撤回"
        )
    if (
        actor
        and implemented_by
        and actor != implemented_by
        and role != "maintainer"
    ):
        raise TaskError(
            f"任务 {task_id} 由 {implemented_by} 提交；{actor} 不得代撤回"
        )
    contract = resolve_contract(project)
    blockers: list[str] = []
    review_paths: list[tuple[Path, dict[str, Any]]] = []
    review_ids: set[str] = set()
    if data.get("reviewed_by_task"):
        review_ids.add(str(data["reviewed_by_task"]))
    for other_path in sorted(
        (contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")
    ):
        try:
            other = _load(other_path)
        except TaskError:
            continue
        if other.get("kind") == "review" and str(other.get("reviews") or "") == task_id:
            review_ids.add(str(other.get("id") or ""))
    for review_id in sorted(review_ids):
        if not review_id:
            continue
        review_path, review = load_task(project, review_id)
        status = str(review.get("status") or "")
        if status in {"in_progress", "submitted", "accepted", "rejected"}:
            blockers.append(
                f"关联评审任务 {review_id} 已处理（{status}），不得 withdraw；改用 rework/CHG/BUG/新任务"
            )
        else:
            review_paths.append((review_path, review))
    for other_path in sorted(
        (contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")
    ):
        try:
            other = _load(other_path)
        except TaskError:
            continue
        if task_id in [str(item) for item in other.get("depends_on") or []]:
            status = str(other.get("status") or "")
            if status in {"in_progress", "submitted", "accepted"}:
                blockers.append(
                    f"依赖任务 {other.get('id')} 已开始（{status}），不得 withdraw"
                )
    if data.get("user_approved_by") or data.get("accepted_at"):
        blockers.append("任务已有用户/manager 门禁记录，不得 withdraw")
    for review in (data.get("review_verdict"), data.get("acceptance_verdict")):
        if review in {"PASS", "PASS_WITH_RISK"}:
            blockers.append("任务已有评审/验收结论，不得 withdraw；改用 rework/CHG/BUG/新任务")
            break
    if blockers:
        raise TaskError("；".join(blockers))
    for review_path, review in review_paths:
        review["status"] = "cancelled"
        review["cancelled_by_withdraw"] = task_id
        review["cancelled_at"] = _now()
        _save(review_path, review)
        ledger_append(
            contract,
            {
                "event": "review.cancelled",
                "review_task": review.get("id"),
                "task": task_id,
                "reason": "task.withdraw 下游未处理",
                "from": "draft/ready",
                "to": "cancelled",
            },
        )
    count = int(data.get("withdraw_count") or 0) + 1
    withdrawals = data.get("withdrawals")
    withdrawals = list(withdrawals) if isinstance(withdrawals, list) else []
    withdrawals.append(
        {"reason": str(reason).strip(), "at": _now(), "by": role, "count": count}
    )
    lease = _new_lease(
        owner or executor, task_id, str(data.get("wave") or "W1")
    )
    data["status"] = "in_progress"
    data["next_owner"] = executor
    data["withdraw_count"] = count
    data["withdrawals"] = withdrawals
    data["withdrawn_at"] = _now()
    data["lease"] = lease
    data["started_at"] = _now()
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "task.withdraw",
            "task": task_id,
            "reason": str(reason).strip(),
            "withdraw_count": count,
            "cancelled_reviews": [review.get("id") for _, review in review_paths],
            "lease": lease["expires_at"],
            "from": "submitted",
            "to": "in_progress",
        },
    )
    refresh_current(contract)
    return data


def dispatch_review(
    project: str | Path,
    task_id: str,
    *,
    host: str = "claude-code",
    owner: str | None = None,
    session_id: str | None = None,
    reason: str | None = None,
    fallback: bool = False,
) -> dict[str, Any]:
    """自动 review 派发（REQ-0026 / DP-ORCH-01 §3.2，R1 原型命令面）。

    mf 只记录 dispatch 请求与独立性证据（spawn-requested / fallback-manual），
    实际会话由宿主拉起；不得伪装已执行。宿主自带的 subagent
    执行结果仍通过 mf task start/submit 走同一状态机。
    """
    review_path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), review_path, data)
    if data.get("kind") != "review":
        raise TaskError(f"{task_id} 不是 review 任务；dispatch 只接受评审任务")
    target_id = str(data.get("reviews") or "")
    if not target_id:
        raise TaskError(f"评审任务 {task_id} 未关联被评审任务")
    _, target = load_task(project, target_id)
    if target.get("status") != "submitted":
        raise TaskError(f"被评审任务 {target_id} 尚未 submitted，不能派发评审")
    if host not in {"claude-code", "codex", "manual"}:
        raise TaskError("host 只能是 claude-code|codex|manual（R1 不支持 DSH/Agent Team）")
    expected = reviewer_role(target)
    if fallback or host == "manual":
        data["dispatch"] = {
            "host": "manual",
            "spawn_state": "fallback-manual",
            "owner": owner,
            "session_id": session_id,
            "reason": reason or "宿主不可用/未授权，回退手动评审",
            "at": _now(),
            "reviewer_role": expected,
        }
        _save(review_path, data)
        ledger_append(
            resolve_contract(project),
            {
                "event": "orchestration.fallback",
                "review_task": task_id,
                "task": target_id,
                "host": "manual",
                "reason": data["dispatch"]["reason"],
                "reviewer_role": expected,
            },
        )
        return data
    identity = _review_identity(owner, session_id)
    if not identity["owner"] or not identity["session_id"]:
        raise TaskError(
            "自动评审 dispatch 必须提供 --owner 与 --session-id（新会话/不同 owner）"
        )
    if expected == "worker":
        errors = _review_independence_errors(
            target, owner=identity["owner"], session_id=identity["session_id"]
        )
        if errors:
            raise TaskError("；".join(errors))
    elif str(identity["owner"]) in {"", None}:
        raise TaskError("manager 设计评审必须提供 manager owner")
    data["dispatch"] = {
        "host": host,
        "spawn_state": "spawn-requested",
        "owner": identity["owner"],
        "session_id": identity["session_id"],
        "reason": reason,
        "at": _now(),
        "reviewer_role": expected,
        "verdict_schema": "~/.meta-flow/schemas/review-verdict.json",
        "note": "mf 只记录派发请求；宿主拉起后仍用 mf task start/submit，禁止伪装已执行",
    }
    data["host"] = host
    data["review_session_id"] = identity["session_id"]
    data["review_owner"] = identity["owner"]
    _save(review_path, data)
    ledger_append(
        resolve_contract(project),
        {
            "event": "review.spawn",
            "review_task": task_id,
            "task": target_id,
            "host": host,
            "owner": identity["owner"],
            "session_id": identity["session_id"],
            "reviewer_role": expected,
            "spawn_state": "spawn-requested",
            "reason": reason,
        },
    )
    return data


def _capture_diff(project: Path, target: Path, *, paths: list[str] | None = None) -> None:
    inside = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if inside.returncode != 0:
        return
    chunks = []
    for args in (["diff", "--binary"], ["diff", "--cached", "--binary"]):
        command = ["git", "-C", str(project), *args]
        if paths is not None:
            command.extend(["--", *paths])
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout.strip():
            chunks.append(result.stdout)
    # 未跟踪新增文件不会出现在 git diff 中；按 owned 路径逐个生成 no-index diff，
    # 保证 evidence/diff.patch 覆盖任务实际新增文件（R4）。
    ls_args = ["ls-files", "--others", "--exclude-standard", "-z"]
    if paths is not None:
        ls_args.extend(["--", *paths])
    for name in _git_names(project, ls_args):
        result = subprocess.run(
            [
                "git",
                "-C",
                str(project),
                "diff",
                "--no-index",
                "--binary",
                "--",
                "/dev/null",
                name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout.strip():
            chunks.append(result.stdout)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 即使无变更也固化空 diff，评审包可据此判断证据存在（R2）
    target.write_text("\n".join(chunks), encoding="utf-8")


def _git_names(project: Path, args: list[str]) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(project), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [item for item in result.stdout.split("\0") if item]


def _changed_files(
    project: Path,
    bundle: Path | None = None,
    exclude: Path | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> list[str] | None:
    snapshot_path = bundle / "evidence" / "worktree-start.json" if bundle else None
    if bundle is not None and snapshot_path is not None and snapshot_path.is_file():
        return _snapshot_changes(project, bundle, exclude, context=context)
    if context is not None:
        # 非快照路径（git diff）以当前项目为比较根。
        context.setdefault("root", str(project))
    inside = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if inside.returncode != 0:
        return None
    names = set()
    for args in (
        ["diff", "--name-only", "-z"],
        ["diff", "--cached", "--name-only", "-z"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        names.update(_git_names(project, args))
    return sorted(names)


_SNAPSHOT_SKIP = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".meta-flow",
}


def _git_paths(project: Path, args: list[str]) -> set[str]:
    return set(_git_names(project, args))


def _ignored_paths(project: Path) -> set[str]:
    """gitignored 未跟踪路径（构建产物等），不进入任务快照（MFP-0030）。"""
    return _git_paths(project, ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"])


def _untracked_paths(project: Path) -> set[str]:
    """task start 前已存在的未跟踪文件（不含 ignored）。"""
    return _git_paths(project, ["ls-files", "--others", "--exclude-standard", "-z"])


_HASH_CHUNK_BYTES = 1024 * 1024


def _content_hash(path: Path) -> str | None:
    """文件内容 sha256（STATE-R01）：所有大小一律按内容判定。

    F1（T010 与 BUG-0027）：不得因文件大小退回元数据判定；阈值只能影响性能，
    不能改变“内容是否变化”的判定。仅在文件不可读时返回 None 兼容旧快照。
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
                digest.update(chunk)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()


def _snapshot_meta(value: Any) -> tuple[int, int, str | None] | None:
    """兼容旧快照 [mtime_ns, size] 与新 dict 条目（STATE-R01 内容判定）。"""
    if isinstance(value, dict):
        try:
            mtime = int(value.get("mtime_ns") or 0)
            size = int(value.get("size") or 0)
        except (TypeError, ValueError):
            return None
        raw_hash = value.get("content_hash")
        return mtime, size, str(raw_hash) if raw_hash else None
    if isinstance(value, list) and len(value) >= 2:
        try:
            mtime = int(value[0])
            size = int(value[1])
        except (TypeError, ValueError):
            return None
        raw_hash = value[2] if len(value) > 2 else None
        return mtime, size, str(raw_hash) if raw_hash else None
    return None


def _tracked_paths(project: Path) -> set[str]:
    """git 跟踪文件集合（STATE-R01 git diff 基线）；非 git 仓库为空。"""
    return _git_paths(project, ["ls-files", "-z"])


def _worktree_snapshot(project: Path, exclude: Path | None = None) -> dict[str, dict[str, Any]]:
    snapshot: dict[str, dict[str, Any]] = {}
    if not project.is_dir():
        return snapshot
    ignored = _ignored_paths(project)
    tracked = _tracked_paths(project)
    resolved_exclude = exclude.resolve() if exclude else None
    for path in project.rglob("*"):
        if not path.is_file() or any(part in _SNAPSHOT_SKIP for part in path.parts):
            continue
        if resolved_exclude is not None and path.resolve().is_relative_to(resolved_exclude):
            continue
        relative = str(path.relative_to(project))
        if relative in ignored:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        snapshot[relative] = {
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
            "content_hash": _content_hash(path),
            "git_tracked": relative in tracked,
            "ignored": False,
        }
        if len(snapshot) >= 5000:
            break
    return snapshot



def _save_worktree_snapshot(project: Path, target: Path, exclude: Path | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        resolved_root = project.expanduser().resolve()
    except OSError:
        resolved_root = project
    resolved_exclude: Path | None = None
    if exclude is not None:
        try:
            resolved_exclude = exclude.expanduser().resolve()
        except OSError:
            resolved_exclude = exclude
    target.write_text(
        json.dumps(_worktree_snapshot(project, exclude), ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    # 记录 start 前已存在的未跟踪文件；提交时排除，避免既有构建产物阻塞（MFP-0030）
    # BUG-0037：记录 start 比较根/exclude，submit 按同一根比较实际变更，
    # 避免 workspace scope 任务 start/submit 目录不同导致未变更条目全部误判。
    meta = {
        "schema": 2,
        "root": str(resolved_root),
        "exclude": str(resolved_exclude) if resolved_exclude else None,
        "untracked": sorted(_untracked_paths(project)),
        "ignored": sorted(_ignored_paths(project)),
    }
    target.with_name("worktree-start-meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def _read_snapshot_meta(meta_path: Path) -> dict[str, Any]:
    """读取 start 元数据（root/exclude/untracked）；缺失或损坏返回空映射。"""
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _snapshot_start_root(
    project: Path, meta: dict[str, Any], exclude: Path | None
) -> tuple[Path, Path | None, list[str]]:
    """确定快照比较根：优先 start 记录的 root（BUG-0037）。

    workspace scope 任务的 start/submit 可能在不同目录（如 workspace 根与
    contract）执行；必须按 start 记录根比较，否则相对路径全部错位，未变更
    条目会被误判为新增/删除。旧快照无 root 元数据时回退当前根。
    """
    warnings: list[str] = []
    root_raw = meta.get("root")
    if not root_raw:
        return project, exclude, warnings
    candidate = Path(str(root_raw)).expanduser()
    if not candidate.is_dir():
        warnings.append(
            f"快照 root 元数据不可用（{root_raw}）；回退当前工作树比较"
        )
        return project, exclude, warnings
    root = candidate.resolve()
    effective_exclude = exclude
    if "exclude" in meta:
        effective_exclude = None
        exclude_raw = meta.get("exclude")
        if exclude_raw:
            exclude_candidate = Path(str(exclude_raw)).expanduser()
            if exclude_candidate.exists():
                effective_exclude = exclude_candidate.resolve()
            else:
                warnings.append(
                    f"快照 exclude 元数据不可用（{exclude_raw}）；忽略该排除项"
                )
    # 按 start 根比较是 workspace scope 的正常路径，不产生 warning；
    # 仅 root/exclude 元数据损坏或旧快照缺 root 时告警。
    return root, effective_exclude, warnings


def _snapshot_changes(
    project: Path,
    bundle: Path,
    exclude: Path | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> list[str] | None:
    snapshot_path = bundle / "evidence" / "worktree-start.json"
    if not snapshot_path.is_file():
        return None
    try:
        before_raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(before_raw, dict):
        return None
    before: dict[str, tuple[int, int, str | None]] = {}
    for path, meta in before_raw.items():
        if any(part in _SNAPSHOT_SKIP for part in Path(str(path)).parts):
            continue
        normalized = _snapshot_meta(meta)
        if normalized is not None:
            before[str(path)] = normalized
    # task start 前已存在的未跟踪文件与 gitignored 构建产物不阻塞提交（MFP-0030）
    meta = _read_snapshot_meta(snapshot_path.with_name("worktree-start-meta.json"))
    pre_untracked = {str(item) for item in meta.get("untracked") or []}
    effective_project, effective_exclude, warnings = _snapshot_start_root(
        project, meta, exclude
    )
    after = _worktree_snapshot(effective_project, effective_exclude)
    ignored_now = _ignored_paths(effective_project)
    changed: set[str] = set()
    for path, meta_entry in after.items():
        old = before.get(path)
        if old is None:
            changed.add(path)
            continue
        old_mtime, old_size, old_hash = old
        new_hash = meta_entry.get("content_hash")
        if old_hash and new_hash:
            # STATE-R01：内容相同（touch 或还原）不算变更；内容变化仍拒绝。
            if old_hash != new_hash:
                changed.add(path)
        elif old_mtime != meta_entry.get("mtime_ns") or old_size != meta_entry.get("size"):
            changed.add(path)
    for path, (_mtime, _size, _hash) in before.items():
        if path in after:
            continue
        if path in ignored_now:
            # 旧快照可能包含 gitignored 安装镜像或构建产物；当前已忽略，不算变更
            continue
        changed.add(path)
    changed -= pre_untracked
    # A4（BUG-0037）：旧快照无 root 元数据且与当前工作树路径完全不重叠时，
    # 无法证明是本任务实际变更；按只读兼容跳过越界判定并 warning（不重写证据）。
    if not meta.get("root") and before and not (set(before) & set(after)):
        warnings.append(
            "旧快照缺少 root 元数据且与当前工作树路径完全不重叠；"
            "按只读兼容跳过越界判定（warning，不重写证据）"
        )
        changed = set()
    if context is not None:
        context["root"] = str(effective_project)
        context["exclude"] = str(effective_exclude) if effective_exclude else None
        warned = [str(item) for item in warnings if str(item)]
        if warned:
            context.setdefault("warnings", []).extend(warned)
    return sorted(changed)


def _parse_time(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def _same_worktree(
    contract: str | Path, left: dict[str, Any], right: dict[str, Any]
) -> bool:
    """两个任务是否共享同一交付工作树（MFP-0011 路径归属前提）。

    不同子项目/交付库即使 allowed_paths 文本相同，也互不影响快照路径；
    归属只能在同工作树内判定。allowed_paths_base 是权威字段；0146 起按
    本机注册解析（workspace 引用/legacy 绝对路径可指向同一子项目）；
    legacy 卡缺失时按 delivery 保守比较（都为空才视为同工作树）。
    """
    left_base = str(left.get("allowed_paths_base") or "").strip()
    right_base = str(right.get("allowed_paths_base") or "").strip()
    if left_base and right_base:
        left_path = resolve_task_path_field(contract, left, "allowed_paths_base")
        right_path = resolve_task_path_field(contract, right, "allowed_paths_base")
        if left_path is not None and right_path is not None:
            return left_path.resolve() == right_path.resolve()
        return left_base == right_base
    left_delivery = str(left.get("delivery") or "").strip()
    right_delivery = str(right.get("delivery") or "").strip()
    return left_delivery == right_delivery


def _overlapping_tasks(contract: Path, current: dict[str, Any]) -> list[dict[str, Any]]:
    """返回与本任务活动窗口重叠的其他任务（MFP-0011）。

    并行任务在同一工作区各自 submit 时，按任务开始/提交时间判断重叠窗口，
    只隔离重叠窗口内、属于其他任务 allowed_paths 的变更；历史任务与单任务
    场景不做豁免，越界仍会被拒绝。legacy 卡（无 started_at）无活动窗口，
    保持旧行为不参与归属。

    F1（T105 返工）：窗口 end 按当前活动状态计算。当前任务正在提交，end
    就是提交时刻 now；rework/withdraw 重开会刷新 started_at 但保留历史
    submitted_at，历史值不得收窄本轮窗口（否则窗口倒置，重开前 start 的
    并行任务被排除，其改动被静默计为本任务 own）。其他任务 in_progress
    的窗口延续到 now（历史 submitted_at 同样不得截断）。已验收的并行卡
    只取时间完整且已闭合的实施窗口，在分配路径前另核对交付内容（BUG-0039）。
    """
    current_start = _parse_time(current.get("started_at"))
    if current_start is None:
        return []
    now = datetime.now(UTC)
    current_end = now
    current_id = str(current.get("id") or "")
    others: list[dict[str, Any]] = []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            data = _load(path)
        except TaskError:
            continue
        if str(data.get("id") or "") == current_id:
            continue
        if data.get("status") not in {"in_progress", "submitted", "accepted"}:
            continue
        if not _same_worktree(contract, current, data):
            continue
        # 切入只读评审后，实施阶段的交付窗口已闭合。评审开始或结束时间
        # 不应扩大可隔离的写入窗口，也不能覆盖 S1 已交付的证据。
        window = data
        pipeline = data.get("pipeline")
        if isinstance(pipeline, dict):
            stage = _current_stage(pipeline)
            if stage and _stage_readonly(stage):
                implementations = [
                    item for item in _stage_before(pipeline, stage)
                    if item.get("kind") in PIPELINE_IMPLEMENT_KINDS and item.get("status") == "passed"
                ]
                if not implementations:
                    continue
                window = implementations[-1]
        other_start = _parse_time(window.get("started_at"))
        if other_start is None:
            continue
        if data.get("status") == "accepted" or window is not data:
            data = {**data, "_closed_delivery": True}
            other_end = _parse_time(window.get("submitted_at"))
            if (
                not other_end or not other_start.tzinfo or not other_end.tzinfo
                or not (other_start < other_end <= now)
            ):
                continue
        elif data.get("status") == "submitted":
            other_end = _parse_time(data.get("submitted_at")) or now
        else:
            # in_progress：活动窗口延续到当前时刻；历史 submitted_at
            # （rework/withdraw 重开遗留）不得截断窗口。
            other_end = now
        if other_start < current_end and current_start < other_end:
            others.append(data)
    return others


def _path_aliases(path: str, snapshot_root: Path, base: Path | None) -> list[str]:
    """快照根与 allowed_paths 基准不一致时给出基准相对别名（BUG-0037）。

    workspace scope 任务 start/submit 目录可能不同：快照路径相对 start 根，
    allowed_paths 相对任务基准。两种相对名都参与匹配，避免合法变更被误判。
    """
    aliases = [str(path)]
    if base is None:
        return aliases
    try:
        root = Path(snapshot_root).expanduser().resolve()
        target = Path(base).expanduser().resolve()
        if target.is_relative_to(root):
            prefix = target.relative_to(root).as_posix().rstrip("/")
            if prefix and (path == prefix or path.startswith(prefix + "/")):
                aliases.append(path[len(prefix):].lstrip("/"))
        if root.is_relative_to(target):
            prefix = root.relative_to(target).as_posix().rstrip("/")
            if prefix:
                aliases.append(f"{prefix}/{path}")
    except (ValueError, OSError):
        return aliases
    return list(dict.fromkeys(aliases))


def _readonly_scope_projects(
    contract: Path, data: dict[str, Any]
) -> list[tuple[str, Path]]:
    """scope.operations 仅含 read 的已注册子项目（INV-2/BUG-0037）。

    这些子项目文件不要求出现在 allowed_paths（只读引用），但保持不可写：
    提交时其变更不按越界处理，而是按只读范围拒绝，避免写操作伪装成无主变更。
    """
    scope = _task_scope(data)
    if scope["mode"] not in {"cross_subproject", "workspace"}:
        return []
    operations = set(scope["operations"])
    if not operations or not operations <= {"read"}:
        return []
    wanted = set(scope["projects"])
    if not wanted:
        return []
    projects: list[tuple[str, Path]] = []
    for item in registered_subprojects(contract):
        identifiers = {str(item.get("id") or ""), str(item.get("delivery") or "")}
        if not identifiers & wanted:
            continue
        raw = str(item.get("path") or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_dir():
            continue
        projects.append((str(item.get("id") or raw), path.resolve()))
    return projects


def _readonly_scope_hit(
    aliases: list[str],
    snapshot_root: Path,
    base: Path,
    projects: list[tuple[str, Path]],
) -> str | None:
    """变更路径是否落在只读 scope 子项目内；返回子项目 id。"""
    if not projects:
        return None
    normalized_aliases: list[str] = []
    for alias in aliases:
        text = str(alias).replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        normalized_aliases.append(text)
    for project_id, project_path in projects:
        prefixes: set[str] = set()
        for anchor in (snapshot_root, base):
            try:
                anchor_path = Path(anchor).expanduser().resolve()
                if project_path.is_relative_to(anchor_path):
                    prefix = project_path.relative_to(anchor_path).as_posix().rstrip("/")
                    if prefix:
                        prefixes.add(prefix)
            except (ValueError, OSError):
                continue
        for prefix in prefixes:
            for alias in normalized_aliases:
                if alias == prefix or alias.startswith(prefix + "/"):
                    return project_id
    return None


def _task_diff_paths(
    project: Path, data: dict[str, Any], contract: str | Path | None = None
) -> list[str] | None:
    """任务证据 diff 的路径集合：所有 allowed 变更（不随返工快照重置）。

    越界/并行归属仍由快照 + ownership 校验；证据 diff 必须覆盖任务全生命周期，
    否则返工重提会漏掉返工前的已跟踪修改与未跟踪新增文件（R4）。
    0146：allowed_paths_base 的 workspace 引用按本地注册解析后匹配。
    """
    changed = _changed_files(project)
    if changed is None:
        return None
    forbidden = [str(item) for item in data.get("forbidden") or []]
    allowed = [str(item) for item in data.get("allowed_paths") or []]
    base = (
        resolve_task_path_field(contract, data, "allowed_paths_base")
        if contract is not None
        else None
    )
    if base is None:
        raw_base = str(data.get("allowed_paths_base") or "").strip()
        base = Path(raw_base).expanduser() if raw_base else project
    paths = []
    for path in changed:
        if _matches(path, forbidden, base=base):
            continue
        if not _matches(path, allowed, base=base):
            continue
        paths.append(path)
    return sorted(paths)


def _record_submitted_files(
    bundle: Path, task_id: str, root: Path, owned: list[str] | None
) -> None:
    """仅快照认定的本次实际交付路径能为其他并行任务提供内容证明。"""
    if owned is None:
        return
    files = {}
    for name in owned:
        path = root / name
        if path.is_file() and not path.is_symlink() and (digest := _content_hash(path)):
            files[name] = digest
    evidence = bundle / "evidence" / "submitted-files.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(
        json.dumps({"task": task_id, "files": files}, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _accepted_file_matches(contract: Path, task_id: str, root: Path, name: str) -> bool:
    """BUG-0039：已验收任务只认仍与提交证据完全一致的文件，缺证不放宽。"""
    path = root / name
    if not path.is_file() or path.is_symlink() or not TASK_ID_RE.fullmatch(task_id):
        return False
    evidence = _bundle(contract, task_id) / "evidence"
    submitted = evidence / "submitted-files.json"
    try:
        if submitted.exists():
            data = json.loads(submitted.read_text(encoding="utf-8"))
            digest = data["files"][name]
            return data["task"] == task_id and bool(digest) and digest == _content_hash(path)
        # 旧卡必须既有精确归属，又有与当前文件逐字对应的 Git 补丁。
        ownership = json.loads((evidence / "ownership.json").read_text(encoding="utf-8"))
        if (
            ownership["task"] != task_id or not isinstance(ownership["owned"], list)
            or name not in ownership["owned"]
        ):
            return False
        patch = (evidence / "diff.patch").read_text(encoding="utf-8")
        diff = subprocess.run(
            ["git", "-C", str(root), "--literal-pathspecs", "diff", "--binary", "HEAD", "--", name],
            capture_output=True, text=True, check=False,
        )
        return (
            diff.returncode == 0 and bool(diff.stdout)
            and diff.stdout.rstrip("\n") in [
                block.rstrip("\n") for block in re.split(r"(?m)(?=^diff --git )", patch)
            ]
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _partition_changes(
    contract: Path,
    project: Path,
    data: dict[str, Any],
    bundle: Path,
    exclude: Path | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> tuple[list[str] | None, dict[str, str], list[str]]:
    """把本任务变更分为 owned / 其他并行任务归属 / 越界。

    workspace scope：按 start 记录的快照根比较实际变更（BUG-0037）；
    scope.operations=read 的子项目文件不参与 allowed_paths 判定但保持不可写。
    返回 (owned, attributed, violations)；非 git 工作区返回 (None, {}, [])。
    """
    changed = _changed_files(project, bundle, exclude, context=context)
    if changed is None:
        return None, {}, []
    snapshot_root = Path(str((context or {}).get("root") or project))
    current_id = str(data.get("id") or "")
    forbidden = [str(item) for item in data.get("forbidden") or []]
    allowed = [str(item) for item in data.get("allowed_paths") or []]
    base = resolve_task_path_field(contract, data, "allowed_paths_base") or project
    others = _overlapping_tasks(contract, data)
    readonly_projects = _readonly_scope_projects(contract, data)
    owned: list[str] = []
    attributed: dict[str, str] = {}
    violations: list[str] = []
    for path in changed:
        aliases = _path_aliases(path, snapshot_root, base)
        if any(_matches(alias, forbidden, base=base) for alias in aliases):
            violations.append(f"{path} (forbidden)")
            continue
        readonly_project = _readonly_scope_hit(
            aliases, snapshot_root, base, readonly_projects
        )
        own = readonly_project is None and any(
            _matches(alias, allowed, base=base) for alias in aliases
        )
        # MFP-0011 fail-closed：归属必须唯一。同一路径同时匹配本任务与其他
        # 并行任务（allowed_paths 相交）或多个其他任务时，无法证明归属，
        # 不得按首个匹配静默分配，必须拒绝而不是猜测。
        owners: list[str] = []
        for other in others:
            other_allowed = [str(item) for item in other.get("allowed_paths") or []]
            other_base = (
                resolve_task_path_field(contract, other, "allowed_paths_base") or project
            )
            other_aliases = _path_aliases(path, snapshot_root, other_base)
            if other_allowed and any(
                _matches(alias, other_allowed, base=other_base)
                for alias in other_aliases
            ):
                owner = str(other.get("id") or "")
                if other.get("_closed_delivery") and not _accepted_file_matches(
                    contract, owner, snapshot_root, path
                ):
                    continue
                if owner and owner not in owners:
                    owners.append(owner)
        if own and owners:
            violations.append(
                f"{path} (ambiguous ownership: {current_id} <-> "
                f"{', '.join(owners)}；并行任务路径相交，无法证明归属 fail-closed)"
            )
            continue
        if own:
            owned.append(path)
            continue
        if len(owners) == 1:
            attributed[path] = owners[0]
            continue
        if len(owners) > 1:
            violations.append(
                f"{path} (ambiguous ownership: {', '.join(owners)}；"
                "多个并行任务路径相交，无法证明归属 fail-closed)"
            )
            continue
        if readonly_project is not None:
            violations.append(f"{path} (readonly scope: {readonly_project})")
        else:
            violations.append(f"{path} (outside allowed_paths)")
    return owned, attributed, violations


def _validate_changed_paths(
    contract: Path,
    project: Path,
    data: dict[str, Any],
    bundle: Path,
    exclude: Path | None = None,
) -> list[str]:
    _, _, violations = _partition_changes(contract, project, data, bundle, exclude)
    return violations


def _glob_regex(pattern: str) -> re.Pattern[str]:
    raw = pattern.replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    parts = ["^"]
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "*":
            if index + 1 < len(raw) and raw[index + 1] == "*":
                parts.append(".*")
                index += 2
            else:
                parts.append("[^/]*")
                index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(char))
            index += 1
    parts.append("$")
    return re.compile("".join(parts))


def _matches(path: str, patterns: list[str], *, base: Path | None = None) -> bool:
    """GUARD-R01：文件与目录（带或不带尾斜杠）与绝对路径条目归一化匹配。"""
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    for pattern in patterns:
        raw = str(pattern).replace("\\", "/").strip()
        while raw.startswith("./"):
            raw = raw[2:]
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            if base is None:
                continue
            try:
                raw = candidate.resolve().relative_to(Path(base).resolve()).as_posix()
            except (ValueError, OSError):
                continue
        if _glob_regex(raw).match(normalized):
            return True
        if not any(char in raw for char in "*?["):
            prefix = raw.rstrip("/")
            if prefix and (normalized == prefix or normalized.startswith(prefix + "/")):
                return True
    return False


BLOCKED_RE = re.compile(
    r"(?im)^\s*(?:结论|verdict|status|状态)\s*[:：=]\s*BLOCKED\b|^\s*BLOCKED\b"
)


def _handoff_blocked(path: Path) -> bool:
    """识别 handoff 结论为 BLOCKED（MFP-0026）。"""
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(BLOCKED_RE.search(text))


def _process_file(
    project: Path,
    bundle: Path,
    task_id: str,
    explicit: str | Path | None,
    name: str,
    subdir: str,
) -> Path:
    """解析流程文件：显式参数 > 任务 bundle > 交付库 .meta-flow 本地副本。"""
    if explicit:
        return Path(explicit)
    bundle_path = bundle / name
    local_path = project / ".meta-flow" / subdir / f"{task_id}.md"
    if bundle_path.is_file() or not local_path.is_file():
        return bundle_path
    return local_path


def submit_task(
    project: str | Path,
    task_id: str,
    *,
    handoff: str | Path | None = None,
    dev_record: str | Path | None = None,
    owner: str | None = None,
    blocked: bool | None = None,
) -> dict[str, Any]:
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    if data.get("reviewed_by_task") and not blocked:
        review_path, review = load_task(project, str(data["reviewed_by_task"]))
        _require_executable(resolve_contract(project), review_path, review)
    if _pipeline_of(data) is not None:
        return _submit_pipeline_stage(
            project,
            task_id,
            path,
            data,
            handoff=handoff,
            dev_record=dev_record,
            owner=owner,
            blocked=blocked,
        )
    _ensure_task_actor(task_id, data)
    _task_project_identity_guard(project, resolve_contract(project), action="submit")
    if data.get("status") != "in_progress":
        raise TaskError(f"任务 {task_id} 当前状态 {data.get('status')} 不能 submit")
    lease = data.get("lease") or {}
    if owner and lease.get("owner") and lease.get("owner") != owner:
        raise TaskError(f"任务 {task_id} lease owner={lease.get('owner')}，与提交者 {owner} 不一致")
    actor = owner or os.environ.get("MF_WORKER_ID") or lease.get("actor_id") or lease.get("owner")
    contract = resolve_contract(project)
    # 提交时再次观察分支；记录与当前观察不一致 warning + ledger（不静默）。
    branch_state = _branch_display(contract, data)
    if branch_state["warning"]:
        data["branch_warning"] = branch_state["warning"]
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    bundle = path.parent
    # STATE-R03：先识别 BLOCKED，避免无关快照或并发产物阻塞转 manager。
    is_blocked = False
    handoff_path: Path | None = None
    if data.get("kind") != "review":
        handoff_path = _process_file(
            project_path, bundle, task_id, handoff, "handoff.md", "handoffs"
        )
        is_blocked = (
            bool(blocked) if blocked is not None else _handoff_blocked(handoff_path)
        )

    owned: list[str] | None = None
    attributed: dict[str, str] = {}
    if data.get("kind") != "review":
        snapshot_context: dict[str, Any] = {}
        owned, attributed, violations = _partition_changes(
            contract, project_path, data, bundle, exclude, context=snapshot_context
        )
        snapshot_warnings = [
            str(item) for item in snapshot_context.get("warnings") or [] if str(item)
        ]
        if snapshot_warnings:
            data["snapshot_warnings"] = snapshot_warnings[:10]
            ledger_append(
                contract,
                {
                    "event": "task.snapshot.warning",
                    "task": task_id,
                    "warnings": snapshot_warnings[:10],
                },
            )
        if violations and not is_blocked:
            raise TaskError(
                "变更超出 allowed_paths/forbidden，拒绝提交：\n  - " + "\n  - ".join(violations)
            )
        if attributed:
            # 任务级 diff 隔离：记录被隔离到其他并行任务的路径，便于评审复核
            ownership = bundle / "evidence" / "ownership.json"
            ownership.parent.mkdir(parents=True, exist_ok=True)
            ownership.write_text(
                json.dumps(
                    {
                        "task": task_id,
                        "isolated_from": attributed,
                        "owned": owned or [],
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
    if data.get("kind") == "review":
        # MFP-0013：review 任务按 packet 指引只校验 review.md + review-handoff.md，
        # 不要求 handoff.md；implement/fix 仍校验 handoff/dev-record。
        for name in ("review.md", "review-handoff.md"):
            item = bundle / name
            if not item.is_file() or not item.read_text(encoding="utf-8").strip():
                raise TaskError(f"评审任务缺少 {name}")
        # T051 R2：多轮 review 必须在本轮 start 后更新评审文件，不能沿用旧轮。
        round_errors = _review_round_errors(
            bundle,
            data.get("review_baseline"),
            label=f"review round={data.get('round') or 1}",
        )
        if round_errors:
            raise TaskError("；".join(round_errors))
        # MFP-0037：NEEDS_REWORK 必须写人话返工说明，缺失拒绝提交。
        review_verdict = _read_review_verdict(bundle)
        if review_verdict == "NEEDS_REWORK":
            _, summary_missing = _read_rework_summary(bundle)
            if summary_missing:
                raise TaskError(
                    "review-handoff.md 结论 NEEDS_REWORK 时必须包含 rework_summary "
                    "人话说明：reason（返工原因）、risk（风险）、impact（问题影响）、"
                    "expectation（期望结果）；当前缺少 "
                    + ", ".join(summary_missing)
                    + "。补齐后再 mf task submit。"
                )
        else:
            # STATE-R06：复审通过（PASS 或 PASS_WITH_RISK）不得沿用上一轮回流决策。
            data.pop("rework_decision", None)
            data.pop("rework_target", None)
    else:
        handoff_path = _process_file(
            project_path, bundle, task_id, handoff, "handoff.md", "handoffs"
        )
        if not handoff_path.is_file() or not handoff_path.read_text(encoding="utf-8").strip():
            raise TaskError(f"缺少有效交接文件: {handoff_path}")
        if data.get("dev_record") == "required":
            dev_path = _process_file(
                project_path, bundle, task_id, dev_record, "dev-record.md", "dev-records"
            )
            if not dev_path.is_file() or not dev_path.read_text(encoding="utf-8").strip():
                raise TaskError(f"缺少开发记录: {dev_path}")

    # MFP-0026：BLOCKED 提交转 manager 裁决，不推进独立评审。
    # 显式 --blocked 优先；否则从 handoff 结论识别。
    is_blocked = False
    if data.get("kind") != "review":
        is_blocked = (
            bool(blocked) if blocked is not None else _handoff_blocked(handoff_path)
        )

    if data.get("release_version") and data.get("kind") != "review" and not is_blocked:
        release_errors = release_task_errors(data)
        if release_errors:
            raise TaskError(
                "release task 交接前必须补全: " + "；".join(release_errors)
            )

    if data.get("kind") == "fix" and not is_blocked:
        fix_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (bundle / "dev-record.md", handoff_path)
            if path.is_file()
        )
        missing = [keyword for keyword in ("根因", "修复", "回归") if keyword not in fix_text]
        if missing:
            raise TaskError("fix 任务缺少交接章节关键字: " + "、".join(missing))

    if data.get("kind") != "review":
        # 证据 diff 覆盖任务全生命周期；越界/并行隔离仍由 owned + 快照校验
        evidence_paths = _task_diff_paths(
            Path(project).expanduser().resolve(), data, resolve_contract(project)
        )
        _capture_diff(
            Path(project).expanduser().resolve(),
            bundle / "evidence" / "diff.patch",
            paths=evidence_paths,
        )
        _record_submitted_files(
            bundle, task_id, Path(snapshot_context.get("root") or project_path), owned
        )

    if is_blocked:
        contract = resolve_contract(project)
        handoff_text = (
            handoff_path.read_text(encoding="utf-8")
            if handoff_path is not None and handoff_path.is_file()
            else ""
        )
        mfp_refs = sorted(
            set(re.findall(r"MFP-(?:[A-Za-z0-9]+-)*\d{4}", handoff_text))
        )
        blocked_evidence = bundle / "evidence" / "blocked.json"
        blocked_evidence.parent.mkdir(parents=True, exist_ok=True)
        blocked_evidence.write_text(
            json.dumps(
                {
                    "task": task_id,
                    "reason": "worker BLOCKED（--blocked 或 handoff）",
                    "violations": violations,
                    "isolated_from": attributed,
                    "mfp": mfp_refs,
                    "recorded_at": _now(),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        attempts = data.get("attempts") if isinstance(data.get("attempts"), list) else []
        attempt_count = int(
            data.get("attempt_count")
            if data.get("attempt_count") is not None
            else len(attempts)
        )
        if data.get("attempt_count") is not None and attempt_count != len(attempts):
            raise TaskError(
                f"attempt_count={attempt_count} 与 attempts 条目数 {len(attempts)} 不一致；"
                "请如实记录尝试内容/结果"
            )
        if attempt_count >= 3:
            research_text = "\n".join(
                item.read_text(encoding="utf-8")
                for item in (
                    bundle / "dev-record.md",
                    bundle / "handoff.md",
                )
                if item.is_file()
            ).lower()
            research_groups = {
                "官方文档/规范/RFC": ("官方", "规范", "rfc", "官方文档"),
                "GitHub issues/discussions/源码": ("github",),
                "知名论坛/社区": ("论坛", "stack overflow", "社区", "discussion"),
            }
            missing = [
                label
                for label, keywords in research_groups.items()
                if not any(word in research_text for word in keywords)
            ]
            if missing:
                raise TaskError(
                    f"attempt_count={attempt_count}（3 次仍未解决）必须附研究证据，"
                    "禁止猜测继续；缺少: " + "、".join(missing)
                )
        data["status"] = "blocked"
        data["submitted_at"] = _now()
        if actor:
            data["implemented_by"] = actor
        data["implemented_session_id"] = roles.current_session_id()
        data["next_owner"] = "manager"
        data["lease"] = None
        data["evidence_summary"] = _evidence_summary(bundle)
        _save(path, data)
        ledger_append(
            contract,
            {
                "event": "task.blocked",
                "task": task_id,
                "next_owner": "manager",
                "from": "in_progress",
                "to": "blocked",
                "violations": violations,
                "isolated": attributed,
                "mfp": mfp_refs,
                "evidence_digest": _evidence_digest(bundle),
                "evidence_tree_digest": data["evidence_summary"]["tree_digest"],
                "text": "worker BLOCKED 提交；请 manager 裁决改卡/扩 allowed_paths/CHG/新卡，"
                "评审任务不自动推进",
            },
        )
        refresh_current(contract)
        return data

    data["evidence_summary"] = _evidence_summary(bundle)
    evidence_warnings = _evidence_organization_warnings(bundle, data)
    if evidence_warnings:
        data["evidence_warnings"] = evidence_warnings
        ledger_append(
            contract,
            {
                "event": "task.evidence.warning",
                "task": task_id,
                "warnings": evidence_warnings,
            },
        )

    data["status"] = "submitted"
    data["submitted_at"] = _now()
    if actor:
        if data.get("kind") == "review":
            data["reviewed_by"] = actor
            data["reviewed_session_id"] = roles.current_session_id()
        else:
            data["implemented_by"] = actor
            data["implemented_session_id"] = roles.current_session_id()
    if data.get("kind") == "review":
        data["next_owner"] = "manager"
    elif data.get("reviewed_by_task"):
        data["next_owner"] = "worker"
        review_path, review_task = load_task(project, str(data["reviewed_by_task"]))
        review_task["status"] = "ready"
        review_task["next_owner"] = reviewer_role(data)
        review_task["dispatch"] = {
            "host": roles.current_host(),
            "spawn_state": "spawn-requested",
            "requested_at": _now(),
            "owner": None,
            "session_id": None,
            "reviewer_role": reviewer_role(data),
            "note": (
                "mf task submit 自动触发派发请求；宿主未拉起前保持 "
                "spawn-requested，不得伪装已执行"
            ),
        }
        # R1：新一轮复审开始前清理上一轮 verdict，避免 prompt/state 读陈旧值
        review_task["review_verdict"] = None
        review_task["accepted_at"] = None
        review_task["acceptance_note"] = None
        data["review_verdict"] = None
        _save(review_path, review_task)
    else:
        data["next_owner"] = "manager"
    data["lease"] = None
    _save(path, data)
    ledger_append(
        resolve_contract(project),
        {
            "event": "task.submit",
            "task": task_id,
            "next_owner": data["next_owner"],
            "from": "in_progress",
            "to": "submitted",
            "evidence_digest": _evidence_digest(bundle),
            "evidence_tree_digest": data["evidence_summary"]["tree_digest"],
        },
    )
    if data.get("kind") == "review":
        review_verdict = _read_review_verdict(bundle)
        # MFP-0038：review 提交即触发目标回流，不等 manager accept。
        # MF_LEGACY_REWORK=1 保留旧 manager 裁决门一版（回滚通道）。
        if (
            review_verdict == "NEEDS_REWORK"
            and os.environ.get("MF_LEGACY_REWORK") != "1"
        ):
            rework_decision = _route_rework_from_review(
                project,
                task_id,
                path,
                data,
                review_verdict,
                trigger="submit",
            )
            if rework_decision is not None:
                data["rework_decision"] = rework_decision
                _save(path, data)
    refresh_current(resolve_contract(project))
    return data


REVIEW_FILES = ("review.md", "review-handoff.md")


def _review_files_baseline(bundle: Path) -> dict[str, dict[str, Any]]:
    """start 时记录 review 文件基线（mtime/digest），提交时校验本轮更新。"""
    baseline: dict[str, dict[str, Any]] = {}
    for name in REVIEW_FILES:
        path = bundle / name
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        baseline[name] = {
            "mtime_ns": stat.st_mtime_ns,
            "digest": _content_hash(path),
        }
    return baseline


def _review_round_errors(
    bundle: Path,
    baseline: Any,
    *,
    label: str,
) -> list[str]:
    """T051 R2：review/verify 提交必须证明本轮文件已更新（多轮/多阶段模板）。

    基线缺失（旧任务/旧阶段）跳过，保持只读兼容；基线存在时要求文件
    mtime 更新或内容 digest 变化，否则拒绝沿用上一轮评审文件。
    """
    if not isinstance(baseline, dict) or not baseline:
        return []
    errors: list[str] = []
    for name in REVIEW_FILES:
        path = bundle / name
        if not path.is_file():
            continue
        recorded = baseline.get(name)
        if not isinstance(recorded, dict):
            # start 时文件不存在 → 本轮新建，视为已更新。
            continue
        try:
            current_mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        current_digest = _content_hash(path)
        old_digest = str(recorded.get("digest") or "")
        try:
            old_mtime = int(recorded.get("mtime_ns") or 0)
        except (TypeError, ValueError):
            old_mtime = 0
        if current_digest and old_digest and current_digest != old_digest:
            continue
        if current_mtime > old_mtime:
            continue
        errors.append(
            f"{name} 本轮未更新（{label}）：仍是 start 前的旧内容；"
            "请在本轮 start 后重写评审文件并写本轮结论/round"
        )
    return errors


# MFP-0135：verdict 行支持 Markdown 加粗/斜体/反引号包裹（`verdict: **PASS**`）。
REVIEW_VERDICT_RE = re.compile(
    r"(?im)^\s*(?:>\s*|[-*]\s*)?(?:\*\*|__|`)?\s*(?:verdict|结论)"
    r"\s*(?:\*\*|__|`)?\s*[:=：]\s*(?:\*\*|__|`|\*|_)?\s*"
    r"(PASS_WITH_RISK|NEEDS_REWORK|BLOCKED|PASS)"
    r"\s*(?:\*\*|__|`|\*|_)?(?=[\s(（,，;；。]|$)",
)
# 多轮：`## Round 2` / `round: 2` / `第 2 轮`；取最大轮次的 verdict。
_REVIEW_ROUND_RE = re.compile(
    r"(?im)(?:^|\s)(?:##\s*)?round\s*[:=]?\s*(\d+)"
    r"|第\s*(\d+)\s*轮",
)
_VERDICT_WORD_RE = re.compile(r"\b(PASS_WITH_RISK|NEEDS_REWORK|BLOCKED|PASS)\b")


def _review_verdict_round(text: str, position: int) -> int:
    """verdict 声明之前的最近 round 标记（无标记返回 0）。"""
    value = 0
    for match in _REVIEW_ROUND_RE.finditer(text, 0, position):
        raw = match.group(1) or match.group(2)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
    return value


def _read_review_verdict(bundle: Path) -> str | None:
    """解析评审结论（MFP-0135）。

    - 显式 ``verdict:``/``结论：`` 行支持 Markdown 加粗/斜体/反引号包裹；
    - 多轮时以最大 round 的声明为准（旧轮 NEEDS_REWORK 不阻塞当前 PASS）；
      无 round 标记时取最后一次声明（评审文件后写内容为当前轮）；
    - 只有完全没有显式声明时才回退关键词扫描，且取最后一次出现的结论，
      避免历史轮次里的 NEEDS_REWORK 覆盖当前 PASS。
    """
    for name in ("review-handoff.md", "review.md"):
        path = bundle / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        matched: list[tuple[int, int, str]] = [
            (
                _review_verdict_round(text, match.start()),
                match.start(),
                match.group(1).upper(),
            )
            for match in REVIEW_VERDICT_RE.finditer(text)
        ]
        if matched:
            ranked = max(matched, key=lambda item: (item[0], item[1]))
            return ranked[2]
        words = list(_VERDICT_WORD_RE.finditer(text))
        if words:
            return words[-1].group(1).upper()
    return None


_WRAP_RE = r"(?:\*\*|__|`)?"


REWORK_SCOPE_RE = re.compile(
    rf"^\s*(?:>\s*|[-*]\s*)?{_WRAP_RE}rework_scope{_WRAP_RE}\s*[:=]\s*"
    rf"{_WRAP_RE}(in-scope|out-of-scope|disputed){_WRAP_RE}\s*$",
    re.IGNORECASE | re.MULTILINE,
)
REWORK_REQUIRES_RE = re.compile(
    rf"^\s*(?:>\s*|[-*]\s*)?{_WRAP_RE}rework_requires{_WRAP_RE}\s*[:=]\s*(.*?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
REWORK_ITEMS_RE = re.compile(
    rf"^\s*(?:>\s*|[-*]\s*)?{_WRAP_RE}rework_items{_WRAP_RE}\s*[:=]\s*(.*?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_REWORK_SECTION_RE = re.compile(
    r"^##\s*必须整改项\s*$(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL
)
_REWORK_ITEM_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*")
# 支持 R1、R1a、M1a、BUG-0018、CHG-0004、T035 等整改项 ID（MFP-0037/0038）
_REWORK_ITEM_TOKEN_RE = re.compile(
    r"^([A-Za-z]{1,6}[A-Za-z0-9]*(?:-\d{1,4})?(?:\d{1,4}[A-Za-z]?)?)"
    r"(?=[\s:：、,，.。)）（(]|$)"
)
_REWORK_HEADING_RE = re.compile(r"^#{3,6}\s+(\S+)")
REWORK_SUMMARY_RE = re.compile(
    rf"^\s*(?:>\s*|[-*]\s*)?{_WRAP_RE}rework_summary{_WRAP_RE}\s*[:=]\s*(.*?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_REWORK_SUMMARY_DOTTED_RE = re.compile(
    r"^\s*(?:>\s*|[-*]\s*)?rework_summary[._]"
    r"(reason|risk|impact|expectation|原因|问题影响|影响|期望结果|期望)"
    r"\s*[:：=]\s*(.*?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
REWORK_SUMMARY_FIELD_RE = re.compile(
    r"^\s*(?:>\s*|[-*]\s*)?(?:rework_summary[._])?"
    r"(reason|risk|impact|expectation|原因|问题影响|影响|期望结果|期望)"
    r"\s*[:：=]\s*(.*?)\s*$",
    re.IGNORECASE,
)
_REWORK_SUMMARY_KEYS = ("reason", "risk", "impact", "expectation")
_REWORK_SUMMARY_ALIASES = {
    "reason": "reason",
    "原因": "reason",
    "risk": "risk",
    "风险": "risk",
    "impact": "impact",
    "影响": "impact",
    "问题影响": "impact",
    "expectation": "expectation",
    "期望": "expectation",
    "期望结果": "expectation",
}


def _split_rework_list(raw: str) -> list[str]:
    raw = raw.strip().strip("[]")
    if not raw or raw.lower() in {"none", "无", "-", "n/a"}:
        return []
    return [
        item.strip().strip("`*_")
        for item in re.split(r"[,，;\s]+", raw)
        if item.strip()
    ]


def _read_rework_scope(bundle: Path) -> dict[str, Any]:
    """解析 review-handoff 的整改范围声明（MFP-0015/MFP-0037）。

    缺少 rework_scope 或非 in-scope 时不自动回流；rework_requires 仅标注
    范围外事项，由 manager 另开单，不阻塞范围内返工。
    """
    path = bundle / "review-handoff.md"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    scope_match = REWORK_SCOPE_RE.search(text)
    requires_match = REWORK_REQUIRES_RE.search(text)
    items_match = REWORK_ITEMS_RE.search(text)
    requires = _split_rework_list(requires_match.group(1)) if requires_match else []
    items: list[str] = []
    if items_match:
        items.extend(_split_rework_list(items_match.group(1)))
    section = _REWORK_SECTION_RE.search(text)
    if section:
        for line in section.group(1).splitlines():
            raw = line.strip()
            if raw.startswith("|"):
                cells = [cell.strip() for cell in raw.strip("|").split("|")]
                cell = cells[0].strip("`*_ ") if cells else ""
                if not cell or cell.upper() == "ID" or set(cell) <= set("-: "):
                    continue
                if _REWORK_ITEM_ID_RE.fullmatch(cell):
                    items.append(cell)
                else:
                    # MFP-0038：表格首列允许 `R4（in-scope）` 等括号说明
                    token = _REWORK_ITEM_TOKEN_RE.match(cell)
                    if token:
                        items.append(token.group(1))
            elif raw.startswith(("-", "*")):
                body = raw.lstrip("-* ").strip().strip("`*_ ")
                if body.startswith("[") and "]" in body:
                    body = body.split("]", 1)[1].strip().strip("`*_ ")
                token = _REWORK_ITEM_TOKEN_RE.match(body)
                if token:
                    items.append(token.group(1))
    # MFP-0038：支持 `### R4（in-scope）` / `### R4(in-scope)` 小节（全角括号/无空格）
    for line in text.splitlines():
        raw = line.strip()
        if not raw.startswith("#"):
            continue
        heading = _REWORK_HEADING_RE.match(raw)
        if heading is None:
            continue
        token = _REWORK_ITEM_TOKEN_RE.match(heading.group(1))
        if token:
            items.append(token.group(1))
    deduped = list(dict.fromkeys(item for item in items if item))
    return {
        "scope": scope_match.group(1).lower() if scope_match else None,
        "requires": requires,
        "requires_declared": requires_match is not None,
        "items": deduped,
    }


def _clean_summary_value(raw: str) -> str:
    value = str(raw or "").strip().strip("`*_").strip()
    if not value or value.lower() in {"-", "none", "n/a", "todo", "待补", "待定"}:
        return ""
    if value.startswith("{") and value.endswith("}"):
        return ""
    if value.startswith("<") and value.endswith(">"):
        return ""
    return value


def _read_rework_summary(bundle: Path) -> tuple[dict[str, str], list[str]]:
    """解析 review-handoff/review 的人话返工说明（MFP-0037）。

    支持 inline 映射（``rework_summary: {reason: ..., risk: ...}``）、
    ``rework_summary:`` 后的缩进键值块，以及 ``rework_summary.reason: ...``
    独立行；中英文键名均可。返回 (字段值, 缺失字段列表)。
    """
    values: dict[str, str] = {}

    def record(name: str, raw: str) -> None:
        key = _REWORK_SUMMARY_ALIASES.get(str(name or "").strip().lower())
        value = _clean_summary_value(raw)
        if key and value:
            values.setdefault(key, value)

    for name in ("review-handoff.md", "review.md"):
        path = bundle / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for match in _REWORK_SUMMARY_DOTTED_RE.finditer(text):
            record(match.group(1), match.group(2))
        lines = text.splitlines()
        for index, line in enumerate(lines):
            match = REWORK_SUMMARY_RE.match(line)
            if not match:
                continue
            tail = match.group(1).strip()
            if tail.startswith("{"):
                for part in re.split(r"[,，;；]\s*", tail.strip("{}")):
                    field = REWORK_SUMMARY_FIELD_RE.match(part)
                    if field:
                        record(field.group(1), field.group(2))
                continue
            for follow in lines[index + 1 :]:
                if not follow.strip():
                    break
                stripped = follow.lstrip()
                if not (
                    follow.startswith((" ", "\t"))
                    or stripped.startswith((">", "-", "*"))
                ):
                    break
                field = REWORK_SUMMARY_FIELD_RE.match(follow)
                if field:
                    record(field.group(1), field.group(2))
    missing = [key for key in _REWORK_SUMMARY_KEYS if not values.get(key)]
    return values, missing


def _rework_plan(
    data: dict[str, Any],
    scope: dict[str, Any],
    *,
    summary_missing: list[str] | None = None,
    legacy: bool = False,
) -> dict[str, Any]:
    """判断 review NEEDS_REWORK 是否满足自动回流条件（MFP-0037）。

    新流程：所有风险级别直接回流实现 worker；``rework_requires``（needs）
    只做范围外标注，由 manager 另开单，不阻塞范围内返工。
    ``legacy=True`` 保留旧 manager 裁决门一版（高风险/新验收需 manager）。
    """
    reasons: list[str] = []
    risk = str((data.get("risk") or {}).get("level") or "")
    if legacy:
        if risk in {"high", "critical"}:
            reasons.append("高风险/关键任务保留 manager 裁决（--legacy-rework）")
        if not scope.get("requires_declared"):
            reasons.append("review-handoff 未声明 rework_requires（--legacy-rework）")
        elif scope.get("requires"):
            reasons.append(
                "需要新验收/BUG/MFP/CHG（--legacy-rework）: "
                + ", ".join(scope["requires"])
            )
    if str(data.get("status")) not in {"submitted", "rejected"}:
        reasons.append(f"任务状态 {data.get('status')} 不自动回流")
    if scope.get("scope") != "in-scope":
        reasons.append("整改项未声明全部在原 acceptance/scope 内（rework_scope: in-scope）")
    if summary_missing:
        reasons.append(
            "review-handoff 缺少 rework_summary 人话说明: "
            + ", ".join(summary_missing)
        )
    if not scope.get("items"):
        reasons.append("review-handoff 未列出必须整改项")
    return {"auto": not reasons, "reason": "；".join(reasons) or None}


def _review_task_needs_rework(
    review_task: dict[str, Any] | None,
    review_path: Path | None,
) -> bool:
    """判断关联 review 当前是否仍处于 NEEDS_REWORK（state 统一口径）。"""
    return review_needs_rework(
        review_task, review_path.parent if review_path is not None else None
    )


def _needs_rework_link(
    project: str | Path, data: dict[str, Any]
) -> tuple[bool, dict[str, Any] | None, Path | None]:
    review_id = data.get("reviewed_by_task")
    if not review_id:
        return False, None, None
    try:
        review_path, review_task = load_task(project, str(review_id))
    except TaskError:
        return False, None, None
    return _review_task_needs_rework(review_task, review_path), review_task, review_path


def _clear_stale_rework(data: dict[str, Any], reason: str) -> bool:
    """清理目标卡上的陈旧 review_verdict，并标记 rework 链接已失效。"""
    cleared = bool(data.get("review_verdict")) or isinstance(data.get("rework"), dict)
    data["review_verdict"] = None
    rework = data.get("rework")
    if isinstance(rework, dict):
        rework["stale"] = True
        rework["stale_reason"] = reason
    return cleared


def _active_rework_review(
    target: dict[str, Any], review_id: str
) -> dict[str, Any] | None:
    """目标已在返工（in_progress 且 rework 关联同一 review）时返回 rework 元数据。"""
    if target.get("status") != "in_progress":
        return None
    rework = target.get("rework")
    if not isinstance(rework, dict):
        return None
    if str(rework.get("review_task") or "") != str(review_id):
        return None
    return rework


def _evidence_digest(bundle: Path) -> str:
    digest = hashlib.sha256()
    for name in (
        "dev-record.md",
        "handoff.md",
        "review.md",
        "review-handoff.md",
        "evidence/diff.patch",
        "evidence/ownership.json",
    ):
        path = bundle / name
        if path.is_file():
            digest.update(name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _evidence_tree_digest(bundle: Path) -> str:
    """0143：证据树摘要 digest（文件名 + 单文件 sha256，不含 payload 正文）。

    与 `_evidence_index_lines` 的逐文件 sha256 对应，便于评审复核；原始日志
    不以正文形式进入 packet/摘要。
    """
    digest = hashlib.sha256()
    for path in _evidence_files(bundle):
        relative = path.relative_to(bundle).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update((_content_hash(path) or "sha256:unavailable").encode("utf-8"))
    return digest.hexdigest()[:16]


def _evidence_summary(bundle: Path) -> dict[str, Any]:
    """0143：提交时的证据摘要（文件数/字节/raw 产物数/tree digest/阈值）。"""
    files = _evidence_files(bundle)
    total_bytes = sum(path.stat().st_size for path in files)
    raw_files = [
        path for path in files if path.suffix.lower() in process_doctor.EVIDENCE_RAW_SUFFIXES
    ]
    return {
        "files": len(files),
        "bytes": total_bytes,
        "raw_files": len(raw_files),
        "raw_bytes": sum(path.stat().st_size for path in raw_files),
        "tree_digest": _evidence_tree_digest(bundle),
        "thresholds": {
            "max_files": process_doctor.EVIDENCE_MAX_FILES,
            "max_file_bytes": process_doctor.EVIDENCE_MAX_FILE_BYTES,
            "max_total_bytes": process_doctor.EVIDENCE_MAX_TOTAL_BYTES,
        },
    }


def _record_review_round(
    review_data: dict[str, Any], verdict: str, *, rework_count: Any = None
) -> None:
    """同一 review 记录 rounds[]；多轮不新建文件（DP-PROC-01）。"""
    rounds = review_data.get("rounds")
    rounds = list(rounds) if isinstance(rounds, list) else []
    number = len(rounds) + 1
    rounds.append(
        {
            "round": number,
            "verdict": verdict,
            "rework_count": int(rework_count) if rework_count is not None else None,
            "at": _now(),
        }
    )
    review_data["rounds"] = rounds
    review_data["round"] = number


def _route_rework_from_review(
    project: str | Path,
    review_id: str,
    review_bundle: Path,
    review_data: dict[str, Any],
    verdict: str,
    *,
    legacy_rework: bool = False,
    trigger: str = "submit",
) -> dict[str, Any] | None:
    """按评审结论处理目标实现任务；review submit/accept 共用（MFP-0038）。

    NEEDS_REWORK 范围门通过时，目标直接 rejected/rework、next_owner=实现
    worker，不依赖 manager accept；已开始的返工只确认，不回退状态。
    """
    target_id = review_data.get("reviews")
    if not target_id:
        return None
    target_path, target = load_task(project, str(target_id))
    target["review_verdict"] = verdict
    matched_rework = _active_rework_review(target, review_id)
    if matched_rework is not None:
        lease_valid = not _lease_expired(target)
        matched_rework["review_status"] = "accepted"
        matched_rework["review_verdict"] = verdict
        matched_rework["review_accepted_at"] = _now()
        target["next_owner"] = "worker" if lease_valid else "manager"
        lease = target.get("lease") if isinstance(target.get("lease"), dict) else {}
        decision = {
            "task": str(target_id),
            "auto": False,
            "already_in_progress": True,
            "lease_valid": lease_valid,
            "verdict": verdict,
            "reason": None,
            "items": matched_rework.get("items") or [],
            "allowed_paths": matched_rework.get("allowed_paths") or [],
            "status": target.get("status"),
            "next_owner": target.get("next_owner"),
            "lease": lease.get("expires_at"),
            "decision": matched_rework.get("decision"),
        }
        _save(target_path, target)
        ledger_append(
            resolve_contract(project),
            {
                "event": "task.rework.confirm",
                "task": str(target_id),
                "review_task": review_id,
                "verdict": verdict,
                "status": decision["status"],
                "next_owner": decision["next_owner"],
                "lease": decision["lease"],
                "lease_valid": lease_valid,
                "decision": decision["decision"],
                "notify": ["manager"],
                "trigger": trigger,
                "from": "in_progress",
                "to": "in_progress",
            },
        )
        return decision

    existing = target.get("rework")
    if (
        isinstance(existing, dict)
        and str(existing.get("review_task") or "") == str(review_id)
        and target.get("status") == "rework"
    ):
        # submit 已自动回流；accept 仅确认 verdict，不重复开单/计数
        _save(target_path, target)
        return {
            "task": str(target_id),
            "auto": bool(existing.get("auto")),
            "already_routed": True,
            "verdict": verdict,
            "reason": existing.get("reason"),
            "items": existing.get("items") or [],
            "allowed_paths": existing.get("allowed_paths") or [],
            "status": target.get("status"),
            "next_owner": target.get("next_owner"),
            "risk_level": str((target.get("risk") or {}).get("level") or ""),
            "requires": existing.get("requires") or [],
            "rework_summary": existing.get("rework_summary") or {},
            "summary_missing": existing.get("summary_missing") or [],
        }

    if verdict != "NEEDS_REWORK":
        target["next_owner"] = "manager"
        stale_rework = target.get("rework")
        if (
            isinstance(stale_rework, dict)
            and str(stale_rework.get("review_task") or "") == str(review_id)
        ):
            # STATE-R06：复审通过后上一轮返工已关闭；只标记失效，不写回流事件。
            stale_rework["stale"] = True
            stale_rework["stale_reason"] = f"复审 verdict={verdict}，返工已关闭"
        _record_review_round(review_data, verdict, rework_count=target.get("rework_count"))
        _save(target_path, target)
        return None

    existing = target.get("rework")
    if (
        isinstance(existing, dict)
        and str(existing.get("review_task") or "") == str(review_id)
        and target.get("status") == "blocked"
        and existing.get("escalated")
    ):
        # 第 3 次已升级人工：accept 复审不重复计数/自动 spawn，只确认升级状态
        _save(target_path, target)
        return {
            "task": str(target_id),
            "auto": False,
            "escalated": True,
            "already_escalated": True,
            "verdict": verdict,
            "reason": existing.get("reason"),
            "items": existing.get("items") or [],
            "allowed_paths": existing.get("allowed_paths") or [],
            "status": target.get("status"),
            "next_owner": target.get("next_owner"),
            "risk_level": str((target.get("risk") or {}).get("level") or ""),
            "requires": existing.get("requires") or [],
            "rework_summary": existing.get("rework_summary") or {},
            "summary_missing": existing.get("summary_missing") or [],
            "rework_count": target.get("rework_count"),
        }

    target["next_owner"] = "manager"
    scope = _read_rework_scope(review_bundle.parent)
    summary, summary_missing = _read_rework_summary(review_bundle.parent)
    previous_count = int(target.get("rework_count") or 0)
    rework_count = previous_count + 1
    target["rework_count"] = rework_count
    _record_review_round(review_data, verdict, rework_count=rework_count)
    escalated = rework_count >= 3
    plan = _rework_plan(
        target,
        scope,
        summary_missing=summary_missing,
        legacy=legacy_rework,
    )
    if escalated:
        plan = {
            "auto": False,
            "reason": (
                f"第 {rework_count} 次 NEEDS_REWORK：停止自动循环，升级 manager/user；"
                "需输出轮次摘要/根因假设/选项，人工决定前不再自动 spawn reviewer"
            ),
        }
    target["rework"] = {
        "review_task": review_id,
        "review_verdict": verdict,
        "scope": scope.get("scope"),
        "requires": scope.get("requires") or [],
        "items": scope.get("items") or [],
        "allowed_paths": list(target.get("allowed_paths") or []),
        "rework_summary": summary,
        "summary_missing": summary_missing,
        "decision": "auto" if plan["auto"] else "manager",
        "auto": plan["auto"],
        "reason": plan["reason"],
        "rework_count": rework_count,
        "escalated": escalated,
        "opened_at": _now() if plan["auto"] else None,
        "notify": ["manager"],
        "lease": None,
    }
    if plan["auto"]:
        target["status"] = "rework"
        target["next_owner"] = "worker"
    elif escalated:
        target["status"] = "blocked"
        target["next_owner"] = "manager"
    _save(target_path, target)

    decision = {
        "task": str(target_id),
        "auto": plan["auto"],
        "reason": plan["reason"],
        "items": target["rework"]["items"],
        "allowed_paths": target["rework"]["allowed_paths"],
        "status": target.get("status"),
        "next_owner": target.get("next_owner"),
        "risk_level": str((target.get("risk") or {}).get("level") or ""),
        "requires": target["rework"]["requires"],
        "rework_summary": summary,
        "summary_missing": summary_missing,
        "rework_count": rework_count,
        "escalated": escalated,
    }
    contract = resolve_contract(project)
    if decision["auto"]:
        # 自动回流链路：submitted → rejected（范围门通过）→ rework
        ledger_append(
            contract,
            {
                "event": "task.reject",
                "task": str(target_id),
                "reason": "review NEEDS_REWORK：整改项在范围内，自动回流",
                "review_task": review_id,
                "auto": True,
                "trigger": trigger,
                "from": "submitted",
                "to": "rejected",
            },
        )
        ledger_append(
            contract,
            {
                "event": "task.rework.auto",
                "task": str(target_id),
                "review_task": review_id,
                "verdict": verdict,
                "risk_level": decision.get("risk_level"),
                "items": decision["items"],
                "allowed_paths": decision["allowed_paths"],
                "requires": decision.get("requires") or [],
                "next_owner": decision.get("next_owner"),
                "decision": "auto",
                "notify": ["manager"],
                "trigger": trigger,
                "from": "rejected",
                "to": "rework",
            },
        )
    ledger_append(
        contract,
        {
            "event": "task.rework.open"
            if decision["auto"]
            else "task.rework.decision_required",
            "task": str(target_id),
            "review_task": review_id,
            "decision": "auto" if decision["auto"] else "manager",
            "reason": decision["reason"],
            "items": decision["items"],
            "allowed_paths": decision["allowed_paths"],
            "notify": ["manager"],
            "trigger": trigger,
            "from": "rejected" if decision["auto"] else "submitted",
            "to": "rework" if decision["auto"] else (
                "blocked" if decision["escalated"] else "submitted"
            ),
        },
    )
    if decision["escalated"]:
        ledger_append(
            contract,
            {
                "event": "review.rework.escalate",
                "task": str(target_id),
                "review_task": review_id,
                "rework_count": decision["rework_count"],
                "rounds": review_data.get("rounds") or [],
                "reason": decision["reason"],
                "next_owner": "manager",
                "notify": ["manager", "user"],
            },
        )
    return decision


def accept_task(
    project: str | Path,
    task_id: str,
    *,
    verdict: str = "PASS",
    note: str | None = None,
    user_approved_by: str | None = None,
    legacy_rework: bool = False,
) -> dict[str, Any]:
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    if _pipeline_of(data) is not None:
        return _accept_pipeline_stage(
            project,
            task_id,
            path,
            data,
            verdict=verdict,
            note=note,
            user_approved_by=user_approved_by,
        )
    if data.get("status") != "submitted":
        raise TaskError(f"任务 {task_id} 当前状态 {data.get('status')} 不能 accept")
    if verdict not in {"PASS", "PASS_WITH_RISK", "NEEDS_REWORK", "BLOCKED"}:
        raise TaskError("verdict 非法")

    if data.get("kind") == "review":
        recorded = _read_review_verdict(path.parent)
        if recorded is None:
            raise TaskError("评审任务缺少 verdict：在 review-handoff.md 写明结论")
        if recorded != verdict:
            raise TaskError(f"评审文件结论为 {recorded}，与 accept verdict {verdict} 不一致")
        data["review_verdict"] = verdict
        data["status"] = "accepted"
        data["next_owner"] = "manager"
        data["accepted_at"] = _now()
        data["acceptance_note"] = note
        rework_decision = _route_rework_from_review(
            project,
            task_id,
            path,
            data,
            verdict,
            legacy_rework=legacy_rework,
            trigger="accept",
        )
        if rework_decision is not None and data.get("reviews"):
            data["rework_target"] = str(data["reviews"])
        elif rework_decision is None:
            # STATE-R06：复审通过时不得保留上一轮 NEEDS_REWORK 决策。
            data.pop("rework_decision", None)
            data.pop("rework_target", None)
        _save(path, data)
        # 回流/确认 ledger 由 _route_rework_from_review 记录（MFP-0038）
        ledger_append(
            resolve_contract(project),
            {
                "event": "review.verdict",
                "review_task": task_id,
                "task": str(data.get("reviews") or "") or None,
                "verdict": verdict,
                "risk_level": (rework_decision or {}).get("risk_level"),
                "auto": bool(rework_decision.get("auto"))
                if isinstance(rework_decision, dict)
                else False,
                "next_owner": (rework_decision or {}).get("next_owner"),
                "from": "submitted",
                "to": "accepted",
            },
        )
        ledger_append(
            resolve_contract(project),
            {"event": "task.accept", "task": task_id, "kind": "review", "verdict": verdict, "from": "submitted", "to": "accepted"},
        )
        refresh_current(resolve_contract(project))
        if rework_decision is not None:
            data["rework_decision"] = rework_decision
        return data

    if str((data.get("risk") or {}).get("level")) == "critical" and not user_approved_by:
        raise TaskError("critical 任务需要用户验收：--user-approved-by <用户/记录>")
    if user_approved_by:
        data["user_approved_by"] = user_approved_by
        data["user_approved_at"] = _now()

    review_id = data.get("reviewed_by_task")
    if review_id:
        review_path, review_task = load_task(project, str(review_id))
        _require_executable(resolve_contract(project), review_path, review_task)
        review_status = str(review_task.get("status") or "unknown")
        if review_status != "accepted":
            hint = (
                "；review 已取消/拒绝，请重新评审或由 manager 记录裁决"
                if review_status in {"cancelled", "rejected"}
                else "；先 mf task start/submit/accept 完成评审"
            )
            raise TaskError(
                f"必须先接受 review 任务 {review_id}（当前 {review_status}）{hint}"
            )
        if review_task.get("review_verdict") not in {"PASS", "PASS_WITH_RISK"}:
            raise TaskError(
                f"review 任务 {review_id} 结论不是 PASS"
                f"（当前 {review_task.get('review_verdict')}）"
            )

    data["status"] = "accepted"
    data["next_owner"] = "manager"
    data["accepted_at"] = _now()
    data["acceptance_note"] = note
    data["acceptance_verdict"] = verdict
    _save(path, data)
    contract = resolve_contract(project)
    _mark_task_fixes(contract, data, task_id)
    ledger_append(
        contract,
        {"event": "task.accept", "task": task_id, "verdict": verdict, "fixes": data.get("fixes") or [], "from": "submitted", "to": "accepted"},
    )
    refresh_current(contract)
    return data


def _cancel_ready_owned_task(
    project: str | Path,
    task_id: str,
    path: Path,
    data: dict[str, Any],
    *,
    reason: str,
    action: str,
    role: str,
) -> dict[str, Any]:
    """manager 取消自己拥有的 ready/draft 任务（BUG-0009 A2 / MFP-0130）。

    review 卡取消为 cancelled，并解除目标任务的评审门（reviewed_by_task 置空），
    避免 ready/draft 卡无人可执行造成死锁；verify/document/decision 置 rejected。
    review 卡由 manager 派发（executor 可为独立 worker），manager 可取消；
    其他非实现类卡仍要求 executor_role=manager。
    """
    kind = str(data.get("kind") or "")
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    if role != "manager":
        raise TaskError(
            f"{action} ready 任务只允许 manager 取消其拥有的任务（当前 {role}）", 3
        )
    status = str(data.get("status") or "")
    if status not in {"ready", "draft"}:
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不能 {action}；只有 ready/draft 可由 manager 取消",
            3,
        )
    owner = str(data.get("owner_role") or executor)
    if kind != "review" and (
        executor != "manager"
        or owner != "manager"
        or kind not in MANAGER_EXECUTABLE_KINDS
    ):
        raise TaskError(
            f"任务 {task_id} 的 executor_role={executor} kind={kind}；"
            f"manager 只能 {action} 自己拥有的 review/verify/document/decision "
            "ready/draft 任务；worker/designer 任务请由其执行者开始或另开 CHG",
            3,
        )
    if not str(reason or "").strip():
        raise TaskError(f"{action} 必须提供 --reason")
    contract = resolve_contract(project)
    linked_target: str | None = None
    if kind == "review" and data.get("reviews"):
        target_id = str(data["reviews"])
        target_path, target = load_task(project, target_id)
        if str(target.get("reviewed_by_task") or "") == task_id:
            target["reviewed_by_task"] = None
            target["review_verdict"] = None
            target["next_owner"] = "manager"
            _clear_stale_rework(
                target, f"review {task_id} 在执行前被 manager {action} 取消"
            )
            _save(target_path, target)
            linked_target = target_id
            ledger_append(
                contract,
                {
                    "event": "review.unlink",
                    "review_task": task_id,
                    "task": target_id,
                    "reason": str(reason).strip(),
                },
            )
    data["status"] = "cancelled" if kind == "review" else "rejected"
    data["next_owner"] = "manager"
    data["rejection_reason"] = str(reason).strip()
    data["cancelled_at"] = _now()
    data["cancelled_by"] = "manager"
    data["lease"] = None
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "task.reject" if action == "reject" else "task.withdraw",
            "task": task_id,
            "kind": kind,
            "reason": str(reason).strip(),
            "review_task": linked_target,
            "cancelled": True,
            "from": status,
            "to": data["status"],
        },
    )
    if linked_target:
        ledger_append(
            contract,
            {
                "event": "review.cancelled",
                "review_task": task_id,
                "task": linked_target,
                "reason": str(reason).strip(),
                "from": status,
                "to": "cancelled",
            },
        )
    refresh_current(contract)
    return data


def supersede_task(project: str | Path, task_id: str, reason: str) -> dict[str, Any]:
    """仅 manager 显式取消有依据的 worker 文档/发布卡，保留任务链原样。"""
    if _actor_role() != "manager":
        raise TaskError("task supersede 只允许 manager", 3)
    reason = str(reason or "").strip()
    match = re.search(
        rf"(?<![A-Za-z0-9_-])superseded-by\s+({superseded.REF})(?![A-Za-z0-9_-])", reason
    )
    if not match or superseded.REFERENCES.findall(reason) != [match[1]]:
        raise TaskError("--reason 必须含 superseded-by 和唯一 CHG/BUG/MFP 依据")
    contract = resolve_contract(project)
    _task_project_identity_guard(project, contract, action="supersede")
    path = _task_path(contract, task_id)
    lock = contract / "state" / ".supersede.lock"
    try:
        lock.touch(exist_ok=False)
    except OSError as exc:
        raise TaskError(f"无法取得取消写锁 {lock}: {exc}") from exc
    try:
        data = _load(path)
        status = data.get("status")
        if status not in {"ready", "draft"}:
            raise TaskError(f"当前状态 {status}，仅可取消 ready/draft 卡")
        if data.get("owner_role") != "worker" or data.get("executor_role") != "worker":
            raise TaskError("仅可取消 worker 负责的卡", 3)
        if data.get("kind") not in {"document", "release"}:
            raise TaskError("仅可取消 document/release 卡", 3)
        pipeline = _pipeline_of(data)
        stages = _pipeline_stages(pipeline or {})
        current_index = 0
        if pipeline:
            stage_ids = [stage.get("id") for stage in stages]
            current_id = pipeline.get("current_stage")
            if (
                len(stages) != len(pipeline["stages"])
                or not current_id
                or stage_ids.count(current_id) != 1
            ):
                raise TaskError("阶段信息不完整，无法确认占用状态")
            current_index = stage_ids.index(current_id)
        # 验收不清除已通过阶段的 lease。仅当前阶段之前的 passed 租约属于历史。
        if data.get("lease") is not None or any(
            stage.get("status") in ("in_progress", "submitted")
            or (
                stage.get("lease") is not None
                and (i >= current_index or stage.get("status") != "passed")
            )
            for i, stage in enumerate(stages)
        ):
            raise TaskError("任务或阶段仍占用，拒绝取消")
        relation = superseded.exclusion(contract, path, data)
        if not relation:
            raise TaskError("没有已核实的替代依据")
        if relation["state"] != "superseded":
            raise TaskError(superseded.explain(relation))
        if match[1] != relation["basis"] or any(
            item not in {task_id, relation["superseded_by"]}
            for item in re.findall(superseded.TASK, reason)
        ):
            raise TaskError("取消理由与已核实的依据或后继冲突")
        current = contract / "state" / "current.json"
        ledger = contract / "state" / "ledger.ndjson"
        previous = path.read_bytes()
        snapshot = current.read_bytes() if current.exists() else None
        data.update(
            status="cancelled", next_owner="manager", rejection_reason=reason,
            cancelled_at=_now(), cancelled_by="manager", lease=None,
        )
        event = ledger_record({
            "event": "task.supersede", "task": task_id, "role": "manager",
            "actor": os.environ.get("MF_ACTOR") or "manager",
            "from": status, "to": "cancelled", "reason": reason,
            "superseded_by": relation["superseded_by"], "basis": relation["basis"],
        })
        offset = None
        try:
            _save(path, data)
            refresh_current(contract)
            existed = ledger.exists()
            offset = ledger.stat().st_size if existed else 0
            ledger_append(contract, event)
        except Exception as exc:
            # 写入或状态重建失败时恢复卡和快照，仅撤销本次追加的尾部。
            if path.read_bytes() != previous:
                path.write_bytes(previous)
            if snapshot is None:
                current.unlink(missing_ok=True)
            elif not current.exists() or current.read_bytes() != snapshot:
                current.write_bytes(snapshot)
            if offset is not None and ledger.exists():
                expected = (json.dumps(event, ensure_ascii=False) + os.linesep).encode()
                with ledger.open("rb") as handle:
                    handle.seek(offset)
                    tail = handle.read(len(expected) + 1)
                # 不得截断其他并发写入者的审计记录。
                if expected.startswith(tail):
                    if not existed:
                        ledger.unlink()
                    elif tail:
                        with ledger.open("r+b") as handle:
                            handle.truncate(offset)
            raise TaskError(f"取消失败，已回滚: {exc}") from exc
        return data
    finally:
        lock.unlink(missing_ok=True)


def reject_task(project: str | Path, task_id: str, reason: str) -> dict[str, Any]:
    if not reason.strip():
        raise TaskError("reject 必须给出原因")
    path, data = load_task(project, task_id)
    role = _actor_role()
    status = str(data.get("status") or "")
    if status != "ready" and _pipeline_of(data) is not None:
        # M5：pipeline 任务的阶段状态与任务状态必须一起迁移；直接 reject
        # 会把 submitted 阶段留在 card 里形成不可恢复状态。写卡前 fail-closed，
        # 给出可执行的恢复路径（accept verdict / release）。
        raise TaskError(
            f"任务 {task_id} 是 pipeline 任务（status={status}），reject 不适用："
            "直接拒绝会留下不可恢复的 submitted/阶段状态。请用 "
            "mf task accept --verdict NEEDS_REWORK|BLOCKED 处理当前 submitted 阶段，"
            "或用 mf task release 回收 lease（in_progress/blocked）；"
            "范围外问题由 manager 另开 BUG/MFP/CHG 或新卡",
            3,
        )
    if status in {"ready", "draft"}:
        return _cancel_ready_owned_task(
            project, task_id, path, data, reason=reason, action="reject", role=role
        )
    if status not in {"submitted", "in_progress", "rework", "blocked"}:
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不能 reject；"
            "ready/draft 状态只允许 manager 取消自己拥有的 "
            "review/verify/document/decision 任务"
        )
    previous = status
    review_id = data.get("reviewed_by_task")
    review_path: Path | None = None
    review_task: dict[str, Any] | None = None
    needs_rework = False
    if review_id:
        review_path, review_task = load_task(project, str(review_id))
        needs_rework = _review_task_needs_rework(review_task, review_path)
    data["status"] = "rejected"
    data["next_owner"] = "worker"
    data["rejection_reason"] = reason
    data["lease"] = None
    cleared_stale = False
    if needs_rework and review_path is not None:
        # review 已裁决/提交 NEEDS_REWORK：保留评审结论作为 review→rework 链路，
        # 由 worker 用 mf task rework 开始；不再重置 review 任务。
        scope = _read_rework_scope(review_path.parent)
        existing = data.get("rework") if isinstance(data.get("rework"), dict) else {}
        data["rework"] = {
            "review_task": str(review_id),
            "review_verdict": "NEEDS_REWORK",
            "review_status": review_task.get("status") if review_task else None,
            "scope": existing.get("scope") or scope.get("scope"),
            "requires": existing.get("requires") or scope.get("requires") or [],
            "items": existing.get("items") or scope.get("items") or [],
            "allowed_paths": list(data.get("allowed_paths") or []),
            "decision": "manager",
            "auto": False,
            "reason": existing.get("reason"),
            "opened_at": existing.get("opened_at") or _now(),
            "decided_at": _now(),
            "notify": ["manager"],
            "note": reason,
            "lease": None,
        }
    elif review_id and review_path is not None and review_task is not None:
        review_task["status"] = "ready"
        review_task["next_owner"] = "worker"
        review_task["review_verdict"] = None
        review_task["accepted_at"] = None
        review_task["acceptance_note"] = None
        _save(review_path, review_task)
        # R2：review 重置时同步清理目标卡陈旧 verdict / rework 链接
        cleared_stale = _clear_stale_rework(
            data, "reject 重置 review 为 ready 时清理陈旧 verdict"
        )
    else:
        cleared_stale = _clear_stale_rework(
            data, "reject 时清理无 review 关联的陈旧 verdict"
        )
    _save(path, data)
    ledger_append(
        resolve_contract(project),
        {
            "event": "task.reject",
            "task": task_id,
            "reason": reason,
            "review_task": str(review_id) if needs_rework else None,
            "rework": "manager" if needs_rework else None,
            "cleared_stale_verdict": cleared_stale,
            "from": previous,
            "to": "rejected",
        },
    )
    refresh_current(resolve_contract(project))
    return data


def _find_task_data(contract: Path, task_id: str) -> dict[str, Any] | None:
    path = _task_path(contract, task_id)
    if not path.is_file():
        return None
    try:
        return _load(path)
    except TaskError:
        return None


def _deps_satisfied(contract: Path, task: dict[str, Any]) -> bool:
    dependencies = list(task.get("depends_on") or [])
    if task.get("kind") == "review" and task.get("reviews") and task["reviews"] not in dependencies:
        dependencies.append(task["reviews"])
    for dep in dependencies:
        other = _find_task_data(contract, str(dep))
        if other is None or superseded.exclusion(contract, _task_path(contract, str(dep)), other):
            return False
        if task.get("kind") == "review" and str(dep) == str(task.get("reviews")):
            if other.get("status") not in {"submitted", "accepted"}:
                return False
        elif other.get("status") != "accepted":
            return False
    return True


def _dependency_cycles(tasks: list[dict[str, Any]]) -> list[str]:
    """用 Kahn 拓扑排序找出依赖环或依赖环上的任务。"""
    ids = {str(task.get("id")) for task in tasks}
    deps = {
        str(task.get("id")): [str(dep) for dep in task.get("depends_on") or [] if str(dep) in ids]
        for task in tasks
    }
    reverse: dict[str, list[str]] = {task_id: [] for task_id in ids}
    indegree = {task_id: len(values) for task_id, values in deps.items()}
    for task_id, values in deps.items():
        for dep in values:
            reverse[dep].append(task_id)
    queue = [task_id for task_id, count in indegree.items() if count == 0]
    visited = []
    while queue:
        current = queue.pop()
        visited.append(current)
        for follower in reverse[current]:
            indegree[follower] -= 1
            if indegree[follower] == 0:
                queue.append(follower)
    return sorted(ids - set(visited))


def graph(project: str | Path) -> dict[str, Any]:
    tasks = list_tasks(project)
    nodes = []
    edges = []
    known = {str(task.get("id")) for task in tasks}
    for task in tasks:
        task_id = str(task.get("id"))
        pipeline = (
            task.get("pipeline") if isinstance(task.get("pipeline"), dict) else None
        )
        node = {
            "id": task_id,
            "status": task.get("status"),
            "wave": task.get("wave") or "W1",
            "kind": task.get("kind"),
            "risk": (task.get("risk") or {}).get("level"),
        }
        if pipeline is not None:
            node["pipeline"] = {
                "template": pipeline.get("template"),
                "current_stage": pipeline.get("current_stage"),
                "stages": [
                    {
                        "id": item.get("id"),
                        "kind": item.get("kind"),
                        "status": item.get("status"),
                        "executor": _stage_executor(item),
                        "round": item.get("round") or 0,
                    }
                    for item in _pipeline_stages(pipeline)
                ],
            }
        nodes.append(node)
        for dep in task.get("depends_on") or []:
            if str(dep) in known:
                edges.append({"from": str(dep), "to": task_id, "type": "depends_on"})
        if task.get("kind") == "review" and task.get("reviews"):
            edges.append({"from": str(task["reviews"]), "to": task_id, "type": "review"})
        rework = task.get("rework")
        if isinstance(rework, dict) and rework.get("review_task"):
            edges.append(
                {"from": str(rework["review_task"]), "to": task_id, "type": "rework"}
            )
    return {"nodes": nodes, "edges": edges, "cycles": _dependency_cycles(tasks)}


def _normalize_path(pattern: str) -> str:
    return pattern.rstrip("*").rstrip("/")


def _paths_conflict(left: dict[str, Any], right: dict[str, Any]) -> bool:
    for a in left.get("allowed_paths") or []:
        for b in right.get("allowed_paths") or []:
            na, nb = _normalize_path(str(a)), _normalize_path(str(b))
            if na and nb and (na == nb or na.startswith(nb + "/") or nb.startswith(na + "/")):
                return True
    return False


def plan_tasks(project: str | Path) -> dict[str, Any]:
    contract = resolve_contract(project)
    tasks = list_tasks(project)
    excluded = [
        item["_exclusion"] for item in tasks
        if "_exclusion" in item and item.get("status") in ACTIVE_STATUSES
    ]
    tasks = [item for item in tasks if "_exclusion" not in item]
    cycles = _dependency_cycles(tasks)
    if cycles:
        raise TaskError("任务依赖存在环: " + ", ".join(cycles))
    ready = []
    blocked = []
    for task in tasks:
        if task.get("status") not in {"ready", "rework"}:
            continue
        item = {
            "id": task.get("id"),
            "title": task.get("title"),
            "wave": task.get("wave") or "W1",
            "kind": task.get("kind"),
            "risk": (task.get("risk") or {}).get("level"),
            "depends_on": task.get("depends_on") or [],
            "allowed_paths": task.get("allowed_paths") or [],
        }
        if _deps_satisfied(contract, task):
            ready.append(item)
        else:
            blocked.append(item)
    waves: dict[str, list[dict[str, Any]]] = {}
    for item in ready:
        waves.setdefault(str(item["wave"]), []).append(item)
    conflicts = []
    for wave, items in waves.items():
        for index, left in enumerate(items):
            for right in items[index + 1 :]:
                if _paths_conflict(left, right):
                    conflicts.append({"wave": wave, "a": left["id"], "b": right["id"]})
    return {
        "ready": ready, "blocked": blocked, "waves": waves,
        "conflicts": conflicts, "excluded_tasks": excluded,
    }


def next_tasks(project: str | Path, *, limit: int = 10) -> list[dict[str, Any]]:
    contract = resolve_contract(project)
    items = []
    for task in list_tasks(project):
        if task.get("status") not in {"ready", "rework"}:
            continue
        if "_exclusion" in task or not _deps_satisfied(contract, task):
            continue
        items.append(
            {
                "id": task.get("id"),
                "title": task.get("title"),
                "wave": task.get("wave") or "W1",
                "kind": task.get("kind"),
                "risk": (task.get("risk") or {}).get("level"),
                "next_owner": task.get("next_owner"),
            }
        )
    items.sort(key=lambda item: (str(item["wave"]), str(item["id"])))
    return items[:limit]


def release_task(
    project: str | Path,
    task_id: str,
    *,
    reason: str = "lease 释放",
    force: bool = False,
) -> dict[str, Any]:
    path, data = load_task(project, task_id)
    _require_executable(resolve_contract(project), path, data)
    if _pipeline_of(data) is not None:
        return _release_pipeline_stage(
            project, task_id, path, data, reason=reason, force=force
        )
    status = str(data.get("status") or "")
    kind = str(data.get("kind") or "")
    role = _actor_role()
    if status == "draft":
        # MFP-0130：manager 激活 draft review 卡（draft → ready），不自动开始。
        if kind != "review" or not data.get("reviews"):
            raise TaskError(
                f"任务 {task_id} 状态 draft（草稿）不能 release；"
                "只有 review 卡可由 manager 激活",
                3,
            )
        if role not in {"manager", "maintainer"}:
            raise TaskError(
                f"draft review 卡 {task_id} 激活只允许 manager（当前 {role}）", 3
            )
        target_id = str(data["reviews"])
        _, target = load_task(project, target_id)
        if str(target.get("status") or "") != "submitted":
            raise TaskError(
                f"被评审任务 {target_id} 当前 {target.get('status')}；"
                "被评审任务 submitted 后才能激活/开始评审",
                3,
            )
    elif status == "blocked" and role not in {"manager", "maintainer"}:
        # MFP-0134：blocked 任务只能 manager 裁决后恢复；worker 不得自开。
        raise TaskError(
            f"任务 {task_id} 状态 blocked：worker 不得自行 release/重开；"
            "需 manager 裁决（改卡/扩 allowed_paths/CHG/新卡）后用 "
            f"mf task release {task_id} --reason <裁决> 恢复为 ready，"
            "worker 再 mf task start",
            3,
        )
    if status not in {"ready", "rejected", "in_progress", "blocked", "draft"}:
        raise TaskError(f"任务 {task_id} 当前状态 {status} 不能 release")
    if status == "in_progress" and not _lease_expired(data) and not force:
        raise TaskError(f"任务 {task_id} lease 未过期；manager 回收需 --force")
    previous = status
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    data["status"] = "ready"
    data["next_owner"] = executor
    data["lease"] = None
    data["release_reason"] = reason
    _save(path, data)
    ledger_append(
        resolve_contract(project),
        {"event": "task.release", "task": task_id, "reason": reason, "from": previous, "to": "ready"},
    )
    refresh_current(resolve_contract(project))
    return data


def summary(project: str | Path) -> dict[str, Any]:
    contract = resolve_contract(project)
    data = task_summary(contract)
    data["next"] = next_tasks(project, limit=5)
    data["open_bugs"] = len(bug.open_blockers(project))
    # R3-P4-T056：summary 链视图（pipeline 任务 → 模板/当前阶段/阶段表）。
    pipelines: list[dict[str, Any]] = []
    for task in list_tasks(project):
        if task.get("status") not in ACTIVE_STATUSES:
            continue
        pipeline = task.get("pipeline") if isinstance(task.get("pipeline"), dict) else None
        if pipeline is None:
            continue
        pipelines.append(
            {
                "id": task.get("id"),
                "status": task.get("status"),
                "template": pipeline.get("template"),
                "current_stage": pipeline.get("current_stage"),
                "stages": [
                    {
                        "id": item.get("id"),
                        "kind": item.get("kind"),
                        "status": item.get("status"),
                        "executor": _stage_executor(item),
                        "round": item.get("round") or 0,
                    }
                    for item in _pipeline_stages(pipeline)
                ],
            }
        )
    data["pipelines"] = pipelines
    return data


def _bug_summary(contract: Path, bug_id: str) -> str | None:
    """关联 BUG 只读摘要（MFP-0024）：不要求 worker 用 Bash/expand 绕行。"""
    path = contract / "bugs" / f"{bug_id}.yaml"
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    evidence = data.get("evidence") or []
    related = data.get("related_reqs") or []
    lines = [
        f"### {bug_id} {data.get('title') or ''}".rstrip(),
        f"- severity/status: {data.get('severity')}/{data.get('status')}",
        f"- related_reqs: {', '.join(str(item) for item in related) or '-'}",
        f"- expected: {data.get('expected') or '-'}",
        f"- actual: {data.get('actual') or '-'}",
        f"- evidence: {', '.join(str(item) for item in evidence) or '-'}",
        f"- fix_task: {data.get('fix_task') or '-'}",
    ]
    return "\n".join(lines)


def _find_input(contract: Path, ref: str) -> tuple[Path, str] | None:
    # 先按 contract 相对路径精确解析（standards/templates/ADR 等任意目录），
    # 避免模糊匹配把 `standards/TASK-CARD.md` 解析成引用它的 CHG 文档。
    raw = Path(ref)
    if not raw.is_absolute():
        direct = (contract / raw).resolve()
        contract_root = contract.resolve()
        if (
            (direct == contract_root or contract_root in direct.parents)
            and direct.is_file()
        ):
            return direct, direct.read_text(encoding="utf-8")
    standards_path = Path(contract, "standards", f"{ref}.md")
    if standards_path.is_file():
        return standards_path, standards_path.read_text(encoding="utf-8")
    ref_text = str(ref)
    if any(char in ref_text for char in "*?["):
        contract_root = contract.resolve()
        matches = sorted(
            path
            for path in contract.glob(ref_text)
            if path.is_file() and path.resolve().is_relative_to(contract_root)
        )
        if matches:
            return matches[0], matches[0].read_text(encoding="utf-8")
    if "/" in ref_text:
        # GUARD-R07：带目录的 must_read 缺失时标记未找到，不注入同名其他文件
        return None
    candidates: list[Path] = []
    for directory in ("requirements", "architecture", "specs", "improvements", "bugs"):
        base = contract / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".yaml", ".yml", ".json"}:
                continue
            if "drafts" in path.parts or path.name.endswith(".bak"):
                continue
            if path.stat().st_size > 1024 * 1024:
                continue
            candidates.append(path)
            if ref in path.name:
                return path, path.read_text(encoding="utf-8")
    pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(ref)}(?![A-Za-z0-9_-])")
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if pattern.search(text):
            return path, text
    return None


_ENTRY_SKIP = {
    ".git",
    ".claude",
    ".codex",
    ".meta-flow",
    ".impl-wt",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}
# R3-P4-T012/PROC-R08：>64KB 文件先给顶层入口/函数地图，再用 expand 分段读取。
_ENTRY_LARGE_FILE_BYTES = 64 * 1024
_ENTRY_SYMBOL_FILE_LIMIT = 5
_ENTRY_SYMBOL_LIMIT = 12


def _project_id(contract: Path) -> str | None:
    path = contract / "workspace" / "mf.workspace.yaml"
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    project = data.get("project") or {}
    return str(project.get("id") or "") or None


def _line_byte_offsets(raw: bytes) -> list[int]:
    """返回每行起始字节偏移（0 基），供函数地图直接定位 expand 区间。"""
    offsets = [0]
    for line in raw.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _entry_symbols(path: Path, *, limit: int = _ENTRY_SYMBOL_LIMIT) -> list[str]:
    """Top 大文件顶层入口/函数地图（PROC-R08/A8）。

    只索引顶层 class/def 与 Markdown 1–3 级标题，并给出行号与字节偏移；
    不读取/复制正文，worker 先按索引定位，再用 `mf context expand --start/--end`
    分段读取（写 READ-LOG）。解析失败时返回空列表，不阻断 packet 生成。
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    suffix = path.suffix.lower()
    offsets = _line_byte_offsets(raw)
    if suffix == ".py":
        try:
            tree = ast.parse(raw.decode("utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            return []
        symbols: list[str] = []
        for node in tree.body:
            if not isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            kind = "class" if isinstance(node, ast.ClassDef) else "def"
            line = int(getattr(node, "lineno", 1) or 1)
            offset = offsets[line - 1] if line - 1 < len(offsets) else 0
            symbols.append(
                f"      - {kind} {node.name} (L{line}, offset={offset})"
            )
            if len(symbols) >= limit:
                break
        return symbols
    if suffix in {".md", ".markdown"}:
        text = raw.decode("utf-8", "ignore")
        symbols = []
        for match in re.finditer(r"^(#{1,3})\s+(.+)$", text, re.MULTILINE):
            line = text.count("\n", 0, match.start()) + 1
            offset = len(text[: match.start()].encode("utf-8"))
            title = match.group(2).strip()
            symbols.append(f"      - heading {title} (L{line}, offset={offset})")
            if len(symbols) >= limit:
                break
        return symbols
    return []


def _entry_index(
    project: Path,
    contract: Path,
    allowed_paths: list[str],
    *,
    limit: int = 20,
) -> tuple[list[str], int, int]:
    """按 allowed_paths 前缀生成代码入口清单（MFP-0007 A4）。

    R3-P4-T012：对 Top N 个 >64KB 文件追加顶层入口/函数地图，worker 先索引
    后分段；`.impl-wt` 旧工作副本不进入索引，避免重复读取与越界路径。
    """
    roots: list[str] = []
    for pattern in allowed_paths:
        raw = str(pattern).replace("\\", "/").strip()
        if not raw:
            continue
        prefix = raw.split("*", 1)[0].rstrip("/")
        if not prefix or prefix in {".", "./"}:
            continue
        if prefix not in roots:
            roots.append(prefix)
    candidates: list[Path] = []
    resolved_contract = contract.resolve()
    for root in roots:
        target = (project / root).resolve()
        if not target.is_relative_to(project):
            continue
        if target == resolved_contract or resolved_contract in target.parents:
            continue
        if target.is_file():
            candidates.append(target)
        elif target.is_dir():
            for path in sorted(target.rglob("*")):
                if not path.is_file():
                    continue
                if any(part in _ENTRY_SKIP for part in path.relative_to(project).parts):
                    continue
                if path.resolve().is_relative_to(resolved_contract):
                    continue
                candidates.append(path)
                if len(candidates) >= 500:
                    break
    unique = sorted({path.resolve() for path in candidates})
    total_files = len(unique)
    total_bytes = sum(path.stat().st_size for path in unique)
    lines = []
    for path in unique[:limit]:
        relative = path.relative_to(project).as_posix()
        lines.append(f"  - {relative} ({path.stat().st_size}B)")
    if total_files > limit:
        lines.append(f"  - ... 其余 {total_files - limit} 个文件见 mf context expand / 源码树")
    large = [
        path
        for path in unique
        if path.stat().st_size > _ENTRY_LARGE_FILE_BYTES
    ]
    if large:
        large.sort(key=lambda item: item.stat().st_size, reverse=True)
        lines.append(
            "  - Top 大文件入口索引/函数地图"
            "（先索引后分段；>64KB 禁止整文件 Read/cat）："
        )
        for path in large[:_ENTRY_SYMBOL_FILE_LIMIT]:
            relative = path.relative_to(project).as_posix()
            lines.append(f"    - {relative} ({path.stat().st_size}B)")
            symbols = _entry_symbols(path)
            lines.extend(
                symbols
                or ["      - （未识别顶层入口；请按文件大小分段读取）"]
            )
        lines.append(
            "  - 分段读取: mf context expand <path> --start <offset> "
            "--end <offset+字节数> --reason packet_missing（写 READ-LOG）"
        )
    return lines, total_files, total_bytes


# 证据组织（SPEC-R3-PROCESS PROC-R07 与 A7）：packet 与 review-packet 只放摘要与索引，
# 完整流程文件与 payload 留在任务 bundle；碎片化只 warning 不阻断。
_DOT = chr(46)
_SEP = chr(47)
_EVIDENCE_SYSTEM_FILES = frozenset(
    {
        "diff" + _DOT + "patch",
        "worktree-start" + _DOT + "json",
        "worktree-start-meta" + _DOT + "json",
        "ownership" + _DOT + "json",
        "heartbeat" + _DOT + "json",
        "blocked" + _DOT + "json",
        "watch-report" + _DOT + "json",
        "stuck-report" + _DOT + "md",
    }
)
_EVIDENCE_INDEX_LIMIT = 30
_EVIDENCE_FRAGMENT_FILES = 20
_EVIDENCE_FRAGMENT_AVG_BYTES = 2048
# 0133：fix 任务受控读取前置 verify 任务 evidence 的 must_read 预算。
_PREREQUISITE_EVIDENCE_CATEGORY = "depends_on_verify_evidence"
_PREREQUISITE_EVIDENCE_MAX_FILES = 15
_PREREQUISITE_EVIDENCE_MAX_BYTES = 512 * 1024
_DOCUMENT_EXCERPT_BYTES = 1500
_DIFF_HUNK_MAX_FILES = 5
_DIFF_HUNK_MAX_LINES = 12
_DIFF_HUNK_MAX_BYTES = 6000
_DIFF_HEADER_RE = re.compile(
    "^diff --git a" + _SEP + "(.+?) b" + _SEP + "(.+)"
)


def _packet_task_summary(data: dict[str, Any]) -> dict[str, Any]:
    """packet 内嵌任务摘要；完整 TASK 卡由 must_read 与 expand 提供。"""
    risk = data.get("risk") if isinstance(data.get("risk"), dict) else {}
    review = data.get("review") if isinstance(data.get("review"), dict) else {}
    security = data.get("security") if isinstance(data.get("security"), dict) else {}
    summary: dict[str, Any] = {
        "id": data.get("id"),
        "title": data.get("title"),
        "kind": data.get("kind"),
        "status": data.get("status"),
        "roadmap": data.get("roadmap"),
        "phase": data.get("phase"),
        "wave": data.get("wave"),
        "owner_role": data.get("owner_role"),
        "executor_role": data.get("executor_role"),
        "next_owner": data.get("next_owner"),
        "delivery": data.get("delivery"),
        "module": data.get("module"),
        "spec_ids": data.get("spec_ids") or [],
        "spec_package": data.get("spec_package"),
        "spec_lite": data.get("spec_lite"),
        "depends_on": data.get("depends_on") or [],
        "fixes": data.get("fixes") or [],
        "effort": data.get("effort"),
        "estimate": data.get("estimate") or {},
        "slice": data.get("slice"),
        "verify": data.get("verify"),
        "risk": risk.get("level"),
        "review_mode": review.get("mode"),
        "review_scope": review.get("scope") or [],
        "evidence_base": data.get("evidence_base"),
        "security": {
            "applies": bool(security.get("applies")),
            "schema": security.get("schema"),
            "compat": security.get("compat"),
        },
    }
    if data.get("release_version"):
        summary["release_version"] = data.get("release_version")
    return summary


def _packet_inputs_lines(contract: Path, inputs: dict[str, Any]) -> list[str]:
    """inputs 只给索引（路径与大小），正文走受控 expand，不嵌入 packet。"""
    lines: list[str] = []
    for category, refs in inputs.items():
        if not isinstance(refs, list):
            refs = [refs]
        for ref in refs:
            found = _find_input(contract, str(ref))
            if found is None:
                lines.append(f"- {category}: {ref} 未找到")
                continue
            input_path, _text = found
            relative = input_path.relative_to(contract).as_posix()
            size = input_path.stat().st_size
            lines.append(
                f"- {category}: {ref} → {relative} ({size}B)；"
                f"正文用 mf context expand {relative} --reason packet_missing"
            )
    return lines


def _diff_stat_and_hunks(diff_text: str) -> tuple[list[str], str]:
    """解析统一 diff：返回每文件新增与删除统计以及限量关键 hunk。"""
    if not diff_text.strip():
        return [], ""
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in diff_text.splitlines():
        match = _DIFF_HEADER_RE.match(line)
        if match is not None:
            current = {
                "path": match.group(2),
                "added": 0,
                "removed": 0,
                "body": [line],
            }
            sections.append(current)
            continue
        if current is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            current["added"] += 1
        elif line.startswith("-") and not line.startswith("---"):
            current["removed"] += 1
        current["body"].append(line)
    stat_lines = [
        f"- {item['path']}: +{item['added']} -{item['removed']}" for item in sections
    ]
    ranked = sorted(
        sections, key=lambda item: item["added"] + item["removed"], reverse=True
    )
    chunks: list[str] = []
    used = 0
    for item in ranked[:_DIFF_HUNK_MAX_FILES]:
        chunk = "\\n".join(item["body"][: _DIFF_HUNK_MAX_LINES + 3])
        size = len(chunk.encode("utf-8"))
        if max(used + size, _DIFF_HUNK_MAX_BYTES) != _DIFF_HUNK_MAX_BYTES:
            break
        chunks.append(chunk)
        used += size
    hunk_text = "\\n".join(chunks)
    hunk_bytes = len(hunk_text.encode("utf-8"))
    diff_bytes = len(diff_text.encode("utf-8"))
    if hunk_text and min(hunk_bytes, diff_bytes) == hunk_bytes and hunk_bytes != diff_bytes:
        hunk_text += "\\n...（关键 hunk 已截断；完整 diff 见 evidence 索引）"
    return stat_lines, hunk_text


def _document_excerpt(path: Path, *, max_bytes: int = _DOCUMENT_EXCERPT_BYTES) -> str:
    """流程文件摘要：限量字节并指向原文件，不复制完整 dev-record 与 handoff。"""
    text = path.read_text(encoding="utf-8")
    raw = text.encode("utf-8")
    if max(len(raw), max_bytes) == max_bytes:
        return text.rstrip()
    excerpt = raw[:max_bytes].decode("utf-8", "ignore").rstrip()
    return excerpt + "\\n...（摘要截断；完整内容见原文件，不在评审包复制全文）"


def _evidence_files(bundle: Path) -> list[Path]:
    directory = bundle.joinpath("evidence")
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.rglob("*")
        if path.is_file() and path.name not in _EVIDENCE_SYSTEM_FILES
    )


def _prerequisite_verify_evidence_records(
    contract: Path, data: dict[str, Any]
) -> tuple[list[dict[str, Any]], int]:
    """0133：收集 depends_on 中 verify 任务的 evidence 记录（只读、受限）。

    只接受 depends_on 里 kind=verify 的前置任务，且只取任务 bundle
    evidence/ 下的 payload 文件；内部快照不进入 must_read。records 的 path
    是 contract 相对路径，start 时写入 task.inputs，guard 仅按这些精确路径
    放行；未列入的记录仍须受控 expand。
    """
    if str(data.get("kind") or "") != "fix":
        return [], 0
    candidates: list[tuple[str, Path]] = []
    for dep_id in data.get("depends_on") or []:
        target = _find_task_data(contract, str(dep_id))
        if not target or str(target.get("kind") or "") != "verify":
            continue
        bundle = _bundle(contract, str(dep_id))
        for path in _evidence_files(bundle):
            candidates.append((str(dep_id), path))
    records: list[dict[str, Any]] = []
    total_bytes = 0
    for dep_id, path in candidates:
        if len(records) >= _PREREQUISITE_EVIDENCE_MAX_FILES:
            break
        size = path.stat().st_size
        if records and total_bytes + size > _PREREQUISITE_EVIDENCE_MAX_BYTES:
            break
        total_bytes += size
        records.append(
            {
                "task": dep_id,
                "path": path.relative_to(contract).as_posix(),
                "source": f"depends_on.{dep_id}.evidence",
                "mode": "read-only",
                "bytes": size,
                "digest": _content_hash(path),
            }
        )
    return records, max(len(candidates) - len(records), 0)


def _attach_prerequisite_verify_inputs(contract: Path, data: dict[str, Any]) -> None:
    """0133：start 时把前置 verify evidence 补进 task.inputs（packet must_read）。

    只对 fix 任务生效；数量/字节受 packet_budget 与本地上限约束。写仍由任务
    bundle process paths 与 allowed_paths 决定，inputs 只授予只读路径。
    """
    records, omitted = _prerequisite_verify_evidence_records(contract, data)
    inputs = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
    inputs = dict(inputs)
    if not records:
        if _PREREQUISITE_EVIDENCE_CATEGORY in inputs:
            inputs.pop(_PREREQUISITE_EVIDENCE_CATEGORY, None)
            data["inputs"] = inputs
        data.pop("prerequisite_verify_evidence", None)
        return
    budget = data.get("packet_budget") if isinstance(data.get("packet_budget"), dict) else {}
    max_files = int(budget.get("files") or 30)
    other_refs = sum(
        len(refs) if isinstance(refs, list) else 1
        for category, refs in inputs.items()
        if category != _PREREQUISITE_EVIDENCE_CATEGORY
    )
    limit = min(
        _PREREQUISITE_EVIDENCE_MAX_FILES, max(max_files - other_refs, 0)
    )
    kept = records[:limit]
    omitted += len(records) - len(kept)
    if kept:
        inputs[_PREREQUISITE_EVIDENCE_CATEGORY] = [
            str(item.get("path")) for item in kept if item.get("path")
        ]
    else:
        inputs.pop(_PREREQUISITE_EVIDENCE_CATEGORY, None)
    data["inputs"] = inputs
    data["prerequisite_verify_evidence"] = {
        "category": _PREREQUISITE_EVIDENCE_CATEGORY,
        "records": kept,
        "omitted": omitted,
    }


def _acceptance_evidence_groups(
    files: list[Path], acceptance: list[dict[str, Any]]
) -> tuple[dict[str, list[Path]], list[Path]]:
    """按 acceptance id 归组证据文件；未匹配的进入 unassigned。"""
    ids = [
        str(item.get("id"))
        for item in acceptance
        if isinstance(item, dict) and item.get("id")
    ]
    groups: dict[str, list[Path]] = {}
    unassigned: list[Path] = []
    matched: str | None
    for path in files:
        name = path.name
        matched = None
        for acceptance_id in ids:
            pattern = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(acceptance_id)}(?![0-9])"
            )
            if pattern.search(name):
                matched = acceptance_id
                break
        if matched is None:
            unassigned.append(path)
        else:
            groups.setdefault(matched, []).append(path)
    return groups, unassigned


def _evidence_organization_warnings(
    bundle: Path, data: dict[str, Any]
) -> list[str]:
    """证据组织建议（PROC-R07 与 A7）：碎片化、缺场景汇总、三层重复，只 warning。"""
    warnings: list[str] = []
    files = _evidence_files(bundle)
    for name in ("dev-record" + _DOT + "md", "handoff" + _DOT + "md"):
        path = bundle.joinpath(name)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        diff_headers = text.count("diff --git")
        hunk_lines = text.count("\\n@@ ")
        if min(diff_headers, 2) == 2 or min(hunk_lines, 40) == 40:
            warnings.append(
                f"{name} 疑似内嵌完整 diff；证据应归档 evidence 目录并索引"
                "（warning 不阻断）"
            )
            continue
        doc_bytes = len(text.encode("utf-8"))
        if files and min(doc_bytes, 60000) == doc_bytes and doc_bytes != 60000:
            warnings.append(
                f"{name} 体积较大且 evidence 目录已有 {len(files)} 个证据文件；"
                "建议摘要加索引，避免三层重复（warning 不阻断）"
            )
    if not files:
        return warnings
    total_bytes = sum(path.stat().st_size for path in files)
    avg_bytes = total_bytes / len(files)
    evidence_root = bundle / "evidence"
    artifact_entries = [
        path.relative_to(evidence_root).as_posix()
        for path in files
        if any(
            part in process_doctor.EVIDENCE_ARTIFACT_DIRS
            for part in path.relative_to(evidence_root).parts[:-1]
        )
    ]
    if artifact_entries:
        warnings.append(
            "证据目录包含运行产物目录: "
            + artifact_entries[0]
            + f"（共 {len(artifact_entries)} 项）；请移出 contract，"
            "只在 evidence 索引引用路径（warning 不阻断提交，doctor process 会报错）"
        )
    if len(files) > process_doctor.EVIDENCE_MAX_FILES:
        warnings.append(
            f"证据文件数超阈值：{len(files)} > {process_doctor.EVIDENCE_MAX_FILES}；"
            "请按场景或 acceptance 汇总，只保留摘要与索引（warning 不阻断）"
        )
    if total_bytes > process_doctor.EVIDENCE_MAX_TOTAL_BYTES:
        warnings.append(
            f"证据 payload 超阈值：{total_bytes}B > {process_doctor.EVIDENCE_MAX_TOTAL_BYTES}B；"
            "请把原始日志/运行产物归档到 contract 外，只保留摘要+digest"
            "（warning 不阻断提交，doctor process 会报错）"
        )
    oversized_raw = [
        path
        for path in files
        if path.suffix.lower() in process_doctor.EVIDENCE_RAW_SUFFIXES
        and path.stat().st_size > process_doctor.EVIDENCE_MAX_FILE_BYTES
    ]
    if oversized_raw:
        warnings.append(
            "原始日志/运行产物单文件超阈值: "
            + oversized_raw[0].relative_to(bundle).as_posix()
            + f"（> {process_doctor.EVIDENCE_MAX_FILE_BYTES}B）；"
            "请保留摘要与 sha256 digest，不把原始日志大量写入 contract"
        )
    many = min(len(files), _EVIDENCE_FRAGMENT_FILES) == _EVIDENCE_FRAGMENT_FILES
    many_and_small = (
        min(len(files), 9) == 9
        and len(files) != 9
        and min(avg_bytes, _EVIDENCE_FRAGMENT_AVG_BYTES) == avg_bytes
        and avg_bytes != _EVIDENCE_FRAGMENT_AVG_BYTES
    )
    if many or many_and_small:
        warnings.append(
            f"证据碎片化：{len(files)} 个文件、{total_bytes}B；"
            "建议每场景或 acceptance 一个汇总，payload 归档并索引（warning 不阻断）"
        )
    acceptance = [
        item for item in data.get("acceptance") or [] if isinstance(item, dict)
    ]
    groups, _unassigned = _acceptance_evidence_groups(files, acceptance)
    missing = [
        str(item.get("id"))
        for item in acceptance
        if item.get("id") and str(item.get("id")) not in groups
    ]
    if missing:
        warnings.append(
            "缺少场景证据汇总: "
            + "、".join(missing)
            + "（建议按 evidence 目录下 acceptance id 命名的汇总；warning 不阻断）"
        )
    return warnings


def _evidence_index_lines(
    bundle: Path, acceptance: list[dict[str, Any]]
) -> tuple[list[str], list[str], bool]:
    """review-packet 证据索引：按 acceptance 分组，附路径、大小与 sha256。

    返回 (索引行, warning, 是否因限量截断)。
    """
    files = _evidence_files(bundle)
    total_bytes = sum(path.stat().st_size for path in files)
    lines = [
        f"- 证据总量: {len(files)} 个文件、{total_bytes}B；"
        f"digest: {_evidence_tree_digest(bundle)}"
    ]
    groups, unassigned = _acceptance_evidence_groups(files, acceptance)
    shown = 0
    for item in acceptance:
        acceptance_id = str(item.get("id") or "")
        if not acceptance_id:
            continue
        paths = groups.get(acceptance_id) or []
        if not paths:
            lines.append(f"- {acceptance_id}: 无场景证据（warning，不阻断评审）")
            continue
        for path in paths:
            if min(shown, _EVIDENCE_INDEX_LIMIT) == _EVIDENCE_INDEX_LIMIT:
                break
            digest = _content_hash(path) or "sha256:unavailable"
            lines.append(
                f"- {acceptance_id}: {path.relative_to(bundle).as_posix()} "
                f"({path.stat().st_size}B, {digest})"
            )
            shown += 1
    for path in unassigned:
        if min(shown, _EVIDENCE_INDEX_LIMIT) == _EVIDENCE_INDEX_LIMIT:
            break
        digest = _content_hash(path) or "sha256:unavailable"
        lines.append(
            f"- (unassigned): {path.relative_to(bundle).as_posix()} "
            f"({path.stat().st_size}B, {digest})"
        )
        shown += 1
    truncated = max(len(files), shown) != shown
    if truncated:
        lines.append(f"- ... 其余 {len(files) - shown} 个证据文件见 evidence 目录")
    warnings = _evidence_organization_warnings(bundle, {"acceptance": acceptance})
    return lines, warnings, truncated

def packet_text(
    project: str | Path,
    task_id: str,
    *,
    review: bool = False,
    stage: str | None = None,
) -> str:
    contract = resolve_contract(project)
    project_path = Path(project).expanduser().resolve()
    path, data = load_task(project, task_id)
    if relation := superseded.exclusion(contract, path, data):
        return superseded.explain(relation)
    bundle = path.parent
    pipeline_data = (
        data.get("pipeline") if isinstance(data.get("pipeline"), dict) else None
    )
    stage_view: dict[str, Any] | None = None
    if pipeline_data is not None:
        if review:
            raise TaskError(
                "pipeline 任务请用 mf task show <id> --packet --stage <Sx> 查看阶段包；"
                "--review-packet 用于独立 review 任务"
            )
        stage_view = (
            _stage_by_id(pipeline_data, stage)
            if stage
            else _current_stage(pipeline_data)
        )
        if stage_view is None:
            raise TaskError(f"任务 {task_id} 不存在阶段: {stage}")
    review_target_id: str | None = None
    target_data: dict[str, Any] | None = None
    review_bundle = bundle
    if review:
        review_target_id = str(data.get("reviews") or "")
        if not review_target_id:
            raise TaskError(f"评审任务 {task_id} 缺少 reviews 目标，无法生成评审包")
        target_path, target_data = load_task(project, review_target_id)
        review_bundle = target_path.parent
    budget = data.get("packet_budget") or _packet_budget(
        contract, str(data.get("effort") or "M")
    )
    if review:
        # GUARD-R10：评审包预算按被评审任务 effort 设置，默认至少 M 档
        target_meta = target_data if isinstance(target_data, dict) else {}
        review_budget = dict(budget)
        for candidate in (
            _packet_budget(contract, str(target_meta.get("effort") or "M")),
            _packet_budget(contract, "M"),
        ):
            review_budget["files"] = max(
                int(review_budget.get("files", 0)),
                int(candidate.get("files", 0)),
            )
            review_budget["bytes"] = max(
                int(review_budget.get("bytes", 0)),
                int(candidate.get("bytes", 0)),
            )
        budget = review_budget
    max_files = int(budget.get("files", 10))
    max_bytes = int(budget.get("bytes", 65536))
    input_refs = [
        str(ref)
        for refs in (data.get("inputs") or {}).values()
        for ref in (refs if isinstance(refs, list) else [refs])
    ]
    input_overflow = len(input_refs) > max_files
    if len(input_refs) >= max_files + 1 and not review:
        # MFP-0077：自动 review 任务 --packet 不因 inputs 数量硬失败；
        # 只索引前 max_files 项并提示 --review-packet/expand。非 review 任务
        # 仍按原预算拒绝，防止把大任务塞进单包。
        if str(data.get("kind") or "") == "review":
            input_overflow = True
        else:
            raise TaskError(
                f"任务包输入文件数 {len(input_refs)} 超过预算 {max_files}；"
                "缩小 inputs、拆分任务或显式上调 TASK.yaml 的 packet_budget"
            )
    version = _task_roadmap_version(contract, data)
    branch_state = _branch_display(contract, data)
    lines = [
        f"# {'REVIEW PACKET' if review else 'TASK PACKET'} {task_id}",
        f"- roadmap: {data.get('roadmap') or '-'} version: {version} "
        f"branch: {branch_state['recorded'] or '-'}",
    ]
    if branch_state["warning"]:
        lines.append(f"- branch warning: {branch_state['warning']}")
    # ROLE-R03：packet 头部即显示项目身份，读者无需翻到 Responsibility 段
    header_ident = identity.contract_identity(contract) or {}
    lines.append(
        "- project: project_id={pid} kind={kind} scope={scope}".format(
            pid=header_ident.get("project_id") or "-",
            kind=header_ident.get("project_kind") or "-",
            scope=header_ident.get("install_scope") or "contract",
        )
    )
    lines.append("")
    if stage_view is not None:
        stages_text = ", ".join(
            f"{item.get('id')}:{item.get('kind')}/{item.get('status')}"
            for item in _pipeline_stages(pipeline_data or {})
        )
        lines.append("## Pipeline")
        lines.append(
            f"- template: {str((pipeline_data or {}).get('template') or '-')} "
            f"current: {str((pipeline_data or {}).get('current_stage') or '-')}"
        )
        lines.append(f"- stages: {stages_text}")
        # 0139：阶段写域标注（继承/显式/只读），避免 worker 被全拒时无从判断。
        stage_path_notes: list[str] = []
        for item in _pipeline_stages(pipeline_data or {}):
            stage_label = str(item.get("id") or "-")
            if _stage_readonly(item):
                stage_path_notes.append(
                    f"{stage_label}: (read-only stage, no writes)"
                )
            elif item.get("inherit_task_paths") is True:
                stage_path_notes.append(
                    f"{stage_label}: (inherited from task)"
                )
            elif "allowed_paths" in item:
                stage_path_notes.append(f"{stage_label}: (declared)")
            else:
                stage_path_notes.append(
                    f"{stage_label}: (missing allowed_paths; validate 将拒绝)"
                )
        if stage_path_notes:
            lines.append("- stage paths: " + "; ".join(stage_path_notes))
        rounds = (pipeline_data or {}).get("rounds") or []
        if rounds:
            lines.append(
                "- rounds: "
                + ", ".join(
                    f"{item.get('stage')}#{item.get('round')}={item.get('verdict')}"
                    for item in rounds
                    if isinstance(item, dict)
                )
            )
        lines.append(
            f"- stage packet: {stage_view.get('id')}（阶段材料独立预算；"
            "不把整链材料塞入）"
        )
        lines.append("")
    lines.append("## Read policy")
    lines.append(f"- must_read: TASK.yaml, {', '.join(input_refs) or '(none)'}")
    lines.append(
        "- may_read: "
        + (
            f"当前阶段 {stage_view.get('id')} allowed_paths/review_scope；任务 bundle"
            if stage_view is not None
            else "自己的任务 bundle、allowed_paths；评审任务另加 review_scope"
        )
    )
    if review:
        lines.append(
            "- review_inputs/review_scope 内任意大小文件可 Read 或 "
            "`mf context expand --reason packet_missing` 只读补读（写 READ-LOG）；"
            "review_scope 外仍拒绝"
        )
    lines.append(
        "- process_files: handoff.md / dev-record.md / evidence/ 由任务 bundle 白名单授权，"
        "独立于 allowed_paths/forbidden"
    )
    lines.append("- do_not_read: 其他任务、其他版本、archive、完整契约库")
    lines.append(f"- budget: files={max_files}, bytes={max_bytes}（effort={data.get('effort')}）")
    if stage_view is not None:
        lines.append(
            f"- stage: {stage_view.get('id')} kind={stage_view.get('kind')} "
            f"status={stage_view.get('status')} round={stage_view.get('round')}"
        )
        if _stage_readonly(stage_view):
            scope_items = _stage_scope_paths(pipeline_data or {}, stage_view)
            lines.append(
                "- stage_review_scope: "
                + (", ".join(scope_items) or "(空)")
                + "；review/verify 阶段只读"
            )
    if review:
        review_scope_items = [
            str(item) for item in (data.get("review") or {}).get("scope") or []
        ]
        separator = ", "
        lines.append(
            "- review_scope: "
            + (separator.join(review_scope_items) or "(继承目标 allowed_paths)")
        )
    # 0146：entry index 基座按本地注册解析（workspace 引用/legacy 绝对路径回退）。
    entry_project = (
        resolve_task_path_field(contract, data, "allowed_paths_base")
        or resolve_task_path_field(contract, data, "project_dir")
        or project_path
    )
    if stage_view is not None:
        entry_patterns = (
            _stage_scope_paths(pipeline_data or {}, stage_view)
            if _stage_readonly(stage_view)
            else _stage_allowed_paths(stage_view)
        )
    else:
        entry_patterns = [str(item) for item in data.get("allowed_paths") or []]
    entry_lines, entry_files, entry_bytes = _entry_index(
        entry_project, contract, entry_patterns
    )
    if entry_lines:
        lines.append("")
        lines.append("## Code entry index")
        lines.append("- 按 allowed_paths 前缀统计的相关源码/文档：")
        lines.extend(entry_lines)
        lines.append(f"- 合计: {entry_files} files / {entry_bytes}B")
        lines.append(
            "- 超预算提示: 使用 `mf context expand <path> --reason packet_missing` 分段读取"
            "（worker 限任务 bundle/被评审 bundle/allowed_paths，写入 READ-LOG），"
            "或拆分任务/在 TASK.yaml 上调 packet_budget"
        )
    lines.append("")
    lines.append("## Task summary")
    fence = chr(96) * 3
    lines.append(fence + "yaml")
    lines.append(
        yaml.safe_dump(
            _packet_task_summary(data), sort_keys=False, allow_unicode=True
        ).strip()
    )
    lines.append(fence)
    lines.append("- 完整 TASK 卡见 must_read 与受控 expand: 不在 packet 复制全文")
    lines.append("")

    lines.append("## Inputs (index)")
    input_lines = _packet_inputs_lines(contract, data.get("inputs") or {})
    if input_overflow and len(input_lines) > max_files:
        omitted = len(input_lines) - max_files
        input_lines = input_lines[:max_files] + [
            f"- ... 其余 {omitted} 项输入未在 packet 展开；"
            f"完整评审请用 mf task show {task_id} --review-packet，"
            "或对具体输入用 mf context expand <path> --reason packet_missing"
        ]
    lines.extend(input_lines or ["(none)"])
    # 0133：fix 任务前置 verify 任务 evidence 的 must_read 索引（只读、带 digest）。
    prerequisite = data.get("prerequisite_verify_evidence")
    if isinstance(prerequisite, dict) and prerequisite.get("records"):
        lines.append("")
        lines.append("## Prerequisite verify evidence")
        lines.append(
            "- 来源: depends_on 中 verify 任务；只读（写仍拒绝），"
            "按任务 inputs/must_read 的精确路径受控读取"
        )
        for record in prerequisite.get("records") or []:
            lines.append(
                f"- {record.get('task')}: {record.get('path')} "
                f"({record.get('bytes')}B, {record.get('digest')})"
            )
        if prerequisite.get("omitted"):
            lines.append(
                f"- ... 其余 {prerequisite.get('omitted')} 个证据文件未列入 "
                "must_read；需要时用 mf context expand 分段只读"
            )
    # MFP-0024：fix 任务 fixes / inputs.bugs 关联 BUG 只读摘要纳入任务包
    bug_refs: list[str] = []
    for ref in data.get("fixes") or []:
        if str(ref) not in bug_refs:
            bug_refs.append(str(ref))
    for ref in (data.get("inputs") or {}).get("bugs") or []:
        if str(ref) not in bug_refs:
            bug_refs.append(str(ref))
    if bug_refs:
        lines.append("")
        lines.append("## Linked BUGs")
        for bug_id in bug_refs:
            summary = _bug_summary(contract, bug_id)
            if summary is None:
                lines.append(f"- {bug_id}: 未找到")
            else:
                lines.append(summary)

    lines.append("")
    lines.append("## Project knowledge")
    knowledge_lines = knowledge.packet_lines(
        contract,
        delivery=data.get("delivery"),
        task=data,
        project_id=_project_id(contract),
    )
    if knowledge_lines:
        lines.extend(knowledge_lines)
    else:
        lines.append("(none)")
    lines.append("")

    lines.append("## Process paths (explicit)")
    local_handoff = project_path / ".meta-flow" / "handoffs" / f"{task_id}.md"
    local_dev = project_path / ".meta-flow" / "dev-records" / f"{task_id}.md"
    stage_review_mode = _stage_readonly(stage_view) if stage_view is not None else False
    if review or stage_review_mode:
        lines.append(f"- review: {bundle / 'review.md'}")
        lines.append(f"- review-handoff: {bundle / 'review-handoff.md'}")
    else:
        lines.append(f"- handoff: {bundle / 'handoff.md'}")
        lines.append(f"- dev-record: {bundle / 'dev-record.md'}")
    lines.append(f"- evidence: {bundle / 'evidence'}/")
    if not review and not stage_review_mode:
        lines.append(f"- 本地副本（可选）: {local_handoff}")
        lines.append(f"- 本地副本（可选）: {local_dev}")
    if str(data.get("kind") or "") == "verify" and not review:
        lines.append(
            "- 0142: verify evidence 只写任务 bundle evidence/（process paths 授权）；"
            "allowed_paths 中 evidence/ 前缀按 bundle 基座解释，不授权交付库写入"
        )
    lines.append(
        "- 以上流程路径由任务 bundle 白名单显式授权，与 allowed_paths/forbidden 独立；"
        "forbidden 仅约束交付工作区路径"
    )
    lines.append("")

    lines.append("## Allowed paths")
    if stage_view is not None:
        if stage_review_mode:
            lines.append("- （review/verify 阶段只读；写路径为空）")
        else:
            for item in _stage_allowed_paths(stage_view):
                lines.append(f"- {item}")
            if not _stage_allowed_paths(stage_view):
                lines.append("- （空；本阶段不容许写交付库）")
    else:
        for item in data.get("allowed_paths") or []:
            lines.append(f"- {item}")
    lines.append("")
    if stage_view is not None:
        if stage_review_mode:
            lines.append("## Stage review_scope")
            scope_items = _stage_scope_paths(pipeline_data or {}, stage_view)
            for item in scope_items:
                lines.append(f"- {item}")
            if not scope_items:
                lines.append("- （空）")
            lines.append("")
        lines.append("## Stage gate（执行门，不是新 acceptance）")
        gate = (
            stage_view.get("gate")
            if isinstance(stage_view.get("gate"), dict)
            else {}
        )
        for item in gate.get("criteria") or []:
            lines.append(f"- criteria: {item}")
        for item in gate.get("evidence") or []:
            lines.append(f"- evidence: {item}")
        if not gate.get("criteria") and not gate.get("evidence"):
            lines.append("- （模板未定义 gate；任务 acceptance 为准）")
        lines.append("")
    stage_verify = stage_view is not None and str(stage_view.get("kind") or "") == "verify"
    if str(data.get("kind") or "") == "verify" or stage_verify:
        verify_entries = (
            data.get("verify_scope")
            if isinstance(data.get("verify_scope"), list)
            else None
        )
        if not verify_entries:
            verify_entries = verify_scope_records(contract, data)
        verify_paths = _record_paths(verify_entries)
        if stage_verify:
            verify_paths = list(
                dict.fromkeys(
                    verify_paths
                    + _stage_scope_paths(pipeline_data or {}, stage_view)
                )
            )
        lines.append("## Verify scope（只读/受控执行）")
        for item in verify_paths:
            lines.append(f"- {item}")
        if not verify_paths:
            lines.append("- （空；先由 manager 声明 verifies/allowed_paths）")
        lines.append(
            f"- 执行通道: mf task check {task_id} -- <任务 acceptance/verify 命令>；"
            "路径须在 verify_scope 内，越界拒绝；写仍限 evidence/** 与 allowed_paths"
        )
        lines.append("")
    lines.append("## Acceptance")
    for item in data.get("acceptance") or []:
        lines.append("```yaml")
        lines.append(yaml.safe_dump(item, sort_keys=False, allow_unicode=True).strip())
        lines.append("```")
    lines.append("")
    lines.append("## Handoff")
    if review or stage_review_mode:
        lines.append(f"- 写入: {bundle / 'review-handoff.md'}（另写 {bundle / 'review.md'}）")
        lines.append(f"- 提交: mf task submit {task_id}")
    else:
        lines.append(f"- 写入: {bundle / 'handoff.md'}（开发记录 {bundle / 'dev-record.md'}）")
        lines.append(
            f"- 提交: mf task submit {task_id} --handoff {bundle / 'handoff.md'}"
        )
        lines.append(
            f"- 本地副本可用: --handoff {local_handoff} --dev-record {local_dev}"
        )
    lines.append("")
    lines.append("## Responsibility")
    lines.append(f"- next_owner: {data.get('next_owner')}")
    lines.append(f"- owner_role: {data.get('owner_role') or '-'}")
    lines.append(f"- executor_role: {data.get('executor_role') or '-'}")
    lines.append(f"- delivery: {data.get('delivery') or '-'}")
    contract_ident = identity.contract_identity(contract) or {}
    lines.append(f"- project_id: {contract_ident.get('project_id') or '-'}")
    lines.append(f"- project_kind: {contract_ident.get('project_kind') or '-'}")
    lines.append(
        f"- install_scope: {contract_ident.get('install_scope') or 'contract'}"
    )
    scope = _task_scope(data)
    scope_text = scope["mode"]
    if scope["projects"]:
        scope_text += " [" + ", ".join(scope["projects"]) + "]"
    lines.append(f"- scope: {scope_text}")
    project_dir, base = _task_display_dirs(contract, data)
    lines.append(f"- project_dir: {project_dir or '-'}")
    lines.append(f"- allowed_paths_base: {base or '-'}")
    lines.append(f"- risk: {(data.get('risk') or {}).get('level')}")
    lines.append(f"- review_mode: {(data.get('review') or {}).get('mode')}")
    if data.get("reviewed_by_task"):
        lines.append(f"- review_task: {data['reviewed_by_task']}")
    rework = data.get("rework")
    if isinstance(rework, dict):
        lines.append(
            f"- rework_decision: {rework.get('decision')} (auto={rework.get('auto')})"
        )
        lines.append(f"- rework_review: {rework.get('review_task')}")
        lines.append(
            "- rework_items: " + (", ".join(rework.get("items") or []) or "-")
        )
        lines.append(
            "- rework_allowed_paths: "
            + (", ".join(rework.get("allowed_paths") or []) or "-")
        )
    if data.get("reviews"):
        lines.append(f"- reviews: {data['reviews']}")
    lines.append(
        "- review_gate: 高风险任务由未参与实现的独立 reviewer 评审；实现者不自验收；"
        "结论仅 PASS|PASS_WITH_RISK|NEEDS_REWORK|BLOCKED；PASS_WITH_RISK 记录风险与接受人"
    )
    lines.append(
        f"- next_step: 每任务结束运行 mf task prompt {task_id} 明确下一责任 agent"
    )

    truncation_notes: list[str] = []
    if review:
        target_acceptance = [
            item
            for item in (target_data or {}).get("acceptance") or []
            if isinstance(item, dict)
        ]
        lines.append("")
        lines.append(f"## Target summary ({review_target_id})")
        lines.append(fence + "yaml")
        lines.append(
            yaml.safe_dump(
                _packet_task_summary(target_data or {}),
                sort_keys=False,
                allow_unicode=True,
            ).strip()
        )
        lines.append(fence)
        lines.append("")
        review_records = (
            (data.get("review") or {}).get("inputs")
            if isinstance(data.get("review"), dict)
            else None
        )
        if not isinstance(review_records, list) or not review_records:
            review_records = _review_input_records(contract, target_data or {})
        lines.append("## Review inputs (index)")
        lines.append(
            f"- TASK.yaml: {(review_bundle / 'TASK.yaml').as_posix()} "
            f"({(review_bundle / 'TASK.yaml').stat().st_size}B, read-only)"
            if (review_bundle / "TASK.yaml").is_file()
            else "- TASK.yaml: (missing)"
        )
        for record in review_records:
            if not isinstance(record, dict):
                continue
            path_text = str(record.get("path") or "").strip()
            if not path_text:
                continue
            extra = ""
            if record.get("bytes") is not None:
                extra += f", {record.get('bytes')}B"
            if record.get("digest"):
                extra += f", {record.get('digest')}"
            lines.append(
                f"- {record.get('source') or 'read-only'}: {path_text}"
                f"（只读{extra}；正文用 expand 分段，不在评审包内联）"
            )
        lines.append(
            f"- budget: files={max_files}, bytes={max_bytes}；"
            "超预算用 mf context expand --start/--end/--max-bytes 分段并写 READ-LOG"
        )
        lines.append("")
        lines.append("## Evidence summary (sha256)")
        for name in (
            "dev-record" + _DOT + "md",
            "handoff" + _DOT + "md",
            "evidence" + _SEP + "diff" + _DOT + "patch",
        ):
            item = review_bundle.joinpath(name)
            if not item.is_file():
                continue
            digest = _content_hash(item) or "sha256:unavailable"
            lines.append(f"- {name}: {digest} ({item.stat().st_size}B)")
        lines.append("")
        dev = review_bundle.joinpath("dev-record" + _DOT + "md")
        if not dev.is_file() or not dev.read_text(encoding="utf-8").strip():
            raise TaskError(f"评审包缺少被评审任务开发记录: {dev}")
        lines.append(f"## Dev record 摘要 ({review_target_id})")
        dev_excerpt = _document_excerpt(dev)
        lines.append(dev_excerpt)
        if "摘要截断" in dev_excerpt:
            truncation_notes.append(
                f"dev-record 仅摘要前 {_DOCUMENT_EXCERPT_BYTES}B；完整内容见 {dev}"
            )
        lines.append("")
        handoff = review_bundle.joinpath("handoff" + _DOT + "md")
        if not handoff.is_file() or not handoff.read_text(encoding="utf-8").strip():
            raise TaskError(f"评审包缺少被评审任务交接: {handoff}")
        lines.append(f"## Handoff 摘要 ({review_target_id})")
        handoff_excerpt = _document_excerpt(handoff)
        lines.append(handoff_excerpt)
        if "摘要截断" in handoff_excerpt:
            truncation_notes.append(
                f"handoff 仅摘要前 {_DOCUMENT_EXCERPT_BYTES}B；完整内容见 {handoff}"
            )
        lines.append("")
        lines.append(f"## Diff ({review_target_id})")
        backticks = chr(96) * 3
        diff_path = Path(review_bundle, "evidence", "diff" + _DOT + "patch")
        target_kind = str((target_data or {}).get("kind") or "")
        if diff_path.is_file():
            diff_text = diff_path.read_text(encoding="utf-8")
            stat_lines, hunk_text = _diff_stat_and_hunks(diff_text)
            lines.append("### diff stat")
            lines.extend(stat_lines or ["- (empty diff)"])
            if hunk_text:
                lines.append("### 关键 hunk")
                lines.append(backticks + "diff")
                lines.append(hunk_text)
                lines.append(backticks)
                if "已截断" in hunk_text:
                    truncation_notes.append(
                        "关键 hunk 仅显示部分文件/行；完整 diff 见 "
                        f"{diff_path}"
                    )
        elif target_kind in {"document", "design"}:
            # GUARD-R09：document 或 design 无 diff 不硬失败，给范围提示
            lines.append(
                f"（{target_kind} 任务没有 diff；按 review_scope 与交付产物评审，"
                "必要时请 manager 补证据）"
            )
        else:
            raise TaskError(f"评审包缺少被评审任务 diff: {diff_path}")
        lines.append("")
        lines.append(f"## Evidence index ({review_target_id})")
        index_lines, warnings, index_truncated = _evidence_index_lines(
            review_bundle, target_acceptance
        )
        lines.extend(index_lines)
        if index_truncated:
            truncation_notes.append(
                f"证据索引仅列前 {_EVIDENCE_INDEX_LIMIT} 项；"
                "其余文件见 evidence 目录"
            )
        if warnings:
            lines.append("")
            lines.append("## Evidence organization warnings")
            lines.extend(f"- {item}" for item in warnings)
        if truncation_notes:
            lines.append("")
            lines.append("## Truncation notice")
            lines.append("- 评审包按预算/篇幅截断，以下内容未完整复制：")
            lines.extend(f"- {item}" for item in truncation_notes)
            lines.append(
                "- 需要时用 `mf context expand <path> --reason packet_missing` "
                "只读补读（写 READ-LOG；review_scope 外仍拒绝）。"
            )
        lines.append("")
        lines.append("## Review Output")
        lines.append(f"- 评审意见: {bundle.joinpath('review' + _DOT + 'md')}")
        lines.append(
            f"- 评审交接: {bundle.joinpath('review-handoff' + _DOT + 'md')}"
        )

    text = "\n".join(lines).rstrip() + "\n"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    text += f"\npacket_digest: {digest}\n"
    if len(text.encode("utf-8")) > max_bytes:
        review_hint = (
            "；评审任务可用 mf task show <id> --review-packet 查看摘要，"
            "具体输入用 mf context expand 分段补读"
            if review or str(data.get("kind") or "") == "review"
            else ""
        )
        raise TaskError(
            f"任务包 {len(text.encode('utf-8'))} 字节超过预算 {max_bytes}；"
            "缩小 inputs、拆分任务，或使用 mf context expand <path> --reason packet_missing "
            f"分段读取后再生成任务包{review_hint}"
        )
    target = bundle / ("review-packet.md" if review else "packet.md")
    target.write_text(text, encoding="utf-8")
    digest_name = "review-packet.sha256" if review else "packet.sha256"
    (bundle / digest_name).write_text(digest + "\n", encoding="utf-8")
    return text


def _prompt_pipeline(
    project: str | Path,
    task_id: str,
    data: dict[str, Any],
    pipeline: dict[str, Any],
    contract: Path,
    bundle: Path,
) -> str:
    """pipeline 任务的阶段感知提示词（单一验收、阶段 gate）。"""
    version = _task_roadmap_version(contract, data)
    branch_state = _branch_display(contract, data)
    status = str(data.get("status") or "")
    stage = _current_stage(pipeline) or {}
    stage_id = str(stage.get("id") or "-")
    stage_kind = str(stage.get("kind") or "-")
    executor = _stage_executor(stage) if stage else "worker"
    owner = str(data.get("next_owner") or executor)
    stages_text = ", ".join(
        f"{item.get('id')}:{item.get('kind')}/{item.get('status')}"
        for item in _pipeline_stages(pipeline)
    )
    contract_ident = identity.contract_identity(contract) or {}
    lines = [
        f"responsible_agent: {owner}",
        f"task: {task_id}",
        f"kind: {data.get('kind') or '-'}",
        f"status: {status}",
        f"risk: {(data.get('risk') or {}).get('level')}",
        f"pipeline: {pipeline.get('template') or '-'} "
        f"current={pipeline.get('current_stage') or '-'}",
        f"stages: {stages_text}",
        f"stage: {stage_id} kind={stage_kind} round={stage.get('round')} "
        f"executor={executor} status={stage.get('status')}",
        f"roadmap: {data.get('roadmap') or '-'}",
        f"version: {version}",
        f"branch: {branch_state['recorded'] or '-'}"
        + (
            f"（当前 {branch_state['observed'] or 'detached'}）"
            if branch_state["observed"] or branch_state["detached"]
            else ""
        ),
        *(
            [f"branch warning: {branch_state['warning']}"]
            if branch_state["warning"]
            else []
        ),
        f"next_owner: {data.get('next_owner')}",
        f"delivery: {data.get('delivery') or '-'}",
        f"project_id: {contract_ident.get('project_id') or '-'}",
        f"project_kind: {contract_ident.get('project_kind') or '-'}",
        f"install_scope: {contract_ident.get('install_scope') or '-'}",
        f"project_dir: {_task_display_dirs(contract, data)[0] or '-'}",
        "",
    ]
    if status in {"ready", "rejected"}:
        lines.extend(
            [
                f"当前阶段 {stage_id}（{stage_kind}）待启动。",
                f"先运行：mf task show {task_id} --packet",
                f"运行 mf task start {task_id} 启动阶段 {stage_id}；成功后用 mf task heartbeat 记录步骤。",
                "只写当前阶段 allowed_paths；阶段 gate 不是新 acceptance，任务 acceptance 唯一。",
                "任务链：阶段只按顺序推进；不得跳过前置阶段。",
            ]
        )
    elif status == "rework":
        lines.extend(
            [
                "review/verify 阶段结论 NEEDS_REWORK，目标阶段已回退（round+1）。",
                f"先读取 {bundle / 'review.md'} 和 {bundle / 'review-handoff.md'}，只整改必须整改项。",
                f"运行 mf task rework {task_id} 开始阶段 {stage_id}"
                f"（round={stage.get('round')}；不要用 mf task start）。",
                f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
            ]
        )
    elif status == "in_progress":
        if stage_kind in {"review", "verify"}:
            lines.extend(
                [
                    f"当前是 {stage_kind} 阶段（只读）：不得修改实现代码或任务 acceptance；"
                    "评审者必须与实现者不同 session/owner（已在 start 校验）。",
                    f"只读任务包、diff、开发记录、交接和阶段 review_scope 内源码；"
                    f"在 {bundle / 'review.md'} 写评审意见、{bundle / 'review-handoff.md'} 写评审交接。",
                    "结论只能 PASS / PASS_WITH_RISK / NEEDS_REWORK / BLOCKED；"
                    "PASS_WITH_RISK 必须写风险与接受人；NEEDS_REWORK 写原因/风险/影响/期望与必须整改项。",
                    f"完成后 mf task submit {task_id}；由 manager 接受阶段。",
                ]
            )
        elif stage_kind == "final-review":
            lines.extend(
                [
                    "当前是 final-review 阶段（manager）：核对任务 acceptance、P4/REQ/证据/风险。",
                    f"完成后 mf task submit {task_id}，再 mf task accept {task_id} --verdict PASS。",
                ]
            )
        else:
            lines.extend(
                [
                    f"当前阶段 {stage_id}（{stage_kind}）：只写阶段 allowed_paths。",
                    f"先运行：mf task show {task_id} --packet",
                    f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                    "决策分级：D0/D1 不自行决定（写 BLOCKED/交接升级）；D2 技术决策记录结论。",
                ]
            )
    elif status == "submitted":
        lines.extend(
            [
                f"阶段 {stage_id} 已提交，等待 manager 接受。",
                "先读取 dev-record/handoff/evidence 与 review 结论（若为 review 阶段）。",
                f"运行 mf task accept {task_id} --verdict PASS|PASS_WITH_RISK|NEEDS_REWORK|BLOCKED。",
                "PASS/PASS_WITH_RISK：推进下一阶段或完成链（任务 acceptance 唯一）。",
                "NEEDS_REWORK：阶段 failed，回到最近实现阶段 round+1；第 3 次停止自动循环升级 manager/user。",
                "阶段 gate 不能替代任务 acceptance；manager 不得事后追加验收项。",
            ]
        )
    elif status == "blocked":
        lines.extend(
            [
                "任务/阶段以 BLOCKED 提交；先读交接与证据，再裁决：",
                "1) 改卡/扩阶段 allowed_paths 后用 mf task release/rework 恢复；"
                "2) 开 CHG/BUG/MFP/新卡重排；3) mf task reject 并记录原因。",
                "不得留空下一责任；评审阶段不自动推进。",
            ]
        )
    elif status == "accepted":
        lines.append("任务链已验收；规划并创建下一个任务卡。")
    else:
        lines.append(f"检查任务状态并决定 accept/release：mf task show {task_id}。")
    lines.append("")
    lines.append(
        f"责任链：每任务后运行 mf task prompt {task_id}，明确 next_owner；"
        "实现者不得自验收；阶段 gate 不是新 acceptance。"
    )
    return "\n".join(lines).rstrip() + "\n"


def prompt_text(project: str | Path, task_id: str) -> str:
    path, data = load_task(project, task_id)
    if relation := superseded.exclusion(resolve_contract(project), path, data):
        return superseded.explain(relation)
    status = str(data.get("status"))
    kind = str(data.get("kind"))
    risk = str((data.get("risk") or {}).get("level"))
    review_id = data.get("reviewed_by_task")
    review_task = None
    review_task_path: Path | None = None
    if review_id:
        review_task_path, review_task = load_task(project, str(review_id))
    contract = resolve_contract(project)
    bundle = _bundle(contract, task_id)
    if isinstance(data.get("pipeline"), dict):
        return _prompt_pipeline(project, task_id, data, data["pipeline"], contract, bundle)
    version = _task_roadmap_version(contract, data)
    branch_state = _branch_display(contract, data)

    if (
        status == "submitted"
        and kind != "review"
        and review_id
        and review_task
        and review_task.get("status") in {"ready", "in_progress", "rejected"}
    ):
        text = prompt_text(project, str(review_id))
        return f"parent_task: {task_id}\nreview_task: {review_id}\n\n{text}"

    if status == "draft":
        owner = "manager"
    elif status in {"ready", "in_progress", "rejected", "rework"}:
        owner = str(data.get("executor_role") or data.get("owner_role") or "worker")
    elif status == "submitted":
        if kind != "review" and review_task and review_task.get("status") in {"ready", "in_progress"}:
            owner = "worker"
        else:
            owner = "manager"
    else:
        owner = "manager"

    lines = [
        f"responsible_agent: {owner}",
        f"task: {task_id}",
        f"kind: {kind}",
        f"status: {status}",
        f"risk: {risk}",
        f"roadmap: {data.get('roadmap') or '-'}",
        f"version: {version}",
        f"branch: {branch_state['recorded'] or '-'}"
        + (
            f"（当前 {branch_state['observed'] or 'detached'}）"
            if branch_state["observed"] or branch_state["detached"]
            else ""
        ),
        *(
            [f"branch warning: {branch_state['warning']}"]
            if branch_state["warning"]
            else []
        ),
        f"next_owner: {data.get('next_owner')}",
        f"owner_role: {data.get('owner_role') or '-'}",
        f"executor_role: {data.get('executor_role') or '-'}",
        f"delivery: {data.get('delivery') or '-'}",
        f"project_id: {(identity.contract_identity(contract) or {}).get('project_id') or '-'}",
        f"project_kind: {(identity.contract_identity(contract) or {}).get('project_kind') or '-'}",
        f"install_scope: {(identity.contract_identity(contract) or {}).get('install_scope') or '-'}",
        f"project_dir: {_task_display_dirs(resolve_contract(project), data)[0] or '-'}",
        f"allowed_paths_base: {_task_display_dirs(resolve_contract(project), data)[1] or '-'}",
        "",
    ]
    if status == "cancelled":
        lines.extend(
            [
                "任务已取消（manager 裁决/取消，未执行）；证据保留。",
                "如需继续：manager 新建任务卡，或按范围外流程开 CHG/BUG/MFP；"
                "review 卡取消时目标任务已解除评审门，可重新评审或直接验收。",
            ]
        )
        lines.append("")
        lines.append(
            f"责任链：每任务后运行 mf task prompt {task_id}，明确 next_owner；实现者不得自验收。"
        )
        return "\n".join(lines).rstrip() + "\n"
    if owner == "worker":
        if kind == "review":
            lines.extend(
                [
                    f"你是独立评审者，不得是实现者。先运行：mf task show {task_id} --review-packet",
                    "只读任务包、diff、开发记录、交接和 review_scope 内源码；不要修改实现代码或验收标准。",
                    "review_scope 内任意大小文件可 Read 或 mf context expand --reason packet_missing 只读补读"
                    "（写 READ-LOG）；review_scope 外仍拒绝。",
                    f"在 {bundle / 'review.md'} 写评审意见，在 {bundle / 'review-handoff.md'} 写评审交接。",
                    "结论只能是 PASS / PASS_WITH_RISK / NEEDS_REWORK / BLOCKED；"
                    "PASS_WITH_RISK 必须写风险与接受人。",
                    "通过：结论 PASS，然后 mf task submit；由 manager 验收。",
                    "不通过：结论 NEEDS_REWORK，列出必须整改项（ID/文件/行/要求/验收方法），submit；"
                    "manager 接受 review 后，实现任务自动回流 worker 返工（所有风险级别），无需 manager 退回。",
                    "NEEDS_REWORK 时必须写 rework_summary 人话说明：reason（返工原因）、risk（风险）、"
                    "impact（问题影响）、expectation（期望结果）；缺失会被拒绝提交。",
                    "必须整改项可用表格或 `### R1/M1a/BUG-0018 ...` 小节；"
                    "review-handoff.md 声明 rework_scope: in-scope|out-of-scope|disputed；"
                    "范围外事项用 rework_requires: acceptance,bug,mfp,chg 标注，"
                    "manager 另开单，不阻塞范围内返工。",
                    "下一环节写 worker 直接重做（mf task rework）；不得留空。",
                ]
            )
        elif status == "rework":
            if not _review_task_needs_rework(review_task, review_task_path):
                lines.extend(
                    [
                        "关联 review 已不在 NEEDS_REWORK（可能已重置 ready）；",
                        f"请运行 mf task start {task_id} 清理陈旧 verdict 并恢复，不要用 mf task rework。",
                    ]
                )
            else:
                lines.extend(
                    [
                        "review 结论 NEEDS_REWORK，整改项在原验收/范围内，已自动回流（所有风险级别）。",
                        "先读取 review.md 和 review-handoff.md，只整改必须整改项。",
                        f"运行 mf task rework {task_id} 开始（记录 review id、整改项、allowed_paths 与 lease；不要用 mf task start）。",
                        "worker 不得从 submitted 直接开始；提交后不可继续编辑。",
                        f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                        "提交后等待复审和 manager 验收；manager 会收到 task.rework 审计通知。",
                    ]
                )
        elif status == "rejected":
            needs_rework = _review_task_needs_rework(review_task, review_task_path)
            lines.extend(
                [
                    "先读取 review.md 和 review-handoff.md，只整改必须整改项。",
                    (
                        "review 结论 NEEDS_REWORK，但任务状态为 rejected：worker 不得自行 "
                        "rework；manager 确认整改项在原范围内后运行 "
                        f"mf task rework {task_id} --manager-decision --reason <原因> 恢复，"
                        "范围外事项由 manager 另开 CHG/BUG/MFP/新卡。"
                        if needs_rework
                        else f"编辑前先运行：mf task start {task_id}（取得 lease；无交付根绑定时加 --project-dir <交付库>）。"
                    ),
                    "提交后不可继续编辑；再次返工需评审/验收结论明确后重新开始。",
                    f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                    "等待复审和 manager 验收。",
                ]
            )
        elif kind == "verify":
            lines.extend(
                [
                    f"你是独立验证者（非实现者）；先运行：mf task show {task_id} --packet",
                    "只读被验证对象与 verify_scope 内源码/测试；写仍限 evidence/** 与 "
                    "任务 allowed_paths，不得改实现代码或验收标准。",
                    f"受控执行验证：mf task check {task_id} -- <任务 acceptance/verify 命令>；"
                    "越界命令/路径拒绝（fail-closed），不要用任意 shell 透传。",
                    "直接 pytest/ruff/uv run 参数按读处理，但路径必须在 verify_scope 内；"
                    "执行结果写 evidence 并在 dev-record/handoff 记录命令、退出码与摘要。",
                    f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，"
                    "再 mf task submit。",
                ]
            )
        else:
            lines.extend(
                [
                    f"先运行：mf task show {task_id} --packet",
                    f"只写 allowed_paths；完成后写 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                    "决策分级：D0/D1 不自行决定（写 BLOCKED/交接升级）；D2 技术决策记录结论；D3 留审计。",
                    "任务粒度：只做可独立验证增量；跨模块规格由独立 verify 任务覆盖，不在单模块任务内假装覆盖。",
                ]
            )
            if review_id:
                lines.append(f"提交后 manager 会推进 review 任务 {review_id}；不要自行验收。")
            else:
                lines.append("提交后由 manager 评审并验收；不要自行验收。")
    elif owner == "manager" and kind == "review" and status in {
        "ready",
        "in_progress",
        "rejected",
    }:
        lines.extend(
            [
                f"你是设计文档/规格评审者（manager；REQ-0024/DP-ORCH-01）。先运行：mf task show {task_id} --review-packet",
                "设计评审=manager；实现/verify 评审=独立 worker。评审者不得是作者/实现者。",
                "只读评审：不得修改设计正文、实现代码或验收标准；不读 archive（除非用户 grant/maintainer）。",
                "评审检查：需求/设计/契约/测试/安全/范围/可维护性；D2 只约束实现评审，设计评审不套用实现独立性规则。",
                f"在 {bundle / 'review.md'} 写评审意见，在 {bundle / 'review-handoff.md'} 写评审交接。",
                "结论只能是 PASS / PASS_WITH_RISK / NEEDS_REWORK / BLOCKED；"
                "PASS_WITH_RISK 必须写风险与接受人；NEEDS_REWORK 写原因/风险/影响/期望与必须整改项。",
                "完成后 mf task submit；由 manager 验收评审记录并推进设计整改。",
            ]
        )
    elif owner == "manager" and kind in {"verify", "document", "decision"} and status in {
        "ready",
        "in_progress",
        "rejected",
        "rework",
    }:
        lines.extend(
            [
                f"你是 manager 执行者（{kind}）：先运行 mf task start {task_id} 取得 lease。",
                "只写 allowed_paths 与任务 bundle；完成后写 dev-record.md 和 handoff.md，"
                "再 mf task submit。",
                "manager 可执行自己拥有的 verify/document/decision 任务，"
                "但不得执行实现/设计任务，也不得自验收实现。",
                "提交后按任务状态验收/裁决；不要跳过验收门。",
            ]
        )
    elif owner == "designer":
        lines.extend(
            [
                f"你是 designer（设计责任主体）。先运行：mf task show {task_id} --packet",
                "只写 contract 设计区（architecture/、specs/、P2 设计包）与任务 bundle；不写子项目源码。",
                "输出设计包 DP/SPEC/映射/跨子项目验证与预研计划；design 任务不写生产源码。",
                "决策分级：D0/D1 不自行决定（写 BLOCKED/交接升级）；D2 技术决策记录结论。",
                f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                "提交后由 manager 验收设计；不要自行验收；角色切换请在用户终端执行 mf role --as。",
            ]
        )
    else:
        if status == "draft":
            lines.append("任务卡缺验收标准；先补全 acceptance，再置为 ready。")
        elif status == "submitted":
            if kind in {"verify", "document", "decision"}:
                lines.append(
                    f"先审阅 dev-record/handoff/evidence，再 mf task accept {task_id} "
                    "--verdict PASS|PASS_WITH_RISK。"
                )
                lines.append("manager 执行自己的非实现类任务后仍需显式验收记录。")
            elif kind == "review":
                rework_scope = _read_rework_scope(bundle)
                recorded_verdict = _read_review_verdict(bundle) or data.get("review_verdict")
                lines.append(f"先读取 review.md / review-handoff.md，再 mf task accept {task_id}。")
                lines.append(
                    "评审门：确认评审者未参与实现；结论仅为 PASS/PASS_WITH_RISK/"
                    "NEEDS_REWORK/BLOCKED；PASS_WITH_RISK 需风险与接受人。"
                )
                if recorded_verdict == "NEEDS_REWORK":
                    _, summary_missing = _read_rework_summary(bundle)
                    if (
                        rework_scope.get("scope") == "in-scope"
                        and not summary_missing
                    ):
                        lines.append(
                            "NEEDS_REWORK：范围内整改项会自动回流实现 worker（所有风险级别）；"
                            "rework_requires 标注的范围外事项由你另开单，不阻塞返工。"
                        )
                    else:
                        lines.append(
                            "NEEDS_REWORK：缺少 rework_summary 或 rework_scope 非 in-scope，不会自动回流；"
                            "让 reviewer 补齐说明后重开，或按范围外流程处理（开 CHG/BUG/MFP/新卡）。"
                        )
            elif review_id and review_task:
                if review_task.get("status") == "submitted":
                    lines.append(f"先 accept review 任务 {review_id}，再验收 {task_id}。")
                elif review_task.get("status") == "accepted":
                    if review_task.get("review_verdict") in {"PASS", "PASS_WITH_RISK"}:
                        lines.append(f"review 已通过；mf task accept {task_id} --verdict PASS。")
                    elif review_task.get("review_verdict") == "NEEDS_REWORK":
                        lines.append(
                            "review 结论 NEEDS_REWORK；未自动回流（范围外/缺说明），manager 需处理："
                        )
                        lines.append(
                            f"让 reviewer 补齐 rework_summary/范围声明后重开，或 "
                            f"mf task reject {task_id} --reason ... 让 worker 用 "
                            f"mf task rework {task_id} 开始；范围外事项开 CHG/BUG/MFP/新卡。"
                        )
                    else:
                        lines.append(
                            f"review 结论 {review_task.get('review_verdict')}；"
                            f"记录 BUG/新卡或 mf task reject {task_id} --reason ... 并说明裁决。"
                        )
                else:
                    lines.append(
                        f"等待 review 任务 {review_id} 完成；通过后再 mf task accept {task_id}。"
                    )
            else:
                lines.append(
                    f"无关联 review（manager 设计评审/评审已取消）："
                    f"mf task accept {task_id}，或按流程补评审后再验收。"
                )
            if risk == "critical":
                lines.append("critical 任务验收必须带 --user-approved-by <用户/记录>。")
        elif status == "blocked":
            lines.append("任务以 BLOCKED 提交；先读 handoff 的阻塞证据，再裁决：")
            lines.append(
                "1) 改卡/扩大 allowed_paths 后 worker 用 mf task start/rework 重新开始；"
                "2) 开 CHG/BUG/MFP/新卡重排；3) mf task reject 并记录原因。"
            )
            lines.append("关联评审任务保持 draft/ready，不派给评审者；不得留空下一责任。")
        elif status == "accepted":
            lines.append("任务已验收；规划并创建下一个任务卡。")
        else:
            lines.append(f"检查任务状态并决定 accept/reject：mf task show {task_id}。")
    if owner == "worker" and kind in {"implement", "fix", "verify"}:
        lines.append(
            f"后台/长任务：用 mf task heartbeat {task_id} --state working --step <当前步骤> "
            "写关键点心跳（start 后、长命令前后、异常、submit 前）；"
            f"manager 用 mf task watch {task_id} --until-terminal --timeout <秒> 监视终态"
            "（默认 notify-only；非终态退出/超时不等于完成）。"
        )
    lines.append("")
    lines.append(f"责任链：每任务后运行 mf task prompt {task_id}，明确 next_owner；实现者不得自验收。")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# 后台任务监视（R3-P4-T007 / SPEC-R3-PROCESS PROC-R13 / CHG-0016；
# R3-P4-T052 / DP-R3-P4-1.3.3 §A 终态、classification、退出码与 --until-terminal）
#
# - worker 在关键点写 heartbeat.json（start 后、长命令前后、异常、submit 前）；
# - manager 用 mf task watch 轮询任务状态/heartbeat/claude agents/session JSONL；
# - 终态集合/classification/退出码见 DP §A.1–A.2；非终态永不 exit 0；
# - --until-terminal 显式等待任务终态，--until-stage 等待阶段终态（阶段 submitted
#   后继续等待 accept/链终态，不提前 done）；
# - lease.session_id 为权威，heartbeat 只提供新鲜度/step；rework 后 heartbeat 与
#   lease 不一致按 stale-heartbeat 继续监视，不写 stuck-report、不误报完成；
# - 默认 notify-only；--stop-on-stuck 才停止匹配的 background agent；
# - 不做真实 spawn、自动回调，也不解析 TUI/CPU/内存/ML。
# ---------------------------------------------------------------------------

HEARTBEAT_STATES = ("working", "waiting", "long_tool", "blocked", "error", "done")
HEARTBEAT_FILE = "heartbeat.json"
WATCH_REPORT_FILE = "watch-report.json"
STUCK_REPORT_FILE = "stuck-report.md"
# DP-R3-P4-1.3.3 D1-1：任务终态与非终态集合。
WATCH_TERMINAL_STATES = ("submitted", "accepted", "blocked", "rejected", "cancelled")
WATCH_ATTENTION_STATES = frozenset({"blocked", "rejected", "cancelled"})
WATCH_NONTERMINAL_STATES = ("draft", "ready", "in_progress", "rework")
WATCH_TASK_STATUSES = WATCH_NONTERMINAL_STATES + WATCH_TERMINAL_STATES
# DP-R3-P4-1.3.3 D1-2：classification 枚举。
WATCH_CLASSIFICATIONS = (
    "terminal",
    "timeout",
    "status_changed",
    "stuck",
    "stale-heartbeat",
    "done-without-submit",
)
WATCH_EXIT_DONE = 0
# DP-R3-P4-1.3.3 D2-1/D2-2：0=submitted/accepted；2=blocked/rejected/cancelled；
# 3=非终态/超时/status_changed/stale-heartbeat（rework 默认 3）；
# 4=stuck；5=done/stopped 未提交；6=无心跳/legacy。
WATCH_EXIT_ATTENTION = 2
WATCH_EXIT_WORKING = 3
WATCH_EXIT_STUCK = 4
WATCH_EXIT_DONE_WITHOUT_SUBMIT = 5
WATCH_EXIT_LEGACY = 6
_CLAUDE_DONE_STATES = {"done", "completed", "stopped", "finished", "exited"}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """原子写 JSON（heartbeat/watch-report 可能被并行读取）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def heartbeat_task(
    project: str | Path,
    task_id: str,
    *,
    state: str = "working",
    step: str | None = None,
    last_tool: str | None = None,
    note: str | None = None,
    session_id: str | None = None,
    owner: str | None = None,
) -> dict[str, Any]:
    """写任务 heartbeat.json；只允许 in_progress 且 lease 有效的执行者调用。"""
    _task_project_identity_guard(
        project, resolve_contract(project), action="heartbeat"
    )
    path, data = load_task(project, task_id)
    pipeline_for_actor = _pipeline_of(data)
    if pipeline_for_actor is None:
        _ensure_task_actor(task_id, data)
    status = str(data.get("status") or "")
    if status != "in_progress":
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不是 in_progress，不能写 heartbeat；"
            "先运行 mf task start",
            3,
        )
    if pipeline_for_actor is not None:
        stage_for_actor = _current_stage(pipeline_for_actor)
        if stage_for_actor is None or str(stage_for_actor.get("status")) != "in_progress":
            raise TaskError(
                f"任务 {task_id} 当前阶段未 in_progress，不能写 heartbeat；"
                "先运行 mf task start",
                3,
            )
        _stage_actor_allowed(task_id, data, stage_for_actor)
        identity_errors = _stage_identity_errors(
            task_id,
            stage_for_actor,
            actor=owner or os.environ.get("MF_WORKER_ID"),
            session_id=roles.current_session_id(session_id),
            action="写 heartbeat",
        )
        if identity_errors:
            raise TaskError("；".join(identity_errors), 3)
    lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
    if not lease or _lease_expired(data):
        raise TaskError(
            f"任务 {task_id} 的 lease 缺失或已失效，不能写 heartbeat；"
            "请运行 mf task start 重新取得 lease",
            3,
        )
    state_value = str(state or "working").strip()
    if state_value not in HEARTBEAT_STATES:
        raise TaskError(
            f"heartbeat state 只能是 {'|'.join(HEARTBEAT_STATES)}: {state_value}"
        )
    session_value = roles.current_session_id(session_id)
    if not session_value:
        raise TaskError(
            "缺少 session_id：请在 Claude 或 Codex 会话内运行（CLAUDE_CODE_SESSION_ID 或 CODEX_THREAD_ID），"
            "或显式传 --session-id",
            3,
        )
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    stage_fields: dict[str, Any] = {}
    if pipeline_for_actor is not None:
        stage_for_heartbeat = _current_stage(pipeline_for_actor)
        if stage_for_heartbeat is not None:
            executor = _stage_executor(stage_for_heartbeat)
            stage_fields = {
                "stage": stage_for_heartbeat.get("id"),
                "stage_kind": stage_for_heartbeat.get("kind"),
                "stage_round": stage_for_heartbeat.get("round"),
            }
    payload = {
        "task": task_id,
        "session_id": session_value,
        "host": roles.current_host(),
        "state": state_value,
        "step": str(step).strip() if step else None,
        "last_tool": str(last_tool).strip() if last_tool else None,
        "note": str(note).strip() if note else None,
        "owner": str(owner or lease.get("owner") or executor),
        "lease_expires_at": lease.get("expires_at"),
        **stage_fields,
        "at": _now(),
    }
    _write_json_atomic(path.parent / HEARTBEAT_FILE, payload)
    return payload


def _reset_heartbeat_for_rework(
    contract: Path,
    data: dict[str, Any],
    *,
    bundle: Path,
    previous_lease: dict[str, Any] | None,
    new_lease: dict[str, Any],
) -> dict[str, Any]:
    """rework 后重置/标记 heartbeat（DP-R3-P4-1.3.3 §A.5）。

    不删除旧内容：保留旧 session 作为占位并写 reset_at/reset_by=rework；
    watch 以 lease.session_id 为权威，会判 stale-heartbeat 并继续监视，
    不误报 done-without-submit。写 ledger ``heartbeat.reset``。
    """
    previous = _read_json_file(bundle / HEARTBEAT_FILE) or {}
    previous_lease = previous_lease if isinstance(previous_lease, dict) else {}
    old_session = (
        str(
            previous.get("session_id") or previous_lease.get("session_id") or ""
        ).strip()
        or "legacy"
    )
    payload = {
        "task": data.get("id"),
        "session_id": old_session,
        "state": "working",
        "step": "rework 重置：等待新会话写 heartbeat",
        "last_tool": previous.get("last_tool"),
        "note": "rework 后 heartbeat 重置；lease.session_id 为权威",
        "reset_at": _now(),
        "reset_by": "rework",
        "reset_from_session_id": old_session,
        "new_session_id": new_lease.get("session_id"),
    }
    _write_json_atomic(bundle / HEARTBEAT_FILE, payload)
    ledger_append(
        contract,
        {
            "event": "heartbeat.reset",
            "task": data.get("id"),
            "reason": "rework",
            "session_id": old_session,
            "new_session_id": new_lease.get("session_id"),
            "at": payload["reset_at"],
        },
    )
    return payload


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _age_seconds(raw: Any) -> float | None:
    parsed = _parse_timestamp(raw)
    if parsed is None:
        return None
    return max(0.0, (datetime.now(UTC) - parsed).total_seconds())


def _claude_projects_dir() -> Path:
    override = os.environ.get("MF_CLAUDE_PROJECTS_DIR")
    if override:
        return Path(override).expanduser()
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config).expanduser() if config else Path.home() / ".claude"
    return base / "projects"


def _project_slug(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path
    return "-" + str(resolved).lstrip("/").replace("/", "-")


def _find_session_log(project_dir: Path, session_id: str | None) -> Path | None:
    projects = _claude_projects_dir()
    if session_id:
        candidate = projects / _project_slug(project_dir) / f"{session_id}.jsonl"
        if candidate.is_file():
            return candidate
        matches = sorted(projects.glob(f"*/{session_id}.jsonl"))
        return matches[0] if matches else None
    directory = projects / _project_slug(project_dir)
    if not directory.is_dir():
        return None
    candidates = [item for item in directory.glob("*.jsonl") if item.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.stat().st_mtime)


def _read_tail_lines(path: Path, *, max_bytes: int = 65536, limit: int = 5) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - max_bytes))
            raw = handle.read()
    except OSError:
        return []
    text = raw.decode("utf-8", "replace")
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-limit:]


def _last_json_timestamp(lines: list[str]) -> str | None:
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        raw = item.get("timestamp") or item.get("ts") or item.get("at")
        if raw:
            return str(raw)
    return None


def _session_snapshot(project_dir: Path, session_id: str | None) -> dict[str, Any]:
    path = _find_session_log(project_dir, session_id)
    if path is None:
        return {
            "session_id": session_id,
            "path": None,
            "exists": False,
            "size": None,
            "mtime": None,
            "last_event_at": None,
            "age_seconds": None,
            "tail": [],
        }
    try:
        stat = path.stat()
    except OSError:
        stat = None
    tail = _read_tail_lines(path)
    last_event = _last_json_timestamp(tail)
    return {
        "session_id": session_id,
        "path": str(path),
        "exists": True,
        "size": stat.st_size if stat else None,
        "mtime": (
            datetime.fromtimestamp(stat.st_mtime, UTC).isoformat() if stat else None
        ),
        "last_event_at": last_event,
        "age_seconds": _age_seconds(last_event),
        "tail": [line[:400] for line in tail],
    }


def _fetch_claude_agents(*, timeout: float = 5.0) -> dict[str, Any]:
    binary = os.environ.get("MF_CLAUDE_BIN") or shutil.which("claude") or "claude"
    try:
        result = subprocess.run(
            [binary, "agents", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "items": [], "error": str(exc)}
    if result.returncode != 0:
        error = (result.stderr or result.stdout or "").strip()
        return {"available": False, "items": [], "error": error[:500] or "claude agents 失败"}
    try:
        items = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        return {"available": False, "items": [], "error": f"agents JSON 非法: {exc}"}
    if not isinstance(items, list):
        return {"available": False, "items": [], "error": "agents JSON 不是数组"}
    return {
        "available": True,
        "items": [item for item in items if isinstance(item, dict)],
        "error": None,
    }


def _match_agent(
    agents: dict[str, Any],
    *,
    session_id: str | None,
    project_dir: Path,
) -> dict[str, Any] | None:
    if not agents.get("available"):
        return None
    items = list(agents.get("items") or [])
    if session_id:
        for item in items:
            raw = item.get("sessionId") or item.get("session_id")
            if str(raw or "") == session_id:
                return item
    try:
        cwd = str(project_dir.expanduser().resolve())
    except OSError:
        cwd = str(project_dir)
    same_cwd = [item for item in items if str(item.get("cwd") or "") == cwd]
    if not same_cwd:
        return None

    def _started(item: dict[str, Any]) -> float:
        try:
            return float(item.get("startedAt") or 0)
        except (TypeError, ValueError):
            return 0.0

    return max(same_cwd, key=_started)


def _watch_authority_lease(data: dict[str, Any]) -> dict[str, Any]:
    """watch 权威 lease：pipeline 任务取当前阶段 lease，否则任务 lease。

    DP-R3-P4-1.3.3 §A.5：lease.session_id 是权威，heartbeat 只提供新鲜度/step。
    """
    pipeline = _pipeline_of(data)
    if pipeline is not None:
        stage = _current_stage(pipeline)
        lease = (stage or {}).get("lease")
        if isinstance(lease, dict) and lease:
            return dict(lease)
    lease = data.get("lease")
    return dict(lease) if isinstance(lease, dict) else {}


def _watch_terminal_states(raw: Any) -> set[str]:
    """解析 --terminal-states（逗号分隔/列表）；默认 DP §A.1 终态集合。"""
    if raw is None:
        return set(WATCH_TERMINAL_STATES)
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(item).strip() for item in raw if str(item).strip()]
    if not items:
        raise TaskError("--terminal-states 不能为空")
    unknown = [item for item in items if item not in WATCH_TASK_STATUSES]
    if unknown:
        raise TaskError(
            "--terminal-states 含未知任务状态: "
            + ", ".join(unknown)
            + f"；可选 {'|'.join(WATCH_TASK_STATUSES)}"
        )
    return set(items)


def _watch_evaluate(
    data: dict[str, Any],
    *,
    heartbeat: dict[str, Any] | None,
    heartbeat_age: float | None,
    session: dict[str, Any],
    agent: dict[str, Any] | None,
    stale_after: float,
    terminal_states: set[str],
    until_stage: str | None,
    until_terminal: bool,
    legacy_exit_codes: bool,
    initial: dict[str, Any] | None,
    authority_session: str | None = None,
) -> dict[str, Any]:
    """按 DP-R3-P4-1.3.3 §A.1–A.5 计算 watch 分类。

    - 终态集合命中 → terminal（submitted/accepted 0；blocked/rejected/cancelled 2）；
    - ``--until-stage`` 下任务 submitted 只是目标阶段等待 accept 的中间态（T051 R1）；
      目标阶段已 passed/failed/blocked 时立即返回阶段终态（T053 R1）；
    - lease.session_id 与 heartbeat.session_id 不一致 → stale-heartbeat，
      不写 stuck-report、不报 done-without-submit；
    - heartbeat 过期 → stuck；agent done/stopped 且 lease 会话匹配 → done-without-submit；
    - 其余非终态 → timeout/status_changed（观察期变化）。
    """
    status = str(data.get("status") or "")
    pipeline = _pipeline_of(data)
    stage = _current_stage(pipeline) if pipeline is not None else None
    stage_status = str((stage or {}).get("status") or "")
    lease = _watch_authority_lease(data)
    lease_session = str(lease.get("session_id") or "").strip() or None
    heartbeat_session = str((heartbeat or {}).get("session_id") or "").strip() or None
    agent_state = str((agent or {}).get("state") or (agent or {}).get("status") or "")
    result: dict[str, Any] = {
        "classification": "timeout",
        "reason": "",
        "detail": None,
        "terminal": False,
        "terminal_state": None,
        "stage_terminal": False,
        "immediate": False,
        "changed": False,
    }
    marker = {
        "status": status,
        "heartbeat_session": heartbeat_session,
        "stage_status": stage_status,
    }
    if initial is not None and marker != initial:
        result["changed"] = True

    # 1) 任务终态（链终态优先）。
    if status in terminal_states:
        stage_wait = (
            until_stage is not None
            and not until_terminal
            and status == "submitted"
        )
        if not stage_wait:
            result.update(
                classification="terminal",
                terminal=True,
                terminal_state=status,
                immediate=True,
                reason=f"任务已到达终态 {status}",
            )
            return result
        target = _stage_by_id(pipeline, until_stage) if pipeline is not None else None
        target_status = str((target or {}).get("status") or "")
        if target_status not in {"passed", "failed", "blocked"}:
            # T051 R1：--until-stage 下 submitted 不得提前 done；继续等待 accept/链终态。
            result.update(
                classification="status_changed",
                detail="stage-submitted",
                reason=f"任务已 submitted，继续等待阶段 {until_stage} accept/链终态",
            )
            return result
        # R1（T053）：目标阶段已终态（passed/failed/blocked）时不得空等 accept，
        # 落到第 2 段返回阶段终态（passed→exit 0，failed/blocked→exit 2）。

    # 2) --until-stage 目标阶段终态（passed/failed/blocked）。
    if until_stage is not None and pipeline is not None:
        target = _stage_by_id(pipeline, until_stage)
        target_status = str((target or {}).get("status") or "")
        if target_status == "passed":
            result.update(
                classification="terminal",
                stage_terminal=True,
                immediate=True,
                reason=f"阶段 {until_stage} 已 passed",
            )
            return result
        if target_status == "failed":
            result.update(
                classification="terminal",
                stage_terminal=True,
                immediate=True,
                detail="stage-failed",
                reason=f"阶段 {until_stage} 已 failed",
            )
            return result
        if target_status == "blocked":
            result.update(
                classification="terminal",
                stage_terminal=True,
                immediate=True,
                detail="stage-blocked",
                reason=f"阶段 {until_stage} 已 blocked",
            )
            return result

    # 3) rework：非终态，等待 worker 用 mf task rework 开始。
    if status == "rework":
        result.update(
            classification="status_changed",
            detail="rework",
            immediate=True,
            reason="任务处于 rework（等待 worker 用 mf task rework 开始）",
        )
        return result

    # 4) 尚未进入 in_progress（draft/ready 等）。
    if status != "in_progress":
        if result["changed"]:
            result.update(
                classification="status_changed",
                reason=f"任务状态变化为 {status}，仍在等待",
            )
        else:
            result.update(
                classification="timeout",
                detail="not_started",
                reason=f"任务尚未进入执行（{status or '-'}）",
            )
        return result

    # 5) heartbeat 与 lease 会话不一致：stale-heartbeat（A.5，优先于 stuck/done）。
    if (
        heartbeat is not None
        and heartbeat_session
        and lease_session
        and heartbeat_session != lease_session
    ):
        result.update(
            classification="stale-heartbeat",
            detail="session-mismatch",
            reason=(
                f"heartbeat.session_id={heartbeat_session} 与 "
                f"lease.session_id={lease_session} 不一致；"
                "继续监视，不写 stuck-report、不报完成"
            ),
        )
        return result

    # 6) agent 会话结束：只有与权威会话（lease.session_id 优先，其次 heartbeat）
    # 一致才算 done-without-submit；无权威会话时不误判完成（MFP-0136）。
    if agent_state in _CLAUDE_DONE_STATES:
        agent_session = str(
            (agent or {}).get("sessionId") or (agent or {}).get("session_id") or ""
        )
        matches = bool(authority_session) and agent_session == authority_session
        if matches:
            result.update(
                classification="done-without-submit",
                detail="agent-done",
                immediate=True,
                reason=f"claude agent 已 {agent_state} 但任务未提交",
            )
            return result

    # 7) 无 heartbeat：legacy/未写心跳（timeout detail=no_heartbeat，退出码 6）。
    if heartbeat is None or heartbeat_age is None:
        result.update(
            classification="timeout",
            detail="no_heartbeat",
            reason="无 heartbeat（legacy/未写心跳），无法判定进展",
        )
        return result

    heartbeat_state = str(heartbeat.get("state") or "")
    # 8) heartbeat 过期 → stuck（写 stuck-report；stop-on-stuck 才停止）。
    if heartbeat_age > stale_after:
        result.update(
            classification="stuck",
            detail="heartbeat-stale",
            immediate=True,
            reason=(
                f"heartbeat 已 {int(heartbeat_age)}s 未更新"
                f"（stale={int(stale_after)}s）"
            ),
        )
        return result
    if heartbeat_state == "done":
        result.update(
            classification="done-without-submit",
            detail="heartbeat-done",
            immediate=True,
            reason="heartbeat state=done 但任务未提交",
        )
        return result
    if heartbeat_state in {"blocked", "error", "waiting"}:
        result.update(
            classification="status_changed",
            detail=f"heartbeat-{heartbeat_state}",
            immediate=True,
            reason=f"heartbeat state={heartbeat_state}（需要人工/等待，非终态）",
        )
        return result
    if result["changed"]:
        result.update(
            classification="status_changed",
            reason="观察期 heartbeat/阶段状态变化（任务仍未终态）",
        )
        return result
    result.update(
        classification="timeout",
        detail="waiting",
        reason=(
            f"心跳新鲜（{int(heartbeat_age)}s），任务仍在执行"
            f"（state={heartbeat_state or 'working'}）"
        ),
    )
    return result


def _watch_exit_code(
    classification: str,
    *,
    detail: str | None = None,
    task_status: str | None = None,
    legacy_exit_codes: bool = False,
) -> int:
    """classification → 退出码（DP-R3-P4-1.3.3 §A.2）。

    ``--legacy-exit-codes`` 仅把 rework 映射回 2（一版兼容）；
    不恢复非终态 exit 0。
    """
    if classification == "terminal":
        if detail in {"stage-failed", "stage-blocked"}:
            return WATCH_EXIT_ATTENTION
        if task_status in WATCH_ATTENTION_STATES:
            return WATCH_EXIT_ATTENTION
        return WATCH_EXIT_DONE
    if classification == "stuck":
        return WATCH_EXIT_STUCK
    if classification == "done-without-submit":
        return WATCH_EXIT_DONE_WITHOUT_SUBMIT
    if classification == "stale-heartbeat":
        return WATCH_EXIT_WORKING
    if classification == "status_changed":
        if legacy_exit_codes and (
            task_status == "rework" or detail == "rework"
        ):
            return WATCH_EXIT_ATTENTION
        return WATCH_EXIT_WORKING
    # timeout 及其它非终态：无心跳/legacy 为 6，其余为 3。
    if detail == "no_heartbeat":
        return WATCH_EXIT_LEGACY
    if legacy_exit_codes and task_status == "rework":
        return WATCH_EXIT_ATTENTION
    return WATCH_EXIT_WORKING


def _terminate_agent_pid(pid: int) -> None:
    os.kill(pid, signal.SIGTERM)


def _stop_background_agent(
    agent: dict[str, Any] | None, heartbeat_session_id: str | None
) -> dict[str, Any]:
    """仅停止与 heartbeat.session_id 相同的 background agent（防误杀）。

    ``--session-id`` 只影响监视数据源，不能授权停止；缺失 heartbeat.session_id
    或与 agent 不一致时一律拒绝。
    """
    if not isinstance(agent, dict):
        return {"stopped": False, "reason": "未找到匹配的 claude agent"}
    if not heartbeat_session_id:
        return {"stopped": False, "reason": "缺少 heartbeat.session_id，拒绝停止"}
    agent_session = str(agent.get("sessionId") or agent.get("session_id") or "")
    if agent_session != heartbeat_session_id:
        return {
            "stopped": False,
            "reason": "agent session 与 heartbeat.session_id 不一致，拒绝停止",
        }
    if str(agent.get("kind") or "") != "background":
        return {"stopped": False, "reason": "只停止 background agent（interactive 不停止）"}
    raw_pid = agent.get("pid")
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return {"stopped": False, "reason": "agent 没有可用 pid"}
    try:
        _terminate_agent_pid(pid)
    except OSError as exc:
        return {"stopped": False, "pid": pid, "reason": f"停止失败: {exc}"}
    return {"stopped": True, "pid": pid, "signal": "SIGTERM", "at": _now()}


def _format_stuck_report(snapshot: dict[str, Any]) -> str:
    heartbeat = snapshot.get("heartbeat")
    task = snapshot
    session = snapshot.get("session") or {}
    agent = snapshot.get("agent") or {}
    lines = [
        f"# STUCK REPORT {snapshot.get('task')}",
        "",
        f"- 生成时间: {snapshot.get('checked_at')}",
        f"- 分类: {snapshot.get('classification')}",
        f"- 原因: {snapshot.get('reason')}",
        f"- 退出码: {snapshot.get('exit_code')}",
        "",
        "## 最后心跳",
        "",
    ]
    if heartbeat:
        lines.extend(
            [
                f"- at: {heartbeat.get('at')}（age={snapshot.get('heartbeat_age_seconds')}s）",
                f"- task/session_id: {heartbeat.get('task')} / {heartbeat.get('session_id')}",
                f"- state/step/last_tool: {heartbeat.get('state')} / "
                f"{heartbeat.get('step')} / {heartbeat.get('last_tool')}",
                f"- note: {heartbeat.get('note')}",
            ]
        )
    else:
        lines.append("- 无 heartbeat.json（legacy/未写心跳）")
    lease = task.get("lease") or {}
    lines.extend(
        [
            "",
            "## 任务状态与 lease",
            "",
            f"- status: {task.get('task_status')}",
            f"- next_owner: {task.get('next_owner')}",
            f"- lease.owner: {lease.get('owner')}",
            f"- lease.expires_at: {lease.get('expires_at')}",
            f"- lease.valid: {task.get('lease_valid')}",
            "",
            "## Session / JSONL",
            "",
            f"- session_id: {session.get('session_id')}",
            f"- path: {session.get('path')}",
            f"- exists: {session.get('exists')} size={session.get('size')} "
            f"mtime={session.get('mtime')}",
            f"- last_event_at: {session.get('last_event_at')} "
            f"（age={session.get('age_seconds')}s）",
            "",
            "## Agent 状态",
            "",
            f"- agents.available: {snapshot.get('agents_available')}",
            f"- matched: sessionId={agent.get('sessionId') or agent.get('session_id')} "
            f"kind={agent.get('kind')} state={agent.get('state') or agent.get('status')} "
            f"pid={agent.get('pid')}",
            f"- agents.error: {snapshot.get('agents_error')}",
            "",
            "## 日志尾部",
            "",
        ]
    )
    tail = session.get("tail") or []
    if tail:
        lines.extend(["### session JSONL", "", "```text", *tail, "```", ""])
    else:
        lines.extend(["- session 日志无可用尾部", ""])
    history = snapshot.get("history") or []
    lines.append("### watch 轮询")
    lines.append("")
    if history:
        for item in history[-10:]:
            lines.append(
                f"- {item.get('at')} classification={item.get('classification')} "
                f"heartbeat_age={item.get('heartbeat_age_seconds')} "
                f"agent_state={item.get('agent_state')}"
            )
    else:
        lines.append("- 无轮询记录")
    lines.append("")
    if snapshot.get("stop"):
        lines.append(f"- stop-on-stuck: {snapshot.get('stop')}")
    return "\n".join(lines).rstrip() + "\n"


def _write_watch_reports(bundle: Path, snapshot: dict[str, Any], *, stuck: bool) -> None:
    report_path = bundle / WATCH_REPORT_FILE
    snapshot["report_path"] = str(report_path)
    if stuck:
        snapshot["stuck_report_path"] = str(bundle / STUCK_REPORT_FILE)
    try:
        _write_json_atomic(report_path, snapshot)
    except OSError as exc:
        snapshot["report_error"] = str(exc)
    if stuck:
        try:
            (bundle / STUCK_REPORT_FILE).write_text(
                _format_stuck_report(snapshot), encoding="utf-8"
            )
        except OSError as exc:
            snapshot["stuck_report_error"] = str(exc)


def watch_task(
    project: str | Path,
    task_id: str,
    *,
    timeout: int = 900,
    stale: int = 300,
    interval: int = 10,
    stop_on_stuck: bool = False,
    session_id: str | None = None,
    agents_fetcher: Any = None,
    until_stage: str | None = None,
    until_terminal: bool = False,
    terminal_states: Any = None,
    legacy_exit_codes: bool = False,
) -> dict[str, Any]:
    """轮询任务状态/heartbeat/claude agents/session JSONL（DP-R3-P4-1.3.3 §A）。

    退出码：0=submitted/accepted；2=blocked/rejected/cancelled（或阶段
    failed/blocked）；3=非终态/超时/status_changed/stale-heartbeat；
    4=stuck；5=agent 结束但未提交；6=无心跳/legacy。
    ``until_terminal`` 等待任务进入终态集合；``until_stage`` 等待指定阶段
    passed/failed，阶段 submitted 后继续等待 accept/链终态（T051 R1）；
    ``legacy_exit_codes`` 仅一版兼容 rework=2，不恢复非终态 exit 0。
    """
    contract = resolve_contract(project)
    _task_project_identity_guard(project, contract, action="watch")
    path, data = load_task(project, task_id)
    target_stage_id = str(until_stage or "").strip() or None
    if target_stage_id is not None:
        pipeline_guard = _pipeline_of(data)
        if pipeline_guard is None:
            raise TaskError(f"任务 {task_id} 没有 pipeline，不支持 --until-stage")
        if _stage_by_id(pipeline_guard, target_stage_id) is None:
            raise TaskError(f"任务 {task_id} 不存在阶段 {target_stage_id}")
    resolved_terminal = _watch_terminal_states(terminal_states)
    bundle = path.parent
    project_dir = _task_project_path(contract, data)
    timeout_value = max(0, int(timeout))
    stale_after = float(max(0, int(stale)))
    interval_value = max(0, int(interval))
    wait_mode = bool(until_terminal or target_stage_id)
    deadline = time.monotonic() + timeout_value
    started_at = time.monotonic()
    history: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {}
    initial_marker: dict[str, Any] | None = None
    while True:
        data = _load(path)
        heartbeat = _read_json_file(bundle / HEARTBEAT_FILE)
        heartbeat_age = _age_seconds(heartbeat.get("at")) if heartbeat else None
        pipeline_view = _pipeline_of(data)
        lease = _watch_authority_lease(data)
        lease_session = str(lease.get("session_id") or "").strip() or None
        heartbeat_session = (
            str((heartbeat or {}).get("session_id") or "").strip() or None
        )
        # MFP-0136：lease.session_id 是分类权威；--session-id 只用于定位
        # 监视数据源（JSONL/agent），不改变 stale/done 的权威判定。
        authority_session = lease_session or heartbeat_session
        effective_session = (
            session_id
            or lease_session
            or heartbeat_session
            or data.get("implemented_session_id")
        )
        # 以执行者的宿主为准；监视者可以在另一种宿主中运行。
        host = lease.get("host") or (heartbeat or {}).get("host")
        if host == "codex":
            session = {"session_id": effective_session, "host": host, "exists": False, "tail": []}
            agents = {"available": False, "items": [], "error": None}
            agent = None
        else:
            session = _session_snapshot(project_dir, effective_session)
            agents = agents_fetcher() if agents_fetcher is not None else _fetch_claude_agents()
            agent = _match_agent(
                agents, session_id=effective_session, project_dir=project_dir
            )
        stage_snapshot = (
            _pipeline_stage_snapshot(_current_stage(pipeline_view))
            if pipeline_view is not None
            else None
        )
        until_stage_status: str | None = None
        if target_stage_id is not None and pipeline_view is not None:
            until_stage_view = _stage_by_id(pipeline_view, target_stage_id)
            until_stage_status = (
                str((until_stage_view or {}).get("status") or "") or None
            )
        evaluation = _watch_evaluate(
            data,
            heartbeat=heartbeat,
            heartbeat_age=heartbeat_age,
            session=session,
            agent=agent,
            stale_after=stale_after,
            terminal_states=resolved_terminal,
            until_stage=target_stage_id,
            until_terminal=bool(until_terminal),
            legacy_exit_codes=bool(legacy_exit_codes),
            initial=initial_marker,
            authority_session=authority_session,
        )
        if initial_marker is None:
            initial_marker = {
                "status": str(data.get("status") or ""),
                "heartbeat_session": (
                    str((heartbeat or {}).get("session_id") or "").strip() or None
                ),
                "stage_status": str((stage_snapshot or {}).get("status") or ""),
            }
        classification = str(evaluation["classification"])
        checked_at = _now()
        lease_valid = False
        expires = str(lease.get("expires_at") or "")
        if expires:
            parsed_expiry = _parse_timestamp(expires)
            lease_valid = (
                parsed_expiry is not None and parsed_expiry > datetime.now(UTC)
            )
        snapshot = {
            "task": task_id,
            "checked_at": checked_at,
            "timeout_seconds": timeout_value,
            "stale_seconds": stale_after,
            "interval_seconds": interval_value,
            "stop_on_stuck": bool(stop_on_stuck),
            "until_terminal": bool(until_terminal),
            "until_stage": target_stage_id,
            "terminal_states": sorted(resolved_terminal),
            "legacy_exit_codes": bool(legacy_exit_codes),
            "task_status": data.get("status"),
            "status": data.get("status"),
            "classification": classification,
            "terminal": bool(evaluation["terminal"]),
            "terminal_state": evaluation["terminal_state"],
            "stage_terminal": bool(evaluation["stage_terminal"]),
            "detail": evaluation["detail"],
            "next_owner": data.get("next_owner"),
            "stage": stage_snapshot,
            "until_stage_status": until_stage_status,
            "lease": lease,
            "lease_valid": lease_valid,
            "heartbeat": heartbeat,
            "heartbeat_age_seconds": heartbeat_age,
            "session": session,
            "agents_available": agents.get("available"),
            "agents_error": agents.get("error"),
            "agent": agent,
            "reason": evaluation["reason"],
            "elapsed_seconds": int(time.monotonic() - started_at),
            "stuck_report": None,
            "history": history[-10:],
        }
        history.append(
            {
                "at": checked_at,
                "classification": classification,
                "terminal": bool(evaluation["terminal"]),
                "detail": evaluation["detail"],
                "task_status": data.get("status"),
                "heartbeat_age_seconds": heartbeat_age,
                "agent_state": (agent or {}).get("state")
                or (agent or {}).get("status"),
                "session_age_seconds": session.get("age_seconds"),
            }
        )
        snapshot["history"] = history[-10:]
        if classification == "stale-heartbeat":
            # A.5：等待模式继续监视；bounded watch 报告 stale 后返回（exit 3）。
            if not wait_mode:
                snapshot["exit_code"] = WATCH_EXIT_WORKING
                _write_watch_reports(bundle, snapshot, stuck=False)
                return snapshot
        elif classification == "stuck":
            snapshot["exit_code"] = WATCH_EXIT_STUCK
            # 证据先行：先落盘 stuck-report/watch-report，再执行停止。
            _write_watch_reports(bundle, snapshot, stuck=True)
            if stop_on_stuck:
                snapshot["stop"] = _stop_background_agent(
                    agent, heartbeat_session
                )
                _write_watch_reports(bundle, snapshot, stuck=True)
            return snapshot
        elif classification in {"terminal", "done-without-submit"}:
            snapshot["exit_code"] = _watch_exit_code(
                classification,
                detail=evaluation["detail"],
                task_status=str(data.get("status") or ""),
                legacy_exit_codes=bool(legacy_exit_codes),
            )
            _write_watch_reports(
                bundle,
                snapshot,
                stuck=classification == "done-without-submit",
            )
            return snapshot
        elif classification == "status_changed" and not wait_mode:
            snapshot["exit_code"] = _watch_exit_code(
                classification,
                detail=evaluation["detail"],
                task_status=str(data.get("status") or ""),
                legacy_exit_codes=bool(legacy_exit_codes),
            )
            _write_watch_reports(bundle, snapshot, stuck=False)
            return snapshot
        now = time.monotonic()
        if now >= deadline:
            break
        sleep_for = (
            min(interval_value, max(0.0, deadline - now)) if interval_value else 0
        )
        if sleep_for > 0:
            time.sleep(sleep_for)
    snapshot["timeout"] = True
    snapshot["elapsed_seconds"] = int(time.monotonic() - started_at)
    classification = str(snapshot.get("classification") or "timeout")
    if classification not in WATCH_CLASSIFICATIONS:
        classification = "timeout"
        snapshot["classification"] = classification
    snapshot["exit_code"] = _watch_exit_code(
        classification,
        detail=snapshot.get("detail"),
        task_status=str(snapshot.get("task_status") or ""),
        legacy_exit_codes=bool(legacy_exit_codes),
    )
    _write_watch_reports(bundle, snapshot, stuck=False)
    return snapshot
