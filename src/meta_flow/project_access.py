"""Session-scoped cross-project read access."""

import hashlib
import json
import os
import shlex
import tempfile
import time
from pathlib import Path

from . import identity, roles

READERS = frozenset({"maintainer", "manager", "designer"})


def _record(root, sid):
    name = hashlib.sha256(sid.encode()).hexdigest()
    return root / ".meta-flow" / "grants" / f"read-{name}.json"


def _subject(anchor, sid, root, role, source):
    return bool(
        sid and role in READERS and source and source != identity.PENDING
        and anchor.get("source") == "session-start" and anchor.get("role") == role
        and anchor.get("session_id") == sid and anchor.get("project_id") == source
        and anchor.get("workspace_root") == str(root)
    )


def read_error(path, role, source, root, anchor, sid):
    path = path.resolve()
    target = (identity.identity_for_path(path) or {}).get("project_id")
    if not target or target == source or target == identity.PENDING:
        return None
    if not root or not anchor or not sid or not _subject(anchor, sid, root, role, source):
        return f"PROJECT-001 跨项目读取拒绝：{role} 缺少可授权的会话或角色"
    record = _record(root, sid)
    try:
        if record.resolve() == record:
            data = json.loads(record.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("role") == role
                    and data.get("session") == sid and data.get("source") == source
                    and data.get("target") == target and data.get("actions") == ["read", "list"]
                    and isinstance(data.get("path"), str) and Path(data["path"]).is_absolute()
                    and path.is_relative_to(data["path"])
                    and type(data.get("expires")) is int and time.time() < data["expires"]):
                return None
    except (OSError, ValueError):
        pass
    return (f"PROJECT-002 跨项目读取 {source} → {target} 需用户确认。"
            f"请用户在来源项目终端运行 mf access grant-read --session {shlex.quote(sid)} --path {shlex.quote(str(path))}")


def access_command(args) -> int:
    if not roles.is_tty() or roles.current_session_id():
        raise roles.RoleError("跨项目授权只能由用户在独立终端确认", 3)
    root = roles.workspace_root_for(Path.cwd())
    if root is None:
        raise roles.RoleError("缺少来源工作区", 3)
    sid = args.session
    record = _record(root, sid)
    if record.resolve() != record:
        raise roles.RoleError("拒绝重定向授权目录", 3)
    if args.action == "revoke-read":
        record.unlink(missing_ok=True)
        return 0
    anchor = roles.read_anchor(root, sid) or {}
    role = anchor.get("role")
    source = (identity.workspace_identity(root) or {}).get("project_id")
    path = args.path.expanduser().resolve()
    target = (identity.identity_for_path(path) or {}).get("project_id")
    if (not _subject(anchor, sid, root, role, source) or not path.exists()
            or target in {None, source, identity.PENDING} or not 1 <= args.minutes <= 480):
        raise roles.RoleError("无效的来源会话、目标项目、路径或期限", 3)
    prompt = (f"授权 {source}/{role}/{sid} 只读 {target} 的 {path!s} 及后代 "
              f"{args.minutes} 分钟，替换该会话旧授权。输入 YES 确认：")
    if input(prompt) != "YES":
        raise roles.RoleError("用户未确认", 3)
    data = dict(role=role, source=source, target=target, path=str(path), session=sid,
                actions=["read", "list"], expires=int(time.time()) + 60 * args.minutes)
    record.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=record.parent, delete=False) as stream:
        json.dump(data, stream)
    os.replace(stream.name, record)
    return 0
