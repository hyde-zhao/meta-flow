"""Read the active project's structured TaskFlow links without creating a store."""

import json
import re
import sqlite3
from contextlib import closing

from .workspace import WorkspaceError, find_workspace_root, resolve_contract


def valid_task_version(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:[-+][0-9A-Za-z.-]+)?", value
    ))


def requirement_task_ids(req):
    """Requirement-side trace references never grant execution or release rights."""
    keys = req.get("linked_tasks", [])
    if not isinstance(keys, list) or not all(
        isinstance(key, str) and key.startswith(str(req.get("roadmap")) + "-") for key in keys
    ):
        return None
    return keys


def task_links(contract, roadmap=None):
    from .runtime_r5 import R5RuntimeError, resolve_paths

    root = find_workspace_root(contract)
    if not root or resolve_contract(root).resolve() != contract.resolve():
        return {}
    try:
        paths = resolve_paths(root)
        if not paths.db_path.is_file():
            if paths.protected_dir.exists():
                raise WorkspaceError("已登记的 R5 任务库缺失，无法核对需求关联")
            return {}
        with closing(sqlite3.connect(paths.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT value FROM meta WHERE key='project_id'").fetchone() != (
                paths.project_id,
            ):
                raise ValueError("任务库项目标识不一致")
            rows = db.execute(
                "SELECT id,data FROM entities WHERE project=? AND kind='task_flow_task'",
                (paths.project_id,),
            )
            return index_tasks(
                paths.project_id, ((key, json.loads(data)) for key, data in rows), roadmap
            )
    except (sqlite3.Error, KeyError, ValueError, TypeError, OSError, R5RuntimeError) as exc:
        raise WorkspaceError(f"R5 需求关联读取失败: {exc}") from exc


def index_tasks(project, rows, roadmap=None):
    result = {}
    for key, raw in rows:
        ident = raw["task_id"]
        if raw["project"] != project or key != f"{project}:{ident}":
            raise ValueError("任务归属冲突")
        if roadmap and not ident.startswith(roadmap + "-"):
            continue
        refs = raw.get("requirements", [])
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            raise ValueError("需求关联无效")
        target = raw.get("target_version")
        if target is not None and not valid_task_version(target):
            raise ValueError("任务归属版本无效")
        if target and raw.get("release_version"):
            raise ValueError("任务归属与正式发布绑定不能并存")
        review = [s for s in raw.get("stages", ()) if s["kind"] == "review"]
        submitted = [s for s in raw.get("submissions", ()) if not s.get("withdrawn")]
        result[ident] = {
            "id": ident,
            "status": raw["result"],
            "source": "r5",
            "release_version": raw.get("release_version"),
            "target_version": target,
            "release_ready": bool(
                raw.get("open") is False and raw["result"] == "accepted" and raw.get("close")
                and not raw.get("in_flight") and not raw.get("pending_exception")
                and not raw.get("review_waiver") and submitted
                and (not raw.get("review_required") or (
                    review and review[-1].get("verdict") == "PASS"
                    and submitted[-1].get("review_claimed_session")
                    and submitted[-1]["review_claimed_session"] != submitted[-1].get("session_id")
                ))
            ),
            "inputs": {"requirements": refs},
            "waived": bool(raw.get("review_waiver")),
        }
    return result
