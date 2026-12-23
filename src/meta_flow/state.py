"""派生状态、ledger 与任务汇总。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .superseded import exclusion
from .yaml_io import read_yaml

MAX_STATE_BYTES = 8192
VALID_PHASES = ("P1", "P2", "P3", "P4", "P5", "P6")


class StateError(Exception):
    """派生状态无法安全重建或写入。"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _derive_from_ledger(contract: Path) -> dict[str, Any] | None:
    """按 ledger 的阶段事件推导当前状态（STATE-R05）。

    以最近一次 phase.enter、phase.exit、roadmap.close 事件为准；不得用
    “最大阶段”或文件存在性猜测下一阶段（空阶段没有 REPORT/任务会误判）。
    """
    path = contract / "state" / "ledger.ndjson"
    if not path.is_file():
        return None
    derived: dict[str, Any] | None = None
    for line in tail_lines(path, limit=20000):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        name = str(event.get("event") or "")
        if name == "phase.enter":
            derived = {
                "roadmap": str(event.get("roadmap") or ""),
                "phase": str(event.get("phase") or ""),
                "phase_status": "active",
                "phase_empty": bool(event.get("empty")),
            }
        elif name == "phase.exit":
            derived = {
                "roadmap": str(event.get("roadmap") or ""),
                "phase": str(event.get("phase") or ""),
                "phase_status": "exited",
                "phase_empty": bool(event.get("empty")),
            }
        elif name == "roadmap.close":
            previous = derived or {}
            derived = {
                "roadmap": str(event.get("roadmap") or previous.get("roadmap") or ""),
                "phase": str(previous.get("phase") or "P6"),
                "phase_status": "closed",
                "phase_empty": bool(previous.get("phase_empty")),
            }
    if derived is None or derived.get("phase") not in VALID_PHASES:
        return None
    return derived


def _derive_current(contract: Path) -> dict[str, Any]:
    """从 ledger、ROADMAP 与任务卡重建最小当前状态，避免静默回退到 R1/P1。"""
    roadmap_data = _load_yaml(contract / "roadmap" / "ROADMAP.yaml")
    roadmaps = [item for item in roadmap_data.get("roadmaps") or [] if isinstance(item, dict)]
    active = next((item for item in roadmaps if item.get("status") == "active"), None)
    selected = active or (roadmaps[-1] if roadmaps else None)
    roadmap_id = str((selected or {}).get("id") or "R1")
    ledger_state = _derive_from_ledger(contract)
    if ledger_state is not None:
        if roadmaps:
            known_ids = {str(item.get("id")) for item in roadmaps}
            if ledger_state.get("roadmap") not in known_ids:
                ledger_state["roadmap"] = roadmap_id
        state = {
            "schema": 1,
            "roadmap": str(ledger_state.get("roadmap") or roadmap_id),
            "phase": str(ledger_state.get("phase")),
            "phase_status": str(ledger_state.get("phase_status") or "active"),
        }
        if ledger_state.get("phase_empty"):
            state["phase_empty"] = True
        return state
    tasks = []
    for path in sorted((contract / "roadmap" / roadmap_id).glob("phases/*/tasks/T*/TASK.yaml")):
        data = _load_yaml(path)
        if data:
            tasks.append(data)
    phases = [str(task.get("phase")) for task in tasks if task.get("phase") in VALID_PHASES]
    for path in sorted((contract / "roadmap" / roadmap_id).glob("phases/*/REPORT.md")):
        if path.parent.name in VALID_PHASES:
            phases.append(path.parent.name)
    for path in sorted((contract / "roadmap" / roadmap_id).glob("phases/*/HANDOFF-TO-P*.md")):
        match = path.name.rsplit("-", 1)[-1].removesuffix(".md")
        if match in VALID_PHASES:
            phases.append(match)
    phase = max(phases, key=VALID_PHASES.index) if phases else "P1"
    phase_status = "active"
    if phase == "P5" and list((contract / "release").glob("RELEASE-*.yaml")):
        phase_status = "exited"
    return {
        "schema": 1,
        "roadmap": roadmap_id,
        "phase": phase,
        "phase_status": phase_status,
    }


def read_current(contract: Path) -> dict[str, Any]:
    path = contract / "state" / "current.json"
    if not path.is_file():
        return _derive_current(contract)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return _derive_current(contract)
    if not isinstance(data, dict):
        return _derive_current(contract)
    derived = _derive_current(contract)
    roadmap_data = _load_yaml(contract / "roadmap" / "ROADMAP.yaml")
    roadmap_ids = {str(item.get("id")) for item in roadmap_data.get("roadmaps") or []}
    if not data.get("roadmap") or (roadmap_ids and data.get("roadmap") not in roadmap_ids):
        data["roadmap"] = derived["roadmap"]
    if data.get("phase") not in (*VALID_PHASES, "done", "closed"):
        data["phase"] = derived["phase"]
    if not data.get("phase_status"):
        data["phase_status"] = "active"
    return data


def _source_digest(contract: Path, data: dict[str, Any]) -> str:
    parts = [str(data.get("roadmap")), str(data.get("phase")), str(data.get("phase_status"))]
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        item = _load_yaml(path)
        parts.append(f"{item.get('id')}:{item.get('status')}:{item.get('updated_at')}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def write_current(contract: Path, data: dict[str, Any]) -> dict[str, Any]:
    path = contract / "state" / "current.json"
    data["source_digest"] = _source_digest(contract, data)
    previous: dict[str, Any] | None = None
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        previous = loaded if isinstance(loaded, dict) else None
    if previous is not None:
        # STATE-R05：无状态变化时不得改写 updated_at/source_digest，
        # 避免 mf status 把派生快照变成无意义 dirty。
        new_view = {key: value for key, value in data.items() if key != "updated_at"}
        old_view = {key: value for key, value in previous.items() if key != "updated_at"}
        if new_view == old_view:
            return previous
    data["updated_at"] = _now()
    original = {
        "active_tasks": list(data.get("active_tasks") or []),
        "active_leases": list(data.get("active_leases") or []),
        "submitted_tasks": list(data.get("submitted_tasks") or []),
        "ready_tasks": list(data.get("ready_tasks") or []),
        # MFP-0044：draft/待 manager 激活任务同样受 current.json 大小限制。
        "draft_tasks": list(data.get("draft_tasks") or []),
    }
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_STATE_BYTES:
        data["active_tasks"] = original["active_tasks"][:10]
        data["active_leases"] = original["active_leases"][:10]
        data["submitted_tasks"] = original["submitted_tasks"][:10]
        data["ready_tasks"] = original["ready_tasks"][:20]
        data["draft_tasks"] = original["draft_tasks"][:20]
        data["active_tasks_total"] = len(original["active_tasks"])
        data["truncated"] = True
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_STATE_BYTES:
        data.pop("active_tasks", None)
        data.pop("active_leases", None)
        data.pop("submitted_tasks", None)
        data.pop("ready_tasks", None)
        data.pop("draft_tasks", None)
        data["truncated"] = True
        data["references"] = "mf task summary"
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_STATE_BYTES:
        raise StateError(
            f"state/current.json 超过 {MAX_STATE_BYTES} 字节；请把明细移入任务卡/ledger"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    omitted = {
        key: len(values) - len(data.get(key) or [])
        for key, values in original.items()
        if len(data.get(key) or []) < len(values)
    }
    if omitted:
        ledger_append(
            contract,
            {
                "event": "state.truncate",
                "reason": f"current.json > {MAX_STATE_BYTES}B",
                "omitted": omitted,
                "active_tasks": original["active_tasks"],
            },
        )
    return data


def ledger_record(event: dict[str, Any]) -> dict[str, Any]:
    """生成待追加的完整审计记录，可在事务回滚时准确核对本次写入。"""
    payload = dict(event)
    actor = payload.pop("actor", None) or os.environ.get("MF_ACTOR") or "cli"
    role = payload.pop("role", None) or os.environ.get("MF_ROLE") or "unknown"
    return {"ts": _now(), "actor": actor, "role": role, **payload}


def ledger_append(contract: Path, event: dict[str, Any]) -> None:
    path = contract / "state" / "ledger.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = ledger_record(event)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def tail_lines(path: Path, limit: int = 50) -> list[str]:
    """从文件尾部读取最近 N 行，避免 log/READ-LOG 全量载入。"""
    if limit <= 0 or not path.is_file():
        return []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        data = b""
        newlines = 0
        while position > 0 and newlines <= limit:
            step = min(8192, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            data = chunk + data
            newlines = data.count(b"\n")
    text = data.decode("utf-8", errors="ignore")
    return [line for line in text.splitlines() if line.strip()][-limit:]


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = read_yaml(path)
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


REVIEW_VERDICT_RE = re.compile(
    r"verdict\s*[:=]\s*(PASS_WITH_RISK|PASS|NEEDS_REWORK|BLOCKED)", re.IGNORECASE
)


def _bundle_review_verdict(bundle: Path) -> str | None:
    """读取 review-handoff/review 的最新结论，避免 state 使用卡片陈旧值。"""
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


def review_needs_rework(
    review_task: dict[str, Any] | None,
    review_bundle: Path | None,
) -> bool:
    """判断 review 当前是否处于 NEEDS_REWORK（task/state 统一口径）。

    - review accepted 且 verdict=NEEDS_REWORK；
    - 或 review submitted 且最新 review-handoff/review.md 为 NEEDS_REWORK。
    review 已重置 ready 时旧 verdict 不算有效，避免误导 start/rework。
    """
    if review_task is None or review_bundle is None:
        return False
    if (
        review_task.get("status") == "accepted"
        and review_task.get("review_verdict") == "NEEDS_REWORK"
    ):
        return True
    return (
        review_task.get("status") == "submitted"
        and _bundle_review_verdict(review_bundle) == "NEEDS_REWORK"
    )


def _task_pipeline(task: dict[str, Any]) -> dict[str, Any] | None:
    """pipeline 可选；非法结构返回 None（由 task.validate 报错，state 不崩）。"""
    raw = task.get("pipeline")
    if not isinstance(raw, dict):
        return None
    stages = raw.get("stages")
    if not isinstance(stages, list) or not stages:
        return None
    return raw


def _task_current_stage(task: dict[str, Any]) -> dict[str, Any] | None:
    pipeline = _task_pipeline(task)
    if pipeline is None:
        return None
    current = str(pipeline.get("current_stage") or "")
    stages = [item for item in pipeline.get("stages") or [] if isinstance(item, dict)]
    for item in stages:
        if str(item.get("id") or "") == current:
            return item
    return stages[0] if stages else None


def _pipeline_stage_issues(task: dict[str, Any]) -> list[str]:
    """阶段顺序/current_stage 一致性（reconcile 用；不 import task）。"""
    pipeline = _task_pipeline(task)
    if pipeline is None:
        return []
    stages = [item for item in pipeline.get("stages") or [] if isinstance(item, dict)]
    ids = [str(item.get("id") or "") for item in stages]
    issues: list[str] = []
    if not ids or any(not item for item in ids):
        return ["pipeline.stages 缺少 id"]
    current = str(pipeline.get("current_stage") or "")
    if current not in ids:
        issues.append(f"pipeline.current_stage={current!r} 不在 stages 中")
        return issues
    index = ids.index(current)
    for pos, item in enumerate(stages):
        status = str(item.get("status") or "")
        if pos < index and status not in {"passed", "skipped"}:
            issues.append(f"阶段 {ids[pos]} 在 current 之前但 status={status}")
        if pos > index and status in {"in_progress", "submitted"}:
            issues.append(f"阶段 {ids[pos]} 在 current 之后但 status={status}")
    active = [
        item
        for item in stages
        if str(item.get("status") or "") in {"in_progress", "submitted"}
    ]
    if len(active) > 1:
        issues.append("pipeline 多个 in_progress/submitted 阶段")
    return issues


def _last_stage_events(
    contract: Path, limit: int = 400
) -> dict[tuple[str, str], dict[str, Any]]:
    """ledger 中每个 (task, stage) 的最近 stage.* 事件。"""
    events: dict[tuple[str, str], dict[str, Any]] = {}
    for line in tail_lines(contract / "state" / "ledger.ndjson", limit):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if not str(data.get("event") or "").startswith("stage."):
            continue
        task_id = data.get("task")
        stage_id = data.get("stage")
        if task_id and stage_id:
            events[(str(task_id), str(stage_id))] = data
    return events


def task_summary(contract: Path) -> dict[str, Any]:
    counts: dict[str, int] = {}
    active: list[str] = []
    leases: list[dict[str, Any]] = []
    submitted: list[str] = []
    submitted_details: list[dict[str, Any]] = []
    ready: list[str] = []
    excluded = []
    excluded_ids: set[str] = set()
    # MFP-0044：draft 任务（含 review draft 卡）是 manager 激活前状态，必须
    # 在 status/next_action 可见，不能只留 counts 导致被误判为“无待办”。
    draft: list[str] = []
    blocked: list[str] = []
    rework: list[str] = []
    stale_rework: list[str] = []
    all_tasks: dict[str, dict[str, Any]] = {}
    task_paths: dict[str, Path] = {}
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        data = _load_yaml(path)
        status = str(data.get("status") or "draft")
        counts[status] = counts.get(status, 0) + 1
        task_id = str(data.get("id") or path.parent.name)
        relation = exclusion(contract, path, data)
        if relation:
            excluded_ids.add(task_id)
            if status not in {"cancelled", "accepted"}:
                excluded.append(relation)
            continue
        all_tasks[task_id] = data
        task_paths[task_id] = path.parent
        if status in {"in_progress"}:
            active.append(task_id)
            lease = data.get("lease") or {}
            stage = _task_current_stage(data)
            leases.append(
                {
                    "task": task_id,
                    "owner": lease.get("owner"),
                    "wave": data.get("wave") or "W1",
                    "expires_at": lease.get("expires_at"),
                    "stage": (stage or {}).get("id"),
                }
            )
        if status == "submitted":
            submitted.append(task_id)
            submitted_details.append(
                {
                    "id": task_id,
                    "kind": data.get("kind"),
                    "reviewed_by_task": data.get("reviewed_by_task"),
                    "review_status": None,
                    "review_verdict": None,
                }
            )
        if status == "ready":
            ready.append(task_id)
        if status == "draft":
            draft.append(task_id)
        if status == "blocked":
            blocked.append(task_id)
    # 已替代卡不能充当验收凭证，也不能通过关联评审重新成为派发候选。
    ready = [
        task_id for task_id in ready
        if not excluded_ids.intersection(all_tasks[task_id].get("depends_on") or [])
        and all_tasks[task_id].get("reviews") not in excluded_ids
    ]
    for detail in submitted_details:
        review_id = detail.get("reviewed_by_task")
        if review_id in excluded_ids:
            detail["review_status"] = "excluded"
            continue
        if review_id and str(review_id) in all_tasks:
            review_data = all_tasks[str(review_id)]
            review_status = str(review_data.get("status") or "")
            detail["review_status"] = review_status
            if review_status == "submitted":
                # 评审已提交但未验收：以最新 handoff 为准，不读上一轮卡片 verdict
                detail["review_verdict"] = _bundle_review_verdict(
                    task_paths[str(review_id)]
                ) or (str(review_data.get("review_verdict") or "") or None)
            else:
                detail["review_verdict"] = (
                    str(review_data.get("review_verdict") or "") or None
                )
    # R3：与 task._review_task_needs_rework 统一口径，不信任目标卡历史 verdict。
    # R3-P4-T074（DP-R3-P4-1.3.5 §3.2 A）：rework 队列只取可执行事实——
    # 仅 status=rework 进入 rework_tasks；rejected 在 review 仍 NEEDS_REWORK 时
    # 需 manager 显式裁决，不得进入 rework_tasks/stale_rework_tasks/next_action；
    # review 已不在 NEEDS_REWORK 的旧 rejected 卡（残留 verdict）保留 start 恢复提示。
    for task_id, data in all_tasks.items():
        status = str(data.get("status") or "")
        if status not in {"rework", "rejected"}:
            continue
        pipeline = _task_pipeline(data)
        if pipeline is not None:
            if status != "rework":
                continue
            stage = _task_current_stage(data)
            stage_status = str((stage or {}).get("status") or "")
            if stage_status in {"failed", "ready"}:
                rework.append(task_id)
            else:
                stale_rework.append(task_id)
            continue
        review_id = data.get("reviewed_by_task")
        review_data = all_tasks.get(str(review_id)) if review_id else None
        review_bundle = task_paths.get(str(review_id)) if review_id else None
        residual = bool(data.get("review_verdict")) or isinstance(
            data.get("rework"), dict
        )
        if status == "rework":
            if review_needs_rework(review_data, review_bundle):
                rework.append(task_id)
            else:
                stale_rework.append(task_id)
        elif residual and not review_needs_rework(review_data, review_bundle):
            # 旧 rejected 卡：review 已重置/不再 NEEDS_REWORK；start 清理陈旧 verdict。
            stale_rework.append(task_id)
    return {
        "counts": counts,
        "active_tasks": active[:20],
        "active_leases": leases[:20],
        "submitted_tasks": submitted[:20],
        "submitted_details": submitted_details[:20],
        "ready_tasks": ready[:50],
        "ready_count": len(ready),
        "excluded_tasks": excluded,
        "draft_tasks": draft[:20],
        "blocked_tasks": blocked[:20],
        "rework_tasks": rework[:20],
        "stale_rework_tasks": stale_rework[:20],
    }


def open_bugs(contract: Path) -> list[dict[str, Any]]:
    """活动 BUG：legacy ``bugs/`` + 目标 ``roadmap/*/bugs/``（按 id 去重）。"""
    items: dict[str, dict[str, Any]] = {}
    paths = sorted((contract / "bugs").glob("BUG-*.yaml"))
    paths.extend(sorted((contract / "roadmap").glob("*/bugs/BUG-*.yaml")))
    for path in paths:
        data = _load_yaml(path)
        if str(data.get("status")) in {"open", "triaged", "in_progress", "reopened", "verifying"}:
            items.setdefault(str(data.get("id") or path.stem), data)
    return list(items.values())


def refresh_current(contract: Path) -> dict[str, Any]:
    data = read_current(contract)
    summary = task_summary(contract)
    bugs = open_bugs(contract)
    # 详细依据由 task summary/list/show 返回，避免 current.json 超出预算。
    summary.pop("excluded_tasks", None)
    data.update(summary)
    data["open_bugs"] = len(bugs)
    # MFP-0127：待排期 = external BUG 且 effective triage=pending（含 legacy 推导）。
    # verification flow 是同子项目即时闭环，不受 triage 约束。
    from .bug import effective_triage

    pending_triage = [item for item in bugs if effective_triage(item) == "pending"]
    data["bugs_pending_triage"] = len(pending_triage)
    phase_status = str(data.get("phase_status") or "")
    phase = str(data.get("phase") or "")
    if phase_status == "done":
        data["next_action"] = {"type": "release", "text": "冻结发布并关闭路标"}
    elif phase_status == "exited":
        structured = False
        try:
            from .roadmap import is_p1_p6

            structured = is_p1_p6(contract, str(data.get("roadmap") or ""))
        except Exception:
            structured = False
        if phase == "P6":
            data["next_action"] = {
                "type": "close_roadmap",
                "roadmap": data.get("roadmap"),
                "text": "P6 已退出；执行 mf roadmap close 完成关闭门",
            }
        elif phase == "P5" and not structured:
            if data.get("release_status") == "frozen":
                data["next_action"] = {"type": "close_roadmap", "roadmap": data.get("roadmap")}
            else:
                data["next_action"] = {"type": "release", "text": "冻结发布并关闭路标"}
        else:
            next_phase = {
                "P1": "P2",
                "P2": "P3",
                "P3": "P4",
                "P4": "P5",
                "P5": "P6",
            }.get(phase)
            data["next_action"] = {"type": "enter_phase", "phase": next_phase}
    elif phase_status == "closed":
        data["next_action"] = {"type": "plan", "text": "规划下一路标"}
    elif summary.get("rework_tasks"):
        rework_task_id = summary["rework_tasks"][0]
        data["next_action"] = {
            "type": "execute_rework",
            "task": rework_task_id,
            "text": f"review NEEDS_REWORK 已重开；worker 用 mf task rework {rework_task_id} 开始，"
            "整改项与 allowed_paths 见任务卡 rework",
        }
    elif summary.get("blocked_tasks"):
        blocked_task_id = summary["blocked_tasks"][0]
        data["next_action"] = {
            "type": "blocked_decision",
            "task": blocked_task_id,
            "text": "worker BLOCKED 提交；manager 裁决：改卡/扩 allowed_paths 后 worker 重开，"
            "或开 CHG/BUG/MFP/新卡；评审任务不自动推进",
        }
    elif summary["submitted_tasks"]:
        detail = (summary.get("submitted_details") or [{}])[0]
        task_id = detail.get("id") or summary["submitted_tasks"][0]
        review_id = detail.get("reviewed_by_task")
        review_status = detail.get("review_status")
        if (
            detail.get("kind") != "review"
            and review_status == "accepted"
            and detail.get("review_verdict") == "NEEDS_REWORK"
        ):
            # 未自动回流（缺 rework_summary/范围声明或范围外），manager 补齐或开单
            data["next_action"] = {
                "type": "rework_decision",
                "task": task_id,
                "review_task": review_id,
                "text": "review NEEDS_REWORK 未自动回流（缺 rework_summary/范围声明或范围外）；"
                "manager 补齐说明或开 CHG/BUG/MFP/新卡后，worker 用 "
                f"mf task rework {task_id} 开始",
            }
        elif review_status == "excluded":
            data["next_action"] = {
                "type": "blocked_decision",
                "task": task_id,
                "text": f"关联评审 {review_id} 有替代标记，需 manager 核实后另行安排评审",
            }
        elif detail.get("kind") == "review" or not review_id or review_status in {"accepted"}:
            data["next_action"] = {"type": "accept", "task": task_id}
        else:
            # 评审门优先：实现任务已提交但独立评审尚未完成
            data["next_action"] = {
                "type": "review",
                "task": review_id,
                "parent_task": task_id,
                "text": f"等待评审任务 {review_id}；通过后再验收 {task_id}",
            }
    elif summary.get("stale_rework_tasks"):
        stale_task_id = summary["stale_rework_tasks"][0]
        data["next_action"] = {
            "type": "recover_rework",
            "task": stale_task_id,
            "text": "旧卡 review 已不在 NEEDS_REWORK；"
            f"worker 用 mf task start {stale_task_id} 恢复（start 会清理陈旧 verdict）",
        }
    elif summary["active_tasks"]:
        # 存在在途任务与有效租约时，先跟进任务，不直接把 next_action 指向 fix_bug
        data["next_action"] = {
            "type": "follow_up_task",
            "task": summary["active_tasks"][0],
            "text": f"跟进 {summary['active_tasks'][0]}；等待 worker 提交，租约到期可回收",
        }
    elif bugs:
        if pending_triage:
            # 记录态不诱导建任务；排期决策由用户/计划阶段统一做出。
            data["next_action"] = {
                "type": "triage_bug",
                "bug": pending_triage[0].get("id"),
                "text": "待排期：由用户/计划阶段决定是否修复及目标版本；不要据此创建实施任务",
            }
        else:
            data["next_action"] = {"type": "fix_bug", "bug": bugs[0].get("id")}
    elif summary["ready_tasks"]:
        data["next_action"] = {"type": "execute", "task": summary["ready_tasks"][0]}
    elif summary.get("draft_tasks"):
        # MFP-0044：只剩 draft 任务时不能报“规划下一任务”（会误导为无待办）；
        # 明确指向 manager 激活。已有 ready/active/submitted 时不抢优先级。
        draft_task_id = summary["draft_tasks"][0]
        data["next_action"] = {
            "type": "activate_task",
            "task": draft_task_id,
            "text": (
                f"draft 任务 {draft_task_id} 待 manager 激活："
                f'review 卡用 mf task release {draft_task_id} --reason "<原因>" 激活；'
                "其他任务由 manager 补全后激活；不得当作可执行任务派发"
            ),
        }
    else:
        data["next_action"] = {"type": "plan", "text": "规划下一任务或阶段"}
    return write_current(contract, data)


def _load_tasks(contract: Path) -> dict[str, dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        data = _load_yaml(path)
        if data and data.get("id"):
            tasks[str(data["id"])] = data
    return tasks


def _last_task_events(contract: Path, limit: int = 400) -> dict[str, dict[str, Any]]:
    events: dict[str, dict[str, Any]] = {}
    for line in tail_lines(contract / "state" / "ledger.ndjson", limit):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if not str(data.get("event") or "").startswith("task."):
            continue
        task_id = data.get("task")
        if task_id:
            events[str(task_id)] = data
    return events


def reconcile(contract: Path) -> list[str]:
    """对账 TASK.yaml（真相）+ ledger 与 state/current.json（派生快照）。"""
    path = contract / "state" / "current.json"
    if not path.is_file():
        return ["state/current.json 缺失；运行 mf state rebuild 重建"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ["state/current.json 不是合法 JSON；运行 mf state rebuild 重建"]
    if not isinstance(raw, dict):
        return ["state/current.json 顶层必须是对象；运行 mf state rebuild 重建"]

    issues: list[str] = []
    summary = task_summary(contract)
    tasks = _load_tasks(contract)
    stage_events = _last_stage_events(contract)
    # DP-R3-P4-1.3.5 §3.2 A：rework_tasks/next_action 只由 TASK.yaml 派生；
    # current.json 是快照，漂移时必须报告期望/实际与修复建议（S6）。
    expected_rework = [str(item) for item in summary.get("rework_tasks") or []]
    listed_rework = [str(item) for item in raw.get("rework_tasks") or []]
    if listed_rework != expected_rework:
        issues.append(
            "投影不一致: state rework_tasks "
            f"期望={expected_rework} 实际={listed_rework}；修复: mf state rebuild"
        )
    expected_stale = [str(item) for item in summary.get("stale_rework_tasks") or []]
    listed_stale = [str(item) for item in raw.get("stale_rework_tasks") or []]
    if listed_stale != expected_stale:
        issues.append(
            "投影不一致: state stale_rework_tasks "
            f"期望={expected_stale} 实际={listed_stale}；修复: mf state rebuild"
        )
    # MFP-0044：draft（待 manager 激活）任务必须进投影，不能只留 counts。
    expected_draft = [str(item) for item in summary.get("draft_tasks") or []]
    listed_draft = [str(item) for item in raw.get("draft_tasks") or []]
    if listed_draft != expected_draft:
        issues.append(
            "投影不一致: state draft_tasks "
            f"期望={expected_draft} 实际={listed_draft}；修复: mf state rebuild"
        )
    next_action = raw.get("next_action")
    if isinstance(next_action, dict):
        action_type = str(next_action.get("type") or "")
        action_task = str(next_action.get("task") or "")
        if action_type == "execute_rework" and (
            not expected_rework or action_task != expected_rework[0]
        ):
            expected_task = expected_rework[0] if expected_rework else "（无 rework_tasks）"
            issues.append(
                "投影不一致: state next_action execute_rework "
                f"期望={expected_task} 实际={action_task or '-'}；修复: mf state rebuild"
            )
        elif action_type == "recover_rework" and action_task not in expected_stale:
            issues.append(
                "投影不一致: state next_action recover_rework "
                f"期望∈{expected_stale} 实际={action_task or '-'}；修复: mf state rebuild"
            )
        elif action_type == "activate_task" and action_task not in expected_draft:
            expected_task = expected_draft[0] if expected_draft else "（无 draft_tasks）"
            issues.append(
                "投影不一致: state next_action activate_task "
                f"期望={expected_task} 实际={action_task or '-'}；修复: mf state rebuild"
            )
    if raw.get("counts") != summary["counts"]:
        issues.append(
            f"state counts={raw.get('counts')} 与任务卡 counts={summary['counts']} 不一致"
        )
    for key, expected in (
        ("ready_tasks", summary["ready_tasks"]),
        ("active_tasks", summary["active_tasks"]),
        ("submitted_tasks", summary["submitted_tasks"]),
        ("blocked_tasks", summary["blocked_tasks"]),
    ):
        actual = {str(item) for item in expected}
        listed = [str(item) for item in raw.get(key) or []]
        stale = [item for item in listed if item not in actual]
        if stale:
            issues.append(f"state {key} 含过期/错误任务: {', '.join(stale)}")
    state_leases = {
        str(item.get("task"))
        for item in raw.get("active_leases") or []
        if isinstance(item, dict) and item.get("task")
    }
    task_leases = {lease["task"] for lease in summary["active_leases"]}
    stale_leases = state_leases - task_leases
    if stale_leases:
        issues.append(
            f"state active_leases 含非 in_progress 任务: {', '.join(sorted(stale_leases))}"
        )

    for task_id, data in tasks.items():
        status = str(data.get("status") or "")
        next_owner = str(data.get("next_owner") or "")
        executor = str(
            data.get("executor_role") or data.get("owner_role") or "worker"
        )
        lease = data.get("lease") or {}
        for message in _pipeline_stage_issues(data):
            issues.append(f"任务 {task_id} pipeline 阶段不一致: {message}")
        pipeline = _task_pipeline(data)
        if pipeline is not None:
            stage = _task_current_stage(data)
            if stage is not None:
                stage_event = stage_events.get((task_id, str(stage.get("id"))))
                target = str((stage_event or {}).get("to") or "")
                actual = str(stage.get("status") or "")
                if target and actual and target != actual:
                    issues.append(
                        f"任务 {task_id} 阶段 {stage.get('id')} ledger 最近事件 "
                        f"to={target} 与 TASK.yaml status={actual} 不一致"
                    )
        pipeline_stage = _task_current_stage(data) if pipeline is not None else None
        stage_executor = str(
            (pipeline_stage or {}).get("executor_role")
            or (pipeline_stage or {}).get("owner_role")
            or executor
        )
        if status == "in_progress":
            # M3：pipeline 阶段间 in_progress（当前阶段 ready/planned、任务
            # lease 为空）是合法状态；accept PASS 推进下一阶段后不应误报。
            inter_stage = (
                pipeline is not None
                and str((pipeline_stage or {}).get("status") or "")
                in {"ready", "planned"}
            )
            if not inter_stage and (
                not isinstance(lease, dict) or not lease.get("expires_at")
            ):
                issues.append(f"任务 {task_id} in_progress 但缺少 lease")
            if next_owner != stage_executor:
                issues.append(f"任务 {task_id} in_progress 但 next_owner={next_owner}")
        elif lease:
            issues.append(f"任务 {task_id} status={status} 但仍有 lease")
        if status in {"accepted", "blocked"} and next_owner != "manager":
            issues.append(f"任务 {task_id} status={status} 但 next_owner={next_owner}（应为 manager）")
        if status == "submitted":
            review = tasks.get(str(data.get("reviewed_by_task") or ""))
            if data.get("kind") == "review":
                expected = "manager"
            elif review is not None and review.get("status") in {"ready", "in_progress"}:
                # 实现任务已提交、独立评审未结束：下一责任是评审者（worker）
                expected = "worker"
            else:
                expected = "manager"
            if next_owner != expected:
                issues.append(
                    f"任务 {task_id} submitted 但 next_owner={next_owner}（应为 {expected}）"
                )
        if status == "draft" and next_owner != "manager":
            issues.append(f"任务 {task_id} draft 但 next_owner={next_owner}（应为 manager）")
        if status in {"ready", "in_progress", "rework", "rejected"} and next_owner != stage_executor:
            issues.append(
                f"任务 {task_id} status={status} 但 next_owner={next_owner}（应为 {stage_executor}）"
            )

    expected_digest = _source_digest(contract, raw)
    recorded_digest = raw.get("source_digest")
    if recorded_digest and recorded_digest != expected_digest:
        issues.append("state source_digest 过期（任务卡/阶段已变化）；运行 mf state rebuild")

    for task_id, event in _last_task_events(contract).items():
        data = tasks.get(task_id)
        if data is None:
            continue
        target = str(event.get("to") or "")
        status = str(data.get("status") or "")
        if target and target != status:
            issues.append(
                f"任务 {task_id} ledger 最近事件 to={target} 与 TASK.yaml status={status} 不一致"
            )
    return issues


def rebuild(contract: Path) -> dict[str, Any]:
    """从 TASK.yaml + ledger 重建 state 派生快照；幂等、保留活动任务/lease、审计。"""
    before = read_current(contract)
    # 手工改卡/漂移时以 TASK.yaml 为准：补一条 task.reconcile 审计事件，
    # 使 ledger 最近事件与任务卡一致（MFP-0018 E1/E2）。
    tasks = _load_tasks(contract)
    for task_id, event in _last_task_events(contract).items():
        task = tasks.get(task_id)
        if task is None:
            continue
        target = str(event.get("to") or "")
        status = str(task.get("status") or "")
        if target and status and target != status:
            ledger_append(
                contract,
                {
                    "event": "task.reconcile",
                    "task": task_id,
                    "from": target,
                    "to": status,
                    "reason": "以 TASK.yaml 为准重建 state",
                },
            )
    stage_events = _last_stage_events(contract)
    for task_id, data in tasks.items():
        pipeline = _task_pipeline(data)
        if pipeline is None:
            continue
        stage = _task_current_stage(data)
        if stage is None:
            continue
        event = stage_events.get((task_id, str(stage.get("id"))))
        target = str((event or {}).get("to") or "")
        status = str(stage.get("status") or "")
        if target and status and target != status:
            ledger_append(
                contract,
                {
                    "event": "stage.reconcile",
                    "task": task_id,
                    "stage": stage.get("id"),
                    "from": target,
                    "to": status,
                    "reason": "以 TASK.yaml 为准重建 state",
                },
            )
    data = dict(before)
    summary = task_summary(contract)
    # 详细依据由 task summary/list/show 返回，避免 current.json 超出预算。
    summary.pop("excluded_tasks", None)
    data.update(summary)
    data["open_bugs"] = len(open_bugs(contract))
    write_current(contract, data)
    refreshed = refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "state.rebuild",
            "from_counts": before.get("counts"),
            "to_counts": refreshed.get("counts"),
            "active_tasks": len(refreshed.get("active_tasks") or []),
            "active_leases": len(refreshed.get("active_leases") or []),
        },
    )
    return refreshed
