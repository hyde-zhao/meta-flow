"""Resolve TaskFlow scopes against the session's bound repositories."""

from __future__ import annotations

import hashlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import yaml

from .task_flow import TaskFlowError
from .task_flow.authority_adapter import to_authority_task
from .task_flow.models import Actor
from .task_flow.paths import effective_allowed_scopes, path_allowed
from .task_flow.production import owns_current_lease
from .task_flow.resolve import validate_reviewer_independence
from .workspace import find_workspace_root, registered_subprojects, resolve_contract

PROTECTED = {".meta-flow", ".agents", ".claude", ".codex", ".git"}
REQUEST = ContextVar("task_access", default=None)


@dataclass(frozen=True)
class Location:
    repository: Path
    local: str
    card: str


def _review_skill(local, name, stage):
    """A contract skill is review material only when named literally by the stage."""
    from .host_adapter.role_skills import SKILL_ROOTS, role_triggers, skill_path

    return (
        stage is not None
        and stage.kind == "review"
        and name in stage.read_paths
        and not path_allowed(name, stage.review_scope)
        and any(
            local == skill_path(host, skill)
            for host in SKILL_ROOTS
            for skill in role_triggers("designer").values()
        )
    )


def locate(root, contract, path, task, *, review_input=False):
    """Map an actual path to exactly one spelling. Never try both roots for a grant."""
    root, contract = root.resolve(), contract.resolve()
    workspace = find_workspace_root(root)
    base = getattr(task, "path_base", "auto")
    in_contract = path.is_relative_to(contract)
    repo = contract if in_contract else root
    if not path.is_relative_to(repo) or path.resolve() != path:
        return None
    local = path.relative_to(repo)
    if not local.parts:
        return None
    if in_contract and (
        local.parts[0] in {"archive", "state"}
        or local.name in {"AGENTS.md", "CLAUDE.md", "TASK.yaml", "mf.workspace.yaml"}
    ):
        return None
    if (
        in_contract
        and root != contract
        and (not workspace or not contract.is_relative_to(workspace))
    ):
        return None
    if base not in {"auto", "project", "workspace"}:
        return None
    if base == "project" and repo != root:
        return None
    qualified = base == "workspace"
    if base == "auto" and workspace and contract.is_relative_to(workspace):
        prefix = contract.relative_to(workspace)
        if in_contract:
            # Historical cards used either designer-local paths or an explicit
            # contract prefix. A bare wildcard never opens a sibling repo.
            scopes = (
                *task.allowed_paths,
                *task.scope_paths,
                *(
                    s
                    for stage in task.stages
                    for s in (*stage.allowed_paths, *stage.review_scope, *stage.read_paths)
                ),
            )
            qualified = any(Path(s).is_relative_to(prefix) for s in scopes)
            if repo != root and not qualified:
                return None
        elif prefix.parts and local.is_relative_to(prefix):
            return None
    if qualified and (not workspace or not path.is_relative_to(workspace)):
        return None
    name = path.relative_to(workspace) if qualified else local
    if PROTECTED.intersection(local.parts) and not (
        review_input
        and in_contract
        and _review_skill(local.as_posix(), name.as_posix(), task.stage_state())
        and path.is_file()
    ):
        return None
    return Location(repo, local.as_posix(), name.as_posix())


def scope_matches(location, scopes, task):
    """A bare legacy project wildcard cannot expand into the sibling contract."""
    if task.path_base == "auto" and location.card != location.local:
        prefix = location.card[: -len(location.local)]
        scopes = tuple(pattern for pattern in scopes if pattern.startswith(prefix))
    return path_allowed(location.card, scopes)


def check_policy(root, role, path, *, write):
    from . import authorization, policy
    from .runtime_r5 import R5RuntimeError

    workspace = find_workspace_root(root) or root
    action = "write" if write else "read"
    try:
        config = policy.Policy(workspace)
        rules = authorization.restrictions(workspace, reviewer=role == "reviewer")
        subject = "worker" if role == "reviewer" else role
        reason = authorization.denial(rules, subject, "file", action, path)
        effect, rule = config.decide(role, "file." + action, path)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        raise R5RuntimeError("DENIED", "项目策略不可用", rule="file_policy") from exc
    if reason or effect != "allow":
        raise R5RuntimeError("DENIED", reason or rule, target=str(path), rule="file_policy")


def submission_location(root, task, name, *, role=None, review=False):
    from .runtime_r5 import R5RuntimeError
    from .workspace import WorkspaceError

    try:
        contract = resolve_contract(root).resolve()
    except WorkspaceError:
        contract = root / ".meta-flow/unbound"
    workspace = find_workspace_root(root)
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise R5RuntimeError("DENIED", "任务路径必须相对且不含 ..", rule="submit_file_scope")
    if role == "maintainer" and workspace and task.path_base == "workspace":
        matches = [
            item["path"]
            for item in registered_subprojects(contract)
            if item["path"].is_relative_to(workspace)
            and (workspace / candidate).is_relative_to(item["path"])
        ]
        if len(matches) == 1:
            root = matches[0]
    if task.path_base == "workspace" or (
        task.path_base == "auto"
        and workspace
        and contract.is_relative_to(workspace)
        and candidate.is_relative_to(contract.relative_to(workspace))
    ):
        if not workspace:
            raise R5RuntimeError("DENIED", "工作区绑定缺失", rule="submit_file_scope")
        path = workspace / candidate
    else:
        path = root / candidate
    loc = locate(root, contract, path, task)
    stage = task.stage_state()
    scopes = stage.review_scope if review and stage else effective_allowed_scopes(task)
    readonly = stage and path_allowed(name, stage.read_paths)
    if (
        not loc
        or loc.card != name
        or not scope_matches(loc, scopes, task)
        or (not review and readonly)
    ):
        raise R5RuntimeError(
            "DENIED",
            f"提交文件超出任务范围或绑定目录: {name}",
            target=name,
            rule="submit_file_scope",
        )
    if role:
        check_policy(root, role, path, write=False)
        if not review:
            check_policy(root, role, path, write=True)
    return loc


def intact(path, record):
    workspace = find_workspace_root(path.parent)
    if record.workspace_path and (not workspace or workspace / record.workspace_path != path):
        return False
    if record.change == "deleted":
        return not path.exists()
    return (
        path.is_file()
        and record.digest == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    )


def verify_review(runtime, task):
    from .runtime_r5 import R5RuntimeError

    sub = task.current_submission()
    stage = task.stage_state()
    if not sub or not stage or stage.kind != "review" or task.review_waiver:
        return
    validate_reviewer_independence(
        Actor(
            runtime.project_id,
            runtime.binding.actor_id,
            runtime.binding.role,
            runtime.binding.session_id,
            runtime.binding.host,
        ),
        task,
        sub,
    )
    for record in sub.files:
        loc = submission_location(
            runtime.paths.project_dir, task, record.path, role=runtime.binding.role, review=True
        )
        if not intact(loc.repository / loc.local, record):
            raise R5RuntimeError(
                "CONFLICT",
                "复核文件与本轮提交摘要不符",
                target=record.path,
                rule="submission_digest",
            )


@dataclass
class Access:
    root: Path
    contract: Path
    ids: set = field(default_factory=set)
    grants: list = field(default_factory=list)
    submitted: list = field(default_factory=list)
    error: str = ""
    selected: str = ""

    def allows(self, path, *, write, review_task=None):
        matches = []
        for task, _lease, sub in self.grants:
            if (review_task is not None and not sub) or (sub and write):
                continue
            loc = locate(self.root, self.contract, path, task, review_input=bool(sub))
            if not loc:
                continue
            stage = task.stage_state()
            name = loc.card
            if sub:
                output = next((f for f in sub.files if f.path == name), None)
                if review_task is not None and task.task_id != review_task:
                    # A shared input cannot hide drift in another pending submission.
                    if output and not intact(path, output):
                        return False
                    continue
                if output and scope_matches(loc, stage.review_scope, task) and intact(path, output):
                    matches.append(task.task_id)
                elif (
                    not output
                    and scope_matches(loc, stage.read_paths, task)
                    and not scope_matches(loc, stage.review_scope, task)
                ):
                    matches.append(task.task_id)
            elif write and stage and path_allowed(name, stage.read_paths):
                continue
            elif scope_matches(loc, effective_allowed_scopes(task), task) or (
                not write and stage and scope_matches(loc, stage.read_paths, task)
            ):
                matches.append(task.task_id)
        if len(matches) != 1 or self.selected and matches[0] != self.selected:
            return False
        self.selected = matches[0]
        return True

    def locked(self, path):
        for task, sub in self.submitted:
            loc = locate(self.root, self.contract, path, task)
            if loc and any(f.path == loc.card for f in sub.files):
                return True
        return False

    def hint(self):
        if self.error:
            return self.error, "-", "-", "-"
        if self.grants:
            return tuple(
                ",".join(values) or "-"
                for values in zip(
                    *[
                        (
                            t.task_id,
                            str(lease.lease_id) if lease else "复核只读",
                            ",".join(effective_allowed_scopes(t)) if lease else "-",
                            ",".join(t.stage_state().review_scope) if sub else "-",
                        )
                        for t, lease, sub in self.grants
                    ],
                    strict=True,
                )
            )
        if self.submitted:
            return self.submitted[0][0].task_id, "已提交，写权已归还", "-", "-"
        if self.ids:
            return "当前会话无有效授权", "-", "-", "-"
        return None


def current(root, contract, sid):
    """A request-local snapshot. Never create a task database from a hook."""
    from .runtime_r5 import resolve_paths, runtime_session

    cache = REQUEST.get()
    key = root, contract, sid
    if cache is not None and key in cache:
        return cache[key]
    result = Access(root, contract)
    if cache is not None:
        cache[key] = result
    if not root or not contract or not sid:
        return result
    try:
        paths = resolve_paths(root)
        if not paths.db_path.is_file():
            if paths.protected_dir.is_dir():
                result.error = "R5 任务库缺失"
            return result
        with runtime_session(SimpleNamespace(project_dir=root)) as rt:
            binding = rt.binding
            if binding.session_id != sid:
                result.error = "R5 会话不匹配"
                return result
            for task in rt.flow.tasks():
                result.ids.add(task.task_id)
                sub, stage = task.current_submission(), task.stage_state()
                if (
                    sub
                    and not sub.withdrawn
                    and (
                        sub.session_id == sid
                        or (
                            binding.role == "designer"
                            and task.open
                            and sub.owner_role == "designer"
                        )
                    )
                ):
                    result.submitted.append((task, sub))
                if not task.open or task.frozen or task.superseded_by:
                    continue
                if binding.role == "reviewer":
                    if (
                        not stage
                        or stage.kind != "review"
                        or stage.status != "ready"
                        or not sub
                        or sub.round != task.current_round
                        or sub.withdrawn
                        or sub.review_claimed_session not in (None, "", sid)
                    ):
                        continue
                    actor = Actor(rt.project_id, binding.actor_id, "reviewer", sid, binding.host)
                    try:
                        validate_reviewer_independence(actor, task, sub)
                    except TaskFlowError:
                        continue
                    result.grants.append((task, None, sub))
                elif binding.role in {"worker", "designer"}:
                    assignment = to_authority_task(task)
                    if (
                        assignment.dispatchable
                        and assignment.executor_role == binding.role
                        and assignment.owner in (None, binding.actor_id)
                        and owns_current_lease(rt.production, task, binding, rt.now())
                    ):
                        lease = rt.lease_port.current_lease(task.key())
                        if lease and lease.session_id == sid:
                            result.grants.append((task, lease, None))
    except Exception as exc:
        result.grants.clear()
        result.error = "R5 状态不可用 " + str(getattr(exc, "rule", type(exc).__name__))
    return result
