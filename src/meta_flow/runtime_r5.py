"""R5 CLI runtime: private project state, trusted session binding and real services.

This module is the single wiring point for the new ``mf r5`` command group.
It never writes or modifies session anchors: trusted identity is resolved
read-only from an existing host ``SessionStart`` anchor.  All business state
lives under the user's private project root ``<store_root>/projects/<id>/``::

    <store_root>/projects/<id>/state/task_flow.sqlite   # StateStore + TaskFlow
    <store_root>/projects/<id>/protected/              # Authority registry
    <store_root>/projects/<id>/artifacts/              # ArtifactStore default

``store_root`` defaults to ``~/.meta-flow`` (the existing ArtifactStore public
convention) and can be overridden explicitly for isolated verification.
"""

from __future__ import annotations

import dataclasses
import enum
import json
import platform
import re
import socket
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import identity, roles
from .artifact_store import ArtifactStore, default_store_root, project_home
from .authority import Clock, SystemClock, TrustedBinding
from .authority.first_home import check_local_home, home_index
from .authority.local_control import MissingAssignment, session_actor, session_request
from .authority.models import canonical_json
from .authority.registry import ProtectedRegistry, registry_db_path
from .state_store import StateStore
from .task_flow import (
    ProductionTaskFlow,
    open_production_task_flow,
)

R5_STATE_DIR = "state"
R5_TASK_FLOW_DB = "task_flow.sqlite"
R5_PROTECTED_DIR = "protected"
R5_ARTIFACTS_DIR = "artifacts"
DEFAULT_TTL_SECONDS = 300.0
EXECUTION_ROLES: tuple[str, ...] = ("worker", "designer", "maintainer")


class R5RuntimeError(Exception):
    """Actionable R5 CLI refusal with a stable machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        target: str = "",
        rule: str = "",
        alternative: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.target = target
        self.rule = rule
        self.alternative = alternative
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.target,
            "target": self.target,
            "rule": self.rule,
            "alternative": self.alternative,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class R5Paths:
    """Resolved project identity and private local state layout."""

    project_id: str
    project_kind: str
    project_dir: Path
    store_root: Path
    project_home: Path
    state_dir: Path
    protected_dir: Path
    artifacts_dir: Path
    db_path: Path
    identity_source: str = ""


@dataclass
class R5Runtime:
    """Opened R5 services for one command invocation."""

    paths: R5Paths
    binding: TrustedBinding
    clock: Clock
    state_store: StateStore
    production: ProductionTaskFlow
    artifact_store: ArtifactStore

    @property
    def project_id(self) -> str:
        return self.paths.project_id

    @property
    def authority(self):
        return self.production.authority

    @property
    def lease_port(self):
        return self.production.lease_port

    @property
    def flow(self):
        return self.production.flow

    def now(self) -> datetime:
        value = self.clock.now()
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def close(self) -> None:
        self.state_store.close()

    def __enter__(self) -> R5Runtime:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def local_machine_id() -> str:
    """Stable local machine label for the protected Authority registry."""
    name = ""
    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    if not name.strip():
        name = platform.node()
    return name.strip() or "local-machine"


def current_state_dir(home: Path, project_id: str) -> Path:
    """Only a verified per-account pin can select a new private generation."""
    default = home / R5_STATE_DIR
    pin = home_index(project_id)
    if not pin.exists() and not pin.is_symlink():
        return default
    try:
        if pin.resolve() != pin or not pin.is_file():
            raise ValueError("unsafe home index")
        saved = json.loads(pin.read_bytes())
        physical = saved["home"]
        db = Path(physical["db"])
        if db.parent.name == R5_STATE_DIR:
            return default
        protected = home / R5_PROTECTED_DIR
        if (not re.fullmatch(r"state-[0-9a-f]{64}", db.parent.name)
                or db.parent.parent != home or db.name != R5_TASK_FLOW_DB
                or db.resolve() != db or not db.is_file() or db.stat().st_nlink != 1):
            raise ValueError("invalid recovery target")
        registry = ProtectedRegistry(project_id, protected, local_machine_id(), existing_only=True)
        if (physical["project"] != project_id
                or physical["registry"] != str(registry.db_path)
                or not registry.verify_signature(canonical_json(physical).encode(), saved["signature"])):
            raise ValueError("invalid recovery signature")
        for file, key in ((db, "dbIdentity"), (registry.db_path, "registryIdentity")):
            stat = file.stat()
            if [stat.st_dev, stat.st_ino] != physical[key]:
                raise ValueError("replaced recovery file")
        return db.parent
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise R5RuntimeError("UNCERTAIN", "无法核验本机写点索引或恢复目标",
                             rule="recovery_home", alternative="保留原件并检查恢复回执") from exc


def resolve_paths(
    project_dir: str | Path,
    *,
    store_root: str | Path | None = None,
) -> R5Paths:
    """Resolve project identity and the private state layout (read-only)."""
    raw = Path(project_dir).expanduser()
    if not raw.exists():
        raise R5RuntimeError(
            "INPUT_GAP",
            f"项目目录不存在: {raw}",
            target=str(raw),
            rule="project_dir_exists",
            alternative="用 --project-dir 指向当前子项目/工作区目录",
        )
    start = raw.resolve()
    ident = identity.identity_for_path(start)
    if not ident:
        raise R5RuntimeError(
            "INPUT_GAP",
            "无法确定项目身份（缺少 workspace/install/contract 元数据）",
            target=str(start),
            rule="project_identity_required",
            alternative="先完成工作区/子项目安装或初始化，再运行 R5 命令",
        )
    project_id = str(ident.get("project_id") or "").strip()
    if not project_id or project_id == identity.PENDING:
        raise R5RuntimeError(
            "INPUT_GAP",
            "项目身份 project_id 缺失或仍为 pending",
            target=str(start),
            rule="project_identity_required",
            alternative="先补齐 project_id（workspace init/attach 或安装回填）再运行 R5 命令",
        )
    project_kind = str(
        ident.get("project_kind") or identity.derive_project_kind(project_id) or "production"
    )
    root = (
        Path(store_root).expanduser().resolve()
        if store_root is not None
        else default_store_root().expanduser().resolve()
    )
    home = project_home(root, project_id)
    state_dir = current_state_dir(home, project_id)
    protected_dir = home / R5_PROTECTED_DIR
    artifacts_dir = home / R5_ARTIFACTS_DIR
    if _is_within(home, start):
        raise R5RuntimeError(
            "DENIED",
            "本机私有 R5 状态根不得位于项目副本内",
            target=str(home),
            rule="private_root_outside_project",
            alternative="使用默认 ~/.meta-flow，或把 --store-root 指向项目工作树之外的本地私有目录",
        )
    return R5Paths(
        project_id=project_id,
        project_kind=project_kind,
        project_dir=start,
        store_root=root,
        project_home=home,
        state_dir=state_dir,
        protected_dir=protected_dir,
        artifacts_dir=artifacts_dir,
        db_path=state_dir / R5_TASK_FLOW_DB,
        identity_source=str(ident.get("source") or ""),
    )


def _original_anchor(anchor: dict, host: str) -> tuple[dict, str]:
    """Use exactly the bytes selected and checked by roles.read_anchor."""
    try:
        path, raw, digest = anchor["_record"]
        keys = ("role", "root", "session_id", "source", "workspace_root",
                "project_id", "project_kind", "updated_at", "contract_dir")
        mismatch = [key for key in keys if str(raw.get(key)) != str(anchor.get(key))]
        if raw.get("host", host) != host:
            mismatch.append("host")
        if path.resolve() != path:
            mismatch.append("path")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise R5RuntimeError(
            "DENIED", "无法读取原始 SessionStart 记录", rule="anchor_actor",
            details={"reason": "missing_record"}, alternative="从绑定目录重启宿主会话",
        ) from exc
    if mismatch:
        raise R5RuntimeError(
            "DENIED", "宿主原锚点与会话不一致", rule="anchor_actor",
            details={"reason": "anchor_mismatch", "fields": mismatch},
            alternative="核对宿主和项目目录，从绑定目录启动新会话",
        )
    return raw, digest


def _session_role(anchor: dict, host: str) -> str:
    """Only a host-selected reviewer profile may narrow a worker binding."""
    if (host == anchor.get("host", "claude-code") and anchor["role"] == "worker"
            and anchor.get("agent_type") == "reviewer"):
        return "reviewer"
    return anchor["role"]


def _bound_actor(
    anchor: dict, host: str, owner: str | None, *, require_named_actor: bool = False,
) -> str:
    original, digest = _original_anchor(anchor, host)
    recovery = "运行 mf r5 state session-request，交独立用户核验并签发本次会话派发记录"
    try:
        actor = session_actor(original, host, datetime.now(UTC), digest)
    except MissingAssignment as exc:
        if not require_named_actor and digest:
            actor = _session_role(anchor, host)
        else:
            raise R5RuntimeError(
                "DENIED", "宿主锚点缺少 actor_id/owner，未找到本会话的签名派发记录",
                target=anchor["session_id"], rule="anchor_actor", alternative=recovery,
                details={"reason": "missing_assignment", "credential": str(exc) + ".json"},
            ) from exc
    except (KeyError, TypeError, ValueError, OSError, OverflowError, yaml.YAMLError) as exc:
        reason, message = {
            "session assignment expired or outside validity": ("assignment_time", "派发记录过期或有效期不合法"),
            "session assignment mismatch": ("assignment_mismatch", "派发记录与本次会话锚点不匹配"),
            "missing approval signature or signers": ("missing_signature", "缺少派发签名或 allowed_signers"),
            "invalid user approval": ("invalid_signature", "派发记录签名无效"),
            "missing or inconsistent actor": ("invalid_actor", "actor_id/owner 为空或不一致"),
        }.get(str(exc), ("invalid_credential", "身份记录字段、权限或格式不符合要求"))
        raise R5RuntimeError(
            "DENIED", message, target=anchor["session_id"], rule="anchor_actor",
            alternative=recovery, details={"reason": reason},
        ) from exc
    if owner is not None and owner != actor:
        raise R5RuntimeError(
            "DENIED", "--owner 与已核验身份不一致", target=anchor["session_id"],
            rule="anchor_actor", alternative="省略 --owner 使用当前身份，或填写已核验的 owner",
            details={"reason": "owner_mismatch"},
        )
    return actor


def resolve_binding(
    paths: R5Paths,
    *,
    owner: str | None = None,
    require_named_actor: bool = False,
) -> TrustedBinding:
    """Resolve the trusted identity from an existing host SessionStart anchor.

    This function is strictly read-only: it never creates or updates anchors,
    rejects user-tty/self-reported role/session sources and requires the
    anchor root, project identity and session id to match the current host
    session and target project.
    """
    anchor, host = _session_context(paths)
    return TrustedBinding(
        project_id=paths.project_id,
        actor_id=_bound_actor(anchor, host, owner, require_named_actor=require_named_actor),
        role=_session_role(anchor, host),
        session_id=anchor["session_id"],
        host=host,
        machine_id=local_machine_id(),
        source="session-start",
        anchor_valid=True,
    )


def unsigned_session_request(paths: R5Paths) -> dict:
    """Diagnostic only. No TrustedBinding or runtime is constructed here."""
    anchor, host = _session_context(paths)
    original, digest = _original_anchor(anchor, host)
    try:
        return session_request(original, host, digest)
    except (KeyError, TypeError, ValueError) as exc:
        raise R5RuntimeError(
            "DENIED", "会话请求仅支持完整无名宿主锚点", rule="anchor_actor",
            details={"reason": "named_or_incomplete_anchor"},
            alternative="具名会话可直接使用宿主身份。字段缺失时从绑定目录重启宿主",
        ) from exc


def _session_context(paths: R5Paths) -> tuple[dict, str]:
    sid = roles.current_session_id()
    if not sid:
        raise R5RuntimeError(
            "DENIED",
            "缺少宿主会话标识，无法核实 SessionStart 锚点",
            target="session",
            rule="session_start_required",
            alternative=(
                "在宿主会话（CLAUDE_CODE_SESSION_ID 或 CODEX_*）中运行；"
                "R5 不接受自报角色或会话"
            ),
        )
    try:
        anchor = roles.read_anchor(paths.project_dir, session_id=sid, include_record=True)
    except roles.RoleError as exc:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点无效：{exc}",
            target=str(paths.project_dir),
            rule="anchor_invalid",
            alternative="从正确工作区目录启动新会话并核对项目绑定；不自行建立或修改锚点",
        ) from exc
    if anchor is None:
        raise R5RuntimeError(
            "DENIED",
            "缺少当前会话的宿主 SessionStart 锚点",
            target=str(paths.project_dir),
            rule="session_anchor_missing",
            alternative="在宿主新会话中从正确目录启动以生成真实锚点；禁止自行建立或修改锚点",
        )
    source = str(anchor.get("source") or "")
    if source != "session-start":
        raise R5RuntimeError(
            "DENIED",
            f"R5 只接受宿主建立的 SessionStart 锚点（当前 source={source or 'unknown'}）",
            target=str(paths.project_dir),
            rule="session_anchor_not_host",
            alternative="从宿主新会话启动并使用 SessionStart 绑定；user-tty 切换不作为 R5 可信会话",
        )
    if str(anchor.get("session_id") or "") != sid:
        raise R5RuntimeError(
            "DENIED",
            "锚点 session_id 与当前宿主会话不一致（旧会话或重写锚点）",
            target=str(paths.project_dir),
            rule="session_anchor_mismatch",
            alternative="在当前宿主会话重新启动以获取匹配的 SessionStart 锚点；禁止复用旧会话锚点",
        )
    anchor_root = Path(str(anchor.get("root") or "")).expanduser().resolve()
    if not anchor.get("root") or anchor_root != paths.project_dir:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点根 {anchor_root} 与 --project-dir {paths.project_dir} 不一致",
            target=str(paths.project_dir),
            rule="anchor_root_mismatch",
            alternative="在锚点对应角色根目录运行（--project-dir 指向当前角色根）",
        )
    anchor_pid = str(anchor.get("project_id") or "").strip()
    if anchor_pid != paths.project_id:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点项目 {anchor_pid or 'missing'} 与当前项目 {paths.project_id} 不一致",
            target=paths.project_id,
            rule="project_isolation",
            alternative="只在锚点绑定的项目内执行 R5 命令",
        )
    anchor_kind = str(anchor.get("project_kind") or "").strip()
    if anchor_kind and anchor_kind != paths.project_kind:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点项目类型 {anchor_kind} 与当前项目类型 {paths.project_kind} 不一致",
            target=paths.project_id,
            rule="project_kind_mismatch",
            alternative="核对项目身份与锚点绑定",
        )
    role = str(anchor.get("role") or "")
    if role not in roles.ROLE_NAMES:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点角色无效: {role!r}",
            target="role",
            rule="anchor_role_invalid",
            alternative="仅在受控角色会话中运行 R5 命令",
        )
    path_identity = identity.install_identity(paths.project_dir)
    path_role = str((path_identity or {}).get("role") or "")
    if path_role and path_role != role:
        raise R5RuntimeError(
            "DENIED",
            f"会话锚点角色 {role} 与目录安装角色 {path_role} 不一致",
            target=str(paths.project_dir),
            rule="anchor_role_mismatch",
            alternative="在角色对应目录运行并使用该目录的 SessionStart 锚点",
        )
    host = roles.current_host()
    if host not in {"claude-code", "codex"} or anchor.get("host", host) != host:
        raise R5RuntimeError(
            "DENIED",
            f"无法识别宿主: {host}",
            target="host",
            rule="host_unknown",
            alternative="在受支持的宿主会话中运行",
        )
    return anchor, host


def resolve_target_binding(
    paths: R5Paths,
    *,
    session_id: str,
    actor_id: str,
    prior_sessions: Sequence[str] = (),
    role: str | None = None,
    host: str | None = None,
) -> TrustedBinding:
    """Resolve a trusted binding for an existing host session anchor (read-only).

    Used only by Manager rework to bind the new round's lease to the target
    execution session. It never creates or modifies anchors and validates source,
    session id, project, project kind and anchor role against the target owner.
    """
    sid = str(session_id or "").strip()
    if not sid:
        raise R5RuntimeError(
            "INPUT_GAP",
            "缺少目标会话标识（--new-session-id）",
            target="new_session_id",
            rule="target_session_required",
            alternative="提供存在真实 SessionStart 锚点的目标 worker 会话 ID；不接受自报角色",
        )
    if sid in prior_sessions:
        raise R5RuntimeError(
            "DENIED", "返工必须使用未参与旧轮提交的新会话",
            target=sid, rule="fresh_rework_session",
            alternative="由获派执行者启动新宿主会话",
        )
    target_actor = str(actor_id or "").strip()
    if not target_actor:
        raise R5RuntimeError(
            "INPUT_GAP",
            "目标租约缺少责任 owner",
            target="owner",
            rule="target_owner_required",
            alternative="先确认任务提交记录中的 owner/role 后再开启返工轮次",
        )
    try:
        anchor = roles.read_anchor(paths.project_dir, session_id=sid, include_record=True)
    except roles.RoleError as exc:
        raise R5RuntimeError(
            "DENIED",
            f"目标会话锚点无效：{exc}",
            target=sid,
            rule="target_anchor_invalid",
            alternative="核对目标会话锚点与工作区绑定；不自行建立或修改锚点",
        ) from exc
    if anchor is None:
        raise R5RuntimeError(
            "DENIED",
            "缺少目标会话的宿主 SessionStart 锚点",
            target=sid,
            rule="target_anchor_missing",
            alternative="目标 worker 需先在正确目录启动宿主会话生成真实锚点",
        )
    source = str(anchor.get("source") or "")
    if source != "session-start":
        raise R5RuntimeError(
            "DENIED",
            f"目标会话只接受 SessionStart 锚点（当前 source={source or 'unknown'}）",
            target=sid,
            rule="target_anchor_not_host",
            alternative="由目标 worker 在宿主新会话中生成 SessionStart 锚点；user-tty 不作为可信会话",
        )
    if str(anchor.get("session_id") or "") != sid:
        raise R5RuntimeError(
            "DENIED",
            "目标锚点 session_id 与 --new-session-id 不一致",
            target=sid,
            rule="target_anchor_mismatch",
            alternative="核对目标会话 ID；禁止复用旧会话锚点",
        )
    anchor_pid = str(anchor.get("project_id") or "").strip()
    if anchor_pid != paths.project_id:
        raise R5RuntimeError(
            "DENIED",
            f"目标会话项目 {anchor_pid or 'missing'} 与当前项目 {paths.project_id} 不一致",
            target=paths.project_id,
            rule="project_isolation",
            alternative="只在同一项目的会话间移交任务",
        )
    anchor_kind = str(anchor.get("project_kind") or "").strip()
    if anchor_kind and anchor_kind != paths.project_kind:
        raise R5RuntimeError(
            "DENIED",
            f"目标会话项目类型 {anchor_kind} 与当前项目类型 {paths.project_kind} 不一致",
            target=paths.project_id,
            rule="project_kind_mismatch",
            alternative="核对项目身份与锚点绑定",
        )
    anchor_role = str(anchor.get("role") or "")
    if anchor_role not in roles.ROLE_NAMES:
        raise R5RuntimeError(
            "DENIED",
            f"目标会话锚点角色无效: {anchor_role!r}",
            target="role",
            rule="target_anchor_role_invalid",
            alternative="仅在受控角色会话间移交任务",
        )
    if role and anchor_role != role:
        raise R5RuntimeError(
            "DENIED",
            f"目标会话锚点角色 {anchor_role} 与任务责任角色 {role} 不一致",
            target=sid,
            rule="target_anchor_role_mismatch",
            alternative="选择与任务 owner_role 匹配的目标会话",
        )
    target_root = Path(str(anchor.get("root") or "")).resolve()
    target_identity = identity.identity_for_path(target_root) or {}
    target_install = identity.install_identity(target_root) or {}
    current_anchor = roles.read_anchor(paths.project_dir, session_id=roles.current_session_id())
    if (not current_anchor or not anchor.get("root") or not target_root.is_dir()
            or target_identity.get("project_id") != paths.project_id
            or (target_install.get("role") and target_install["role"] != anchor_role)
            or any(current_anchor.get(key) and (
                not anchor.get(key) or Path(anchor[key]).resolve() != Path(current_anchor[key]).resolve()
            ) for key in ("contract_dir", "workspace_root"))):
        raise R5RuntimeError(
            "DENIED", "目标角色目录或契约绑定与当前项目不匹配", target=sid,
            rule="target_install_binding", alternative="从获派项目角色目录启动目标会话",
        )
    anchor_host = str(anchor.get("host") or host or roles.current_host()).strip()
    if anchor_host not in {"claude-code", "codex"}:
        raise R5RuntimeError(
            "DENIED",
            f"无法识别目标宿主: {anchor_host}",
            target="host",
            rule="host_unknown",
            alternative="提供与原提交记录一致的受支持宿主，或核对任务提交历史",
        )
    return TrustedBinding(
        project_id=paths.project_id,
        actor_id=_bound_actor(anchor, anchor_host, target_actor),
        role=anchor_role,
        session_id=sid,
        host=anchor_host,
        machine_id=local_machine_id(),
        source="session-start",
        anchor_valid=True,
    )


def ensure_roles(
    binding: TrustedBinding,
    allowed: Sequence[str] | None,
    action: str = "",
) -> None:
    """Fail closed on role mismatch before opening any runtime state."""
    if not allowed:
        return
    if binding.role not in allowed:
        raise R5RuntimeError(
            "DENIED",
            f"当前会话角色 {binding.role} 无权执行 {action or '该 R5 命令'}",
            target=f"role={binding.role}",
            rule="role_required",
            alternative=(
                f"在角色 {'/'.join(allowed)} 的宿主会话中执行；"
                "不得自报角色或自行提权"
            ),
            details={"role": binding.role, "allowed": list(allowed)},
        )


def open_runtime(
    paths: R5Paths,
    binding: TrustedBinding,
    *,
    clock: Clock | None = None,
    default_ttl_seconds: float = DEFAULT_TTL_SECONDS,
    execution_roles: Sequence[str] = EXECUTION_ROLES,
    artifact_store: ArtifactStore | None = None,
    initialize_home: bool = False,
    extra_bindings: Sequence[TrustedBinding] = (),
) -> R5Runtime:
    """Open the real production TaskFlow/Authority/StateStore/ArtifactStore."""
    if binding.project_id != paths.project_id:
        raise R5RuntimeError(
            "DENIED",
            "可信会话绑定与目标项目不一致",
            target=f"{binding.project_id}->{paths.project_id}",
            rule="project_isolation",
            alternative="只在绑定项目内打开 R5 运行时",
        )
    bindings = (binding, *tuple(extra_bindings))
    for extra in bindings[1:]:
        if extra.project_id != paths.project_id:
            raise R5RuntimeError(
                "DENIED",
                "附加可信会话绑定与目标项目不一致",
                target=f"{extra.project_id}->{paths.project_id}",
                rule="project_isolation",
                alternative="只在同一项目内附加目标会话绑定",
            )
    clock_obj = clock or SystemClock()
    try:
        check_local_home(paths)
        registry_file = registry_db_path(paths.project_id, paths.protected_dir)
        if paths.db_path.is_file() and paths.db_path.stat().st_size and not registry_file.is_file():
            raise R5RuntimeError(
                "UNCERTAIN", "已有业务库缺少原受保护登记，禁止补造首次写点证明",
                target=paths.project_id, rule="state_store_unavailable",
                alternative="核实原登记、交接或旧端隔离后恢复",
            )
        production = open_production_task_flow(
            project_id=paths.project_id,
            project_dir=paths.project_dir,
            protected_dir=paths.protected_dir,
            state_dir=paths.state_dir,
            machine_id=binding.machine_id,
            bindings=bindings,
            clock=clock_obj,
            initialize_home=initialize_home,
            state_db_name=R5_TASK_FLOW_DB,
            default_ttl_seconds=default_ttl_seconds,
            execution_roles=execution_roles,
        )
        try:
            if production.state_store.phase == "sealed" and production.state_store._has_meta("open_only_seal"):
                raise R5RuntimeError("SEALED", "原业务库已封存", rule="open_only_sealed",
                                     alternative="核对写点索引，未完成切换时按原计划重试")
            registry = production.authority.registry
            with registry.transaction(immediate=False) as conn:
                meta = registry.meta(conn)
                active = meta["state"] == "active"
                if active:
                    registry.require_fresh(conn)
                check_local_home(paths, registry, reserve=active and "first_receipt" not in meta,
                                 required="first_receipt" in meta or "first_plan" in meta)
        except Exception:
            production.state_store.close()
            raise
    except R5RuntimeError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise R5RuntimeError(
            "UNCERTAIN",
            f"R5 状态存储不可用：{exc}",
            target=str(paths.state_dir),
            rule="state_store_unavailable",
            alternative="核实本机私有状态目录与权限、修复持久存储后重试；不回退旧写点",
        ) from exc
    store = (
        artifact_store
        if artifact_store is not None
        else ArtifactStore(
            paths.project_id,
            store_root=paths.store_root,
            actor=binding.actor_id,
        )
    )
    return R5Runtime(
        paths=paths,
        binding=binding,
        clock=clock_obj,
        state_store=production.state_store,
        production=production,
        artifact_store=store,
    )


@contextmanager
def runtime_session(
    args: Any,
    *,
    required_roles: Sequence[str] | None = None,
    extra_bindings: Sequence[TrustedBinding] = (),
) -> Iterator[R5Runtime]:
    """Resolve identity/roles (zero writes on denial) then open the runtime."""
    paths = resolve_paths(args.project_dir, store_root=getattr(args, "store_root", None))
    # First migration changes the registered principal. Ordinary operations
    # use the host role and retain the session id for lease ownership.
    require_named_actor = getattr(args, "r5_state_action", None) in {"prepare-first", "activate-first"}
    binding = resolve_binding(
        paths, owner=getattr(args, "owner", None), require_named_actor=require_named_actor,
    )
    action = str(
        getattr(args, "r5_task_action", "")
        or getattr(args, "r5_state_action", "")
        or getattr(args, "r5_view_action", "")
        or getattr(args, "r5_evidence_action", "")
        or getattr(args, "r5_action", "")
        or getattr(args, "command", "")
    )
    ensure_roles(binding, required_roles, action)
    if action in {"inspect-first", "prepare-first", "activate-first"}:
        db = registry_db_path(paths.project_id, paths.protected_dir)
        prefix = db.name.removesuffix(".registry.sqlite3")
        files = (paths.db_path, db, db.with_name(prefix + ".registration.json"),
                 db.with_name(prefix + ".secret.key"))
        if any(not p.is_file() or p.resolve() != p or p.stat().st_nlink != 1
               or not p.stat().st_size for p in files):
            raise R5RuntimeError(
                "UNCERTAIN", "缺少可验证的原始业务库、登记、标记或本机密钥",
                target=paths.project_id, rule="original_files_required",
                alternative="只读核查原机备份和迁移回执，不重建登记或密钥",
            )
    runtime = open_runtime(paths, binding, extra_bindings=extra_bindings)
    try:
        yield runtime
    finally:
        runtime.close()


def paths_payload(
    paths: R5Paths,
    *,
    artifacts_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Stable path handoff (including TaskFlow DB path for release readers)."""
    art = Path(artifacts_dir) if artifacts_dir is not None else paths.artifacts_dir
    return {
        "projectId": paths.project_id,
        "projectKind": paths.project_kind,
        "projectDir": str(paths.project_dir),
        "storeRoot": str(paths.store_root),
        "projectHome": str(paths.project_home),
        "stateDir": str(paths.state_dir),
        "protectedDir": str(paths.protected_dir),
        "artifactsDir": str(art),
        "taskFlowDbPath": str(paths.db_path),
        "stateDbName": R5_TASK_FLOW_DB,
    }


def binding_payload(binding: TrustedBinding) -> dict[str, Any]:
    return {
        "projectId": binding.project_id,
        "actorId": binding.actor_id,
        "role": binding.role,
        "sessionId": binding.session_id,
        "host": binding.host,
        "machineId": binding.machine_id,
        "source": binding.source,
        "anchorValid": binding.anchor_valid,
    }


def to_jsonable(value: Any) -> Any:
    """Convert dataclasses/enums/datetimes/paths to stable JSON values."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, enum.Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: to_jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "EXECUTION_ROLES",
    "R5_ARTIFACTS_DIR",
    "R5_PROTECTED_DIR",
    "R5_STATE_DIR",
    "R5_TASK_FLOW_DB",
    "R5Paths",
    "R5Runtime",
    "R5RuntimeError",
    "binding_payload",
    "ensure_roles",
    "local_machine_id",
    "open_runtime",
    "paths_payload",
    "resolve_binding",
    "resolve_paths",
    "resolve_target_binding",
    "runtime_session",
    "to_jsonable",
]
