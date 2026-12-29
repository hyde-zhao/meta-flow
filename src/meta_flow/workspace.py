"""工作区初始化、contract 仓、子项目、链接与校验。

0146/跨 PC 可移植路径：任务卡 ``project_dir``/``allowed_paths_base`` 支持
``workspace:<子项目 id>`` 引用与 workspace 根相对路径；legacy 绝对路径保持可读，
本机不可用时按 delivery 注册回退；与本机注册不一致/失效的路径由 doctor 给
warning + ``mf task rebase-paths`` remap 指引（不改写任务卡）。详见
``resolve_task_path_field`` / ``task_path_warnings``。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import global_store, templates
from .state import VALID_PHASES

# DP-R3-P4-1.3.5 §3.3B：phase 合法集合与 state.VALID_PHASES 同源（P1–P6）；
# phase_status 使用现有生命周期枚举（exited/done 为历史兼容）。
PHASE_STATUS_VALUES = ("pending", "active", "exited", "closed", "done")

LOCAL_META = Path(".meta-flow")
INSTALL_REL = LOCAL_META / "install.yaml"
INSTALL_STATE_REL = LOCAL_META / "install-state.yaml"
LOCAL_WORKSPACE = LOCAL_META / "workspace.yaml"
WORKSPACE_MANIFEST = "mf.workspace.yaml"
CONTRACT_ROLE = LOCAL_META / "role.yaml"
_IMPROVEMENTS_README = (
    "# MFP 改进包（契约/提案层）\n\n"
    "本目录只存 MFP 契约字段（id/title/source/priority/acceptance + inbox_ref/映射）；"
    "问题、上下文、测试计划等实施细节与 status/lifecycle/resolution 只在全局 inbox "
    "传输快照和 meta-flow 源码实施层保存，不写本目录。\n"
    "- manager 创建并 `mf improve submit` 提交到全局 inbox："
    "`~/.meta-flow/improvements/inbox/<project_id>/`；submit 只回写契约字段与 inbox_ref；\n"
    "- worker 用 `mf improve new --local` 创建本地草稿，由 manager 导入；\n"
    "- 生产项目本地队列 `.meta-flow/improvements/` 由**生产 maintainer** 负责清理/提交；"
    "生产 contract 历史副本用 `mf improve cleanup` 治理；\n"
    "- meta-flow 源码实施层（`improvements/inbox` 扁平）的 shard/重复/索引由"
    " **meta maintainer** 负责（`mf dev improve reconcile` / `migrate-shards`）；\n"
    "- 规范见 `standards/IMPROVEMENTS.md`（字段分层、ID、inbox 布局与生命周期）。\n"
)
_TEMPLATES_README = "# 项目模板\n\n本目录由 manager 维护，worker 只读。\n"
_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")


def _derive_project_kind(project_id: str) -> str:
    """ROLE-R01：project_id == "meta-flow" → meta-flow，否则 production。"""
    return "meta-flow" if str(project_id or "").strip() == "meta-flow" else "production"

class WorkspaceError(Exception):
    """工作区操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    _write(
        path,
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
    )


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise WorkspaceError(f"缺少文件: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise WorkspaceError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspaceError(f"{path} 顶层必须是映射")
    return data


def _has_install_record(directory: Path) -> bool:
    return (directory / INSTALL_REL).is_file() or (
        directory / INSTALL_STATE_REL
    ).is_file()


def _load_install_data(directory: Path) -> dict[str, Any]:
    from .install import InstallError, load_install_manifest

    try:
        return load_install_manifest(directory)
    except WorkspaceError:
        raise
    except InstallError as exc:
        raise WorkspaceError(str(exc), getattr(exc, "code", 1)) from exc


WORKSPACE_STATE_FORMAT_VERSION = 2


def _runtime_tool_version() -> str:
    from . import __version__

    return str(__version__)


def ensure_workspace_state(
    root: str | Path,
    *,
    contract_rel: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Create missing workspace inventory boundary/state/process artifacts.

    This is the public write-side helper for R5/CHG-0042 workspace state:
    ``workspace init``/``attach`` call it for new workspaces, and legacy
    migration entry points may call it without overwriting existing state.
    Existing ``boundary.json``/``snapshot.json`` files are never overwritten.
    """

    root_path = Path(root).expanduser().resolve()
    local: dict[str, Any] = {}
    local_path = root_path / LOCAL_WORKSPACE
    if local_path.is_file():
        try:
            local = _load_yaml(local_path)
        except WorkspaceError:
            local = {}
    boundary_path = root_path / LOCAL_META / "boundary.json"
    snapshot_path = root_path / LOCAL_META / "state" / "snapshot.json"
    process_dir = root_path / LOCAL_META / "process"

    rel_text = str(contract_rel or local.get("contract_dir") or "").strip().replace("\\", "/")
    if rel_text in {"", "."}:
        rel_text = ""
    if rel_text and not (root_path / rel_text).is_dir():
        rel_text = ""
    if not rel_text:
        for candidate in ("meta-contract", f"{local.get('project_id') or ''}-contract"):
            if candidate and candidate != "-contract" and (root_path / candidate).is_dir():
                rel_text = candidate
                break
    text_root = rel_text or "."
    pid = str(project_id or local.get("project_id") or "").strip() or None

    created: list[str] = []
    if not boundary_path.exists():
        boundary = {
            "schema": 1,
            "text_baseline": {"root": text_root},
            "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
            "local_process_area": {"path": ".meta-flow/process"},
            "archive": {"configured": False},
            "missing_continuation_inputs": [],
            "evidence_index": {},
            "state_format_version": WORKSPACE_STATE_FORMAT_VERSION,
        }
        _write(boundary_path, json.dumps(boundary, ensure_ascii=False, indent=2) + "\n")
        created.append(str(boundary_path.relative_to(root_path)))
    if not snapshot_path.exists():
        tool_version = _runtime_tool_version()
        snapshot_core = {
            "schema": 1,
            "project_id": pid,
            "version": tool_version,
            "format_version": WORKSPACE_STATE_FORMAT_VERSION,
        }
        digest = _digest_text(
            json.dumps(snapshot_core, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )
        snapshot = {**snapshot_core, "digest": digest, "created_at": _now()}
        _write(snapshot_path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
        created.append(str(snapshot_path.relative_to(root_path)))
    if not process_dir.is_dir():
        process_dir.mkdir(parents=True, exist_ok=True)
        created.append(str(process_dir.relative_to(root_path)))
    return {
        "root": str(root_path),
        "boundary": str(boundary_path),
        "snapshot": str(snapshot_path),
        "process_area": str(process_dir),
        "text_baseline_root": text_root,
        "created": created,
    }


def _digest_text(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _digest_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "project"


def _as_dir(path: Path) -> Path:
    path = path.expanduser()
    return path.parent if path.is_file() else path


def find_workspace_root(start: Path) -> Path | None:
    current = _as_dir(start).resolve()
    for candidate in (current, *current.parents):
        if (candidate / LOCAL_WORKSPACE).is_file():
            return candidate
    return None


def find_contract_root(start: Path) -> Path | None:
    current = _as_dir(start).resolve()
    for candidate in (current, *current.parents):
        role = candidate / CONTRACT_ROLE
        if role.is_file() and (candidate / "workspace").is_dir():
            try:
                data = yaml.safe_load(role.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError:
                data = {}
            if isinstance(data, dict) and data.get("role") == "manager":
                return candidate
    return None


def find_subproject_root(start: Path) -> Path | None:
    current = _as_dir(start).resolve()
    for candidate in (current, *current.parents):
        path = candidate / INSTALL_REL
        if path.is_file():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError:
                data = {}
            if isinstance(data, dict) and data.get("role") == "worker":
                return candidate
    return None


def find_designer_root(start: Path) -> Path | None:
    """designer 安装在 contract 目录：install.yaml role=designer（T035）。"""
    current = _as_dir(start).resolve()
    for candidate in (current, *current.parents):
        path = candidate / INSTALL_REL
        if path.is_file():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError:
                data = {}
            if isinstance(data, dict) and data.get("role") == "designer":
                return candidate
    return None


def detect_role(start: Path) -> tuple[str, Path | None]:
    """根据目录推导角色。

    designer 安装于 contract 目录时优先识别；随后才是 contract→manager、
    子项目→worker、workspace→manager。锚点/显式 MF_ROLE 由 CLI/guard 叠加。
    """
    current = _as_dir(start).resolve()
    home = global_store.global_home()
    if current == home or home in current.parents:
        return "maintainer", home
    # MFP-0072 A4：maintainer 独立安装目录（<root>/.meta-flow/maintainer）
    # 以自身 install.yaml role=maintainer 声明，优先于 workspace→manager 推导。
    install = current / INSTALL_REL
    if install.is_file():
        try:
            data = _load_yaml(install)
        except WorkspaceError:
            data = {}
        if isinstance(data, dict) and data.get("role") == "maintainer":
            if data.get("install_scope") == "maintainer-standalone":
                return "maintainer", current
            raw_root = data.get("workspace_root")
            root = Path(str(raw_root)).expanduser().resolve() if raw_root else current
            return "maintainer", root
    designer = find_designer_root(current)
    if designer is not None:
        return "designer", designer
    contract = find_contract_root(current)
    if contract is not None:
        return "manager", contract
    subproject = find_subproject_root(current)
    if subproject is not None:
        return "worker", subproject
    workspace = find_workspace_root(current)
    if workspace is not None:
        return "manager", workspace
    return "unbound", None


def bootstrap_install_role(root: str | Path) -> str | None:
    """workspace 元数据生成前，从安装记录推导可执行 workspace init 的角色。

    仅当目标目录尚无 .meta-flow/workspace.yaml 且安装记录为 manager/maintainer
    时返回角色；用于首次 init 免手工 MF_ROLE。
    """
    base = Path(root).expanduser().resolve()
    if (base / LOCAL_WORKSPACE).is_file():
        return None
    install_path = base / INSTALL_REL
    if not install_path.is_file():
        # ROLE-R07：bootstrap maintainer 安装在 <root>/.meta-flow/maintainer
        install_path = base / ".meta-flow" / "maintainer" / INSTALL_REL
    if not install_path.is_file():
        return None
    try:
        data = _load_yaml(install_path)
    except WorkspaceError:
        return None
    role = str(data.get("role") or "")
    return role if role in {"manager", "maintainer"} else None


def _load_local_workspace(root: Path) -> dict[str, Any]:
    return _load_yaml(root / LOCAL_WORKSPACE)


def _check_install_binding(root: Path, contract: Path, install: dict[str, Any]) -> None:
    """拒绝显式绑定冲突。缺字段的旧安装可由 upgrade 补齐。"""
    for field, expected in (("workspace_root", root), ("contract_dir", contract)):
        raw = install.get(field)
        if raw and (root / Path(str(raw)).expanduser()).resolve() != expected:
            raise WorkspaceError(
                f"install.yaml {field}={raw} 与当前工作区 {expected} 不一致，"
                "请核对 .meta-flow/workspace.yaml 和安装记录后重试", 3
            )


def _contract_path(
    root: Path, local: dict[str, Any], *, role_install: dict[str, Any] | None = None
) -> Path:
    raw = local.get("contract_dir")
    if not raw:
        raise WorkspaceError("workspace.yaml 缺少 contract_dir")
    contract = (root / Path(str(raw)).expanduser()).resolve()
    if contract == root or not contract.is_relative_to(root):
        raise WorkspaceError(f"workspace.yaml contract_dir={raw} 不在工作区 {root} 内", 3)
    # 目录名可能被另一项目复用。只比较显式项目身份，不能拿 delivery
    # 或子项目注册 id 代替项目身份。工作区缺字段时其余来源仍须互相一致。
    from .identity import PENDING

    identities = {"workspace project_id": local.get("project_id")}
    manifest = contract / "workspace" / WORKSPACE_MANIFEST
    if manifest.is_file():
        project = _load_yaml(manifest).get("project")
        if isinstance(project, dict):
            identities["contract project.id"] = project.get("id")
    for directory in (root, contract):
        path = directory / INSTALL_REL
        if _has_install_record(directory):
            install = _load_install_data(directory)
            _check_install_binding(root, contract, install)
            identities[f"{path} project_id"] = install.get("project_id")
    if role_install is not None:
        _check_install_binding(root, contract, role_install)
        identities["角色根 install.yaml project_id"] = role_install.get("project_id")

    explicit = {
        field: str(value).strip()
        for field, value in identities.items()
        if str(value or "").strip() not in {"", PENDING}
    }
    if len(set(explicit.values())) > 1:
        details = "，".join(f"{field}={value}" for field, value in explicit.items())
        raise WorkspaceError(f"项目绑定不一致，{details}，请核对工作区和契约清单", 3)
    return contract


def resolve_contract(project: str | Path) -> Path:
    """从 workspace、contract 或已安装子项目解析 contract 根。

    T033 A1/A2：子项目 `install.yaml` 缺少 `workspace_root`（例如重装时未带
    `--workspace-root`）时，回退到所在的父工作区解析 contract，避免任务命令
    /guard 因绑定元数据漂移而不可用；绑定存在但不一致时不静默切换。
    """
    project_path = Path(project).expanduser().resolve()
    local = project_path / LOCAL_WORKSPACE
    if local.is_file():
        return _contract_path(project_path, _load_yaml(local))
    role = project_path / CONTRACT_ROLE
    if role.is_file() and (project_path / "workspace").is_dir():
        workspace = find_workspace_root(project_path)
        if workspace and resolve_contract(workspace) != project_path:
            raise WorkspaceError(f"契约目录 {project_path} 与工作区 {workspace} 绑定不一致", 3)
        return project_path
    if _has_install_record(project_path):
        install_data = _load_install_data(project_path)
        workspace = find_workspace_root(project_path)
        parent = install_data.get("workspace_root")
        if parent:
            parent_path = Path(str(parent)).expanduser()
            if not parent_path.is_absolute():
                parent_path = project_path / parent_path
            parent_path = parent_path.resolve()
            if workspace is None:
                workspace = parent_path
            elif workspace != parent_path:
                raise WorkspaceError(
                    f"install.yaml workspace_root={parent} 与当前工作区 {workspace} 不一致，"
                    "请核对 .meta-flow/workspace.yaml 和安装记录后重试", 3
                )
        if workspace and (workspace / LOCAL_WORKSPACE).is_file():
            return _contract_path(
                workspace, _load_local_workspace(workspace), role_install=install_data
            )
    raise WorkspaceError("当前目录不是 workspace、contract 或已安装子项目")


def registered_subprojects(contract: str | Path) -> list[dict[str, Any]]:
    """返回 contract 所属工作区已注册子项目（含绝对路径）。

    优先读工作区根 `.meta-flow/workspace.yaml`；无工作区根时退回 contract 的
    `workspace/mf.workspace.yaml`（只登记、不解析路径时可能为空）。
    """
    contract_path = Path(contract).expanduser().resolve()
    root = find_workspace_root(contract_path)
    entries: list[dict[str, Any]] = []
    base: Path | None = None
    local_path = root / LOCAL_WORKSPACE if root is not None else None
    if local_path is not None and local_path.is_file():
        data = _load_yaml(local_path)
        entries = list(data.get("subprojects") or [])
        base = root
    else:
        manifest = contract_path / "workspace" / WORKSPACE_MANIFEST
        if manifest.is_file():
            data = _load_yaml(manifest)
            entries = list(data.get("subprojects") or [])
            base = contract_path.parent
    result: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        sub_id = str(item.get("id") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        if not sub_id or not raw_path or base is None:
            continue
        path = Path(raw_path).expanduser()
        absolute = path.resolve() if path.is_absolute() else (base / path).resolve()
        result.append(
            {
                "id": sub_id,
                "path": absolute,
                "delivery": item.get("delivery") or sub_id,
            }
        )
    return result


def delivery_project_dir(contract: str | Path, delivery: str | None) -> Path | None:
    """按 delivery/子项目 id 解析 worker 工作目录（未注册返回 None）。"""
    if not delivery:
        return None
    for item in registered_subprojects(contract):
        if item["id"] == delivery or item.get("delivery") == delivery:
            path = Path(item["path"])
            if path.is_dir():
                return path
    return None


# ---------------------------------------------------------------------------
# 0146/跨 PC 可移植路径引用（R3-P4-T108）
#
# 任务卡 project_dir/allowed_paths_base 的可移植存贮形态：
# - ``workspace:<id>``：按本机 workspace 注册（.meta-flow/workspace.yaml 或
#   contract/workspace/mf.workspace.yaml）解析子项目绝对路径；
# - ``workspace:<相对路径>``：按 workspace 根解析（注册 id 未命中时的路径形态）；
# - 裸相对路径（project_id+相对路径）：同样按 workspace 根解析；
# - 绝对路径：legacy 兼容（可读）；本机不可用时按 delivery 注册回退（start 可执行），
#   doctor 只给 warning + remap 指引，不改写任务卡（改写必须显式 rebase-paths）。
# 解析统一 fail-closed：.. 逃逸、绝对路径包裹在引用内、symlink 逃出 workspace
# 根一律返回 None，不放宽 guard 边界。
# ---------------------------------------------------------------------------
WORKSPACE_REF_PREFIX = "workspace:"
TASK_PATH_FIELDS = ("project_dir", "allowed_paths_base")


def _registration_base(contract: str | Path) -> Path | None:
    """workspace 引用解析基座：优先工作区根，否则 contract 父目录（manifest 口径）。"""
    contract_path = Path(contract).expanduser().resolve()
    root = find_workspace_root(contract_path)
    if root is not None:
        return root
    if (contract_path / "workspace" / WORKSPACE_MANIFEST).is_file():
        return contract_path.parent
    return None


def _safe_relative(value: str) -> Path | None:
    """校验引用中的相对路径：非绝对、无 .. / 空段、无 NUL/换行。"""
    text = value.strip()
    if not text or "\x00" in text or "\n" in text:
        return None
    candidate = Path(text)
    if candidate.is_absolute():
        return None
    if any(part in {"", ".."} for part in candidate.parts):
        return None
    return candidate


def _workspace_ref_target(contract: str | Path, ref: str) -> Path | None:
    """解析 ``workspace:`` 后的引用：先按注册 id/delivery，再按 workspace 相对路径。"""
    relative = _safe_relative(ref)
    if relative is None:
        return None
    contract_path = Path(contract).expanduser().resolve()
    base = _registration_base(contract_path)
    for item in registered_subprojects(contract_path):
        matched = ref.strip() in {
            str(item.get("id") or ""),
            str(item.get("delivery") or ""),
        }
        if not matched:
            continue
        path = Path(item["path"]).expanduser().resolve()
        if base is not None and not path.is_relative_to(base.resolve()):
            return None
        return path
    if base is None:
        return None
    resolved = (base / relative).resolve()
    if not resolved.is_relative_to(base.resolve()):
        return None
    return resolved


def resolve_portable_ref(contract: str | Path, raw: Any) -> Path | None:
    """解析任务路径字段引用为本地绝对路径；无法安全解析返回 None（fail-closed）。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith(WORKSPACE_REF_PREFIX):
        return _workspace_ref_target(contract, text[len(WORKSPACE_REF_PREFIX):])
    path = Path(text).expanduser()
    if path.is_absolute():
        # legacy 绝对路径：保持可读（本机不存在时由 resolve_task_path_field
        # 按 delivery 注册回退）。
        return path.resolve()
    relative = _safe_relative(text)
    if relative is None:
        return None
    base = _registration_base(contract)
    if base is None:
        return None
    resolved = (base / relative).resolve()
    if not resolved.is_relative_to(base.resolve()):
        return None
    return resolved


def portable_project_ref(contract: str | Path, path: Path | None) -> str | None:
    """把本地子项目路径转换为可移植引用（workspace:<id> 或 workspace:<相对路径>）。"""
    if path is None:
        return None
    resolved = Path(path).expanduser().resolve()
    for item in registered_subprojects(contract):
        if resolved == Path(item["path"]).expanduser().resolve():
            return f"{WORKSPACE_REF_PREFIX}{item['id']}"
    base = _registration_base(contract)
    if base is None:
        return None
    base_resolved = base.resolve()
    if resolved.is_relative_to(base_resolved):
        relative = resolved.relative_to(base_resolved).as_posix()
        if relative and ".." not in Path(relative).parts:
            return f"{WORKSPACE_REF_PREFIX}{relative}"
    return None


def resolve_task_path_field(
    contract: str | Path, data: dict[str, Any], field: str = "project_dir"
) -> Path | None:
    """解析任务卡路径字段（A1/A2）：引用/相对路径/legacy 绝对路径 + 本机注册回退。"""
    contract_path = Path(contract).expanduser().resolve()
    delivery = str(data.get("delivery") or "").strip() or None
    raw = str(data.get(field) or "").strip()
    if raw:
        resolved = resolve_portable_ref(contract_path, raw)
        if resolved is not None and resolved.is_dir():
            return resolved
        # legacy 绝对路径在本机不存在/不可用时，按 delivery 的本机注册回退，
        # 保证另一台 PC 上的 ready 任务可 start（任务卡本身不改写）。
        if Path(raw).expanduser().is_absolute():
            fallback = delivery_project_dir(contract_path, delivery)
            if fallback is not None:
                return fallback
        return resolved
    other = "allowed_paths_base" if field == "project_dir" else "project_dir"
    other_raw = str(data.get(other) or "").strip()
    if other_raw:
        resolved = resolve_portable_ref(contract_path, other_raw)
        if resolved is not None:
            return resolved
    return delivery_project_dir(contract_path, delivery)


def task_path_warnings(contract: str | Path, data: dict[str, Any]) -> list[str]:
    """legacy/失效路径的 doctor warning + remap 指引（A2；不 FAIL、不改写任务卡）。"""
    contract_path = Path(contract).expanduser().resolve()
    task_id = str(data.get("id") or "?")
    delivery = str(data.get("delivery") or "").strip() or None
    local = delivery_project_dir(contract_path, delivery)
    target = portable_project_ref(contract_path, local) if local is not None else None
    warnings: list[str] = []
    for field in TASK_PATH_FIELDS:
        raw = str(data.get(field) or "").strip()
        if not raw:
            continue
        resolved = resolve_portable_ref(contract_path, raw)
        usable = resolved is not None and resolved.is_dir()
        legacy_absolute = not raw.startswith(
            WORKSPACE_REF_PREFIX
        ) and Path(raw).expanduser().is_absolute()
        suggestion = (
            f"mf task rebase-paths --task {task_id} --from {raw} "
            f"--to {target or 'workspace:<子项目 id>'} --dry-run"
            "（确认后 --apply --authorized-by <用户> --reason <原因>）"
        )
        if usable and not legacy_absolute:
            continue
        if usable and legacy_absolute:
            # 本机绝对路径与 delivery 注册解析一致时无需 remap（工作树可用）；
            # 只对外来/过期绝对路径给 warning，避免历史可用卡持续噪声。
            if local is not None and resolved is not None:
                try:
                    if resolved.resolve() == local.resolve():
                        continue
                except OSError:
                    pass
            warnings.append(
                f"任务 {task_id} {field} 使用 legacy 绝对路径 {raw}（本机可用）；"
                f"建议 {suggestion}"
            )
            continue
        if local is not None:
            warnings.append(
                f"任务 {task_id} {field} 路径 {raw} 无法在本机解析；"
                f"本机注册 delivery={delivery} 解析为 {local}；建议 {suggestion}"
            )
        else:
            warnings.append(
                f"任务 {task_id} {field} 路径 {raw} 无法在本机解析且 delivery 未注册；"
                "先 mf workspace add-project 注册子项目，再 mf task rebase-paths 受控改写"
            )
    return list(dict.fromkeys(warnings))


def load_current_state(contract: str | Path) -> dict[str, Any]:
    path = Path(contract) / "state" / "current.json"
    if not path.is_file():
        raise WorkspaceError(f"缺少 state/current.json: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkspaceError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspaceError(f"{path} 顶层必须是对象")
    return data


def _git_info(path: Path) -> dict[str, Any]:
    if not (path / ".git").exists():
        return {"git": False}
    branch = subprocess.run(
        ["git", "-C", str(path), "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=False,
    )
    commit = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    dirty = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "git": True,
        "branch": branch.stdout.strip() if branch.returncode == 0 else None,
        "commit": commit.stdout.strip() if commit.returncode == 0 else None,
        "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None,
    }


def _git_init(path: Path) -> None:
    if (path / ".git").exists():
        return
    result = subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise WorkspaceError(f"git init 失败: {result.stderr.strip()}")


def _git_remote_add(path: Path, remote: str | None) -> None:
    if not remote:
        return
    existing = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if existing.returncode == 0:
        if existing.stdout.strip() != remote:
            raise WorkspaceError(
                f"{path} 已有 origin={existing.stdout.strip()}；拒绝改为 {remote}"
            )
        return
    result = subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", remote],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise WorkspaceError(f"git remote add 失败: {result.stderr.strip()}")


def _copy_global_tree(
    subdir: str,
    target: Path,
    *,
    state_path: Path | None = None,
    force: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """增量同步全局模板树（standards/artifacts/skills）；语义见 template_sync。"""
    from .template_sync import sync_workspace_tree

    return sync_workspace_tree(
        subdir, target, state_path=state_path, force=force, dry_run=dry_run
    )

def _managed_import_block(role: str, import_line: str) -> str:
    return (
        f"{templates.MANAGED_BLOCK_START.format(role=role)}\n"
        f"{import_line}\n"
        f"{templates.MANAGED_BLOCK_END.format(role=role)}\n"
    )


def _import_path(relative: str) -> str:
    return "@" + relative.replace(" ", "\\ ")


def _read_or(path: Path, fallback: str) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else fallback


def _write_contract_manifest(contract: Path, data: dict[str, Any]) -> None:
    _dump_yaml(contract / "workspace" / WORKSPACE_MANIFEST, data)


def _write_root_manifest(root: Path, contract: Path, data: dict[str, Any]) -> str:
    canonical = contract / "workspace" / WORKSPACE_MANIFEST
    content = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    header = (
        f"# generated by mf workspace sync from {canonical}\n"
        f"# digest: {_digest_text(content)}\n"
    )
    _write(root / WORKSPACE_MANIFEST, header + content)
    return _digest_text(content)


def _link_readme(root: Path, contract: Path, mode: str) -> tuple[str, str]:
    source = contract / "workspace" / "README.md"
    target = root / "README.md"
    if target.exists() or target.is_symlink():
        target.unlink()
    if mode == "auto":
        mode = "symlink" if os.name != "nt" else "copy"
    if mode == "symlink":
        relative = os.path.relpath(source, root)
        try:
            target.symlink_to(relative)
            return "symlink", relative
        except OSError:
            if mode == "auto":
                mode = "copy"
            else:
                raise WorkspaceError(f"无法创建符号链接: {target}") from None
    content = source.read_text(encoding="utf-8")
    header = f"<!-- generated from {source}; do not edit -->\n"
    _write(target, header + content)
    return "copy", _digest_text(content)


def _refresh_root_links(root: Path, contract: Path, local: dict[str, Any]) -> dict[str, Any]:
    relative = os.path.relpath(contract / "workspace" / "CLAUDE.md", root)
    import_line = _import_path(relative)
    _write(root / "CLAUDE.md", _managed_import_block("manager", import_line))
    readme_mode, readme_ref = _link_readme(
        root, contract, str(local.get("readme_link_mode", "auto"))
    )
    manifest_digest = _write_root_manifest(
        root, contract, _load_yaml(contract / "workspace" / WORKSPACE_MANIFEST)
    )
    return {
        "claude_import": import_line,
        "readme_link_mode": readme_mode,
        "readme_ref": readme_ref,
        "workspace_manifest_digest": manifest_digest,
    }


def workspace_init(
    root: str | Path,
    name: str,
    *,
    contract_dir: str | Path | None = None,
    contract_remote: str | None = None,
    link_mode: str = "auto",
    force: bool = False,
    roadmap: str = "R1",
    phase: str = "P1",
    version: str = "1.0.0-alpha.1",
    roadmap_title: str | None = None,
    canonicalize: bool = True,
) -> dict[str, Any]:
    """在已安装 manager 的项目根创建 contract 仓与 workspace 元数据。

    可通过 roadmap/phase/version 声明既有基线（如存量 0.x 项目的 R0/P4/0.1.1），
    避免固定生成 R1/P1 的失真状态。
    """
    root = Path(root).expanduser().resolve()
    install_manifest = root / INSTALL_REL
    if not install_manifest.is_file():
        # ROLE-R07：bootstrap maintainer 安装位于 <root>/.meta-flow/maintainer；
        # workspace init/attach 负责回填其 pending 身份。
        bootstrap_manifest = root / ".meta-flow" / "maintainer" / INSTALL_REL
        if bootstrap_manifest.is_file():
            install_manifest = bootstrap_manifest
    if not install_manifest.is_file():
        raise WorkspaceError(f"缺少项目安装记录: {install_manifest}；先运行 mf install claude")
    install_data = _load_yaml(install_manifest)
    if install_data.get("role") not in {"manager", "maintainer"}:
        raise WorkspaceError("当前项目不是 manager/maintainer 安装")

    if not re.fullmatch(r"R\d+", str(roadmap)):
        raise WorkspaceError(f"roadmap 必须形如 R0/R1: {roadmap}")
    if phase not in VALID_PHASES:
        raise WorkspaceError(f"phase 必须是 {'/'.join(VALID_PHASES)}: {phase}")
    version_match = _VERSION_RE.fullmatch(str(version))
    if version_match is None:
        raise WorkspaceError(f"version 必须形如 x.y.z 或 x.y.z-<pre>: {version}")
    major, minor, patch = version_match.group(1), version_match.group(2), version_match.group(3)
    version_target = f"{major}.{minor}.{patch}"
    version_range = f"{major}.x"
    if roadmap_title is None:
        roadmap_title = "v1 MVP" if roadmap == "R1" else f"{roadmap} 基线"

    project_id = slugify(name)
    if contract_dir is None:
        contract = root / f"{project_id}-contract"
    else:
        raw = Path(contract_dir).expanduser()
        contract = (root / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if not contract.is_relative_to(root):
        raise WorkspaceError("contract 目录必须在项目根目录下，才能使用 @ 导入")
    if contract.exists():
        raise WorkspaceError(f"contract 目录已存在: {contract}")
    if link_mode not in {"auto", "symlink", "copy"}:
        raise WorkspaceError("link_mode 只能是 auto|symlink|copy")

    global_store.bootstrap()
    for directory in (
        contract / "workspace",
        contract / "project",
        contract / "roadmap" / "phases",
        contract / "requirements" / "changes",
        contract / "architecture" / "drafts",
        contract / "specs",
        contract / "standards",
        contract / "templates",
        contract / "policies",
        contract / "tasks",
        contract / "dev-records",
        contract / "verification",
        contract / "handoffs",
        contract / "reviews",
        contract / "release",
        contract / "bugs",
        contract / "knowledge",
        contract / "improvements",
        contract / "state",
        contract / "archive",
        contract / LOCAL_META,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    state_path = root / LOCAL_META / "template-state.yaml"
    _copy_global_tree("standards", contract / "standards", state_path=state_path)
    _copy_global_tree("artifacts", contract / "templates", state_path=state_path)
    _copy_global_tree("skills", contract / "skills", state_path=state_path)
    _write(
        contract / "templates" / "README.md",
        _TEMPLATES_README,
    )

    project_plan = templates.PROJECT_PLAN.replace("roadmap: R1", f"roadmap: {roadmap}")
    _write(contract / "project" / "PROJECT-PLAN.md", project_plan)
    init_checklist = templates.ARTIFACT_TEMPLATES["INIT-CHECKLIST.md"].replace(
        "R1 与 R1-PLAN", f"{roadmap} 与 {roadmap}-PLAN"
    )
    _write(contract / "project" / "INIT-CHECKLIST.md", init_checklist)
    structured = int(str(roadmap)[1:]) >= 2
    roadmap_entry: dict[str, Any] = {
        "id": roadmap,
        "title": roadmap_title,
        "status": "active",
        # 显式声明项目版本映射：release freeze 优先使用 version_major，
        # 不在代码里把路标编号硬编码为 MAJOR（BUG-0011/MFP-0006）
        "version_major": int(major),
        "version_minor": int(minor),
        "version_range": version_range,
        "version_target": version_target,
        "goal": "完成第一个可交付版本" if roadmap == "R1" else f"{roadmap} 基线接入",
        "entry_criteria": ["需求基线确认"],
        "exit_criteria": ["P6 关闭通过" if structured else "P5 发布通过"],
        "non_goals": ["多交付库并行"],
    }
    if structured:
        roadmap_entry["lifecycle"] = "p1-p6"
    _dump_yaml(
        contract / "roadmap" / "ROADMAP.yaml",
        {
            "schema": 2 if structured else 1,
            "roadmaps": [roadmap_entry],
        },
    )
    _write(
        contract / "roadmap" / roadmap / "PLAN.md",
        templates.ARTIFACT_TEMPLATES["ROADMAP-PLAN.md"].replace("R{n}", roadmap),
    )
    for phase_id in VALID_PHASES:
        phase_plan = (
            templates.ARTIFACT_TEMPLATES["PHASE-PLAN.md"]
            .replace("R{n}", roadmap)
            .replace("P{n}", phase_id)
        )
        _write(contract / "roadmap" / roadmap / "phases" / phase_id / "PLAN.md", phase_plan)
    _dump_yaml(
        contract / "requirements" / "REQUIREMENTS.yaml",
        {"schema": 1, "requirements": []},
    )
    _write(contract / "requirements" / "INDEX.md", templates.REQUIREMENTS_INDEX)
    _write(contract / "architecture" / "INDEX.md", templates.ARCHITECTURE_INDEX)
    _write(contract / "bugs" / "README.md", templates.BUGS_README)
    _write(contract / "bugs" / "_TEMPLATE.yaml", templates.BUG_TEMPLATE)
    _write(contract / "knowledge" / "KNOWLEDGE.yaml", templates.KNOWLEDGE_YAML)
    _write(contract / "knowledge" / "KNOWLEDGE.md", templates.KNOWLEDGE_MD)
    _write(
        contract / "improvements" / "README.md",
        _IMPROVEMENTS_README,
    )
    _write(contract / "policies" / "CONTEXT-POLICY.yaml", templates.CONTEXT_POLICY)
    _write(contract / "state" / "ledger.ndjson", "")
    _write(contract / "state" / "READ-LOG.ndjson", "")
    _write(
        contract / "state" / "current.json",
        _initial_state(project_id, roadmap=roadmap, phase=phase, version=version),
    )
    _write(contract / "archive" / "README.md", templates.ARCHIVE_README)
    _write(contract / ".gitignore", ".meta-flow/*.lock\n*.bak\nstate/READ-LOG.ndjson\n")
    _write(contract / CONTRACT_ROLE, "role: manager\nworkspace_root: ..\n")
    for relative in (
        "requirements/changes/.gitkeep",
        "architecture/drafts/.gitkeep",
        "specs/.gitkeep",
        "tasks/.gitkeep",
        "dev-records/.gitkeep",
        "verification/.gitkeep",
        "handoffs/.gitkeep",
        "reviews/.gitkeep",
        "release/.gitkeep",
        "archive/.gitkeep",
        "roadmap/phases/.gitkeep",
    ):
        _write(contract / relative, "")

    root_claude = _read_or(root / "CLAUDE.md", templates.MANAGER_CLAUDE)
    root_readme = _read_or(root / "README.md", templates.PROJECT_README)
    _write(contract / "workspace" / "CLAUDE.md", root_claude)
    _write(contract / "workspace" / "README.md", root_readme)

    project_kind = _derive_project_kind(project_id)
    workspace_data = {
        "schema": 1,
        "project": {
            "name": name,
            "id": project_id,
            "kind": project_kind,
            "contract_dir": str(contract.relative_to(root)),
            "contract_remote": contract_remote,
            "link_mode": link_mode,
        },
        "subprojects": [],
        "template_version": global_store.load_manifest().get("template_version"),
    }
    _write_contract_manifest(contract, workspace_data)

    local = {
        "schema": 1,
        "project_id": project_id,
        "project_kind": project_kind,
        "project_name": name,
        "contract_dir": str(contract.relative_to(root)),
        "contract_remote": contract_remote,
        "readme_link_mode": link_mode,
        "subprojects": [],
        "installed_at": _now(),
    }
    _dump_yaml(root / LOCAL_WORKSPACE, local)
    links = _refresh_root_links(root, contract, local)
    local.update(links)
    _dump_yaml(root / LOCAL_WORKSPACE, local)

    install_data["contract_dir"] = str(contract.relative_to(root))
    install_data["link_mode"] = links["readme_link_mode"]
    install_data["project_id"] = project_id
    install_data["project_kind"] = project_kind
    install_data.setdefault("install_scope", "project-root")
    install_data["updated_at"] = _now()
    _dump_yaml(install_manifest, install_data)

    _git_init(contract)
    _git_remote_add(contract, contract_remote)
    from .install import ensure_gitignore

    ensure_gitignore(contract, contract=True)
    # workspace init 会重写根 CLAUDE.md（改为 @ 导入），必须同步安装记录 digest，
    # 否则 uninstall 会把 CLAUDE.md 误判为 modified（BUG-0007）
    from .identity import backfill_identity
    from .install import refresh_install_files

    backfill_identity(root, project_id, project_kind)
    refresh_install_files(root)
    if canonicalize:
        from .install import canonicalize_install_after_init

        canonicalize_install_after_init(root, force=force)
    workspace_state = ensure_workspace_state(
        root,
        contract_rel=str(contract.relative_to(root)),
        project_id=project_id,
    )
    return {
        "root": str(root),
        "contract_dir": str(contract),
        "project_id": project_id,
        "roadmap": roadmap,
        "phase": phase,
        "version": version,
        "claude_import": links["claude_import"],
        "readme_link_mode": links["readme_link_mode"],
        "workspace_state": workspace_state,
    }


def workspace_attach(
    root: str | Path,
    name: str,
    *,
    contract_dir: str | Path | None = None,
    contract_remote: str | None = None,
    link_mode: str = "auto",
) -> dict[str, Any]:
    """接入已有 contract 仓（D1-A/D3，BUG-0006）。

    只导入 contract 的注册与状态元数据（路标、阶段、版本、workspace 注册、
    子项目登记），生成根目录链接并登记安装记录；不复制、不改写已有 contract
    内容，不导入任何源码/实现。已存在冲突元数据时显式报错。
    """
    root = Path(root).expanduser().resolve()
    install_manifest = root / INSTALL_REL
    if not install_manifest.is_file():
        # ROLE-R07：bootstrap maintainer 安装位于 <root>/.meta-flow/maintainer；
        # workspace init/attach 负责回填其 pending 身份。
        bootstrap_manifest = root / ".meta-flow" / "maintainer" / INSTALL_REL
        if bootstrap_manifest.is_file():
            install_manifest = bootstrap_manifest
    if not install_manifest.is_file():
        raise WorkspaceError(f"缺少项目安装记录: {install_manifest}；先运行 mf install claude")
    install_data = _load_yaml(install_manifest)
    if install_data.get("role") not in {"manager", "maintainer"}:
        raise WorkspaceError("当前项目不是 manager/maintainer 安装")
    if (root / LOCAL_WORKSPACE).is_file():
        raise WorkspaceError(
            f"工作区已存在: {root / LOCAL_WORKSPACE}；接入请使用 mf workspace link，"
            "不要覆盖已有工作区注册"
        )
    if not contract_dir:
        raise WorkspaceError("workspace attach 需要 --contract-dir 指定已有 contract")
    if link_mode not in {"auto", "symlink", "copy"}:
        raise WorkspaceError("link_mode 只能是 auto|symlink|copy")

    raw = Path(contract_dir).expanduser()
    contract = (root / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if not contract.is_relative_to(root):
        raise WorkspaceError("contract 目录必须在项目根目录下，才能使用 @ 导入")
    if not contract.is_dir():
        raise WorkspaceError(f"contract 目录不存在: {contract}")
    if contract == root:
        raise WorkspaceError("contract 目录不能是项目根目录")

    role_path = contract / CONTRACT_ROLE
    if role_path.is_file():
        role_data = _load_yaml(role_path)
        if role_data.get("role") != "manager":
            raise WorkspaceError(f"目标目录不是 manager contract: {contract}")
    manifest_path = contract / "workspace" / WORKSPACE_MANIFEST
    roadmap_path = contract / "roadmap" / "ROADMAP.yaml"
    if not manifest_path.is_file() and not roadmap_path.is_file():
        raise WorkspaceError(
            f"目录不是已有 contract（缺少 workspace/{WORKSPACE_MANIFEST} 与 "
            f"roadmap/ROADMAP.yaml）: {contract}"
        )
    if (contract / LOCAL_WORKSPACE).is_file():
        raise WorkspaceError(f"目标 contract 内存在工作区注册，拒绝接入: {contract / LOCAL_WORKSPACE}")

    project_id = slugify(name)
    manifest_data = _load_optional_yaml(manifest_path)
    subprojects: list[dict[str, Any]] = []
    if manifest_data is not None:
        project = manifest_data.get("project") or {}
        registered_id = str(project.get("id") or "")
        registered_name = str(project.get("name") or "")
        if registered_id and registered_id != project_id:
            raise WorkspaceError(
                f"contract 已注册项目 id={registered_id}，与 --name={name} 冲突：不覆盖已有注册"
            )
        if registered_name and slugify(registered_name) != project_id:
            raise WorkspaceError(
                f"contract 已注册项目 name={registered_name}，与 --name={name} 冲突：不覆盖已有注册"
            )
        if registered_name:
            name = registered_name
        project_id = registered_id or project_id
        contract_remote = contract_remote or (
            str(project.get("contract_remote")) if project.get("contract_remote") else None
        )
        subprojects = [
            dict(item)
            for item in manifest_data.get("subprojects") or []
            if isinstance(item, dict)
        ]

    project_kind = (
        str(((manifest_data or {}).get("project") or {}).get("kind") or "")
        or _derive_project_kind(project_id)
    )
    if manifest_data is not None and isinstance(manifest_data.get("project"), dict):
        if not manifest_data["project"].get("kind"):
            manifest_data["project"]["kind"] = project_kind
            _write_contract_manifest(contract, manifest_data)
    workspace_dir = contract / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    if not (workspace_dir / "CLAUDE.md").is_file():
        _write(
            workspace_dir / "CLAUDE.md",
            _read_or(root / "CLAUDE.md", templates.MANAGER_CLAUDE),
        )
        created.append("workspace/CLAUDE.md")
    if not (workspace_dir / "README.md").is_file():
        _write(
            workspace_dir / "README.md",
            _read_or(root / "README.md", templates.PROJECT_README),
        )
        created.append("workspace/README.md")
    if manifest_data is None:
        manifest_data = {
            "schema": 1,
            "project": {
                "name": name,
                "id": project_id,
                "kind": project_kind,
                "contract_dir": str(contract.relative_to(root)),
                "contract_remote": contract_remote,
                "link_mode": link_mode,
            },
            "subprojects": subprojects,
            "template_version": global_store.load_manifest().get("template_version"),
        }
        _write_contract_manifest(contract, manifest_data)
        created.append(f"workspace/{WORKSPACE_MANIFEST}")
    if not role_path.is_file():
        _write(contract / CONTRACT_ROLE, "role: manager\nworkspace_root: ..\n")
        created.append(str(CONTRACT_ROLE))

    state_path = contract / "state" / "current.json"
    current: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            current = loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError as exc:
            raise WorkspaceError(f"contract state/current.json 不是合法 JSON: {exc}") from exc
    roadmap_data = _load_optional_yaml(roadmap_path) or {}
    roadmaps = [
        item for item in roadmap_data.get("roadmaps") or [] if isinstance(item, dict)
    ]
    active = next((item for item in roadmaps if item.get("status") == "active"), {})
    selected = active or (roadmaps[-1] if roadmaps else {})
    roadmap = str(current.get("roadmap") or selected.get("id") or "R1")
    phase = str(current.get("phase") or "P1")
    version = str(current.get("version") or selected.get("version_target") or "0.0.0")
    if not state_path.is_file():
        # 导入基线：为缺失状态的已有 contract 生成最小 current.json，不触碰其他内容
        _write(
            state_path,
            _initial_state(project_id, roadmap=roadmap, phase=phase, version=version),
        )
        created.append("state/current.json")

    local = {
        "schema": 1,
        "project_id": project_id,
        "project_kind": project_kind,
        "project_name": name,
        "contract_dir": str(contract.relative_to(root)),
        "contract_remote": contract_remote,
        "readme_link_mode": link_mode,
        "subprojects": subprojects,
        "installed_at": _now(),
        "attached_at": _now(),
    }
    _dump_yaml(root / LOCAL_WORKSPACE, local)
    links = _refresh_root_links(root, contract, local)
    local.update(links)
    _dump_yaml(root / LOCAL_WORKSPACE, local)

    install_data["contract_dir"] = str(contract.relative_to(root))
    install_data["link_mode"] = links["readme_link_mode"]
    install_data["project_id"] = project_id
    install_data["project_kind"] = project_kind
    install_data.setdefault("install_scope", "project-root")
    install_data["updated_at"] = _now()
    _dump_yaml(install_manifest, install_data)

    from .identity import backfill_identity
    from .install import canonicalize_install_after_init, ensure_gitignore, refresh_install_files

    backfill_identity(root, project_id, project_kind)
    refresh_install_files(root)
    canonicalize_install_after_init(root)
    ensure_gitignore(contract, contract=True)
    workspace_state = ensure_workspace_state(
        root,
        contract_rel=str(contract.relative_to(root)),
        project_id=project_id,
    )
    return {
        "root": str(root),
        "contract_dir": str(contract),
        "project_id": project_id,
        "project_name": name,
        "roadmap": roadmap,
        "phase": phase,
        "version": version,
        "subprojects": subprojects,
        "created": created,
        "claude_import": links["claude_import"],
        "readme_link_mode": links["readme_link_mode"],
        "workspace_state": workspace_state,
    }


def _initial_state(
    project_id: str,
    *,
    roadmap: str = "R1",
    phase: str = "P1",
    version: str = "1.0.0-alpha.1",
) -> str:
    return (
        json.dumps(
            {
                "schema": 1,
                "project_id": project_id,
                "roadmap": roadmap,
                "phase": phase,
                "phase_status": "active",
                "version": version,
                "counts": {},
                "active_tasks": [],
                "next_action": {
                    "type": "plan",
                    "text": f"完成 {phase} 计划与 INIT-CHECKLIST",
                },
                "updated_at": _now(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


READ_LOG_REL = "state/READ-LOG.ndjson"


def ensure_contract_gitignore(
    contract: str | Path, *, dry_run: bool = False
) -> dict[str, Any]:
    """确保 contract 忽略 READ-LOG（A7）：普通读取不 dirty 工作树。

    存量迁移：追加忽略行；若 READ-LOG 已被 git 跟踪，则执行
    git rm --cached 使其回到未跟踪并受忽略。dry_run 只报告计划，不写文件。
    """
    target = Path(contract).expanduser().resolve()
    path = target / ".gitignore"
    current = path.read_text(encoding="utf-8") if path.is_file() else ""
    lines = [line.strip() for line in current.splitlines()]
    added = READ_LOG_REL not in lines
    tracked = False
    if (target / ".git").exists():
        probe = subprocess.run(
            ["git", "-C", str(target), "ls-files", "--error-unmatch", READ_LOG_REL],
            capture_output=True,
            text=True,
            check=False,
        )
        tracked = probe.returncode == 0
    if not dry_run and added:
        if current and not current.endswith("\n"):
            current += "\n"
        _write(path, current + READ_LOG_REL + "\n")
    untracked = False
    if not dry_run and tracked:
        result = subprocess.run(
            ["git", "-C", str(target), "rm", "--cached", "--quiet", READ_LOG_REL],
            capture_output=True,
            text=True,
            check=False,
        )
        untracked = result.returncode == 0
    return {
        "contract": str(target),
        "gitignore": str(path),
        "added": added,
        "tracked_before": tracked,
        "untracked": untracked,
        "dry_run": bool(dry_run),
    }


def _mfp_queue_side_guide() -> dict[str, str]:
    """MFP 队列升级两侧角色边界（MFP-0147；生产 maintainer / meta maintainer）。"""
    return {
        "production_side": (
            "生产 maintainer：负责生产子项目 `.meta-flow/improvements/` 本地队列与"
            " `<project>-contract/improvements/` 历史副本的只读检查、清理/提交；"
            "迁移/清理默认 dry-run，--apply 需用户授权与 reason，不自动删除。"
        ),
        "meta_side": (
            "meta maintainer：负责 meta-flow 源码 `improvements/` 实施层（inbox 扁平、"
            "shard/重复/索引）；`mf dev improve migrate-shards`/`reconcile` 默认 dry-run，"
            "--apply 需 --authorized-by/--reason 并写 mfp.moved ledger。"
        ),
    }


def _scan_local_queue(base: Path) -> list[str]:
    directory = base / ".meta-flow" / "improvements"
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.glob("MFP-*.yaml"))


def _scan_source_inbox_shards(base: Path) -> list[str]:
    """源码实施层 inbox shard 文件（`improvements/inbox/<dir>/...`，MFP-0147）。"""
    inbox = base / "improvements" / "inbox"
    if not inbox.is_dir():
        return []
    files: list[str] = []
    for path in sorted(inbox.rglob("*.yaml")):
        if path.parent == inbox:
            continue  # 扁平 canonical
        files.append(str(path))
    return files


def _improvements_upgrade_report(
    contract: Path, *, root: Path, project_kind: str | None
) -> dict[str, Any]:
    """升级时检查 MFP 队列（MFP-0009/0147）。

    - 生产 contract 误创建 MFP 正文：只提示 cleanup 命令，不自动删除/迁移；
    - 生产项目本地队列 `.meta-flow/improvements/`：生产 maintainer 负责清理/提交；
    - meta-flow 源码实施层 inbox shard：meta maintainer 负责扁平迁移/对账。
    默认只读；不自动改写任何 MFP。
    """
    directory = contract / "improvements"
    proposal_files = (
        sorted(path.name for path in directory.glob("MFP-*.yaml"))
        if directory.is_dir()
        else []
    )
    misplaced = proposal_files if project_kind == "production" else []
    local_queue: list[dict[str, Any]] = []
    bases: list[tuple[str, Path]] = [("workspace-root", root)]
    for item in registered_subprojects(contract):
        bases.append((str(item["id"]), Path(item["path"])))
    for label, base in bases:
        files = _scan_local_queue(base)
        if files:
            local_queue.append(
                {
                    "project": label,
                    "path": str(base / ".meta-flow" / "improvements"),
                    "files": files,
                    "count": len(files),
                }
            )
    shard_bases: list[dict[str, Any]] = []
    for label, base in bases:
        files = _scan_source_inbox_shards(base)
        if files:
            shard_bases.append(
                {
                    "project": label,
                    "path": str(base / "improvements" / "inbox"),
                    "files": files,
                    "count": len(files),
                }
            )
    shard_file_count = sum(item["count"] for item in shard_bases)
    report: dict[str, Any] = {
        "proposal_files": len(proposal_files),
        "misplaced_mfp": misplaced,
        "cleanup_command": None,
        "local_queue": local_queue,
        "local_queue_count": sum(item["count"] for item in local_queue),
        "source_inbox_shards": shard_bases,
        "shard_file_count": shard_file_count,
        "flatten_command": None,
        "boundaries": _mfp_queue_side_guide(),
    }
    if misplaced:
        report["cleanup_command"] = (
            f"mf improve cleanup --project-dir {contract} --move-to-drafts"
            "（默认 dry-run；--apply 需 --authorized-by 与 --reason）"
        )
    if local_queue:
        report["local_queue_command"] = (
            "生产 maintainer 检查后逐项 `mf improve submit <MFP>`（补交）或移除草稿；"
            "默认只读，不自动删除"
        )
    if shard_file_count:
        report["flatten_command"] = (
            "mf dev improve migrate-shards --source <meta-flow-source>"
            "（默认 dry-run；--apply 需 --authorized-by 与 --reason）"
        )
    return report


def workspace_upgrade(
    root: str | Path, *, force: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """把全局 standards/templates 的新增内容同步到 contract 仓。"""
    root = Path(root).expanduser().resolve()
    local = _load_local_workspace(root)
    contract = _contract_path(root, local)
    from .template_sync import sync_contract_trees

    distribution = sync_contract_trees(
        contract,
        state_path=root / LOCAL_META / "template-state.yaml",
        force=force,
        dry_run=dry_run,
    )
    gitignore_info = ensure_contract_gitignore(contract, dry_run=dry_run)
    project_kind = str(local.get("project_kind") or "").strip()
    if not project_kind:
        project_kind = _derive_project_kind(str(local.get("project_id") or ""))
    improvements_report = _improvements_upgrade_report(
        contract, root=root, project_kind=project_kind
    )
    if dry_run:
        return {
            "root": str(root),
            "contract_dir": str(contract),
            "force": force,
            "dry_run": True,
            "distribution": distribution,
            "skeleton_skipped": True,
            "gitignore": gitignore_info,
            "improvements_report": improvements_report,
        }
    improvements = contract / "improvements"
    improvements.mkdir(parents=True, exist_ok=True)
    readme = improvements / "README.md"
    if not readme.exists() or force:
        _write(readme, _IMPROVEMENTS_README)
    templates_readme = contract / "templates" / "README.md"
    if not templates_readme.exists() or force:
        _write(templates_readme, _TEMPLATES_README)
    for directory in (
        contract / "release",
        contract / "requirements" / "changes",
        contract / "bugs",
        contract / "knowledge",
        contract / "verification",
        contract / "state",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    if not (contract / "requirements" / "REQUIREMENTS.yaml").is_file():
        _dump_yaml(contract / "requirements" / "REQUIREMENTS.yaml", {"schema": 1, "requirements": []})
    if not (contract / "requirements" / "INDEX.md").is_file():
        _write(contract / "requirements" / "INDEX.md", templates.REQUIREMENTS_INDEX)
    if not (contract / "bugs" / "README.md").is_file():
        _write(contract / "bugs" / "README.md", templates.BUGS_README)
    if not (contract / "bugs" / "_TEMPLATE.yaml").is_file():
        _write(contract / "bugs" / "_TEMPLATE.yaml", templates.BUG_TEMPLATE)
    if not (contract / "knowledge" / "KNOWLEDGE.yaml").is_file():
        _write(contract / "knowledge" / "KNOWLEDGE.yaml", templates.KNOWLEDGE_YAML)
    if not (contract / "knowledge" / "KNOWLEDGE.md").is_file():
        _write(contract / "knowledge" / "KNOWLEDGE.md", templates.KNOWLEDGE_MD)
    state_path = contract / "state" / "current.json"
    if not state_path.is_file():
        upgrade_roadmap = _load_optional_yaml(contract / "roadmap" / "ROADMAP.yaml") or {}
        roadmaps = [
            item for item in upgrade_roadmap.get("roadmaps") or [] if isinstance(item, dict)
        ]
        active = next((item for item in roadmaps if item.get("status") == "active"), None)
        selected = active or (roadmaps[-1] if roadmaps else {})
        baseline_roadmap = str(selected.get("id") or "R1")
        baseline_version = str(selected.get("version_target") or "1.0.0-alpha.1")
        _write(
            state_path,
            _initial_state(
                str(local.get("project_id") or "project"),
                roadmap=baseline_roadmap,
                version=baseline_version,
            ),
        )
    else:
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            state_data = None
        if isinstance(state_data, dict) and "phase_status" not in state_data:
            state_data["phase_status"] = "active"
            state_path.write_text(
                json.dumps(state_data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
    if not (contract / "policies" / "CONTEXT-POLICY.yaml").is_file() or force:
        _write(contract / "policies" / "CONTEXT-POLICY.yaml", templates.CONTEXT_POLICY)
    else:
        policy_path = contract / "policies" / "CONTEXT-POLICY.yaml"
        policy_text = policy_path.read_text(encoding="utf-8")
        if "contracts/" in policy_text or "tiers:" not in policy_text:
            _write(policy_path, templates.CONTEXT_POLICY)
    roadmap_data = _load_optional_yaml(contract / "roadmap" / "ROADMAP.yaml") or {}
    for item in roadmap_data.get("roadmaps") or []:
        roadmap_id = str(item.get("id") or "")
        if not re.fullmatch(r"R\d+", roadmap_id):
            continue
        roadmap_dir = contract / "roadmap" / roadmap_id
        plan_path = roadmap_dir / "PLAN.md"
        if not plan_path.is_file():
            legacy = contract / "roadmap" / f"{roadmap_id}-PLAN.md"
            if legacy.is_file():
                plan_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(legacy, plan_path)
            else:
                _write(
                    plan_path,
                    templates.ARTIFACT_TEMPLATES["ROADMAP-PLAN.md"].replace("R{n}", roadmap_id),
                )
        for phase in ("P1", "P2", "P3", "P4", "P5"):
            phase_plan = roadmap_dir / "phases" / phase / "PLAN.md"
            if not phase_plan.is_file():
                _write(
                    phase_plan,
                    templates.ARTIFACT_TEMPLATES["PHASE-PLAN.md"]
                    .replace("R{n}", roadmap_id)
                    .replace("P{n}", phase),
                )
    return {
        "root": str(root),
        "contract_dir": str(contract),
        "force": force,
        "dry_run": dry_run,
        "distribution": distribution,
        "gitignore": gitignore_info,
        "improvements_report": improvements_report,
    }


def workspace_add_project(    root: str | Path,
    name: str,
    path: str | Path,
    *,
    remote: str | None = None,
    delivery: str | None = None,
) -> dict[str, Any]:
    """创建子项目并安装 worker。"""
    root = Path(root).expanduser().resolve()
    local = _load_local_workspace(root)
    contract = _contract_path(root, local)
    project_id = slugify(name)
    sub = (root / Path(path)).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if not sub.is_relative_to(root) or sub == contract or contract in sub.parents:
        raise WorkspaceError("子项目路径必须在项目根下，且不能是 contract 目录")
    if sub.exists() and any(sub.iterdir()) and not (sub / INSTALL_REL).is_file():
        raise WorkspaceError(f"子项目目录非空且未安装 worker: {sub}")

    from .install import install_worker

    result = install_worker(
        sub,
        delivery or name,
        workspace_root=root,
        contract_dir=contract,
        remote=remote,
    )

    entry = {
        "id": project_id,
        "path": str(sub.relative_to(root)),
        "remote": remote,
        "delivery": delivery or name,
        "agent": "worker",
    }
    subprojects = [item for item in local.get("subprojects", []) if item.get("id") != project_id]
    subprojects.append(entry)
    local["subprojects"] = subprojects
    _dump_yaml(root / LOCAL_WORKSPACE, local)

    workspace_data = _load_yaml(contract / "workspace" / WORKSPACE_MANIFEST)
    workspace_data["subprojects"] = subprojects
    _write_contract_manifest(contract, workspace_data)
    local["workspace_manifest_digest"] = _write_root_manifest(root, contract, workspace_data)
    _dump_yaml(root / LOCAL_WORKSPACE, local)

    return {"subproject": str(sub), "delivery": delivery or name, "install": result}


def workspace_link(root: str | Path) -> dict[str, Any]:
    """重建根目录 CLAUDE.md 导入、README 链接和 workspace 清单。"""
    root = Path(root).expanduser().resolve()
    local = _load_local_workspace(root)
    contract = _contract_path(root, local)
    links = _refresh_root_links(root, contract, local)
    local.update(links)
    local["linked_at"] = _now()
    _dump_yaml(root / LOCAL_WORKSPACE, local)
    # 根 CLAUDE.md 被重写后，同步 install.yaml digest（BUG-0007）
    from .install import refresh_install_files

    refresh_install_files(root)
    return {"root": str(root), **links}


def workspace_sync(
    root: str | Path,
    *,
    check: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """校验/刷新根目录生成文件。"""
    root = Path(root).expanduser().resolve()
    local = _load_local_workspace(root)
    contract = _contract_path(root, local)
    canonical = contract / "workspace" / WORKSPACE_MANIFEST
    errors: list[str] = []

    claude_path = root / "CLAUDE.md"
    if not claude_path.is_file():
        errors.append("缺少根 CLAUDE.md")
    else:
        text = claude_path.read_text(encoding="utf-8")
        expected_import = _import_path(
            os.path.relpath(contract / "workspace" / "CLAUDE.md", root)
        )
        if expected_import not in text:
            errors.append("根 CLAUDE.md 未指向 contract/workspace/CLAUDE.md")
    if not (contract / "workspace" / "CLAUDE.md").is_file():
        errors.append("缺少 contract/workspace/CLAUDE.md")

    readme = root / "README.md"
    if not readme.exists() and not readme.is_symlink():
        errors.append("缺少根 README.md")
    elif readme.is_symlink():
        target = readme.resolve()
        if target != (contract / "workspace" / "README.md").resolve():
            errors.append("根 README 软链指向错误")
    else:
        canonical_readme = (contract / "workspace" / "README.md").read_text(encoding="utf-8")
        current = readme.read_text(encoding="utf-8")
        if current.endswith(canonical_readme):
            pass
        elif check:
            errors.append("根 README 与 contract/workspace/README.md 不一致")
        elif force:
            mode, _ = _link_readme(root, contract, local.get("readme_link_mode", "auto"))
            local["readme_link_mode"] = mode
        else:
            errors.append("根 README 与 canonical 不一致；使用 --force 或 --check")

    root_manifest = root / WORKSPACE_MANIFEST
    content = yaml.safe_dump(
        _load_yaml(canonical), sort_keys=False, allow_unicode=True
    )
    if not root_manifest.is_file():
        errors.append("缺少根 mf.workspace.yaml")
    elif check:
        current = root_manifest.read_text(encoding="utf-8")
        if _digest_text(content) not in current:
            errors.append("根 mf.workspace.yaml 与 canonical 不一致")
    elif force:
        local["workspace_manifest_digest"] = _write_root_manifest(
            root, contract, _load_yaml(canonical)
        )
        _dump_yaml(root / LOCAL_WORKSPACE, local)
    result: dict[str, Any] = {"root": str(root), "errors": errors, "ok": not errors}
    if not check and not errors:
        # Public migration path for workspaces created before CHG-0042 state
        # files existed: a clean sync refreshes missing boundary/snapshot/
        # process artifacts without overwriting existing files.  Validation
        # failures and --check stay zero-write for state initialization.
        result["workspace_state"] = ensure_workspace_state(
            root, contract_rel=str(contract.relative_to(root))
        )
    return result


def workspace_status(root: str | Path) -> dict[str, Any]:
    """返回 contract 与子项目的 git/版本状态。"""
    root = Path(root).expanduser().resolve()
    local = _load_local_workspace(root)
    contract = _contract_path(root, local)
    subprojects = []
    for item in local.get("subprojects", []):
        path = (root / str(item.get("path", ""))).resolve()
        version = None
        delivery_path = path / "delivery.yaml"
        if delivery_path.is_file():
            try:
                delivery = yaml.safe_load(delivery_path.read_text(encoding="utf-8")) or {}
                version = delivery.get("version") if isinstance(delivery, dict) else None
            except yaml.YAMLError:
                version = None
        subprojects.append(
            {
                **item,
                "absolute_path": str(path),
                "version": version,
                **_git_info(path),
            }
        )
    return {
        "root": str(root),
        "project": {
            "id": local.get("project_id"),
            "name": local.get("project_name"),
            "kind": local.get("project_kind")
            or _derive_project_kind(str(local.get("project_id") or "")),
        },
        "contract": {
            "dir": str(contract),
            "remote": local.get("contract_remote"),
            **_git_info(contract),
        },
        "subprojects": subprojects,
        "claude_import": local.get("claude_import"),
        "readme_link_mode": local.get("readme_link_mode"),
    }


def doctor_global() -> list[str]:
    errors: list[str] = []
    home = global_store.global_home()
    manifest = home / "manifest.yaml"
    if not manifest.is_file():
        errors.append("缺少 ~/.meta-flow/manifest.yaml")
    else:
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            errors.append(f"manifest.yaml 不是合法 YAML: {exc}")
            data = {}
        if not data.get("repo_url"):
            errors.append("全局 manifest 缺少 repo_url")
    for name in ("manager", "designer", "maintainer", "worker"):
        if not (home / "agents" / f"{name}.md").is_file():
            errors.append(f"缺少全局 agent: agents/{name}.md")
    standards = home / "templates" / "standards"
    if any(not (standards / name).is_file() for name in templates.STANDARDS):
        errors.append("全局 standards 模板不完整")
    return errors


def archive_vr_legacy_warnings(contract: Path) -> list[str]:
    """归档 VR legacy layer 非阻断提示（DP §3.3C；活动 VR 仍严格）。"""
    warnings: list[str] = []
    for path in sorted((contract / "archive").glob("*/verification/VR-*.yaml")):
        data = _load_optional_yaml(path)
        if not isinstance(data, dict):
            continue
        layer = str(data.get("layer") or "")
        if layer and layer not in {"implementation", "design", "requirement"}:
            warnings.append(
                f"归档 VR legacy layer: {path.stem} layer={layer}；"
                "可用 mf verify migrate-archive 显式迁移（默认不改写）"
            )
    return warnings


def doctor_warnings(root: str | Path) -> list[str]:
    """doctor 非阻断提示（T033 R5）：历史安全任务缺项与负向矩阵覆盖不足。

    活跃任务缺项仍由 doctor() 作为 error；这里只收集不改变退出码的
    warning，覆盖 TASK-CARD 对历史/覆盖不足的提示要求。
    """
    root = Path(root).expanduser().resolve()
    local_path = root / LOCAL_WORKSPACE
    if not local_path.is_file():
        # ROLE-R07：bootstrap maintainer 尚未接入工作区时也提示 pending 身份
        fallback: list[str] = []
        from . import identity as identity_mod

        for label, install_dir in (
            ("根安装", root),
            ("maintainer", root / ".meta-flow" / "maintainer"),
        ):
            if (install_dir / INSTALL_REL).is_file():
                for message in identity_mod.identity_warnings(
                    identity_mod.install_identity(install_dir)
                ):
                    fallback.append(f"{label} {message}")
        return fallback
    try:
        contract = _contract_path(root, _load_yaml(local_path))
    except WorkspaceError:
        return []
    from . import roadmap as roadmap_mod
    from .state import read_current
    from .task import ACTIVE_STATUSES, task_security_errors, task_security_warnings

    warnings: list[str] = []
    # MFP-0067 A5：空阶段存在 PLAN/任务时给出 fail-closed 告警（非阻断、不判脏数据）。
    try:
        current_state = read_current(contract)
        current_roadmap = str(current_state.get("roadmap") or "")
        current_phase = str(current_state.get("phase") or "")
        structured = bool(current_roadmap) and roadmap_mod.is_p1_p6(
            contract, current_roadmap
        )
    except Exception:  # noqa: BLE001 - doctor 提示不得因单点失败中断
        current_state = {}
        current_roadmap = current_phase = ""
        structured = False
    if structured and current_phase and bool(current_state.get("phase_empty")):
        phase_dir = contract / "roadmap" / current_roadmap / "phases" / current_phase
        if (phase_dir / "PLAN.md").is_file():
            warnings.append(
                f"当前阶段 {current_phase} 为空阶段但存在 PLAN.md：确认增量后运行 "
                f"mf phase enter {current_phase} --reason <原因> 转非空；否则移除该计划"
            )
        task_files = list((phase_dir / "tasks").glob("T*/TASK.yaml"))
        if task_files:
            warnings.append(
                f"当前阶段 {current_phase} 为空阶段但存在 {len(task_files)} 个任务："
                "空阶段不得建任务；先转非空或清理任务卡"
            )
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        try:
            data = _load_yaml(path)
        except WorkspaceError:
            continue
        if data.get("kind") == "review":
            continue
        task_id = str(data.get("id") or path.parent.name)
        errors = task_security_errors(data)
        if errors and data.get("status") not in ACTIVE_STATUSES:
            warnings.append(
                f"任务 {task_id} 历史安全任务缺项: " + "；".join(errors)
            )
        for message in task_security_warnings(data):
            warnings.append(f"任务 {task_id} {message}")
        # 0146/A2：活跃任务的 legacy 绝对路径/失效引用只给 warning + remap 指引。
        if data.get("status") in ACTIVE_STATUSES:
            warnings.extend(task_path_warnings(contract, data))
    # REQ-0020：文档模型/SPEC P2 兼容/版本隔离提示（非阻断，不破坏 doctor 退出码）
    from . import docmodel

    warnings.extend(f"文档模型: {issue}" for issue in docmodel.check(contract))
    # ROLE-R01/R07：pending/缺 project_kind 的身份 warning（不改变退出码）
    from . import identity as identity_mod

    for label, install_dir in (
        ("根安装", root),
        ("maintainer", root / ".meta-flow" / "maintainer"),
    ):
        if (install_dir / INSTALL_REL).is_file():
            for message in identity_mod.identity_warnings(
                identity_mod.install_identity(install_dir)
            ):
                warnings.append(f"{label} {message}")
    workspace_ident = identity_mod.workspace_identity(root)
    if workspace_ident is not None:
        for message in identity_mod.identity_warnings(workspace_ident):
            warnings.append(f"workspace {message}")
    # GUARD-R11：子项目安装绑定缺失诊断与修复命令（非阻断 warning）
    local_data = _load_optional_yaml(local_path) or {}
    for item in local_data.get("subprojects") or []:
        if not isinstance(item, dict):
            continue
        sub_path = Path(root, str(item.get("path") or "")).resolve()
        if not _has_install_record(sub_path):
            continue
        try:
            sub_data = _load_install_data(sub_path)
        except WorkspaceError as exc:
            warnings.append(
                "子项目 " + str(item.get("id")) + " 安装绑定无法读取: " + str(exc)
            )
            continue
        missing = [
            field
            for field in ("workspace_root", "contract_dir")
            if not sub_data.get(field)
        ]
        if missing:
            separator = "、"
            warnings.append(
                "子项目 "
                + str(item.get("id"))
                + " 安装记录缺少 "
                + separator.join(missing)
                + "；运行 mf upgrade --project-dir <子项目> 或 "
                "mf install worker <子项目> --delivery <id> "
                "--workspace-root <根> --contract-dir <contract> 修复"
            )
    # MFP-0009/0147：MFP 契约层误创建、生产本地队列与源码 inbox shard 的升级指导
    # （非阻断 warning；与 workspace_upgrade 使用同一 project_kind 派生口径）。
    report = _improvements_upgrade_report(
        contract,
        root=root,
        project_kind=(
            str(local_data.get("project_kind") or "").strip()
            or _derive_project_kind(str(local_data.get("project_id") or ""))
        ),
    )
    if report["misplaced_mfp"]:
        warnings.append(
            "production contract improvements 含 "
            f"{len(report['misplaced_mfp'])} 个 MFP 正文；{report['cleanup_command']}"
        )
    if report.get("local_queue"):
        warnings.append(
            f"生产项目本地 MFP 队列 {report['local_queue_count']} 个文件"
            "（生产 maintainer 负责清理/提交；路径见 mf upgrade --dry-run "
            "improvements_report.local_queue）"
        )
    if report.get("shard_file_count"):
        warnings.append(
            "meta-flow 源码 improvements/inbox 存在 "
            f"{report['shard_file_count']} 个 shard 未归类条目；"
            f"meta maintainer 运行 {report['flatten_command']}"
        )
    # A7：READ-LOG 未忽略会让普通读取 dirty 工作树，提示升级迁移
    gitignore_path = contract / ".gitignore"
    gitignore_text = (
        gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""
    )
    if "READ-LOG.ndjson" not in gitignore_text:
        warnings.append(
            "contract .gitignore 未忽略 state/READ-LOG.ndjson；"
            "运行 mf upgrade 迁移，避免读取写日志造成工作树 dirty"
        )
    # DP §3.3C：归档 VR legacy layer 只 warning，不改变 doctor 退出码。
    warnings.extend(archive_vr_legacy_warnings(contract))
    return warnings


# T106/0036：archive move 命令级用户授权。角色侧只允许 manager/maintainer；
# apply 必须由真实用户确认（--authorized-by 不得是角色/AI/系统身份）。
ARCHIVE_MOVE_ROLES = frozenset({"manager", "maintainer"})
ARCHIVE_MOVE_AUTHORIZATION_DENY = frozenset(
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


def _archive_move_ledger(contract: Path, record: dict[str, Any]) -> None:
    """追加 archive move 审计记录到 contract ledger（不用于普通写路径）。"""
    path = contract / "state" / "ledger.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": _now(), **record}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _archive_move_relative(raw: str, label: str) -> str:
    """校验来源/目标为 archive/<roadmap>/ 内相对路径（拒绝绝对路径与 ..）。"""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        raise WorkspaceError(f"archive move {label}不能为空", 3)
    candidate = Path(text)
    if candidate.is_absolute():
        raise WorkspaceError(
            f"archive move {label}必须是相对 archive/<roadmap>/ 的路径: {raw}", 3
        )
    parts = candidate.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise WorkspaceError(
            f"archive move {label}不能包含 . 或 ..: {raw}", 3
        )
    return "/".join(parts)


def _archive_move_digest(path: Path) -> dict[str, Any]:
    """计算文件/目录内容摘要；symlink 一律拒绝（只迁移，不改原文）。"""
    if path.is_symlink():
        raise WorkspaceError(f"archive move 不接受 symlink: {path}", 3)
    if path.is_file():
        return {"kind": "file", "sha256": _digest_file(path), "files": 1}
    if not path.is_dir():
        raise WorkspaceError(f"archive move 来源必须是文件或目录: {path}", 3)
    entries: list[list[str]] = []
    for root_dir, dirnames, filenames in os.walk(path, followlinks=False):
        root_path = Path(root_dir)
        for name in sorted(dirnames) + sorted(filenames):
            child = root_path / name
            if child.is_symlink():
                raise WorkspaceError(
                    f"archive move 目录含 symlink，fail-closed: {child}", 3
                )
            if name in filenames:
                entries.append(
                    [child.relative_to(path).as_posix(), _digest_file(child)]
                )
    digest = "sha256:" + hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"kind": "dir", "sha256": digest, "files": len(entries)}


def archive_move(
    project: str | Path,
    roadmap_id: str,
    *,
    source: str,
    target: str,
    apply: bool = False,
    authorized_by: str | None = None,
    reason: str | None = None,
    actor_role: str | None = None,
) -> dict[str, Any]:
    """在 archive/<roadmap>/ 内受控迁移文件/目录（0036；默认 dry-run）。

    - 角色：仅 manager/maintainer；worker/designer 不得调用（fail-closed）。
    - 授权：apply 需要真实用户确认 ``--authorized-by``（不得为角色/AI/系统
      身份）与 ``--reason``，并写 ledger；AI 不得自授权，无授权 apply 拒绝。
    - 边界：来源/目标都必须是 archive/<roadmap>/ 内相对路径；symlink、
      ``..`` 逃逸、目标已存在（覆盖）一律拒绝；只迁移不改原文，移动前后
      digest 必须一致，否则回滚并拒绝。
    - guard 的 archive 写路径不放宽：本函数是唯一的受控迁移通道，
      1.3.6 只迁移 1 个示例，其余按需。
    """
    role = str(actor_role or "").strip()
    if role not in ARCHIVE_MOVE_ROLES:
        raise WorkspaceError(
            "archive move 只允许 manager/maintainer（命令级用户授权）；"
            f"当前角色 {role or '-'} 不得迁移归档",
            3,
        )
    contract = resolve_contract(project)
    roadmap = str(roadmap_id or "").strip()
    if not re.fullmatch(r"R\d+", roadmap):
        raise WorkspaceError(f"archive roadmap 非法: {roadmap_id}", 3)
    archive_root = (contract / "archive" / roadmap).resolve()
    if not archive_root.is_dir():
        raise WorkspaceError(f"归档不存在: archive/{roadmap}", 3)
    source_rel = _archive_move_relative(source, "来源")
    target_rel = _archive_move_relative(target, "目标")
    if source_rel == target_rel:
        raise WorkspaceError("archive move 来源与目标相同", 3)

    source_raw = archive_root / source_rel
    target_raw = archive_root / target_rel
    if source_raw.is_symlink():
        raise WorkspaceError(
            f"archive move 不接受 symlink 来源: {source_rel}", 3
        )
    source_path = source_raw.resolve()
    target_path = target_raw.resolve()
    if not source_path.is_relative_to(archive_root):
        raise WorkspaceError(f"archive move 来源越出 archive/{roadmap}: {source}", 3)
    if not target_path.is_relative_to(archive_root):
        raise WorkspaceError(f"archive move 目标越出 archive/{roadmap}: {target}", 3)
    if not source_path.exists():
        raise WorkspaceError(
            f"archive move 来源不存在: archive/{roadmap}/{source_rel}", 3
        )
    if target_raw.exists() or target_raw.is_symlink():
        raise WorkspaceError(
            f"archive move 目标已存在，拒绝覆盖: archive/{roadmap}/{target_rel}", 3
        )
    if source_path.is_dir() and target_path.is_relative_to(source_path):
        raise WorkspaceError("archive move 目标不能位于来源目录内部", 3)

    digest = _archive_move_digest(source_path)
    result: dict[str, Any] = {
        "roadmap": roadmap,
        "source": source_rel,
        "target": target_rel,
        "source_path": str(source_path),
        "target_path": str(target_path),
        "digest": digest,
        "apply": bool(apply),
    }
    if not apply:
        _archive_move_ledger(
            contract,
            {
                "event": "archive.move.dry_run",
                "roadmap": roadmap,
                "source": source_rel,
                "target": target_rel,
                "digest": digest["sha256"],
                "actor": role,
            },
        )
        return result

    user = str(authorized_by or "").strip()
    why = str(reason or "").strip()
    if not user or user.lower() in ARCHIVE_MOVE_AUTHORIZATION_DENY:
        _archive_move_ledger(
            contract,
            {
                "event": "archive.move.denied",
                "roadmap": roadmap,
                "source": source_rel,
                "target": target_rel,
                "reason": why or None,
                "requested_by": user or None,
                "actor": role,
                "detail": "缺少真实用户授权（authorized_by 不得为角色/AI 身份）",
            },
        )
        raise WorkspaceError(
            "archive move --apply 需要真实用户确认：--authorized-by <用户>"
            "（不得为角色/AI/系统身份）与 --reason <原因>；AI 不得自授权",
            3,
        )
    if not why:
        _archive_move_ledger(
            contract,
            {
                "event": "archive.move.denied",
                "roadmap": roadmap,
                "source": source_rel,
                "target": target_rel,
                "requested_by": user,
                "actor": role,
                "detail": "缺少 --reason",
            },
        )
        raise WorkspaceError(
            "archive move --apply 需要 --reason <原因>（写 ledger）", 3
        )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(source_path), str(target_path))
        moved_after = _archive_move_digest(target_path)
    except OSError as exc:
        raise WorkspaceError(f"archive move 失败: {exc}", 3) from exc
    if moved_after["sha256"] != digest["sha256"]:
        # 原文必须不变：内容不一致时回滚并拒绝（fail-closed）。
        try:
            shutil.move(str(target_path), str(source_path))
        except OSError:
            pass
        raise WorkspaceError(
            "archive move 校验失败：移动前后内容 digest 不一致，已回滚（fail-closed）",
            3,
        )
    _archive_move_ledger(
        contract,
        {
            "event": "archive.move.applied",
            "roadmap": roadmap,
            "source": source_rel,
            "target": target_rel,
            "digest": digest["sha256"],
            "reason": why,
            "authorized_by": user,
            "actor": role,
        },
    )
    result.update(
        {
            "authorized_by": user,
            "reason": why,
            "digest_after": moved_after,
        }
    )
    return result


def _has_install_gitignore(path: Path) -> bool:
    """REQ-0013：git 仓库的 .gitignore 必须包含受控安装镜像块。"""
    gitignore = path / ".gitignore"
    if not gitignore.is_file():
        return False
    text = gitignore.read_text(encoding="utf-8")
    return (
        ">>> meta-flow install mirror >>>" in text
        and "<<< meta-flow install mirror <<<" in text
    )


def _project_identity_errors(
    root: Path,
    contract: Path,
    install_data: dict[str, Any],
    local: dict[str, Any],
) -> list[str]:
    """ROLE-R02/R04：workspace/contract/安装记录 project_id 必须一致。"""
    errors: list[str] = []
    project_id = str(local.get("project_id") or "").strip()
    if not project_id:
        return errors
    manifest = _load_optional_yaml(contract / "workspace" / WORKSPACE_MANIFEST) or {}
    contract_id = str((manifest.get("project") or {}).get("id") or "").strip()
    if contract_id and contract_id != project_id:
        errors.append(
            f"contract project.id={contract_id} 与 workspace project_id={project_id} 不一致"
        )
    root_pid = str(install_data.get("project_id") or "").strip()
    if root_pid and root_pid not in {"pending", project_id}:
        errors.append(
            f"根安装 project_id={root_pid} 与 workspace project_id={project_id} 不一致"
        )
    maintainer_dir = root / ".meta-flow" / "maintainer"
    if _has_install_record(maintainer_dir):
        try:
            maintainer_data = _load_install_data(maintainer_dir)
        except WorkspaceError as exc:
            errors.append(str(exc))
            maintainer_data = {}
        maintainer_pid = str(maintainer_data.get("project_id") or "").strip()
        if maintainer_pid and maintainer_pid not in {"pending", project_id}:
            errors.append(
                f"maintainer 安装 project_id={maintainer_pid} 与 workspace project_id={project_id} 不一致"
            )
    # A2：workspace 与 install 的 contract_dir 必须非空且一致。
    raw_local_contract = str(local.get("contract_dir") or "").strip()
    if not raw_local_contract:
        errors.append(
            "workspace.yaml 缺少 contract_dir"
            "（运行 mf workspace init 或 mf workspace link 修复）"
        )
    raw_install_contract = str(install_data.get("contract_dir") or "").strip()
    if raw_install_contract:
        install_contract = Path(raw_install_contract).expanduser()
        if not install_contract.is_absolute():
            install_contract = (root / install_contract).resolve()
        else:
            install_contract = install_contract.resolve()
        if install_contract != contract:
            errors.append(
                f"install.yaml contract_dir={raw_install_contract} "
                f"与 workspace contract {contract} 不一致"
            )

    return errors


def doctor(root: str | Path) -> list[str]:
    """校验项目、workspace、contract 与子项目安装。"""
    root = Path(root).expanduser().resolve()
    errors: list[str] = []
    install_path = root / INSTALL_REL
    if not _has_install_record(root):
        return [f"缺少项目安装记录: {install_path}"]
    try:
        install_data = _load_install_data(root)
    except WorkspaceError as exc:
        return [str(exc)]
    if install_data.get("role") != "manager":
        errors.append("根目录安装角色不是 manager")
    for name in install_data.get("agents", ["manager"]):
        if not (root / ".claude" / "agents" / f"{name}.md").is_file():
            errors.append(f"缺少根 agent: .claude/agents/{name}.md")
    settings_path = root / ".claude" / "settings.json"
    if not settings_path.is_file():
        errors.append("缺少 .claude/settings.json")
    else:
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"settings.json 不是合法 JSON: {exc}")
            settings = {}
        if isinstance(settings, dict) and settings.get("agent") != "manager":
            errors.append("根 settings.json 的 agent 不是 manager")
        if isinstance(settings, dict) and not _settings_has_hook(settings):
            errors.append("根 settings.json 缺少 PreToolUse hook；运行 mf upgrade 修复")

    if (root / "contracts").exists():
        errors.append("根目录存在旧版 contracts/；请迁移或删除")
    if (root / "deliveries").exists():
        errors.append("根目录存在旧版 deliveries/；请迁移或删除")
    if (root / ".git").is_dir() and not _has_install_gitignore(root):
        errors.append(
            "根 git 仓库 .gitignore 缺少受控安装镜像块（运行 mf install claude --force 修复）"
        )

    local_path = root / LOCAL_WORKSPACE
    if not local_path.is_file():
        errors.append("缺少 .meta-flow/workspace.yaml；运行 mf workspace init")
        return errors
    try:
        local = _load_yaml(local_path)
        contract = _contract_path(root, local)
    except WorkspaceError as exc:
        return errors + [str(exc)]
    project_id = str(local.get("project_id") or "").strip()
    errors.extend(_project_identity_errors(root, contract, install_data, local))

    if _has_install_record(contract):
        try:
            designer_data = _load_install_data(contract)
        except WorkspaceError as exc:
            errors.append(str(exc))
        else:
            if designer_data.get("role") != "designer":
                errors.append("contract 安装角色不是 designer")
            designer_pid = str(designer_data.get("project_id") or "").strip()
            if designer_pid and designer_pid not in {"pending", project_id}:
                errors.append(
                    f"designer 安装 project_id={designer_pid} "
                    f"与 workspace project_id={project_id} 不一致"
                )
            if not (contract / ".claude" / "agents" / "designer.md").is_file():
                errors.append("contract 缺少 designer agent")
            designer_settings = contract / ".claude" / "settings.json"
            if not designer_settings.is_file():
                errors.append("contract 缺少 designer settings.json")
            else:
                try:
                    designer_settings_data = json.loads(
                        designer_settings.read_text(encoding="utf-8")
                    )
                except json.JSONDecodeError:
                    errors.append("contract designer settings.json 非法")
                else:
                    if designer_settings_data.get("agent") != "designer":
                        errors.append("contract settings.json 的 agent 不是 designer")
                    if not _settings_has_hook(designer_settings_data):
                        errors.append("contract settings.json 缺少 PreToolUse hook")

    for relative in (
        "workspace/CLAUDE.md",
        "workspace/README.md",
        "workspace/mf.workspace.yaml",
        "project/PROJECT-PLAN.md",
        "project/INIT-CHECKLIST.md",
        "roadmap/ROADMAP.yaml",
        "requirements/REQUIREMENTS.yaml",
        "standards/CONTEXT.md",
        "templates/README.md",
        "policies/CONTEXT-POLICY.yaml",
        "state/ledger.ndjson",
        "state/READ-LOG.ndjson",
        "archive/README.md",
        "bugs/README.md",
        "knowledge/KNOWLEDGE.yaml",
        "improvements/README.md",
    ):
        if not (contract / relative).is_file():
            errors.append(f"contract 缺少文件: {relative}")
    state_path = contract / "state" / "current.json"
    if not state_path.is_file():
        errors.append("contract 缺少 state/current.json")
    elif state_path.stat().st_size > 8192:
        errors.append(f"contract state/current.json 超过 8KB: {state_path.stat().st_size} bytes")

    claude_path = root / "CLAUDE.md"
    if not claude_path.is_file():
        errors.append("缺少根 CLAUDE.md")
    else:
        text = claude_path.read_text(encoding="utf-8")
        if "@" not in text or "workspace/CLAUDE.md" not in text:
            errors.append("根 CLAUDE.md 不是 @ contract/workspace/CLAUDE.md 导入")
    readme = root / "README.md"
    if not readme.exists() and not readme.is_symlink():
        errors.append("缺少根 README.md")
    elif readme.is_symlink() and readme.resolve() != (contract / "workspace" / "README.md").resolve():
        errors.append("根 README 软链指向错误")
    root_manifest = root / WORKSPACE_MANIFEST
    if not root_manifest.is_file():
        errors.append("缺少根 mf.workspace.yaml")

    for item in local.get("subprojects", []):
        path = (root / str(item.get("path", ""))).resolve()
        if not path.is_relative_to(root) or path == contract or contract in path.parents:
            errors.append(f"子项目路径非法: {item.get('path')}")
            continue
        if not path.is_dir():
            errors.append(f"子项目目录不存在: {item.get('path')}")
            continue
        if not _has_install_record(path):
            errors.append(f"子项目缺少安装记录: {path / INSTALL_REL}")
            continue
        try:
            sub_data = _load_install_data(path)
        except WorkspaceError as exc:
            errors.append(str(exc))
            continue
        if sub_data.get("role") != "worker":
            errors.append(f"子项目 {item.get('id')} 安装角色不是 worker")
        sub_pid = str(sub_data.get("project_id") or "").strip()
        if sub_pid and sub_pid not in {"pending", project_id}:
            errors.append(
                f"子项目 {item.get('id')} project_id={sub_pid} "
                f"与 workspace project_id={project_id} 不一致"
            )
        bound_root = sub_data.get("workspace_root")
        if bound_root:
            if Path(str(bound_root)).expanduser().resolve() != root:
                errors.append(
                    f"子项目 {item.get('id')} workspace_root 与当前工作区不一致: {bound_root}"
                )
        elif find_workspace_root(path) != root:
            errors.append(f"子项目 {item.get('id')} 安装记录缺少 workspace_root 且不在工作区内")
        bound_contract = sub_data.get("contract_dir")
        if bound_contract and Path(str(bound_contract)).expanduser().resolve() != contract:
            errors.append(
                f"子项目 {item.get('id')} contract_dir 与当前 contract 不一致: {bound_contract}"
            )
        delivery_id = item.get("delivery") or item.get("id")
        delivery_file = path / "delivery.yaml"
        if delivery_file.is_file():
            delivery_data = _load_optional_yaml(delivery_file) or {}
            if str(delivery_data.get("id") or "") != str(delivery_id):
                errors.append(
                    f"子项目 {item.get('id')} delivery.yaml id 与注册 delivery 不一致: "
                    f"{delivery_data.get('id')}"
                )
        if not (path / ".claude" / "agents" / "worker.md").is_file():
            errors.append(f"子项目 {item.get('id')} 缺少 worker agent")
        sub_settings = path / ".claude" / "settings.json"
        if not sub_settings.is_file():
            errors.append(f"子项目 {item.get('id')} 缺少 settings.json")
        else:
            try:
                data = json.loads(sub_settings.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                errors.append(f"子项目 {item.get('id')} settings.json 非法")
                data = {}
            if isinstance(data, dict) and data.get("agent") != "worker":
                errors.append(f"子项目 {item.get('id')} 默认 agent 不是 worker")
            if isinstance(data, dict) and not _settings_has_hook(data):
                errors.append(f"子项目 {item.get('id')} 缺少 PreToolUse hook；运行 mf upgrade 修复")
        if not (path / "delivery.yaml").is_file():
            errors.append(f"子项目 {item.get('id')} 缺少 delivery.yaml")
        if (path / ".git").is_dir() and not _has_install_gitignore(path):
            errors.append(
                f"子项目 {item.get('id')} .gitignore 缺少受控安装镜像块"
                "（运行 mf install worker --force 修复）"
            )

    _doctor_planning_data(contract, errors)
    from .state import reconcile  # 延迟导入，避免模块级循环

    for issue in reconcile(contract):
        errors.append(f"状态对账: {issue}")
    return errors


def _load_optional_yaml(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _settings_has_hook(settings: dict[str, Any]) -> bool:
    hooks = settings.get("hooks") or {}
    for entry in hooks.get("PreToolUse") or []:
        if not isinstance(entry, dict):
            continue
        if any(
            isinstance(item, dict) and item.get("command") == "mf hook pretool"
            for item in entry.get("hooks") or []
        ):
            return True
    return False


def _doctor_planning_data(contract: Path, errors: list[str]) -> None:
    """校验需求、任务、缺陷、知识、验证与当前状态的一致性。"""
    state_path = contract / "state" / "current.json"
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            state = raw if isinstance(raw, dict) else {}
        except json.JSONDecodeError:
            errors.append("state/current.json 不是合法 JSON")

    roadmap_data = _load_optional_yaml(contract / "roadmap" / "ROADMAP.yaml")
    roadmap_ids = []
    if roadmap_data is None:
        errors.append("roadmap/ROADMAP.yaml 缺失或非法")
    else:
        for item in roadmap_data.get("roadmaps") or []:
            roadmap_id = str(item.get("id") or "")
            roadmap_ids.append(roadmap_id)
            if not re.fullmatch(r"R\d+", roadmap_id):
                errors.append(f"路标 ID 非法: {roadmap_id}")
            if item.get("status") not in {"planned", "active", "closed"}:
                errors.append(f"路标 {roadmap_id} status 非法: {item.get('status')}")
    current_roadmap = str(state.get("roadmap") or "")
    if current_roadmap and current_roadmap not in roadmap_ids:
        errors.append(f"current.json 指向不存在路标: {current_roadmap}")
    if str(state.get("phase") or "") not in VALID_PHASES:
        errors.append(f"current.json phase 非法: {state.get('phase')}")
    phase_status = str(state.get("phase_status") or "")
    if phase_status and phase_status not in PHASE_STATUS_VALUES:
        errors.append(f"current.json phase_status 非法: {state.get('phase_status')}")

    tasks: dict[str, dict[str, Any]] = {}
    valid_status = {
        "draft",
        "ready",
        "in_progress",
        "submitted",
        "blocked",
        "accepted",
        "rejected",
        "rework",
        "cancelled",
    }
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        data = _load_optional_yaml(path)
        if data is None:
            errors.append(f"任务卡不是合法 YAML: {path.relative_to(contract)}")
            continue
        task_id = str(data.get("id") or "")
        if not task_id:
            errors.append(f"任务卡缺少 id: {path.relative_to(contract)}")
            continue
        if task_id in tasks:
            errors.append(f"任务 ID 重复: {task_id}")
        tasks[task_id] = data
        if data.get("status") not in valid_status:
            errors.append(f"任务 {task_id} status 非法: {data.get('status')}")
        if data.get("next_owner") not in {"worker", "designer", "manager", "maintainer"}:
            errors.append(f"任务 {task_id} next_owner 非法: {data.get('next_owner')}")
        for field in ("owner_role", "executor_role"):
            value = data.get(field)
            if value is not None and value not in {
                "manager",
                "designer",
                "worker",
                "maintainer",
            }:
                errors.append(f"任务 {task_id} {field} 非法: {value}")
        if (
            data.get("kind") == "design"
            and data.get("executor_role") is not None
            and data.get("owner_role")
            and data.get("owner_role") != "designer"
            and not data.get("owner_confirmation")
        ):
            errors.append(
                f"任务 {task_id} design 责任主体非 designer 但缺少 manager 确认审计"
            )
        if data.get("module") is not None and not str(data.get("module")).strip():
            errors.append(f"任务 {task_id} module 为空")
        if data.get("spec_ids") is not None and not isinstance(data.get("spec_ids"), list):
            errors.append(f"任务 {task_id} spec_ids 必须是列表")
        if data.get("evidence") is not None and not isinstance(data.get("evidence"), list):
            errors.append(f"任务 {task_id} evidence 必须是列表")
        if path.parent.name != task_id.rsplit("-", 1)[-1]:
            errors.append(f"任务 {task_id} 与目录名不一致: {path.parent.name}")
        if data.get("status") in {
            "draft",
            "ready",
            "in_progress",
            "submitted",
            "blocked",
            "rejected",
            "rework",
        }:
            from .task import task_scope_errors, task_security_errors

            path_prefixes = tuple(f"{field} " for field in TASK_PATH_FIELDS)
            for message in task_scope_errors(contract, data):
                # 0146/A2：project_dir/allowed_paths_base 无法本机解析时，doctor
                # 只给 warning + remap 指引（doctor_warnings），不改变退出码；
                # start/validate 仍 fail-closed。
                if message.startswith(path_prefixes):
                    continue
                errors.append(f"任务 {task_id} {message}")
            if data.get("kind") != "review":
                for message in task_security_errors(data):
                    errors.append(f"任务 {task_id} {message}")
    for task_id, data in tasks.items():
        for dep in data.get("depends_on") or []:
            if str(dep) not in tasks:
                errors.append(f"任务 {task_id} 依赖不存在任务: {dep}")

    from .task_links import task_links
    try:
        linked_tasks = {**tasks, **task_links(contract)}
    except WorkspaceError as exc:
        errors.append(str(exc))
        linked_tasks = tasks
    req_task_refs: dict[str, int] = {}
    for task in linked_tasks.values():
        refs = ((task.get("inputs") or {}).get("requirements")) or []
        for ref in refs:
            req_task_refs[str(ref)] = req_task_refs.get(str(ref), 0) + 1

    req_data = _load_optional_yaml(contract / "requirements" / "REQUIREMENTS.yaml")
    req_ids: set[str] = set()
    if req_data is None:
        errors.append("requirements/REQUIREMENTS.yaml 缺失或非法")
    else:
        for item in req_data.get("requirements") or []:
            req_id = str(item.get("id") or "")
            if not re.fullmatch(r"REQ-\d{4}", req_id):
                errors.append(f"需求 ID 非法: {req_id}")
                continue
            if req_id in req_ids:
                errors.append(f"需求 ID 重复: {req_id}")
            req_ids.add(req_id)
            if not str(item.get("title") or "").strip():
                errors.append(f"需求 {req_id} 缺少标题")
            if not item.get("acceptance"):
                errors.append(f"需求 {req_id} 缺少验收标准（DoR）")
            if item.get("status") in {"in_roadmap", "in_progress", "implemented"} and not req_task_refs.get(req_id):
                errors.append(f"需求 {req_id} 没有关联任务")
    for task_id, task in linked_tasks.items():
        for ref in ((task.get("inputs") or {}).get("requirements")) or []:
            if str(ref) not in req_ids:
                errors.append(f"任务 {task_id} 引用不存在需求: {ref}")

    vr_refs: dict[str, int] = {}
    active_vr_paths = sorted((contract / "verification").glob("VR-*.yaml"))
    archive_vr_paths = sorted((contract / "archive").glob("*/verification/VR-*.yaml"))
    archive_paths = set(archive_vr_paths)
    for path in sorted([*active_vr_paths, *archive_vr_paths]):
        data = _load_optional_yaml(path)
        if data is None:
            errors.append(f"验证记录不是合法 YAML: {path.relative_to(contract)}")
            continue
        if data.get("layer") not in {"implementation", "design", "requirement"}:
            # DP §3.3C（U6）：归档 legacy layer 只 warning（archive_vr_legacy_warnings），
            # 不加入 errors；活动 VR 仍严格。
            if path not in archive_paths:
                errors.append(f"验证记录 {path.stem} layer 非法: {data.get('layer')}")
        if data.get("result") not in {"PASS", "PASS_WITH_RISK", "FAIL", "BLOCKED"}:
            errors.append(f"验证记录 {path.stem} result 非法: {data.get('result')}")
        if data.get("result") == "FAIL" and not data.get("bugs"):
            errors.append(f"验证记录 {path.stem} FAIL 但未关联 BUG")
        for ref in data.get("requirement_refs") or []:
            vr_refs[str(ref)] = vr_refs.get(str(ref), 0) + 1
            if str(ref) not in req_ids:
                errors.append(f"验证记录 {path.stem} 引用不存在需求: {ref}")

    for req_id in req_ids:
        req = next(
            item
            for item in (req_data or {}).get("requirements") or []
            if item.get("id") == req_id
        )
        if req.get("status") == "verified" and not vr_refs.get(req_id):
            errors.append(f"需求 {req_id} 已 verified 但没有验证记录")

    for path in sorted((contract / "bugs").glob("BUG-*.yaml")):
        data = _load_optional_yaml(path)
        if data is None:
            errors.append(f"缺陷不是合法 YAML: {path.relative_to(contract)}")
            continue
        if data.get("severity") not in {"blocker", "critical", "major", "minor", "trivial"}:
            errors.append(f"缺陷 {path.stem} severity 非法: {data.get('severity')}")
        if not data.get("status"):
            errors.append(f"缺陷 {path.stem} 缺少 status")

    knowledge_data = _load_optional_yaml(contract / "knowledge" / "KNOWLEDGE.yaml")
    if knowledge_data is None:
        errors.append("knowledge/KNOWLEDGE.yaml 缺失或非法")
    else:
        for key in ("terms", "behaviors", "conventions", "preferences", "lessons"):
            if not isinstance(knowledge_data.get(key, []), list):
                errors.append(f"KNOWLEDGE.yaml {key} 必须是列表")

    policy_path = contract / "policies" / "CONTEXT-POLICY.yaml"
    policy_data = _load_optional_yaml(policy_path)
    if policy_data is None:
        errors.append("policies/CONTEXT-POLICY.yaml 缺失或非法")
    else:
        text = policy_path.read_text(encoding="utf-8")
        if "contracts/" in text:
            errors.append("CONTEXT-POLICY.yaml 仍使用旧 contracts/ 路径")
        state_policy = policy_data.get("state") or {}
        if int(state_policy.get("max_bytes") or 0) > 8192:
            errors.append("CONTEXT-POLICY.yaml state.max_bytes 超过 8192")
        worker_deny = [str(item) for item in ((policy_data.get("roles") or {}).get("worker") or {}).get("deny") or []]
        if not any("archive" in item for item in worker_deny):
            errors.append("CONTEXT-POLICY.yaml worker 未禁止 archive")
        tiers = policy_data.get("tiers") or {}
        if not tiers:
            errors.append("CONTEXT-POLICY.yaml 缺少 hot/warm/cold tiers")
        elif not any("archive" in str(item) for item in tiers.get("cold") or []):
            errors.append("CONTEXT-POLICY.yaml cold 层未包含 archive")
        for role_name in ("manager", "worker"):
            budget = ((policy_data.get("roles") or {}).get(role_name) or {}).get("budget") or {}
            if int(budget.get("bytes") or 0) > 131072:
                errors.append(f"CONTEXT-POLICY.yaml {role_name} 读预算超过 128KB")

    for relative, max_bytes in (
        ("requirements/INDEX.md", 65536),
        ("requirements/TRACE.md", 262144),
        ("knowledge/KNOWLEDGE.md", 8192),
        ("project/PROJECT-PLAN.md", 65536),
    ):
        path = contract / relative
        if path.is_file() and path.stat().st_size > max_bytes:
            errors.append(f"热区文档超过 {max_bytes} 字节: {relative}")

    for directory in (contract / "specs", contract / "architecture"):
        if not directory.is_dir():
            continue
        for path in directory.rglob("*.md"):
            if "drafts" in path.parts or path.name == "INDEX.md":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if re.search(r"archive/R\d+", text):
                errors.append(f"活动文档引用归档: {path.relative_to(contract)}")
