"""角色技能（Skills）：发现、解析与结构校验（REQ-0020 / SPEC-FRAMEWORK R4）。

角色提示词只定义身份/权限/工作区；具体活动流程由 skill 承载。
skill 不改权限：越权仍由 role/guard/CLI 拒绝。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from . import global_store
from .host_adapter.artifacts import parse_flat_yaml
from .host_adapter.disk import current_install_session, read_install_snapshot
from .host_adapter.role_skills import SKILL_ROOTS, role_document, role_triggers, skill_path
from .host_adapter.rules import CURRENT_RULE_VERSION
from .workspace import WorkspaceError, resolve_contract

REQUIRED_KEYS = ("name", "roles", "trigger", "inputs", "outputs", "read", "write")
REQUIRED_SECTIONS = ("步骤", "门禁", "失败/升级", "证据", "反模式")
VALID_ROLES = {"manager", "designer", "worker", "maintainer", "user"}


class SkillError(Exception):
    """技能操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _split(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, text[end + 5 :]


def skill_dirs(project: str | Path) -> list[Path]:
    """技能发现路径（优先级从高到低）。

    - 子项目 `skills/`、`templates/skills/`（项目自定义优先）；
    - contract `skills/`（init/upgrade 分发的工作区副本）；
    - 全局 `~/.meta-flow/templates/skills/`（最低优先级，项目同名覆盖全局）。
    """
    contract = resolve_contract(project)
    project_path = Path(project).expanduser().resolve()
    candidates = [
        project_path / "skills",
        project_path / "templates" / "skills",
        contract / "skills",
        global_store.global_home() / "templates" / "skills",
    ]
    seen: set[Path] = set()
    result = []
    for item in candidates:
        resolved = item.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if item.is_dir():
            result.append(item)
    return result


def _installed_skills(project: str | Path) -> list[dict[str, Any]]:
    """Check every native copy before allowing a name to shadow the old catalog."""
    root = Path(project).expanduser().resolve()
    manifest = root / ".meta-flow/install.yaml"
    if manifest.parent.is_symlink() or manifest.is_symlink():
        raise SkillError(f"拒绝通过符号链接读取安装记录: {manifest}")
    if not manifest.is_file():
        return []
    metadata = parse_flat_yaml(manifest.read_text(encoding="utf-8"))
    role = metadata.get("role", "")
    triggers = role_triggers(role)
    host = metadata.get("host", "")
    if not metadata.get("rule_version") and metadata.get("schema") != "3":
        return []
    if not triggers:
        raise SkillError(f"{manifest} 安装角色不可解析: {role}")
    if host not in (*SKILL_ROOTS, "both"):
        raise SkillError(f"{manifest} {role} 的宿主不可解析: {host}")
    results = []
    session = current_install_session(root)
    if session:
        if (host not in {"both", session["host"]} or role != session["role"]
                or metadata.get("project_id") != session["project_id"]):
            raise SkillError(f"{manifest} 安装身份与当前会话不匹配")
        host = session["host"]
    for selected in SKILL_ROOTS if host == "both" else (host,):
        snapshot = read_install_snapshot(root, role=role, host=selected, check_peer=False)
        for trigger, name in triggers.items():
            path = root / skill_path(selected, name)
            errors = [
                f["message"]
                for f in snapshot.findings
                if f.get("host", selected) == selected
                and (f.get("name") == name or f.get("name") not in triggers.values())
            ]
            if snapshot.rule_version != CURRENT_RULE_VERSION or not snapshot.project_id:
                errors.append(f"{manifest} 项目或版本不匹配: {snapshot.rule_version}")
            results.append(
                {
                    "name": name,
                    "path": str(path),
                    "role": role,
                    "host": selected,
                    "version": CURRENT_RULE_VERSION,
                    "trigger": trigger,
                    "errors": errors,
                }
            )
    return results


def _checked_document(item: dict[str, Any]) -> str:
    # The snapshot verified the exact bytes. Do not reopen a replacement
    # (possibly a symlink) between validation and display.
    return role_document(item["role"], item["trigger"], item["name"]).decode()


def _catalog(project: str | Path, installed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in installed:
        name = item["name"]
        if name in seen:
            continue
        seen.add(name)
        if any(row["errors"] for row in installed if row["name"] == name):
            continue
        path = Path(item["path"])
        meta, _ = _split(_checked_document(item))
        items.append(
            {
                "name": name,
                "path": path,
                "source": str(path.parent),
                "roles": meta["roles"],
                "trigger": meta["trigger"],
                "meta": meta,
            }
        )
    try:
        directories = skill_dirs(project)
    except WorkspaceError:
        if not installed:
            raise
        # Standalone canonical installations have no legacy contract catalog.
        return items
    for directory in directories:
        for path in sorted(directory.glob("*.md")):
            if path.name.upper().startswith("INDEX"):
                continue
            meta, _body = _split(path.read_text(encoding="utf-8"))
            name = str(meta.get("name") or path.stem)
            if name in seen:
                continue
            seen.add(name)
            items.append(
                {
                    "name": name,
                    "path": path,
                    "source": str(directory),
                    "roles": [str(role) for role in meta.get("roles") or []],
                    "trigger": meta.get("trigger"),
                    "meta": meta,
                }
            )
    return items


def discover_skills(project: str | Path) -> list[dict[str, Any]]:
    return _catalog(project, _installed_skills(project))


def show_skill(project: str | Path, name: str) -> dict[str, Any]:
    installed = _installed_skills(project)
    errors = [error for row in installed if row["name"] == name for error in row["errors"]]
    if errors:
        raise SkillError("；".join(errors))
    for row in installed:
        if row["name"] == name:
            meta, body = _split(_checked_document(row))
            return {"name": name, "path": row["path"], "meta": meta, "body": body}
    matches = [item for item in _catalog(project, installed) if item["name"] == name]
    if not matches:
        raise SkillError(f"技能不存在: {name}。请用 mf skill list 核对当前目录的角色技能索引，"
                         "其他角色的技能请在对应绑定目录查询。")
    item = matches[0]
    text = Path(item["path"]).read_text(encoding="utf-8")
    meta, body = _split(text)
    return {
        "name": item["name"],
        "path": str(item["path"]),
        "meta": meta,
        "body": body,
    }


def validate_skill(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"无法读取: {exc}"]
    meta, body = _split(text)
    if not meta:
        return ["缺少 YAML front matter"]
    for key in REQUIRED_KEYS:
        if meta.get(key) in (None, "", []):
            errors.append(f"缺少 front matter: {key}")
    roles = meta.get("roles") or []
    if not isinstance(roles, list) or not roles:
        errors.append("roles 必须是非空列表")
    else:
        unknown = [role for role in roles if str(role) not in VALID_ROLES]
        if unknown:
            errors.append(f"未知角色: {', '.join(str(item) for item in unknown)}")
    for section in REQUIRED_SECTIONS:
        if f"## {section}" not in body:
            errors.append(f"缺少章节: ## {section}")
    if len(body) > 6000:
        errors.append("skill 超过 1 页（>6000 字符）")
    return errors


def validate_skills(project: str | Path) -> list[dict[str, Any]]:
    installed = _installed_skills(project)
    results = list(installed)
    for item in _catalog(project, installed):
        if any(row["name"] == item["name"] for row in installed):
            continue
        path = Path(item["path"])
        errors = validate_skill(path)
        results.append({"name": item["name"], "path": str(path), "errors": errors})
    return results
