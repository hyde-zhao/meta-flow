"""分层验证记录与版本冻结。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from . import bug, superseded
from .state import ledger_append, read_current, refresh_current, write_current
from .workspace import resolve_contract

LAYERS = ("implementation", "design", "requirement")
RESULTS = ("PASS", "PASS_WITH_RISK", "FAIL", "BLOCKED")
RELEASE_STATUSES = {"verified", "released", "deferred", "rejected"}


class VerifyError(Exception):
    """验证/发布操作失败。"""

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
        raise VerifyError(f"{path} 不是合法 YAML: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _active_vr_paths(contract: Path) -> list[Path]:
    return sorted((contract / "verification").glob("VR-*.yaml"))


def _archive_vr_paths(contract: Path) -> list[Path]:
    """归档验证记录（只读）：`archive/*/verification/VR-*.yaml`。"""
    return sorted((contract / "archive").glob("*/verification/VR-*.yaml"))


def _vr_paths(contract: Path) -> list[Path]:
    """活动验证记录；list/show 默认口径（归档用 include_archive 只读查询）。"""
    return _active_vr_paths(contract)


def _vr_scan_paths(contract: Path) -> list[Path]:
    """VR ID 分配扫描范围：活动 + 归档，归档后 ID 不复用（DP §3.3A）。"""
    return sorted({*_active_vr_paths(contract), *_archive_vr_paths(contract)})


def _vr_seq(contract: Path) -> int:
    """可选 `state/VR-SEQ` 单调序列；缺失/非法按 0 处理（不阻断历史数据）。"""
    path = contract / "state" / "VR-SEQ"
    try:
        value = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0
    return max(value, 0)


def _next_vr(contract: Path) -> str:
    numbers = [
        int(path.stem[3:])
        for path in _vr_scan_paths(contract)
        if path.stem[3:].isdigit()
    ]
    numbers.append(_vr_seq(contract))
    return f"VR-{max(numbers, default=0) + 1:04d}"


def _write_vr_atomic(path: Path, content: str) -> None:
    """临时文件 + rename 原子写入：失败不产生半文件、原文件 bytes 不变。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def record_verification(
    project: str | Path,
    *,
    layer: str,
    scope: str,
    result: str,
    requirement_refs: list[str] | None = None,
    design_refs: list[str] | None = None,
    task_refs: list[str] | None = None,
    method: str = "artifact",
    evidence: list[str] | None = None,
    bugs: list[str] | None = None,
    verifier: str = "meta-manager",
    notes: str = "",
    command: str | None = None,
    environment: dict[str, Any] | None = None,
    result_digest: str | None = None,
    artifacts: list[Any] | None = None,
    reuse_of: str | None = None,
    risk: str | None = None,
    retention_class: str | None = None,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    contract = resolve_contract(project)
    if layer not in LAYERS:
        raise VerifyError(f"layer 只能是 {'|'.join(LAYERS)}")
    if result not in RESULTS:
        raise VerifyError(f"result 只能是 {'|'.join(RESULTS)}")
    if not scope.strip():
        raise VerifyError("验证记录必须有 scope")
    if result == "FAIL" and not bugs:
        raise VerifyError("FAIL 验证记录必须关联至少一个 BUG")
    if risk is not None and risk not in {"low", "medium", "high", "critical"}:
        raise VerifyError("risk 只能是 low|medium|high|critical")
    if retention_class is not None and retention_class not in {"permanent", "12m", "3y"}:
        raise VerifyError("retention_class 只能是 permanent|12m|3y")
    if result in {"FAIL", "BLOCKED"} and not evidence and not items and not artifacts:
        raise VerifyError(
            "FAIL/BLOCKED 必须保留原始证据（evidence/artifacts/items）；PASS 才可只留摘要+digest"
        )
    reused: dict[str, Any] | None = None
    if reuse_of:
        reused = show_verification(project, reuse_of)
        if reused.get("result") not in {"PASS", "PASS_WITH_RISK"}:
            raise VerifyError(f"只能复用 PASS/PASS_WITH_RISK 的验证结论: {reuse_of}")
        if (
            command
            and reused.get("command")
            and command != reused.get("command")
        ):
            raise VerifyError("命令漂移不得复用（fingerprint/command 必须一致）")
    state = read_current(contract)
    vr_id = _next_vr(contract)
    evidence_items = items or [
        {
            "id": f"{vr_id}-E1",
            "requirement_refs": requirement_refs or [],
            "spec": design_refs or [],
            "task_refs": task_refs or [],
            "method": method,
            "command": command,
            "environment": environment or {},
            "result": result,
            "result_digest": result_digest,
            "artifacts": artifacts or evidence or [],
            "reuse_of": reuse_of,
            "risk": risk or ("high" if result in {"FAIL", "BLOCKED"} else "low"),
            "retention": {
                "class": retention_class
                or ("permanent" if result in {"PASS", "PASS_WITH_RISK"} else "3y")
            },
        }
    ]
    item = {
        "id": vr_id,
        "schema": 2,
        "layer": layer,
        "scope": scope,
        "roadmap": str(state.get("roadmap") or "R1"),
        "phase": str(state.get("phase") or "P1"),
        "requirement_refs": requirement_refs or [],
        "design_refs": design_refs or [],
        "task_refs": task_refs or [],
        "method": method,
        "result": result,
        "command": command,
        "environment": environment or {},
        "result_digest": result_digest,
        "reuse_of": reuse_of,
        "fingerprint": (reused or {}).get("fingerprint") if reused else None,
        "items": evidence_items,
        "evidence": evidence or [],
        "bugs": bugs or [],
        "verifier": verifier,
        "date": _now(),
        "notes": notes,
    }
    evidence_warnings = _fragmented_evidence_warnings(
        evidence or [], evidence_items
    )
    if evidence_warnings:
        item["warnings"] = evidence_warnings
    path = contract / "verification" / f"{vr_id}.yaml"
    _write_vr_atomic(
        path, yaml.safe_dump(item, sort_keys=False, allow_unicode=True)
    )
    for bug_id in bugs or []:
        try:
            current = bug.show_bug(project, bug_id)
            if result in {"PASS", "PASS_WITH_RISK"} and current.get("status") in {
                "open",
                "triaged",
                "in_progress",
                "reopened",
            }:
                bug.update_bug(project, bug_id, status="verifying")
            elif result == "FAIL":
                bug.update_bug(project, bug_id, status="reopened")
        except bug.BugError:
            continue
    ledger_append(contract, {"event": "verify.record", "vr": vr_id, "layer": layer, "result": result})
    return item


def list_verifications(
    project: str | Path,
    *,
    layer: str | None = None,
    result: str | None = None,
    roadmap: str | None = None,
    include_archive: bool = False,
) -> list[dict[str, Any]]:
    contract = resolve_contract(project)
    paths = _vr_scan_paths(contract) if include_archive else _vr_paths(contract)
    items = []
    for path in paths:
        data = _load_yaml(path)
        if layer and data.get("layer") != layer:
            continue
        if result and data.get("result") != result:
            continue
        if roadmap and data.get("roadmap") not in {None, roadmap}:
            continue
        items.append(data)
    return items


def show_verification(project: str | Path, vr_id: str) -> dict[str, Any]:
    """活动 + 归档只读查询；归档 VR 仍可 show（DP §3.3A）。"""
    for item in list_verifications(project, include_archive=True):
        if item.get("id") == vr_id:
            return item
    raise VerifyError(f"验证记录不存在: {vr_id}")


def migrate_archive(
    project: str | Path,
    vr_id: str,
    *,
    mapping: dict[str, str] | None = None,
    apply: bool = False,
    reason: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """显式迁移归档 VR legacy layer（DP §3.3C / V5）。

    - 只处理 `archive/*/verification/VR-*.yaml`；活动 VR 必须使用当前 schema；
    - 默认 dry-run，不写文件；`--apply` 需显式 `mapping`（legacy layer 映射）、
      `reason`，写 `VR-*.yaml.bak` 备份与 `verify.archive.migrated` ledger；
    - 已迁移/当前 layer 的记录为 no-op；未知 legacy layer 无映射时拒绝（fail-closed）。
    """
    contract = resolve_contract(project)
    vr_id = str(vr_id or "").strip()
    if re.fullmatch(r"VR-\d{4}", vr_id) is None:
        raise VerifyError(f"VR ID 非法: {vr_id}")
    target: Path | None = None
    record: dict[str, Any] = {}
    for path in _archive_vr_paths(contract):
        data = _load_yaml(path)
        if str(data.get("id") or path.stem) == vr_id:
            target = path
            record = data
            break
    if target is None:
        active = next(
            (path for path in _active_vr_paths(contract) if path.stem == vr_id),
            None,
        )
        if active is not None:
            raise VerifyError(
                f"{vr_id} 是活动验证记录（verification/）：活动 VR 必须使用当前 schema，"
                "不能 migrate-archive"
            )
        raise VerifyError(
            f"归档验证记录不存在: {vr_id}（只迁移 archive/*/verification/）"
        )
    layer = str(record.get("layer") or "")
    mapping = {str(key): str(value) for key, value in (mapping or {}).items()}
    if layer in LAYERS:
        return {
            "vr": vr_id,
            "path": str(target),
            "layer": layer,
            "current": True,
            "changed": False,
            "apply": bool(apply),
            "plan": [],
            "backup": None,
        }
    to_layer = mapping.get(layer)
    if to_layer is None:
        raise VerifyError(
            f"{vr_id} layer={layer or '缺失'} 不是当前枚举 {'|'.join(LAYERS)}；"
            f"需显式 --mapping {layer or '<legacy>'}=<implementation|design|requirement>"
            "（未知 legacy layer 无映射时拒绝）"
        )
    if to_layer not in LAYERS:
        raise VerifyError(
            f"迁移目标 layer 非法: {to_layer}（允许 {'|'.join(LAYERS)}）"
        )
    plan = {
        "vr": vr_id,
        "path": str(target),
        "from": layer,
        "to": to_layer,
    }
    if not apply:
        return {
            "vr": vr_id,
            "path": str(target),
            "layer": layer,
            "current": False,
            "changed": False,
            "apply": False,
            "plan": [plan],
            "backup": None,
        }
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise VerifyError(
            "--apply 必须提供 --reason（写入 verify.archive.migrated ledger）"
        )
    backup = target.with_name(target.name + ".bak")
    if backup.exists():
        raise VerifyError(
            f"备份已存在，拒绝覆盖: {backup}（先人工核对/移走旧备份后重试）"
        )
    original_bytes = target.read_bytes()
    updated = dict(record)
    updated["layer"] = to_layer
    legacy = updated.get("archived_legacy")
    legacy = dict(legacy) if isinstance(legacy, dict) else {}
    legacy.update(
        {
            "layer": layer,
            "warning": True,
            "migrated_at": _now(),
            "reason": reason_text,
        }
    )
    updated["archived_legacy"] = legacy
    backup.write_bytes(original_bytes)
    _write_vr_atomic(
        target, yaml.safe_dump(updated, sort_keys=False, allow_unicode=True)
    )
    ledger_append(
        contract,
        {
            "event": "verify.archive.migrated",
            "vr": vr_id,
            "path": str(target),
            "from_layer": layer,
            "to_layer": to_layer,
            "backup": str(backup),
            "reason": reason_text,
            "actor": actor,
        },
    )
    return {
        "vr": vr_id,
        "path": str(target),
        "layer": to_layer,
        "current": True,
        "changed": True,
        "apply": True,
        "plan": [plan],
        "backup": str(backup),
    }


_FRAGMENTED_EVIDENCE_LIMIT = 8
_EVIDENCE_ITEM_WARN_LIMIT = 16


def _fragmented_evidence_warnings(
    evidence: list[str], items: list[dict[str, Any]]
) -> list[str]:
    """证据碎片化提示（A7）：只 warning，不阻断合规验证记录。"""
    raw = [str(item).strip() for item in evidence or [] if str(item).strip()]
    warnings: list[str] = []
    markers = ("summary", "汇总", "index", "索引", "digest")
    if max(len(raw), _FRAGMENTED_EVIDENCE_LIMIT) == len(raw) and len(
        raw
    ) != _FRAGMENTED_EVIDENCE_LIMIT:
        if not any(marker in item.lower() for item in raw for marker in markers):
            warnings.append(
                f"证据碎片化：{len(raw)} 条原始证据未汇总；"
                "建议每场景一个汇总并附 result_digest（warning 不阻断记录）"
            )
    digest_count = sum(
        1
        for item in items
        if isinstance(item, dict) and item.get("result_digest")
    )
    if max(len(items), _EVIDENCE_ITEM_WARN_LIMIT) == len(items) and len(
        items
    ) != _EVIDENCE_ITEM_WARN_LIMIT:
        if digest_count == 0:
            warnings.append(
                f"证据碎片化：{len(items)} 个证据项均无 result_digest；"
                "建议按场景汇总（warning 不阻断记录）"
            )
    return warnings


def evidence_index(project: str | Path) -> dict[str, Any]:
    """生成证据索引（E1/E2）与 evidence debt（DP-EVID-01 §5–§6）。"""
    contract = resolve_contract(project)
    state = read_current(contract)
    items = []
    debt: list[str] = []
    summary = {"total": 0, "PASS": 0, "PASS_WITH_RISK": 0, "FAIL": 0, "BLOCKED": 0}
    for record in list_verifications(project):
        result = str(record.get("result") or "")
        vr_id = str(record.get("id") or "")
        summary["total"] = summary.get("total", 0) + 1
        if result in summary:
            summary[result] = summary.get(result, 0) + 1
        e1_items = record.get("items") if isinstance(record.get("items"), list) else []
        digest = record.get("result_digest")
        if not digest:
            digests = [item.get("result_digest") for item in e1_items if isinstance(item, dict)]
            digest = digests[0] if digests else None
        raw_required = result in {"FAIL", "BLOCKED"} or str(record.get("risk") or "") in {
            "high",
            "critical",
        }
        if raw_required and not record.get("evidence") and not e1_items:
            debt.append(f"{vr_id}: {result}/high-risk 缺原始证据")
        if result in {"PASS", "PASS_WITH_RISK"} and not digest:
            debt.append(f"{vr_id}: PASS 缺 result_digest（无法复用/审计）")
        items.append(
            {
                "id": vr_id,
                "result": result,
                "layer": record.get("layer"),
                "scope": record.get("scope"),
                "requirement_refs": record.get("requirement_refs") or [],
                "task_refs": record.get("task_refs") or [],
                "command": record.get("command"),
                "result_digest": digest,
                "reuse_of": record.get("reuse_of"),
                "evidence_items": len(e1_items),
                "warnings": record.get("warnings") or [],
                "retention": [
                    (item.get("retention") or {}).get("class")
                    for item in e1_items
                    if isinstance(item, dict)
                ],
            }
        )
    warnings: list[str] = [
        f"{entry['id']}: {warning}"
        for entry in items
        for warning in (entry.get("warnings") or [])
    ]
    for entry in items:
        item_count = int(entry.get("evidence_items") or 0)
        if (
            max(item_count, _EVIDENCE_ITEM_WARN_LIMIT) == item_count
            and item_count != _EVIDENCE_ITEM_WARN_LIMIT
            and not entry.get("result_digest")
        ):
            warnings.append(
                f"{entry['id']}: {item_count} 个证据项无 digest；"
                "建议场景汇总（warning 不阻断）"
            )
    return {
        "schema": 1,
        "roadmap": str(state.get("roadmap") or "R1"),
        "items": items,
        "summary": summary,
        "evidence_debt": debt,
        "warnings": warnings,
    }


def evidence_debt(contract: Path) -> list[str]:
    try:
        return list(evidence_index(contract).get("evidence_debt") or [])
    except VerifyError:
        return []


def _requirements(contract: Path) -> list[dict[str, Any]]:
    data = _load_yaml(contract / "requirements" / "REQUIREMENTS.yaml")
    return list(data.get("requirements") or [])


def _tasks(contract: Path, roadmap_id: str) -> list[dict[str, Any]]:
    items = []
    for path in sorted((contract / "roadmap" / roadmap_id).glob("phases/*/tasks/T*/TASK.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(data, dict):
            if relation := superseded.exclusion(contract, path, data):
                data["_exclusion"] = relation
            items.append(data)
    from .task_links import task_links
    from .workspace import WorkspaceError

    try:
        registered = task_links(contract, roadmap_id)
    except WorkspaceError as exc:
        raise VerifyError(str(exc)) from exc
    overlap = registered.keys() & {item.get("id") for item in items}
    if overlap:
        raise VerifyError(f"同一任务存在两份发布记录，请先核实归属: {sorted(overlap)}")
    return [*items, *registered.values()]


def _bugs(contract: Path) -> list[dict[str, Any]]:
    items = []
    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            continue
        if isinstance(data, dict):
            items.append(data)
    return items


def open_blocking_bugs(contract: Path) -> list[dict[str, Any]]:
    return [
        bug
        for bug in _bugs(contract)
        if bug.get("status") in {"open", "triaged", "in_progress", "reopened", "verifying"}
        and bug.get("severity") in {"blocker", "critical"}
    ]


def _declared_major(roadmap: dict[str, Any], roadmap_id: str) -> tuple[int, str]:
    """返回路标声明的项目版本 MAJOR 与声明来源。

    优先 ROADMAP.yaml 的 version_major（项目版本策略），其次 version_range
    （如 1.0.x / 1.x）；都没有时回退旧规则 R{n}=MAJOR。显式声明用于
    R0/V1 1.0.x 这类项目映射（D2/MFP-0006）。
    """
    declared = roadmap.get("version_major")
    if declared is not None:
        try:
            return int(declared), "version_major"
        except (TypeError, ValueError):
            pass
    raw_range = str(roadmap.get("version_range") or "").strip()
    match = re.match(r"^(\d+)(?:\.|\b)", raw_range)
    if match:
        return int(match.group(1)), "version_range"
    try:
        return int(str(roadmap_id).lstrip("R")), "roadmap_id"
    except ValueError:
        return 0, "default"


PRE_RELEASE_RE = re.compile(r"^\d+\.\d+\.\d+-[0-9A-Za-z][0-9A-Za-z.+-]*$")


def _is_prerelease(version: str) -> bool:
    """x.y.z-alpha.1 / -rc2 等预发布；+build 元数据不算预发布。"""
    core = str(version).split("+", 1)[0]
    return PRE_RELEASE_RE.fullmatch(core) is not None


def release_stage_policy(phase: str, phase_status: str, version: str) -> str | None:
    """返回阶段门拒绝原因；None 表示允许冻结（standards/VERSION.md §6）。

    - P1/P2：禁止冻结/发布；
    - P3 active：仅允许 alpha/预发布；P3 exited/done：允许正式发布；
    - P4/P5（active/exited/done）：修复/补丁可随时冻结，不要求阶段结束或
      P5 退出（BUG-0016）；
    - done/closed：路标已结束，沿用允许语义。
    阶段门属用户门禁，--force 不可绕过。
    """
    current = str(phase or "P1")
    status = str(phase_status or "")
    if current in {"P1", "P2"}:
        return (
            f"阶段 {current}/{status or 'unknown'} 不允许冻结发布："
            "P1/P2 为规划/设计阶段，发布需等 P3 阶段结束"
        )
    if current == "P3":
        if status in {"exited", "done"}:
            return None
        if _is_prerelease(str(version)):
            return None
        return (
            f"阶段 P3/{status or 'unknown'} 仅允许 alpha/预发布版本冻结："
            f"{version} 不是预发布版本（如 x.y.z-alpha.1）；"
            "正式版本需等 P3 阶段结束（mf phase exit）后再冻结"
        )
    if current == "P6":
        return f"阶段 P6/{status or 'unknown'} 禁止冻结发布：P6 为关闭阶段，发布需在 P3–P5 完成"
    if status == "closed":
        return "路标已关闭（phase_status=closed），禁止冻结发布"
    if current in {"P4", "P5", "done"}:
        return None
    return f"阶段 {current}/{status or 'unknown'} 不允许冻结发布"


PYPROJECT_REL = Path("pyproject.toml")
SOURCE_VERSION_REL = Path("src/meta_flow/__init__.py")
DELIVERY_YAML_REL = Path("delivery.yaml")
RELEASE_NOTES_REL = Path("RELEASE-NOTES.md")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
# MFP-0119：delivery.yaml.version_sources 的默认版本源（缺失 key = 默认路径）。
DEFAULT_VERSION_SOURCES: dict[str, Path] = {
    "pyproject": PYPROJECT_REL,
    "source": SOURCE_VERSION_REL,
}


def _parse_source_version(text: str) -> str | None:
    """解析源码版本常量 ``__version__ = "x.y.z"``。"""
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return match.group(1) if match else None


def _parse_pyproject_version(text: str) -> str | None:
    """解析 pyproject.toml 的 ``[project].version``。"""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    project = data.get("project") if isinstance(data, dict) else None
    if not isinstance(project, dict):
        return None
    version = project.get("version")
    return str(version) if version is not None else None


def _version_source_config(
    source: Path,
) -> tuple[dict[str, Path | None], dict[str, str]]:
    """解析 delivery.yaml 的可选 ``version_sources``（MFP-0119 §3.1A）。

    返回 ``(entries, errors)``：
    - ``entries[key]`` 为相对交付库根目录的路径；``None`` 表示显式关闭
      （``version_sources.<key>: false``）；
    - ``errors[key]`` 非空表示该 key 配置非法（对应检查失败）。

    key 缺失、``version_sources`` 缺失或为空映射都使用默认路径；关闭必须显式
    ``false``。只接受相对路径：绝对路径、``..`` 越界、非字符串（除 false）
    都按配置错误处理，由调用方生成可解释的失败项。
    """
    data = _load_yaml(source / DELIVERY_YAML_REL)
    raw = data.get("version_sources")
    entries: dict[str, Path | None] = dict(DEFAULT_VERSION_SOURCES)
    errors: dict[str, str] = {}
    if raw is None:
        return entries, errors
    if not isinstance(raw, dict):
        message = (
            "delivery.yaml version_sources 必须是映射"
            "（pyproject/source: 相对路径或 false）"
        )
        return entries, {"pyproject": message, "source": message}
    for key in DEFAULT_VERSION_SOURCES:
        if key not in raw:
            continue
        value = raw[key]
        if value is False:
            entries[key] = None
            continue
        if not isinstance(value, str) or not value.strip():
            errors[key] = (
                f"version_sources.{key} 必须是相对路径字符串或 false"
                f"（当前 {value!r}）"
            )
            continue
        relative = Path(value)
        if relative.is_absolute():
            errors[key] = (
                f"version_sources.{key} 不允许绝对路径: {value}"
                "（基准为交付库根目录）"
            )
            continue
        if ".." in relative.parts:
            errors[key] = f"version_sources.{key} 不允许 .. 越界: {value}"
            continue
        entries[key] = relative
    return entries, errors


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, OSError):
        return None


def _version_check(
    name: str,
    path: Path | None,
    expected: str,
    actual: str | None,
    *,
    detail: str = "",
) -> dict[str, Any]:
    ok = actual == expected
    if not ok and not detail:
        detail = "文件缺失或无法解析" if actual is None else f"{actual} ≠ {expected}"
    return {
        "name": name,
        "path": str(path) if path is not None else None,
        "expected": expected,
        "actual": actual,
        "ok": ok,
        "skipped": False,
        "detail": detail,
    }


def _skipped_check(name: str, expected: str, detail: str) -> dict[str, Any]:
    return {
        "name": name,
        "path": None,
        "expected": expected,
        "actual": None,
        "ok": True,
        "skipped": True,
        "detail": detail,
    }


def _git(source: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(source), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _is_git_repo(source: Path) -> bool:
    result = _git(source, "rev-parse", "--is-inside-work-tree")
    return result is not None and result.returncode == 0 and result.stdout.strip() == "true"


def _tag_checks(
    source: Path,
    version: str,
    *,
    require_tag: bool,
    version_sources: dict[str, Path | None] | None = None,
) -> list[dict[str, Any]]:
    """校验 git tag v<version>：存在性（require_tag 时强制）与 tag 内容版本。

    tag 存在但指向的 pyproject/源码常量版本与 version 不一致时失败
    （MFP-0028：v1.0.1 曾指向 0.1.1 的提交）。MFP-0119：tag 内读取与
    ``delivery.yaml.version_sources`` 相同的配置路径；关闭项 SKIP。
    """
    tag = f"v{version}"
    if not _is_git_repo(source):
        return [_skipped_check("git_tag", tag, "非 git 仓库或 git 不可用，跳过 tag 校验")]
    listed = _git(source, "tag", "--list", tag)
    exists = listed is not None and listed.returncode == 0 and listed.stdout.strip() != ""
    if not exists:
        if require_tag:
            return [_version_check("git_tag", source, tag, None, detail=f"git tag {tag} 不存在")]
        return [
            _skipped_check(
                "git_tag",
                tag,
                f"git tag {tag} 不存在（发布时创建；--require-tag 可强制校验）",
            )
        ]
    checks = [_version_check("git_tag", source, tag, tag)]
    entries = dict(DEFAULT_VERSION_SOURCES)
    if version_sources:
        entries.update(version_sources)
    for name, key, parser in (
        ("git_tag_pyproject", "pyproject", _parse_pyproject_version),
        ("git_tag_source_version", "source", _parse_source_version),
    ):
        relative = entries.get(key) or DEFAULT_VERSION_SOURCES[key]
        if version_sources is not None and version_sources.get(key, False) is None:
            checks.append(
                _skipped_check(
                    name,
                    version,
                    f"delivery.yaml 声明关闭（version_sources.{key}: false），"
                    f"跳过 git tag {tag} 内校验",
                )
            )
            continue
        shown = _git(source, "show", f"{tag}:{relative.as_posix()}")
        actual = parser(shown.stdout) if shown is not None and shown.returncode == 0 else None
        detail = (
            ""
            if actual is not None
            else f"git tag {tag} 中缺少 {relative.as_posix()}"
            "（version_sources 配置路径）"
        )
        checks.append(_version_check(name, source, version, actual, detail=detail))
    return checks


def delivery_version_checks(
    source: Path,
    version: str,
    *,
    require_tag: bool = False,
) -> list[dict[str, Any]]:
    """校验交付库版本单源：pyproject/源码常量/delivery.yaml/RELEASE-NOTES/tag。

    MFP-0119：``delivery.yaml.version_sources`` 可覆盖 ``pyproject``/``source``
    路径（相对交付库根目录）；key 缺失=默认路径、显式 ``false``=关闭（SKIP）。
    绝对路径、``..`` 越界、非字符串（除 false）按配置错误失败。tag 内读取
    同一配置路径，关闭项同步 SKIP。
    """
    entries, config_errors = _version_source_config(source)
    checks: list[dict[str, Any]] = []
    for key, parser in (
        ("pyproject", _parse_pyproject_version),
        ("source", _parse_source_version),
    ):
        name = "pyproject" if key == "pyproject" else "source_version"
        if key in config_errors:
            message = config_errors[key]
            checks.append(
                {
                    "name": name,
                    "path": str(source / DELIVERY_YAML_REL),
                    "expected": version,
                    "actual": message,
                    "ok": False,
                    "skipped": False,
                    "detail": (
                        f"{message}；修正 delivery.yaml version_sources 路径"
                        "或设为 false（关闭须在发布说明记录理由）"
                    ),
                }
            )
            continue
        relative = entries[key]
        if relative is None:
            checks.append(
                _skipped_check(
                    name,
                    version,
                    f"delivery.yaml 声明关闭（version_sources.{key}: false）",
                )
            )
            continue
        path = source / relative
        text = _read_text(path)
        actual = parser(text) if text is not None else None
        if text is None:
            detail = (
                f"version_sources.{key} 指向 {relative.as_posix()} 不存在；"
                "修正 delivery.yaml 路径或设为 false（并在发布说明记录理由）"
            )
        elif actual is None:
            detail = f"version_sources.{key} 指向 {relative.as_posix()} 无法解析版本"
        else:
            detail = ""
        checks.append(_version_check(name, path, version, actual, detail=detail))
    manifest_path = source / DELIVERY_YAML_REL
    data = _load_yaml(manifest_path)
    actual = str(data.get("version")) if data.get("version") is not None else None
    detail = "" if manifest_path.is_file() else "delivery.yaml 不存在"
    checks.append(_version_check("delivery_yaml", manifest_path, version, actual, detail=detail))
    notes_path = source / RELEASE_NOTES_REL
    notes = _read_text(notes_path)
    if notes is None:
        checks.append(
            _version_check(
                "release_notes", notes_path, version, None, detail="RELEASE-NOTES.md 不存在"
            )
        )
    else:
        pattern = re.compile(rf"^##\s+{re.escape(version)}(?:\s|$|[（(])", re.MULTILINE)
        found = version if pattern.search(notes) else None
        checks.append(
            _version_check(
                "release_notes",
                notes_path,
                version,
                found,
                detail="" if found else f"RELEASE-NOTES.md 缺少 ## {version} 小节",
            )
        )
    checks.extend(
        _tag_checks(
            source,
            version,
            require_tag=require_tag,
            version_sources=entries,
        )
    )
    return checks


def release_manifest_check(contract: Path, version: str) -> dict[str, Any]:
    path = contract / "release" / f"RELEASE-{version}.yaml"
    data = _load_yaml(path)
    actual = str(data.get("project_version")) if data.get("project_version") is not None else None
    detail = "" if path.is_file() else f"发布清单 {path.name} 不存在"
    return _version_check("release_manifest", path, version, actual, detail=detail)


VERSION_PARTS_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")


def _version_parts(version: str) -> tuple[int, int, int]:
    match = VERSION_PARTS_RE.fullmatch(str(version))
    if match is None:
        raise VerifyError(f"版本必须形如 x.y.z[-pre]: {version}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _release_kind(version: str) -> str:
    """发布类型：prerelease（P3 预发布）/ first（x.y.0）/ maintenance（x.y.z）。"""
    if _is_prerelease(version):
        return "prerelease"
    _x, _y, patch = _version_parts(version)
    return "first" if patch == 0 else "maintenance"


def _manifest_version(data: dict[str, Any], path: Path) -> str:
    raw = data.get("project_version")
    if raw is not None:
        return str(raw)
    return path.stem.removeprefix("RELEASE-")


def _manifest_entry(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    """统一新旧发布清单读取（R0/R1 schema 1 只读兼容，不重写历史文件）。"""
    version = _manifest_version(data, path)
    kind = str(data.get("kind") or _release_kind(version))
    stage = data.get("stage") if isinstance(data.get("stage"), dict) else {}
    return {
        "schema": data.get("schema") or 1,
        "version": version,
        "project_version": version,
        "roadmap": data.get("roadmap"),
        "roadmap_version_target": data.get("roadmap_version_target"),
        "phase": stage.get("phase") or data.get("phase"),
        "phase_status": stage.get("phase_status") or data.get("phase_status"),
        "kind": kind,
        "branch": data.get("branch"),
        "commit": data.get("commit"),
        "maintenance_branch": data.get("maintenance_branch"),
        "release_task": data.get("release_task"),
        "status": data.get("status"),
        "published": bool(data.get("published", False)),
        "frozen_at": data.get("frozen_at"),
        "note": data.get("note"),
        "manifest": str(path),
        "data": data,
    }


def release_manifests(
    contract: Path, roadmap_id: str | None = None
) -> list[dict[str, Any]]:
    """扫描 `release/RELEASE-*.yaml`，按版本排序返回发布记录。

    历史 R0/R1 清单无 branch/kind/release_task 字段时只读兼容，不补写。
    """
    items: list[dict[str, Any]] = []
    for path in sorted((contract / "release").glob("RELEASE-*.yaml")):
        data = _load_yaml(path)
        if not data:
            continue
        entry = _manifest_entry(path, data)
        if roadmap_id and str(entry.get("roadmap") or "") != roadmap_id:
            continue
        items.append(entry)
    items.sort(key=lambda item: _version_parts(item["version"]))
    return items


def release_list(project: str | Path, *, roadmap: str | None = None, all_roadmaps: bool = False) -> dict[str, Any]:
    """`mf release list`：列出本 R（或全部）发布记录。

    state.release 只保存最新发布（兼容旧读取）；多版本真相是 release 清单集合。
    """
    contract = resolve_contract(project)
    state = read_current(contract)
    current = str(state.get("roadmap") or "R1")
    roadmap_id = None if all_roadmaps else str(roadmap or current)
    entries = release_manifests(contract, roadmap_id)
    latest = state.get("release") if isinstance(state.get("release"), dict) else {}
    releases = [
        {
            key: entry.get(key)
            for key in (
                "version",
                "roadmap",
                "phase",
                "phase_status",
                "kind",
                "branch",
                "commit",
                "maintenance_branch",
                "release_task",
                "status",
                "published",
                "frozen_at",
                "manifest",
            )
        }
        for entry in entries
    ]
    return {
        "roadmap": roadmap_id or "ALL",
        "current_roadmap": current,
        "latest": latest.get("version"),
        "releases": releases,
        "total": len(releases),
    }


def _delivery_candidate(path: Path) -> Path | None:
    """交付库候选：目录存在且含 pyproject.toml + delivery.yaml 时返回。"""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    if (resolved / PYPROJECT_REL).is_file() and (resolved / DELIVERY_YAML_REL).is_file():
        return resolved
    return None


def _registered_source_entries(contract: Path) -> list[tuple[str, Path]]:
    """workspace 注册表中可用交付库候选（含 pyproject.toml + delivery.yaml）。"""
    try:
        from .workspace import registered_subprojects

        items = registered_subprojects(contract)
    except Exception:  # noqa: BLE001 - 无 workspace 注册时回退旧名称约定
        return []
    entries: list[tuple[str, Path]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw = item.get("path")
        if not raw:
            continue
        candidate = _delivery_candidate(Path(str(raw)))
        if candidate is None:
            continue
        entry_id = str(item.get("id") or item.get("delivery") or "")
        entries.append((entry_id, candidate))
    return entries


def _source_from_release_task(
    contract: Path, roadmap_id: str | None, release_task: str
) -> Path | None:
    """release task 绑定：TASK.yaml 的 project_dir 优先，其次 delivery 注册表匹配。"""
    if not roadmap_id:
        return None
    task_data = next(
        (
            item
            for item in _tasks(contract, roadmap_id)
            if str(item.get("id")) == release_task
        ),
        None,
    )
    if task_data is None or "_exclusion" in task_data:
        return None
    project_dir = str(task_data.get("project_dir") or "").strip()
    if project_dir:
        path = Path(project_dir).expanduser()
        if path.is_dir():
            return path.resolve()
        raise VerifyError(
            f"release task {release_task} 的 project_dir 不存在: {path}；"
            "修正 TASK.yaml 或使用 --source-dir 指定交付库目录"
        )
    delivery = str(task_data.get("delivery") or "").strip()
    if delivery:
        for entry_id, candidate in _registered_source_entries(contract):
            if entry_id and entry_id == delivery:
                return candidate
    return None


def _resolve_source_dir(
    source_dir: str | Path | None,
    contract: Path,
    *,
    release_task: str | None = None,
    roadmap_id: str | None = None,
) -> Path | None:
    """定位交付源码目录（MFP-0119 §3.1B）。

    顺序：显式 ``--source-dir`` > release task 绑定（project_dir/delivery）>
    workspace 注册表（唯一候选或 cwd 命中；多个候选 fail-closed 并提示
    ``--source-dir``）> 旧名称同级目录回退（无可用注册候选时兼容老工作区）。
    """
    if source_dir is not None:
        path = Path(source_dir).expanduser().resolve()
        if not path.is_dir():
            raise VerifyError(f"交付源码目录不存在: {path}")
        return path
    if release_task:
        bound = _source_from_release_task(contract, roadmap_id, str(release_task))
        if bound is not None:
            return bound
    candidates: list[Path] = []
    for _entry_id, candidate in _registered_source_entries(contract):
        if candidate not in candidates:
            candidates.append(candidate)
    if candidates:
        if len(candidates) == 1:
            return candidates[0]
        try:
            cwd = Path.cwd().resolve()
        except OSError:
            cwd = None
        if cwd is not None and cwd in candidates:
            return cwd
        listing = "\n".join(f"  - {item}" for item in candidates)
        raise VerifyError(
            "workspace 注册了多个可用交付库，无法唯一确定源码目录：\n"
            f"{listing}\n用 --source-dir 指定交付库目录后重试"
        )
    # 兼容：无可用 workspace 注册候选时沿用当前目录/旧名称同级目录约定。
    sibling = contract.parent / contract.name.removesuffix("-contract")
    for candidate in (Path.cwd(), sibling):
        resolved = _delivery_candidate(candidate)
        if resolved is not None:
            return resolved
    return None


def _manifest_meta_checks(
    contract: Path, version: str, state: dict[str, Any]
) -> list[dict[str, Any]]:
    """清单与 release task/branch 一致性（R2+；legacy 缺字段时 SKIP）。"""
    path = contract / "release" / f"RELEASE-{version}.yaml"
    if not path.is_file():
        return []
    data = _load_yaml(path)
    checks: list[dict[str, Any]] = []
    release_task = str(data.get("release_task") or "")
    if not release_task:
        checks.append(
            _skipped_check(
                "release_task",
                "-",
                "清单未链接 release task（legacy/historical 或冻结时无链接）",
            )
        )
    else:
        roadmap_id = str(data.get("roadmap") or state.get("roadmap") or "R1")
        error = _release_task_error(contract, roadmap_id, release_task, version)
        checks.append(
            {
                "name": "release_task",
                "path": None,
                "expected": f"{release_task} release_version={version}",
                "actual": release_task if error is None else error,
                "ok": error is None,
                "skipped": False,
                "detail": error or "",
            }
        )
    branch = data.get("branch")
    maintenance_branch = str(state.get("maintenance_branch") or "") or None
    if not branch:
        checks.append(
            _skipped_check("release_branch", "-", "清单无 branch 字段（legacy/historical）")
        )
    else:
        expected_branch = maintenance_branch or "main"
        ok = str(branch) == expected_branch
        checks.append(
            {
                "name": "release_branch",
                "path": None,
                "expected": expected_branch,
                "actual": branch,
                "ok": ok,
                "skipped": False,
                "detail": "" if ok else f"清单 branch={branch} 与当前维护分支/主干不一致",
            }
        )
    return checks


PREFLIGHT_SCHEMA = 1
PREFLIGHT_TTL = timedelta(hours=24)
# DP-R3-P4-1.3.2 §3.4 R4：CLI“修复顺序”固定，并与
# docs/UPGRADE-1.3.2.md §6.1 和发布 smoke 模板保持一致。
PREFLIGHT_FIX_ORDER = {
    "global_templates": 10,  # mf dev install --yes → mf bootstrap --force
    "workspace_upgrade": 20,  # 根 → contract → maintainer → 子项目
    "doctor": 30,
    "skill_validate": 31,
    "role": 40,
    "external_authorization": 41,
    "release_consistency": 50,  # preflight 内容
    "push_guard": 51,
}


def _ordered_preflight_fixes(checks: list[dict[str, Any]]) -> list[str]:
    """按固定修复顺序返回失败项 fix（去重，跳过通过/SKIP 项）。"""
    failed = [
        item
        for item in checks
        if not item.get("ok") and not item.get("skipped") and item.get("fix")
    ]
    failed.sort(key=lambda item: PREFLIGHT_FIX_ORDER.get(item["name"], 99))
    return list(dict.fromkeys(str(item["fix"]) for item in failed))


def _workspace_root_for_preflight(contract: Path) -> Path | None:
    from .workspace import find_workspace_root

    root = find_workspace_root(contract)
    if root is not None:
        return root
    if (contract / "workspace" / "mf.workspace.yaml").is_file():
        return contract.parent
    return None


def preflight_record_path(contract: str | Path, version: str) -> Path | None:
    """preflight 记录路径（workspace 本地 .meta-flow，不污染 contract）。"""
    contract_path = Path(contract).expanduser().resolve()
    root = _workspace_root_for_preflight(contract_path)
    if root is None:
        return None
    return root / ".meta-flow" / "release-preflight" / f"{version}.yaml"


def _release_manifest_digest(contract: Path, version: str) -> str | None:
    path = contract / "release" / f"RELEASE-{version}.yaml"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _preflight_gate_error(contract: Path, version: str) -> str | None:
    """发布前 preflight 门禁（MFP-0118 INV-4/N7）：缺失/失败/过期/漂移均拒绝。

    边界（MFP-0126 R2）：记录是“发布状态新鲜度/防误操作门”，不是防篡改
    安全边界；信任边界=同一 OS 用户。记录完整性只靠固定路径、
    ``manifest_digest``、``tool_version`` 与 24h 过期，用于防旧记录复用，
    不防同用户伪造。签名/密钥锚评估留 R4。
    """
    from . import __version__

    path = preflight_record_path(contract, version)
    if path is None:
        return "未找到 workspace 根，无法校验 preflight 记录；先接入 workspace 并运行 mf upgrade"
    if not path.is_file():
        return (
            f"发布前必须运行 mf release preflight --version {version} "
            f'--source-dir <交付库>（记录缺失: {path}）'
        )
    data = _load_yaml(path)
    if not data:
        return f"preflight 记录无法解析: {path}"
    if str(data.get("version") or "") != version:
        return "preflight 记录版本与校验版本不一致"
    if data.get("ok") is not True:
        return "preflight 存在失败记录；修复后重新运行 mf release preflight"
    if str(data.get("tool_version") or "") != __version__:
        return (
            f"preflight 记录 tool_version={data.get('tool_version') or '缺失'} "
            f"与当前 mf {__version__} 不一致；重新运行 mf release preflight"
        )
    expires = str(data.get("expires_at") or "")
    try:
        deadline = datetime.fromisoformat(expires)
    except ValueError:
        return f"preflight 记录缺少有效 expires_at: {expires or '-'}"
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    if deadline <= datetime.now(UTC):
        return "preflight 记录已过期；重新运行 mf release preflight"
    current_digest = _release_manifest_digest(contract, version)
    if current_digest is not None and str(
        data.get("manifest_digest") or ""
    ) != current_digest:
        return "release manifest 在 preflight 之后变更；重新运行 mf release preflight"
    return None


def release_preflight(
    project: str | Path,
    *,
    version: str,
    role: str,
    source_dir: str | Path | None = None,
) -> dict[str, Any]:
    """发布/升级 preflight（MFP-0118 A1）：固定清单 fail-closed。

    一次检查角色、外部动作授权、全局模板版本、workspace/子项目 install
    版本与 upgrade dry-run、doctor、skill validate、发布版本单源与 push
    guard；任一失败记录 ok=False，CLI 非零退出并给出可执行修复命令。
    ``require_preflight`` 的 freeze/check 门禁读取本记录。

    记录边界（MFP-0126 R2）：本记录是发布状态新鲜度门，不是防篡改安全
    边界；信任边界=同一 OS 用户，不承诺防同用户伪造。CLI 默认
    ``require_preflight=True``；API 默认 False 属内部语义（preflight
    内部调用避免循环），调用方负责门禁。签名/密钥锚留 R4。
    """
    from . import __version__, global_store, roles
    from . import guard as guard_mod
    from .install import load_install_manifest, upgrade_project
    from .workspace import (
        doctor as workspace_doctor,
    )
    from .workspace import (
        doctor_global,
        registered_subprojects,
    )

    contract = resolve_contract(project)
    version = str(version or "")
    if VERSION_RE.fullmatch(version) is None:
        raise VerifyError(f"版本必须形如 x.y.z[-pre]: {version}")
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    def add(
        name: str,
        ok: bool,
        detail: str = "",
        fix: str | None = None,
        *,
        skipped: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "name": name,
            "ok": bool(ok),
            "detail": detail,
            "skipped": skipped,
        }
        # R4：只有失败项才带 fix，CLI 据此只打印失败项修复命令。
        if fix and not ok and not skipped:
            item["fix"] = fix
        if extra:
            item["extra"] = extra
        checks.append(item)
        if not ok and not skipped:
            errors.append(f"{name}: {detail}" if detail else name)

    workspace_root = _workspace_root_for_preflight(contract)
    add(
        "role",
        role == "maintainer",
        f"当前角色 {role}",
        "请交给已绑定的 Maintainer 会话重新执行 mf release preflight，禁止自行切换角色",
    )

    # 0141 A4：一次 release 授权覆盖 freeze/tag/push/install-smoke/upgrade；
    # 单动作授权仍保留（guard 兼容），但 preflight 只要求 release scope 一次确认。
    required_actions = ("release",)
    if workspace_root is None:
        add(
            "external_authorization",
            False,
            "未找到 workspace 根，无法读取外部动作授权",
            "在 workspace 根运行 mf upgrade 或 mf workspace attach 后重试",
        )
    else:
        missing = [
            action
            for action in required_actions
            if not guard_mod._external_authorization_valid(workspace_root, action)
        ]
        add(
            "external_authorization",
            not missing,
            "已具备 release scope 用户授权（覆盖 freeze/tag/push/install-smoke/upgrade）"
            if not missing
            else "缺少外部动作授权: " + ", ".join(missing),
            roles.external_dialog_hint("release"),
            extra={
                "scope": "release",
                "actions": ["freeze", "tag", "push", "install-smoke", "upgrade"],
            },
        )

    global_errors: list[str] = []
    try:
        global_errors.extend(doctor_global())
    except Exception as exc:  # noqa: BLE001 - preflight 汇总所有失败项
        global_errors.append(f"全局 doctor 失败: {exc}")
    try:
        global_errors.extend(global_store.template_drift_warnings())
    except Exception as exc:  # noqa: BLE001
        global_errors.append(f"全局模板漂移检测失败: {exc}")
    add(
        "global_templates",
        not global_errors,
        "; ".join(global_errors) or "全局工具/agents/CLAUDE 模板与当前版本一致",
        "先 mf dev install --yes 刷新全局工具，再 mf bootstrap --force 刷新 "
        "全局 agents/CLAUDE 模板（旧的全局模板会被刷新前备份为 .bak）",
    )

    upgrade_errors: list[str] = []
    upgrade_fixes: list[str] = []
    try:
        current_template = str(
            global_store.load_manifest().get("template_version") or ""
        )
    except Exception:  # noqa: BLE001
        current_template = ""
    if workspace_root is None:
        upgrade_errors.append("未找到 workspace 根")
        upgrade_fixes.append("在 workspace 根运行 mf upgrade")
    else:
        targets: list[tuple[str, Path]] = [("根安装", workspace_root)]
        contract_install = contract / ".meta-flow" / "install.yaml"
        if contract_install.is_file():
            targets.append(("contract 安装", contract))
        # R1（MFP-0126）：maintainer 独立安装目录也要纳入检查；只在存在
        # install.yaml 时检查，避免把未安装 maintainer 的 workspace 判失败。
        maintainer_dir = workspace_root / ".meta-flow" / "maintainer"
        if (maintainer_dir / ".meta-flow" / "install.yaml").is_file():
            targets.append(("maintainer 安装", maintainer_dir))
        try:
            subprojects = registered_subprojects(contract)
        except Exception:  # noqa: BLE001
            subprojects = []
        targets.extend(
            (f"子项目 {item.get('id')}", Path(item["path"]))
            for item in subprojects
        )
        for label, target in targets:
            install_path = target / ".meta-flow" / "install.yaml"
            if not install_path.is_file():
                upgrade_errors.append(f"{label} 缺少安装记录: {install_path}")
                upgrade_fixes.append(f"mf upgrade --project-dir {target}")
                continue
            try:
                data = load_install_manifest(target)
            except Exception as exc:  # noqa: BLE001
                upgrade_errors.append(f"{label} 安装记录无法读取: {exc}")
                upgrade_fixes.append(f"mf upgrade --project-dir {target}")
                continue
            tool_version = str(data.get("tool_version") or "")
            template_version = str(data.get("template_version") or "")
            stale = False
            if tool_version != __version__:
                upgrade_errors.append(
                    f"{label} tool_version={tool_version or '缺失'} "
                    f"≠ 当前 mf {__version__}"
                )
                stale = True
            if current_template and template_version != current_template:
                upgrade_errors.append(
                    f"{label} template_version={template_version or '缺失'} "
                    f"≠ 全局 {current_template}"
                )
                stale = True
            try:
                plan = upgrade_project(target, dry_run=True)
                mutations = int((plan.get("plan") or {}).get("mutations") or 0)
            except Exception as exc:  # noqa: BLE001
                upgrade_errors.append(f"{label} upgrade --dry-run 失败: {exc}")
                stale = True
                mutations = 0
            if mutations:
                upgrade_errors.append(
                    f"{label} upgrade --dry-run mutations={mutations}（安装镜像未同步）"
                )
                stale = True
            if stale:
                upgrade_fixes.append(f"mf upgrade --project-dir {target}")
    add(
        "workspace_upgrade",
        not upgrade_errors,
        "; ".join(upgrade_errors)
        or "workspace/子项目 install 版本与当前工具一致，upgrade dry-run 无变更",
        "；".join(dict.fromkeys(upgrade_fixes)) or None,
    )

    doctor_errors: list[str] = []
    if workspace_root is None:
        doctor_errors = ["未找到 workspace 根"]
    else:
        try:
            doctor_errors = workspace_doctor(workspace_root)
        except Exception as exc:  # noqa: BLE001
            doctor_errors = [f"mf doctor 失败: {exc}"]
    add(
        "doctor",
        not doctor_errors,
        "; ".join(doctor_errors) or "mf doctor 通过",
        f"修复后运行 mf doctor --path {workspace_root or project}"
        "（安装镜像问题先 mf upgrade）",
    )

    skill_errors: list[str] = []
    try:
        from . import skills as skills_mod

        results = skills_mod.validate_skills(workspace_root or contract)
        skill_errors = [
            f"{item['name']}: " + "；".join(item["errors"])
            for item in results
            if item["errors"]
        ]
    except Exception as exc:  # noqa: BLE001
        skill_errors = [f"skill validate 失败: {exc}"]
    add(
        "skill_validate",
        not skill_errors,
        "; ".join(skill_errors) or "mf skill validate 通过",
        "修正 skill front matter/章节后运行 "
        f"mf skill validate --project-dir {workspace_root or contract}",
    )

    source: Path | None = None
    consistency_errors: list[str] = []
    try:
        source = _resolve_source_dir(source_dir, contract)
    except VerifyError as exc:
        consistency_errors.append(str(exc))
    if source is None and not consistency_errors:
        consistency_errors.append(
            "找不到交付源码目录（用 --source-dir 指定 pyproject/delivery.yaml 所在目录）"
        )
    if source is not None:
        try:
            consistent = release_check(
                contract, version=version, source_dir=source
            )
            consistency_errors.extend(consistent.get("errors") or [])
        except VerifyError as exc:
            consistency_errors.append(str(exc))
    add(
        "release_consistency",
        not consistency_errors,
        "; ".join(consistency_errors) or "版本单源与发布清单一致",
        "同步 pyproject/源码版本/RELEASE-NOTES/delivery.yaml 后运行 "
        f"mf release check --version {version} --source-dir <交付库>",
    )

    if source is None:
        add(
            "push_guard",
            False,
            "缺少交付源码目录，无法验证 push guard",
            "用 --source-dir 指向交付库后重试",
        )
    else:
        try:
            probe = guard_mod.release_preflight_push_probe(
                contract,
                version,
                role=role,
                source_dir=source,
                workspace_root=workspace_root,
            )
            probe_errors = list(probe.get("errors") or [])
            add(
                "push_guard",
                not probe_errors,
                "; ".join(probe_errors)
                or "授权管道 push 可放行；未授权/非法 push 被拒绝",
                roles.external_dialog_hint("git push"),
                extra={
                    "checks": probe.get("checks") or [],
                    "repo": probe.get("repo"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            add(
                "push_guard",
                False,
                f"push guard 探针失败: {exc}",
                "检查交付库 git 状态（main 分支、annotated tag）后重试",
            )

    checked_at = _now()
    try:
        template_version = str(
            global_store.load_manifest().get("template_version") or ""
        )
    except Exception:  # noqa: BLE001
        template_version = ""
    record = {
        "schema": PREFLIGHT_SCHEMA,
        "version": version,
        "ok": not errors,
        "role": role,
        # 0141 A4：一次 release 授权的审计回执（单动作授权仍由 guard 保留）。
        "authorization": {
            "scope": "release",
            "version": version,
            "actions": ["freeze", "tag", "push", "install-smoke", "upgrade"],
            "checked_action": "release",
        },
        "checked_at": checked_at,
        "expires_at": (datetime.now(UTC) + PREFLIGHT_TTL).isoformat(),
        "tool_version": __version__,
        "template_version": template_version,
        "workspace_root": str(workspace_root) if workspace_root else None,
        "source_dir": str(source) if source else None,
        "manifest_digest": _release_manifest_digest(contract, version),
        "checks": checks,
        "errors": errors,
        "fixes": _ordered_preflight_fixes(checks),
    }
    record_path = preflight_record_path(contract, version)
    if record_path is not None:
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(
            yaml.safe_dump(record, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    return {
        **record,
        "record": str(record_path) if record_path is not None else None,
    }


def release_preflight_reset(
    project: str | Path,
    *,
    version: str,
    reason: str,
    role: str | None = None,
) -> dict[str, Any]:
    """删除本地失败的 preflight 记录并写 ``release.preflight.reset`` ledger。

    仅用于失败记录恢复（MFP-0126 R3）：失败记录会阻止 release freeze/check，
    修复后重新运行 preflight 会覆盖记录；本命令为“先清除失败状态再重跑”
    提供可审计入口。只删除 workspace 本地记录，不改变 release manifest 或
    tag，也不放宽其他门禁。失败/无法解析记录可重置；通过记录拒绝删除。

    边界（MFP-0126 R2）：记录不是防篡改安全边界，信任边界=同一 OS 用户；
    签名/密钥锚留 R4。
    """
    contract = resolve_contract(project)
    version = str(version or "")
    if VERSION_RE.fullmatch(version) is None:
        raise VerifyError(f"版本必须形如 x.y.z[-pre]: {version}")
    reason = str(reason or "").strip()
    if not reason:
        raise VerifyError(
            "--reset 必须提供 --reason（原因写入 release.preflight.reset ledger）"
        )
    path = preflight_record_path(contract, version)
    if path is None:
        raise VerifyError("未找到 workspace 根，无法重置 preflight 记录")
    if not path.is_file():
        raise VerifyError(f"版本 {version} 没有 preflight 记录可重置: {path}")
    try:
        data = _load_yaml(path)
    except VerifyError:
        data = {}
    if data.get("ok") is True:
        raise VerifyError(
            f"版本 {version} 的 preflight 记录为通过状态，无需重置；"
            "如需重新检查请直接重新运行 mf release preflight"
        )
    path.unlink()
    ledger_append(
        contract,
        {
            "event": "release.preflight.reset",
            "version": version,
            "record": str(path),
            "reason": reason,
            "role": role,
            "previous_ok": bool(data.get("ok")),
            "previous_errors": list(data.get("errors") or []),
        },
    )
    return {
        "ok": True,
        "version": version,
        "record": str(path),
        "reason": reason,
        "ledger_event": "release.preflight.reset",
    }


def release_check(
    project: str | Path,
    *,
    version: str | None = None,
    source_dir: str | Path | None = None,
    require_tag: bool = False,
    require_preflight: bool = False,
) -> dict[str, Any]:
    """发布一致性校验：发布清单 + 交付库版本单源（MFP-0028）。

    任一处不一致时 ok=False，调用方必须非零退出；不得静默沿用旧版本号。
    ``require_preflight=True``（CLI 默认）时还要求该版本存在未过期、未失败且
    与当前 manifest/tool 版本匹配的 preflight 记录（MFP-0118 INV-4）。

    边界（MFP-0126 R2）：preflight 记录是本地状态，不是防篡改安全边界；
    信任边界=同一 OS 用户。CLI 默认 ``require_preflight=True``；本 API 默认
    ``False`` 属内部语义（preflight 内部调用避免循环），调用方负责门禁，
    不承诺“API 默认安全”。签名/密钥锚留 R4。
    """
    contract = resolve_contract(project)
    state = read_current(contract)
    release_info = state.get("release") or {}
    version = str(version or release_info.get("version") or "")
    if not version:
        raise VerifyError("没有可校验的发布版本；用 --version 指定，或先 mf release freeze")
    if VERSION_RE.fullmatch(version) is None:
        raise VerifyError(f"版本必须形如 x.y.z[-pre]: {version}")
    # MFP-0119 §3.1B：清单 release_task 的任务卡可绑定交付库目录。
    manifest_data = _load_yaml(contract / "release" / f"RELEASE-{version}.yaml")
    release_task = str(manifest_data.get("release_task") or "") or None
    source = _resolve_source_dir(
        source_dir,
        contract,
        release_task=release_task,
        roadmap_id=str(state.get("roadmap") or "R1"),
    )
    if source is None:
        raise VerifyError(
            "找不到交付源码目录：用 --source-dir 指定"
            "（版本一致性校验需要 pyproject/源码版本/RELEASE-NOTES/delivery.yaml）"
        )
    checks = [
        release_manifest_check(contract, version),
        *_manifest_meta_checks(contract, version, state),
        *delivery_version_checks(source, version, require_tag=require_tag),
    ]
    errors: list[str] = []
    for item in checks:
        if item["ok"]:
            continue
        if item.get("detail"):
            errors.append(f"{item['name']}：{item['detail']}")
        else:
            errors.append(f"{item['name']}：期望 {item['expected']}，实际 {item.get('actual')}")
    if require_preflight:
        gate_error = _preflight_gate_error(contract, version)
        checks.append(
            {
                "name": "release_preflight",
                "path": None,
                "expected": "preflight ok",
                "actual": "ok" if gate_error is None else "缺失/失败",
                "ok": gate_error is None,
                "skipped": False,
                "detail": gate_error or "",
            }
        )
        if gate_error is not None:
            errors.append(f"release_preflight：{gate_error}")
    return {
        "version": version,
        "ok": not errors,
        "contract": str(contract),
        "source_dir": str(source),
        "checks": checks,
        "errors": errors,
        "skipped": [item["name"] for item in checks if item.get("skipped")],
    }


def _roadmap_minor(roadmap: dict[str, Any], roadmap_id: str) -> tuple[int | None, str]:
    """返回路标声明的项目版本 MINOR（y = R）。

    优先 ROADMAP.yaml 的 version_minor；缺失时由 R{n} 推导（SPEC-R2-VERSION §7.2）。
    """
    declared = roadmap.get("version_minor")
    if declared is not None:
        try:
            return int(declared), "version_minor"
        except (TypeError, ValueError):
            pass
    match = re.fullmatch(r"R(\d+)", str(roadmap_id))
    if match:
        return int(match.group(1)), "roadmap_id"
    return None, "default"


MANAGER_CARD_KINDS = frozenset({"review", "verify", "document", "decision"})


def _release_pipeline_state(task: dict[str, Any]) -> dict[str, Any]:
    """release pipeline 发布窗口（0140）：template=release 且 S3 publish 已 start。

    legacy（无 pipeline）或 ``pipeline.disabled: true`` 回退同卡时走
    accepted|submitted 旧门；pipeline:release 额外允许 S3 publish 阶段
    in_progress，但必须已通过 S2 review（PASS/PASS_WITH_RISK）。
    """
    pipeline = task.get("pipeline")
    pipeline = pipeline if isinstance(pipeline, dict) else None
    state: dict[str, Any] = {
        "pipeline": pipeline,
        "disabled": bool((pipeline or {}).get("disabled")),
        "template": str((pipeline or {}).get("template") or ""),
        "stage_id": None,
        "stage_kind": None,
        "stage_status": None,
        "review_status": None,
        "review_verdict": None,
        "review_passed": False,
        "publish_window": False,
    }
    if pipeline is None:
        return state
    stages = [item for item in pipeline.get("stages") or [] if isinstance(item, dict)]
    current_id = str(pipeline.get("current_stage") or "")
    current = next(
        (item for item in stages if str(item.get("id") or "") == current_id), None
    )
    if current is None and stages:
        current = stages[0]
    if current is not None:
        state.update(
            {
                "stage_id": str(current.get("id") or ""),
                "stage_kind": str(current.get("kind") or ""),
                "stage_status": str(current.get("status") or ""),
            }
        )
    review = next(
        (item for item in stages if str(item.get("kind") or "") == "review"), None
    )
    if review is not None:
        verdict = str(review.get("verdict") or "")
        state["review_status"] = str(review.get("status") or "")
        state["review_verdict"] = verdict or None
        state["review_passed"] = (
            state["review_status"] == "passed" and verdict in {"PASS", "PASS_WITH_RISK"}
        )
    state["publish_window"] = bool(
        not state["disabled"]
        and state["template"] == "release"
        and state["stage_kind"] == "publish"
        and state["stage_status"] == "in_progress"
        and state["review_passed"]
    )
    return state


def _release_task_error(contract: Path, roadmap_id: str, task_id: str, version: str) -> str | None:
    """校验 release task 链接（0140）。

    - release_version 必须匹配；
    - legacy（无 pipeline 或 ``pipeline.disabled: true``）：accepted|submitted；
    - ``pipeline: release``：额外允许 status=in_progress 且当前阶段 S3 publish
      已 start，且 S2 review 已 accept（PASS/PASS_WITH_RISK）；
    - 其他状态/阶段 fail-closed，错误信息给出合法窗口与下一步命令。
    """
    task = next(
        (item for item in _tasks(contract, roadmap_id) if str(item.get("id")) == task_id),
        None,
    )
    if task is None:
        return f"release task 不存在: {task_id}"
    if "_exclusion" in task:
        return superseded.explain(task["_exclusion"])
    recorded = str(task.get("release_version") or "")
    if recorded != version:
        return (
            f"release task {task_id} release_version={recorded or '缺失'} "
            f"与冻结版本 {version} 不一致"
        )
    status = str(task.get("status") or "")
    if task.get("source") == "r5":
        if not task.get("release_ready"):
            return f"R5 release task {task_id} 缺少有效提交、必要复核或最终验收"
        return None
    if status in {"accepted", "submitted"}:
        return None
    pipeline = _release_pipeline_state(task)
    if status == "in_progress" and pipeline["publish_window"]:
        return None
    stage_text = (
        f"{pipeline['stage_id'] or '-'}/{pipeline['stage_kind'] or '-'}/"
        f"{pipeline['stage_status'] or '-'}"
    )
    review_text = (
        f"{pipeline['review_status'] or '-'}/{pipeline['review_verdict'] or '-'}"
    )
    return (
        f"release task {task_id} status={status or 'missing'}（stage={stage_text}，"
        f"S2 review={review_text}）；合法窗口：accepted 或 submitted"
        "（legacy），或 pipeline:release 的 S3 publish 阶段 in_progress 且 "
        "S2 review 已 PASS/PASS_WITH_RISK。下一步：mf task show "
        f"{task_id} --stages 查看阶段；S3 由 maintainer 在阶段会话 start/submit，"
        "不得手工改任务状态或拆分发布卡"
    )


def _git_observation(path: Path | None) -> dict[str, Any]:
    """观察交付库 worktree 的 branch/commit/dirty（不切换、不写仓库）。"""
    if path is None or not _is_git_repo(path):
        return {
            "is_repo": False,
            "branch": None,
            "commit": None,
            "dirty": None,
            "detached": False,
        }
    branch_result = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = (
        branch_result.stdout.strip()
        if branch_result is not None and branch_result.returncode == 0
        else None
    )
    detached = branch == "HEAD"
    commit_result = _git(path, "rev-parse", "HEAD")
    commit = (
        commit_result.stdout.strip()
        if commit_result is not None and commit_result.returncode == 0
        else None
    )
    status_result = _git(path, "status", "--porcelain")
    dirty = (
        bool(status_result.stdout.strip())
        if status_result is not None and status_result.returncode == 0
        else None
    )
    return {
        "is_repo": True,
        "branch": None if detached else branch,
        "commit": commit,
        "dirty": dirty,
        "detached": detached,
    }


def _freeze_task_version(item):
    if item.get("source") == "r5":
        return item.get("release_version") or item.get("target_version")
    return item.get("release_version")


def _requirement_digest(req):
    payload = json.dumps(req, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _published_requirements(existing, version):
    """Only the latest earlier publication of each requirement is evidence."""
    history = {}
    for entry in existing:  # release_manifests sorts by version and filters by roadmap
        prior = entry["version"]
        data = entry["data"]
        if (
            data.get("published") is not True or data.get("status") != "published"
            or _is_prerelease(prior) or _version_parts(prior) >= _version_parts(version)
            or Path(entry["manifest"]).name != f"RELEASE-{prior}.yaml"
        ):
            continue
        for snapshot in data.get("requirements") or []:
            if isinstance(snapshot, dict) and snapshot.get("id"):
                history[snapshot["id"]] = (prior, snapshot)
    return history


def _requirement_scope(requirements, tasks, existing, roadmap, version):
    """Use structured links only. Unresolved ownership stays inside the gate."""
    from .task_links import requirement_task_ids, valid_task_version

    history = _published_requirements(existing, version)
    by_id = {task["id"]: task for task in tasks if task.get("id")}
    inputs = {}
    for key, task in by_id.items():
        for ref in (task.get("inputs") or {}).get("requirements") or []:
            if isinstance(ref, str):
                inputs.setdefault(ref, set()).add(key)
    scope = []
    for req in requirements:
        rid = req["id"]
        links = requirement_task_ids(req)
        ambiguous = links is None
        ids = set(links or []).union(inputs.get(rid, ()))
        versions = set()
        target = req.get("target_version")
        if isinstance(target, str):
            target = target.removeprefix(roadmap + "/")
        if valid_task_version(target):
            versions.add(target)
        elif "target_version" in req:
            ambiguous = True
        active = {}
        for key in sorted(ids):
            task = by_id.get(key)
            if not task or task.get("status") == "cancelled" or (
                task.get("_exclusion") or {}
            ).get("state") == "superseded":
                ambiguous |= key in (links or [])
                continue
            bound = _freeze_task_version(task)
            active[key] = bound
            if valid_task_version(bound):
                versions.add(bound)
            else:
                ambiguous = True

        prior, snapshot = history.get(rid, (None, {}))
        matches = prior and all(
            field in snapshot and snapshot[field] == req.get(field)
            for field in ("title", "status", "priority")
        )
        if "sha256" in snapshot:
            matches = matches and snapshot["sha256"] == _requirement_digest(req)

        reason = "unresolved"
        if version in versions:
            reason = "current_version"
        elif not ambiguous and len(versions) <= 1:
            bound = next(iter(versions), None)
            if bound and _version_parts(bound) > _version_parts(version):
                reason = "future_version"
            elif matches and (not versions or versions == {prior}):
                reason = "already_published"
            elif prior and not matches:
                reason = "changed_since_publication"
        scope.append({
            "id": rid, "status": req.get("status"), "reason": reason,
            "included": reason not in {"future_version", "already_published"},
            "target_version": target, "tasks": active, "published_version": prior,
        })
    return scope


def release_freeze(
    project: str | Path,
    *,
    version: str | None = None,
    note: str | None = None,
    force: bool = False,
    reason: str | None = None,
    approved_by: str | None = None,
    source_dir: str | Path | None = None,
    task: str | None = None,
    require_preflight: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """冻结发布版本并写 release 清单（MFP-0028/0118）。

    ``require_preflight=True`` 时，已存在的失败 preflight 记录会阻止冻结
    （MFP-0118 N7）；无记录时允许（正常顺序 freeze → preflight → 发布）。

    边界（MFP-0126 R2）：preflight 记录是本地状态，不是防篡改安全边界；
    信任边界=同一 OS 用户。CLI 默认 ``require_preflight=True``；本 API 默认
    ``False`` 属内部语义，调用方负责门禁。签名/密钥锚留 R4。
    """
    if dry_run and force:
        raise VerifyError("只读预演不接受 --force")
    errors: list[str] = []

    def gate_error(message):
        if not dry_run:
            raise VerifyError(message)
        errors.append(message)

    contract = resolve_contract(project)
    state = read_current(contract)
    roadmap_id = str(state.get("roadmap") or "R1")
    roadmap_data = _load_yaml(contract / "roadmap" / "ROADMAP.yaml")
    roadmap = next(
        (item for item in roadmap_data.get("roadmaps") or [] if item.get("id") == roadmap_id),
        {},
    )
    version = version or str(roadmap.get("version_target") or "0.0.0")
    _x, _y, _z = _version_parts(str(version))
    version_match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?", str(version))
    if version_match is None:
        raise VerifyError(f"版本必须形如 x.y.z[-pre]: {version}")
    tasks = _tasks(contract, roadmap_id)
    for item in tasks:
        relation = item.get("_exclusion")
        if not relation:
            continue
        bound = _freeze_task_version(item)
        in_scope = not bound or bound == version
        if item.get("id") == task or (
            relation["state"] == "unverified" and in_scope and item.get("status") != "cancelled"
        ):
            raise VerifyError(superseded.explain(relation))
    if require_preflight:
        # MFP-0118 N7：已存在失败 preflight 记录时禁止继续冻结；
        # 无记录时允许（正常顺序为 freeze -> preflight -> check/发布）。
        record_file = preflight_record_path(contract, str(version))
        if record_file is not None and record_file.is_file():
            try:
                record_data = _load_yaml(record_file)
            except VerifyError:
                record_data = {}
            if record_data.get("ok") is not True:
                if (contract / "release" / f"RELEASE-{version}.yaml").is_file():
                    recovery = f"核实已有清单，修复后重跑 mf release preflight --version {version}"
                else:
                    recovery = (
                        "尚无冻结清单。核实失败原因，若因提前预检或记录损坏，执行 "
                        f'mf release preflight --reset --version {version} --reason "<实际原因>"，'
                        "再预演和冻结。冻结后取得发布授权，重新执行 mf release preflight 和 check"
                    )
                gate_error(f"版本 {version} 存在失败的发布 preflight 记录或记录损坏，{recovery}")
    version_major = int(version_match.group(1))
    version_minor = int(version_match.group(2))
    version_patch = int(version_match.group(3))
    expected_major, major_source = _declared_major(roadmap, roadmap_id)
    expected_minor, minor_source = _roadmap_minor(roadmap, roadmap_id)
    warnings: list[str] = []
    if major_source not in {"version_major", "version_range"}:
        warnings.append(
            f"路标 {roadmap_id} 未声明 version_major/version_range；"
            f"按旧规则 R{{n}}=MAJOR 推导 x={expected_major}"
        )

    try:
        from .roadmap import is_p1_p6

        structured = is_p1_p6(contract, roadmap_id)
    except Exception:
        structured = False

    override: dict[str, Any] | None = None
    version_errors = []
    if version_major != expected_major:
        version_errors.append(
            f"路标 {roadmap_id} 声明版本 MAJOR={expected_major}（{major_source}），"
            f"与版本 {version} 不一致"
        )
    if expected_minor is not None and version_minor != expected_minor:
        version_errors.append(
            f"路标 {roadmap_id} 声明版本 MINOR={expected_minor}（{minor_source}），"
            f"与版本 {version} 不一致"
        )
    if version_errors:
        detail = "；".join(version_errors)
        if structured:
            raise VerifyError(
                f"版本不符合 x.y.z=V.R.patch：{detail}；R2+ 版本映射不允许 --force 绕过"
            )
        if not force:
            raise VerifyError(
                f"{detail}；用 --force --reason ... --approved-by ... 才能冻结"
            )
        if not reason or not approved_by:
            raise VerifyError(
                "版本不一致的 --force 冻结必须记录 --reason 与 --approved-by（可审计例外）"
            )
        override = {
            "reason": reason,
            "approved_by": approved_by,
            "version": version,
            "roadmap": roadmap_id,
            "expected_major": expected_major,
            "expected_minor": expected_minor,
            "declared_by": major_source,
            "at": _now(),
        }
    phase = str(state.get("phase") or "P1")
    phase_status = str(state.get("phase_status") or "")
    stage_error = release_stage_policy(phase, phase_status, version)
    if stage_error:
        # 阶段门属用户门禁：--force 只能绕过技术校验，不能绕过阶段策略
        raise VerifyError(stage_error)

    kind = _release_kind(version)
    existing = release_manifests(contract, roadmap_id)
    if structured:
        # SPEC-R2-VERSION §7.2：x.y.0 首发、z 严格递增、同版本重复拒绝。
        if any(entry["version"] == version for entry in existing):
            raise VerifyError(f"版本 {version} 已冻结（同版本重复冻结拒绝）")
        formal = [entry for entry in existing if not _is_prerelease(entry["version"])]
        same_line = [
            entry
            for entry in formal
            if _version_parts(entry["version"])[:2] == (version_major, version_minor)
        ]
        if kind == "prerelease":
            if version_patch != 0:
                raise VerifyError(
                    f"P3 预发布版本必须为 x.y.0-alpha/beta/rc.N：{version}"
                )
        elif kind == "first":
            if same_line:
                raise VerifyError(
                    f"路标 {roadmap_id} 已有 {version_major}.{version_minor}.x 正式发布；"
                    f"x.y.0 只能作为首发，后续维护版本必须 z≥1"
                )
        else:
            if not any(_version_parts(entry["version"])[2] == 0 for entry in same_line):
                raise VerifyError(
                    f"路标 {roadmap_id} 首个正式发布必须为 "
                    f"{version_major}.{version_minor}.0（当前 {version}）"
                )
            patches = [_version_parts(entry["version"])[2] for entry in same_line]
            if version_patch in patches:
                raise VerifyError(f"版本 {version} 已冻结（同版本重复冻结拒绝）")
            if version_patch < max(patches):
                raise VerifyError(
                    f"维护版本必须严格递增：已有 {version_major}.{version_minor}.{max(patches)}，"
                    f"不能冻结 {version}"
                )

    # MFP-0028：冻结前校验交付库版本单源；不一致时失败，不得静默沿用旧版本号。
    # 版本一致性属技术校验，--force 不可绕过。
    # MFP-0119：--task 的任务卡 project_dir/delivery 可绑定交付库（低于 --source-dir）。
    source = _resolve_source_dir(
        source_dir,
        contract,
        release_task=str(task) if task is not None else None,
        roadmap_id=roadmap_id,
    )
    if source is not None:
        failures = [item for item in delivery_version_checks(source, version) if not item["ok"]]
        if failures:
            detail = "；".join(
                f"{item['name']}="
                f"{item['actual'] if item['actual'] is not None else '缺失'}（期望 {item['expected']}）"
                for item in failures
            )
            raise VerifyError(
                f"版本一致性校验失败（MFP-0028）：{detail}；"
                "同步 pyproject/源码版本/RELEASE-NOTES/delivery.yaml 后再冻结"
            )

    # 分支观察与校验（branch-aware 最小模型，SPEC-R2-VERSION §7.2/§10）。
    observed = _git_observation(source or contract)
    maintenance_branch = str(state.get("maintenance_branch") or "") or None
    branch = observed["branch"]
    branch_override: dict[str, Any] | None = None
    if observed["is_repo"]:
        branch_error: str | None = None
        if observed["detached"]:
            branch_error = "detached HEAD 不允许冻结发布；请切换到 main 或维护分支"
        elif branch is None:
            warnings.append("git 仓库无法解析当前分支（如空仓库/未提交）；branch 记录为 null")
        elif maintenance_branch and branch != maintenance_branch:
            branch_error = (
                f"当前分支 {branch or 'detached'} 与已记录维护分支 "
                f"{maintenance_branch} 不一致"
            )
        elif not maintenance_branch and branch != "main":
            branch_error = (
                f"当前分支 {branch or 'detached'} 不是 main；"
                "P5 使用维护分支时必须先 mf roadmap branch --use ... --approved-by <user>"
            )
        if branch_error:
            if not dry_run:
                ledger_append(
                    contract,
                    {
                        "event": "release.branch.deny",
                        "roadmap": roadmap_id,
                        "version": version,
                        "branch": branch,
                        "expected": maintenance_branch or "main",
                        "reason": branch_error,
                    },
                )
            if not force:
                gate_error(branch_error)
            if force and (not reason or not approved_by):
                raise VerifyError(
                    branch_error + "；--force 冻结分支例外必须记录 --reason 与 --approved-by"
                )
            branch_override = {
                "reason": reason,
                "approved_by": approved_by,
                "branch": branch,
                "expected": maintenance_branch or "main",
                "at": _now(),
            }
    else:
        warnings.append("无法观察 git 分支（交付库/契约库不是 git 仓库）；branch 记录为 null")

    # release task 链接：R2+ 正式发布必须 --task，任务须 accepted/submitted 且 release_version 匹配。
    release_task_override: dict[str, Any] | None = None
    if task is not None:
        task_error = _release_task_error(contract, roadmap_id, str(task), version)
        if task_error:
            gate_error(task_error)
    elif structured and kind != "prerelease":
        message = (
            f"R2+ 正式发布必须用 --task <release-task> 链接发布任务；"
            f"任务需 release_version={version}"
        )
        if not force:
            raise VerifyError(message)
        if not reason or not approved_by:
            raise VerifyError(message + "；--force 例外必须记录 --reason 与 --approved-by")
        release_task_override = {
            "reason": reason,
            "approved_by": approved_by,
            "at": _now(),
        }

    requirements = _requirements(contract)
    roadmap_reqs = [req for req in requirements if req.get("roadmap") == roadmap_id]
    requirement_scope = _requirement_scope(roadmap_reqs, tasks, existing, roadmap_id, version)
    scoped_reqs = [
        req for req, decision in zip(roadmap_reqs, requirement_scope, strict=True)
        if decision["included"]
    ]
    bad_reqs = [req for req in scoped_reqs if req.get("status") not in RELEASE_STATUSES]
    bugs = _bugs(contract)
    blockers = [
        bug
        for bug in bugs
        if bug.get("status") in {"open", "triaged", "in_progress", "reopened", "verifying"}
        and bug.get("severity") in {"blocker", "critical"}
        and bug.get("roadmap") in {None, roadmap_id}
    ]
    # 0141 聚合门去噪（REL-R14）：draft/superseded/管理卡/其他版本卡不阻断，
    # 记录 manifest.gate_relaxed + ledger。INV-6：无 release_version 的同 roadmap
    # 未完成任务仍按"发布相关"保持严格（不得以"非发布相关"放宽）。
    linked_id = str(task) if task is not None else None
    gate_relaxed: list[dict[str, Any]] = []
    unfinished: list[dict[str, Any]] = []
    for item in tasks:
        item_id = str(item.get("id") or "")
        status = str(item.get("status") or "")
        if status in {"accepted", "cancelled"}:
            continue
        if item_id == linked_id:
            pipeline_state = _release_pipeline_state(item)
            if status == "submitted" or (
                status == "in_progress" and pipeline_state["publish_window"]
            ):
                continue
        if status == "draft" or (item.get("_exclusion") or {}).get("state") == "superseded":
            gate_relaxed.append(
                {"task": item_id, "status": status, "reason": "draft_or_superseded"}
            )
            continue
        if (
            str(item.get("kind") or "") in MANAGER_CARD_KINDS
            and (
                str(item.get("executor_role") or "") == "manager"
                or str(item.get("owner_role") or "") == "manager"
            )
        ):
            gate_relaxed.append(
                {"task": item_id, "status": status, "reason": "manager_card"}
            )
            continue
        item_version = str(_freeze_task_version(item) or "")
        if item_version and item_version != str(version):
            gate_relaxed.append(
                {"task": item_id, "status": status, "reason": "other_version"}
            )
            continue
        # INV-6：release_version 为空或等于目标版本 → 发布相关，保持严格。
        unfinished.append(item)
    if task is not None:
        conflicts = [
            item
            for item in tasks
            if str(item.get("id")) != linked_id
            and str(item.get("release_version") or "") == str(version)
            and str(item.get("status") or "") not in {"cancelled", "draft"}
            and "_exclusion" not in item
        ]
        if conflicts:
            raise VerifyError(
                "发布单卡（REL-R12）：版本 "
                f"{version} 存在未取消的其他发布卡: "
                + ", ".join(str(item.get("id")) for item in conflicts)
                + "；先核实替代关系并用 mf task supersede 处置后重试，不得拆分发布授权"
            )
    if bad_reqs:
        errors.append(f"{len(bad_reqs)} 个需求未达到 verified/released/deferred/rejected")
    if blockers:
        errors.append(f"{len(blockers)} 个 blocker/critical BUG 未关闭")
    if unfinished:
        errors.append(
            f"{len(unfinished)} 个发布相关任务未验收: "
            + ", ".join(str(item.get("id")) for item in unfinished)
        )
    for item in gate_relaxed:
        warnings.append(
            "发布聚合门放宽（不阻断，需审计）: "
            f"{item['task']} status={item['status']} reason={item['reason']}"
        )
    if errors and not force and not dry_run:
        raise VerifyError("；".join(errors) + "；确认后用 --force")

    vr = [
        item
        for item in list_verifications(project)
        if item.get("roadmap") in {None, roadmap_id}
    ]
    scoped_bugs = [
        bug_item
        for bug_item in bugs
        if bug_item.get("roadmap") in {None, roadmap_id}
    ]
    # A4 INV-4：发布门禁使用真实 workspace 与 contract 证据。
    from .workspace import find_workspace_root

    workspace_root = find_workspace_root(contract)
    if workspace_root is None and (
        contract / "workspace" / "mf.workspace.yaml"
    ).is_file():
        workspace_root = contract.parent
    contract_observed = _git_observation(contract)
    contract_evidence = {
        "root": str(workspace_root) if workspace_root is not None else None,
        "is_workspace": workspace_root is not None,
        "branch": contract_observed["branch"],
        "commit": contract_observed["commit"],
        "dirty": contract_observed["dirty"],
    }
    contract_override: dict[str, Any] | None = None
    if workspace_root is None:
        message = (
            "发布门禁缺少真实 workspace 与 contract 证据"
            "（未找到 workspace.yaml 或 workspace manifest）"
        )
        if not force:
            gate_error(message + "；确认后用 --force --reason ... --approved-by ...")
        if force and (not reason or not approved_by):
            raise VerifyError(message + "；--force 例外必须记录 --reason 与 --approved-by")
        contract_override = {"reason": reason, "approved_by": approved_by, "at": _now()}
    elif contract_observed["dirty"]:
        warnings.append(
            "contract 工作树 dirty：发布前先 mf upgrade 同步并 commit"
            "（release 记录未提交状态）"
        )

    if dry_run:
        excluded = {row["task"]: row["reason"] for row in gate_relaxed}
        return {
            "dry_run": True, "ok": not errors, "errors": errors, "warnings": warnings,
            "roadmap": roadmap_id, "version": version, "release_task": linked_id,
            "tasks": [
                {"id": row["id"], "status": row.get("status"),
                 "version": _freeze_task_version(row),
                 "included": row["id"] not in excluded,
                 "reason": excluded.get(row["id"]) or ("unfinished" if row in unfinished else "in_scope")}
                for row in tasks
            ],
            "unfinished": [row["id"] for row in unfinished],
            "blocking_bugs": [row["id"] for row in blockers],
            "requirement_scope": requirement_scope,
            "blocking_requirements": [row["id"] for row in bad_reqs],
        }

    manifest = {
        "schema": 2,
        "project_version": version,
        "roadmap": roadmap_id,
        "roadmap_version_target": roadmap.get("version_target"),
        "stage": {"phase": phase, "phase_status": phase_status},
        "kind": kind,
        "branch": branch,
        "commit": observed["commit"],
        "worktree_dirty": observed["dirty"],
        "maintenance_branch": maintenance_branch,
        "release_task": str(task) if task is not None else None,
        "approved_by": approved_by,
        "frozen_at": _now(),
        "status": "frozen",
        "published": False,
        "contract": contract_evidence,
        "note": note or "冻结不等于发布；发布需另行授权",
        "requirement_scope": requirement_scope,
        "requirements": [
            {
                "sha256": _requirement_digest(req),
                "id": req.get("id"),
                "title": req.get("title"),
                "status": req.get("status"),
                "priority": req.get("priority"),
            }
            for req in scoped_reqs
        ],
        "tasks": {
            "total": len(tasks),
            "accepted": sum(
                item.get("status") == "accepted" and "_exclusion" not in item for item in tasks
            ),
            "unfinished": [item.get("id") for item in unfinished],
        },
        "verification": {
            "total": len(vr),
            "results": {
                result: len([item for item in vr if item.get("result") == result]) for result in RESULTS
            },
            "records": [item.get("id") for item in vr],
        },
        "known_issues": [
            {
                "id": bug.get("id"),
                "severity": bug.get("severity"),
                "status": bug.get("status"),
                "title": bug.get("title"),
            }
            for bug in scoped_bugs
            if bug.get("status") not in {"closed", "wontfix", "deferred"}
        ],
    }
    if override is not None:
        manifest["override"] = override
    if branch_override is not None:
        manifest["branch_override"] = branch_override
    if release_task_override is not None:
        manifest["release_task_override"] = release_task_override
    if contract_override is not None:
        manifest["contract_override"] = contract_override
    if gate_relaxed:
        # 0141：聚合门放宽必须显式、可审计（manifest + ledger）。
        manifest["gate_relaxed"] = gate_relaxed
    if warnings:
        manifest["warnings"] = warnings
    path = contract / "release" / f"RELEASE-{version}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")
    state["release"] = {
        "version": version,
        "manifest": str(path.relative_to(contract)),
        "branch": branch,
        "frozen_at": manifest["frozen_at"],
    }
    state["release_status"] = "frozen"
    write_current(contract, state)
    refresh_current(contract)
    # INV-4：contract_override 也必须进入 ledger，便于审计追溯原因与批准人。
    has_override = any(
        item is not None
        for item in (override, branch_override, release_task_override, contract_override)
    )
    ledger_append(
        contract,
        {
            "event": "release.freeze",
            "version": version,
            "roadmap": roadmap_id,
            "kind": kind,
            "branch": branch,
            "release_task": str(task) if task is not None else None,
            "force": has_override,
            "override_reason": reason if has_override else None,
            "approved_by": approved_by if has_override else None,
        },
    )
    if gate_relaxed:
        ledger_append(
            contract,
            {
                "event": "release.gate.relaxed",
                "version": version,
                "tasks": gate_relaxed,
                "reason": "REL-R14 聚合门去噪（仅记录，不阻断）",
            },
        )
    return {
        "version": version,
        "roadmap": roadmap_id,
        "stage": {"phase": phase, "phase_status": phase_status},
        "kind": kind,
        "branch": branch,
        "commit": observed["commit"],
        "maintenance_branch": maintenance_branch,
        "release_task": str(task) if task is not None else None,
        "contract": contract_evidence,
        "manifest": str(path),
        "manifest_relative": str(path.relative_to(contract)),
        "published": False,
        "known_issues": len(manifest["known_issues"]),
        "warnings": warnings,
    }


def show_release(project: str | Path, version: str | None = None) -> dict[str, Any]:
    contract = resolve_contract(project)
    state = read_current(contract)
    release = state.get("release") or {}
    if version is None:
        version = release.get("version")
    if not version:
        raise VerifyError("没有已冻结的发布版本；先运行 mf release freeze")
    manifest_relative = (
        release.get("manifest")
        if str(release.get("version")) == str(version)
        else None
    )
    path = contract / str(manifest_relative) if manifest_relative else contract / "release" / f"RELEASE-{version}.yaml"
    if not path.is_file():
        path = contract / "release" / f"RELEASE-{version}.yaml"
    if not path.is_file():
        raise VerifyError(f"发布清单不存在: {path}")
    data = _load_yaml(path)
    return data


SECURITY_CARD_SECTIONS = (
    "安全卡版本",
    "信任边界",
    "攻击者能力",
    "可证明的 fail_closed 范围",
    "不可防范围（残余风险）",
    "风险接受人",
    "验证证据",
)


def security_card_check(path: str | Path) -> dict[str, Any]:
    """校验安全卡模板/内容（MFP-0041 A1；v2 见 MFP-0046/SPEC-005 R4）。

    fail_closed 只写可证明范围；必须写明不可防残余与风险接受人；
    v2 要求 schema/版本标记与可执行验证证据（测试节点/命令/digest）。
    """
    card = Path(path).expanduser()
    if not card.is_file():
        raise VerifyError(f"安全卡不存在: {card}")
    text = card.read_text(encoding="utf-8")
    errors: list[str] = []
    for section in SECURITY_CARD_SECTIONS:
        match = re.search(
            rf"^##\s*{re.escape(section)}\s*$(.*?)(?=^##\s|\Z)",
            text,
            re.MULTILINE | re.DOTALL,
        )
        if match is None or not match.group(1).strip():
            errors.append(f"缺少或为空: {section}")
    if not re.search(r"(schema\s*[:：]\s*2|card_version\s*[:：]\s*2|安全卡\s*v2)", text):
        errors.append("安全卡 v2 需要版本标记（schema: 2 / card_version: 2 / 安全卡 v2）")
    evidence_match = re.search(
        r"^##\s*验证证据\s*$(.*?)(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL
    )
    if evidence_match is not None:
        evidence = evidence_match.group(1)
        executable = re.search(
            r"(pytest|tests?/|python|mf\s|https?://|CI|命令|digest|sha256)",
            evidence,
            re.IGNORECASE,
        )
        if executable is None:
            errors.append("验证证据必须包含可执行证据（pytest 节点/命令/CI/digest），不能只写文件名")
    if re.search(r"完全防|不可绕过|100%\s*(防护|安全)|绝对安全", text):
        errors.append("fail_closed 只能写可证明范围，不得声称完全防护/不可绕过")
    if re.search(r"接受人\s*[:：]\s*$", text, re.MULTILINE):
        errors.append("风险接受人不能为空")
    return {"ok": not errors, "path": str(card), "errors": errors}
