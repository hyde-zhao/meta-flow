"""缺陷生命周期、修复关联与门禁查询（REQ-0018 / INFO-FLOWS §4 / SPEC-FRAMEWORK R6）。

两类 flow：

- ``external``：试运行/用户可见 BUG。状态
  open → triaged → in_fix → fixed → verified → pending_user_close → closed；
  关闭必须有用户显式确认（`--confirmed-by` + `--note`），closed 默认不可见。
- ``verification``：同一子项目实施期验证 BUG。状态
  open → in_fix → fixed → verified → closed；同子项目非修复者 viewer 复验关闭，
  不经过 manager/用户；跨子项目/接口/外部可见/安全/需求级升级 external。

兼容：历史 ``in_progress``/``verifying``/``reopened``/``wontfix`` 状态仍可读，
旧 API（fixed/verifying 直接 close）保留兼容，但新流程优先。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .state import ledger_append, read_current, refresh_current
from .workspace import resolve_contract

SEVERITIES = ("blocker", "critical", "major", "minor", "trivial")
FLOWS = ("external", "verification")
SCOPES = ("same_subproject", "cross_subproject")
EXTERNAL_STATUSES = (
    "open",
    "triaged",
    "in_fix",
    "fixed",
    "verified",
    "pending_user_close",
    "closed",
    "rejected",
    "duplicate",
    "deferred",
)
VERIFICATION_STATUSES = ("open", "in_fix", "fixed", "verified", "closed")
LEGACY_STATUSES = ("in_progress", "verifying", "reopened", "wontfix")
STATUSES = tuple(dict.fromkeys(EXTERNAL_STATUSES + VERIFICATION_STATUSES + LEGACY_STATUSES))
OPEN_STATUSES = {
    "open",
    "triaged",
    "in_fix",
    "fixed",
    "verified",
    "pending_user_close",
    "in_progress",
    "verifying",
    "reopened",
}
CLOSED_STATUSES = {"closed", "rejected", "duplicate", "deferred", "wontfix"}
# MFP-0127：记录/排期/实施三态。triage 是可选字段，不新增 BUG status；
# rejected 复用现有 status=rejected（历史 wontfix 按 rejected 推导）。
TRIAGE_STATES = ("pending", "scheduled", "deferred", "rejected", "implementing")
TRIAGE_DECISIONS = ("fix", "defer", "reject")
# 允许关联修复任务的 triage（pending/deferred/rejected fail-closed）。
TRIAGE_FIX_ALLOWED = {"scheduled", "implementing"}
CONFIRMER_ROLE_WORDS = {
    "manager",
    "designer",
    "worker",
    "maintainer",
    "ai",
    "system",
    "claude",
    "codex",
    "bot",
    "assistant",
}


class BugError(Exception):
    """缺陷操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise BugError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise BugError(f"{path} 顶层必须是映射")
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    data["updated_at"] = _now()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _hot_paths(contract: Path) -> list[Path]:
    """热区：legacy `bugs/`（当前过渡位置）+ 目标 `roadmap/R{n}/bugs/`。"""
    paths = sorted((contract / "bugs").glob("BUG-*.yaml"))
    paths.extend(sorted((contract / "roadmap").glob("*/bugs/BUG-*.yaml")))
    return paths


def _cold_paths(contract: Path) -> list[Path]:
    return sorted((contract / "archive").glob("*/bugs/BUG-*.yaml"))


def _paths(contract: Path, *, include_cold: bool = True) -> list[Path]:
    paths = _hot_paths(contract)
    if include_cold:
        paths.extend(_cold_paths(contract))
    return paths


def _find(contract: Path, bug_id: str) -> tuple[Path, dict[str, Any]]:
    for path in _hot_paths(contract):
        if path.stem == bug_id:
            return path, _load(path)
    for path in _cold_paths(contract):
        if path.stem == bug_id:
            return path, _load(path)
    raise BugError(f"缺陷不存在: {bug_id}")


def _tracked_bug_names(contract: Path) -> set[str]:
    """Include sparse entries and staged deletions, even in a nested contract."""
    root = contract.resolve()
    if not any((base / ".git").exists() or (base / ".git").is_symlink()
               for base in (root, *root.parents)):
        return set()
    env = {k: v for k, v in os.environ.items() if k not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"
    }}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")

    def git(*args: str, missing_ok: bool = False) -> bytes | None:
        try:
            result = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True,
                                    timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BugError("无法核实 Git 中的缺陷编号，已停止新增") from exc
        if missing_ok and result.returncode == 1:
            return None
        if result.returncode:
            raise BugError("无法核实 Git 中的缺陷编号，已停止新增")
        return result.stdout

    paths = ("--", "bugs", "roadmap", "archive")
    index = git("ls-files", "-z", "--cached", *paths)
    head = git("rev-parse", "--quiet", "--verify", "HEAD", missing_ok=True)
    tree = b""
    if head:
        tree = git("ls-tree", "-rz", "--name-only", "HEAD", *paths)
    else:
        # A freshly initialised repository can have a staged index and no commit.
        ref = git("symbolic-ref", "--quiet", "HEAD")
        if git("show-ref", "--verify", "--quiet", ref.decode().strip(), missing_ok=True) is not None:
            raise BugError("无法读取 HEAD，已停止新增")
    return {os.fsdecode(name) for name in (index + tree).split(b"\0")
            if re.fullmatch(rb"(?:(?:roadmap|archive)/[^/]+/)?bugs/BUG-[0-9]+\.yaml", name)}


def _next_id(contract: Path) -> str:
    names = {path.stem for path in _paths(contract)}
    names.update(Path(path).stem for path in _tracked_bug_names(contract))
    numbers = [int(name[4:]) for name in names if name[4:].isdigit()]
    return f"BUG-{max(numbers, default=0) + 1:04d}"


def _create_bug(contract: Path, item: dict[str, Any]) -> str:
    """Publish complete YAML without replacing another writer's allocation."""
    folder = contract / "bugs"
    folder.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        bug_id = item["id"] = _next_id(contract)
        item["updated_at"] = _now()
        with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8",
                                         delete=False) as temp:
            try:
                yaml.safe_dump(item, temp, sort_keys=False, allow_unicode=True)
                temp.close()
                os.link(temp.name, folder / f"{bug_id}.yaml")
                return bug_id
            except FileExistsError:
                continue
            except OSError as exc:
                raise BugError("无法安全创建缺陷文件，未覆盖已有记录") from exc
            finally:
                Path(temp.name).unlink(missing_ok=True)
    raise BugError("缺陷编号分配冲突，请重试")


def _status_allowed(flow: str, status: str) -> bool:
    if flow == "verification":
        return status in VERIFICATION_STATUSES or status in LEGACY_STATUSES
    return status in EXTERNAL_STATUSES or status in LEGACY_STATUSES


def effective_triage(data: dict[str, Any]) -> str | None:
    """BUG 的记录/排期/实施态（MFP-0127 §3.3D）。

    - 有 ``triage`` 字段时以其为准；
    - 缺字段时按 status/fix_task 推导，只读、不写回（避免改写历史审计）；
    - verification flow 是同子项目即时闭环，不受 triage 约束（返回 None）。
    """
    flow = str(data.get("flow") or "external")
    if flow == "verification":
        return None
    triage = str(data.get("triage") or "").strip()
    if triage in TRIAGE_STATES:
        return triage
    status = str(data.get("status") or "")
    if status in {"rejected", "wontfix"}:
        return "rejected"
    if status == "deferred":
        return "deferred"
    if data.get("fix_task"):
        return "implementing" if status in {"in_fix", "fixed"} else "scheduled"
    return "pending"


def _legacy_triage_value(data: dict[str, Any]) -> str:
    """legacy BUG 首次关联任务时补写的值（§3.3C：补写 derived）。"""
    status = str(data.get("status") or "")
    if status in {"in_fix", "fixed"}:
        return "implementing"
    if status in {"rejected", "wontfix"}:
        return "rejected"
    if status == "deferred":
        return "deferred"
    return "scheduled"


def _write_legacy_triage(
    contract: Path, path: Path, data: dict[str, Any], *, reason: str
) -> str:
    """旧 BUG（无 triage 字段）首次关联任务时补写 derived 并写 ledger。"""
    derived = _legacy_triage_value(data)
    previous = effective_triage(data)
    data["triage"] = derived
    data["triage_decided_by"] = "legacy-derived"
    data["triage_decided_at"] = _now()
    _save(path, data)
    ledger_append(
        contract,
        {
            "event": "bug.triaged",
            "bug": str(data.get("id") or path.stem),
            "decision": "derived",
            "triage": derived,
            "previous": previous,
            "reason": reason,
            "by": "legacy-derived",
        },
    )
    return derived


def check_fixes_gate(contract: Path, fixes: list[str]) -> list[str]:
    """``mf task create --fixes`` 的记录态门禁（§3.3C，fail-closed）。

    返回补写 legacy derived 的 warning 列表；pending/deferred/rejected 抛
    ``BugError``（CLI 非零退出）。不存在的 BUG 保持既有行为（不在此处报错）。
    """
    warnings: list[str] = []
    for raw_id in fixes:
        bug_id = str(raw_id or "").strip()
        if not bug_id:
            continue
        try:
            path, data = _find(contract, bug_id)
        except BugError:
            continue
        if str(data.get("flow") or "external") == "verification":
            continue
        if data.get("triage") not in TRIAGE_STATES:
            derived = _write_legacy_triage(
                contract,
                path,
                data,
                reason="task create --fixes legacy 兼容",
            )
            warnings.append(
                f"{bug_id} triage 缺失，已按 legacy 推导补写 triage={derived}（legacy-derived）"
            )
        state = effective_triage(data)
        if state in {"pending", "deferred", "rejected"}:
            hint = "待排期" if state == "pending" else state
            raise BugError(
                f"BUG {bug_id} triage={state}（{hint}）不能创建修复任务；"
                f"先 mf bug triage {bug_id} --decision fix --target <版本> --reason <原因>",
                3,
            )
    return warnings


def fix_task_gate(contract: Path, path: Path, data: dict[str, Any]) -> str | None:
    """``mf bug fix --task`` 的 external 门禁（§3.3B/C）。

    external 要求 triage ∈ {scheduled, implementing}；legacy 自动补写并返回
    warning。verification flow 不受约束（返回 None）。
    """
    if str(data.get("flow") or "external") == "verification":
        return None
    warning: str | None = None
    if data.get("triage") not in TRIAGE_STATES:
        bug_id = str(data.get("id") or path.stem)
        derived = _write_legacy_triage(
            contract, path, data, reason="mf bug fix --task legacy 兼容"
        )
        warning = (
            f"{bug_id} triage 缺失，已按 legacy 推导补写 triage={derived}（legacy-derived）"
        )
    state = effective_triage(data)
    if state not in TRIAGE_FIX_ALLOWED:
        bug_id = str(data.get("id") or path.stem)
        raise BugError(
            f"external BUG {bug_id} triage={state} 不能关联修复任务；"
            f"先 mf bug triage {bug_id} --decision fix --target <版本> --reason <原因>",
            3,
        )
    return warning


def triage_bug(
    project: str | Path,
    bug_id: str,
    *,
    decision: str,
    reason: str,
    target: str | None = None,
    by: str | None = None,
) -> dict[str, Any]:
    """记录/排期/实施分诊（MFP-0127 §3.3B）。

    - fix：pending/deferred→scheduled（deferred 恢复 open，pending→triaged），
      ``--target`` 必填；
    - defer：pending/scheduled→deferred，``--target``/``--reason`` 必填；
    - reject：pending/scheduled/deferred→rejected，要求无 fix_task。
    所有决策要求 fix_task 为空；verification flow 不受 triage 约束。
    """
    contract = resolve_contract(project)
    decision = str(decision or "").strip()
    if decision not in TRIAGE_DECISIONS:
        raise BugError(f"triage decision 只能是 {'|'.join(TRIAGE_DECISIONS)}")
    text = str(reason or "").strip()
    if not text:
        raise BugError("triage 必须提供 --reason", 3)
    path, data = _find(contract, bug_id)
    flow = str(data.get("flow") or "external")
    if flow == "verification":
        raise BugError(
            f"BUG {bug_id} 是 verification flow（同子项目即时修复），不受 triage 约束", 3
        )
    target_text = str(target or "").strip() or None
    if decision in {"fix", "defer"} and not target_text:
        raise BugError("triage --decision fix/defer 必须提供 --target <版本/路标>", 3)
    if decision == "reject" and target_text:
        raise BugError("triage --decision reject 不接受 --target", 3)
    status = str(data.get("status") or "")
    if status in {"closed", "duplicate"}:
        raise BugError(f"BUG {bug_id} 状态 {status} 已关闭，需重新打开后再 triage", 3)
    if data.get("fix_task"):
        raise BugError(
            f"BUG {bug_id} 已关联修复任务 {data.get('fix_task')}；"
            "先处理任务（withdraw/rework）后再 triage",
            3,
        )
    previous = effective_triage(data)
    if decision == "fix":
        if previous not in {"pending", "scheduled", "deferred"}:
            raise BugError(
                f"BUG {bug_id} 当前 triage={previous}，不能 triage fix（仅 pending/scheduled/deferred）",
                3,
            )
        if status not in {"open", "triaged", "deferred"}:
            raise BugError(
                f"BUG {bug_id} 状态 {status} 不能 triage fix；先修正 BUG 状态", 3
            )
        data["triage"] = "scheduled"
        data["triage_target"] = target_text
        data["status"] = "open" if status == "deferred" else "triaged"
    elif decision == "defer":
        if previous == "implementing":
            raise BugError(
                f"BUG {bug_id} 正在实施（implementing），先处理修复任务后再 defer", 3
            )
        if previous == "rejected":
            raise BugError(f"BUG {bug_id} 已 rejected，不能 defer", 3)
        data["triage"] = "deferred"
        data["triage_target"] = target_text
        data["status"] = "deferred"
    else:
        if previous == "rejected":
            raise BugError(f"BUG {bug_id} 已 rejected", 3)
        data["triage"] = "rejected"
        data["triage_target"] = None
        data["status"] = "rejected"
    decider = str(by or "").strip() or "manager"
    data["triage_decided_by"] = decider
    data["triage_decided_at"] = _now()
    _save(path, data)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "bug.triaged",
            "bug": bug_id,
            "decision": decision,
            "triage": data["triage"],
            "previous": previous,
            "target": data.get("triage_target"),
            "reason": text,
            "by": decider,
        },
    )
    return data


def _validate_confirmation(confirmed_by: str | None, note: str | None) -> tuple[str, str]:
    confirmer = str(confirmed_by or "").strip()
    text = str(note or "").strip()
    if not confirmer:
        raise BugError("external BUG 关闭必须提供用户确认人 --confirmed-by", 3)
    if confirmer.lower() in CONFIRMER_ROLE_WORDS:
        raise BugError(
            f"确认人不能是角色/系统身份: {confirmer}；必须是真实用户确认记录", 3
        )
    if not text:
        raise BugError("external BUG 关闭必须提供 --note 用户确认意见", 3)
    return confirmer, text


def _viewer_identity_check(
    data: dict[str, Any],
    viewer: str,
    viewer_session: str | None,
    *,
    action: str,
) -> dict[str, Any]:
    """verification flow viewer 独立性（D2-9）：先比 fix_session，再比身份。

    - fix_session 存在而 viewer_session 缺失 → 拒绝（R7 返工：不得用
      env -u/改名静默绕过；viewer 会话须来自宿主、--viewer-session 或锚点）；
    - fix_session 与 viewer_session 相同 → 拒绝（同会话自验/自关）；
    - 同名但 session 不同 → 允许，返回 cross_session=True（调用方写 ledger）；
    - fix_session 缺失时，同名且无 session 证明 → fail-closed 拒绝；
    - 不同名且无 fix_session → 允许（仍受同子项目/角色门约束）。
    """
    bug_id = str(data.get("id") or "")
    fix_owner = str(data.get("fix_owner") or "").strip()
    fix_session = str(data.get("fix_session") or "").strip()
    viewer_text = str(viewer or "").strip()
    session_text = str(viewer_session or "").strip()
    if not fix_owner:
        raise BugError(
            f"verification BUG {bug_id} 缺少 fix_owner，不能{action}；先 mf bug fix --by", 3
        )
    if fix_session and not session_text:
        raise BugError(
            f"BUG {bug_id} 记录了修复会话 fix_session={fix_session}，"
            f"但 viewer 缺少 session_id，不能{action}（fail-closed）："
            "请在宿主会话运行，或显式提供 --viewer-session（锚点兜底需写 ledger）；"
            "不得用 env -u/变量覆盖移除会话标识",
            3,
        )
    if fix_session and session_text:
        if session_text == fix_session:
            raise BugError(
                f"同一会话不能{action} verification BUG（fix_session="
                f"{fix_session}）；请由另一会话/worker 复验",
                3,
            )
        return {
            "cross_session": viewer_text == fix_owner,
            "fix_owner": fix_owner,
            "fix_session": fix_session,
            "viewer_session": session_text,
        }
    if viewer_text == fix_owner:
        raise BugError(
            f"无法证明 viewer 与修复者 {fix_owner} 不同会话（fix_session/session_id 缺失）；"
            f"verification BUG 不得同名无会话{action}（fail-closed）",
            3,
        )
    return {
        "cross_session": False,
        "fix_owner": fix_owner,
        "fix_session": fix_session or None,
        "viewer_session": session_text or None,
    }


def add_bug(
    project: str | Path,
    title: str,
    *,
    severity: str = "major",
    phase: str | None = None,
    task: str | None = None,
    verification: str | None = None,
    delivery: str | None = None,
    related_reqs: list[str] | None = None,
    environment: str = "",
    steps: str = "",
    expected: str = "",
    actual: str = "",
    evidence: list[str] | None = None,
    flow: str = "external",
    scope: str = "same_subproject",
    subproject: str | None = None,
    found_by: str | None = None,
) -> dict[str, Any]:
    contract = resolve_contract(project)
    if severity not in SEVERITIES:
        raise BugError(f"severity 只能是 {'|'.join(SEVERITIES)}")
    if not title.strip():
        raise BugError("BUG 必须有标题")
    if flow not in FLOWS:
        raise BugError(f"flow 只能是 {'|'.join(FLOWS)}")
    if scope not in SCOPES:
        raise BugError(f"scope 只能是 {'|'.join(SCOPES)}")
    if flow == "verification":
        if not subproject:
            raise BugError("verification BUG 必须指定同一子项目 --subproject")
        if scope != "same_subproject":
            raise BugError("verification BUG 的 scope 必须是 same_subproject（跨项目请升级 external）")
    state = read_current(contract)
    phase = phase or str(state.get("phase") or "P1")
    item = {
        "id": None,
        "title": title.strip(),
        "severity": severity,
        "status": "open",
        "flow": flow,
        "scope": scope,
        "subproject": subproject or delivery,
        "found_by": found_by or ("verification" if flow == "verification" else "manager"),
        "roadmap": str(state.get("roadmap") or "R1"),
        "found_in": {
            "phase": phase,
            "task": task,
            "verification": verification,
        },
        "delivery": delivery,
        "related_reqs": related_reqs or [],
        "environment": environment,
        "steps": steps,
        "expected": expected,
        "actual": actual,
        "evidence": evidence or [],
        # MFP-0127：external BUG 记录态 triage=pending；verification flow 不参与 triage。
        **({"triage": "pending"} if flow == "external" else {}),
        "fix_task": None,
        "fix_owner": None,
        "verified_by": None,
        "closure_type": None,
        "confirmation": None,
        "escalated_from": None,
        "root_cause": None,
        "changed_files": [],
        "regression": [],
        "resolution": None,
        "created_at": _now(),
        "updated_at": _now(),
    }
    bug_id = _create_bug(contract, item)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "bug.recorded",
            "bug": bug_id,
            "flow": flow,
            "severity": severity,
            "subproject": item.get("subproject"),
        },
    )
    return item


def list_bugs(
    project: str | Path,
    *,
    status: str | None = None,
    severity: str | None = None,
    roadmap: str | None = None,
    active_only: bool = False,
    flow: str | None = None,
    subproject: str | None = None,
    include_closed: bool = False,
) -> list[dict[str, Any]]:
    contract = resolve_contract(project)
    items: dict[str, dict[str, Any]] = {}
    for path in _paths(contract, include_cold=include_closed):
        try:
            data = _load(path)
        except BugError:
            continue
        bug_id = str(data.get("id") or path.stem)
        items.setdefault(bug_id, data)
    result = []
    for data in items.values():
        if status and data.get("status") != status:
            continue
        if active_only and data.get("status") not in OPEN_STATUSES:
            continue
        if severity and data.get("severity") != severity:
            continue
        if flow and data.get("flow", "external") != flow:
            continue
        if subproject and data.get("subproject") not in {subproject, None}:
            continue
        if roadmap and data.get("roadmap") not in {None, roadmap}:
            continue
        result.append(data)
    return result


def show_bug(project: str | Path, bug_id: str) -> dict[str, Any]:
    contract = resolve_contract(project)
    _, data = _find(contract, bug_id)
    return data


def bug_packet(project: str | Path, bug_id: str) -> dict[str, Any]:
    """BUG 修复包：只含修复所需最小上下文（DP-CTX-01 §6.3）。

    复现/期望/实际/环境/关联 REQ/SPEC/TASK/修复范围/回归命令/证据/历史；
    不塞完整契约或全代码库。
    """
    contract = resolve_contract(project)
    data = show_bug(project, bug_id)
    fix_tasks = []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            task = _load(path)
        except BugError:
            continue
        if bug_id in [str(item) for item in task.get("fixes") or []] or str(
            task.get("id") or ""
        ) == str(data.get("fix_task") or ""):
            fix_tasks.append(
                {
                    "id": task.get("id"),
                    "status": task.get("status"),
                    "allowed_paths": task.get("allowed_paths") or [],
                    "verify": task.get("verify"),
                    "delivery": task.get("delivery"),
                }
            )
    verify_commands = data.get("verify") or {}
    if not verify_commands and fix_tasks:
        verify_commands = {
            "command": fix_tasks[0].get("verify"),
            "regression": data.get("regression") or [],
        }
    return {
        "bug": bug_id,
        "flow": data.get("flow") or "external",
        "scope": data.get("scope") or "same_subproject",
        "subproject": data.get("subproject") or data.get("delivery"),
        "severity": data.get("severity"),
        "status": data.get("status"),
        "triage": effective_triage(data),
        "triage_target": data.get("triage_target"),
        "roadmap": data.get("roadmap"),
        "reproduction": data.get("reproduction") or data.get("steps"),
        "expected": data.get("expected"),
        "actual": data.get("actual"),
        "environment": data.get("environment"),
        "related": {
            "requirements": data.get("related_reqs") or data.get("requirements") or [],
            "spec": data.get("related_specs") or data.get("spec") or [],
            "tasks": [item["id"] for item in fix_tasks],
        },
        "fix_scope": {
            "allowed_paths": fix_tasks[0]["allowed_paths"] if fix_tasks else [],
            "fix_task": data.get("fix_task"),
            "fix_owner": data.get("fix_owner"),
        },
        "verify": verify_commands,
        "attempts": data.get("attempts") or [],
        "history": data.get("history") or [],
        "note": "最小上下文：缺信息用 mf context expand --reason packet_missing；仍缺 BLOCKED",
    }


def linked_bug_ids(contract: Path, delivery: str | None = None) -> set[str]:
    """活动任务（in_progress）关联的 BUG：fixes + inputs.bugs（MFP-0024）。"""
    ids: set[str] = set()
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            data = _load(path)
        except BugError:
            continue
        if data.get("status") != "in_progress":
            continue
        if delivery and data.get("delivery") and data.get("delivery") != delivery:
            continue
        ids.update(str(item) for item in data.get("fixes") or [] if item)
        inputs = data.get("inputs") or {}
        for item in inputs.get("bugs") or []:
            ids.add(str(item))
    return ids


def update_bug(
    project: str | Path,
    bug_id: str,
    *,
    status: str | None = None,
    severity: str | None = None,
    fix_task: str | None = None,
    root_cause: str | None = None,
    resolution: str | None = None,
    fix_owner: str | None = None,
    fix_session: str | None = None,
) -> dict[str, Any]:
    contract = resolve_contract(project)
    path, data = _find(contract, bug_id)
    flow = str(data.get("flow") or "external")
    fix_warning: str | None = None
    if status is not None:
        if status not in STATUSES:
            raise BugError(f"status 只能是 {'|'.join(STATUSES)}")
        if not _status_allowed(flow, status):
            raise BugError(f"{flow} flow 不允许状态 {status}")
        data["status"] = status
    if severity is not None:
        if severity not in SEVERITIES:
            raise BugError(f"severity 只能是 {'|'.join(SEVERITIES)}")
        data["severity"] = severity
    if fix_task is not None:
        # MFP-0127 §3.3B/C：external 关联修复任务要求 triage ∈ {scheduled, implementing}；
        # legacy（无 triage 字段）先补写 derived 再放行；关联后进入 implementing。
        fix_warning = fix_task_gate(contract, path, data)
        data["fix_task"] = fix_task
        if str(data.get("flow") or "external") != "verification" and data.get(
            "triage"
        ) in TRIAGE_STATES:
            data["triage"] = "implementing"
    if fix_owner is not None:
        data["fix_owner"] = fix_owner
    if fix_session is not None:
        data["fix_session"] = fix_session
    if root_cause is not None:
        data["root_cause"] = root_cause
    if resolution is not None:
        data["resolution"] = resolution
    _save(path, data)
    refresh_current(contract)
    ledger_append(contract, {"event": "bug.update", "bug": bug_id, "status": data.get("status")})
    result = dict(data)
    if fix_warning:
        result["triage_warning"] = fix_warning
    return result


def _recorded_sessions(contract: Path) -> set[str]:
    """0148：契约中记录过的任务/ledger 会话集合。

    合法来源：任务 lease/implemented/reviewed session、heartbeat.json、
    state/ledger.ndjson 的 session_id。供 host/锚点 viewer 会话真实性校验。
    """
    sessions: set[str] = set()
    for path in sorted(
        (contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")
    ):
        try:
            data = _load(path)
        except BugError:
            continue
        for field in ("implemented_session_id", "reviewed_session_id"):
            value = str(data.get(field) or "").strip()
            if value:
                sessions.add(value)
        lease = data.get("lease")
        if isinstance(lease, dict):
            value = str(lease.get("session_id") or "").strip()
            if value:
                sessions.add(value)
        heartbeat = path.parent / "heartbeat.json"
        if heartbeat.is_file():
            try:
                payload = json.loads(heartbeat.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                value = str(payload.get("session_id") or "").strip()
                if value:
                    sessions.add(value)
    ledger = contract / "state" / "ledger.ndjson"
    if ledger.is_file():
        try:
            lines = ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                value = str(event.get("session_id") or "").strip()
                if value:
                    sessions.add(value)
    return sessions


def known_session(contract: Path, session: str) -> bool:
    """0148：session 是否出现在任务 lease/heartbeat/实现评审记录或 ledger。

    ``--viewer-session`` 只能指向真实发生过的任务会话，防止用伪造字符串
    绕过 fix_session/viewer 同一会话校验（fail-closed）。
    """
    text = str(session or "").strip()
    if not text:
        return False
    return text in _recorded_sessions(contract)


def has_recorded_sessions(contract: Path) -> bool:
    """契约中是否记录过任何任务/ledger 会话（host/锚点校验的可比较基线）。

    无任何会话记录的 legacy/直接 CLI 场景无法与任务会话比对，调用方可保留
    纯解析兼容；一旦存在任一会话记录，未记录会话即 fail-closed。
    """
    return bool(_recorded_sessions(contract))


def mark_fixed(
    contract: Path,
    bug_id: str,
    task_id: str,
    *,
    fix_owner: str | None = None,
    fix_session: str | None = None,
) -> dict[str, Any] | None:
    """fix 任务验收后把关联 BUG 推进到 fixed，并写 fix_owner/fix_session。

    0138：归属来自任务提交记录（implemented_by / implemented_session_id），
    viewer 复验关闭依赖 fix_owner/fix_session；缺失时调用方不得自动调用。
    """
    try:
        path, data = _find(contract, bug_id)
    except BugError:
        return None
    if data.get("status") in OPEN_STATUSES:
        data["status"] = "fixed"
        data["fix_task"] = task_id
        if fix_owner:
            data["fix_owner"] = fix_owner
        if fix_session:
            data["fix_session"] = fix_session
        _save(path, data)
        refresh_current(contract)
        ledger_append(
            contract,
            {
                "event": "bug.fixed",
                "bug": bug_id,
                "task": task_id,
                "fix_owner": data.get("fix_owner"),
                "fix_session": data.get("fix_session"),
            },
        )
    return data


def verify_bug(
    project: str | Path,
    bug_id: str,
    *,
    by: str,
    evidence: list[str] | None = None,
    subproject: str | None = None,
    viewer_session: str | None = None,
    viewer_session_source: str | None = None,
) -> dict[str, Any]:
    """独立验证：external → pending_user_close；verification → verified。

    verification flow 必须有 fix_owner；viewer 不得等于修复者，且同一宿主会话
    （fix_session == viewer_session）不能自验（R0 会话绑定，残余风险见 dev-record）。
    """
    contract = resolve_contract(project)
    path, data = _find(contract, bug_id)
    flow = str(data.get("flow") or "external")
    if data.get("status") not in {"fixed", "verifying", "in_progress"}:
        raise BugError(f"BUG {bug_id} 当前状态 {data.get('status')} 不能验证；先 fixed")
    viewer = str(by or "").strip()
    if not viewer:
        raise BugError("验证必须提供验证者 --by", 3)
    if flow == "verification":
        identity = _viewer_identity_check(
            data, viewer, viewer_session, action="复验"
        )
        if identity.get("cross_session"):
            ledger_append(
                contract,
                {
                    "event": "bug.verify.cross_session",
                    "bug": bug_id,
                    "action": "verify",
                    "fix_owner": identity.get("fix_owner"),
                    "fix_session": identity.get("fix_session"),
                    "viewer": viewer,
                    "viewer_session": identity.get("viewer_session"),
                    "viewer_session_source": viewer_session_source,
                },
            )
        data["fix_session"] = identity.get("fix_session")
        if subproject and data.get("subproject") and str(data["subproject"]) != subproject:
            raise BugError(
                f"verification BUG 只能由同子项目 viewer 验证: {data.get('subproject')}", 3
            )
        data["status"] = "verified"
        data["verify_session"] = viewer_session
    else:
        data["status"] = "pending_user_close"
    data["verified_by"] = viewer
    if evidence:
        data.setdefault("verification_evidence", []).extend(evidence)
    _save(path, data)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "bug.verified",
            "bug": bug_id,
            "by": viewer,
            "flow": flow,
            "fix_owner": data.get("fix_owner"),
            "fix_session": data.get("fix_session"),
            "viewer_session": data.get("verify_session"),
            "viewer_session_source": viewer_session_source,
        },
    )
    return data


def escalate_bug(
    project: str | Path, bug_id: str, *, reason: str, escalated_by: str = "worker"
) -> dict[str, Any]:
    """verification BUG 跨子项目/接口/外部可见/安全/需求级 → 升级 external。"""
    contract = resolve_contract(project)
    path, data = _find(contract, bug_id)
    if data.get("flow") != "verification":
        raise BugError(f"BUG {bug_id} 不是 verification flow，无需升级")
    if not str(reason or "").strip():
        raise BugError("升级 external 必须提供 --reason")
    data["escalated_from"] = "verification"
    data["flow"] = "external"
    data["scope"] = "cross_subproject"
    data["status"] = "triaged"
    data["escalation"] = {
        "reason": reason,
        "by": escalated_by,
        "at": _now(),
    }
    _save(path, data)
    refresh_current(contract)
    ledger_append(
        contract,
        {"event": "bug.escalated", "bug": bug_id, "reason": reason, "by": escalated_by},
    )
    return data


def close_bug(
    project: str | Path,
    bug_id: str,
    *,
    verification: str,
    resolution: str | None = None,
    confirmed_by: str | None = None,
    note: str | None = None,
    by: str | None = None,
    evidence: list[str] | None = None,
    subproject: str | None = None,
    viewer_session: str | None = None,
    viewer_session_source: str | None = None,
) -> dict[str, Any]:
    """关闭 BUG（两层门禁）。

    - external（新 schema，含 flow 字段）：仅 ``pending_user_close`` 可关，必须有
      用户确认人/意见；T038 前的历史 BUG（无 flow 字段）保留 fixed/verifying 兼容。
    - verification：必须由同子项目非修复者 viewer 关闭（closure_type=viewer），
      fix_owner 必须存在，同一会话不能自验自关。
    """
    contract = resolve_contract(project)
    path, data = _find(contract, bug_id)
    flow = str(data.get("flow") or "external")
    legacy_schema = "flow" not in data
    if data.get("status") == "closed":
        raise BugError(f"BUG {bug_id} 已关闭")
    if not str(verification or "").strip():
        raise BugError("关闭 BUG 必须提供验证证据/说明")
    status = str(data.get("status") or "")
    if flow == "verification":
        viewer = str(by or "").strip()
        if status != "verified":
            raise BugError(f"verification BUG {bug_id} 当前状态 {status} 不能关闭；先 verified", 3)
        if not viewer:
            raise BugError("verification BUG 关闭必须提供 viewer --by", 3)
        identity = _viewer_identity_check(
            data, viewer, viewer_session, action="关闭"
        )
        if identity.get("cross_session"):
            ledger_append(
                contract,
                {
                    "event": "bug.verify.cross_session",
                    "bug": bug_id,
                    "action": "close",
                    "fix_owner": identity.get("fix_owner"),
                    "fix_session": identity.get("fix_session"),
                    "viewer": viewer,
                    "viewer_session": identity.get("viewer_session"),
                    "viewer_session_source": viewer_session_source,
                },
            )
        if subproject and data.get("subproject") and str(data["subproject"]) != subproject:
            raise BugError(
                f"verification BUG 只能由同子项目 viewer 关闭: {data.get('subproject')}", 3
            )
        data["closure_type"] = "viewer"
        data["closed_by"] = viewer
        data["verified_by"] = data.get("verified_by") or viewer
        data["close_session"] = viewer_session
        if evidence:
            data.setdefault("verification_evidence", []).extend(evidence)
        confirmation = None
    else:
        if status == "pending_user_close":
            confirmer, confirmation_note = _validate_confirmation(confirmed_by, note)
            confirmation = {
                "confirmed_by": confirmer,
                "confirmed_at": _now(),
                "note": confirmation_note,
            }
            data["closure_type"] = "manager_user"
        elif legacy_schema and status in {"fixed", "verifying"}:
            # 仅 T038 前的历史 BUG（无 flow 字段）保留旧关闭路径。
            confirmation = None
            data["closure_type"] = "manager_user"
            data["legacy_close"] = True
        else:
            raise BugError(
                f"external BUG {bug_id} 当前状态 {status} 不能关闭；"
                "新 schema 必须 verified → pending_user_close 后由用户确认",
                3,
            )
        data["closed_by"] = "manager"
    data["status"] = "closed"
    data["resolution"] = resolution or data.get("resolution") or "修复并通过验证"
    data["closed_at"] = _now()
    data["close_verification"] = verification
    data["confirmation"] = confirmation
    _save(path, data)
    refresh_current(contract)
    ledger_append(
        contract,
        {
            "event": "bug.closed",
            "bug": bug_id,
            "flow": flow,
            "closure_type": data.get("closure_type"),
            "confirmed_by": (confirmation or {}).get("confirmed_by"),
            "fix_owner": data.get("fix_owner"),
            "fix_session": data.get("fix_session"),
            "viewer_session": data.get("close_session"),
            "viewer_session_source": viewer_session_source,
        },
    )
    return data


def audit_bugs(contract: Path) -> list[str]:
    """状态一致性审计：直接改状态/绕过 CLI 的痕迹（N5）。"""
    issues: list[str] = []
    for path in _paths(contract, include_cold=True):
        try:
            data = _load(path)
        except BugError as exc:
            issues.append(f"{path.name}: {exc}")
            continue
        bug_id = str(data.get("id") or path.stem)
        flow = str(data.get("flow") or "external")
        status = str(data.get("status") or "")
        if status not in STATUSES:
            issues.append(f"{bug_id} 非法状态: {status}")
        if not _status_allowed(flow, status):
            issues.append(f"{bug_id} 状态 {status} 与 flow={flow} 不匹配")
        # MFP-0127 §3.3D/E：triage 合法性、legacy 推导只读报告、记录态与任务矛盾。
        triage_raw = str(data.get("triage") or "").strip()
        if triage_raw and triage_raw not in TRIAGE_STATES:
            issues.append(f"{bug_id} 非法 triage: {triage_raw}")
        derived_triage = effective_triage(data)
        if not triage_raw and flow == "external":
            issues.append(
                f"{bug_id} triage 缺失（derived: {derived_triage}）；"
                "请复核后 mf bug triage（不自动迁移）"
            )
        elif triage_raw == "pending" and data.get("fix_task"):
            issues.append(
                f"{bug_id} 记录态 triage=pending 但已关联修复任务 "
                f"{data.get('fix_task')}；需补排期记录"
            )
        if status == "closed":
            legacy_schema = "flow" not in data
            if flow == "external" and not legacy_schema:
                if data.get("legacy_close"):
                    issues.append(
                        f"{bug_id} 新 schema external closed 不得走 legacy 兼容路径"
                    )
                if not data.get("confirmation"):
                    issues.append(f"{bug_id} external closed 缺少用户确认记录")
            if flow == "verification" and (
                data.get("closure_type") != "viewer" or not data.get("verified_by")
            ):
                issues.append(f"{bug_id} verification closed 缺少 viewer 复验记录")
    return issues


def open_blockers(project: str | Path) -> list[dict[str, Any]]:
    return [
        bug
        for bug in list_bugs(project, include_closed=False)
        if bug.get("status") in OPEN_STATUSES and bug.get("severity") in {"blocker", "critical"}
    ]


def summary(project: str | Path) -> dict[str, Any]:
    items = list_bugs(project)
    counts: dict[str, int] = {}
    for item in items:
        key = str(item.get("severity"))
        counts[key] = counts.get(key, 0) + 1
    return {
        "open": [bug.get("id") for bug in items if bug.get("status") in OPEN_STATUSES],
        "by_severity": counts,
        "total": len(items),
    }
