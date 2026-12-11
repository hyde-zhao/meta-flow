"""Meta Flow 改进包（MFP）：创建、校验、提交与源码导入。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import __version__, global_store
from .workspace import resolve_contract

MFP_DIR = "improvements"
LOCAL_DIR = Path(".meta-flow/improvements")
RECORD_KINDS = {"bug": "BUG", "requirement": "REQ", "change": "CHG"}
SAFE_MFP_ID_RE = re.compile(
    r"^MFP-(?:[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*-)?[0-9]{4}$"
)
SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$")
SENSITIVE_RE = re.compile(
    r"(?i)(password|passwd|api[_-]?key|secret|token|BEGIN [A-Z ]*PRIVATE KEY)"
)

# MFP 粒度/合并/去重规则（ROLE-R21 / SPEC-R3-ROLE §3.4）
MFP_GRANULARITY_RULES = """\
MFP 粒度/合并规则（ROLE-R21）
--------------------------------
* 创建前先搜索：mf improve list --active 或调用 dedup_check()
* 合并条件：同一主题/机制/验收范围 -> 扩展现有 MFP，不新建
* 拆分条件：不同根因、处理路径、负责人或验收范围才拆
* 不可拆分：角色差异、文件差异、症状差异不构成拆分理由
* 单 MFP 可覆盖：用 context.affected / 评估对象涵盖多角色/多文件
* 提交前检查：再次确认无重复/可合并 MFP（mf improve list --active）
--------------------------------"""


def _safe_mfp_id(value: str) -> str:
    """MFP ID 白名单：拒绝路径分隔/穿越（N3 归档安全面，R8）。"""
    mfp_id = str(value or "").strip()
    if not SAFE_MFP_ID_RE.fullmatch(mfp_id):
        raise ImproveError(f"MFP ID 非法: {value!r}；必须形如 MFP-<project>-<seq>|MFP-<seq>", 3)
    return mfp_id


def _safe_project(value: str) -> str:
    project = str(value or "").strip()
    if not SAFE_PROJECT_RE.fullmatch(project) or project in {".", ".."}:
        raise ImproveError(f"MFP 来源项目名非法: {value!r}", 3)
    return project


SAFE_RECORD_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _safe_record_ref(value: str) -> str:
    """MFP 记录引用白名单：拒绝路径分隔/穿越（N14）。"""
    ref = str(value or "").strip()
    if not SAFE_RECORD_REF_RE.fullmatch(ref) or ".." in ref:
        raise ImproveError(f"MFP 记录引用非法: {value!r}", 3)
    return ref


def _mfp_subdir(source_root: Path, name: str, *, create: bool = False) -> Path:
    """返回 improvements/<name>，拒绝符号链接/越界目录（N14）。"""
    base = (source_root / MFP_DIR).resolve()
    directory = source_root / MFP_DIR / name
    if directory.is_symlink():
        raise ImproveError(f"MFP 目录不得为符号链接: {directory}", 3)
    if not directory.resolve(strict=False).is_relative_to(base):
        raise ImproveError(f"MFP 目录越界: {directory}", 3)
    if directory.exists() and not directory.is_dir():
        raise ImproveError(f"MFP 目录不是目录: {directory}", 3)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def _mfp_file(directory: Path, filename: str) -> Path:
    """返回 directory/filename，拒绝分隔符/符号链接/嵌套逃逸（N14）。"""
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
        raise ImproveError(f"MFP 文件名非法: {filename!r}", 3)
    target = directory / filename
    if target.is_symlink():
        raise ImproveError(f"MFP 文件不得为符号链接: {target}", 3)
    if not target.resolve(strict=False).is_relative_to(directory.resolve()):
        raise ImproveError(f"MFP 文件路径越界: {target}", 3)
    return target


class ImproveError(Exception):
    """改进包操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ImproveError(f"缺少文件: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ImproveError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ImproveError(f"{path} 顶层必须是映射")
    return data


def _dump(path: Path, data: dict[str, Any]) -> None:
    """原子写入 YAML：先写同目录临时文件再 rename，失败不改动原文件（N5）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


# 生命周期/移动等易变字段不参与“内容 digest”，用于同 ID 同内容幂等判断（D2-3）。
_VOLATILE_MFP_KEYS = {
    "digest",
    "status",
    "submitted_at",
    "inbox_ref",
    "imported_from",
    "imported_at",
    "lifecycle",
    "original_id",
    "source_project",
    "renumbered_at",
    "renumber_reason",
    "archive_ref",
    "archived_at",
    "triage",
    "source_record",
    "classification",
}


def _content_digest(data: dict[str, Any]) -> str:
    """MFP 内容 digest：剔除生命周期/状态/移动元数据后的规范 YAML。"""
    body = {
        key: value
        for key, value in data.items()
        if key not in _VOLATILE_MFP_KEYS and not str(key).startswith("_")
    }
    text = yaml.safe_dump(body, sort_keys=True, allow_unicode=True)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _same_content(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """仅比较规范内容；不信任可能过期的已存 digest 字段。"""
    return _content_digest(left) == _content_digest(right)


def _next_id(directory: Path, prefix: str = "MFP") -> str:
    pattern = re.compile(rf"^{prefix}-([0-9]{{4}})\.yaml$")
    numbers = [
        int(match.group(1))
        for path in directory.glob(f"{prefix}-*.yaml")
        if (match := pattern.fullmatch(path.name))
    ]
    return f"{prefix}-{max(numbers, default=0) + 1:04d}"


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", value.strip()).strip("-").lower()
    return cleaned or "project"


def _next_local_id(directory: Path, project_id: str) -> str:
    """生产项目本地 MFP ID：``MFP-<project>-<seq>``（INFO-FLOWS §3.2）。"""
    slug = _slug(project_id)
    pattern = re.compile(rf"^MFP-{re.escape(slug)}-([0-9]{{4}})\.yaml$")
    numbers = [
        int(match.group(1))
        for path in directory.glob(f"MFP-{slug}-*.yaml")
        if (match := pattern.fullmatch(path.name))
    ]
    return f"MFP-{slug}-{max(numbers, default=0) + 1:04d}"


# ID 命名空间（DP §3.1A）：meta-flow ``MFP-<seq>``；生产 ``MFP-<project_id>-<seq>``。
_PROJECT_ID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
_PROJECT_QUALIFIED_ID_RE = re.compile(
    r"^MFP-([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)-([0-9]{4})$"
)


def _project_id_segment(project_id: str) -> str:
    """MFP ID 中使用的 project_id：原样保留（允许连字符），不得 slug 化/截断。"""
    project = _safe_project(project_id)
    if not _PROJECT_ID_SEGMENT_RE.fullmatch(project):
        raise ImproveError(
            f"project_id 含无法写入 MFP ID 的字符: {project!r}；"
            "MFP ID 项目段只允许字母/数字/连字符",
            3,
        )
    return project


def _is_project_qualified_id(mfp_id: str) -> bool:
    return bool(_PROJECT_QUALIFIED_ID_RE.fullmatch(mfp_id))


def _id_project(mfp_id: str) -> str | None:
    match = _PROJECT_QUALIFIED_ID_RE.fullmatch(mfp_id)
    return match.group(1) if match else None


def _next_project_id(directory: Path, project_id: str) -> str:
    """为生产项目分配 ``MFP-<project_id>-<seq>``（project_id 原样保留）。"""
    segment = _project_id_segment(project_id)
    return _next_id(directory, prefix=f"MFP-{segment}")


def _project_kind_of(project: str | Path) -> str:
    return project_kind(project)


def _workspace_root_for(project_path: Path) -> Path | None:
    """返回项目所属 workspace 根；standalone install 返回 None。"""
    local = project_path / ".meta-flow" / "workspace.yaml"
    if local.is_file():
        return project_path
    # contract 根：父目录即 workspace 根（contract_dir 指向自身时）。
    if (project_path / ".meta-flow" / "role.yaml").is_file() and (
        project_path / "workspace"
    ).is_dir():
        parent = project_path.parent
        parent_ws = parent / ".meta-flow" / "workspace.yaml"
        if parent_ws.is_file():
            try:
                data = _load(parent_ws)
            except ImproveError:
                return None
            registered = str(data.get("contract_dir") or "")
            candidate = (parent / registered).resolve() if registered else None
            if candidate == project_path.resolve():
                return parent
    install_path = project_path / ".meta-flow" / "install.yaml"
    if install_path.is_file():
        try:
            data = _load(install_path)
        except ImproveError:
            return None
        parent = data.get("workspace_root")
        if parent:
            candidate = Path(str(parent)).expanduser().resolve()
            if (candidate / ".meta-flow" / "workspace.yaml").is_file():
                return candidate
    return None


def _workspace_registered_production(project_path: Path) -> bool:
    """production 命名空间仅用于已注册子项目的工作区（多子项目 production）。"""
    workspace = _workspace_root_for(project_path)
    if workspace is None:
        return False
    try:
        data = _load(workspace / ".meta-flow" / "workspace.yaml")
    except ImproveError:
        return False
    subprojects = data.get("subprojects") or []
    return bool(subprojects)


def _namespace_kind(project_path: Path) -> str:
    """MFP 命名空间：workspace production 用项目限定 ID；其余（含 standalone）用 MFP-<seq>。"""
    kind = _project_kind_of(project_path)
    if kind == "production" and not _workspace_registered_production(project_path):
        return "meta-flow"
    return kind


def namespace_kind(project: str | Path) -> str:
    """公开入口：MFP 路径/ID 命名空间判定（不含 contract 路径清理语义）。"""
    return _namespace_kind(Path(project).expanduser().resolve())


def project_identity(project: str | Path) -> tuple[str, str, Path]:
    """公开的身份解析入口：返回 (project_id, project_kind, project_path)。"""
    return _project_identity(project)


def _project_identity(project: str | Path) -> tuple[str, str, Path]:
    """返回 (project_id, project_kind, project_path)。

    身份只从注册来源解析：workspace.yaml / contract workspace registry /
    install.yaml。contract 路径不得按目录名（``quant-contract``→``quant``）
    推导 project_id（BUG-0036）；缺失注册时 fail-closed。
    """
    project_path = Path(project).expanduser().resolve()
    project_id, _root = _project_meta(project_path)
    kind = _project_kind_of(project_path)
    return project_id, kind, project_path


def _contract_improvement_dir(contract: Path) -> Path:
    return contract / MFP_DIR


def _production_contract_mfp(contract: Path, mfp_id: str) -> Path:
    return _contract_improvement_dir(contract) / f"{mfp_id}.yaml"


def _ledger_move(
    contract: Path | None,
    *,
    mover_role: str,
    source_project: str,
    mfp_id: str,
    action: str,
    target_project: str | None = None,
    target_dir: str | None = None,
    status: str = "committed",
    original_id: str | None = None,
    reason: str | None = None,
    dedupe_key: str | None = None,
    authorized_by: str | None = None,
) -> bool:
    """写 ``mfp.moved`` 审计事件；无法解析 contract 时由调用方决定失败策略。"""
    if contract is None:
        return False
    from .state import ledger_append

    event: dict[str, Any] = {
        "event": "mfp.moved",
        "mover_role": mover_role,
        "source_project": source_project,
        "mfp_id": mfp_id,
        "action": action,
        "target_project": target_project,
        "target_dir": target_dir,
        "status": status,
        "at": _now(),
        "dedupe_key": dedupe_key or f"{source_project}:{mfp_id}",
        "original_id": original_id,
        "reason": reason,
    }
    if authorized_by is not None:
        event["authorized_by"] = authorized_by
    ledger_append(contract, event)
    return True


def _path_for_ledger(path: Path, base: Path) -> str:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(path)


def _is_contract_root(project: Path) -> bool:
    """contract 根判定：manager role 标记 + workspace/ 设计区（不依赖目录名）。"""
    return (project / ".meta-flow" / "role.yaml").is_file() and (
        project / "workspace"
    ).is_dir()


def _contract_workspace_root(contract: Path) -> Path | None:
    """contract 根所属 workspace 根：父 workspace.yaml 的 contract_dir 精确匹配。"""
    if not _is_contract_root(contract):
        return None
    workspace = contract.parent
    manifest = workspace / ".meta-flow" / "workspace.yaml"
    if not manifest.is_file():
        return None
    data = _load(manifest)
    registered = str(data.get("contract_dir") or "").strip()
    if not registered:
        return None
    path = Path(registered).expanduser()
    candidate = path.resolve() if path.is_absolute() else (workspace / path).resolve()
    return workspace if candidate == contract else None


def _registered_contract_identity(contract: Path) -> tuple[str, str] | None:
    """contract 注册身份（BUG-0036）：workspace 注册表 → contract registry → install.yaml。

    ``pending``（``identity.PENDING``）与空值同义，视为该来源缺失并继续下一来源。
    """
    from .identity import PENDING

    workspace = _contract_workspace_root(contract)
    if workspace is not None:
        data = _load(workspace / ".meta-flow" / "workspace.yaml")
        project_id = str(data.get("project_id") or "").strip()
        if project_id and project_id != PENDING:
            return project_id, str(data.get("project_kind") or "").strip()
    registry = contract / "workspace" / "mf.workspace.yaml"
    if registry.is_file():
        data = _load(registry)
        project = data.get("project")
        if isinstance(project, dict):
            project_id = str(project.get("id") or "").strip()
            if project_id and project_id != PENDING:
                return project_id, str(project.get("kind") or "").strip()
    install_path = contract / ".meta-flow" / "install.yaml"
    if install_path.is_file():
        data = _load(install_path)
        project_id = str(data.get("project_id") or "").strip()
        if project_id and project_id != PENDING:
            return project_id, str(data.get("project_kind") or "").strip()
    return None


def _project_meta(project: Path) -> tuple[str, Path | None]:
    project = project.expanduser().resolve()
    local = project / ".meta-flow" / "workspace.yaml"
    if local.is_file():
        data = _load(local)
        return str(data.get("project_id") or project.name), project
    if _is_contract_root(project):
        # contract 身份只取注册来源；不得按目录名（quant-contract→quant）推导。
        registered = _registered_contract_identity(project)
        if registered is None:
            raise ImproveError(
                "contract 缺少已注册 project_id（install.yaml/workspace.yaml/"
                f"workspace/mf.workspace.yaml）: {project}；拒绝按目录名推导",
                3,
            )
        return registered[0], _contract_workspace_root(project) or project
    install_path = project / ".meta-flow" / "install.yaml"
    if install_path.is_file():
        install = _load(install_path)
        parent = install.get("workspace_root")
        if parent:
            parent_path = Path(str(parent)).expanduser().resolve()
            parent_local = parent_path / ".meta-flow" / "workspace.yaml"
            if parent_local.is_file():
                data = _load(parent_local)
                return str(data.get("project_id") or parent_path.name), parent_path
        return str(project.name), None
    return project.name, None


def _contract_root(project: Path) -> Path:
    project = project.expanduser().resolve()
    local = project / ".meta-flow" / "workspace.yaml"
    if local.is_file():
        data = _load(local)
        raw = data.get("contract_dir")
        if not raw:
            raise ImproveError("workspace.yaml 缺少 contract_dir")
        path = Path(str(raw)).expanduser()
        return (project / path).resolve() if not path.is_absolute() else path.resolve()
    role = project / ".meta-flow" / "role.yaml"
    if role.is_file() and (project / "workspace").is_dir():
        return project
    raise ImproveError("当前目录不是 workspace 或 contract")


def contract_dir(project: Path) -> Path:
    return _contract_root(project) / MFP_DIR


def local_dir(project: Path) -> Path:
    return project.expanduser().resolve() / LOCAL_DIR


def inbox_dir(project_id: str) -> Path:
    return global_store.global_home() / MFP_DIR / "inbox" / project_id


def drafts_dir(project_id: str) -> Path:
    """生产项目 MFP 草稿：~/.meta-flow/improvements/drafts/<project_id>/（ROLE-R20）。"""
    return global_store.global_home() / MFP_DIR / "drafts" / project_id


def project_kind(project: str | Path) -> str:
    """项目形态（ROLE-R01）：注册 project_kind 优先，缺失按注册 project_id 推导。"""
    from .identity import derive_project_kind

    path = Path(project).expanduser().resolve()
    local = path / ".meta-flow" / "workspace.yaml"
    if local.is_file():
        data = _load(local)
        pid = str(data.get("project_id") or "").strip()
        kind = str(data.get("project_kind") or "").strip()
        if kind in {"meta-flow", "production"}:
            return kind
        return derive_project_kind(pid) or "production"
    if _is_contract_root(path):
        registered = _registered_contract_identity(path)
        if registered is None:
            raise ImproveError(
                "contract 缺少已注册 project_id（install.yaml/workspace.yaml/"
                f"workspace/mf.workspace.yaml）: {path}；拒绝按目录名推导",
                3,
            )
        project_id, kind = registered
        if kind in {"meta-flow", "production"}:
            return kind
        return derive_project_kind(project_id) or "production"
    install_path = path / ".meta-flow" / "install.yaml"
    if install_path.is_file():
        data = _load(install_path)
        pid = str(data.get("project_id") or "").strip()
        kind = str(data.get("project_kind") or "").strip()
        if kind in {"meta-flow", "production"}:
            return kind
        return derive_project_kind(pid) or "production"
    return "production"


def _base_package(mfp_id: str, title: str, project_id: str, role: str) -> dict[str, Any]:
    return {
        "id": mfp_id,
        "title": title,
        "status": "draft",
        "priority": "should",
        "category": "feature",
        "classification": "undecided",
        "source": {
            "project": project_id,
            "role": role,
            "created_by": role,
            "created_at": _now(),
            "mf_version": __version__,
            "platform": sys.platform,
            "agent": role,
        },
        "problem": "",
        "context": {
            "scenario": "",
            "reproduction": [],
            "expected": "",
            "actual": "",
            "evidence": [],
            "affected": [],
        },
        "acceptance": [],
        "testing_plan": "",
        "rollback": "",
        "privacy": {"sanitized": False, "removed": []},
        "source_record": None,
        "resolution": {
            "version": None,
            "commit": None,
            "tests": [],
            "verified_by": None,
            "verified_at": None,
            "note": None,
        },
    }


def new_improvement(
    project: str | Path,
    title: str,
    *,
    local: bool = False,
    actor_role: str | None = None,
) -> Path:
    """创建 MFP 草稿（DP §3.1A/B）。

    - meta-flow / standalone 安装：``MFP-<seq>``；``--local`` 写
      ``.meta-flow/improvements/``，否则写 contract ``improvements/``。
    - 多子项目 production 工作区：默认写全局
      ``~/.meta-flow/improvements/drafts/<project_id>/``；``--local`` 保留为 worker
      本地草稿兼容通道（写 ``.meta-flow/improvements/``，不写生产 contract），ID 为
      ``MFP-<project_id>-<seq>``（project_id 原样保留）。
    """
    project_id, _kind, project_path = _project_identity(project)
    kind = _namespace_kind(project_path)
    role = actor_role or ("worker" if local else "manager")
    if local:
        target = _safe_dir(local_dir(project_path), project_path / ".meta-flow")
        mfp_id = (
            _next_project_id(target, project_id)
            if kind == "production"
            else _next_id(target)
        )
    elif kind == "production":
        target = _safe_dir(drafts_dir(project_id), global_store.global_home() / MFP_DIR)
        mfp_id = _next_project_id(target, project_id)
    else:
        target = _safe_dir(contract_dir(project_path), _contract_root(project_path))
        mfp_id = _next_id(target)
    data = _base_package(mfp_id, title, project_id, role)
    data["source"]["project_id"] = project_id
    data["lifecycle"] = {
        "dedupe_key": f"{project_id}:{mfp_id}",
        "lifecycle_status": "draft",
    }
    path = target / f"{mfp_id}.yaml"
    _dump(path, data)
    if local:
        # R10/R11：本地 MFP 受控通道写审计（不记录内容）
        try:
            contract = resolve_contract(project_path)
            log_path = contract / "state" / "READ-LOG.ndjson"
            record = {
                "ts": _now(),
                "event": "guard",
                "actor": "worker",
                "role": "worker",
                "task": "无",
                "tool": "mf improve new --local",
                "decision": "allow",
                "path": str(path),
                "reason": "local-mfp",
            }
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return path


def list_improvements(
    project: str | Path,
    *,
    scope: str = "contract",
    status: str | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    project_path = Path(project).expanduser().resolve()
    project_id, _ = _project_meta(project_path)
    if scope == "auto":
        kind = _namespace_kind(project_path)
        scopes = (
            ["drafts", "inbox", "local"]
            if kind == "production"
            else ["contract", "local"]
        )
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for one in scopes:
            for item in list_improvements(
                project_path, scope=one, status=status, active_only=active_only
            ):
                key = str(item.get("id") or item.get("_path"))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        return merged
    if scope == "inbox":
        directory = inbox_dir(project_id)
    elif scope == "drafts":
        directory = drafts_dir(project_id)
    elif scope == "local":
        directory = local_dir(project_path)
    else:
        directory = contract_dir(project_path)
    if not directory.is_dir():
        return []
    items = []
    for path in sorted(directory.glob("MFP-*.yaml")):
        try:
            data = _load(path)
        except ImproveError:
            continue
        if status and data.get("status") != status:
            continue
        if active_only and data.get("status") in {
            "closed",
            "verified",
            "rejected",
            "deferred",
            "duplicate",
        }:
            continue
        data["_path"] = str(path)
        items.append(data)
    return items


def dedup_check(
    project: str | Path,
    title: str,
    *,
    scope: str = "auto",
    threshold: int = 1,
) -> list[dict[str, Any]]:
    """搜索现有 MFP 中与标题语义相似的候选（ROLE-R21 去重/合并检查）。

    返回按关键词重叠数降序排列的候选列表，每项含 id/title/status/similarity。
    相同主题/机制/验收范围的 MFP 应合并而非新建（见 MFP_GRANULARITY_RULES）。
    """

    def _keywords(text: str) -> set[str]:
        return set(re.findall(r"[一-鿿]{2,}|[A-Za-z0-9]{3,}", text.lower()))

    query_kw = _keywords(title)
    if not query_kw:
        return []
    candidates = list_improvements(project, scope=scope, active_only=False)
    results = []
    for item in candidates:
        item_title = str(item.get("title") or "")
        item_kw = _keywords(item_title)
        overlap = len(query_kw & item_kw)
        if overlap >= threshold:
            results.append(
                {
                    "id": item.get("id"),
                    "title": item_title,
                    "status": item.get("status"),
                    "similarity": overlap,
                }
            )
    return sorted(results, key=lambda x: x["similarity"], reverse=True)


def find_improvement(
    project: str | Path,
    mfp_id: str,
    *,
    scope: str = "auto",
) -> Path:
    """按 scope 查找 MFP；``auto``：生产 drafts→inbox，meta-flow contract→local。"""
    mfp_id = _safe_mfp_id(mfp_id)
    project_id, _kind, project_path = _project_identity(project)
    kind = _namespace_kind(project_path)
    if kind == "production" and _is_project_qualified_id(mfp_id):
        owner = _id_project(mfp_id)
        if owner and owner != project_id:
            raise ImproveError(
                f"MFP 项目段 {owner} 与当前项目 {project_id} 不一致（N3 跨项目同号）；"
                "请用本项目 MFP-<project_id>-<seq>",
                3,
            )
    if scope == "inbox":
        directories = [inbox_dir(project_id)]
    elif scope == "drafts":
        directories = [drafts_dir(project_id)]
    elif scope == "local":
        directories = [local_dir(project_path)]
    elif scope == "contract":
        directories = [contract_dir(project_path)]
    else:
        directories = (
            [drafts_dir(project_id), inbox_dir(project_id), local_dir(project_path)]
            if kind == "production"
            else [contract_dir(project_path), local_dir(project_path)]
        )
    for directory in directories:
        path = directory / f"{mfp_id}.yaml"
        if path.is_file():
            return path
    if kind == "production" and not _is_project_qualified_id(mfp_id):
        legacy = contract_dir(project_path) / f"{mfp_id}.yaml"
        if legacy.is_file():
            raise ImproveError(
                f"生产项目 contract 不接收 MFP 正文，也不允许 MFP-<seq>：{legacy}；"
                f"请用 MFP-{project_id}-<seq>，并用 mf improve cleanup 迁移（N1）",
                3,
            )
        raise ImproveError(
            f"生产项目 MFP ID 必须为 MFP-{project_id}-<seq>：{mfp_id}（N1）", 3
        )
    raise ImproveError(f"找不到改进包: {mfp_id}（scope={scope}）")


def validate_improvement(
    data: dict[str, Any],
    *,
    project_id: str | None = None,
    project_kind: str | None = None,
) -> list[str]:
    errors: list[str] = []
    context = data.get("context")
    source = data.get("source")
    privacy = data.get("privacy")
    mfp_id = str(data.get("id") or "").strip()
    if mfp_id:
        try:
            _safe_mfp_id(mfp_id)
        except ImproveError as exc:
            errors.append(str(exc))
        else:
            if project_kind == "production":
                if not _is_project_qualified_id(mfp_id):
                    errors.append(
                        f"生产项目 MFP ID 必须为 MFP-{project_id or '<project>'}-<seq>"
                        f"（当前 {mfp_id}，N1）"
                    )
                elif project_id and _id_project(mfp_id) != project_id:
                    errors.append(
                        f"MFP ID 项目段 {_id_project(mfp_id)} 与当前项目 "
                        f"{project_id} 不一致（N3）"
                    )
    if not str(data.get("title") or "").strip():
        errors.append("缺少 title")
    if not str(data.get("problem") or "").strip():
        errors.append("缺少 problem")
    if not isinstance(context, dict):
        errors.append("缺少 context")
    else:
        if not context.get("reproduction"):
            errors.append("缺少 context.reproduction")
        if not str(context.get("expected") or "").strip():
            errors.append("缺少 context.expected")
        if not str(context.get("actual") or "").strip():
            errors.append("缺少 context.actual")
        if not context.get("affected"):
            errors.append("缺少 context.affected")
        if not context.get("evidence"):
            errors.append("缺少 context.evidence")
    if not isinstance(data.get("acceptance"), list) or not data["acceptance"]:
        errors.append("缺少 acceptance")
    if not str(data.get("testing_plan") or "").strip():
        errors.append("缺少 testing_plan")
    if not isinstance(source, dict):
        errors.append("缺少 source")
    else:
        for key in ("project", "role", "mf_version"):
            if not source.get(key):
                errors.append(f"缺少 source.{key}")
        if (
            project_kind == "production"
            and project_id
            and source.get("project")
            and str(source.get("project")) != project_id
        ):
            # N8：伪造/错配来源默认拒绝；显式 --renumber 由导入逻辑先行处理。
            errors.append(
                f"source.project={source.get('project')!r} 与当前项目 {project_id} "
                "不一致（N8 伪造来源；需显式 --renumber）"
            )
    lifecycle = data.get("lifecycle")
    if lifecycle is not None:
        if not isinstance(lifecycle, dict):
            errors.append("lifecycle 必须是映射")
        else:
            dedupe_key = lifecycle.get("dedupe_key")
            if dedupe_key is not None and not isinstance(dedupe_key, str):
                errors.append("lifecycle.dedupe_key 必须是字符串")
            status = lifecycle.get("lifecycle_status")
            if status and status not in {
                "draft",
                "submitted",
                "accepted",
                "in_design",
                "in_implementation",
                "verified",
                "closed",
                "rejected",
                "deferred",
                "archived",
            }:
                errors.append(f"lifecycle.lifecycle_status 非法: {status}")
    if not isinstance(privacy, dict) or privacy.get("sanitized") is not True:
        errors.append("privacy.sanitized 必须为 true")
    else:
        text = yaml.safe_dump(data, allow_unicode=True)
        if SENSITIVE_RE.search(text):
            errors.append("疑似包含敏感信息（token/password/secret/private key）")
    return errors


def _safe_dir(directory: Path, base: Path) -> Path:
    if directory.is_symlink():
        raise ImproveError(f"MFP 目录不得为符号链接: {directory}", 3)
    directory.mkdir(parents=True, exist_ok=True)
    if not directory.resolve().is_relative_to(base.resolve()):
        raise ImproveError(f"MFP 目录越界: {directory}", 3)
    if directory.is_symlink():
        raise ImproveError(f"MFP 目录不得为符号链接: {directory}", 3)
    return directory


def _safe_target(directory: Path, mfp_id: str, *, base: Path | None = None) -> Path:
    """目标文件安全解析：目录/文件不得为符号链接，文件名走 ID 白名单。"""
    mfp_id = _safe_mfp_id(mfp_id)
    if directory.is_symlink():
        raise ImproveError(f"MFP 目录不得为符号链接: {directory}", 3)
    directory.mkdir(parents=True, exist_ok=True)
    if base is not None and not directory.resolve().is_relative_to(base.resolve()):
        raise ImproveError(f"MFP 目录越界: {directory}", 3)
    target = directory / f"{mfp_id}.yaml"
    if target.is_symlink():
        raise ImproveError(f"MFP 文件不得为符号链接: {target}（N4）", 3)
    return target


def _ensure_mfp_target(
    directory: Path,
    data: dict[str, Any],
    *,
    project_id: str,
    kind: str,
    renumber: bool,
    reason: str | None,
    contract: Path | None,
    mover_role: str,
    action: str,
    ledger_base: Path | None = None,
) -> tuple[Path, str, str]:
    """同 ID 保护（DP §3.1D）：noop / write / renumber；绝不覆盖不同内容。"""
    mfp_id = _safe_mfp_id(str(data.get("id") or ""))
    target = _safe_target(directory, mfp_id)
    if not target.is_file():
        return target, mfp_id, "write"
    existing = _load(target)
    if _same_content(existing, data):
        return target, mfp_id, "noop"
    if not renumber:
        raise ImproveError(
            f"同 ID 已存在且来源/内容不同: {target}；默认拒绝覆盖（N2），"
            "请用项目限定 ID 或显式 --renumber",
            3,
        )
    new_id = (
        _next_project_id(directory, project_id)
        if kind == "production"
        else _next_id(directory)
    )
    original_id = mfp_id
    data["original_id"] = original_id
    data["source_project"] = (data.get("source") or {}).get("project")
    data["renumbered_at"] = _now()
    data["renumber_reason"] = reason or "同 ID 冲突显式重编号"
    data["id"] = new_id
    target = _safe_target(directory, new_id)
    _ledger_move(
        contract,
        mover_role=mover_role,
        source_project=str(data.get("source_project") or project_id),
        mfp_id=new_id,
        action="renumber",
        target_project=project_id,
        target_dir=_path_for_ledger(
            target.parent, ledger_base or target.parents[-1]
        ),
        original_id=original_id,
        reason=data["renumber_reason"],
    )
    return target, new_id, "renumbered"


def _resolve_contract_or_none(project_path: Path) -> Path | None:
    try:
        return resolve_contract(project_path)
    except Exception:
        return None



def submit_improvement(
    project: str | Path,
    mfp_id: str,
    *,
    actor_role: str | None = None,
) -> Path:
    """提交 MFP 到全局 inbox：校验后写 ``inbox/<project_id>/``，保留草稿（DP §3.1B）。"""
    project_id, kind, project_path = _project_identity(project)
    kind = _namespace_kind(project_path)
    mfp_id = _safe_mfp_id(mfp_id)
    path = find_improvement(project_path, mfp_id)
    data = _load(path)
    errors = validate_improvement(data, project_id=project_id, project_kind=kind)
    if errors:
        raise ImproveError("改进包不完整: " + "; ".join(errors))
    target = _safe_target(
        inbox_dir(project_id), mfp_id, base=global_store.global_home() / MFP_DIR
    )
    if target.is_file():
        existing = _load(target)
        if _same_content(existing, data):
            return target
        raise ImproveError(
            f"全局 inbox 已存在同 ID 不同内容: {target}；默认拒绝覆盖（N2/N7）",
            3,
        )
    role = str(actor_role or (data.get("source") or {}).get("role") or "manager")
    lifecycle = data.setdefault("lifecycle", {})
    lifecycle.update(
        {"dedupe_key": f"{project_id}:{mfp_id}", "lifecycle_status": "submitted"}
    )
    data["status"] = "submitted"
    data["submitted_at"] = _now()
    data["inbox_ref"] = str(target)
    data["digest"] = _content_digest(data)
    _dump(target, data)
    _dump(path, data)
    _ledger_move(
        _resolve_contract_or_none(project_path),
        mover_role=role if role in {"manager", "worker", "maintainer"} else "manager",
        source_project=project_id,
        mfp_id=mfp_id,
        action="submit",
        target_project=project_id,
        target_dir=_path_for_ledger(target.parent, global_store.global_home()),
    )
    return target


def import_improvement(
    project: str | Path,
    source: str | Path,
    *,
    renumber: bool = False,
    reason: str | None = None,
    actor_role: str | None = None,
) -> Path:
    """导入外部 MFP YAML（DP §3.1B/D）。

    - production：写全局 ``drafts/<project_id>/``；``MFP-<seq>``/错配来源默认拒绝，
      ``--renumber`` 才写 original_id/source_project 并重新编号。
    - meta-flow：写 contract ``improvements/``；项目限定 ID 原样保留。
    """
    project_id, kind, project_path = _project_identity(project)
    kind = _namespace_kind(project_path)
    source_path = Path(source).expanduser().resolve()
    data = _load(source_path)
    errors = validate_improvement(data)
    if errors:
        raise ImproveError("改进包不完整: " + "; ".join(errors))
    source_project = str((data.get("source") or {}).get("project") or "")
    raw_id = str(data.get("id") or "").strip()
    contract = _resolve_contract_or_none(project_path)
    mover_role = actor_role if actor_role in {"manager", "worker", "maintainer"} else "manager"
    ledger_base = (
        global_store.global_home()
        if kind == "production"
        else _contract_root(project_path)
    )
    if kind == "production":
        target_dir = _safe_dir(
            drafts_dir(project_id), global_store.global_home() / MFP_DIR
        )
        if not raw_id:
            data["id"] = _next_project_id(target_dir, project_id)
        else:
            # 非法 ID（Unicode/路径变形）即使 --renumber 也拒绝（N4）。
            raw_id = _safe_mfp_id(raw_id)
            mismatch = (
                not _is_project_qualified_id(raw_id)
                or _id_project(raw_id) != project_id
                or (bool(source_project) and source_project != project_id)
            )
            if mismatch:
                if not renumber:
                    raise ImproveError(
                        f"生产项目导入命中 N1/N8：id={raw_id} "
                        f"source.project={source_project or '-'} 与 {project_id} 不匹配；"
                        "默认拒绝，显式 --renumber 才重编号",
                        3,
                    )
                new_id = _next_project_id(target_dir, project_id)
                data["original_id"] = raw_id
                data["source_project"] = source_project or None
                data["renumbered_at"] = _now()
                data["renumber_reason"] = reason or "生产项目导入重编号"
                data["id"] = new_id
                _ledger_move(
                    contract,
                    mover_role=mover_role,
                    source_project=source_project or project_id,
                    mfp_id=new_id,
                    action="renumber",
                    target_project=project_id,
                    target_dir=_path_for_ledger(target_dir, global_store.global_home()),
                    original_id=raw_id,
                    reason=data["renumber_reason"],
                )
    else:
        target_dir = _safe_dir(contract_dir(project_path), _contract_root(project_path))
        if not raw_id:
            data["id"] = _next_id(target_dir)
    target, final_id, decision = _ensure_mfp_target(
        target_dir,
        data,
        project_id=project_id,
        kind=kind,
        renumber=renumber,
        reason=reason,
        contract=contract,
        mover_role=mover_role,
        action="import",
        ledger_base=ledger_base,
    )
    if decision == "noop":
        return target
    data["imported_from"] = str(source_path)
    data["status"] = "draft"
    lifecycle = data.setdefault("lifecycle", {})
    lifecycle["dedupe_key"] = f"{project_id}:{final_id}"
    lifecycle.setdefault("lifecycle_status", "draft")
    data["digest"] = _content_digest(data)
    _dump(target, data)
    _ledger_move(
        contract,
        mover_role=mover_role,
        source_project=source_project or project_id,
        mfp_id=final_id,
        action="import",
        target_project=project_id,
        target_dir=_path_for_ledger(target.parent, ledger_base),
    )
    return target


def _source_root(source: str | Path | None) -> Path:
    if source is not None:
        path = Path(source).expanduser().resolve()
    else:
        path = Path(
            global_store.load_manifest().get("source_dir", global_store.global_home() / "source")
        ).expanduser()
    if not (path / "pyproject.toml").is_file():
        raise ImproveError(f"不是 meta-flow 源码目录: {path}")
    return path


def _find_inbox(ref: str) -> Path:
    inbox = global_store.global_home() / MFP_DIR / "inbox"
    raw = str(ref or "").strip()
    if "/" in raw:
        project, mfp_part = raw.split("/", 1)
        project = _safe_project(project)
        mfp_id = _safe_mfp_id(mfp_part)
        path = inbox / project / f"{mfp_id}.yaml"
        if not path.is_file():
            raise ImproveError(f"找不到 inbox 改进包: {path}")
        return path
    mfp_id = _safe_mfp_id(raw)
    matches = list(inbox.glob(f"*/{mfp_id}.yaml"))
    if len(matches) != 1:
        raise ImproveError(f"改进包引用不唯一或不存在: {raw}；请使用 <project>/<MFP>")
    return matches[0]


def _find_mfp_copy(
    dirs: dict[str, Path], mfp_id: str
) -> tuple[str, Path, dict[str, Any]] | None:
    """跨 inbox/open/closed/archive 查找同 ID 副本（canonical 优先 archive/closed/open）。"""
    for name in ("archive", "closed", "open", "inbox"):
        directory = dirs.get(name)
        if directory is None:
            continue
        path = directory / f"{mfp_id}.yaml"
        if path.is_file():
            try:
                return name, path, _load(path)
            except ImproveError:
                continue
    return None


def source_import(
    ref: str,
    *,
    source: str | Path | None = None,
    kind: str | None = None,
    already_implemented: bool = False,
    version: str | None = None,
    commit: str | None = None,
    note: str | None = None,
    renumber: bool = False,
    reason: str | None = None,
    contract: str | Path | None = None,
    actor_role: str = "maintainer",
) -> dict[str, Any]:
    """把全局 inbox 的 MFP 导入 meta-flow 源码仓并分类（DP §3.1C/D/E）。"""
    inbox_path = _find_inbox(ref)
    data = _load(inbox_path)
    classification = kind or data.get("classification") or "undecided"
    if classification not in {"bug", "requirement", "change", "undecided"}:
        raise ImproveError("classification 只能是 bug|requirement|change|undecided")
    if already_implemented and classification == "undecided":
        raise ImproveError("已实现的 MFP 必须指定 --kind bug|requirement|change")

    source_root = _source_root(source)
    if "id" in data:
        mfp_id = _safe_mfp_id(str(data.get("id") or ""))
    else:
        # 兼容历史包：无 id 时沿用 inbox 文件名（_find_inbox 已校验 ref）
        mfp_id = _safe_mfp_id(inbox_path.stem)
    if data.get("source_record") is not None:
        data["source_record"] = _safe_record_ref(str(data.get("source_record")))
    source_project = str((data.get("source") or {}).get("project") or "")
    policy_errors = validate_improvement(data)
    if policy_errors:
        raise ImproveError("改进包不完整: " + "; ".join(policy_errors))
    dirs = {
        "inbox": _mfp_subdir(source_root, "inbox", create=True),
        "open": _mfp_subdir(source_root, "open", create=True),
        "closed": _mfp_subdir(source_root, "closed", create=True),
        "records": _mfp_subdir(source_root, "records", create=True),
    }
    archive_dir = _archive_dir(source_root)
    if archive_dir.is_dir():
        dirs["archive"] = archive_dir
    ledger_contract = Path(contract).expanduser().resolve() if contract else _resolve_contract_or_none(source_root)
    target_project = _project_meta(source_root)[0]

    existing = _find_mfp_copy(dirs, mfp_id)
    decision = "write"
    original_id = None
    if existing is not None:
        location, path, existing_data = existing
        if _same_content(existing_data, data):
            return {
                "source": str(source_root),
                "mfp": mfp_id,
                "classification": data.get("classification") or classification,
                "record": data.get("source_record"),
                "destination": str(path),
                "decision": "noop",
                "location": location,
            }
        if not renumber:
            raise ImproveError(
                f"源码仓已存在同 ID 不同内容: {path}（{location}）；默认拒绝覆盖（N2/N7），"
                "显式 --renumber 才重编号",
                3,
            )
        if not data.get("id"):
            # 无 id 的旧包：文件名即 ID；按冲突重编号。
            pass
        original_id = mfp_id
        mfp_id = _next_id(dirs["inbox"])
        data["original_id"] = original_id
        data["source_project"] = source_project or None
        data["renumbered_at"] = _now()
        data["renumber_reason"] = reason or "源码导入同 ID 冲突"
        data["id"] = mfp_id
        decision = "renumbered"
        _ledger_move(
            ledger_contract,
            mover_role=actor_role,
            source_project=source_project or target_project,
            mfp_id=mfp_id,
            action="renumber",
            target_project=target_project,
            target_dir="improvements/inbox",
            original_id=original_id,
            reason=data["renumber_reason"],
        )

    lifecycle = data.setdefault("lifecycle", {})
    lifecycle.update(
        {
            "dedupe_key": f"{source_project or target_project}:{mfp_id}",
            "consumed_by": "import",
            "consumed_at": _now(),
            "consumed_path": str(inbox_path),
            "lifecycle_status": "closed" if already_implemented else "accepted",
        }
    )
    if already_implemented:
        data["status"] = "closed"
    else:
        data["status"] = "accepted"
    data["digest"] = _content_digest(data)
    inbox_target = _mfp_file(dirs["inbox"], f"{mfp_id}.yaml")
    _dump(inbox_target, data)

    record_id = None
    if classification != "undecided":
        prefix = RECORD_KINDS[classification]
        record_id = _next_id(dirs["records"], prefix)
        data["source_record"] = record_id
        data["classification"] = classification
        record = {
            "id": record_id,
            "kind": classification,
            "title": data.get("title"),
            "status": "done" if already_implemented else "open",
            "source_mfp": mfp_id,
            "source_project": source_project or None,
            "acceptance": data.get("acceptance"),
            "created_at": _now(),
            "resolution": {
                "version": version,
                "commit": commit,
                "note": note,
            },
        }
        _dump(_mfp_file(dirs["records"], f"{record_id}.yaml"), record)

    if already_implemented:
        data["resolution"].update(
            {
                "version": version,
                "commit": commit,
                "note": note or "already implemented",
                "verified_by": "maintainer-record",
                "verified_at": _now(),
            }
        )
        destination = _mfp_file(dirs["closed"], f"{mfp_id}.yaml")
    else:
        destination = _mfp_file(dirs["open"], f"{mfp_id}.yaml")
    _dump(destination, data)
    _ledger_move(
        ledger_contract,
        mover_role=actor_role,
        source_project=source_project or target_project,
        mfp_id=mfp_id,
        action="import",
        target_project=target_project,
        target_dir=_path_for_ledger(destination.parent, source_root),
        status="committed",
        original_id=original_id,
        reason=reason,
    )
    return {
        "source": str(source_root),
        "mfp": mfp_id,
        "classification": classification,
        "record": record_id,
        "destination": str(destination),
        "decision": decision,
        "original_id": original_id,
    }


def source_list(
    *,
    source: str | Path | None = None,
    scope: str = "open",
) -> dict[str, list[dict[str, Any]]]:
    source_root = _source_root(source)
    result: dict[str, list[dict[str, Any]]] = {}
    for name in ("open", "closed", "records"):
        directory = source_root / MFP_DIR / name
        items = []
        if directory.is_dir():
            for path in sorted(directory.glob("*.yaml")):
                try:
                    data = _load(path)
                except ImproveError:
                    continue
                data["_path"] = str(path)
                items.append(data)
        result[name] = items
    if scope in result:
        return {scope: result[scope]}
    return result


def source_update(
    mfp_id: str,
    status: str,
    *,
    source: str | Path | None = None,
    version: str | None = None,
    commit: str | None = None,
    note: str | None = None,
    contract: str | Path | None = None,
    actor_role: str = "maintainer",
) -> Path:
    source_root = _source_root(source)
    mfp_id = _safe_mfp_id(mfp_id)
    open_dir = _mfp_subdir(source_root, "open", create=True)
    closed_dir = _mfp_subdir(source_root, "closed", create=True)
    records_dir = _mfp_subdir(source_root, "records")
    candidates = [
        _mfp_file(open_dir, f"{mfp_id}.yaml"),
        _mfp_file(closed_dir, f"{mfp_id}.yaml"),
    ]
    path = next((item for item in candidates if item.is_file()), None)
    if path is None:
        raise ImproveError(f"源码仓找不到 MFP: {mfp_id}")
    data = _load(path)
    record_ref = data.get("source_record")
    if record_ref is not None:
        record_ref = _safe_record_ref(str(record_ref))
    data["status"] = status
    lifecycle = data.setdefault("lifecycle", {})
    lifecycle["lifecycle_status"] = status
    lifecycle.setdefault(
        "dedupe_key",
        f"{str((data.get('source') or {}).get('project') or '').strip()}:{mfp_id}",
    )
    resolution = data.setdefault("resolution", {})
    if version is not None:
        resolution["version"] = version
    if commit is not None:
        resolution["commit"] = commit
    if note is not None:
        resolution["note"] = note
    if status in {"verified", "closed"}:
        resolution["verified_at"] = _now()
        target = _mfp_file(closed_dir, path.name)
    else:
        target = _mfp_file(open_dir, path.name)
    data["digest"] = _content_digest(data)
    _dump(target, data)
    if target != path:
        path.unlink()
    if record_ref:
        record_path = _mfp_file(records_dir, f"{record_ref}.yaml")
        if record_path.is_file():
            record = _load(record_path)
            record["status"] = "done" if status in {"verified", "closed"} else status
            record.setdefault("resolution", {}).update(
                {"version": version, "commit": commit, "note": note}
            )
            _dump(record_path, record)
    ledger_contract = (
        Path(contract).expanduser().resolve() if contract else _resolve_contract_or_none(source_root)
    )
    source_project = str((data.get("source") or {}).get("project") or "")
    _ledger_move(
        ledger_contract,
        mover_role=actor_role,
        source_project=source_project or _project_meta(source_root)[0],
        mfp_id=mfp_id,
        action="update",
        target_project=_project_meta(source_root)[0],
        target_dir=_path_for_ledger(target.parent, source_root),
        reason=note,
    )
    return target


def _archive_dir(source_root: Path) -> Path:
    return source_root / MFP_DIR / "archive"


def _index_path(source_root: Path) -> Path:
    return _archive_dir(source_root) / "index.json"


def _derive_archive_status(data: dict[str, Any]) -> str:
    """archive index 状态由 lifecycle_status + resolution 派生（DP §3.1C）。"""
    lifecycle = data.get("lifecycle")
    lifecycle_status = (
        str(lifecycle.get("lifecycle_status") or "") if isinstance(lifecycle, dict) else ""
    )
    resolution = data.get("resolution") if isinstance(data.get("resolution"), dict) else {}
    status = str(data.get("status") or "")
    if resolution.get("version") or resolution.get("commit") or lifecycle_status in {
        "verified",
        "closed",
    }:
        return "resolved"
    if lifecycle_status:
        return {
            "accepted": "accepted-not-resolved",
            "in_design": "in_design",
            "in_implementation": "in_implementation",
            "rejected": "rejected",
            "deferred": "deferred",
            "submitted": "archived",
            "draft": "draft",
            "archived": "archived-legacy",
        }.get(lifecycle_status, lifecycle_status)
    if status in {"verified", "closed", "resolved"}:
        return "resolved"
    if status == "accepted":
        return "accepted-not-resolved"
    if status in {"in_design", "in_implementation", "rejected", "deferred"}:
        return status
    return "archived-legacy"


def _archive_entry(data: dict[str, Any], archive_ref: str) -> dict[str, Any]:
    lifecycle = data.get("lifecycle") if isinstance(data.get("lifecycle"), dict) else {}
    derived = _derive_archive_status(data)
    entry: dict[str, Any] = {
        "id": data.get("id"),
        "source_project": (data.get("source") or {}).get("project"),
        "title": data.get("title"),
        "status": derived,
        "raw_status": data.get("status"),
        "lifecycle_status": lifecycle.get("lifecycle_status"),
        "decision": data.get("decision") or data.get("classification"),
        "reason": data.get("decision_note") or data.get("reason"),
        "target": data.get("target"),
        "resolution": data.get("resolution"),
        "archive_ref": archive_ref,
        "updated_at": _now(),
    }
    if derived == "archived-legacy":
        entry["warning"] = "缺少 lifecycle_status，按 archived-legacy 派生"
    return entry


def derive_archive_entries(source_root: Path) -> dict[str, dict[str, Any]]:
    """扫描 archive/*.yaml 派生索引条目（不写文件）。"""
    entries: dict[str, dict[str, Any]] = {}
    directory = _archive_dir(source_root)
    if not directory.is_dir():
        return entries
    for path in sorted(directory.glob("*.yaml")):
        if path.is_symlink():
            continue
        try:
            data = _load(path)
        except ImproveError:
            continue
        mfp_id = str(data.get("id") or path.stem)
        archive_ref = f"{MFP_DIR}/archive/{path.name}"
        entries[mfp_id] = _archive_entry(data, archive_ref)
    return entries


def rebuild_archive_index(source: str | Path | None = None) -> dict[str, Any]:
    """从 archive 目录派生并重写 index.json（不手工改 index）。"""
    source_root = _source_root(source)
    entries = derive_archive_entries(source_root)
    _write_index(source_root, entries)
    return archive_index(source_root)


def _write_index(source_root: Path, entries: dict[str, dict[str, Any]]) -> Path:
    path = _index_path(source_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "updated_at": _now(),
        "mfps": [entries[key] for key in sorted(entries)],
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def archive_index(
    source: str | Path | None = None, *, derive: bool = False
) -> dict[str, Any]:
    """读取归档索引；``derive=True`` 时从 archive/*.yaml 生命周期派生（不读旧 index）。"""
    source_root = _source_root(source)
    if derive:
        entries = derive_archive_entries(source_root)
        return {
            "schema": 1,
            "updated_at": _now(),
            "mfps": [entries[key] for key in sorted(entries)],
        }
    path = _index_path(source_root)
    if not path.is_file():
        return {"schema": 1, "updated_at": None, "mfps": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ImproveError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ImproveError(f"{path} 顶层必须是映射")
    data.setdefault("mfps", [])
    return data


def archive_improvement(
    ref: str,
    *,
    source: str | Path | None = None,
    actor_role: str = "maintainer",
    contract: str | Path | None = None,
) -> dict[str, Any]:
    """meta-flow maintainer 唯一归档者：inbox → 源码仓 ``improvements/archive/``。

    生产项目中的 manager/designer/worker/生产 maintainer 调用一律拒绝（N3）。
    同 ID 同内容幂等；不同内容拒绝覆盖（N7）；index 由 lifecycle 派生。
    """
    if actor_role != "maintainer":
        raise ImproveError(
            "MFP 归档只允许 meta-flow maintainer；生产项目角色与生产 maintainer 不得归档/同步",
            3,
        )
    source_root = _source_root(source)
    inbox_path = _find_inbox(ref)
    data = _load(inbox_path)
    errors = validate_improvement(data)
    if errors:
        raise ImproveError("改进包不完整: " + "; ".join(errors))
    mfp_id = _safe_mfp_id(str(data.get("id") or ""))
    source_project = str((data.get("source") or {}).get("project") or "")
    # import/archive 共享消费语义：优先采用 source open/closed 副本的 lifecycle/resolution。
    for dirname in ("closed", "open"):
        candidate = source_root / MFP_DIR / dirname / f"{mfp_id}.yaml"
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            imported = _load(candidate)
        except ImproveError:
            continue
        if not _same_content(imported, data):
            continue
        imported_lifecycle = imported.get("lifecycle")
        if isinstance(imported_lifecycle, dict) and imported_lifecycle.get(
            "lifecycle_status"
        ):
            data.setdefault("lifecycle", {})["lifecycle_status"] = imported_lifecycle[
                "lifecycle_status"
            ]
        if imported.get("resolution"):
            data["resolution"] = imported["resolution"]
        break
    archive_dir = _mfp_subdir(source_root, "archive", create=True)
    target = _safe_target(
        archive_dir, mfp_id, base=source_root / MFP_DIR
    )
    if target.is_file():
        existing = _load(target)
        if _same_content(existing, data):
            return {
                "mfp": mfp_id,
                "archive": str(target),
                "index": str(_index_path(source_root)),
                "status": existing.get("status") or "archived",
                "decision": "noop",
            }
        raise ImproveError(
            f"archive 已存在同 ID 不同内容: {target}；拒绝覆盖（N7）", 3
        )
    lifecycle = data.setdefault("lifecycle", {})
    previous_status = str(lifecycle.get("lifecycle_status") or "")
    if not previous_status:
        previous_status = {
            "submitted": "submitted",
            "accepted": "accepted",
            "in_design": "in_design",
            "in_implementation": "in_implementation",
            "verified": "verified",
            "closed": "closed",
            "rejected": "rejected",
            "deferred": "deferred",
        }.get(str(data.get("status") or ""), "accepted")
    lifecycle.update(
        {
            "dedupe_key": f"{source_project or _project_meta(source_root)[0]}:{mfp_id}",
            "consumed_by": "archive",
            "consumed_at": _now(),
            "consumed_path": str(inbox_path),
            "lifecycle_status": previous_status,
        }
    )
    data["status"] = "archived"
    data["archived_at"] = _now()
    data["archive_ref"] = f"{MFP_DIR}/archive/{mfp_id}.yaml"
    lifecycle["archive_ref"] = data["archive_ref"]
    data["digest"] = _content_digest(data)
    target = _safe_target(
        archive_dir, mfp_id, base=source_root / MFP_DIR
    )
    _dump(target, data)
    rebuild_archive_index(source_root)
    ledger_contract = (
        Path(contract).expanduser().resolve()
        if contract
        else _resolve_contract_or_none(source_root)
    )
    _ledger_move(
        ledger_contract,
        mover_role="maintainer",
        source_project=source_project or _project_meta(source_root)[0],
        mfp_id=mfp_id,
        action="archive",
        target_project=_project_meta(source_root)[0],
        target_dir=_path_for_ledger(target, source_root),
    )
    return {
        "mfp": mfp_id,
        "archive": str(target),
        "index": str(_index_path(source_root)),
        "status": data["status"],
        "lifecycle_status": previous_status,
        "decision": "write",
    }


TRIAGE_DECISIONS = ("accepted", "rejected", "deferred")


def triage_improvement(
    project: str | Path,
    mfp_id: str,
    *,
    decision: str,
    reason: str | None = None,
    next_step: str | None = None,
    target: str | None = None,
    actor_role: str = "manager",
    scope: str = "auto",
) -> dict[str, Any]:
    """meta-flow manager 评估 MFP：接收/拒绝/延期，写理由与下一步。"""
    if actor_role != "manager":
        raise ImproveError("MFP 评估只允许 meta-flow manager", 3)
    if decision not in TRIAGE_DECISIONS:
        raise ImproveError(f"decision 只能是 {'|'.join(TRIAGE_DECISIONS)}")
    if decision == "accepted" and next_step not in {"design", "direct"}:
        raise ImproveError("accepted 必须给下一步 --next-step design|direct（INFO-FLOWS §3.5）")
    if decision in {"rejected", "deferred"} and not str(reason or "").strip():
        raise ImproveError(f"{decision} 必须写理由 reason")
    path = find_improvement(project, mfp_id, scope=scope)
    data = _load(path)
    data["status"] = decision
    data["target"] = target or data.get("target")
    lifecycle = data.setdefault("lifecycle", {})
    lifecycle["lifecycle_status"] = decision
    lifecycle.setdefault(
        "dedupe_key",
        f"{str((data.get('source') or {}).get('project') or '').strip()}:{mfp_id}",
    )
    data["triage"] = {
        "decision": decision,
        "reason": reason,
        "next_step": next_step,
        "target": data.get("target"),
        "decided_by": "manager",
        "decided_at": _now(),
    }
    data["digest"] = _content_digest(data)
    _dump(path, data)
    contract = resolve_contract(Path(project).expanduser().resolve())
    from .state import ledger_append

    ledger_append(
        contract,
        {
            "event": "mfp.triaged",
            "mfp": mfp_id,
            "decision": decision,
            "next_step": next_step,
            "reason": reason,
            "target": data.get("target"),
        },
    )
    _ledger_move(
        contract,
        mover_role="manager",
        source_project=str((data.get("source") or {}).get("project") or ""),
        mfp_id=mfp_id,
        action="update",
        target_project=str((data.get("source") or {}).get("project") or ""),
        target_dir=_path_for_ledger(path.parent, contract),
        reason=reason,
    )
    return data


SYNC_STATUS_MAP = {
    "resolved": "resolved",
    "closed": "resolved",
    "verified": "resolved",
    "rejected": "rejected",
    "deferred": "deferred",
    "accepted": "accepted-not-resolved",
    "in_design": "in_design",
    "in_implementation": "in_implementation",
    "triaged": "triaged",
    "archived": "archived",
}


def production_root(project: str | Path) -> Path:
    project_path = Path(project).expanduser().resolve()
    _project_id, root = _project_meta(project_path)
    return root or project_path


def sync_state_path(project: str | Path) -> Path:
    return production_root(project) / LOCAL_DIR / "state.json"


def load_sync_state(project: str | Path) -> dict[str, Any]:
    path = sync_state_path(project)
    if not path.is_file():
        return {"schema": 1, "last_sync": None, "mfps": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ImproveError(f"{path} 不是合法 JSON: {exc}") from exc
    return data if isinstance(data, dict) else {"schema": 1, "mfps": {}}


def sync_improvements(
    project: str | Path,
    *,
    from_path: str | Path | None = None,
    source: str | Path | None = None,
    actor_role: str = "maintainer",
) -> dict[str, Any]:
    """meta-flow maintainer 把归档索引同步到生产项目 ``state.json``。

    显示 resolved/rejected/accepted-not-resolved/deferred/in_design/
    in_implementation；生产项目只读自己的 MFP 状态。
    """
    if actor_role != "maintainer":
        raise ImproveError("MFP 同步只允许 meta-flow maintainer", 3)
    if from_path is not None:
        path = Path(from_path).expanduser().resolve()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ImproveError(f"{path} 不是合法 JSON: {exc}") from exc
        if isinstance(payload, dict):
            entries = payload.get("mfps") or []
        elif isinstance(payload, list):
            entries = payload
        else:
            raise ImproveError(f"{path} 顶层必须是映射或列表")
    else:
        # index 由 archive lifecycle 派生；sync 不再依赖手工维护的 index（DP §3.1C）。
        entries = archive_index(source, derive=True).get("mfps") or []
    state = {
        "schema": 1,
        "last_sync": _now(),
        "mf_version": __version__,
        "mfps": {},
    }
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        raw = str(entry.get("status") or "")
        display = SYNC_STATUS_MAP.get(raw, raw)
        resolution = entry.get("resolution") or {}
        if display == "accepted-not-resolved" and (
            resolution.get("version") or resolution.get("commit")
        ):
            display = "resolved"
        state["mfps"][str(entry["id"])] = {
            "status": display,
            "raw_status": raw,
            "lifecycle_status": entry.get("lifecycle_status"),
            "title": entry.get("title"),
            "decision": entry.get("decision"),
            "reason": entry.get("reason"),
            "target": entry.get("target"),
            "resolution": resolution,
            "last_move": entry.get("updated_at"),
            "synced_at": _now(),
        }
    path = sync_state_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    try:
        contract = resolve_contract(Path(project).expanduser().resolve())
        from .state import ledger_append

        ledger_append(
            contract,
            {
                "event": "mfp.synced",
                "project": production_root(project).name,
                "count": len(state["mfps"]),
            },
        )
    except Exception:
        pass
    return state


def _is_skeleton(data: dict[str, Any]) -> bool:
    """skeleton = problem/context/acceptance/testing_plan 全空（cleanup discard 条件）。"""
    if str(data.get("problem") or "").strip():
        return False
    context = data.get("context")
    if isinstance(context, dict):
        for key in ("scenario", "expected", "actual"):
            if str(context.get(key) or "").strip():
                return False
        for key in ("reproduction", "affected", "evidence"):
            if context.get(key):
                return False
    elif context:
        return False
    if data.get("acceptance"):
        return False
    if str(data.get("testing_plan") or "").strip():
        return False
    return True


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def cleanup_improvements(
    project: str | Path,
    *,
    apply: bool = False,
    move_to_drafts: bool = False,
    discard_empty: bool = False,
    authorized_by: str | None = None,
    reason: str | None = None,
    actor_role: str = "manager",
) -> dict[str, Any]:
    """生产 contract 误创建 MFP 的原生清理（DP §3.1F / §3.5A）。

    默认 dry-run；``--apply`` 需用户授权（authorized_by + reason）、ledger，且只允许
    skeleton 删除或非空包移动到全局 drafts；任何冲突/失败不部分写入。
    """
    contract = _contract_root(Path(project).expanduser().resolve())
    project_id, kind, _ = _project_identity(contract)
    if kind != "production":
        raise ImproveError("mf improve cleanup 仅用于 production contract（fail-closed）", 3)
    if apply:
        if not str(authorized_by or "").strip() or not str(reason or "").strip():
            raise ImproveError(
                "cleanup --apply 需要用户授权（--authorized-by）与 --reason（fail-closed）",
                3,
            )
        if not move_to_drafts and not discard_empty:
            raise ImproveError(
                "cleanup --apply 必须显式选择 --move-to-drafts 或 --discard-empty",
                3,
            )
    directory = _contract_improvement_dir(contract)
    actions: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    if not directory.is_dir():
        return {
            "scope": "production-contract",
            "project_id": project_id,
            "apply": apply,
            "actions": actions,
            "conflicts": conflicts,
            "rollback": {"plan_file": None, "backup_dir": None},
        }
    drafts = drafts_dir(project_id)
    for path in sorted(directory.glob("MFP-*.yaml")):
        if path.is_symlink():
            conflicts.append({"path": str(path), "error": "symlink 文件拒绝（N4）"})
            continue
        try:
            data = _load(path)
        except ImproveError as exc:
            conflicts.append({"path": str(path), "error": str(exc)})
            continue
        raw_id = str(data.get("id") or path.stem)
        try:
            raw_id = _safe_mfp_id(raw_id)
        except ImproveError as exc:
            conflicts.append({"path": str(path), "error": str(exc)})
            continue
        source_project = str((data.get("source") or {}).get("project") or "")
        misplaced = (
            path.stem != raw_id
            or not _is_project_qualified_id(raw_id)
            or _id_project(raw_id) != project_id
            or source_project != project_id
        )
        if not misplaced:
            continue
        skeleton = _is_skeleton(data)
        action = "discard-empty" if skeleton else "move-to-drafts"
        entry: dict[str, Any] = {
            "path": str(path),
            "id": raw_id,
            "source_project": source_project or None,
            "action": action,
            "target": None,
            "digest": _content_digest(data),
            "status": "planned",
        }
        if action == "discard-empty" and not discard_empty:
            entry["status"] = "skipped-not-selected"
        elif action == "move-to-drafts":
            if not move_to_drafts:
                entry["status"] = "skipped-not-selected"
            elif drafts.is_symlink():
                entry["status"] = "conflict"
                conflicts.append(
                    {"path": str(path), "error": "drafts 目录为符号链接（N4）"}
                )
            else:
                target_id = raw_id
                keep_id = (
                    _is_project_qualified_id(raw_id)
                    and _id_project(raw_id) == project_id
                    and source_project == project_id
                )
                target_path = drafts / f"{target_id}.yaml"
                if not keep_id or target_path.exists():
                    target_id = _next_project_id(drafts, project_id)
                    target_path = drafts / f"{target_id}.yaml"
                if target_path.exists():
                    existing = _load(target_path)
                    if _same_content(existing, data):
                        entry["action"] = "no-op"
                        entry["target"] = str(target_path)
                        entry["status"] = "planned"
                    else:
                        entry["status"] = "conflict"
                        conflicts.append(
                            {
                                "path": str(path),
                                "target": str(target_path),
                                "error": "drafts 已存在同 ID 不同内容（N2/N7）",
                            }
                        )
                        actions.append(entry)
                        continue
                else:
                    entry["target"] = str(target_path)
        actions.append(entry)
    if not apply:
        return {
            "scope": "production-contract",
            "project_id": project_id,
            "apply": False,
            "actions": actions,
            "conflicts": conflicts,
            "rollback": {"plan_file": None, "backup_dir": None},
        }
    for entry in actions:
        if entry["status"] != "planned":
            continue
        path = Path(entry["path"])
        if entry["action"] == "discard-empty":
            data = _load(path)
            if not _is_skeleton(data):
                entry["status"] = "conflict"
                conflicts.append({"path": str(path), "error": "已非 skeleton，拒绝删除"})
                continue
            path.unlink()
            entry["status"] = "applied"
            _ledger_move(
                contract,
                mover_role=actor_role,
                source_project=project_id,
                mfp_id=entry["id"],
                action="cleanup",
                target_project=None,
                target_dir=None,
                original_id=entry["id"],
                reason=reason,
                authorized_by=authorized_by,
            )
        elif entry["action"] == "no-op":
            entry["status"] = "no-op"
        elif entry["action"] == "move-to-drafts":
            data = _load(path)
            target_path = Path(entry["target"])
            _safe_dir(drafts, global_store.global_home() / MFP_DIR)
            if target_path.is_symlink():
                entry["status"] = "failed"
                conflicts.append({"path": str(target_path), "error": "目标为符号链接（N4）"})
                continue
            target_id = target_path.stem
            if target_id != entry["id"]:
                data["original_id"] = entry["id"]
                data["source_project"] = entry["source_project"]
                data["renumbered_at"] = _now()
                data["renumber_reason"] = reason or "cleanup 迁移重编号"
                data["id"] = target_id
            lifecycle = data.setdefault("lifecycle", {})
            lifecycle["dedupe_key"] = f"{project_id}:{target_id}"
            lifecycle.setdefault("lifecycle_status", str(data.get("status") or "draft"))
            data["digest"] = _content_digest(data)
            try:
                _dump(target_path, data)
                path.unlink()
            except OSError as exc:
                entry["status"] = "failed"
                conflicts.append({"path": str(path), "error": f"移动失败: {exc}"})
                continue
            entry["status"] = "applied"
            _ledger_move(
                contract,
                mover_role=actor_role,
                source_project=project_id,
                mfp_id=target_id,
                action="cleanup",
                target_project=project_id,
                target_dir=_path_for_ledger(target_path.parent, global_store.global_home()),
                original_id=entry["id"],
                reason=reason,
                authorized_by=authorized_by,
            )
    return {
        "scope": "production-contract",
        "project_id": project_id,
        "apply": True,
        "actions": actions,
        "conflicts": conflicts,
        "rollback": {"plan_file": None, "backup_dir": None},
    }


def _scan_source_mfp(source_root: Path) -> list[tuple[str, Path, dict[str, Any] | None]]:
    items: list[tuple[str, Path, dict[str, Any] | None]] = []
    for name in ("inbox", "open", "closed", "archive", "records"):
        directory = source_root / MFP_DIR / name
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("MFP-*.yaml")):
            if name == "records":
                continue
            data = None
            if not path.is_symlink():
                try:
                    data = _load(path)
                except ImproveError:
                    data = None
            items.append((name, path, data))
    return items


def _reconcile_status(data: dict[str, Any]) -> str:
    status = str(data.get("status") or "")
    return {
        "submitted": "submitted",
        "accepted": "accepted",
        "in_design": "in_design",
        "in_implementation": "in_implementation",
        "verified": "verified",
        "closed": "closed",
        "rejected": "rejected",
        "deferred": "deferred",
        "archived": "archived",
    }.get(status, status or "accepted")


def reconcile_source(
    source: str | Path | None = None,
    *,
    apply: bool = False,
    authorized_by: str | None = None,
    reason: str | None = None,
    actor_role: str = "maintainer",
    contract: str | Path | None = None,
) -> dict[str, Any]:
    """meta-flow source MFP 重复/消费标记/index 派生对账（DP §3.5C）。

    默认 dry-run；``--apply`` 仅 maintainer，需授权 + ledger；相同内容重复只保留
    canonical（archive > closed > open > inbox），内容冲突报告但不删除。
    """
    if apply and actor_role != "maintainer":
        raise ImproveError("mf dev improve reconcile --apply 只允许 meta-flow maintainer", 3)
    if apply and (
        not str(authorized_by or "").strip() or not str(reason or "").strip()
    ):
        raise ImproveError(
            "reconcile --apply 需要用户授权（--authorized-by）与 --reason（fail-closed）",
            3,
        )
    source_root = _source_root(source)
    items = _scan_source_mfp(source_root)
    groups: dict[str, list[tuple[str, Path, dict[str, Any] | None]]] = {}
    for name, path, data in items:
        mfp_id = str((data or {}).get("id") or path.stem)
        groups.setdefault(mfp_id, []).append((name, path, data))

    duplicates: list[dict[str, Any]] = []
    missing_lifecycle: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for mfp_id, copies in sorted(groups.items()):
        if len(copies) > 1:
            duplicates.append(
                {
                    "id": mfp_id,
                    "copies": [
                        {
                            "dir": name,
                            "path": str(path),
                            "digest": _content_digest(data) if data else None,
                        }
                        for name, path, data in copies
                    ],
                }
            )
        for name, path, data in copies:
            if data is None:
                conflicts.append({"path": str(path), "error": "YAML 非法或 symlink"})
                continue
            if name in {"open", "closed", "archive"}:
                lifecycle = data.get("lifecycle")
                if not isinstance(lifecycle, dict) or not lifecycle.get("consumed_by"):
                    missing_lifecycle.append({"id": mfp_id, "dir": name, "path": str(path)})

    derived = derive_archive_entries(source_root)
    existing = {
        str(item.get("id")): item
        for item in archive_index(source_root).get("mfps") or []
        if isinstance(item, dict) and item.get("id")
    }
    index_drift: list[dict[str, Any]] = []
    for mfp_id, entry in sorted(derived.items()):
        old = existing.get(mfp_id)
        if old is None:
            index_drift.append({"id": mfp_id, "kind": "missing", "expected": entry.get("status")})
        elif old.get("status") != entry.get("status"):
            index_drift.append(
                {
                    "id": mfp_id,
                    "kind": "status-mismatch",
                    "index": old.get("status"),
                    "expected": entry.get("status"),
                }
            )
    for mfp_id in sorted(set(existing) - set(derived)):
        index_drift.append({"id": mfp_id, "kind": "stale", "index": existing[mfp_id].get("status")})

    actions: list[dict[str, Any]] = []
    if apply:
        ledger_contract = (
            Path(contract).expanduser().resolve()
            if contract
            else _resolve_contract_or_none(source_root)
        )
        target_project = _project_meta(source_root)[0]
        for item in missing_lifecycle:
            path = Path(item["path"])
            data = _load(path)
            lifecycle = data.setdefault("lifecycle", {})
            source_project = str((data.get("source") or {}).get("project") or "")
            lifecycle.setdefault(
                "dedupe_key", f"{source_project or target_project}:{item['id']}"
            )
            lifecycle.setdefault(
                "consumed_by", "archive" if item["dir"] == "archive" else "import"
            )
            lifecycle.setdefault("consumed_at", _now())
            lifecycle.setdefault("consumed_path", str(path))
            lifecycle.setdefault("lifecycle_status", _reconcile_status(data))
            data["digest"] = _content_digest(data)
            _dump(path, data)
            actions.append(
                {"id": item["id"], "path": str(path), "action": "consume", "status": "applied"}
            )
            _ledger_move(
                ledger_contract,
                mover_role="maintainer",
                source_project=source_project or target_project,
                mfp_id=item["id"],
                action="cleanup",
                target_project=target_project,
                target_dir=_path_for_ledger(path.parent, source_root),
                reason=reason or "reconcile consumed marker",
                authorized_by=authorized_by,
            )
        preference = {"archive": 0, "closed": 1, "open": 2, "inbox": 3}
        for group in duplicates:
            copies = group["copies"]
            ordered = sorted(copies, key=lambda item: preference.get(item["dir"], 9))
            canonical = ordered[0]
            canonical_path = Path(canonical["path"])
            if not canonical_path.is_file():
                conflicts.append({"id": group["id"], "error": "canonical 副本不存在"})
                continue
            canonical_data = _load(canonical_path)
            for duplicate in ordered[1:]:
                path = Path(duplicate["path"])
                if not path.is_file():
                    continue
                data = _load(path)
                if not _same_content(canonical_data, data):
                    conflicts.append(
                        {
                            "id": group["id"],
                            "path": str(path),
                            "error": "同 ID 不同内容，保留并报告（不删除）",
                        }
                    )
                    continue
                path.unlink()
                actions.append(
                    {
                        "id": group["id"],
                        "path": str(path),
                        "action": "dedupe",
                        "canonical": str(canonical_path),
                        "status": "applied",
                    }
                )
                _ledger_move(
                    ledger_contract,
                    mover_role="maintainer",
                    source_project=str(
                        (canonical_data.get("source") or {}).get("project")
                        or target_project
                    ),
                    mfp_id=group["id"],
                    action="cleanup",
                    target_project=target_project,
                    target_dir=_path_for_ledger(canonical_path.parent, source_root),
                    reason=reason or "reconcile duplicate",
                    authorized_by=authorized_by,
                )
        rebuild_archive_index(source_root)
        index_drift = []
        plan = {
            "schema": 1,
            "applied_at": _now(),
            "authorized_by": authorized_by,
            "reason": reason,
            "actions": actions,
            "conflicts": conflicts,
        }
        _write_json_atomic(_archive_dir(source_root) / "reconcile-plan.json", plan)
    return {
        "scope": "source",
        "source": str(source_root),
        "apply": apply,
        "duplicates": duplicates,
        "missing_lifecycle": missing_lifecycle,
        "index_drift": index_drift,
        "actions": actions,
        "conflicts": conflicts,
        "rollback": {
            "plan_file": str(_archive_dir(source_root) / "reconcile-plan.json")
            if apply
            else None,
            "backup_dir": None,
        },
    }

