"""Fixtures and isolated local doubles for release_r5 tests (SP-10)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from meta_flow.release_r5.authorize import (
    ActionRequest,
    AuthDecision,
    AuthorizationGrant,
    CurrentState,
)
from meta_flow.release_r5.candidate import (
    HOSTS,
    ROLES,
    CandidateBinding,
    ExpectedEntry,
    GovernanceAlert,
    PackageEntry,
    ReleaseCandidate,
    RuleCopy,
    RuleManifest,
    embedded_copies_digest,
    manifest_digest,
    package_digest,
)
from meta_flow.release_r5.common import ProtectionPolicy, git_tree_id
from meta_flow.release_r5.contract import (
    AllowedManifest,
    AllowedProjection,
    Baseline,
    ContractTree,
    TreeEntry,
)
from meta_flow.release_r5.measure import CohortKey, RunRecord, RunSample
from meta_flow.release_r5.reconcile import (
    BackendCapabilities,
    Observation,
    PortUnavailable,
    ReceiptLost,
    RefUpdate,
    StepRejected,
)

ROLE_RULES: dict[str, tuple[str, ...]] = {
    "manager": ("G", "M1", "M2", "M3", "M4"),
    "designer": ("G", "D1", "D2", "D3", "D4"),
    "worker": ("G", "W1", "W2", "W3", "W4"),
    "maintainer": ("G", "MT1", "MT2", "MT3", "MT4"),
}
ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "manager": ("contract:read", "contract:write", "accept:record"),
    "designer": ("contract:read", "design:write"),
    "worker": ("subproject:read", "subproject:write", "test:run"),
    "maintainer": ("tool:write", "install:manage"),
}

SHA_OLD = "1" * 40
SHA_NEW = "2" * 40
SHA_TAG = "3" * 40
SHA_OTHER = "9" * 40

BRANCH_REF = "refs/heads/main"
TAG_REF = "refs/tags/v1.5.0"


def entry_file(host: str, role: str) -> str:
    suffix = "CLAUDE.md" if host == "claude-code" else "AGENTS.md"
    return f"{host}/{role}/{suffix}"


def build_rules(role: str, version: str = "1.5.0", overrides: Mapping[str, Mapping[str, str]] | None = None) -> tuple[RuleCopy, ...]:
    overrides = overrides or {}
    rules: list[RuleCopy] = []
    for rule_id in ROLE_RULES[role]:
        custom = overrides.get(rule_id, {})
        rules.append(
            RuleCopy(
                rule_id=rule_id,
                trigger=custom.get("trigger", f"{role}:{rule_id}:trigger"),
                refusal=custom.get("refusal", f"{role}:{rule_id}:refusal"),
                managed_boundary=custom.get("managed_boundary", f"{role}:{rule_id}:boundary"),
            )
        )
    return tuple(rules)


def render_text(role: str, host: str, version: str = "1.5.0") -> str:
    opening = (
        "由 Claude Code 启动事件核验会话，使用本项目许可的工具和技能，操作后核项目回执。"
        if host == "claude-code"
        else "核 Codex 线程与启动锚点，用本项目授权的命令或等价工具，操作后核项目回执。"
    )
    lines = [f"# {role} · {host} · v{version}", opening, "G · 共同规则"]
    for rule in build_rules(role, version):
        lines.append(f"{rule.rule_id} · {rule.trigger} · {rule.refusal} · {rule.managed_boundary}")
    return "\n".join(lines)


def make_expected_entry(
    host: str,
    role: str,
    version: str = "1.5.0",
    *,
    rules: Sequence[RuleCopy] | None = None,
    permissions: Sequence[str] | None = None,
    rendered_text: str | None = None,
    rule_ids: Sequence[str] | None = None,
) -> ExpectedEntry:
    resolved_rules = tuple(rules) if rules is not None else build_rules(role, version)
    resolved_ids = tuple(rule_ids) if rule_ids is not None else tuple(rule.rule_id for rule in resolved_rules)
    return ExpectedEntry(
        host=host,
        role=role,
        file=entry_file(host, role),
        rule_ids=resolved_ids,
        version_header=version,
        rendered_text=rendered_text if rendered_text is not None else render_text(role, host, version),
        rules=resolved_rules,
        permissions=tuple(permissions) if permissions is not None else ROLE_PERMISSIONS[role],
    )


def make_package_entry(
    host: str,
    role: str,
    version: str = "1.5.0",
    **changes: Any,
) -> PackageEntry:
    expected = make_expected_entry(host, role, version)
    entry = PackageEntry(
        host=expected.host,
        role=expected.role,
        file=expected.file,
        rule_ids=expected.rule_ids,
        version_header=expected.version_header,
        rendered_text=expected.rendered_text,
        package_copy=expected.rendered_text,
        rules=expected.rules,
        permissions=expected.permissions,
    )
    if changes:
        entry = replace(entry, **changes)
    return entry


def make_manifest(
    project: str = "meta-flow",
    version: str = "1.5.0",
    *,
    entries: Sequence[ExpectedEntry] | None = None,
    alerts: Sequence[GovernanceAlert] = (),
    overrides: Mapping[tuple[str, str], Mapping[str, Mapping[str, str]]] | None = None,
) -> RuleManifest:
    overrides = overrides or {}
    resolved: list[ExpectedEntry]
    if entries is None:
        resolved = [
            make_expected_entry(
                host,
                role,
                version,
                rules=build_rules(role, version, overrides.get((host, role))),
            )
            for host in HOSTS
            for role in ROLES
        ]
    else:
        resolved = list(entries)
    return RuleManifest(
        rule_version=version,
        entries=tuple(resolved),
        project=project,
        governance_alerts=tuple(alerts),
    )


def default_package(version: str = "1.5.0") -> tuple[PackageEntry, ...]:
    return tuple(make_package_entry(host, role, version) for host in HOSTS for role in ROLES)


def make_candidate(
    manifest: RuleManifest | None = None,
    package: Sequence[PackageEntry] | None = None,
    *,
    project: str = "meta-flow",
    version: str = "1.5.0",
    branch: str = "main",
    commit: str = "a" * 40,
    rule_version: str | None = None,
    env: str = "local-sim",
    build_inputs: str = "build-1",
    deps: str = "deps-1",
    declared_id: Any = True,
    binding_overrides: Mapping[str, str] | None = None,
) -> ReleaseCandidate:
    rule_version = rule_version or (manifest.rule_version if manifest is not None else version)
    manifest = manifest or make_manifest(project=project, version=rule_version)
    resolved_package = tuple(package) if package is not None else default_package(rule_version)
    binding = CandidateBinding(
        project=project,
        version=version,
        branch=branch,
        commit=commit,
        build_inputs_digest=build_inputs,
        dependencies_digest=deps,
        template_manifest_digest=manifest_digest(manifest),
        package_digest=package_digest(resolved_package),
        embedded_copies_digest=embedded_copies_digest(resolved_package),
        rule_version=rule_version,
        verification_env=env,
    )
    if binding_overrides:
        binding = replace(binding, **dict(binding_overrides))
    if declared_id is True:
        declared = binding.candidate_id()
    elif declared_id is False:
        declared = None
    else:
        declared = str(declared_id)
    return ReleaseCandidate(binding=binding, declared_candidate_id=declared, package=resolved_package)


def auth_maps() -> tuple[dict[str, str | None], dict[str, str | None], dict[str, str]]:
    exact_refs: dict[str, str | None] = {BRANCH_REF: SHA_OLD, TAG_REF: None}
    old_values: dict[str, str | None] = {BRANCH_REF: SHA_OLD, TAG_REF: None}
    target_objects = {BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG}
    return exact_refs, old_values, target_objects


def make_auth_request(**overrides: Any) -> ActionRequest:
    exact_refs, old_values, target_objects = auth_maps()
    base: dict[str, Any] = {
        "user": "alice",
        "project": "meta-flow",
        "actions": ("publish", "push", "tag"),
        "targets": (BRANCH_REF, TAG_REF),
        "branch": "main",
        "exact_refs": exact_refs,
        "old_values": old_values,
        "target_objects": target_objects,
        "candidate_id": "cand-1",
        "grant_id": "grant-1",
    }
    base.update(overrides)
    return ActionRequest(**base)


def make_grant(**overrides: Any) -> AuthorizationGrant:
    exact_refs, old_values, target_objects = auth_maps()
    base: dict[str, Any] = {
        "id": "grant-1",
        "user": "alice",
        "project": "meta-flow",
        "actions": ("publish", "push", "tag"),
        "targets": (BRANCH_REF, TAG_REF),
        "branch": "main",
        "exact_refs": exact_refs,
        "old_values": old_values,
        "target_objects": target_objects,
        "candidate_id": "cand-1",
        "issued_at": "2026-12-24T00:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "revoked": False,
        "permit_retry": False,
        "force": False,
    }
    base.update(overrides)
    return AuthorizationGrant(**base)


def make_state(**overrides: Any) -> CurrentState:
    base: dict[str, Any] = {
        "project": "meta-flow",
        "branch": "main",
        "refs": {BRANCH_REF: SHA_OLD, TAG_REF: None},
        "candidate_id": "cand-1",
        "frozen_candidate_id": "cand-1",
        "verification_valid": True,
        "verification_evidence": "verify-1",
        "now": "2026-12-24T12:00:00+00:00",
        "revocations": (),
        "protections": ProtectionPolicy(),
        # Annotated tag object SHA_TAG verified to peel to branch target SHA_NEW.
        "tag_object_targets": {SHA_TAG: SHA_NEW},
    }
    base.update(overrides)
    return CurrentState(**base)


def allowed_auth(**grant_overrides: Any) -> AuthDecision:
    from meta_flow.release_r5.authorize import Authorize

    decision = Authorize(make_auth_request(), make_grant(**grant_overrides), make_state())
    assert decision.allowed, decision.reasons
    return decision


class LocalRefPort:
    """Isolated local reference backend double.

    Script tokens per apply call (default ``ok``):
    - ``ok``: apply side effect and return a raw receipt
    - ``lost_after_apply``: apply side effect, then raise ReceiptLost
    - ``lost_no_apply``: raise ReceiptLost without side effect
    - ``reject``: raise StepRejected without side effect
    - ``unavailable``: raise PortUnavailable without side effect
    """

    def __init__(
        self,
        refs: Mapping[str, str | None] | None = None,
        *,
        atomic: bool = False,
        script: Sequence[str] | None = None,
        other_steps: Mapping[str, str] | None = None,
        tag_targets: Mapping[str, str] | None = None,
        record_tag_targets: bool = True,
    ):
        self.refs: dict[str, str | None] = dict(
            refs if refs is not None else {BRANCH_REF: SHA_OLD, TAG_REF: None}
        )
        self.atomic_enabled = atomic
        self.script = list(script or [])
        self.other_steps = dict(other_steps or {})
        self.tag_targets = dict(tag_targets or {})
        self.record_tag_targets = record_tag_targets
        self.authoritative = True
        self.observe_unavailable = False
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.raw_receipts: list[dict[str, Any]] = []

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(atomic=self.atomic_enabled, authoritative_observation=self.authoritative)

    def observe(self) -> Observation:
        if self.observe_unavailable:
            raise PortUnavailable("local observation unavailable")
        return Observation(
            available=True,
            refs=dict(self.refs),
            authoritative=self.authoritative,
            tag_targets=dict(self.tag_targets),
            other_steps=dict(self.other_steps),
            note="authoritative" if self.authoritative else "cache",
        )

    def _next_token(self) -> str:
        return self.script.pop(0) if self.script else "ok"

    def _apply(self, kind: str, updates: Sequence[RefUpdate]) -> Mapping[str, Any] | None:
        pending = tuple(updates)
        token = self._next_token()
        self.calls.append((kind, tuple(update.step_key() for update in pending)))
        if token == "reject":
            raise StepRejected("local protection rejected")
        if token == "unavailable":
            raise PortUnavailable("local backend unavailable")
        if token in {"ok", "lost_after_apply"}:
            for update in pending:
                self.refs[update.ref] = update.new_value
                if update.kind == "tag" and update.target_commit and self.record_tag_targets:
                    self.tag_targets[update.ref] = update.target_commit
            raw = {
                "receipt_id": f"{kind}-receipt-{len(self.calls)}",
                "kind": kind,
                "steps": [update.step_key() for update in pending],
            }
            self.raw_receipts.append(raw)
            if token == "lost_after_apply":
                raise ReceiptLost("receipt lost after side effect")
            return raw
        if token == "lost_no_apply":
            raise ReceiptLost("receipt lost without side effect")
        raise StepRejected(f"unknown script token: {token}")

    def apply_atomic(self, updates: Sequence[RefUpdate]) -> Mapping[str, Any] | None:
        return self._apply("atomic", updates)

    def apply_branch(self, update: RefUpdate) -> Mapping[str, Any] | None:
        return self._apply("branch", (update,))

    def apply_tag(self, update: RefUpdate) -> Mapping[str, Any] | None:
        return self._apply("tag", (update,))


# -- contract fixtures -----------------------------------------------------
DIFF_CONTENT = (
    "diff --git a/old/a b/old/a\n"
    "--- a/old/a\n"
    "+++ b/old/a\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
)
PNG_CONTENT = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
REQ_CONTENT = "# REQ-001\n有效需求正文\n"
REQ_EDIT = "# REQ-001\n有效需求正文（更新一句）\n"
LOG_CONTENT = (
    "2026-12-24 10:00:00 INFO start run\n"
    "2026-12-24 10:00:01 ERROR step failed\n"
)
EXEC_CONTENT = "operationId: op-1\ncandidate: c1\nraw_receipt: none\n"


def tree_entries(files: Mapping[str, str | bytes | TreeEntry]) -> dict[str, TreeEntry]:
    entries: dict[str, TreeEntry] = {}
    for path, value in files.items():
        entries[path] = value if isinstance(value, TreeEntry) else TreeEntry(path=path, content=value)
    return entries


def compute_tree_id(entries: Mapping[str, TreeEntry]) -> str:
    return git_tree_id({path: (entry.git_mode(), entry.oid()) for path, entry in entries.items()})


def make_tree(
    files: Mapping[str, str | bytes | TreeEntry],
    *,
    project: str = "meta-flow",
    project_kind: str = "meta-flow",
    repo: str = "meta-flow-contract",
    branch: str = "main",
    commit: str = "c" * 40,
    declared_tree_id: str | None = None,
    declared_retained: Sequence[str] = (),
) -> ContractTree:
    entries = tree_entries(files)
    return ContractTree(
        project=project,
        project_kind=project_kind,
        repo=repo,
        branch=branch,
        commit=commit,
        entries=entries,
        declared_tree_id=declared_tree_id,
        declared_retained=tuple(declared_retained),
    )


def make_baseline(
    files: Mapping[str, str | bytes | TreeEntry],
    *,
    project: str = "meta-flow",
    repo: str = "meta-flow-contract",
    branch: str = "main",
    commit: str = "b" * 40,
    empty: bool = False,
    verified: bool = True,
    branch_relation_verified: bool = True,
    tree_id: str | None = None,
) -> tuple[Baseline, dict[str, TreeEntry]]:
    if empty:
        baseline = Baseline(
            project=project,
            repo=repo,
            branch=branch,
            commit=None,
            tree_id=tree_id if tree_id is not None else "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
            entries={},
            verified=verified,
            empty=True,
            branch_relation_verified=branch_relation_verified,
        )
        return baseline, {}
    entries = tree_entries(files)
    computed = compute_tree_id(entries)
    baseline = Baseline(
        project=project,
        repo=repo,
        branch=branch,
        commit=commit,
        tree_id=tree_id if tree_id is not None else computed,
        entries=entries,
        verified=verified,
        empty=False,
        branch_relation_verified=branch_relation_verified,
    )
    return baseline, entries


DEFAULT_PROJECTIONS: tuple[AllowedProjection, ...] = (
    AllowedProjection(
        path_pattern="requirements/",
        scope="project",
        category="requirement",
        source="REQ",
        version="1",
        reviewed=True,
        retention_reason="长期需求正文",
    ),
    AllowedProjection(
        path_pattern="docs/",
        scope="project",
        category="long-term-doc",
        source="DOC",
        version="1",
        reviewed=True,
        retention_reason="长期维护文档",
    ),
)


def project_identity(project_kind: str) -> tuple[str, str]:
    if project_kind == "production":
        return "proj-a", "proj-a-contract"
    return "meta-flow", "meta-flow-contract"


def make_contract_manifest(
    *,
    project_kind: str = "meta-flow",
    project: str | None = None,
    repo: str | None = None,
    branch: str = "main",
    rule_version: str = "1.5.0",
    baseline: Baseline | None = None,
    baseline_files: Mapping[str, str | bytes | TreeEntry] | None = None,
    projections: Sequence[AllowedProjection] | None = None,
    deletion_authorizations: Sequence[Any] = (),
    evidence_refs: Sequence[Any] = (),
    archive_available: bool = True,
    baseline_kwargs: Mapping[str, Any] | None = None,
) -> tuple[AllowedManifest, Baseline, dict[str, TreeEntry]]:
    default_project, default_repo = project_identity(project_kind)
    project = project or default_project
    repo = repo or default_repo
    if baseline is None:
        files = baseline_files if baseline_files is not None else {
            "old/test.diff": DIFF_CONTENT,
            "requirements/REQ-001.md": REQ_CONTENT,
        }
        baseline, entries = make_baseline(
            files,
            project=project,
            repo=repo,
            branch=branch,
            **dict(baseline_kwargs or {}),
        )
    else:
        entries = dict(baseline.entries or {})
    manifest = AllowedManifest(
        project=project,
        project_kind=project_kind,
        repo=repo,
        target_branch=branch,
        rule_version=rule_version,
        baseline=baseline,
        projections=tuple(projections) if projections is not None else DEFAULT_PROJECTIONS,
        deletion_authorizations=tuple(deletion_authorizations),
        evidence_refs=tuple(evidence_refs),
        archive_available=archive_available,
    )
    return manifest, baseline, entries


def make_candidate_tree(
    files: Mapping[str, str | bytes | TreeEntry],
    *,
    project_kind: str = "meta-flow",
    commit: str = "c" * 40,
    branch: str = "main",
    declared_retained: Sequence[str] = (),
    declared_tree_id: str | None = None,
) -> ContractTree:
    project, repo = project_identity(project_kind)
    return make_tree(
        files,
        project=project,
        project_kind=project_kind,
        repo=repo,
        branch=branch,
        commit=commit,
        declared_retained=declared_retained,
        declared_tree_id=declared_tree_id,
    )


def make_measure_samples() -> tuple[RunSample, ...]:
    key_a = CohortKey(increment="req-edit", task_scale="small", host="claude-code", check_set="L1")
    key_b = CohortKey(increment="req-edit", task_scale="small", host="codex", check_set="L1")
    return (
        RunSample(
            session_id="s1",
            key=key_a,
            prep=10.0,
            rework_rounds=1,
            first_error_stage="implement",
            interrupt_types=("permission",),
            wall_clock=100.0,
            duplicate_reads=2,
            non_cached_input=1000,
            non_cached_output=500,
            cache_read=200,
            cache_write=100,
            required_samples=4,
            sampled_samples=3,
            legal_attempts=10,
            false_rejects=1,
            illegal_allowed=0,
        ),
        RunSample(
            session_id="s2",
            key=key_a,
            prep=20.0,
            rework_rounds=3,
            first_error_stage=None,
            interrupt_types=("network", "permission"),
            wall_clock=None,
            duplicate_reads=4,
            non_cached_input=2000,
            non_cached_output=None,
            cache_read=400,
            cache_write=200,
            required_samples=6,
            sampled_samples=4,
            legal_attempts=20,
            false_rejects=2,
            illegal_allowed=1,
        ),
        RunSample(
            session_id="s3",
            key=key_b,
            prep=None,
            rework_rounds=None,
            first_error_stage=None,
            interrupt_types=None,
            wall_clock=None,
            duplicate_reads=None,
            non_cached_input=None,
            non_cached_output=None,
            cache_read=None,
            cache_write=None,
            required_samples=None,
            sampled_samples=None,
            legal_attempts=None,
            false_rejects=None,
            illegal_allowed=None,
        ),
    )


def make_run() -> RunRecord:
    return RunRecord(run_id="run-1", samples=make_measure_samples())
