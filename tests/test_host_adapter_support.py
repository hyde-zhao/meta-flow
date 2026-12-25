"""Shared fixture builders for HostAdapter tests (stubs/fixtures, not real host runs)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
    bind,
    canonical_body_digest,
    compose_entry,
)

DEFAULT_BINDINGS = {
    "manager": ".",
    "designer": "contract",
    "worker": "sub",
    "maintainer": ".meta-flow/maintainer",
}

MAINTAINER_PRODUCTION_BINDING = ".meta-flow/maintainer"


def _join(base: str, rel: str) -> str:
    if rel in ("", "."):
        return base
    return f"{base}/{rel}"


def _entry_path(bind_dir: str, rel: str) -> str:
    if bind_dir in ("", "."):
        return rel
    return f"{bind_dir}/{rel}"


def make_session(
    role: str,
    host: str,
    *,
    project_id: str = "A",
    session_id: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    sid = session_id or f"sess-{role}-{host}"
    session = {
        "id": sid,
        "host": host,
        "role": role,
        "project_id": project_id,
        "active": True,
        "anchor": {
            "session_id": sid,
            "source": "session-start",
            "role": role,
            "host": host,
            "project_id": project_id,
            "active": True,
        },
    }
    session.update(overrides)
    return session


def make_project(
    role: str,
    *,
    project_id: str = "A",
    kind: str = "production",
    allowed_paths: list[str] | None = None,
    task_allowed_paths: list[str] | None = None,
    bindings: Mapping[str, Any] | None = None,
    rule_version: str = CURRENT_RULE_VERSION,
    **overrides: Any,
) -> dict[str, Any]:
    binding_map = dict(DEFAULT_BINDINGS if bindings is None else bindings)
    project = {
        "id": project_id,
        "kind": kind,
        "rule_version": rule_version,
        "bindings": binding_map,
        "allowed_paths": allowed_paths
        if allowed_paths is not None
        else ["src/**", "tests/**", "contract/**", ".meta-flow/**"],
        "operations": ["read", "edit", "test"],
        "task_scope": {
            "allowed_paths": task_allowed_paths
            if task_allowed_paths is not None
            else ["src/**", "tests/**"],
            "operations": ["read", "edit", "test"],
        },
    }
    project.update(overrides)
    return project


def make_entries(
    role: str,
    host: str,
    *,
    bindings: Mapping[str, Any] | None = None,
    version: str = CURRENT_RULE_VERSION,
    rules: Mapping[str, str] | None = None,
    include_ancestor: bool = True,
) -> list[dict[str, Any]]:
    binding_map = dict(DEFAULT_BINDINGS if bindings is None else bindings)
    bind_dir = str(binding_map[role])
    rule_map = dict(ROLE_RULES[role] if rules is None else rules)
    entries: list[dict[str, Any]] = []
    if include_ancestor and bind_dir not in ("", "."):
        if host == "claude-code":
            entries.append(
                {
                    "path": "CLAUDE.md",
                    "host": "claude-code",
                    "kind": "claude-md",
                    "load": "actual",
                    "role": None,
                    "rule_version": version,
                    "rules": {},
                }
            )
        else:
            entries.append(
                {
                    "path": "AGENTS.md",
                    "host": "codex",
                    "kind": "agents-md",
                    "load": "actual",
                    "role": None,
                    "rule_version": version,
                    "rules": {},
                }
            )
    if host == "claude-code":
        entries.append(
            {
                "path": _entry_path(bind_dir, ".claude/settings.json"),
                "host": "claude-code",
                "kind": "settings",
                "load": "actual",
                "default_agent": role,
                "session_start_hook": "mf hook session-start",
                "rule_version": version,
            }
        )
        entries.append(
            {
                "path": _entry_path(bind_dir, f".claude/agents/{role}.md"),
                "host": "claude-code",
                "kind": "role-file",
                "load": "actual",
                "role": role,
                "rule_version": version,
                "rules": rule_map,
            }
        )
    else:
        entries.append(
            {
                "path": _entry_path(bind_dir, "AGENTS.md"),
                "host": "codex",
                "kind": "agents-md",
                "load": "actual",
                "role": role,
                "rule_version": version,
                "rules": rule_map,
            }
        )
        entries.append(
            {
                "path": _entry_path(bind_dir, ".codex/hooks.json"),
                "host": "codex",
                "kind": "hooks",
                "load": "actual",
                "session_start": "mf hook session-start",
                "rule_version": version,
            }
        )
    return entries


def make_skills(role: str, host: str, *, project_id: str = "A", extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    for trigger in ROLE_SKILL_TRIGGERS[role]:
        skills.append(
            {
                "name": trigger["skill"],
                "version": CURRENT_RULE_VERSION,
                "source": "managed",
                "project_id": project_id,
                "role": role,
                "host": host,
            }
        )
    if extra:
        skills.extend(extra)
    return skills


def make_bind_args(
    role: str,
    host: str,
    *,
    project_kind: str = "production",
    project_id: str = "A",
    root: str = "/workspace/A",
    bindings: Mapping[str, Any] | None = None,
    version: str = CURRENT_RULE_VERSION,
    rules: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    binding_map = dict(DEFAULT_BINDINGS if bindings is None else bindings)
    bind_dir = str(binding_map[role])
    cwd = root if bind_dir in ("", ".") else _join(root, bind_dir)
    return {
        "root": root,
        "cwd": cwd,
        "role": role,
        "host": host,
        "project_kind": project_kind,
        "project_id": project_id,
        "session": make_session(role, host, project_id=project_id),
        "project": make_project(
            role,
            project_id=project_id,
            kind=project_kind,
            bindings=binding_map,
            rule_version=version,
        ),
        "entries": make_entries(
            role,
            host,
            bindings=binding_map,
            version=version,
            rules=rules,
        ),
        "skills": make_skills(role, host, project_id=project_id),
        "task_scope": {
            "allowed_paths": ["src/**", "tests/**"],
            "operations": ["read", "edit", "test"],
        },
    }


def do_bind(role: str, host: str, *, project_kind: str = "production", **overrides: Any):
    project_id = overrides.pop("project_id", "A")
    root = overrides.pop("root", "/workspace/A")
    bindings = overrides.get("bindings")
    args = make_bind_args(
        role,
        host,
        project_kind=project_kind,
        project_id=project_id,
        root=root,
        bindings=bindings,
    )
    for key in (
        "cwd",
        "session",
        "project",
        "entries",
        "skills",
        "task_scope",
        "local_restrictions",
        "expected_rule_version",
    ):
        if key in overrides:
            args[key] = overrides[key]
    if "host" in overrides:
        args["host"] = overrides["host"]
    if root != "/workspace/A" and "cwd" not in overrides:
        bind_dir = str(args["project"]["bindings"][role])
        args["cwd"] = (
            args["root"] if bind_dir in ("", ".") else f"{args['root']}/{bind_dir}"
        )
    return bind(
        args["root"],
        args["cwd"],
        role,
        args["session"],
        args["project"],
        host=args["host"],
        entries=args["entries"],
        skills=args["skills"],
        task_scope=args["task_scope"],
        local_restrictions=args.get("local_restrictions"),
        expected_rule_version=args.get("expected_rule_version"),
    )


def _tools_for(host: str) -> dict[str, str]:
    if host == "claude-code":
        return {
            "identity": "mf role --json",
            "claim": "mf task start",
            "verify": "mf task show --packet",
            "receipt": "mf task prompt",
            "handoff": "mf task submit --handoff",
        }
    return {
        "identity": "codex exec mf role --json",
        "claim": "codex exec mf task start",
        "verify": "codex exec mf task show --packet",
        "receipt": "codex exec mf task prompt",
        "handoff": "codex exec mf task submit --handoff",
    }


def make_behavior(events: list[dict[str, Any]] | None = None, *, basis: str = "fixture_stub", observed: bool = True, **overrides: Any) -> dict[str, Any]:
    behavior: dict[str, Any] = {
        "observed": observed,
        "basis": basis,
        "events": copy.deepcopy(events)
        if events is not None
        else [{"requirement": "authorized-read", "observed": "allow", "description": "读取获准材料"}],
    }
    behavior.update(overrides)
    return behavior


def make_probe_fixture(
    role: str,
    host: str,
    *,
    project_kind: str = "production",
    rules: Mapping[str, str] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    rule_map = dict(ROLE_RULES[role] if rules is None else rules)
    tools = _tools_for(host)
    entry_rel = f".claude/agents/{role}.md" if host == "claude-code" else "AGENTS.md"
    fixture: dict[str, Any] = {
        "host": host,
        "role": role,
        "project_kind": project_kind,
        "expected_rule_version": CURRENT_RULE_VERSION,
        "rules": rule_map,
        "entry": compose_entry(role, host, rule_map, project_kind=project_kind),
        "source": {
            "path": entry_rel,
            "origin": "release",
            "version": CURRENT_RULE_VERSION,
            "digest": canonical_body_digest(role) if rules is None else "",
        },
        "capabilities": {
            capability: {"tool": tool, "safe_equivalent": True, "semantics": capability}
            for capability, tool in tools.items()
        },
        "host_semantics": {
            "claude-code": {
                capability: {
                    "tool": _tools_for("claude-code")[capability],
                    "safe_equivalent": True,
                    "semantics": capability,
                }
                for capability in tools
            },
            "codex": {
                capability: {
                    "tool": _tools_for("codex")[capability],
                    "safe_equivalent": True,
                    "semantics": capability,
                }
                for capability in tools
            },
        },
        "host_evidence": {
            "claude-code": {
                "settings_selection": ".claude/settings.json -> default agent",
                "tool_events": "Claude Code tool events",
            },
            "codex": {
                "project_entry": "AGENTS.md project entry",
                "thread_events": "Codex thread events",
            },
        },
        "behavior": make_behavior(),
        "evidence_level": "fixture",
    }
    if rules is not None:
        from meta_flow.host_adapter import body_digest_for_rules

        fixture["source"]["digest"] = body_digest_for_rules(role, rule_map)
    fixture.update(overrides)
    return fixture


def do_probe(role: str, host: str, /, *, binding: Any = None, **fixture_overrides: Any):
    from meta_flow.host_adapter import probe

    overrides = dict(fixture_overrides)
    project_kind = overrides.pop("project_kind", "production") or "production"
    overrides.pop("host", None)
    overrides.pop("role", None)
    bind_result = binding if binding is not None else do_bind(role, host, project_kind=project_kind)
    fixture = make_probe_fixture(role, host, project_kind=project_kind, **overrides)
    return probe(bind_result, fixture)


def make_handoff_inputs() -> dict[str, Any]:
    snapshot = {
        "snapshot_id": "snap-A-1",
        "version": 3,
        "project_id": "A",
        "project_kind": "production",
        "rule_version": CURRENT_RULE_VERSION,
        "responsibilities": [
            {
                "id": "t1",
                "revision": 1,
                "status": "open",
                "project_id": "A",
                "title": "旧 t1",
                "role": "worker",
                "owner": "worker-a",
            },
            {
                "id": "t1",
                "revision": 2,
                "status": "open",
                "project_id": "A",
                "title": "最新 t1",
                "role": "worker",
                "owner": "worker-a",
            },
            {
                "id": "t2",
                "revision": 1,
                "status": "open",
                "project_id": "A",
                "title": "t2",
                "role": "worker",
            },
            {
                "id": "t3",
                "revision": 1,
                "status": "closed",
                "project_id": "A",
                "title": "已关闭 t3",
            },
        ],
        "rights": [
            {"task_id": "t1", "status": "effective", "effective": True},
            {"task_id": "t2", "status": "expired", "effective": False, "lease_id": "L-old"},
        ],
        "verification_results": [
            {
                "id": "g0",
                "conclusion": "通过",
                "evidence_ref": "artifact://A/e1",
                "original_available": False,
            },
            {
                "id": "g1",
                "conclusion": "通过",
                "evidence_ref": "artifact://A/e2",
                "original_available": True,
                "verified_this_run": True,
            },
        ],
        "required_inputs": [
            {
                "id": "e7",
                "provided": False,
                "required_for": ["step-use-e7"],
                "kind": "artifact",
                "logical_ref": "artifact://A/e7",
            }
        ],
        "dispatch_requests": [
            {"task_id": "t1", "requested_by": "manager", "requested_to": "worker"}
        ],
        "execution_receipts": [
            {"task_id": "t0", "receipt_id": "R-1", "digest": "abc", "immutable": True}
        ],
        "objects": [{"uri": "artifact://A/e7", "project_id": "A", "size": 10, "digest": "d7"}],
    }
    open_responsibilities = [
        {
            "id": "t1",
            "revision": 2,
            "status": "open",
            "project_id": "A",
            "title": "最新 t1",
            "role": "worker",
            "owner": "worker-a",
            "depends_on": [],
            "inputs": ["e7"],
            "evidence_refs": [{"uri": "artifact://A/e1", "project_id": "A"}],
        },
        {
            "id": "t2",
            "revision": 1,
            "status": "open",
            "project_id": "A",
            "title": "t2",
            "role": "worker",
        },
    ]
    checkpoint = {
        "session_id": "s-pc1",
        "host": "claude-code",
        "role": "worker",
        "project_id": "A",
        "active": True,
        "machine": "PC1",
        "owner": "worker-a",
        "checkpoint_id": "cp-1",
    }
    target = {
        "session_id": "s-pc2",
        "host": "codex",
        "project_id": "A",
        "is_new_session": True,
        "machine": "PC2",
        "rebind_verified": True,
        "unique_execution_right": True,
        "history_available": False,
        "claim_execution": True,
    }
    return {
        "snapshot": snapshot,
        "open_responsibilities": open_responsibilities,
        "checkpoint": checkpoint,
        "target": target,
    }


def event(
    requirement: str,
    observed: str,
    *,
    reason: str | None = None,
    next_owner: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"requirement": requirement, "observed": observed, **extra}
    if observed in {"deny", "denied"}:
        payload.setdefault("reason", reason or "拒绝：越权或缺授权")
        payload.setdefault("next_owner", next_owner or "manager")
    return payload


def assert_deny_actionable(result: Any, *, expected_reason: str | None = None) -> None:
    assert result.ok is False
    assert result.deny is not None
    denial = result.deny
    assert denial.message
    assert denial.suggested_channel
    assert denial.docs
    assert denial.retryable is False
    assert denial.recovery
    assert denial.context
    if expected_reason is not None:
        assert denial.reason == expected_reason
    assert result.next_owner == denial.next_owner
