"""安装分发：模板增量同步、不覆盖自定义、覆盖前备份、只读报告与 dry-run。

设计：`SPEC-R2-P4-WIDP-TEMPLATES` R5/G5、`DP-R2-P4-WIDP-TEMPLATES` §10/D2-4。

四个安装层：

- contract `templates/` / `standards/` / `skills/`：设计/项目权威（manager 定稿）；
- source `templates/` 与 `src/meta_flow/*_templates.py`：嵌入副本；
- 全局 `~/.meta-flow/templates/{artifacts,standards,skills}/`：安装层；
- 工作区 `contract/{templates,standards,skills}/`：init/upgrade 增量复制，不覆盖自定义。

同步语义（按文件）：

- 缺失 → 创建；
- 已安装且未修改（当前 digest == 上次安装 digest）→ 覆盖前备份并更新；
- 用户自定义（当前 digest 与上次安装不同）→ 不覆盖；写 `.new` 旁路文件并报告冲突；
- 只读目标需要更新 → 显式报告，不写、不部分写；
- 重复执行幂等；无内容变化时内容 mutation = 0；`--dry-run`/预检只输出计划。
"""

from __future__ import annotations

import hashlib
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

BACKUP_SUFFIX = ".bak"
SIDECAR_SUFFIX = ".new"
STATE_FILE = "template-state.yaml"
STATE_SCHEMA = 1


def _now() -> str:
    return datetime.now(UTC).isoformat()


def digest_text(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _writable(path: Path) -> bool:
    """只读报告：按 mode 位判断，不依赖 root 下 os.access 的宽松语义。"""
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return bool(stat.S_IMODE(mode) & 0o222)


def _read_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": STATE_SCHEMA, "trees": {}}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return {"schema": STATE_SCHEMA, "trees": {}}
    if not isinstance(data, dict):
        return {"schema": STATE_SCHEMA, "trees": {}}
    trees = data.get("trees")
    if not isinstance(trees, dict):
        data["trees"] = {}
    data.setdefault("schema", STATE_SCHEMA)
    return data


def _dump_state(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _write_state(path: Path, state: dict[str, Any], dry_run: bool) -> bool:
    if dry_run:
        return False
    state["updated_at"] = _now()
    content = _dump_state(state)
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    _atomic_write(path, content)
    return True


def _atomic_write(path: Path, content: str) -> None:
    """同目录临时文件 + os.replace，失败清理临时文件，不留下部分写。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _backup(path: Path) -> Path:
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    _atomic_write(backup, path.read_text(encoding="utf-8"))
    return backup


def _sidecar(path: Path, content: str) -> Path | None:
    sidecar = path.with_name(path.name + SIDECAR_SUFFIX)
    if sidecar.is_file() and sidecar.read_text(encoding="utf-8") == content:
        return None
    _atomic_write(sidecar, content)
    return sidecar


def _plan() -> dict[str, Any]:
    return {
        "created": [],
        "updated": [],
        "unchanged": [],
        "custom_skipped": [],
        "readonly": [],
        "orphaned": [],
        "sidecars": [],
        "backups": [],
        "errors": [],
        "mutations": 0,
    }


def sync_tree(
    kind: str,
    files: dict[str, str],
    target: Path,
    *,
    state_path: Path,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """按文件增量同步 `files` 到 `target`；返回计划/执行结果。"""
    target = Path(target)
    state_path = Path(state_path)
    result = _plan()
    result.update(
        {
            "kind": kind,
            "target": str(target),
            "state_path": str(state_path),
            "dry_run": bool(dry_run),
        }
    )
    if not target.is_dir() and not dry_run:
        target.mkdir(parents=True, exist_ok=True)

    state = _read_state(state_path)
    trees = state.setdefault("trees", {})
    previous = trees.get(kind)
    if not isinstance(previous, dict):
        previous = {}
    known = {str(name) for name in previous}

    for name in sorted(files):
        content = files[name]
        destination = target / name
        digest = digest_text(content)
        if not destination.exists():
            result["created"].append(name)
            result["mutations"] += 1
            if not dry_run:
                try:
                    _atomic_write(destination, content)
                except OSError as exc:
                    result["errors"].append(f"{name}: 创建失败: {exc}")
                    result["mutations"] -= 1
                    continue
                previous[name] = {"digest": digest, "installed_at": _now()}
            continue

        try:
            current = destination.read_text(encoding="utf-8")
        except OSError as exc:
            result["readonly"].append(name)
            result["errors"].append(f"{name}: 读取失败: {exc}")
            continue
        current_digest = digest_text(current)
        if current == content:
            result["unchanged"].append(name)
            if name not in previous:
                previous[name] = {"digest": current_digest, "installed_at": _now()}
            elif previous[name].get("digest") != current_digest:
                previous[name]["digest"] = current_digest
            continue

        if destination.is_symlink() or not _writable(destination):
            result["readonly"].append(name)
            result["errors"].append(f"{name}: 只读/符号链接，跳过（不部分写）")
            continue

        installed_digest = str((previous.get(name) or {}).get("digest") or "")
        if installed_digest and installed_digest == current_digest:
            result["updated"].append(name)
            result["mutations"] += 1
            if not dry_run:
                try:
                    result["backups"].append(str(_backup(destination)))
                    _atomic_write(destination, content)
                except OSError as exc:
                    result["mutations"] -= 1
                    result["errors"].append(f"{name}: 更新失败: {exc}")
                    continue
                previous[name] = {"digest": digest, "installed_at": _now()}
            continue

        if force:
            result["updated"].append(name)
            result["mutations"] += 1
            if not dry_run:
                try:
                    result["backups"].append(str(_backup(destination)))
                    _atomic_write(destination, content)
                except OSError as exc:
                    result["mutations"] -= 1
                    result["errors"].append(f"{name}: 强制更新失败: {exc}")
                    continue
                previous[name] = {"digest": digest, "installed_at": _now()}
            continue

        # 自定义或 legacy（无安装记录）：不覆盖，写 .new 旁路并报告。
        result["custom_skipped"].append(name)
        if not dry_run:
            try:
                sidecar = _sidecar(destination, content)
            except OSError as exc:
                result["errors"].append(f"{name}: 写 .new 失败: {exc}")
                continue
            if sidecar is not None:
                result["sidecars"].append(str(sidecar))
                result["mutations"] += 1

    for name in sorted(known - set(files)):
        if (target / name).exists():
            result["orphaned"].append(name)

    trees[kind] = previous
    if not dry_run and previous is not None:
        _write_state(state_path, state, dry_run=False)
    return result


def source_files(kind: str) -> dict[str, str]:
    """返回某一安装层的权威文件映射（来自 source 嵌入模板）。"""
    from . import templates

    mapping = {
        "standards": templates.STANDARDS,
        "artifacts": templates.ARTIFACT_TEMPLATES,
        "skills": getattr(templates, "SKILL_TEMPLATES", {}) or {},
    }
    return mapping[kind]


def sync_workspace_tree(
    kind: str,
    target: Path,
    *,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """同步单个模板树到工作区目标；默认状态存放在目标父目录 `.meta-flow/`。"""
    target = Path(target)
    if state_path is None:
        state_path = target.parent / ".meta-flow" / STATE_FILE
    return sync_tree(
        kind,
        source_files(kind),
        target,
        state_path=Path(state_path),
        force=force,
        dry_run=dry_run,
    )


def sync_contract_trees(
    contract: Path,
    *,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """同步全局模板到 contract 工作区（standards/artifacts/skills 增量）。"""
    from . import templates

    contract = Path(contract)
    if state_path is None:
        state_path = contract / ".meta-flow" / STATE_FILE
    state_path = Path(state_path)
    plans = [
        sync_tree(
            "standards",
            templates.STANDARDS,
            contract / "standards",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
        sync_tree(
            "artifacts",
            templates.ARTIFACT_TEMPLATES,
            contract / "templates",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
        sync_tree(
            "skills",
            getattr(templates, "SKILL_TEMPLATES", {}) or {},
            contract / "skills",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
    ]
    return {
        "trees": [item["kind"] for item in plans],
        "summary": summarize(plans),
        "plans": plans,
        "dry_run": bool(dry_run),
        "force": force,
    }


def summarize(plans: list[dict[str, Any]]) -> dict[str, Any]:
    """合并多棵树的结果，便于 CLI/交接展示。"""
    summary: dict[str, Any] = {
        "created": [],
        "updated": [],
        "unchanged": [],
        "custom_skipped": [],
        "readonly": [],
        "orphaned": [],
        "sidecars": [],
        "backups": [],
        "errors": [],
        "mutations": 0,
        "dry_run": any(bool(item.get("dry_run")) for item in plans),
    }
    for item in plans:
        for key in (
            "created",
            "updated",
            "unchanged",
            "custom_skipped",
            "readonly",
            "orphaned",
            "sidecars",
            "backups",
            "errors",
        ):
            summary[key].extend(item.get(key) or [])
        summary["mutations"] += int(item.get("mutations") or 0)
    return summary
