"""WIDP（工作项交付管线）：SPM/SP、TASK spec_package 与 SP→IT 派发校验。

术语（CHG-0013/DP-R2-01 §16，Set A）：

- WI：工作项；RP：需求包；DP：设计包；SPM：DP front matter 的
  ``spec_packages``（规格包映射）；SP：规格包（按子项目 × 模块）；
  IT：实施任务（TASK.yaml ``spec_package``）。

规则（DP-R2-01 §8.6/§13.5/§16.7）：

- 一个 SP 只能属于一个子项目；多子项目必须拆多 SP；
- IT 创建/派发必须引用 accepted SP（未 accepted/不存在拒绝）；
- P2 退出要求 SPM 中全部 SP accepted；R2 过渡允许 manager 人工
  ``spec_acceptance: {mode: manual, accepted_by, accepted_at}``；
  工具强制校验从 R3 生效；
- P2 为空 → P3 必须为空；
- P2 退出冻结 SPM；P2 后新增/变更 SP 需 CHG 重新基线；
- 任务数 = SP 数 + release 任务（+ 独立设计任务）。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

SP_ID_RE = re.compile(r"^SP-[0-9]{2,}$")
SP_STATUSES = (
    "draft",
    "accepted",
    "rejected",
    "dispatched",
    "implemented",
    "verified",
    "released",
)
# 可派发 IT 的 SP 状态：accepted 之后允许进入下游生命周期。
DISPATCH_STATUSES = frozenset(
    {"accepted", "dispatched", "implemented", "verified", "released"}
)
# IT（实施任务）类型；design/review 不引用 SP，release task 单独计数。
IT_KINDS = frozenset({"implement", "fix", "verify"})
IT_PHASES = frozenset({"P3", "P4", "P5"})
ACTIVE_STATUSES = frozenset(
    {"draft", "ready", "in_progress", "submitted", "blocked", "rework", "rejected"}
)
SPM_FILE = "SPM.yaml"
# DP-R2-01 §16.5 任务数矩阵（单测/E2E 输入）。
TASK_COUNT_MATRIX = (
    {
        "id": "p4-same-module-3wi",
        "phase": "P4",
        "description": "P4：3 个小 WI，同子项目同模块，无需设计",
        "spec_packages": 1,
        "design_tasks": 0,
        "release_tasks": 1,
        "total": 2,
    },
    {
        "id": "p4-multi-module-3wi",
        "phase": "P4",
        "description": "P4：3 个小 WI，同子项目不同模块",
        "spec_packages": 3,
        "design_tasks": 0,
        "release_tasks": 1,
        "total": 4,
        "total_range": (3, 5),
    },
    {
        "id": "p4-two-subprojects-3wi",
        "phase": "P4",
        "description": "P4：3 个小 WI，2 个子项目",
        "spec_packages": 2,
        "design_tasks": 0,
        "release_tasks": 1,
        "total": 3,
        "total_range": (3, "3+"),
    },
    {
        "id": "r-level-same-module-3wi",
        "phase": "P3",
        "description": "R 级：3 个小 WI，同子项目同模块",
        "spec_packages": 1,
        "design_tasks": 1,
        "release_tasks": 1,
        "total": 3,
    },
    {
        "id": "r-level-multi-subproject",
        "phase": "P3",
        "description": "R 级：多子项目/模块",
        "spec_packages": 4,
        "design_tasks": 1,
        "release_tasks": 1,
        "total": 6,
        "total_range": ("N+2",),
    },
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def roadmap_number(roadmap_id: str) -> int | None:
    match = re.fullmatch(r"R(\d+)", str(roadmap_id or ""))
    return int(match.group(1)) if match else None


def enforcement_active(roadmap_id: str) -> bool:
    """P2 退出 SP 验收的强制校验：R2 过渡人工验收，R3+ 工具强制。"""
    number = roadmap_number(roadmap_id)
    return number is not None and number >= 3


def structured_roadmap(contract: Path, roadmap_id: str) -> bool:
    """R2+（lifecycle=p1-p6）；R0/R1 legacy 不做 WIDP 强制。"""
    from .roadmap import is_p1_p6

    try:
        return bool(roadmap_id) and is_p1_p6(contract, roadmap_id)
    except Exception:  # pragma: no cover - 防御性：损坏数据按 legacy 处理
        return False


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _design_dir(contract: Path, roadmap_id: str) -> Path:
    return contract / "roadmap" / roadmap_id / "phases" / "P2" / "design"


def design_meta_list(
    contract: Path, roadmap_id: str, *, accepted_only: bool = False
) -> list[tuple[Path, dict[str, Any]]]:
    """读取本 R 的 DP front matter（设计包解析失败跳过，由 design 模块报错）。"""
    from . import design as design_module

    items: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(_design_dir(contract, roadmap_id).glob("DP-*.md")):
        try:
            meta = design_module.read_design(path)
        except Exception:
            continue
        if str(meta.get("roadmap") or roadmap_id) != roadmap_id:
            continue
        if accepted_only and meta.get("status") != "accepted":
            continue
        items.append((path, meta))
    return items


def spec_packages(meta: dict[str, Any]) -> list[dict[str, Any]]:
    raw = meta.get("spec_packages")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def validate_spec_packages(meta: dict[str, Any]) -> list[str]:
    """校验 DP front matter SPM（spec_packages）结构与映射。"""
    raw = meta.get("spec_packages")
    pipeline = str(meta.get("pipeline") or "").upper()
    if raw is None:
        if pipeline == "WIDP":
            return ["WIDP 设计包必须提供 spec_packages（SPM）"]
        return []
    if not isinstance(raw, list) or not raw:
        return ["spec_packages 必须是非空列表"]
    dp_work_items = {
        str(item)
        for item in (meta.get("requirements") or []) + (meta.get("mfps") or [])
        if str(item).strip()
    }
    errors: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            errors.append(f"spec_packages[{index}] 必须是映射")
            continue
        sp_id = str(entry.get("id") or "").strip()
        label = sp_id or f"spec_packages[{index}]"
        if not SP_ID_RE.fullmatch(sp_id):
            errors.append(f"{label}: id 必须形如 SP-01（两位以上序号）")
        elif sp_id in seen:
            errors.append(f"重复 SP id: {sp_id}")
        seen.add(sp_id)
        subproject = entry.get("subproject")
        if isinstance(subproject, (list, tuple, dict)):
            errors.append(
                f"{label}: subproject 必须是单个子项目（一个 SP 只能属于一个子项目，"
                "多子项目必须拆多 SP）"
            )
        elif not str(subproject or "").strip():
            errors.append(f"{label}: 缺少 subproject")
        modules = _string_list(entry.get("modules"))
        if not modules:
            errors.append(f"{label}: modules 不能为空")
        work_items = _string_list(entry.get("work_items"))
        if not work_items:
            errors.append(f"{label}: work_items 不能为空")
        if dp_work_items:
            unknown = [item for item in work_items if item not in dp_work_items]
            if unknown:
                errors.append(
                    f"{label}: work_items 引用未在 DP 声明的 WI: {', '.join(unknown)}"
                )
        if not _string_list(entry.get("specs")):
            errors.append(f"{label}: specs 不能为空（每条 SP 至少映射一个 SPEC）")
        if not _string_list(entry.get("acceptance")):
            errors.append(f"{label}: acceptance 不能为空")
        status = str(entry.get("status") or "draft")
        if status not in SP_STATUSES:
            errors.append(
                f"{label}: status 非法 {status}（允许 {'|'.join(SP_STATUSES)}）"
            )
        for optional in ("interfaces", "dependencies", "tasks"):
            value = entry.get(optional)
            if value is not None and not isinstance(value, list):
                errors.append(f"{label}: {optional} 必须是列表")
    return errors


def collect_spec_packages(
    contract: Path, roadmap_id: str, *, accepted_designs_only: bool = True
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """合并本 R 全部 DP 的 SP；重复 id 视为错误（SPM 无孤儿/无重复）。"""
    packages: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for path, meta in design_meta_list(
        contract, roadmap_id, accepted_only=accepted_designs_only
    ):
        for entry in spec_packages(meta):
            sp_id = str(entry.get("id") or "").strip()
            if not sp_id:
                continue
            if sp_id in packages:
                errors.append(
                    f"SP {sp_id} 在多个设计包重复定义: "
                    f"{packages[sp_id]['_design']} / {path.name}"
                )
                continue
            record = dict(entry)
            record["_design"] = path.name
            record["_design_status"] = meta.get("status")
            packages[sp_id] = record
    return packages, errors


def _normalized_identity(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(entry.get("id") or ""),
        "subproject": str(entry.get("subproject") or ""),
        "modules": sorted(_string_list(entry.get("modules"))),
        "work_items": sorted(_string_list(entry.get("work_items"))),
        "specs": sorted(_string_list(entry.get("specs"))),
        "acceptance": sorted(_string_list(entry.get("acceptance"))),
    }


def spm_digest(packages: list[dict[str, Any]]) -> str:
    payload = json.dumps(
        [_normalized_identity(item) for item in packages],
        ensure_ascii=False,
        sort_keys=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def spm_path(contract: Path, roadmap_id: str) -> Path:
    return contract / "roadmap" / roadmap_id / "phases" / "P2" / SPM_FILE


def freeze_spm(
    contract: Path,
    roadmap_id: str,
    packages: dict[str, dict[str, Any]] | None = None,
) -> Path | None:
    """P2 退出冻结 SPM；无 SP 时不写文件（空 P2 由 --empty 表达）。"""
    if packages is None:
        packages, _errors = collect_spec_packages(contract, roadmap_id)
    if not packages:
        return None
    entries = []
    for sp_id in sorted(packages):
        entry = packages[sp_id]
        entries.append(
            {
                "id": sp_id,
                **{
                    key: entry.get(key)
                    for key in _normalized_identity(entry)
                    if key != "id"
                },
                "status": str(entry.get("status") or "draft"),
            }
        )
    payload = {
        "schema": 1,
        "roadmap": roadmap_id,
        "frozen_at": _now(),
        "digest": spm_digest(entries),
        "spec_packages": entries,
    }
    path = spm_path(contract, roadmap_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def load_frozen_spm(contract: Path, roadmap_id: str) -> dict[str, Any] | None:
    path = spm_path(contract, roadmap_id)
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError):
        return None
    return data if isinstance(data, dict) else None


def validate_p2_exit(contract: Path, roadmap_id: str) -> dict[str, Any]:
    """P2 退出：SPM 全部 SP accepted；R2 过渡按 manager 人工验收记录。"""
    result: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "spec_packages": {},
        "manual": False,
    }
    designs = design_meta_list(contract, roadmap_id)
    accepted = [(path, meta) for path, meta in designs if meta.get("status") == "accepted"]
    enforced = enforcement_active(roadmap_id)
    if not accepted:
        message = "P2 退出需要至少一个 accepted 设计包（DP spec_packages/SPM）"
        (result["errors"] if enforced else result["warnings"]).append(message)
        return result
    structural: list[str] = []
    for path, meta in accepted:
        structural.extend(f"{path.name}: {error}" for error in validate_spec_packages(meta))
    packages, duplicates = collect_spec_packages(contract, roadmap_id)
    structural.extend(duplicates)
    if not packages:
        structural.append("P2 退出需要 SPM 中至少一个 SP")
    manual_meta: dict[str, Any] = {}
    for _path, meta in accepted:
        candidate = meta.get("spec_acceptance")
        if isinstance(candidate, dict):
            manual_meta = candidate
            break
    if (
        str(manual_meta.get("mode") or "") == "manual"
        and str(manual_meta.get("accepted_by") or "").strip()
    ):
        result["manual"] = True
    rejected = sorted(
        sp_id
        for sp_id, package in packages.items()
        if str(package.get("status") or "draft") == "rejected"
    )
    if rejected:
        result["errors"].append(
            "P2 退出不得包含 rejected SP: " + ", ".join(rejected)
        )
    pending = sorted(
        sp_id
        for sp_id, package in packages.items()
        if str(package.get("status") or "draft") not in {"accepted", "rejected"}
    )
    if pending:
        message = (
            "P2 退出要求 SPM 中全部 SP accepted；未 accepted: "
            + ", ".join(pending)
        )
        if enforced:
            result["errors"].append(message)
        elif result["manual"]:
            result["warnings"].append(
                "R2 过渡：" + message + f"（manager 人工验收 {manual_meta.get('accepted_by')}）"
            )
        else:
            result["errors"].append(
                message
                + "；R2 过渡需在 DP front matter 记录 "
                "spec_acceptance: {mode: manual, accepted_by, accepted_at}"
            )
    result["errors"].extend(structural)
    result["spec_packages"] = packages
    return result


def dispatch_issues(
    contract: Path,
    task: dict[str, Any],
    *,
    require_missing: bool = True,
) -> dict[str, list[str]]:
    """IT 引用 SP 的派发校验；返回 errors/warnings（不抛异常）。"""
    result: dict[str, list[str]] = {"errors": [], "warnings": []}
    kind = str(task.get("kind") or "")
    if kind in {"design", "review"} or kind not in IT_KINDS:
        return result
    roadmap_id = str(task.get("roadmap") or "")
    if not roadmap_id or not structured_roadmap(contract, roadmap_id):
        return result
    if task.get("release_version"):
        # release task 独立计数，不要求 spec_package（DP-R2-01 §16.5）。
        return result
    if str(task.get("phase") or "") not in IT_PHASES:
        return result
    raw = task.get("spec_package")
    if isinstance(raw, (list, tuple, dict)):
        result["errors"].append(
            "spec_package 必须是单个 SP id 字符串（一个 IT 只引用一个 SP）"
        )
        return result
    sp_id = str(raw or "").strip()
    if not sp_id:
        message = "IT 必须引用 accepted SP（TASK.yaml spec_package: SP-xx）"
        (result["errors"] if require_missing else result["warnings"]).append(message)
        return result
    if not SP_ID_RE.fullmatch(sp_id):
        result["errors"].append(f"spec_package 非法: {sp_id}；应形如 SP-01")
        return result
    packages, duplicates = collect_spec_packages(contract, roadmap_id)
    result["errors"].extend(duplicates)
    package = packages.get(sp_id)
    if package is None:
        result["errors"].append(
            f"spec_package {sp_id} 未找到 accepted SP（DP spec_packages/SPM）"
        )
        return result
    status = str(package.get("status") or "draft")
    if status not in DISPATCH_STATUSES:
        result["errors"].append(
            f"SP {sp_id} status={status}；未 accepted SP 不得派发 IT"
        )
    subproject = str(package.get("subproject") or "")
    delivery = str(task.get("delivery") or "")
    if delivery and subproject and subproject != delivery:
        result["errors"].append(
            f"SP {sp_id} 属于子项目 {subproject}，与任务 delivery={delivery} 不一致"
        )
    frozen = load_frozen_spm(contract, roadmap_id)
    if frozen:
        frozen_map = {
            str(item.get("id")): item
            for item in frozen.get("spec_packages") or []
            if isinstance(item, dict)
        }
        if sp_id not in frozen_map:
            result["errors"].append(
                f"SP {sp_id} 在 P2 SPM 冻结后新增；需 CHG 重新基线后再派发"
            )
        elif _normalized_identity(frozen_map[sp_id]) != _normalized_identity(package):
            result["errors"].append(
                f"SP {sp_id} 在 P2 SPM 冻结后变更范围；需 CHG 重新基线后再派发"
            )
    return result


def same_sp_package_usage(contract: Path, task: dict[str, Any]) -> list[str]:
    """1 SP = 1 IT 默认：返回同 R 其他未取消任务复用同一 SP 的提示。"""
    sp_id = str(task.get("spec_package") or "").strip()
    roadmap_id = str(task.get("roadmap") or "")
    task_id = str(task.get("id") or "")
    if not sp_id or not roadmap_id:
        return []
    hits: list[str] = []
    for path in sorted(
        (contract / "roadmap" / roadmap_id).glob("phases/*/tasks/T*/TASK.yaml")
    ):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("id") or "") == task_id:
            continue
        if str(data.get("status") or "") == "cancelled":
            continue
        if str(data.get("spec_package") or "").strip() == sp_id:
            hits.append(str(data.get("id") or path.parent.name))
    return sorted(hits)


def expected_task_count(
    spec_packages: int,
    *,
    design_tasks: int = 0,
    release_tasks: int = 1,
) -> dict[str, int]:
    """任务数 = SP 数 + release 任务（+ 独立设计任务）。"""
    if (
        not isinstance(spec_packages, int)
        or not isinstance(design_tasks, int)
        or not isinstance(release_tasks, int)
        or spec_packages < 0
        or design_tasks < 0
        or release_tasks < 0
    ):
        raise ValueError("spec_packages/design_tasks/release_tasks 必须是非负整数")
    return {
        "spec_packages": spec_packages,
        "it_tasks": spec_packages,
        "design_tasks": design_tasks,
        "release_tasks": release_tasks,
        "total": spec_packages + design_tasks + release_tasks,
    }


def p2_empty_p3_consistency(contract: Path, roadmap_id: str) -> list[str]:
    """P2 为空 → P3 必须为空（按 state.phase_history / last_phase_gate）。"""
    from .state import read_current

    state = read_current(contract)
    if str(state.get("roadmap") or "") != roadmap_id:
        return []
    gate = state.get("last_phase_gate") or {}
    p2_empty = gate.get("phase") == "P2" and bool(gate.get("empty"))
    if not p2_empty:
        return []
    issues: list[str] = []
    history = state.get("phase_history") or []
    p3_entries = [
        item
        for item in history
        if isinstance(item, dict) and item.get("phase") == "P3"
    ]
    if str(state.get("phase") or "") == "P3" and not bool(state.get("phase_empty")):
        issues.append("P2 为空阶段，P3 必须为空（mf phase enter P3 --empty）")
    elif p3_entries and not all(bool(item.get("empty")) for item in p3_entries):
        issues.append("P2 为空阶段，P3 必须为空（阶段历史出现非空 P3）")
    tasks = list(
        (contract / "roadmap" / roadmap_id / "phases" / "P3" / "tasks").glob(
            "T*/TASK.yaml"
        )
    )
    if tasks:
        issues.append(f"P2 为空阶段，P3 不得建任务（发现 {len(tasks)} 个任务）")
    return issues


def check(contract: Path, roadmap_id: str) -> list[str]:
    """docmodel/doctor 非阻断检查（WIDP 结构与派发一致性）。"""
    if not structured_roadmap(contract, roadmap_id):
        return []
    issues: list[str] = []
    for path, meta in design_meta_list(contract, roadmap_id):
        if meta.get("status") == "accepted":
            issues.extend(
                f"WIDP {path.name}: {error}"
                for error in validate_spec_packages(meta)
            )
        elif str(meta.get("pipeline") or "").upper() == "WIDP":
            issues.extend(
                f"WIDP {path.name}: {error}"
                for error in validate_spec_packages(meta)
            )
    packages, duplicates = collect_spec_packages(contract, roadmap_id)
    issues.extend(f"WIDP SPM: {error}" for error in duplicates)
    number = roadmap_number(roadmap_id)
    from .state import read_current

    state = read_current(contract)
    for path in sorted(
        (contract / "roadmap" / roadmap_id).glob("phases/*/tasks/T*/TASK.yaml")
    ):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError):
            continue
        if not isinstance(data, dict) or data.get("kind") in {"design", "review"}:
            continue
        task_id = str(data.get("id") or path.parent.name)
        spec_package = str(data.get("spec_package") or "").strip()
        if spec_package:
            result = dispatch_issues(contract, data, require_missing=False)
            issues.extend(f"WIDP {task_id}: {error}" for error in result["errors"])
        elif (
            number is not None
            and number >= 3
            and str(data.get("status") or "") in ACTIVE_STATUSES
            and data.get("kind") in IT_KINDS
            and str(data.get("phase") or "") in IT_PHASES
            and not data.get("release_version")
        ):
            issues.append(
                f"WIDP {task_id}: IT 必须引用 accepted SP（spec_package）"
            )
    if str(state.get("roadmap") or "") == roadmap_id:
        issues.extend(p2_empty_p3_consistency(contract, roadmap_id))
    return issues
