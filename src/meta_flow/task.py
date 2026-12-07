"""任务卡、评审任务、提示词与验收状态机。"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from . import bug, identity, knowledge, roles, widp
from .state import ledger_append, refresh_current, review_needs_rework, task_summary
from .workspace import (
    delivery_project_dir,
    load_current_state,
    registered_subprojects,
    resolve_contract,
)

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
    """任务观察目录：project_dir > delivery 交付库 > contract（SPEC S4.1）。"""
    raw = data.get("project_dir")
    if raw:
        return Path(str(raw)).expanduser().resolve()
    delivery = data.get("delivery")
    if delivery:
        path = delivery_project_dir(contract, str(delivery))
        if path is not None:
            return path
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
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise TaskError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise TaskError(f"{path} 顶层必须是映射")
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    data["updated_at"] = _now()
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
        if raw and not Path(str(raw)).expanduser().is_dir():
            errors.append(f"{field} 不是有效目录: {raw}")
    return errors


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
    base_raw = data.get("allowed_paths_base") or data.get("project_dir")
    base = Path(str(base_raw)).expanduser() if base_raw else None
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
    base_raw = data.get("allowed_paths_base") or data.get("project_dir")
    project_base = Path(str(base_raw)).expanduser() if base_raw else None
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
) -> dict[str, Any]:
    """创建任务卡；中高风险自动创建独立 review 任务。"""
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
    task["project_dir"] = str(project_dir) if project_dir else None
    task["allowed_paths_base"] = str(project_dir) if project_dir else None
    task["security"] = security_data
    task["owner_role"] = requested_owner
    task["executor_role"] = requested_executor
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
    if kind != "review" and with_review and mode in {"independent", "user"}:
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
    _path, data = load_task(project, task_id)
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
    for message in scope_messages + security_messages + mapping:
        (errors if active else warnings).append(message)
    if readiness_messages:
        if active and data.get("status") != "draft":
            errors.extend(readiness_messages)
        else:
            warnings.extend(readiness_messages)
    warnings.extend(inputs_warnings)
    if active and data.get("release_version"):
        errors.extend(release_task_errors(data))
    warnings.extend(security_warnings)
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
        items.append(data)
    return items


def load_task(project: str | Path, task_id: str) -> tuple[Path, dict[str, Any]]:
    contract = resolve_contract(project)
    path = _task_path(contract, task_id)
    return path, _load(path)


def _task_display_dirs(
    contract: str | Path | None, data: dict[str, Any]
) -> tuple[str | None, str | None]:
    """返回任务显示用的工作目录与 allowed_paths 基准（旧任务动态回退）。"""
    base = data.get("allowed_paths_base") or data.get("project_dir")
    project_dir = data.get("project_dir") or base
    if not base and contract is not None:
        path = delivery_project_dir(contract, str(data.get("delivery") or "") or None)
        if path is not None:
            base = str(path)
            project_dir = project_dir or base
    return (str(project_dir) if project_dir else None, str(base) if base else None)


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
            f"关联: review={data.get('reviewed_by_task') or '-'} "
            f"fixes={', '.join(str(item) for item in data.get('fixes') or []) or '-'}",
        ]
    )


def _check_dependencies(contract: Path, task: dict[str, Any]) -> None:
    for dep in task.get("depends_on") or []:
        other = _find_task_data(contract, str(dep))
        if other is None:
            raise TaskError(f"依赖任务不存在: {dep}")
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
    if implemented_by and identity["owner"] == implemented_by:
        errors.append(f"评审者 {identity['owner']} 是实现者，不能自评审")
    if implemented_session:
        if not identity["session_id"]:
            errors.append(
                "被评审任务记录了实现会话，但评审者缺少 session_id（fail-closed）："
                "请在独立会话运行，或由宿主提供 CLAUDE_CODE_SESSION_ID"
            )
        elif identity["session_id"] == implemented_session:
            errors.append("评审者与实现者是同一会话（/clear 不改变 session_id），不算独立")
    return errors


def start_task(
    project: str | Path,
    task_id: str,
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    path, data = load_task(project, task_id)
    _ensure_task_actor(task_id, data)
    _task_project_identity_guard(project, resolve_contract(project), action="start")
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
    if status not in {"ready", "rejected", "in_progress"}:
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
        if expected == "worker":
            independence_errors = _review_independence_errors(
                target, owner=owner, session_id=os.environ.get("CLAUDE_CODE_SESSION_ID")
            )
            if independence_errors:
                raise TaskError("；".join(independence_errors))
        review = data.get("review") if isinstance(data.get("review"), dict) else {}
        current_scope = review.get("scope")
        if isinstance(current_scope, str):
            current_scope = [current_scope]
        inherited = list(current_scope or [])
        inherited.extend(
            str(item) for item in target.get("allowed_paths") or []
        )
        review["scope"] = list(dict.fromkeys(item for item in inherited if item))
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
        if expected == "manager":
            # 设计评审由 manager 执行；记录 manager 身份供审计
            data["reviewed_by"] = identity["owner"] or "manager"
    contract = resolve_contract(project)
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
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


def rework_task(
    project: str | Path,
    task_id: str,
    *,
    owner: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """开始 review NEEDS_REWORK 的返工（MFP-0015 E3）。

    仅允许从 review NEEDS_REWORK 触发；记录 review id、整改项、allowed_paths 与
    lease。worker 不得直接从 submitted 编辑/开始。
    """
    path, data = load_task(project, task_id)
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
    contract = resolve_contract(project)
    _check_dependencies(contract, data)
    _check_wave_conflicts(contract, data)
    _record_task_branch(data, contract)
    project_path = Path(project).expanduser().resolve()
    exclude = contract if contract.is_relative_to(project_path) else None
    _save_worktree_snapshot(
        project_path,
        path.parent / "evidence" / "worktree-start.json",
        exclude,
    )
    scope = _read_rework_scope(review_path.parent)
    summary, summary_missing = _read_rework_summary(review_path.parent)
    existing = data.get("rework") if isinstance(data.get("rework"), dict) else {}
    lease = _new_lease(
        owner or str(data.get("executor_role") or data.get("owner_role") or "worker"),
        task_id,
        str(data.get("wave") or "W1"),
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
    data["status"] = "in_progress"
    data["next_owner"] = str(
        data.get("executor_role") or data.get("owner_role") or "worker"
    )
    data["started_at"] = _now()
    data["lease"] = lease
    _save(path, data)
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
    _ensure_task_actor(task_id, data)
    if not str(reason or "").strip():
        raise TaskError("withdraw 必须提供 --reason")
    role = _actor_role()
    if data.get("status") == "ready":
        return _cancel_ready_owned_task(
            project, task_id, path, data, reason=reason, action="withdraw", role=role
        )
    if data.get("status") != "submitted":
        raise TaskError(
            f"任务 {task_id} 当前状态 {data.get('status')} 不能 withdraw；"
            "只有 submitted 且下游未处理时可以撤回；ready 只允许 manager "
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
    实际宿主会话由 Claude Code 拉起；不得伪装已执行。宿主自带的 subagent
    执行结果仍通过 mf task start/submit 走同一状态机。
    """
    review_path, data = load_task(project, task_id)
    if data.get("kind") != "review":
        raise TaskError(f"{task_id} 不是 review 任务；dispatch 只接受评审任务")
    target_id = str(data.get("reviews") or "")
    if not target_id:
        raise TaskError(f"评审任务 {task_id} 未关联被评审任务")
    _, target = load_task(project, target_id)
    if target.get("status") != "submitted":
        raise TaskError(f"被评审任务 {target_id} 尚未 submitted，不能派发评审")
    if host not in {"claude-code", "manual"}:
        raise TaskError("host 只能是 claude-code|manual（R1 不支持 DSH/Agent Team）")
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
) -> list[str] | None:
    snapshot_path = bundle / "evidence" / "worktree-start.json" if bundle else None
    if bundle is not None and snapshot_path is not None and snapshot_path.is_file():
        return _snapshot_changes(project, bundle, exclude)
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
    target.write_text(
        json.dumps(_worktree_snapshot(project, exclude), ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    # 记录 start 前已存在的未跟踪文件；提交时排除，避免既有构建产物阻塞（MFP-0030）
    meta = {
        "untracked": sorted(_untracked_paths(project)),
        "ignored": sorted(_ignored_paths(project)),
    }
    target.with_name("worktree-start-meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def _snapshot_changes(project: Path, bundle: Path, exclude: Path | None = None) -> list[str] | None:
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
    pre_untracked: set[str] = set()
    meta_path = snapshot_path.with_name("worktree-start-meta.json")
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8")) or {}
        except json.JSONDecodeError:
            meta = {}
        if isinstance(meta, dict):
            pre_untracked = {str(item) for item in meta.get("untracked") or []}
    after = _worktree_snapshot(project, exclude)
    ignored_now = _ignored_paths(project)
    changed: set[str] = set()
    for path, meta in after.items():
        old = before.get(path)
        if old is None:
            changed.add(path)
            continue
        old_mtime, old_size, old_hash = old
        new_hash = meta.get("content_hash")
        if old_hash and new_hash:
            # STATE-R01：内容相同（touch 或还原）不算变更；内容变化仍拒绝。
            if old_hash != new_hash:
                changed.add(path)
        elif old_mtime != meta.get("mtime_ns") or old_size != meta.get("size"):
            changed.add(path)
    for path, (_mtime, _size, _hash) in before.items():
        if path in after:
            continue
        if path in ignored_now:
            # 旧快照可能包含 gitignored 安装镜像或构建产物；当前已忽略，不算变更
            continue
        changed.add(path)
    changed -= pre_untracked
    return sorted(changed)



def _parse_time(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def _overlapping_tasks(contract: Path, current: dict[str, Any]) -> list[dict[str, Any]]:
    """返回与本任务活动窗口重叠的其他任务（MFP-0011）。

    并行任务在同一工作区各自 submit 时，按任务开始/提交时间判断重叠窗口，
    只隔离重叠窗口内、属于其他任务 allowed_paths 的变更；历史任务与单任务
    场景不做豁免，越界仍会被拒绝。
    """
    current_start = _parse_time(current.get("started_at"))
    if current_start is None:
        return []
    current_end = _parse_time(current.get("submitted_at")) or datetime.now(UTC)
    current_id = str(current.get("id") or "")
    others: list[dict[str, Any]] = []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            data = _load(path)
        except TaskError:
            continue
        if str(data.get("id") or "") == current_id:
            continue
        if data.get("status") not in {"in_progress", "submitted"}:
            continue
        other_start = _parse_time(data.get("started_at"))
        if other_start is None:
            continue
        other_end = _parse_time(data.get("submitted_at")) or datetime.now(UTC)
        if other_start < current_end and current_start < other_end:
            others.append(data)
    return others


def _task_diff_paths(project: Path, data: dict[str, Any]) -> list[str] | None:
    """任务证据 diff 的路径集合：所有 allowed 变更（不随返工快照重置）。

    越界/并行归属仍由快照 + ownership 校验；证据 diff 必须覆盖任务全生命周期，
    否则返工重提会漏掉返工前的已跟踪修改与未跟踪新增文件（R4）。
    """
    changed = _changed_files(project)
    if changed is None:
        return None
    forbidden = [str(item) for item in data.get("forbidden") or []]
    allowed = [str(item) for item in data.get("allowed_paths") or []]
    base = Path(str(data.get("allowed_paths_base") or project))
    paths = []
    for path in changed:
        if _matches(path, forbidden, base=base):
            continue
        if not _matches(path, allowed, base=base):
            continue
        paths.append(path)
    return sorted(paths)


def _partition_changes(
    contract: Path,
    project: Path,
    data: dict[str, Any],
    bundle: Path,
    exclude: Path | None = None,
) -> tuple[list[str] | None, dict[str, str], list[str]]:
    """把本任务变更分为 owned / 其他并行任务归属 / 越界。

    返回 (owned, attributed, violations)；非 git 工作区返回 (None, {}, [])。
    """
    changed = _changed_files(project, bundle, exclude)
    if changed is None:
        return None, {}, []
    forbidden = [str(item) for item in data.get("forbidden") or []]
    allowed = [str(item) for item in data.get("allowed_paths") or []]
    base = Path(str(data.get("allowed_paths_base") or project))
    others = _overlapping_tasks(contract, data)
    owned: list[str] = []
    attributed: dict[str, str] = {}
    violations: list[str] = []
    for path in changed:
        if _matches(path, forbidden, base=base):
            violations.append(f"{path} (forbidden)")
            continue
        if _matches(path, allowed, base=base):
            owned.append(path)
            continue
        owner = None
        for other in others:
            other_allowed = [str(item) for item in other.get("allowed_paths") or []]
            other_base = Path(str(other.get("allowed_paths_base") or project))
            if other_allowed and _matches(path, other_allowed, base=other_base):
                owner = str(other.get("id") or "")
                break
        if owner:
            attributed[path] = owner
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
        owned, attributed, violations = _partition_changes(
            contract, project_path, data, bundle, exclude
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
        evidence_paths = _task_diff_paths(Path(project).expanduser().resolve(), data)
        _capture_diff(
            Path(project).expanduser().resolve(),
            bundle / "evidence" / "diff.patch",
            paths=evidence_paths,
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
                "text": "worker BLOCKED 提交；请 manager 裁决改卡/扩 allowed_paths/CHG/新卡，"
                "评审任务不自动推进",
            },
        )
        refresh_current(contract)
        return data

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
            "host": "claude-code",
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


REVIEW_VERDICT_RE = re.compile(
    r"verdict\s*[:=]\s*(PASS_WITH_RISK|PASS|NEEDS_REWORK|BLOCKED)", re.IGNORECASE
)


def _read_review_verdict(bundle: Path) -> str | None:
    for name in ("review-handoff.md", "review.md"):
        path = bundle / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        match = REVIEW_VERDICT_RE.search(text)
        if match:
            return match.group(1).upper()
        for verdict in ("PASS_WITH_RISK", "NEEDS_REWORK", "BLOCKED", "PASS"):
            if verdict in text:
                return verdict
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
        _, review_task = load_task(project, str(review_id))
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
    for bug_id in data.get("fixes") or []:
        bug.mark_fixed(contract, str(bug_id), task_id)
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
    """manager 取消自己拥有的 ready 任务（BUG-0009 A2）。

    review 卡取消为 cancelled，并解除目标任务的评审门（reviewed_by_task 置空），
    避免 ready 卡无人可执行造成死锁；verify/document/decision 置 rejected。
    仅 manager 且 executor_role=manager 的非实现类任务可取消。
    """
    kind = str(data.get("kind") or "")
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    if role != "manager":
        raise TaskError(
            f"{action} ready 任务只允许 manager 取消其拥有的任务（当前 {role}）", 3
        )
    owner = str(data.get("owner_role") or executor)
    if executor != "manager" or owner != "manager" or kind not in MANAGER_EXECUTABLE_KINDS:
        raise TaskError(
            f"任务 {task_id} 的 executor_role={executor} kind={kind}；"
            f"manager 只能 {action} 自己拥有的 review/verify/document/decision "
            "ready 任务；worker/designer 任务请由其执行者开始或另开 CHG",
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
            "from": "ready",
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
                "from": "ready",
                "to": "cancelled",
            },
        )
    refresh_current(contract)
    return data


def reject_task(project: str | Path, task_id: str, reason: str) -> dict[str, Any]:
    if not reason.strip():
        raise TaskError("reject 必须给出原因")
    path, data = load_task(project, task_id)
    role = _actor_role()
    status = str(data.get("status") or "")
    if status == "ready":
        return _cancel_ready_owned_task(
            project, task_id, path, data, reason=reason, action="reject", role=role
        )
    if status not in {"submitted", "in_progress", "rework", "blocked"}:
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不能 reject；"
            "ready 状态只允许 manager 取消自己拥有的 "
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
    for dep in task.get("depends_on") or []:
        other = _find_task_data(contract, str(dep))
        if other is None:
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
        nodes.append(
            {
                "id": task_id,
                "status": task.get("status"),
                "wave": task.get("wave") or "W1",
                "kind": task.get("kind"),
                "risk": (task.get("risk") or {}).get("level"),
            }
        )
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
    cycles = _dependency_cycles(tasks)
    if cycles:
        raise TaskError("任务依赖存在环: " + ", ".join(cycles))
    ready = []
    blocked = []
    for task in tasks:
        if task.get("status") not in {"ready", "rejected", "rework"}:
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
    return {"ready": ready, "blocked": blocked, "waves": waves, "conflicts": conflicts}


def next_tasks(project: str | Path, *, limit: int = 10) -> list[dict[str, Any]]:
    contract = resolve_contract(project)
    items = []
    for task in list_tasks(project):
        if task.get("status") not in {"ready", "rejected", "rework"}:
            continue
        if not _deps_satisfied(contract, task):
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
    if data.get("status") not in {"ready", "rejected", "in_progress"}:
        raise TaskError(f"任务 {task_id} 当前状态 {data.get('status')} 不能 release")
    previous = str(data.get("status"))
    if data.get("status") == "in_progress" and not _lease_expired(data) and not force:
        raise TaskError(f"任务 {task_id} lease 未过期；manager 回收需 --force")
    data["status"] = "ready"
    data["next_owner"] = "worker"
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
    lines = [f"- 证据总量: {len(files)} 个文件、{total_bytes}B"]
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

def packet_text(project: str | Path, task_id: str, *, review: bool = False) -> str:
    contract = resolve_contract(project)
    project_path = Path(project).expanduser().resolve()
    path, data = load_task(project, task_id)
    bundle = path.parent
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
    lines.append("## Read policy")
    lines.append(f"- must_read: TASK.yaml, {', '.join(input_refs) or '(none)'}")
    lines.append("- may_read: 自己的任务 bundle、allowed_paths；评审任务另加 review_scope")
    if review:
        lines.append(
            "- review_scope 内任意大小文件可 Read 或 `mf context expand --reason packet_missing` "
            "只读补读（写 READ-LOG）；review_scope 外仍拒绝"
        )
    lines.append(
        "- process_files: handoff.md / dev-record.md / evidence/ 由任务 bundle 白名单授权，"
        "独立于 allowed_paths/forbidden"
    )
    lines.append("- do_not_read: 其他任务、其他版本、archive、完整契约库")
    lines.append(f"- budget: files={max_files}, bytes={max_bytes}（effort={data.get('effort')}）")
    if review:
        review_scope_items = [
            str(item) for item in (data.get("review") or {}).get("scope") or []
        ]
        separator = ", "
        lines.append(
            "- review_scope: "
            + (separator.join(review_scope_items) or "(继承目标 allowed_paths)")
        )
    entry_base = data.get("allowed_paths_base") or data.get("project_dir")
    entry_project = (
        Path(str(entry_base)).expanduser().resolve() if entry_base else project_path
    )
    entry_lines, entry_files, entry_bytes = _entry_index(
        entry_project, contract, [str(item) for item in data.get("allowed_paths") or []]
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
    if review:
        lines.append(f"- review: {bundle / 'review.md'}")
        lines.append(f"- review-handoff: {bundle / 'review-handoff.md'}")
    else:
        lines.append(f"- handoff: {bundle / 'handoff.md'}")
        lines.append(f"- dev-record: {bundle / 'dev-record.md'}")
    lines.append(f"- evidence: {bundle / 'evidence'}/")
    if not review:
        lines.append(f"- 本地副本（可选）: {local_handoff}")
        lines.append(f"- 本地副本（可选）: {local_dev}")
    lines.append(
        "- 以上流程路径由任务 bundle 白名单显式授权，与 allowed_paths/forbidden 独立；"
        "forbidden 仅约束交付工作区路径"
    )
    lines.append("")

    lines.append("## Allowed paths")
    for item in data.get("allowed_paths") or []:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## Acceptance")
    for item in data.get("acceptance") or []:
        lines.append("```yaml")
        lines.append(yaml.safe_dump(item, sort_keys=False, allow_unicode=True).strip())
        lines.append("```")
    lines.append("")
    lines.append("## Handoff")
    if review:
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


def prompt_text(project: str | Path, task_id: str) -> str:
    _, data = load_task(project, task_id)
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
                        f"review 结论 NEEDS_REWORK 已回流返工；运行 mf task rework {task_id} 开始"
                        "（记录 review id、整改项、allowed_paths 与 lease；不要用 mf task start）。"
                        if needs_rework
                        else f"编辑前先运行：mf task start {task_id}（取得 lease；无交付根绑定时加 --project-dir <交付库>）。"
                    ),
                    "提交后不可继续编辑；再次返工需评审/验收结论明确后重新开始。",
                    f"完成后更新 {bundle / 'dev-record.md'} 和 {bundle / 'handoff.md'}，再 mf task submit。",
                    "等待复审和 manager 验收。",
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
            f"manager 用 mf task watch {task_id} --timeout <秒> 有界监视（默认 notify-only）。"
        )
    lines.append("")
    lines.append(f"责任链：每任务后运行 mf task prompt {task_id}，明确 next_owner；实现者不得自验收。")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# 后台任务监视（R3-P4-T007 / SPEC-R3-PROCESS PROC-R13 / CHG-0016）
#
# - worker 在关键点写 heartbeat.json（start 后、长命令前后、异常、submit 前）；
# - manager 用 mf task watch 有界轮询任务状态/heartbeat/claude agents/session JSONL；
# - 默认 notify-only；--stop-on-stuck 才停止匹配的 background agent；
# - 不做真实 spawn、自动回调，也不解析 TUI/CPU/内存/ML。
# ---------------------------------------------------------------------------

HEARTBEAT_STATES = ("working", "waiting", "long_tool", "blocked", "error", "done")
HEARTBEAT_FILE = "heartbeat.json"
WATCH_REPORT_FILE = "watch-report.json"
STUCK_REPORT_FILE = "stuck-report.md"
WATCH_EXIT_DONE = 0
# SPEC-R3-PROCESS/CHG-0016：2=blocked/rework/waiting（需人工处理）；
# 3=超时仍工作；4=超时卡死；5=done/stopped 未提交；6=legacy。
WATCH_EXIT_ATTENTION = 2
WATCH_EXIT_WORKING = 3
WATCH_EXIT_STUCK = 4
WATCH_EXIT_DONE_WITHOUT_SUBMIT = 5
WATCH_EXIT_LEGACY = 6
_CLAUDE_DONE_STATES = {"done", "completed", "stopped", "finished", "exited"}
_WATCH_IMMEDIATE_CLASSIFICATIONS = {"done", "cancelled", "blocked", "done-without-submit"}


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
    _ensure_task_actor(task_id, data)
    status = str(data.get("status") or "")
    if status != "in_progress":
        raise TaskError(
            f"任务 {task_id} 当前状态 {status} 不是 in_progress，不能写 heartbeat；"
            "先运行 mf task start",
            3,
        )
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
            "缺少 session_id：请在 Claude 会话内运行（CLAUDE_CODE_SESSION_ID），"
            "或显式传 --session-id",
            3,
        )
    executor = str(data.get("executor_role") or data.get("owner_role") or "worker")
    payload = {
        "task": task_id,
        "session_id": session_value,
        "state": state_value,
        "step": str(step).strip() if step else None,
        "last_tool": str(last_tool).strip() if last_tool else None,
        "note": str(note).strip() if note else None,
        "owner": str(owner or lease.get("owner") or executor),
        "lease_expires_at": lease.get("expires_at"),
        "at": _now(),
    }
    _write_json_atomic(path.parent / HEARTBEAT_FILE, payload)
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


def _watch_classification(
    task: dict[str, Any],
    *,
    heartbeat: dict[str, Any] | None,
    heartbeat_age: float | None,
    session: dict[str, Any],
    agent: dict[str, Any] | None,
    stale_after: float,
) -> tuple[str, str]:
    status = str(task.get("status") or "")
    if status in {"submitted", "accepted"}:
        return "done", "任务已提交/验收"
    if status == "cancelled":
        return "cancelled", "任务已取消"
    if status == "blocked":
        return "blocked", "任务已 BLOCKED 提交，等待 manager 裁决"
    if status in {"draft", "ready", "rework", "rejected"}:
        return "waiting", f"任务尚未开始（{status}）"
    if status != "in_progress":
        return "waiting", f"任务状态 {status or '-'} 无法判定进展"
    agent_state = str((agent or {}).get("state") or (agent or {}).get("status") or "")
    if agent_state in _CLAUDE_DONE_STATES:
        return "done-without-submit", f"claude agent 已 {agent_state} 但任务未提交"
    if heartbeat is None or heartbeat_age is None:
        session_age = session.get("age_seconds")
        if session_age is not None and session_age <= stale_after:
            return "working", "无 heartbeat，但 session JSONL 仍在更新"
        if agent_state in {"blocked", "idle"}:
            return "waiting", f"无 heartbeat，agent 状态 {agent_state}"
        return "legacy", "无 heartbeat（legacy），且无法从 session/agent 判断进展"
    heartbeat_state = str(heartbeat.get("state") or "")
    if heartbeat_age > stale_after:
        return (
            "stuck",
            f"heartbeat 已 {int(heartbeat_age)}s 未更新（stale={int(stale_after)}s）",
        )
    if heartbeat_state in {"blocked", "error"}:
        return "blocked", f"heartbeat state={heartbeat_state}"
    if heartbeat_state == "waiting":
        return "waiting", "heartbeat state=waiting"
    if heartbeat_state == "done":
        return "done-without-submit", "heartbeat state=done 但任务未提交"
    if heartbeat_state == "long_tool":
        return "long_tool", "heartbeat state=long_tool"
    return "working", f"heartbeat 新鲜（{int(heartbeat_age)}s），state={heartbeat_state or 'working'}"


def _watch_exit_code(classification: str) -> int:
    return {
        "done": WATCH_EXIT_DONE,
        "cancelled": WATCH_EXIT_DONE,
        "blocked": WATCH_EXIT_ATTENTION,
        "waiting": WATCH_EXIT_ATTENTION,
        "working": WATCH_EXIT_WORKING,
        "long_tool": WATCH_EXIT_WORKING,
        "stuck": WATCH_EXIT_STUCK,
        "done-without-submit": WATCH_EXIT_DONE_WITHOUT_SUBMIT,
        "legacy": WATCH_EXIT_LEGACY,
    }.get(classification, WATCH_EXIT_LEGACY)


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
) -> dict[str, Any]:
    """有界轮询任务状态/heartbeat/claude agents/session JSONL。

    退出码：0=submitted/accepted；2=blocked/rework/waiting（需人工）；
    3=超时仍工作；4=超时卡死；5=agent 结束但任务未提交；6=legacy/无法判定。
    """
    contract = resolve_contract(project)
    _task_project_identity_guard(project, contract, action="watch")
    path, data = load_task(project, task_id)
    bundle = path.parent
    project_dir = _task_project_path(contract, data)
    timeout_value = max(0, int(timeout))
    stale_after = float(max(0, int(stale)))
    interval_value = max(0, int(interval))
    deadline = time.monotonic() + timeout_value
    history: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {}
    while True:
        data = _load(path)
        heartbeat = _read_json_file(bundle / HEARTBEAT_FILE)
        heartbeat_age = _age_seconds(heartbeat.get("at")) if heartbeat else None
        effective_session = (
            session_id
            or (heartbeat or {}).get("session_id")
            or data.get("implemented_session_id")
        )
        session = _session_snapshot(project_dir, effective_session)
        agents = agents_fetcher() if agents_fetcher is not None else _fetch_claude_agents()
        agent = _match_agent(agents, session_id=effective_session, project_dir=project_dir)
        classification, reason = _watch_classification(
            data,
            heartbeat=heartbeat,
            heartbeat_age=heartbeat_age,
            session=session,
            agent=agent,
            stale_after=stale_after,
        )
        lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
        checked_at = _now()
        snapshot = {
            "task": task_id,
            "checked_at": checked_at,
            "timeout_seconds": timeout_value,
            "stale_seconds": stale_after,
            "interval_seconds": interval_value,
            "stop_on_stuck": bool(stop_on_stuck),
            "task_status": data.get("status"),
            "next_owner": data.get("next_owner"),
            "lease": lease,
            "lease_valid": bool(lease) and not _lease_expired(data),
            "heartbeat": heartbeat,
            "heartbeat_age_seconds": heartbeat_age,
            "session": session,
            "agents_available": agents.get("available"),
            "agents_error": agents.get("error"),
            "agent": agent,
            "classification": classification,
            "reason": reason,
            "history": history[-10:],
        }
        history.append(
            {
                "at": checked_at,
                "classification": classification,
                "heartbeat_age_seconds": heartbeat_age,
                "agent_state": (agent or {}).get("state") or (agent or {}).get("status"),
                "session_age_seconds": session.get("age_seconds"),
            }
        )
        snapshot["history"] = history[-10:]
        heartbeat_session = (
            str((heartbeat or {}).get("session_id") or "").strip() or None
        )
        if classification == "stuck" and stop_on_stuck:
            snapshot["exit_code"] = WATCH_EXIT_STUCK
            # 证据先行：先落盘 stuck-report/watch-report，再执行停止。
            _write_watch_reports(bundle, snapshot, stuck=True)
            snapshot["stop"] = _stop_background_agent(agent, heartbeat_session)
            _write_watch_reports(bundle, snapshot, stuck=True)
            return snapshot
        if classification in _WATCH_IMMEDIATE_CLASSIFICATIONS:
            snapshot["exit_code"] = _watch_exit_code(classification)
            _write_watch_reports(
                bundle,
                snapshot,
                stuck=classification in {"blocked", "done-without-submit"},
            )
            return snapshot
        now = time.monotonic()
        if now >= deadline:
            break
        sleep_for = min(interval_value, max(0.0, deadline - now)) if interval_value else 0
        if sleep_for > 0:
            time.sleep(sleep_for)
    snapshot["timeout"] = True
    classification = str(snapshot.get("classification") or "")
    snapshot["exit_code"] = _watch_exit_code(classification)
    _write_watch_reports(
        bundle, snapshot, stuck=classification not in {"working", "long_tool"}
    )
    return snapshot
