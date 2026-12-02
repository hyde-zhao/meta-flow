"""项目身份（project_id/project_kind/install_scope）与 designer 临时提权。

SPEC-R3-ROLE ROLE-R01/R02/R04/R06/R19：项目身份是角色/任务/guard 的共同判定源。
身份数据只写受控入口（mf workspace init/attach、mf install、SessionStart、
`mf role grant`）；guard 只读，用于跨项目 fail-closed 与全局 ~/.meta-flow
边界判定。

兼容：旧 install.yaml/anchor 缺字段时按 project_id 推导
（project_id == "meta-flow" → meta-flow，否则 production）并给出 warning；
mf upgrade / mf workspace init|attach 回填显式值。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

PROJECT_KINDS = ("meta-flow", "production")
INSTALL_SCOPES = (
    "project-root",
    "contract",
    "subproject",
    "maintainer-standalone",
    "global",
)
PENDING = "pending"
META_FLOW_PROJECT_ID = "meta-flow"
GLOBAL_PROJECT_ID = "meta-flow-global"
ROLE_SCOPES = {
    "manager": "project-root",
    "designer": "contract",
    "worker": "subproject",
    "maintainer": "maintainer-standalone",
}
GRANTS_DIR = Path(".meta-flow") / "grants"
GRANTS_FILE = "grants.yaml"
GRANT_TOOLS = (
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "Grep",
    "Glob",
    "Bash",
    "Skill",
    "skill",
    "plugin",
)
GRANT_BASH_PREFIX = "Bash:"


def derive_project_kind(project_id: str | None) -> str | None:
    """按 ROLE-R01：project_id == "meta-flow" → meta-flow，否则 production。"""
    pid = str(project_id or "").strip()
    if not pid:
        return None
    if pid == PENDING:
        return PENDING
    return META_FLOW_PROJECT_ID if pid == META_FLOW_PROJECT_ID else "production"


def normalize_project_kind(value: Any, project_id: str | None) -> tuple[str | None, bool]:
    """返回 (kind, 是否缺失推导)；显式非法 kind 视为缺失并推导。"""
    raw = str(value or "").strip()
    if raw in PROJECT_KINDS:
        return raw, False
    kind = derive_project_kind(project_id)
    return kind, kind is not None


def _now() -> datetime:
    return datetime.now(UTC)


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def _norm_id(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _as_dir(path: Path) -> Path:
    target = Path(path).expanduser()
    if target.exists() and target.is_file():
        return target.parent
    return target if target.is_dir() else target.parent


def identity_warnings(identity: dict[str, Any] | None) -> list[str]:
    """身份 warning（ROLE-R01/N7）：缺 project_kind 推导、pending 未回填。"""
    if not identity:
        return []
    warnings: list[str] = []
    pid = _norm_id(identity.get("project_id"))
    if pid == PENDING:
        warnings.append(
            "project_id=pending（bootstrap 安装）；mf workspace init/attach 或 "
            "mf upgrade 后回填"
        )
    elif identity.get("project_kind_missing"):
        warnings.append(
            f"安装记录缺少 project_kind；按 project_id={pid} 推导为 "
            f"{identity.get('project_kind')}（mf upgrade 回填显式值）"
        )
    return warnings


def workspace_identity(start: str | Path) -> dict[str, Any] | None:
    """当前目录所属 workspace/contract 的项目身份（ROLE-R01/R02）。"""
    from .workspace import find_contract_root, find_workspace_root

    path = _as_dir(Path(start)).resolve()
    root = find_workspace_root(path)
    if root is not None:
        data = _load_yaml(root / ".meta-flow" / "workspace.yaml")
        pid = _norm_id(data.get("project_id"))
        if not pid:
            return None
        kind, missing = normalize_project_kind(data.get("project_kind"), pid)
        return {
            "project_id": pid,
            "project_kind": kind,
            "install_scope": "project-root",
            "workspace_root": str(root),
            "source": "workspace.yaml",
            "project_kind_missing": missing,
        }
    contract = find_contract_root(path)
    if contract is not None:
        return contract_identity(contract)
    return None


def contract_identity(contract: str | Path) -> dict[str, Any] | None:
    """contract 清单（workspace/mf.workspace.yaml）的项目身份。"""
    from .workspace import find_workspace_root

    path = Path(contract).expanduser().resolve()
    data = _load_yaml(path / "workspace" / "mf.workspace.yaml")
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    pid = _norm_id(project.get("id"))
    if not pid:
        root = find_workspace_root(path)
        if root is not None:
            local = _load_yaml(root / ".meta-flow" / "workspace.yaml")
            pid = _norm_id(local.get("project_id"))
    if not pid:
        return None
    kind, missing = normalize_project_kind(project.get("kind"), pid)
    return {
        "project_id": pid,
        "project_kind": kind,
        "install_scope": "contract",
        "contract_dir": str(path),
        "source": "contract",
        "project_kind_missing": missing,
    }


def install_identity(install_dir: str | Path) -> dict[str, Any] | None:
    """读取 <dir>/.meta-flow/install.yaml 的项目身份（ROLE-R01）。"""
    base = Path(install_dir).expanduser().resolve()
    data = _load_yaml(base / ".meta-flow" / "install.yaml")
    if not data:
        return None
    role = str(data.get("role") or "")
    pid = _norm_id(data.get("project_id"))
    kind, missing = normalize_project_kind(data.get("project_kind"), pid)
    scope = _norm_id(data.get("install_scope")) or ROLE_SCOPES.get(role)
    return {
        "role": role,
        "project_id": pid or PENDING,
        "project_kind": kind,
        "install_scope": scope,
        "delivery": _norm_id(data.get("delivery")),
        "install_dir": str(base),
        "source": "install.yaml",
        "project_kind_missing": missing and (pid not in {None, PENDING}),
    }


def identity_for_path(path: str | Path) -> dict[str, Any] | None:
    """目标路径所属项目的身份：最近安装记录 > workspace 根 > contract。

    用于 guard 判定写入/读取目标属于哪个 project_id/project_kind。
    """
    target = _as_dir(Path(path)).resolve()
    for candidate in (target, *target.parents):
        ident = install_identity(candidate)
        if ident is not None:
            return ident
        if (candidate / ".meta-flow" / "workspace.yaml").is_file():
            return workspace_identity(candidate)
        if (candidate / ".meta-flow" / "role.yaml").is_file() and (
            candidate / "workspace"
        ).is_dir():
            return contract_identity(candidate)
    return None


def project_mismatch(
    left: dict[str, Any] | None, right: dict[str, Any] | None
) -> str | None:
    """两个身份 project_id 不一致时返回说明（ROLE-R04 fail-closed）。"""
    if not left or not right:
        return None
    left_id = _norm_id(left.get("project_id"))
    right_id = _norm_id(right.get("project_id"))
    if not left_id or not right_id:
        return None
    if left_id in {PENDING} or right_id in {PENDING}:
        return None
    if left_id != right_id:
        return (
            f"project mismatch: {left_id} != {right_id}；"
            "跨项目的任务/写入/guard 判定必须拒绝（不得按 cwd 静默切换项目）"
        )
    return None


def backfill_identity(
    root: str | Path, project_id: str, project_kind: str | None = None
) -> dict[str, list[str]]:
    """把 workspace 内安装记录的 pending/缺失身份回填（ROLE-R07）。

    覆盖项目根 manager、contract designer、子项目 worker、.meta-flow/maintainer。
    只回填缺失/pending 字段，不覆盖已有显式值。
    """
    base = Path(root).expanduser().resolve()
    kind = project_kind or derive_project_kind(project_id) or "production"
    local = _load_yaml(base / ".meta-flow" / "workspace.yaml")
    targets: list[Path] = [base]
    raw_contract = _norm_id(local.get("contract_dir"))
    if raw_contract:
        contract = Path(raw_contract).expanduser()
        contract = (
            contract.resolve()
            if contract.is_absolute()
            else (base / contract).resolve()
        )
        if contract.is_dir():
            targets.append(contract)
    maintainer_dir = base / ".meta-flow" / "maintainer"
    if maintainer_dir.is_dir():
        targets.append(maintainer_dir)
    for item in local.get("subprojects") or []:
        if not isinstance(item, dict):
            continue
        sub = base / str(item.get("path") or "")
        if sub.is_dir():
            targets.append(sub.resolve())
    updated: list[str] = []
    for target in targets:
        path = target / ".meta-flow" / "install.yaml"
        if not path.is_file():
            continue
        data = _load_yaml(path)
        if not data:
            continue
        changed = False
        if _norm_id(data.get("project_id")) in {None, PENDING}:
            data["project_id"] = project_id
            changed = True
        if _norm_id(data.get("project_kind")) in {None, PENDING}:
            data["project_kind"] = kind
            changed = True
        if changed:
            data["updated_at"] = _now().isoformat()
            _dump_yaml(path, data)
            updated.append(str(path))
    return {"updated": updated, "project_id": project_id, "project_kind": kind}


# ---------------------------------------------------------------------------
# designer 临时提权（ROLE-R19）
# ---------------------------------------------------------------------------


def grants_path(root: str | Path) -> Path:
    return Path(root).expanduser().resolve() / GRANTS_DIR / GRANTS_FILE


def load_grants(root: str | Path) -> list[dict[str, Any]]:
    data = _load_yaml(grants_path(root))
    items = data.get("grants") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _parse_iso(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def active_grants(
    root: str | Path, role: str = "designer", *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """有效 grant：status=active、未过期、角色匹配。"""
    moment = now or _now()
    result = []
    for grant in load_grants(root):
        if role and str(grant.get("role") or "") != role:
            continue
        if str(grant.get("status") or "active") != "active":
            continue
        expires = _parse_iso(grant.get("expires_at"))
        if expires is None or expires <= moment:
            continue
        result.append(grant)
    return result


def grant_tool_matches(tools: list[str], tool: str) -> bool:
    """ROLE-R19：grant 只放行 tools 显式声明的工具（最小权限）。

    tools 含 Write 不得放大为 Bash；Bash 只认 ``Bash`` 或 ``Bash:<子集>`` 声明。
    """
    for item in tools:
        if item == tool:
            return True
        if tool == "Bash" and item.startswith(GRANT_BASH_PREFIX):
            return True
    return False


def grant_matches(grant: dict[str, Any], path: str, tool: str = "Write") -> bool:
    """grant scope/tools 判定；tools 为空视为不授权。"""
    tools = [str(item) for item in grant.get("tools") or []]
    if not tools:
        return False
    if not grant_tool_matches(tools, tool):
        return False
    scope = str(grant.get("scope") or "").strip()
    if not scope:
        return False
    normalized = str(path).replace("\\", "/")
    scope_norm = scope.replace("\\", "/")
    if any(ch in scope_norm for ch in "*?[]"):
        from .task import _matches

        return _matches(normalized, [scope_norm])
    base = scope_norm.rstrip("/")
    return normalized == base or normalized.startswith(base + "/")


def grant_scope_allows(root: str | Path, path: str, tool: str = "Write") -> bool:
    """designer 在有效 grant 的 TTL/scope/tools 内放行（ROLE-A10）。"""
    for grant in active_grants(root, "designer"):
        if grant_matches(grant, path, tool):
            return True
    return False


def add_grant(
    root: str | Path,
    *,
    role: str,
    scope: str,
    tools: list[str],
    ttl_minutes: int,
    reason: str,
    approved_by: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    """写入 designer 时间盒 grant；调用方负责 maintainer 角色与用户确认。"""
    if role != "designer":
        raise ValueError("grant 只支持 designer（ROLE-R19）")
    if ttl_minutes <= 0 or ttl_minutes > 480:
        raise ValueError("--ttl 必须在 1..480 分钟之间")
    if not str(scope or "").strip():
        raise ValueError("grant 必须提供 --scope")
    if not tools:
        raise ValueError("grant 必须提供 --tools 子集")
    cleaned = [
        item
        for item in tools
        if item in GRANT_TOOLS or item.startswith(GRANT_BASH_PREFIX)
    ]
    if not cleaned:
        raise ValueError(
            f"--tools 只能是 {', '.join(GRANT_TOOLS)} 或 Bash:<子集> 的子集"
        )
    target = grants_path(root)
    data = _load_yaml(target)
    items = data.get("grants") if isinstance(data.get("grants"), list) else []
    now = _now()
    existing = {
        str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id")
    }
    seq = 1
    while f"GRANT-{seq:02d}" in existing:
        seq += 1
    grant = {
        "id": f"GRANT-{seq:02d}",
        "role": "designer",
        "scope": str(scope),
        "tools": cleaned,
        "ttl_minutes": ttl_minutes,
        "reason": str(reason).strip(),
        "granted_by": "maintainer",
        "approved_by": approved_by,
        "session_id": session_id,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(),
        "status": "active",
    }
    items.append(grant)
    _dump_yaml(target, {"schema": 1, "grants": items})
    return grant


def revoke_grant(root: str | Path, grant_id: str) -> dict[str, Any]:
    target = grants_path(root)
    data = _load_yaml(target)
    items = data.get("grants") if isinstance(data.get("grants"), list) else []
    gid = str(grant_id or "").strip()
    if not re.fullmatch(r"GRANT-[0-9]{2,}", gid):
        raise ValueError(f"grant id 非法: {grant_id!r}")
    for item in items:
        if isinstance(item, dict) and str(item.get("id")) == gid:
            item["status"] = "revoked"
            item["revoked_at"] = _now().isoformat()
            _dump_yaml(target, {"schema": 1, "grants": items})
            return item
    raise ValueError(f"grant 不存在: {gid}")


def is_grant_path(path: str | Path) -> bool:
    """grant 文件只能由 `mf role grant/revoke`（maintainer + 用户确认）写入。"""
    parts = Path(path).parts
    for index, part in enumerate(parts):
        if part == ".meta-flow" and index + 1 < len(parts) and parts[index + 1] == "grants":
            return True
    return False
