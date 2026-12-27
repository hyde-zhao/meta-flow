"""角色短名、会话锚点与用户终端角色切换（T033 A1 / WP-F1）。

worker/designer/manager 的 effective role 不能只依赖 shell cwd（cwd 漂移）
或任意 ``MF_ROLE`` 环境变量（可伪造）。本模块提供：

- 角色短名/别名规范化（manager/designer/worker/maintainer、
  mgr/dsg/wkr/mnt、meta-* 命名空间）；
- **按会话隔离**的锚点 ``<workspace>/.meta-flow/session-roles/<session_id>.yaml``：
  由宿主 SessionStart hook 写入；用户终端 ``mf role --as`` 写
  ``session-roles/user-tty.yaml``（显式人工切换，按 updated_at 决定优先级）；
- 运行时来源绑定：SessionStart 锚点必须携带 ``session_id``（宿主事件字段），
  无 session_id 的写入被拒绝；读取时只读当前
  会话锚点，避免多会话互相覆盖；
- TTY 校验：只有用户终端可以切换角色，AI Bash 工具（非 TTY）拒绝。

锚点只由受控入口写入；guard 不允许工具层直接写 ``.meta-flow/session-roles/**``
（本地 MFP 白名单除外），因此 worker 不能自行伪造锚点提权。
"""

from __future__ import annotations

import hashlib
import os
import sys
import warnings
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from . import identity

ROLE_NAMES = ("manager", "designer", "worker", "maintainer")
ROLE_ALIASES = {
    "manager": "manager",
    "mgr": "manager",
    "meta-manager": "manager",
    "designer": "designer",
    "dsg": "designer",
    "meta-designer": "designer",
    "worker": "worker",
    "wkr": "worker",
    "meta-worker": "worker",
    "maintainer": "maintainer",
    "mnt": "maintainer",
    "meta-maintainer": "maintainer",
}
ANCHOR_DIR = Path(".meta-flow") / "session-roles"
USER_ANCHOR_NAME = "user-tty.yaml"
LEGACY_ANCHOR_REL = Path(".meta-flow") / "session-role.yaml"
ANCHOR_SOURCES = ("session-start", "user-tty")
ANCHOR_SCHEMA = 3
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CODEX_ENV = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
SESSION_ENVS = (SESSION_ENV, *CODEX_ENV)
# Codex hook subprocesses need not inherit the interactive shell's thread env.
# Set only while the host entry point is handling a SessionStart event.
_start_event: ContextVar[tuple[Path, str, str | None] | None] = ContextVar(
    "mf_session_start_event", default=None
)
codex_hook_session: ContextVar[str | None] = ContextVar("codex_hook_session", default=None)


class RoleError(Exception):
    """角色名/锚点/切换失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def normalize_role(value: str | None) -> str | None:
    """把角色短名/别名规范为 manager/designer/worker/maintainer。"""
    if value is None:
        return None
    return ROLE_ALIASES.get(str(value).strip().lower())


def role_choices() -> list[str]:
    return list(ROLE_NAMES)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def workspace_root_for(start: Path) -> Path | None:
    """向上查找 workspace 根或 contract 根（供锚点定位）。"""
    from .workspace import find_contract_root, find_workspace_root

    path = Path(start).expanduser().resolve()
    if path.is_file():
        path = path.parent
    return find_workspace_root(path) or find_contract_root(path)


def current_session_id(explicit: str | None = None) -> str | None:
    """显式标识优先，兼容已有 Claude 宿主及 Codex 线程。"""
    for value in (explicit, codex_hook_session.get(), *(os.environ.get(key) for key in SESSION_ENVS)):
        if value and str(value).strip():
            return str(value).strip()
    return None


def current_host() -> str:
    if codex_hook_session.get() or (not os.environ.get(SESSION_ENV, "").strip() and current_session_id()):
        return "codex"
    return "claude-code"


def current_role(start: Path | None = None) -> str:
    """当前调用者角色：锚点 > 显式 MF_ROLE（受控）> 目录推导。

    用于 grant/revoke 等 maintainer 专属入口的调用者角色门；只读会话锚点、
    环境与目录安装记录，不信任调用方自报的 ``--as`` 目标角色。
    与 guard._resolve_role 同口径：manager/designer 不能由环境变量提权，
    worker/maintainer 的显式 MF_ROLE 视为用户授予。
    """
    from .workspace import detect_role

    path = Path(start or Path.cwd()).expanduser().resolve()
    anchor = read_anchor(path)
    if anchor is not None:
        return str(anchor.get("role") or "unbound")
    detected, _root = detect_role(path)
    env_role = normalize_role(os.environ.get("MF_ROLE"))
    if env_role is not None and env_role == detected:
        return env_role
    if env_role in {"worker", "maintainer"}:
        return env_role
    if detected:
        return detected
    return "unbound"


def _session_file(root: Path, session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return root / ANCHOR_DIR / f"{digest}.yaml"


def anchor_path(start: Path, session_id: str | None = None) -> Path | None:
    """测试/诊断：返回当前会话锚点路径（user-tty 切换另见 user_anchor_path）。"""
    root = workspace_root_for(start)
    sid = current_session_id(session_id)
    if root is None or sid is None:
        return None
    return _session_file(root, sid)


def user_anchor_path(start: Path) -> Path | None:
    root = workspace_root_for(start)
    return root / ANCHOR_DIR / USER_ANCHOR_NAME if root is not None else None


def _load_anchor_file(
    path: Path, workspace: Path, *, include_record: bool = False,
) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        content = path.read_bytes()
        data = yaml.safe_load(content.decode("utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    role = normalize_role(data.get("role"))
    if role not in ROLE_NAMES:
        return None
    raw_root = data.get("root")
    if not raw_root:
        return None
    role_root = Path(str(raw_root)).expanduser().resolve()
    source = str(data.get("source") or "")
    if source not in ANCHOR_SOURCES:
        return None
    return {
        **({"agent_type": "reviewer", "host": data.get("host", "claude-code")}
           if data.get("agent_type") == "reviewer" else {}),
        **({"_record": (path, data, hashlib.sha256(content).hexdigest())} if include_record else {}),
        "role": role,
        "root": role_root,
        "cwd": str(data.get("cwd") or ""),
        "workspace_root": str(data.get("workspace_root") or workspace),
        "contract_dir": str(data.get("contract_dir") or "") or None,
        "source": source,
        "session_id": str(data.get("session_id") or "") or None,
        "updated_at": str(data.get("updated_at") or ""),
        # SPEC-R3-ROLE §4.3：锚点携带项目身份（旧 schema 2 缺失时由调用方推导）
        "project_id": str(data.get("project_id") or "") or None,
        "project_kind": str(data.get("project_kind") or "") or None,
        "install_scope": str(data.get("install_scope") or "") or None,
        "delivery": str(data.get("delivery") or "") or None,
    }


def _anchor_contract(workspace: Path, role_root: Path, contract_dir: str | None) -> Path:
    """按锚点角色根复用工作区绑定检查，避免随当前 cwd 漂移。"""
    from .workspace import INSTALL_REL, WorkspaceError, find_contract_root, resolve_contract

    if not role_root.is_dir() or workspace_root_for(role_root) != workspace:
        raise RoleError(f"角色根 {role_root} 与工作区 {workspace} 不一致", 3)
    # 旧锚点的角色目录可能没有独立安装。存在安装或契约标记时必须核验该目录。
    target = (
        role_root
        if (role_root / INSTALL_REL).is_file() or find_contract_root(role_root) == role_root
        else workspace
    )
    try:
        contract = resolve_contract(target)
    except WorkspaceError as exc:
        raise RoleError(f"角色根 {role_root} 绑定无效，{exc}", 3) from exc
    if contract_dir and (workspace / Path(contract_dir).expanduser()).resolve() != contract:
        raise RoleError(f"contract_dir={contract_dir} 与工作区 {workspace} 当前绑定不一致", 3)
    return contract


def read_anchor(
    start: Path, session_id: str | None = None, *, include_record: bool = False,
) -> dict[str, Any] | None:
    """读取当前会话锚点；无 session_id 时只认用户 TTY 显式切换，fail-closed。

    多会话：不同 session_id 的 SessionStart 文件互不覆盖；同一 session 的
    SessionStart/clear 重写自己的文件。user-tty 切换按 updated_at 优先，
    直到本会话下一次 SessionStart 覆盖。
    """
    root = workspace_root_for(start)
    if root is None:
        return None
    sid = current_session_id(session_id)
    candidates: list[dict[str, Any]] = []
    if sid is not None:
        item = _load_anchor_file(_session_file(root, sid), root, include_record=include_record)
        if item is not None:
            candidates.append(item)
    user_item = _load_anchor_file(root / ANCHOR_DIR / USER_ANCHOR_NAME, root)
    if user_item is not None:
        candidates.append(user_item)
    if not candidates:
        return None

    # 先按时间选取，避免遗留 user-tty 干扰正确的新会话。过期的人工覆盖
    # 不得作为角色来源；专属锚点冲突则不能回退到 cwd 或其他角色。
    for item in sorted(candidates, key=lambda entry: entry["updated_at"], reverse=True):
        bound_root = (root / Path(item["workspace_root"]).expanduser()).resolve()
        try:
            if bound_root != root:
                raise RoleError(f"workspace_root={bound_root} 与工作区 {root} 不一致", 3)
            _anchor_contract(root, item["root"], item["contract_dir"])
            mismatch = identity.project_mismatch(item, identity.workspace_identity(root))
            if mismatch:
                raise RoleError(mismatch, 3)
        except RoleError as exc:
            if item is not user_item:
                raise RoleError(f"会话锚点 {exc}，请从正确目录启动新会话", 3) from exc
            warnings.warn(f"已拒绝旧 user-tty 锚点，{exc}，请核对绑定", stacklevel=2)
            continue
        return item
    return None


def _validate_root(role: str, start: Path, cwd: Path, root: Path | None) -> Path:
    from .workspace import detect_role

    if root is not None:
        target = Path(root).expanduser().resolve()
    else:
        detected, detected_root = detect_role(cwd)
        if detected != role or detected_root is None:
            raise RoleError(
                f"目录角色 {detected} 与目标角色 {role} 不一致；"
                "请在对应工作区目录或使用用户终端切换"
            )
        target = detected_root
    if not target.exists():
        raise RoleError(f"角色根不存在: {target}")
    return target


def write_anchor(
    role: str,
    *,
    start: Path,
    source: str,
    agent_type: str | None = None,
    cwd: Path | None = None,
    session_id: str | None = None,
    contract_dir: str | None = None,
    root: Path | None = None,
    stream: Any | None = None,
    out: Any | None = None,
) -> dict[str, Any]:
    """写入锚点：session-start 必须绑定 session_id；user-tty 必须用户 TTY。

    R1：user-tty 锚点会按 updated_at 影响其他会话，不能由 AI/解释器直接写入；
    ``write_anchor(source="user-tty")`` 在非 TTY（默认 stdin/stdout）一律拒绝。
    """
    role = normalize_role(role) or ""
    if role not in ROLE_NAMES:
        raise RoleError(f"角色只能是 {'|'.join(ROLE_NAMES)}: {role!r}")
    if source not in ANCHOR_SOURCES:
        raise RoleError(f"锚点来源只能是 {ANCHOR_SOURCES}: {source!r}")
    if source == "user-tty" and not is_tty(stream, out):
        raise RoleError(
            "user-tty 锚点只能由用户终端写入；非 TTY（AI/解释器）拒绝。"
            "请在用户终端运行 mf role --as <role> --reason <原因>",
            3,
        )
    workspace = workspace_root_for(start)
    if workspace is None:
        raise RoleError("未找到工作区/契约根，无法写角色锚点")
    # SessionStart 必须显式来自宿主 payload；不能用进程环境自动补全，
    # 避免任意解释器在 AI 会话内静默写有效锚点。
    sid = str(session_id or "").strip() or None
    if source == "session-start" and sid is None:
        raise RoleError(
            "SessionStart 锚点缺少 session_id（宿主 payload）；"
            "拒绝写入共享锚点（fail-closed）"
        )
    if source == "session-start":
        from .workspace import detect_role

        directory = Path(cwd or start).resolve()
        if (_start_event.get() != (directory, sid, agent_type)
                or detect_role(directory) != (role, root)):
            raise RoleError("会话锚点仅允许由本次宿主 SessionStart 事件写入", 3)
    role_root = _validate_root(role, start, Path(cwd or start), root)
    contract_dir = str(_anchor_contract(workspace, role_root, contract_dir))
    path = (
        workspace / ANCHOR_DIR / USER_ANCHOR_NAME
        if source == "user-tty"
        else _session_file(workspace, str(sid))
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    role_identity = identity.install_identity(role_root) or {}
    if not role_identity.get("project_id") or role_identity.get(
        "project_id"
    ) == identity.PENDING:
        role_identity = identity.workspace_identity(role_root) or role_identity
    data = {
        "schema": ANCHOR_SCHEMA,
        "role": role,
        "root": str(role_root),
        "cwd": str(Path(cwd or start).expanduser().resolve()),
        "workspace_root": str(workspace),
        "contract_dir": contract_dir,
        # SPEC-R3-ROLE §4.3：锚点携带 project_id/project_kind/install_scope/delivery
        "project_id": role_identity.get("project_id"),
        "project_kind": role_identity.get("project_kind"),
        "install_scope": role_identity.get("install_scope")
        or identity.ROLE_SCOPES.get(role),
        "delivery": role_identity.get("delivery"),
        "source": source,
        "session_id": sid if source == "session-start" else (sid or None),
        "updated_at": _now(),
    }
    if agent_type == "reviewer" and source == "session-start" and role == "worker":
        profile = role_root / ".claude/agents/reviewer.md"
        if profile.is_file() and profile.resolve() == profile:
            data["agent_type"] = "reviewer"
            data["host"] = "claude-code"
    elif source == "session-start" and role == "worker":
        from .agent_dispatch import consume_review_ticket

        if consume_review_ticket(workspace, role_root, sid):
            data.update(agent_type="reviewer", host="codex")
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return data


def session_start(
    cwd: Path, *, session_id: str | None = None, source: str = "startup",
    agent_type: str | None = None,
) -> dict[str, Any] | None:
    """SessionStart hook：按宿主会话目录重写本会话锚点，/clear 不残留旧角色。"""
    from .workspace import detect_role

    if _start_event.get() != (Path(cwd).resolve(), session_id, agent_type):
        return None
    detected, detected_root = detect_role(Path(cwd))
    if detected == "unbound" or detected_root is None:
        return None
    sid = str(session_id or "").strip() or None
    if sid is None:
        # 宿主未提供会话标识：不写共享锚点，回退目录推导（fail-closed）
        return None
    return write_anchor(
        detected,
        start=Path(cwd),
        source="session-start",
        cwd=Path(cwd),
        session_id=sid,
        root=detected_root,
        agent_type=agent_type,
    )


def is_tty(stream: Any | None = None, out: Any | None = None) -> bool:
    stream = stream if stream is not None else sys.stdin
    out = out if out is not None else sys.stdout
    try:
        return bool(stream.isatty() and out.isatty())
    except (AttributeError, ValueError):
        return False


EXTERNAL_AUTH_REL = Path(".meta-flow") / "external-authorizations.yaml"


def external_auth_path(start: Path) -> Path | None:
    root = workspace_root_for(start)
    return root / EXTERNAL_AUTH_REL if root is not None else None


def external_dialog_hint(action: str) -> str:
    """Instructions for the host agent. The CLI cannot display a host dialog."""
    return (
        "助手须用 AskUserQuestion（Codex 用等价的会话提问工具）说明项目、目标、"
        f"动作 {action} 和影响，提供「同意执行」和「拒绝」选项。用户明确同意后，由助手执行 "
        f'mf maintainer authorize-external --source dialog --action "{action}" '
        '--reason "<实际原因>" --user-response "<用户同意原文>"，核对回执后重试原操作。'
        "拒绝、未答或范围不明时停止，不得代答。"
    )


def dialog_approved(response: str | None) -> bool:
    return str(response or "").strip().casefold().rstrip("。！.! ") in {
        "同意执行", "同意", "确认执行", "允许执行", "批准执行", "yes", "approve", "approved",
    }


def authorize_external(
    action: str,
    reason: str,
    *,
    cwd: Path | None = None,
    stream: Any | None = None,
    out: Any | None = None,
    ttl_minutes: int = 10,
    tty: bool | None = None,
    source: str = "tty",
    user_response: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """授权 manager/maintainer 外部/不可逆动作（ROLE-R18 / SPEC §4.5）。

    主路径：会话内 AskUserQuestion 显式确认后，由 CLI 记录
    ``source=dialog``、``user_response``、``session_id`` 并写 ledger；
    tty 参数仅供旧版 Python 接口兼容，CLI 使用 dialog。
    无确认/非授权角色 fail-closed；授权文件只能经本入口写入。
    """
    if not str(action or "").strip():
        raise RoleError("必须提供 --action（如 git push / network / install）")
    if not str(reason or "").strip():
        raise RoleError("外部动作授权必须提供 --reason，并写入 ledger")
    if ttl_minutes <= 0 or ttl_minutes > 120:
        raise RoleError(
            f"--ttl-minutes 必须在 1..120 之间（收到 {ttl_minutes}；默认 10）"
        )
    origin = str(source or "tty").strip()
    if origin not in {"dialog", "tty"}:
        raise RoleError("--source 只能是 dialog|tty（SPEC-R3-ROLE §4.5）", 3)
    response = str(user_response or "").strip()
    if origin == "dialog":
        # 会话内确认主路径：必须记录用户对 AskUserQuestion 的响应文本。
        if not response or response == "<用户同意原文>":
            raise RoleError(
                "缺少 --user-response。" + external_dialog_hint(action),
                3,
            )
        # Do not infer approval from arbitrary text, including conditional answers.
        if not dialog_approved(response):
            raise RoleError("未收到明确的同意选项，停止操作，不写入授权", 3)
        if not current_session_id(session_id):
            raise RoleError("会话授权缺少宿主会话 ID，请核对当前会话绑定", 3)
    else:
        if tty is None:
            tty = is_tty(stream, out)
        if not tty:
            raise RoleError(
                "非 TTY 无法使用 tty 授权。" + external_dialog_hint(action),
                3,
            )
        response = response or "用户终端直接执行"
    path = Path(cwd or Path.cwd())
    root = workspace_root_for(path)
    if root is None:
        raise RoleError("未找到工作区/契约根；无法写外部动作授权")
    target = root / EXTERNAL_AUTH_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        data = {}
    items = data.get("authorizations") if isinstance(data, dict) else None
    items = items if isinstance(items, list) else []
    now = datetime.now(UTC)
    items = [
        item
        for item in items
        if isinstance(item, dict)
        and _parse_iso(item.get("expires_at")) is not None
        and _parse_iso(item.get("expires_at")) > now
    ]
    project_identity = identity.workspace_identity(root) or {}
    sid = current_session_id(session_id)
    entry = {
        "action": str(action).strip(),
        "reason": str(reason).strip(),
        "approved_by": "user",
        "approved_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(),
        "workspace_root": str(root),
        # SPEC-R3-ROLE §4.5：来源/用户响应/会话/项目身份（审计可区分 dialog|tty）
        "source": origin,
        "user_response": response,
        "project_id": project_identity.get("project_id"),
        "session_id": sid,
    }
    items.append(entry)
    target.write_text(
        yaml.safe_dump(
            {"schema": 1, "authorizations": items}, sort_keys=False, allow_unicode=True
        ),
        encoding="utf-8",
    )
    from . import state
    from .workspace import resolve_contract

    try:
        contract = resolve_contract(root)
    except Exception:
        contract = None
    if contract is not None:
        state.ledger_append(
            contract,
            {
                "event": "maintainer.external_authorize",
                "action": entry["action"],
                "reason": entry["reason"],
                "expires_at": entry["expires_at"],
                "source": origin,
                "user_response": response,
                "session_id": sid,
                "project_id": entry["project_id"],
                "by": "user",
                "role": current_role(),
            },
        )
    return entry


def _parse_iso(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def switch_role(
    target: str,
    reason: str,
    *,
    cwd: Path | None = None,
    stream: Any | None = None,
    out: Any | None = None,
) -> dict[str, Any]:
    """用户在终端切换角色：非 TTY 拒绝；写 user-tty 锚点 + ledger role.switch。"""
    role = normalize_role(target)
    if role not in ROLE_NAMES:
        raise RoleError(f"角色只能是 {'|'.join(ROLE_NAMES)}: {target!r}")
    if not str(reason or "").strip():
        raise RoleError("切换角色必须提供 --reason，并写入 ledger")
    if not is_tty(stream, out):
        raise RoleError(
            "非 TTY 环境不能切换角色；请在用户终端运行 "
            f"mf role --as {role} --reason \"<原因>\"（AI 会话不得自升级）",
            3,
        )
    path = Path(cwd or Path.cwd())
    previous = read_anchor(path)
    from_anchor = previous["role"] if previous else None
    workspace = workspace_root_for(path)
    if workspace is None:
        raise RoleError("未找到工作区/契约根；请在工作区内切换角色")
    from .workspace import detect_role, resolve_contract

    detected, detected_root = detect_role(path)
    if role == "designer":
        try:
            target_root = resolve_contract(workspace)
        except Exception as exc:  # noqa: BLE001 - 统一转为角色切换错误
            raise RoleError(f"designer 工作区需要 contract：{exc}") from exc
    elif role == "worker":
        if detected != "worker" or detected_root is None:
            raise RoleError("worker 角色必须从已注册的子项目目录切换")
        target_root = detected_root
    elif role == "maintainer":
        target_root = detected_root if detected == "maintainer" else workspace
    else:
        target_root = detected_root if detected == "manager" else workspace
    data = write_anchor(
        role,
        start=path,
        source="user-tty",
        cwd=path,
        root=target_root,
        stream=stream,
        out=out,
    )
    from . import state
    from .workspace import resolve_contract

    try:
        contract = resolve_contract(workspace)
    except Exception:
        contract = None
    if contract is not None:
        state.ledger_append(
            contract,
            {
                "event": "role.switch",
                "from": from_anchor,
                "to": role,
                "cwd": str(path.expanduser().resolve()),
                "reason": str(reason).strip(),
                "source": "user-tty",
            },
        )
    data["from"] = from_anchor
    return data


def reset_anchor(
    start: Path,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """清理 user-tty/当前会话/遗留锚点，不写新锚点（MFP-0039）。

    仅供 maintainer 运维复位使用；worker/manager 由 CLI 角色门拒绝。
    """
    root = workspace_root_for(start)
    if root is None:
        raise RoleError("未找到工作区/契约根；无法清理角色锚点")
    sid = current_session_id(session_id)
    candidates = [
        root / ANCHOR_DIR / USER_ANCHOR_NAME,
        root / LEGACY_ANCHOR_REL,
    ]
    if sid is not None:
        candidates.append(_session_file(root, sid))
    removed: list[str] = []
    for path in candidates:
        if path.is_file():
            path.unlink()
            removed.append(str(path))
    from . import state
    from .workspace import resolve_contract

    try:
        contract = resolve_contract(root)
    except Exception:
        contract = None
    if contract is not None:
        state.ledger_append(
            contract,
            {
                "event": "role.reset",
                "root": str(root),
                "session_id": sid,
                "removed": removed,
                "by": "maintainer",
            },
        )
    return {"root": str(root), "session_id": sid, "removed": removed}


def identity_status(view: dict[str, Any] | None) -> str:
    """项目身份完整度：complete|pending|invalid|unknown（ROLE-R03/R07）。

    R3-P4-T054：``mf role --json`` 显式暴露身份状态；pending 表示 bootstrap
    maintainer 尚未回填，安装/doctor 需 warning 且不得渲染生产职责。
    """
    if not view or not view.get("project_id"):
        return "unknown"
    project_id = str(view.get("project_id"))
    project_kind = str(view.get("project_kind") or "")
    if project_id == identity.PENDING or project_kind == identity.PENDING:
        return "pending"
    if project_kind not in identity.PROJECT_KINDS:
        return "invalid"
    return "complete"


def _anchor_identity(anchor: dict[str, Any]) -> dict[str, Any] | None:
    """锚点身份：优先书写字段；旧锚点缺字段时按 project_id/角色推导。

    ROLE-R01/R03（N7）：schema 2 锚点缺 project_kind 时按 project_id 推导
    （meta-flow→meta-flow，否则 production）并标记 warning；缺 install_scope
    时按角色默认作用域回填，保证 `mf role --json` 身份完整。
    """
    role = str(anchor.get("role") or "")
    project_id = str(anchor.get("project_id") or "").strip() or None
    if project_id:
        kind, kind_missing = identity.normalize_project_kind(
            anchor.get("project_kind"), project_id
        )
        scope = str(anchor.get("install_scope") or "").strip() or identity.ROLE_SCOPES.get(
            role
        )
        return {
            "project_id": project_id,
            "project_kind": kind,
            "install_scope": scope,
            "delivery": str(anchor.get("delivery") or "").strip() or None,
            "source": "anchor",
            "project_kind_missing": kind_missing
            and project_id not in {identity.PENDING},
        }
    root = anchor.get("root")
    if not isinstance(root, Path):
        return None
    return identity.install_identity(root) or identity.workspace_identity(root)


def _external_authorization_active(root: Path | None) -> bool:
    if root is None:
        return False
    path = root / EXTERNAL_AUTH_REL
    if not path.is_file():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return False
    items = data.get("authorizations") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return False
    now = datetime.now(UTC)
    for item in items:
        if not isinstance(item, dict) or str(item.get("approved_by")) != "user":
            continue
        expires = _parse_iso(item.get("expires_at"))
        if expires is not None and expires > now:
            return True
    return False


def describe(start: Path) -> dict[str, Any]:
    """返回锚点/目录/项目身份推导结论，供 mf role 展示与复位建议。

    ROLE-R03/R04：显示 project_id/project_kind/install_scope（worker 含
    delivery）；锚点身份与当前目录身份不一致时 fail-closed（rc=3），不得按
    cwd 静默切换项目。
    """
    from .workspace import detect_role

    path = Path(start).expanduser().resolve()
    detected, detected_root = detect_role(path)
    anchor = read_anchor(path)
    anchor_view = (
        {
            key: (str(value) if isinstance(value, Path) else value)
            for key, value in anchor.items()
        }
        if anchor is not None
        else None
    )
    cwd_identity = identity.workspace_identity(path)
    anchor_identity = _anchor_identity(anchor) if anchor is not None else None
    mismatch = identity.project_mismatch(anchor_identity, cwd_identity)
    if mismatch is not None:
        raise RoleError(
            mismatch
            + "；请修复锚点/安装记录（用户终端 mf role --reset 或 mf upgrade 回填）",
            3,
        )
    project_identity = anchor_identity
    if not project_identity or not project_identity.get("project_id"):
        located_install = identity.identity_for_path(path)
        project_identity = located_install or cwd_identity
    delivery_value = (anchor_identity or {}).get("delivery") or (
        project_identity or {}
    ).get("delivery")
    if not delivery_value:
        delivery_value = (identity.identity_for_path(path) or {}).get("delivery")
    root = workspace_root_for(path)
    grants = identity.active_grants(root) if root is not None else []
    return {
        "detected": detected,
        "detected_root": str(detected_root) if detected_root else None,
        "anchor": anchor_view,
        "effective": anchor["role"] if anchor else detected,
        "source": "anchor" if anchor else "directory",
        "session_id": current_session_id(),
        "project_id": (project_identity or {}).get("project_id"),
        "project_kind": (project_identity or {}).get("project_kind"),
        "install_scope": (project_identity or {}).get("install_scope"),
        "identity_status": identity_status(project_identity),
        "delivery": delivery_value,
        "identity_source": (project_identity or {}).get("source"),
        "warnings": identity.identity_warnings(project_identity),
        "grants": [
            {
                "id": item.get("id"),
                "scope": item.get("scope"),
                "tools": item.get("tools"),
                "expires_at": item.get("expires_at"),
            }
            for item in grants
        ],
        "external_authorization": {"active": _external_authorization_active(root)},
    }


def grant_designer_tool(
    target_role: str,
    *,
    scope: str,
    tools: list[str],
    ttl_minutes: int,
    reason: str,
    approved_by: str,
    cwd: Path | None = None,
    stream: Any | None = None,
    out: Any | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """maintainer 为用户执行 designer 临时提权（ROLE-R19，用户终端确认）。

    designer 不得自授权；调用者必须是 maintainer（不看 --as 目标角色），
    且必须用户终端确认；非 TTY（AI/解释器）一律拒绝；写 ledger role.grant。
    """
    caller = current_role()
    if caller != "maintainer":
        raise RoleError(
            "designer grant 只能由 maintainer 执行；"
            f"当前调用者角色 {caller}，designer/worker 不得自授权",
            3,
        )
    role = normalize_role(target_role)
    if role != "designer":
        raise RoleError("grant 只支持 --as designer（ROLE-R19）", 3)
    if not str(reason or "").strip():
        raise RoleError("grant 必须提供 --reason，并写入 ledger")
    approver = str(approved_by or "").strip()
    if approver.lower() in {"", "ai", "claude", "codex", "assistant", "system", "maintainer"}:
        raise RoleError("designer grant 必须由用户确认（--approved-by user）", 3)
    if not is_tty(stream, out):
        raise RoleError(
            "designer grant 只能由用户终端执行（非 TTY 拒绝）；"
            "AI 会话不得自授权或扩大权限",
            3,
        )
    path = Path(cwd or Path.cwd())
    root = workspace_root_for(path)
    if root is None:
        raise RoleError("未找到工作区/契约根；无法写 designer grant")
    try:
        grant = identity.add_grant(
            root,
            role="designer",
            scope=scope,
            tools=list(tools or []),
            ttl_minutes=int(ttl_minutes),
            reason=reason,
            approved_by=approver,
            session_id=current_session_id(session_id),
        )
    except ValueError as exc:
        raise RoleError(str(exc), 3) from exc
    from . import state
    from .workspace import resolve_contract

    try:
        contract = resolve_contract(root)
    except Exception:
        contract = None
    if contract is not None:
        state.ledger_append(
            contract,
            {
                "event": "role.grant",
                "grant": grant["id"],
                "role": "designer",
                "scope": grant["scope"],
                "tools": grant["tools"],
                "expires_at": grant["expires_at"],
                "approved_by": approver,
                "by": "maintainer",
            },
        )
    return grant


def list_designer_grants(cwd: Path | None = None) -> list[dict[str, Any]]:
    root = workspace_root_for(Path(cwd or Path.cwd()))
    if root is None:
        return []
    return identity.load_grants(root)


def revoke_designer_grant(
    grant_id: str,
    *,
    cwd: Path | None = None,
    stream: Any | None = None,
    out: Any | None = None,
) -> dict[str, Any]:
    """用户终端撤销 designer grant；仅 maintainer 可执行；写 ledger role.revoke。"""
    caller = current_role()
    if caller != "maintainer":
        raise RoleError(
            "grant revoke 只能由 maintainer 执行；"
            f"当前调用者角色 {caller}，designer/worker 不得改 grant",
            3,
        )
    if not is_tty(stream, out):
        raise RoleError("grant revoke 只能由用户终端执行（非 TTY 拒绝）", 3)
    root = workspace_root_for(Path(cwd or Path.cwd()))
    if root is None:
        raise RoleError("未找到工作区/契约根；无法撤销 grant")
    try:
        item = identity.revoke_grant(root, grant_id)
    except ValueError as exc:
        raise RoleError(str(exc), 3) from exc
    from . import state
    from .workspace import resolve_contract

    try:
        contract = resolve_contract(root)
    except Exception:
        contract = None
    if contract is not None:
        state.ledger_append(
            contract,
            {
                "event": "role.revoke",
                "grant": item.get("id"),
                "role": "designer",
                "revoked_at": item.get("revoked_at"),
                "by": "user",
            },
        )
    return item
