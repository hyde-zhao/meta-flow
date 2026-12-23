"""路标、版本、R 版本发布列车 P1–P6 与阶段交接。

R2+ 使用固定 P1–P6（无 flow_profile）；R0/R1 历史 flow_profile 只读兼容。
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import templates, widp
from .state import (
    ledger_append,
    read_current,
    refresh_current,
    tail_lines,
    write_current,
)
from .workspace import resolve_contract

PHASES = ("P1", "P2", "P3", "P4", "P5", "P6")
LEGACY_PHASES = ("P1", "P2", "P3", "P4", "P5")
PHASE_NAMES = {
    "P1": "需求/计划",
    "P2": "设计",
    "P3": "实现+验证+首发",
    "P4": "增量（小需求/MFP）",
    "P5": "稳定（仅 bug）",
    "P6": "关闭",
}
# R0/R1 legacy profile 门禁（只读兼容）；R2+ 使用固定 P1–P6 全阶段门禁。
GATED_PHASES = {"P1", "P2", "P4", "P5"}
GATED_PHASES_P1_P6 = set(PHASES)
FLOW_PROFILES = ("large", "small", "bugfix", "patch", "program")
PHASE_MODES = ("required", "merged_into", "skipped")

# SPEC-R1-VERSION V3：profile → phase_plan 默认（可被 VERSION.yaml 覆盖）。
DEFAULT_PHASE_PLANS: dict[str, dict[str, dict[str, Any]]] = {
    "large": {
        "P1": {"mode": "required"},
        "P2": {"mode": "required"},
        "P3": {"mode": "required"},
        "P4": {"mode": "required"},
        "P5": {"mode": "required"},
    },
    "small": {
        "P1": {"mode": "required"},
        "P2": {"mode": "merged_into", "target": "P1"},
        "P3": {"mode": "required"},
        "P4": {"mode": "merged_into", "target": "P3"},
        "P5": {"mode": "required"},
    },
    "bugfix": {
        "P1": {"mode": "skipped"},
        "P2": {"mode": "skipped"},
        "P3": {"mode": "required"},
        "P4": {"mode": "required"},
        "P5": {"mode": "required"},
    },
    "patch": {
        "P1": {"mode": "skipped"},
        "P2": {"mode": "skipped"},
        "P3": {"mode": "skipped"},
        "P4": {"mode": "required"},
        "P5": {"mode": "required"},
    },
    "program": {
        "P1": {"mode": "required"},
        "P2": {"mode": "merged_into", "target": "P1"},
        "P3": {"mode": "merged_into", "target": "P1"},
        "P4": {"mode": "merged_into", "target": "P1"},
        "P5": {"mode": "required"},
    },
}
# SPEC-R1-VERSION V2：effort band（仅建议，不做机器分类）。
EFFORT_BANDS = {"S": 0.5, "M": 1.5, "L": 3.0, "XL": 6.0}
SIZING_SMALL = {"vu_count": 10, "effort_hours": 40, "cross_module": False}
SIZING_LARGE = {"vu_count": 30, "effort_hours": 120}


class RoadmapError(Exception):
    """路标/阶段操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RoadmapError(f"{path} 不是合法 YAML: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _save_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _roadmap_file(contract: Path) -> Path:
    return contract / "roadmap" / "ROADMAP.yaml"


def _load_roadmap(contract: Path) -> dict[str, Any]:
    data = _load_yaml(_roadmap_file(contract))
    data.setdefault("schema", 1)
    data.setdefault("roadmaps", [])
    return data


def _save_roadmap(contract: Path, data: dict[str, Any]) -> None:
    _save_yaml(_roadmap_file(contract), data)


def _find_roadmap(contract: Path, roadmap_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = _load_roadmap(contract)
    for item in data["roadmaps"]:
        if item.get("id") == roadmap_id:
            return data, item
    raise RoadmapError(f"路标不存在: {roadmap_id}")


def _roadmap_number(roadmap_id: str) -> int | None:
    match = re.fullmatch(r"R(\d+)", str(roadmap_id or ""))
    return int(match.group(1)) if match else None


def is_p1_p6(contract: Path, roadmap_id: str) -> bool:
    """判断路标是否使用 R2+ 固定 P1–P6 生命周期。

    优先级：ROADMAP lifecycle 显式值 > VERSION.yaml schema/lifecycle > R 编号（R2+）。
    历史 R0/R1 无 lifecycle 时继续走 legacy flow_profile 只读路径。
    """
    data = _load_roadmap(contract)
    item = next((x for x in data["roadmaps"] if x.get("id") == roadmap_id), None)
    lifecycle = str((item or {}).get("lifecycle") or "")
    if lifecycle == "p1-p6":
        return True
    if lifecycle in {"p1-p5", "legacy"}:
        return False
    meta = _load_yaml(_version_meta_path(contract, roadmap_id))
    try:
        schema = int(meta.get("schema") or 0)
    except (TypeError, ValueError):
        schema = 0
    if schema >= 2 or str(meta.get("lifecycle") or "") == "p1-p6":
        return True
    number = _roadmap_number(roadmap_id)
    return number is not None and number >= 2


def _gated_phases(meta: dict[str, Any]) -> set[str]:
    return GATED_PHASES_P1_P6 if meta.get("lifecycle") == "p1-p6" else GATED_PHASES


def _next_roadmap(contract: Path, roadmap_id: str) -> str | None:
    data = _load_roadmap(contract)
    ids = [str(item.get("id")) for item in data["roadmaps"]]
    try:
        index = ids.index(roadmap_id)
    except ValueError:
        return None
    for candidate in ids[index + 1 :]:
        item = next(x for x in data["roadmaps"] if x.get("id") == candidate)
        if item.get("status") in {"planned", "active"}:
            return candidate
    return None


def show(project: str | Path) -> dict[str, Any]:
    contract = resolve_contract(project)
    data = _load_roadmap(contract)
    state = read_current(contract)
    return {
        "current": {
            "roadmap": state.get("roadmap"),
            "phase": state.get("phase"),
            "maintenance_branch": state.get("maintenance_branch"),
        },
        **data,
    }


BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _maintenance_default_name(roadmap_id: str) -> str:
    number = _roadmap_number(roadmap_id)
    return f"r{number}-maint" if number is not None else "maint"


def _branch_state_view(contract: Path, state: dict[str, Any], roadmap_id: str) -> dict[str, Any]:
    return {
        "roadmap": roadmap_id,
        "phase": state.get("phase"),
        "phase_status": state.get("phase_status"),
        "maintenance_branch": state.get("maintenance_branch"),
        "default_branch": _maintenance_default_name(roadmap_id),
        "cleared": False,
    }


def set_maintenance_branch(
    project: str | Path,
    *,
    name: str | None = None,
    clear: bool = False,
    approved_by: str | None = None,
) -> dict[str, Any]:
    """记录/清除 P5 维护分支（SPEC-R2-VERSION §7.2/§10）。

    - 默认 main；仅在 P5 用户显式要求时记录维护分支（D1 user）；
    - 工具只记录，不自动创建/切换分支；
    - `name=None` 且无 `--approved-by` 时为只读查看。
    """
    contract = resolve_contract(project)
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    view = _branch_state_view(contract, state, roadmap_id)
    if clear:
        existing = state.get("maintenance_branch")
        if not existing:
            return {**view, "message": "未记录维护分支（默认 main）"}
        state.pop("maintenance_branch", None)
        write_current(contract, state)
        refresh_current(contract)
        ledger_append(
            contract,
            {
                "event": "roadmap.branch.clear",
                "roadmap": roadmap_id,
                "branch": existing,
            },
        )
        return {
            **view,
            "maintenance_branch": None,
            "cleared": True,
            "previous": existing,
        }
    if name is None and approved_by is None:
        return view

    phase = str(state.get("phase") or "")
    phase_status = str(state.get("phase_status") or "")
    if phase != "P5" or phase_status not in {"active", "exited"}:
        raise RoadmapError(
            f"维护分支只能在 P5 active/exited 记录（当前 {phase}/{phase_status or 'unknown'}）"
        )
    if not approved_by or not str(approved_by).strip():
        raise RoadmapError("记录维护分支需用户显式批准（--approved-by <user>，P5 D1）")
    branch_name = str(name or "").strip() or _maintenance_default_name(roadmap_id)
    if branch_name == "main":
        raise RoadmapError("默认主干 main 不需要记录维护分支；如确需隔离请用 r{n}-maint")
    if not BRANCH_NAME_RE.fullmatch(branch_name) or branch_name.endswith("/") or ".." in branch_name:
        raise RoadmapError(f"维护分支名非法: {branch_name}")
    state["maintenance_branch"] = branch_name
    write_current(contract, state)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "roadmap.branch",
            "roadmap": roadmap_id,
            "branch": branch_name,
            "approved_by": approved_by,
        },
    )
    return {
        **view,
        "maintenance_branch": branch_name,
        "approved_by": approved_by,
        "message": f"维护分支已记录: {branch_name}（工具不自动创建/切换分支）",
    }


def plan(
    project: str | Path,
    roadmap_id: str,
    *,
    title: str,
    version_target: str,
    goal: str,
    entry_criteria: list[str] | None = None,
    exit_criteria: list[str] | None = None,
    non_goals: list[str] | None = None,
    activate: bool = False,
) -> dict[str, Any]:
    contract = resolve_contract(project)
    if not roadmap_id.startswith("R") or not roadmap_id[1:].isdigit():
        raise RoadmapError("路标 ID 必须形如 R1/R2")
    data = _load_roadmap(contract)
    item = next((x for x in data["roadmaps"] if x.get("id") == roadmap_id), None)
    created = item is None
    if item is None:
        item = {"id": roadmap_id, "status": "planned"}
        data["roadmaps"].append(item)
    major = version_target.split(".", 1)[0]
    existing_status = str(item.get("status") or "")
    if existing_status not in {"active", "closed"}:
        existing_status = "planned"
    item.update(
        {
            "title": title,
            "status": existing_status,
            "version_range": f"{major}.x",
            "version_target": version_target,
            "goal": goal,
            "entry_criteria": entry_criteria or item.get("entry_criteria") or [],
            "exit_criteria": exit_criteria or item.get("exit_criteria") or [],
            "non_goals": non_goals or item.get("non_goals") or [],
        }
    )
    number = _roadmap_number(roadmap_id)
    structured = number is not None and number >= 2
    if structured:
        item["lifecycle"] = "p1-p6"
        try:
            data["schema"] = max(int(data.get("schema") or 1), 2)
        except (TypeError, ValueError):
            data["schema"] = 2
    _save_roadmap(contract, data)

    roadmap_dir = contract / "roadmap" / roadmap_id
    plan_path = roadmap_dir / "PLAN.md"
    if not plan_path.is_file():
        text = templates.ARTIFACT_TEMPLATES["ROADMAP-PLAN.md"].replace("R{n}", roadmap_id)
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(text, encoding="utf-8")
    for phase in PHASES:
        (roadmap_dir / "phases" / phase).mkdir(parents=True, exist_ok=True)
    if structured:
        meta_path = _version_meta_path(contract, roadmap_id)
        if not meta_path.is_file():
            _save_yaml(
                meta_path,
                {"schema": 2, "roadmap": roadmap_id, "version_target": version_target},
            )

    if activate:
        state = read_current(contract)
        state.update(
            {
                "roadmap": roadmap_id,
                "phase": "P1",
                "phase_status": "active",
                # MFP-0067 A7：新路标 P1 默认非空，不能继承上一路标的 phase_empty。
                "phase_empty": False,
            }
        )
        state.pop("last_phase_gate", None)
        if structured:
            # phase_history 是当前路标的派生视图；跨路标审计保留在 ledger。
            state["phase_history"] = [
                {
                    "roadmap": roadmap_id,
                    "phase": "P1",
                    "status": "active",
                    "empty": False,
                    "at": _now(),
                }
            ]
        write_current(contract, state)
        item["status"] = "active"
        _save_roadmap(contract, data)
        refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "roadmap.plan",
            "roadmap": roadmap_id,
            "version": version_target,
            "activated": activate,
        },
    )
    return {
        "roadmap": roadmap_id,
        "title": title,
        "version_target": version_target,
        "created": created,
        "plan": str(plan_path),
        "activated": activate,
    }


def _version_tasks(contract: Path, roadmap_id: str) -> list[dict[str, Any]]:
    items = []
    for path in sorted((contract / "roadmap" / roadmap_id).glob("phases/*/tasks/T*/TASK.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(data, dict):
            items.append(data)
    return items


def _open_blocking_bugs(contract: Path) -> list[dict[str, Any]]:
    items = []
    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("status")) in {"open", "triaged", "in_progress", "reopened", "verifying"} and str(
            data.get("severity")
        ) in {"blocker", "critical"}:
            items.append(data)
    return items


def _version_meta_path(contract: Path, roadmap_id: str) -> Path:
    return contract / "roadmap" / roadmap_id / "VERSION.yaml"


def _sizing_path(contract: Path, roadmap_id: str) -> Path:
    return contract / "roadmap" / roadmap_id / "SIZING.yaml"


def version_meta(contract: Path, roadmap_id: str) -> dict[str, Any]:
    return _load_yaml(_version_meta_path(contract, roadmap_id))


def phase_plan(contract: Path, roadmap_id: str) -> dict[str, Any]:
    """返回阶段计划。

    R2+（lifecycle=p1-p6）：固定 P1–P6 全部 required，不使用 flow_profile/phase_plan；
    空阶段由 `mf phase enter/exit --empty` 表达。R0/R1：历史 flow_profile 只读兼容。
    """
    meta = version_meta(contract, roadmap_id)
    if is_p1_p6(contract, roadmap_id):
        return {
            "roadmap": roadmap_id,
            "lifecycle": "p1-p6",
            "flow_profile": None,
            "phase_plan": {phase: {"mode": "required"} for phase in PHASES},
            "decision": meta.get("decision") or {},
            "source": "fixed-p1-p6",
        }
    profile = str(meta.get("flow_profile") or "large")
    if profile not in FLOW_PROFILES:
        profile = "large"
    plan = DEFAULT_PHASE_PLANS[profile]
    explicit = meta.get("phase_plan")
    if isinstance(explicit, dict):
        plan = {**plan, **{str(k): v for k, v in explicit.items() if isinstance(v, dict)}}
    normalized: dict[str, dict[str, Any]] = {}
    for phase in LEGACY_PHASES:
        entry = plan.get(phase) if isinstance(plan.get(phase), dict) else {"mode": "required"}
        mode = str(entry.get("mode") or "required")
        if mode not in PHASE_MODES:
            mode = "required"
        item = {"mode": mode}
        if mode == "merged_into":
            item["target"] = str(entry.get("target") or "P1")
        if entry.get("note"):
            item["note"] = entry["note"]
        normalized[phase] = item
    return {
        "roadmap": roadmap_id,
        "lifecycle": "legacy",
        "flow_profile": profile,
        "phase_plan": normalized,
        "decision": meta.get("decision") or {},
        "source": "VERSION.yaml" if meta else "default(large)",
    }


def _next_required_phase(meta: dict[str, Any], current: str) -> str | None:
    """返回下一阶段。

    R2+：固定 P1 → P2 → P3 → P4 → P5 → P6（P6 后无下一阶段）。
    R0/R1：按历史 phase_plan 跳过 merged_into/skipped（只读兼容）。
    """
    if meta.get("lifecycle") == "p1-p6":
        start = PHASES.index(current) + 1 if current in PHASES else 0
        return PHASES[start] if start < len(PHASES) else None
    plan = meta.get("phase_plan") or {}
    start = LEGACY_PHASES.index(current) + 1 if current in LEGACY_PHASES else 0
    for phase in LEGACY_PHASES[start:]:
        if str((plan.get(phase) or {}).get("mode") or "required") == "required":
            return phase
    return None


def sizing(project: str | Path, roadmap_id: str) -> dict[str, Any]:
    """汇总 VU/effort/风险并给出 large/small/split 建议；不自动分类。"""
    contract = resolve_contract(project)
    tasks = [
        task
        for task in _version_tasks(contract, roadmap_id)
        if str(task.get("status") or "") != "cancelled"
    ]
    vu_count = 0
    effort_hours = 0.0
    confidence_levels: list[str] = []
    cross_module = False
    high_risk = False
    for task in tasks:
        estimate = task.get("estimate") if isinstance(task.get("estimate"), dict) else {}
        try:
            vu_count += int(estimate.get("vu") or 1)
        except (TypeError, ValueError):
            vu_count += 1
        try:
            effort_hours += float(
                estimate.get("effort_hours")
                or EFFORT_BANDS.get(str(task.get("effort") or "M"), 1.5)
            )
        except (TypeError, ValueError):
            effort_hours += EFFORT_BANDS.get(str(task.get("effort") or "M"), 1.5)
        confidence = str(estimate.get("confidence") or "low")
        if confidence in {"low", "medium", "high"}:
            confidence_levels.append(confidence)
        if str((task.get("risk") or {}).get("level") or "") in {"high", "critical"}:
            high_risk = True
        if task.get("module") and "/" in str(task.get("module")):
            cross_module = True
    confidence = (
        min(confidence_levels, key=["low", "medium", "high"].index)
        if confidence_levels
        else "low"
    )
    if (
        vu_count > SIZING_LARGE["vu_count"]
        or effort_hours > SIZING_LARGE["effort_hours"]
        or cross_module
        or high_risk
    ):
        suggestion = "large"
    elif (
        vu_count <= SIZING_SMALL["vu_count"]
        and effort_hours <= SIZING_SMALL["effort_hours"]
        and not cross_module
    ):
        suggestion = "small"
    else:
        suggestion = "split"
    meta = phase_plan(contract, roadmap_id)
    data = {
        "roadmap": roadmap_id,
        "task_count": len(tasks),
        "estimate": {
            "vu_count": vu_count,
            "effort_hours": round(effort_hours, 1),
            "confidence": confidence,
            "cross_module": cross_module,
            "high_risk": high_risk,
        },
        "suggestion": suggestion,
        "lifecycle": meta.get("lifecycle"),
        "flow_profile": meta["flow_profile"],
        "phase_plan": meta["phase_plan"],
        "decision": meta.get("decision") or {},
        "note": (
            "阈值仅建议；R2+ 使用固定 P1–P6（flow_profile 已取消，空阶段用 --empty）"
            if meta.get("lifecycle") == "p1-p6"
            else "阈值仅建议；历史版本流程由用户在版本门显式决定（mf roadmap classify）"
        ),
    }
    return data


def classify(
    project: str | Path,
    roadmap_id: str,
    *,
    flow: str,
    decided_by: str,
    reason: str,
    tty: bool | None = None,
    stream: Any | None = None,
    out: Any | None = None,
) -> dict[str, Any]:
    """用户显式决定版本流程 profile（TTY/结构化确认）；不自动分类。

    R2+ 已取消 flow_profile（CHG-0012），固定 P1–P6；仅 R0/R1 历史路径保留。
    """
    contract = resolve_contract(project)
    if is_p1_p6(contract, roadmap_id):
        raise RoadmapError(
            "flow_profile 已取消（CHG-0012）：R2+ 使用固定 P1–P6；"
            "空阶段用 mf phase enter/exit --empty，不再运行 roadmap classify"
        )
    if flow not in FLOW_PROFILES:
        raise RoadmapError(f"flow 只能是 {'|'.join(FLOW_PROFILES)}")
    if decided_by != "user":
        raise RoadmapError("版本流程必须由用户显式决定：--decided-by user（不得 manager/AI 自决）")
    if not str(reason or "").strip():
        raise RoadmapError("classify 必须提供 --reason")
    from . import roles

    if tty is None:
        tty = roles.is_tty(stream, out)
    if not tty:
        raise RoadmapError(
            "版本流程决策只能在用户终端执行（非 TTY 拒绝）；"
            "请在用户终端运行 mf roadmap classify ... --decided-by user",
            3,
        )
    data, item = _find_roadmap(contract, roadmap_id)
    meta = version_meta(contract, roadmap_id)
    plan = DEFAULT_PHASE_PLANS[flow]
    now = _now()
    decision = {
        "flow": flow,
        "flow_profile": flow,
        "decided_by": "user",
        "decided_at": now,
        "rationale": str(reason).strip(),
    }
    meta.update(
        {
            "schema": meta.get("schema") or 1,
            "version": meta.get("version") or roadmap_id,
            "flow_profile": flow,
            "phase_plan": plan,
            "decision": decision,
        }
    )
    meta.setdefault("version_target", item.get("version_target"))
    _save_yaml(_version_meta_path(contract, roadmap_id), meta)
    sizing_data = _load_yaml(_sizing_path(contract, roadmap_id))
    sizing_data.update(
        {
            "schema": sizing_data.get("schema") or 1,
            "version": sizing_data.get("version") or roadmap_id,
            "flow_profile": flow,
            "phase_plan_ref": str(_version_meta_path(contract, roadmap_id).relative_to(contract)),
            "decision": {
                "decided_by": "user",
                "decided_at": now,
                "note": str(reason).strip(),
            },
        }
    )
    _save_yaml(_sizing_path(contract, roadmap_id), sizing_data)
    ledger_append(
        contract,
        {
            "event": "roadmap.classify",
            "roadmap": roadmap_id,
            "flow": flow,
            "flow_profile": flow,
            "decided_by": "user",
            "reason": str(reason).strip(),
        },
    )
    return {
        "roadmap": roadmap_id,
        "flow_profile": flow,
        "phase_plan": plan,
        "decision": decision,
        "version": str(_version_meta_path(contract, roadmap_id)),
        "sizing": str(_sizing_path(contract, roadmap_id)),
    }


def _version_target(contract: Path, roadmap_id: str) -> str | None:
    data = _load_roadmap(contract)
    item = next((x for x in data["roadmaps"] if x.get("id") == roadmap_id), None)
    target = (item or {}).get("version_target")
    return str(target) if target else None


def _phase_history_index(
    state: dict[str, Any], roadmap_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """按阶段取最近历史；带 roadmap 的新事件按路标隔离，旧事件视为兼容。

    激活新路标会重置 phase_history（审计仍以 ledger 为准），因此这里只在
    同路标内取最近事件，避免 R3 显示 R2 的阶段历史。
    """
    index: dict[str, dict[str, Any]] = {}
    history = state.get("phase_history")
    if isinstance(history, list):
        for entry in history:
            if not isinstance(entry, dict) or not entry.get("phase"):
                continue
            entry_roadmap = entry.get("roadmap")
            if roadmap_id and entry_roadmap and str(entry_roadmap) != str(roadmap_id):
                continue
            index[str(entry["phase"])] = entry
    return index


PHASE_EVENT_NAMES = {"phase.enter", "phase.exit", "phase.review", "phase.spm_freeze"}


def _phase_events(
    contract: Path, roadmap_id: str, limit: int = 12
) -> list[dict[str, Any]]:
    """从 ledger 取当前路标最近阶段事件（只读派生视图，不改 state）。"""
    events: list[dict[str, Any]] = []
    for line in tail_lines(contract / "state" / "ledger.ndjson", 400):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") not in PHASE_EVENT_NAMES:
            continue
        if str(event.get("roadmap") or "") != str(roadmap_id):
            continue
        events.append(
            {
                key: event[key]
                for key in (
                    "ts",
                    "event",
                    "phase",
                    "from",
                    "next",
                    "empty",
                    "previous_empty",
                    "transition",
                    "reason",
                )
                if key in event
            }
        )
    return events[-limit:]


def phase_view(project: str | Path) -> dict[str, Any]:
    """显示阶段视图（mf phase show）。

    R2+：固定 P1–P6、当前状态、empty/exited 与 version_target，不显示 flow_profile；
    R0/R1：历史 required/merged_into/skipped 只读展示。
    """
    contract = resolve_contract(project)
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    current = str(state.get("phase") or "P1")
    meta = phase_plan(contract, roadmap_id)
    version_target = _version_target(contract, roadmap_id)
    if meta.get("lifecycle") == "p1-p6":
        history = _phase_history_index(state, roadmap_id)
        rows = []
        current_index = PHASES.index(current) if current in PHASES else -1
        for index, phase in enumerate(PHASES):
            event = history.get(phase) or {}
            if phase == current:
                status = str(state.get("phase_status") or "active")
                empty = bool(state.get("phase_empty"))
            elif event.get("status") in {"active", "exited"}:
                status = str(event.get("status"))
                empty = bool(event.get("empty"))
            elif current_index >= 0 and index < current_index:
                status = "passed"
                empty = False
            else:
                status = "pending"
                empty = False
            rows.append(
                {
                    "phase": phase,
                    "name": PHASE_NAMES[phase],
                    "mode": "required",
                    "target": None,
                    "status": status,
                    "empty": empty,
                    "required": True,
                }
            )
        warnings: list[str] = []
        if bool(state.get("phase_empty")):
            plan_path = _phase_plan_path(contract, roadmap_id, current)
            if plan_path.is_file():
                warnings.append(
                    f"当前阶段 {current} 为空阶段但存在 PLAN.md：确认增量后运行 "
                    f"mf phase enter {current} --reason <原因> 转非空；否则移除该计划"
                )
            tasks = _phase_tasks(contract, roadmap_id, current)
            if tasks:
                warnings.append(
                    f"当前阶段 {current} 为空阶段但存在 {len(tasks)} 个任务；"
                    "空阶段不得建任务：先转非空或清理任务卡"
                )
        return {
            "roadmap": roadmap_id,
            "lifecycle": "p1-p6",
            "version_target": version_target,
            "current": current,
            "current_status": state.get("phase_status"),
            "current_empty": bool(state.get("phase_empty")),
            "maintenance_branch": state.get("maintenance_branch"),
            "flow_profile": None,
            "source": meta["source"],
            "phases": rows,
            "warnings": warnings,
            "events": _phase_events(contract, roadmap_id),
        }
    rows = []
    current_index = LEGACY_PHASES.index(current) if current in LEGACY_PHASES else -1
    for index, phase in enumerate(LEGACY_PHASES):
        entry = meta["phase_plan"][phase]
        if phase == current:
            status = str(state.get("phase_status") or "active")
        elif entry["mode"] == "merged_into":
            status = f"merged_into {entry.get('target')}"
        elif entry["mode"] == "skipped":
            status = "skipped"
        elif current_index >= 0 and index < current_index:
            status = "passed"
        else:
            status = "pending"
        rows.append(
            {
                "phase": phase,
                "name": PHASE_NAMES[phase],
                "mode": entry["mode"],
                "target": entry.get("target"),
                "status": status,
                "empty": False,
                "required": entry["mode"] == "required",
            }
        )
    return {
        "roadmap": roadmap_id,
        "lifecycle": "legacy",
        "version_target": version_target,
        "current": current,
        "current_status": state.get("phase_status"),
        "current_empty": False,
        "maintenance_branch": state.get("maintenance_branch"),
        "flow_profile": meta["flow_profile"],
        "source": meta["source"],
        "phases": rows,
        "warnings": [],
        "events": [],
    }


VERSION_PARTS_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
PRERELEASE_RE = re.compile(r"^\d+\.\d+\.\d+-")
USER_APPROVER_ROLE_WORDS = {
    "manager",
    "designer",
    "worker",
    "maintainer",
    "ai",
    "system",
    "cli",
    "claude",
    "codex",
    "bot",
    "assistant",
}
P6_REQUIRED_STATUSES = {"accepted", "cancelled"}
P6_REQ_STATUSES = {"verified", "released", "deferred", "rejected"}
P6_USER_APPROVED_BUG_STATUSES = {"deferred", "wontfix"}


def _version_tuple(version: str | None) -> tuple[int, int, int] | None:
    match = VERSION_PARTS_RE.fullmatch(str(version or ""))
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _user_approver(approved_by: str | None, action: str) -> str:
    """P6/关闭用户门禁：--force 只能绕过技术检查，不能绕过用户批准。"""
    value = str(approved_by or "").strip()
    if not value:
        raise RoadmapError(
            f"{action} 需要用户门禁：--approved-by <用户>（--force 不能绕过用户门禁）"
        )
    if value.lower() in USER_APPROVER_ROLE_WORDS:
        raise RoadmapError(
            f"{action} 的用户批准人不能是角色/系统身份: {value}；"
            "请由用户显式批准（--approved-by <user>）"
        )
    return value


def _recorded_user_approver(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or text.lower() in USER_APPROVER_ROLE_WORDS:
        return None
    return text


def _p6_task_errors(contract: Path, roadmap_id: str) -> tuple[list[dict[str, Any]], list[str]]:
    tasks = _version_tasks(contract, roadmap_id)
    unfinished = [
        task
        for task in tasks
        if str(task.get("status") or "") not in P6_REQUIRED_STATUSES
    ]
    if not unfinished:
        return tasks, []
    sample = ", ".join(
        f"{task.get('id') or '?'}({task.get('status') or 'missing'})"
        for task in unfinished[:8]
    )
    return tasks, [f"{len(unfinished)} 个任务未验收/cancelled: {sample}"]


def _p6_requirement_errors(
    contract: Path, roadmap_id: str
) -> tuple[list[dict[str, Any]], list[str]]:
    scoped = [
        item
        for item in _all_requirements(contract)
        if str(item.get("roadmap") or "") == roadmap_id
    ]
    errors: list[str] = []
    bad = [
        item for item in scoped if str(item.get("status") or "") not in P6_REQ_STATUSES
    ]
    if bad:
        sample = ", ".join(
            f"{item.get('id') or '?'}({item.get('status') or 'missing'})" for item in bad[:8]
        )
        errors.append(f"{len(bad)} 个需求未 verified/released/deferred/rejected: {sample}")
    deferred = [item for item in scoped if str(item.get("status") or "") == "deferred"]
    for item in deferred:
        assessment = item.get("assessment") if isinstance(item.get("assessment"), dict) else {}
        reason = (
            assessment.get("reason")
            or item.get("defer_reason")
            or item.get("deferred_reason")
            or item.get("reason")
        )
        target = (
            assessment.get("target")
            or assessment.get("deferred_to")
            or item.get("deferred_to")
            or item.get("target")
            or item.get("next_roadmap")
        )
        missing = []
        if not str(reason or "").strip():
            missing.append("理由")
        if not str(target or "").strip():
            missing.append("目标")
        if missing:
            errors.append(
                f"延期需求 {item.get('id') or '?'} 缺少{'/'.join(missing)}（延期须有理由与目标）"
            )
    return scoped, errors


def _p6_bug_errors(contract: Path, roadmap_id: str) -> tuple[list[dict[str, Any]], list[str]]:
    from .bug import CLOSED_STATUSES, OPEN_STATUSES

    scoped: list[dict[str, Any]] = []
    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        data = _load_yaml(path)
        if not data:
            continue
        if str(data.get("roadmap") or "") not in {"", roadmap_id}:
            continue
        scoped.append(data)
    errors: list[str] = []
    open_bugs = [item for item in scoped if str(item.get("status") or "") in OPEN_STATUSES]
    if open_bugs:
        sample = ", ".join(
            f"{item.get('id') or '?'}({item.get('severity') or '-'}/"
            f"{item.get('status') or '-'})"
            for item in open_bugs[:8]
        )
        errors.append(f"{len(open_bugs)} 个 BUG 未关闭: {sample}")
    for item in scoped:
        status = str(item.get("status") or "")
        if status not in P6_USER_APPROVED_BUG_STATUSES:
            continue
        confirmation = item.get("confirmation") if isinstance(item.get("confirmation"), dict) else {}
        deferral = item.get("deferral") if isinstance(item.get("deferral"), dict) else {}
        approver = _recorded_user_approver(
            confirmation.get("confirmed_by")
            or deferral.get("approved_by")
            or item.get("approved_by")
        )
        if approver is None:
            errors.append(
                f"{item.get('id') or '?'} 状态 {status} 缺少用户批准记录"
                "（confirmation.confirmed_by/deferral.approved_by）"
            )
    for item in scoped:
        status = str(item.get("status") or "")
        if status and status not in OPEN_STATUSES and status not in CLOSED_STATUSES:
            errors.append(f"{item.get('id') or '?'} 状态非法: {status}")
    return scoped, errors


def _release_evidence_check(
    contract: Path, roadmap_id: str, version_target: str | None
) -> dict[str, Any]:
    """P6 发布证据：至少一个正式 manifest、首发 x.y.0、branch/commit/task 链接。"""
    from .verify import _release_task_error, release_manifests

    manifests = release_manifests(contract, roadmap_id)
    errors: list[str] = []
    warnings: list[str] = []
    formal = [
        item
        for item in manifests
        if str(item.get("kind") or "") != "prerelease"
        and PRERELEASE_RE.fullmatch(str(item.get("version") or "")) is None
    ]
    if manifests and not formal:
        errors.append(
            "本 R 只有预发布清单，缺少正式首发 x.y.0；P3 非空必须完成 x.y.0 发布"
        )
    target = _version_tuple(version_target)
    if formal:
        first = formal[0]
        first_parts = _version_tuple(str(first.get("version") or ""))
        if target is not None:
            expected = (target[0], target[1], 0)
            if first_parts != expected:
                errors.append(
                    f"首个正式发布必须是 {expected[0]}.{expected[1]}.0，"
                    f"实际是 {first.get('version') or '?'}"
                )
        elif first_parts is not None and first_parts[2] != 0:
            errors.append(
                f"首个正式发布必须是 x.y.0，实际是 {first.get('version') or '?'}"
            )
        for item in formal:
            version = str(item.get("version") or "?")
            if str(item.get("roadmap") or "") != roadmap_id:
                errors.append(f"发布 {version} 清单 roadmap={item.get('roadmap') or '缺失'}")
            if not str(item.get("branch") or "").strip():
                errors.append(f"发布 {version} 清单缺少 branch")
            if not str(item.get("commit") or "").strip():
                errors.append(f"发布 {version} 清单缺少 commit")
            release_task = str(item.get("release_task") or "").strip()
            if not release_task:
                errors.append(f"发布 {version} 缺少 release task 链接")
            else:
                task_error = _release_task_error(contract, roadmap_id, release_task, version)
                if task_error:
                    errors.append(task_error)
            if not str(item.get("frozen_at") or "").strip():
                errors.append(f"发布 {version} 清单缺少 frozen_at")
            status = str(item.get("status") or "")
            if status not in {"frozen", "published"} and not item.get("published"):
                errors.append(f"发布 {version} 清单状态不是 frozen/published: {status or '缺失'}")
    else:
        warnings.append("本 R 没有正式发布清单（P2/P3 为空时允许）")
    return {
        "total": len(manifests),
        "formal": len(formal),
        "versions": [str(item.get("version") or "?") for item in formal],
        "errors": errors,
        "warnings": warnings,
    }


def _merge_evidence_check(
    contract: Path,
    roadmap_id: str,
    state: dict[str, Any],
    *,
    force: bool = False,
    approved_by: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """P6 合并证据：记录维护分支时必须有完整 merge 记录；force 只记录例外。"""
    maintenance_branch = str(state.get("maintenance_branch") or "").strip() or None
    close_path = contract / "roadmap" / roadmap_id / "CLOSE.yaml"
    existing = _load_yaml(close_path)
    merge = existing.get("merge") if isinstance(existing.get("merge"), dict) else {}
    result: dict[str, Any] = {
        "required": bool(maintenance_branch),
        "maintenance_branch": maintenance_branch,
        "path": str(close_path.relative_to(contract)),
        "errors": [],
        "overridden": False,
        "record": merge or {"required": False},
    }
    if not maintenance_branch:
        return result
    errors: list[str] = []
    if not merge:
        errors.append(
            f"已记录维护分支 {maintenance_branch}，但缺少 {result['path']} 的 merge 证据"
        )
    else:
        if merge.get("required") is False:
            errors.append("有维护分支时 merge.required 不能为 false")
        from_branch = str(merge.get("from") or "").strip()
        to_branch = str(merge.get("to") or "").strip()
        if from_branch != maintenance_branch:
            errors.append(
                f"merge.from={from_branch or '缺失'}，期望 {maintenance_branch}"
            )
        if to_branch != "main":
            errors.append(f"merge.to={to_branch or '缺失'}，期望 main")
        if not str(merge.get("merge_commit") or "").strip():
            errors.append("merge 证据缺少 merge_commit")
        if not str(merge.get("resolved_by") or "").strip():
            errors.append("merge 证据缺少 resolved_by")
        if str(merge.get("reviewed_by") or "").strip().lower() != "manager":
            errors.append("merge 证据 reviewed_by 必须是 manager")
        if not str(merge.get("at") or "").strip():
            errors.append("merge 证据缺少 at")
        conflicts = merge.get("conflicts")
        if conflicts not in (None, []):
            if not isinstance(conflicts, list):
                errors.append("merge.conflicts 必须是列表")
            else:
                for index, conflict in enumerate(conflicts, start=1):
                    if not isinstance(conflict, dict):
                        errors.append(f"merge.conflicts[{index}] 必须是映射")
                        continue
                    files = conflict.get("files")
                    if isinstance(files, str):
                        files_ok = bool(files.strip())
                    else:
                        files_ok = isinstance(files, list) and bool(files)
                    if not files_ok:
                        errors.append(f"merge.conflicts[{index}] 缺少 files")
                    if not str(conflict.get("resolution") or "").strip():
                        errors.append(f"merge.conflicts[{index}] 缺少 resolution")
    if errors and force:
        result["overridden"] = True
        result["override_errors"] = errors
        result["override"] = {
            "reason": note or "force 技术例外",
            "approved_by": approved_by,
            "at": _now(),
        }
        return result
    result["errors"] = errors
    return result


P6_PASSED_TERMINAL_PHASES = {"P1", "P2", "P3"}


def _p6_prior_phase_errors(
    state: dict[str, Any], roadmap_id: str
) -> list[str]:
    """P6 关闭前的 P1–P5 终态检查（MFP-0083）。

    R2 过渡版本可能因 phase_history 只保留最近事件而看不到 P1–P3；
    `mf phase show` 会把当前阶段之前的缺失历史推导为 `passed`。
    关闭清单接受 P1–P3 的 `exited`/`passed`（含推导 passed），
    P4–P5 仍必须记录 `exited`/`empty`；任何 `active` 记录仍拒绝。
    """
    errors: list[str] = []
    history = _phase_history_index(state, roadmap_id)
    current = str(state.get("phase") or "")
    current_index = PHASES.index(current) if current in PHASES else -1
    for earlier in ("P1", "P2", "P3", "P4", "P5"):
        entry = history.get(earlier)
        index = PHASES.index(earlier)
        passed = current_index >= 0 and index < current_index
        if entry is None:
            if earlier in P6_PASSED_TERMINAL_PHASES and passed:
                continue
            errors.append(f"{earlier} 未记录 exited/empty 退出")
            continue
        recorded = str(entry.get("status") or "")
        if recorded == "exited":
            continue
        if recorded == "active":
            errors.append(f"{earlier} 仍为 active，未退出")
            continue
        if earlier in P6_PASSED_TERMINAL_PHASES and passed:
            continue
        if passed:
            errors.append(
                f"{earlier} 仅为 passed，关闭清单要求 P4–P5 记录 exited/empty 退出"
            )
        else:
            errors.append(f"{earlier} 未记录 exited/empty 退出")
    return errors


def _p6_stage_errors(state: dict[str, Any], roadmap_id: str) -> list[str]:
    """关闭前阶段证据：P6 exited + P1–P5 已退出 + P6 用户门。"""
    errors: list[str] = []
    if str(state.get("roadmap") or "") != roadmap_id:
        errors.append(
            f"当前路标 {state.get('roadmap') or '?'} 不是 {roadmap_id}；不能关闭其他路标"
        )
    phase = str(state.get("phase") or "")
    phase_status = str(state.get("phase_status") or "")
    if phase != "P6" or phase_status not in {"exited", "done"}:
        errors.append(
            f"当前阶段 {phase or '?'}/{phase_status or '?'} 未完成 P6 退出；"
            f"先运行 mf phase exit P6 --approved-by <user>"
        )
    gate = state.get("last_phase_gate") if isinstance(state.get("last_phase_gate"), dict) else {}
    if gate.get("phase") != "P6" or str(gate.get("roadmap") or "") != roadmap_id:
        errors.append("缺少 P6 阶段退出记录")
    elif _recorded_user_approver(gate.get("approved_by")) is None:
        errors.append("P6 退出缺少用户批准记录（--approved-by <user>）")
    errors.extend(_p6_prior_phase_errors(state, roadmap_id))
    return errors


def _p6_checklist(
    contract: Path,
    roadmap_id: str,
    *,
    state: dict[str, Any],
    version_target: str | None,
    force: bool = False,
    approved_by: str | None = None,
    note: str | None = None,
    include_stage: bool = False,
    extra_errors: list[str] | None = None,
) -> dict[str, Any]:
    """P6 关闭清单（phase exit P6 / roadmap close 共用）。"""
    errors: list[str] = []
    warnings: list[str] = []
    tasks, task_errors = _p6_task_errors(contract, roadmap_id)
    reqs, req_errors = _p6_requirement_errors(contract, roadmap_id)
    bugs, bug_errors = _p6_bug_errors(contract, roadmap_id)
    release = _release_evidence_check(contract, roadmap_id, version_target)
    merge = _merge_evidence_check(
        contract,
        roadmap_id,
        state,
        force=force,
        approved_by=approved_by,
        note=note,
    )
    stage_errors = _p6_stage_errors(state, roadmap_id) if include_stage else []
    technical_errors = [
        *(extra_errors or []),
        *task_errors,
        *req_errors,
        *bug_errors,
        *release["errors"],
    ]
    merge_errors = list(merge["errors"])
    overrides: list[dict[str, Any]] = []
    if merge.get("overridden"):
        overrides.append(
            {
                "check": "merge",
                "errors": merge.pop("override_errors", []),
                "override": merge.get("override"),
            }
        )
    if force:
        if technical_errors or merge_errors:
            overrides.append(
                {
                    "check": "technical",
                    "errors": [*technical_errors, *merge_errors],
                    "approved_by": approved_by,
                    "note": note,
                    "at": _now(),
                }
            )
        technical_errors = []
        merge_errors = []
    errors.extend(technical_errors)
    errors.extend(merge_errors)
    errors.extend(stage_errors)
    warnings.extend(release["warnings"])
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "overrides": overrides,
        "force": bool(force),
        "tasks": {
            "total": len(tasks),
            "accepted": len(
                [task for task in tasks if str(task.get("status") or "") == "accepted"]
            ),
        },
        "requirements": {"total": len(reqs)},
        "bugs": {"total": len(bugs)},
        "release": release,
        "merge": merge,
        "stage": {"errors": stage_errors},
    }


def _bad_requirements(contract: Path, roadmap_id: str) -> list[dict[str, Any]]:
    path = contract / "requirements" / "REQUIREMENTS.yaml"
    data = _load_yaml(path)
    bad = []
    for item in data.get("requirements") or []:
        if item.get("roadmap") != roadmap_id:
            continue
        if item.get("status") not in {"verified", "released", "deferred", "rejected"}:
            bad.append(item)
    return bad


def _git_snapshot(path: Path) -> dict[str, Any]:
    try:
        from .verify import _git_observation

        observed = _git_observation(path)
    except Exception:  # pragma: no cover - git 不可用时退化为未观察
        return {"is_repo": False, "branch": None, "commit": None}
    return {
        "is_repo": bool(observed.get("is_repo")),
        "branch": observed.get("branch"),
        "commit": observed.get("commit"),
    }


def close(
    project: str | Path,
    roadmap_id: str,
    *,
    note: str | None = None,
    force: bool = False,
    approved_by: str | None = None,
) -> dict[str, Any]:
    """关闭路标（R2+ P6 关闭门；R0/R1 历史语义只读兼容）。

    R2+：
    - 必须已完成 P6 退出（用户门禁）；
    - 关闭清单检查任务/REQ/BUG/发布证据/合并证据；--force 只绕过技术检查；
    - 归档 + CLOSE/CLOSE.yaml + main 交接；不自动激活下一 R。
    R0/R1：保留历史 P5 退出 + 自动进入下一路标的兼容行为。
    """
    contract = resolve_contract(project)
    data, item = _find_roadmap(contract, roadmap_id)
    structured = is_p1_p6(contract, roadmap_id)
    state = read_current(contract)
    tasks = _version_tasks(contract, roadmap_id)
    unfinished = [t for t in tasks if t.get("status") not in {"accepted", "cancelled"}]
    bad_reqs = _bad_requirements(contract, roadmap_id)
    bugs = [
        bug for bug in _open_blocking_bugs(contract) if bug.get("roadmap") in {None, roadmap_id}
    ]
    next_id = _next_roadmap(contract, roadmap_id)
    target_version = item.get("version_target") or "0.0.0"
    checklist: dict[str, Any] | None = None
    overrides: list[dict[str, Any]] = []
    main_handoff: dict[str, Any] | None = None
    if structured:
        approver = _user_approver(approved_by, "mf roadmap close")
        checklist = _p6_checklist(
            contract,
            roadmap_id,
            state=state,
            version_target=target_version,
            force=force,
            approved_by=approver,
            note=note,
            include_stage=True,
        )
        if not checklist["ok"]:
            raise RoadmapError(
                "P6 关闭清单未通过: "
                + "；".join(checklist["errors"])
                + "；修正后重试（--force 仅技术例外，不能绕过用户门禁/P6 退出）"
            )
        overrides = list(checklist["overrides"])
        observed = _git_snapshot(contract)
        if observed["is_repo"] and observed["branch"] not in {None, "main"}:
            raise RoadmapError(
                f"当前契约库分支 {observed['branch']} 不是 main；main 交接要求 branch=main"
            )
        main_handoff = {
            "roadmap": roadmap_id,
            "to": next_id or "TBD",
            "branch": "main",
            "head": observed.get("commit"),
            "observed_branch": observed.get("branch"),
            "maintenance_branch": state.get("maintenance_branch"),
            "note": note or "P6 关闭；main 交给下一 R（不自动激活，R3 启动需用户确认）",
            "at": _now(),
            "auto_activated": False,
        }
    else:
        blockers = []
        if state.get("roadmap") == roadmap_id:
            phase = str(state.get("phase") or "")
            phase_status = str(state.get("phase_status") or "")
            gate = state.get("last_phase_gate") or {}
            if phase != "P5" or phase_status not in {"exited", "done"}:
                blockers.append(f"当前阶段 {phase}/{phase_status} 未完成 P5 退出")
            if gate.get("phase") != "P5" or gate.get("roadmap") != roadmap_id:
                blockers.append("缺少 P5 阶段退出记录")
            elif not gate.get("approved_by"):
                blockers.append("P5 退出缺少用户批准记录")
            release = state.get("release") or {}
            if release.get("version") != item.get("version_target") and not force:
                blockers.append("还未冻结发布清单；先运行 mf release freeze")
        if unfinished and not force:
            blockers.append(f"{len(unfinished)} 个任务未验收")
        if bad_reqs and not force:
            blockers.append(f"{len(bad_reqs)} 个需求未 verified/released/deferred/rejected")
        if bugs and not force:
            blockers.append(f"{len(bugs)} 个 blocker/critical BUG 未关闭")
        if blockers:
            raise RoadmapError("；".join(blockers) + "；确认后用 --force")

    roadmap_dir = contract / "roadmap" / roadmap_id
    roadmap_dir.mkdir(parents=True, exist_ok=True)
    closed_at = _now()
    close_text = [
        f"# {roadmap_id} 版本关闭报告",
        "",
        f"> version_target: {target_version}",
        f"> closed_at: {closed_at}",
        f"> note: {note or '-'}",
        "",
        "## 结果",
        "",
        f"- 任务: {len(tasks)}，未完成: {len(unfinished)}",
        f"- 需求: {len([r for r in _all_requirements(contract) if r.get('roadmap') == roadmap_id])}",
        f"- blocker/critical 未关闭 BUG: {len(bugs)}",
        "",
        "## 已知问题",
        "",
    ]
    for bug in bugs:
        close_text.append(f"- {bug.get('id')} [{bug.get('severity')}] {bug.get('title')} ({bug.get('status')})")
    if not bugs:
        close_text.append("(none)")
    if structured and checklist is not None:
        close_text.extend(
            [
                "",
                "## P6 关闭清单",
                "",
                f"- checklist: {'PASS' if checklist['ok'] else 'FAIL'}",
                f"- 任务: {checklist['tasks']['total']}（accepted {checklist['tasks']['accepted']}）",
                f"- 需求: {checklist['requirements']['total']}",
                f"- BUG: {checklist['bugs']['total']}",
                f"- 发布: {checklist['release']['formal']}/"
                f"{checklist['release']['total']} 正式清单",
                f"- 合并证据: required={checklist['merge']['required']}",
                f"- 技术例外: {len(overrides)}",
                "",
            ]
        )
        close_record: dict[str, Any] = {
            "schema": 1,
            "roadmap": roadmap_id,
            "version_target": target_version,
            "closed_at": closed_at,
            "approved_by": approved_by,
            "note": note,
            "checklist": {
                "ok": checklist["ok"],
                "warnings": checklist["warnings"],
                "tasks": checklist["tasks"],
                "requirements": checklist["requirements"],
                "bugs": checklist["bugs"],
                "release": {
                    key: value
                    for key, value in checklist["release"].items()
                    if key not in {"errors", "warnings"}
                },
            },
            "merge": checklist["merge"].get("record") or {"required": False},
            "overrides": overrides,
            "main_handoff": main_handoff,
        }
        if checklist["merge"].get("overridden"):
            close_record["merge_override"] = checklist["merge"].get("override")
        (roadmap_dir / "CLOSE.yaml").write_text(
            yaml.safe_dump(close_record, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        close_text.extend(
            [
                "## main 交接",
                "",
                f"- 下一 R: {main_handoff['to']}",
                "- branch: main",
                f"- head: {main_handoff.get('head') or '-'}",
                "- 未自动激活下一 R；R3 启动需用户确认",
                "",
            ]
        )
    if next_id:
        close_text.extend(
            [
                "",
                "## 下一版本",
                "",
                f"交接见 `HANDOFF-TO-{next_id}.md`。",
            ]
        )
    (roadmap_dir / "CLOSE.md").write_text("\n".join(close_text) + "\n", encoding="utf-8")
    if next_id or structured:
        handoff_target = next_id or "TBD"
        handoff = [
            f"# HANDOFF {roadmap_id} → {handoff_target}",
            "",
            f"- 来源版本: {roadmap_id} / {target_version}",
            f"- 关闭时间: {closed_at}",
            f"- 任务总数: {len(tasks)}",
            f"- 未完成任务: {len(unfinished)}",
            "",
            "## 必须带入下一版本",
            "",
        ]
        for task in unfinished:
            handoff.append(f"- {task.get('id')} {task.get('title')} ({task.get('status')})")
        for bug in bugs:
            handoff.append(f"- {bug.get('id')} [{bug.get('severity')}] {bug.get('title')}")
        if not unfinished and not bugs:
            handoff.append("(none)")
        if structured and main_handoff is not None:
            handoff.extend(
                [
                    "",
                    "## main 交接",
                    "",
                    f"- to: {main_handoff['to']}",
                    "- branch: main",
                    f"- head: {main_handoff.get('head') or '-'}",
                    f"- note: {main_handoff['note']}",
                    "- 不自动激活下一 R；R3 启动由用户 D1 确认",
                    "",
                ]
            )
        if next_id:
            handoff.extend(["", "## 下一版本入口", "", f"`roadmap/{next_id}/PLAN.md`", ""])
        (roadmap_dir / f"HANDOFF-TO-{handoff_target}.md").write_text(
            "\n".join(handoff), encoding="utf-8"
        )

    lessons = _load_yaml(contract / "knowledge" / "KNOWLEDGE.yaml").get("lessons") or []
    lesson_lines = [
        f"# {roadmap_id} 版本复盘",
        "",
        f"> 关闭时间: {_now()}",
        "",
        "## 复盘",
        "",
    ]
    if lessons:
        for lesson in lessons:
            lesson_lines.append(f"- {lesson.get('id')}: {lesson.get('text')}")
    else:
        lesson_lines.append("(none)")
    lesson_lines.extend(["", "## 未完成项", ""])
    if unfinished:
        for task in unfinished:
            lesson_lines.append(f"- {task.get('id')} {task.get('title')}")
    else:
        lesson_lines.append("(none)")
    (roadmap_dir / f"LESSONS-{roadmap_id}.md").write_text("\n".join(lesson_lines) + "\n", encoding="utf-8")

    archive_dir = contract / "archive" / roadmap_id
    if archive_dir.exists() and not force:
        raise RoadmapError(f"归档已存在: {archive_dir}；确认覆盖用 --force")
    if archive_dir.exists():
        shutil.rmtree(archive_dir)
    archive_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(roadmap_dir), str(archive_dir))
    for path in sorted((contract / "verification").glob("VR-*.yaml")):
        try:
            record = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(record, dict) and record.get("roadmap") == roadmap_id:
            snapshot = archive_dir / "verification" / path.name
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(snapshot))
    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        try:
            record = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(record, dict) and record.get("roadmap") == roadmap_id:
            snapshot = archive_dir / "bugs" / path.name
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(snapshot))
    for path in sorted((contract / "release").glob("RELEASE-*.yaml")):
        try:
            record = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(record, dict) and (
            record.get("roadmap") == roadmap_id
            or str(record.get("project_version")) == str(target_version)
        ):
            snapshot = archive_dir / "release" / path.name
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(snapshot))
    release_state = state.get("release") if isinstance(state.get("release"), dict) else {}
    if release_state.get("version") == target_version:
        release_state["manifest"] = (
            f"archive/{roadmap_id}/release/RELEASE-{target_version}.yaml"
        )
        state["release"] = release_state
    archive_requirements = [
        req for req in _all_requirements(contract) if req.get("roadmap") == roadmap_id
    ]
    if archive_requirements:
        req_dir = archive_dir / "requirements"
        req_dir.mkdir(parents=True, exist_ok=True)
        (req_dir / "REQUIREMENTS.yaml").write_text(
            yaml.safe_dump(
                {"schema": 1, "requirements": archive_requirements},
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        for req in archive_requirements:
            name = f"{req.get('id')}.md"
            source = contract / "requirements" / name
            if source.is_file():
                shutil.copy2(source, req_dir / name)
        trace = contract / "requirements" / "TRACE.md"
        if trace.is_file():
            shutil.copy2(trace, req_dir / "TRACE.md")
    index_text = [
        f"# 归档索引 {roadmap_id}",
        "",
        f"> 归档时间: {_now()}",
        "",
        "## 文件",
        "",
    ]
    for path in sorted(archive_dir.rglob("*")):
        if path.is_file():
            index_text.append(f"- {path.relative_to(archive_dir)}")
    (archive_dir / "INDEX.md").write_text("\n".join(index_text) + "\n", encoding="utf-8")

    item["status"] = "closed"
    item["closed_at"] = closed_at
    if note:
        item["close_note"] = note
    _save_roadmap(contract, data)

    next_activated = False
    if state.get("roadmap") == roadmap_id:
        if structured:
            # SPEC-R2-VERSION §6.1：关闭后不自动激活下一 R；main 交接由用户确认后启动。
            state["phase_status"] = "closed"
            state.pop("maintenance_branch", None)
            if main_handoff is not None:
                state["main_handoff"] = main_handoff
        elif next_id:
            state.update({"roadmap": next_id, "phase": "P1", "phase_status": "active"})
            next_data, next_item = _find_roadmap(contract, next_id)
            next_item["status"] = "active"
            _save_roadmap(contract, next_data)
            next_activated = True
        else:
            state["phase_status"] = "closed"
    write_current(contract, state)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "roadmap.close",
            "roadmap": roadmap_id,
            "next": next_id,
            "next_activated": next_activated,
            "approved_by": approved_by,
            "overrides": len(overrides),
            "force": bool(force),
        },
    )
    return {
        "roadmap": roadmap_id,
        "closed": True,
        "next": next_id,
        "next_activated": next_activated,
        "archive": str(archive_dir),
        "close_yaml": str(archive_dir / "CLOSE.yaml") if structured else None,
        "main_handoff": main_handoff,
        "overrides": overrides,
        "unfinished_tasks": len(unfinished),
        "open_blocking_bugs": len(bugs),
    }


def _all_requirements(contract: Path) -> list[dict[str, Any]]:
    return list(_load_yaml(contract / "requirements" / "REQUIREMENTS.yaml").get("requirements") or [])


def _phase_tasks(contract: Path, roadmap_id: str, phase: str) -> list[dict[str, Any]]:
    items = []
    for path in sorted((contract / "roadmap" / roadmap_id / "phases" / phase / "tasks").glob("T*/TASK.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(data, dict):
            items.append(data)
    return items


def _phase_dir(contract: Path, roadmap_id: str, phase: str) -> Path:
    return contract / "roadmap" / roadmap_id / "phases" / phase


def _phase_plan_path(contract: Path, roadmap_id: str, phase: str) -> Path:
    return _phase_dir(contract, roadmap_id, phase) / "PLAN.md"


def _append_phase_history(state: dict[str, Any], entry: dict[str, Any]) -> None:
    history = state.get("phase_history")
    if not isinstance(history, list):
        history = []
    history.append(entry)
    state["phase_history"] = history[-50:]


def phase_enter(
    project: str | Path,
    phase: str,
    *,
    empty: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    """进入下一阶段（固定顺序）；R2+ 支持 `--empty` 声明空阶段。

    - R2+：P1 → P2 → P3 → P4 → P5 → P6，不得跳阶段；P6 不可为空；
    - 空阶段不创建 PLAN/REPORT/HANDOFF，也不要求 flow_profile 分类；
    - 当前阶段 active-empty 时，不带 `--empty` 的 enter 表示**转非空**：
      追加 phase.enter<empty=false> 事件与 reason，保留历史（MFP-0067 A1）；
    - 已 exited 的阶段不可重入（--force 也不绕过）；
    - R0/R1：保留历史 flow_profile 推进逻辑（只读兼容）。
    """
    contract = resolve_contract(project)
    if phase not in PHASES:
        raise RoadmapError(f"阶段只能是 {'|'.join(PHASES)}")
    if empty and phase == "P6":
        raise RoadmapError("P6 关闭阶段不可为空：关闭工作本身必须执行")
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    current = str(state.get("phase") or "P1")
    status = str(state.get("phase_status") or "")
    meta = phase_plan(contract, roadmap_id)
    structured = meta.get("lifecycle") == "p1-p6"
    if empty and not structured:
        raise RoadmapError("空阶段仅支持 R2+（lifecycle=p1-p6）；R0/R1 历史流程只读兼容")
    if phase == current:
        if status != "active":
            raise RoadmapError(
                f"当前阶段 {current} 状态为 {status}，不能重复进入；"
                "已 exited 的阶段不可重入（--force 也不绕过），请按顺序进入下一阶段"
            )
        already_empty = bool(state.get("phase_empty"))
        if empty and not already_empty:
            raise RoadmapError(
                f"当前阶段 {current} 已按非空进入，不能改为空阶段；"
                "空阶段只能在进入阶段时用 --empty 声明"
            )
        plan_path = _phase_plan_path(contract, roadmap_id, phase)
        if structured and not empty and already_empty:
            note = str(reason or "").strip() or "active-empty 转非空阶段"
            state["phase_empty"] = False
            _append_phase_history(
                state,
                {
                    "roadmap": roadmap_id,
                    "phase": phase,
                    "status": "active",
                    "empty": False,
                    "previous_empty": True,
                    "transition": "empty->non_empty",
                    "reason": note,
                    "at": _now(),
                },
            )
            write_current(contract, state)
            refresh_current(contract)
            ledger_append(
                contract,
                {
                    "event": "phase.enter",
                    "roadmap": roadmap_id,
                    "phase": phase,
                    "from": phase,
                    "empty": False,
                    "previous_empty": True,
                    "transition": "empty->non_empty",
                    "reason": note,
                },
            )
            return {
                "roadmap": roadmap_id,
                "phase": phase,
                "plan": str(plan_path) if plan_path.is_file() else None,
                "status": "active",
                "empty": False,
                "previous_empty": True,
                "converted": True,
                "reason": note,
            }
        return {
            "roadmap": roadmap_id,
            "phase": phase,
            "plan": str(plan_path) if plan_path.is_file() else None,
            "status": "active",
            "empty": already_empty,
            "previous_empty": already_empty,
            "converted": False,
        }
    if current not in PHASES:
        raise RoadmapError(f"当前阶段非法: {current}")
    expected = _next_required_phase(meta, current)
    if structured:
        if phase != expected:
            raise RoadmapError(
                f"只能按 P1 → P2 → P3 → P4 → P5 → P6 进入下一阶段："
                f"当前 {current}，下一阶段是 {expected or '无（已到最后阶段）'}，不能进入 {phase}"
            )
    else:
        entry = meta["phase_plan"].get(phase) or {}
        if entry.get("mode") != "required":
            raise RoadmapError(
                f"{phase} 在 {meta['flow_profile']} profile 下为 {entry.get('mode')}"
                f"（merged_into {entry.get('target') or '-'}/skipped），不单独进入/建任务/报告；"
                "设计产物按文档类型存 P2 目录，见 VERSION.yaml phase_plan"
            )
        if phase != expected:
            raise RoadmapError(
                f"只能进入下一 required 阶段：当前 {current}（{meta['flow_profile']}），"
                f"下一阶段是 {expected or '无（当前为最后 required 阶段）'}，不能进入 {phase}"
            )
    if status != "exited":
        raise RoadmapError(f"必须先执行 mf phase exit 完成 {current} 并记录门禁，才能进入 {phase}")
    gate = state.get("last_phase_gate") or {}
    if gate.get("phase") != current or gate.get("next_phase") != phase:
        raise RoadmapError(f"缺少 {current} → {phase} 的阶段退出记录")
    if structured and phase == "P3" and gate.get("empty") and not empty:
        # WIDP（DP-R2-01 §16.4）：P2 为空 → P3 必须为空。
        raise RoadmapError(
            "P2 为空阶段时 P3 必须为空：使用 mf phase enter P3 --empty"
        )
    plan_path = _phase_plan_path(contract, roadmap_id, phase)
    state.update(
        {
            "roadmap": roadmap_id,
            "phase": phase,
            "phase_status": "active",
            "phase_empty": bool(empty),
        }
    )
    _append_phase_history(
        state,
        {
            "roadmap": roadmap_id,
            "phase": phase,
            "status": "active",
            "empty": bool(empty),
            "at": _now(),
        },
    )
    write_current(contract, state)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "phase.enter",
            "roadmap": roadmap_id,
            "phase": phase,
            "from": current,
            "empty": bool(empty),
        },
    )
    return {
        "roadmap": roadmap_id,
        "phase": phase,
        "plan": str(plan_path) if plan_path.is_file() else None,
        "status": "active",
        "empty": bool(empty),
        "previous_empty": False,
        "converted": False,
    }


def _phase_report_text(contract: Path, roadmap_id: str, phase: str) -> str:
    tasks = _phase_tasks(contract, roadmap_id, phase)
    status_counts: dict[str, int] = {}
    for task in tasks:
        status = str(task.get("status") or "draft")
        status_counts[status] = status_counts.get(status, 0) + 1
    bugs = []
    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        try:
            bug = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(bug, dict) and (bug.get("found_in") or {}).get("phase") == phase:
            if bug.get("roadmap") in {None, roadmap_id}:
                bugs.append(bug)
    vr = []
    for path in sorted((contract / "verification").glob("VR-*.yaml")):
        try:
            record = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(record, dict):
            vr.append(record)
    lines = [
        f"# {roadmap_id}-{phase} 阶段报告",
        "",
        f"> 生成时间: {_now()}",
        "",
        "## 阶段目标核对",
        "",
        f"阶段: {phase} {PHASE_NAMES[phase]}",
        "",
        "## 需求覆盖",
        "",
    ]
    for req in _all_requirements(contract):
        if req.get("roadmap") == roadmap_id:
            lines.append(f"- {req.get('id')} [{req.get('status')}] {req.get('title')}")
    if not any(req.get("roadmap") == roadmap_id for req in _all_requirements(contract)):
        lines.append("(none)")
    lines.extend(["", "## L1/L2/L3 验证结果", ""])
    if vr:
        for record in vr:
            refs = record.get("task_refs") or []
            same_record = record.get("roadmap") == roadmap_id and record.get("phase") == phase
            same_tasks = any(str(ref).startswith(f"{roadmap_id}-{phase}-") for ref in refs)
            if same_record or same_tasks:
                lines.append(
                    f"- {record.get('id')} layer={record.get('layer')} result={record.get('result')} "
                    f"scope={record.get('scope')}"
                )
    else:
        lines.append("(none)")
    lines.extend(["", "## 任务", ""])
    for status, count in sorted(status_counts.items()):
        lines.append(f"- {status}: {count}")
    if not status_counts:
        lines.append("(none)")
    lines.extend(["", "## 缺陷与未决问题", ""])
    if bugs:
        for bug in bugs:
            lines.append(f"- {bug.get('id')} [{bug.get('severity')}/{bug.get('status')}] {bug.get('title')}")
    else:
        lines.append("(none)")
    lines.extend(["", "## 用户纠正与知识沉淀", ""])
    kdata = _load_yaml(contract / "knowledge" / "KNOWLEDGE.yaml")
    lessons = kdata.get("lessons") or []
    if lessons:
        for lesson in lessons:
            lines.append(f"- {lesson.get('id')}: {lesson.get('text')}")
    else:
        lines.append("(none)")
    meta = phase_plan(contract, roadmap_id)
    gated = _gated_phases(meta)
    lines.extend(
        [
            "",
            "## 用户确认",
            "",
            "待确认。" if phase in gated else "本阶段不要求用户门禁。",
            "",
        ]
    )
    return "\n".join(lines)


def phase_review(project: str | Path) -> dict[str, Any]:
    contract = resolve_contract(project)
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    phase = str(state.get("phase") or "P1")
    if phase not in PHASES:
        raise RoadmapError(f"当前阶段非法: {phase}")
    meta = phase_plan(contract, roadmap_id)
    if meta.get("lifecycle") == "p1-p6" and bool(state.get("phase_empty")):
        return {
            "roadmap": roadmap_id,
            "phase": phase,
            "report": None,
            "text": "",
            "skipped": True,
            "reason": "空阶段不生成 REPORT",
        }
    text = _phase_report_text(contract, roadmap_id, phase)
    path = _phase_dir(contract, roadmap_id, phase) / "REPORT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    ledger_append(
        contract,
        {"event": "phase.review", "roadmap": roadmap_id, "phase": phase},
    )
    return {"roadmap": roadmap_id, "phase": phase, "report": str(path), "text": text}


def phase_exit(
    project: str | Path,
    *,
    approved_by: str | None = None,
    note: str | None = None,
    force: bool = False,
    empty: bool = False,
) -> dict[str, Any]:
    """退出当前阶段并记录门禁。

    R2+：`--empty` 只能用于 `phase enter --empty` 进入的空阶段；空阶段免 REPORT/
    HANDOFF，P2–P5 空退出由 manager 记录（P1 空退出仍需用户门禁），P6 不可为空。
    R0/R1：保持历史 flow_profile 退出语义（只读兼容）。
    """
    contract = resolve_contract(project)
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    phase = str(state.get("phase") or "P1")
    if phase not in PHASES:
        raise RoadmapError(f"当前阶段非法: {phase}")
    if str(state.get("phase_status") or "") != "active":
        raise RoadmapError(f"当前阶段 {phase} 不是 active，不能重复 exit")
    meta = phase_plan(contract, roadmap_id)
    structured = meta.get("lifecycle") == "p1-p6"
    phase_empty = bool(state.get("phase_empty"))
    if empty and not structured:
        raise RoadmapError("空阶段仅支持 R2+（lifecycle=p1-p6）；R0/R1 历史流程只读兼容")
    if empty and not phase_empty:
        raise RoadmapError(
            f"{phase} 已按非空进入，不能使用 --empty 退出；"
            "空阶段须先用 mf phase enter <P> --empty"
        )
    use_empty = phase_empty
    tasks = _phase_tasks(contract, roadmap_id, phase)
    warnings: list[str] = []
    if use_empty:
        if structured and phase == "P6":
            raise RoadmapError("P6 关闭阶段不可为空")
        if tasks:
            raise RoadmapError(
                f"{phase} 为空阶段但存在 {len(tasks)} 个任务；空阶段不得建任务"
            )
        if structured and _phase_plan_path(contract, roadmap_id, phase).is_file():
            warnings.append(
                f"{phase} 为空阶段但存在 PLAN.md；空阶段不生成 PLAN，"
                "该计划不会被当作阶段证据（如已确认增量请先转非空）"
            )
    unfinished = [
        task for task in tasks if task.get("status") not in {"accepted", "cancelled"}
    ]
    if not use_empty and unfinished and not force:
        raise RoadmapError(f"{phase} 仍有 {len(unfinished)} 个任务未验收；先完成或 --force")
    if not use_empty and phase == "P1" and not force:
        reqs = [
            req
            for req in _all_requirements(contract)
            if req.get("roadmap") == roadmap_id
        ]
        if not reqs:
            raise RoadmapError("P1 退出需要至少一条需求基线；先 mf req add")
    spm_freeze_path: Path | None = None
    spm_warnings: list[str] = []
    if not use_empty and phase == "P2" and not force:
        design_docs = [
            path
            for directory in (contract / "specs", contract / "architecture")
            for path in directory.rglob("*.md")
            if path.name != "INDEX.md" and "drafts" not in path.parts
        ]
        if structured:
            p2_dir = contract / "roadmap" / roadmap_id / "phases" / "P2"
            for directory in (p2_dir / "specs", p2_dir / "design"):
                if not directory.is_dir():
                    continue
                design_docs.extend(
                    path
                    for path in directory.rglob("*.md")
                    if path.name != "INDEX.md" and "drafts" not in path.parts
                )
        if not design_docs:
            raise RoadmapError("P2 退出需要至少一份 SPEC/DESIGN/ADR；先完成设计文档")
        if structured:
            # WIDP（CHG-0013/DP-R2-01 §8.6/§16.7）：P2 退出校验 SPM 全部 SP accepted；
            # R2 过渡按 manager 人工 spec_acceptance 记录，R3+ 工具强制。
            spm_result = widp.validate_p2_exit(contract, roadmap_id)
            if spm_result["errors"]:
                raise RoadmapError(
                    "P2 退出 SPM 校验失败: " + "；".join(spm_result["errors"])
                )
            spm_warnings = list(spm_result["warnings"])
            spm_freeze_path = widp.freeze_spm(contract, roadmap_id)
        # legacy（R0/R1）路径不冻结 SPM，保持只读兼容。
    if not use_empty and phase == "P4" and not force and not structured:
        layered = []
        for path in sorted((contract / "verification").glob("VR-*.yaml")):
            record = _load_yaml(path)
            if (
                record.get("layer") in {"design", "requirement"}
                and record.get("roadmap") in {None, roadmap_id}
            ):
                layered.append(record)
        if not layered:
            raise RoadmapError("P4 退出需要至少一条 L2/L3 验证记录；先 mf verify record")
    bugs = [
        bug
        for bug in _open_blocking_bugs(contract)
        if ((bug.get("found_in") or {}).get("phase") == phase)
        and bug.get("roadmap") in {None, roadmap_id}
    ]
    if not use_empty and bugs and not force:
        raise RoadmapError(f"{phase} 仍有 {len(bugs)} 个 blocker/critical BUG；先关闭或 --force")
    gated = _gated_phases(meta)
    if not use_empty and phase in gated and not approved_by:
        raise RoadmapError(f"{phase} 退出需要用户门禁：--approved-by <用户/记录>")
    if use_empty and phase == "P1" and not approved_by:
        raise RoadmapError("P1 空退出仍是用户范围门：--approved-by <用户/记录>")

    p6_checklist: dict[str, Any] | None = None
    if not use_empty and structured and phase == "P6":
        # SPEC-R2-VERSION §6.1：P6 退出执行关闭清单；--force 只记录技术例外，
        # 用户门禁（--approved-by <user>）始终必需。
        approver = _user_approver(approved_by, "mf phase exit P6")
        p6_checklist = _p6_checklist(
            contract,
            roadmap_id,
            state=state,
            version_target=_version_target(contract, roadmap_id),
            force=force,
            approved_by=approver,
            note=note,
            extra_errors=_p6_prior_phase_errors(state, roadmap_id),
        )
        if not p6_checklist["ok"]:
            raise RoadmapError(
                "P6 关闭清单未通过: "
                + "；".join(p6_checklist["errors"])
                + "；修正后重试（--force 仅技术例外，不能绕过用户门禁）"
            )

    next_phase = _next_required_phase(meta, phase)
    report_path = None
    handoff_path = None
    if not use_empty:
        report = phase_review(project)
        report_path = report["report"]
        if next_phase:
            handoff = [
                f"# HANDOFF {roadmap_id}-{phase} → {roadmap_id}-{next_phase}",
                "",
                f"> 时间: {_now()}",
                f"> 用户门禁: {approved_by or '-'}",
                f"> 说明: {note or '-'}",
                "",
                "## 已完成",
                "",
            ]
            for task in tasks:
                if task.get("status") == "accepted":
                    handoff.append(f"- {task.get('id')} {task.get('title')}")
            handoff.extend(["", "## 必须带入下一阶段", ""])
            for task in unfinished:
                handoff.append(f"- 未完成任务: {task.get('id')} {task.get('title')}")
            for bug in bugs:
                handoff.append(f"- 未关闭 BUG: {bug.get('id')} {bug.get('title')}")
            if not unfinished and not bugs:
                handoff.append("(none)")
            handoff.extend(
                [
                    "",
                    "## 下一阶段",
                    "",
                    f"`roadmap/{roadmap_id}/phases/{next_phase}/PLAN.md`",
                    "",
                ]
            )
            handoff_path = (
                _phase_dir(contract, roadmap_id, phase)
                / f"HANDOFF-TO-{next_phase}.md"
            )
            handoff_path.write_text("\n".join(handoff), encoding="utf-8")

    now = _now()
    state["phase_status"] = "exited"
    state["phase_empty"] = use_empty
    gate: dict[str, Any] = {
        "roadmap": roadmap_id,
        "phase": phase,
        "next_phase": next_phase,
        "approved_by": approved_by,
        "note": note,
        "empty": use_empty,
        "at": now,
    }
    if spm_warnings:
        gate["spm_warnings"] = spm_warnings
    if spm_freeze_path is not None:
        gate["spm_freeze"] = spm_freeze_path.relative_to(contract).as_posix()
    if p6_checklist is not None:
        gate["close_checklist"] = {
            "ok": p6_checklist["ok"],
            "warnings": p6_checklist["warnings"],
            "overrides": p6_checklist["overrides"],
            "release": {
                key: value
                for key, value in p6_checklist["release"].items()
                if key not in {"errors", "warnings"}
            },
            "merge": {
                "required": p6_checklist["merge"].get("required"),
                "overridden": p6_checklist["merge"].get("overridden"),
            },
        }
    if structured and phase == "P3" and not use_empty:
        # P3 退出只记录 x.y.0 首发发布授权；正式 freeze/publish 在 P4 进入前完成。
        gate["release_authorization"] = _version_target(contract, roadmap_id)
        gate["release_kind"] = "first"
    state["last_phase_gate"] = gate
    _append_phase_history(
        state,
        {
            "roadmap": roadmap_id,
            "phase": phase,
            "status": "exited",
            "empty": use_empty,
            "approved_by": approved_by,
            "note": note,
            "at": now,
        },
    )
    write_current(contract, state)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "phase.exit",
            "roadmap": roadmap_id,
            "phase": phase,
            "next": next_phase,
            "approved_by": approved_by,
            "empty": use_empty,
            "spm_warnings": spm_warnings,
            "p6_overrides": len(p6_checklist["overrides"]) if p6_checklist else 0,
        },
    )
    if spm_freeze_path is not None:
        ledger_append(
            contract,
            {
                "event": "phase.spm_freeze",
                "roadmap": roadmap_id,
                "phase": "P2",
                "path": spm_freeze_path.relative_to(contract).as_posix(),
            },
        )
    return {
        "roadmap": roadmap_id,
        "phase": phase,
        "next": next_phase,
        "report": report_path,
        "handoff": str(handoff_path) if handoff_path else None,
        "approved_by": approved_by,
        "empty": use_empty,
        "spm_freeze": str(spm_freeze_path) if spm_freeze_path else None,
        "spm_warnings": spm_warnings,
        "warnings": warnings,
        "close_checklist": p6_checklist,
    }
