"""CHG-0044 integration: HostAdapter -> release_r5 -> RoadmapExit (R5-P3-T017).

P1-P3 isolated end-to-end checks with real public outputs:
- P1: build the expected manifest from real HostAdapter renders, read actual
  distribution files independently, compare with CheckCandidate (N1).
- P2: bind real candidate reports into Authorize/Reconcile with local ref-port
  doubles, covering candidate change, unauthorized step, partial and receipts.
- P3: map the reopened Reconcile journal into RoadmapExit ReleaseRecord facts
  and verify real exit decisions (N3). Local doubles only model external refs.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_release_r5_support import (
    BRANCH_REF,
    TAG_REF,
    LocalRefPort,
    make_auth_request,
    make_grant,
    make_state,
)
from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    make_engine,
    make_world,
)

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    HOST_IDS,
    ROLE_IDS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    RenderResult,
    render,
)
from meta_flow.release_r5 import (
    CandidateApproval,
    CandidateBinding,
    CheckCandidate,
    HostManifestError,
    Journal,
    ProtectionPolicy,
    Reconcile,
    ReleaseCandidate,
    RuleManifest,
    approval_valid,
    build_rule_manifest,
    embedded_copies_digest,
    expected_entry_from_render,
    manifest_digest,
    package_digest,
    package_entry_from_content,
    read_package_entries,
    release_record_from_reconcile,
    write_rule_copies,
)
from meta_flow.release_r5.authorize import Authorize
from meta_flow.roadmap_exit import evaluate_release

PROJECT = "meta-flow"
PROJECT_KIND = "meta-flow"
VERSION = CURRENT_RULE_VERSION
COMMIT = "a" * 40
BRANCH_KEY = f"branch:{BRANCH_REF}"
TAG_KEY = f"tag:{TAG_REF}"


def _codes(result: Any) -> set[str]:
    return {reason.code for reason in getattr(result, "reasons", ())}


def _blocking_codes(decision: dict[str, Any]) -> set[str]:
    return {reason.code for reason in decision.get("blocking_reasons", ()) if hasattr(reason, "code")}


def _renders(project_kind: str = PROJECT_KIND) -> dict[tuple[str, str], RenderResult]:
    renders: dict[tuple[str, str], RenderResult] = {}
    for host in HOST_IDS:
        for role in ROLE_IDS:
            result = render(VERSION, role, host, project_kind)
            assert result.ok, result.deny
            renders[(host, role)] = result
    return renders


def _manifest(
    renders: dict[tuple[str, str], RenderResult] | None = None,
) -> RuleManifest:
    return build_rule_manifest(
        project=PROJECT,
        rule_version=VERSION,
        project_kind=PROJECT_KIND,
        renders=renders,
    )


def _distribution(
    manifest: RuleManifest,
    renders: dict[tuple[str, str], RenderResult],
    root: Path,
) -> Path:
    for entry in manifest.entries:
        path = root / entry.file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(renders[(entry.host, entry.role)].file_content, encoding="utf-8")
    write_rule_copies(manifest, _embedded_root(root))
    return root


def _embedded_root(root: Path) -> Path:
    return root.parent / f"{root.name}-embedded"


def _candidate(
    manifest: RuleManifest,
    package: tuple[Any, ...],
    *,
    commit: str = COMMIT,
    build_inputs: str = "build-1",
    deps: str = "deps-1",
    declared_id: Any = True,
    project: str = PROJECT,
    version: str = VERSION,
    branch: str = "main",
    env: str = "local-sim",
    template_manifest_digest: str | None = None,
) -> ReleaseCandidate:
    binding = CandidateBinding(
        project=project,
        version=version,
        branch=branch,
        commit=commit,
        build_inputs_digest=build_inputs,
        dependencies_digest=deps,
        template_manifest_digest=template_manifest_digest or manifest_digest(manifest),
        package_digest=package_digest(package),
        embedded_copies_digest=embedded_copies_digest(package),
        rule_version=manifest.rule_version,
        verification_env=env,
    )
    if declared_id is True:
        declared = binding.candidate_id()
    elif declared_id is False:
        declared = None
    else:
        declared = str(declared_id)
    return ReleaseCandidate(binding=binding, declared_candidate_id=declared, package=tuple(package))


def _authorize_candidate(
    candidate_id: str,
    *,
    expires_at: str | None = None,
    permit_retry: bool = False,
) -> Any:
    grant_overrides: dict[str, Any] = {"permit_retry": permit_retry}
    if expires_at is not None:
        grant_overrides["expires_at"] = expires_at
    request = make_auth_request(project=PROJECT, candidate_id=candidate_id)
    grant = make_grant(project=PROJECT, candidate_id=candidate_id, **grant_overrides)
    state = make_state(project=PROJECT, candidate_id=candidate_id, frozen_candidate_id=candidate_id)
    decision = Authorize(request, grant, state)
    assert decision.allowed, decision.reasons
    return decision


def _base_setup(tmp_path: Path, name: str = "dist") -> tuple[Any, ...]:
    renders = _renders()
    manifest = _manifest(renders)
    root = _distribution(manifest, renders, tmp_path / name)
    package = read_package_entries(
        manifest,
        root,
        embedded_copies_root=_embedded_root(root),
    )
    candidate = _candidate(manifest, package)
    report = CheckCandidate(candidate, manifest, mode="package")
    assert report.status == "pass", report.findings
    return manifest, renders, root, package, candidate, report


def _check_with_content(
    manifest: RuleManifest,
    root: Path,
    replacements: dict[str, str],
) -> tuple[Any, ...]:
    originals: dict[str, str] = {}
    for relative, content in replacements.items():
        path = root / relative
        originals[relative] = path.read_text(encoding="utf-8")
        path.write_text(content, encoding="utf-8")
    try:
        package = read_package_entries(
            manifest,
            root,
            embedded_copies_root=_embedded_root(root),
        )
        candidate = _candidate(manifest, package)
        report = CheckCandidate(candidate, manifest, mode="package")
        return package, candidate, report
    finally:
        for relative, content in originals.items():
            (root / relative).write_text(content, encoding="utf-8")


def _entry(manifest: RuleManifest, host: str, role: str):
    return next(entry for entry in manifest.entries if entry.host == host and entry.role == role)


def _prepare_exit(record: Any) -> tuple[Any, Any, set[str]]:
    world = make_world(project=PROJECT, phase="P4", releases=(record,))
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    return engine, prepared, {blocker.code for blocker in prepared.blockers}


def _close_with_release(record: Any) -> tuple[Any, set[str]]:
    engine, prepared, blockers = _prepare_exit(record)
    assert not blockers & {
        "RELEASE_UNKNOWN",
        "RELEASE_UNVERIFIED",
        "NO_FIRST_RELEASE_PROOF",
        "UNCONTAINED_REMEDIATION",
    }
    inspect = enter_closing(engine, prepared)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    return closed, blockers


def _clock(values: list[datetime]):
    iterator = iter(values)
    last = values[-1]

    def now() -> datetime:
        nonlocal last
        try:
            last = next(iterator)
        except StopIteration:
            pass
        return last

    return now


# -- N1: CheckCandidate from real HostAdapter renders ----------------------
def test_drift(tmp_path):
    manifest, renders, root, package, candidate, report = _base_setup(tmp_path)

    # The default builder calls HostAdapter.render itself and matches explicit renders.
    assert manifest_digest(_manifest()) == manifest_digest(manifest)
    assert len(manifest.entries) == 8
    assert {(entry.host, entry.role) for entry in manifest.entries} == {
        (host, role) for host in HOST_IDS for role in ROLE_IDS
    }
    assert len({entry.file for entry in manifest.entries}) == 8
    for entry in manifest.entries:
        assert entry.version_header == VERSION
        assert entry.rule_ids == ROLE_RULE_IDS[entry.role]
        assert [rule.managed_boundary for rule in entry.rules] == [
            ROLE_RULES[entry.role][rule_id] for rule_id in entry.rule_ids
        ]
        # Canonical HostAdapter entries carry no permission grants.
        assert entry.permissions == ()
    assert len(package) == 8
    assert report.status == "pass" and report.findings == ()
    approval = CandidateApproval(
        candidate_id=report.candidate_id, report_fingerprint=report.fingerprint
    )
    assert approval_valid(approval, candidate, report)

    # Fail-closed builder/render denials.
    with pytest.raises(HostManifestError):
        build_rule_manifest(project=PROJECT, rule_version="", project_kind=PROJECT_KIND)
    denied_render = render(VERSION, "manager", "unknown-host", PROJECT_KIND)
    assert denied_render.ok is False
    with pytest.raises(HostManifestError) as excinfo:
        expected_entry_from_render(denied_render)
    assert excinfo.value.deny is not None

    # Missing actual distribution file is reported from independent disk read.
    worker_claude = _entry(manifest, "claude-code", "worker")
    removed_path = root / worker_claude.file
    removed_backup = removed_path.read_text(encoding="utf-8")
    removed_path.unlink()
    try:
        removed_package = read_package_entries(
            manifest,
            root,
            embedded_copies_root=_embedded_root(root),
        )
        assert len(removed_package) == 7
        removed_report = CheckCandidate(
            _candidate(manifest, removed_package), manifest, mode="package"
        )
    finally:
        removed_path.write_text(removed_backup, encoding="utf-8")
    assert removed_report.status == "deny"
    missing_file = next(
        finding for finding in removed_report.findings if finding.kind == "missing_entry"
    )
    assert (missing_file.role, missing_file.host, missing_file.file) == (
        "worker",
        "claude-code",
        worker_claude.file,
    )

    # 1) Single-end missing rule: Codex worker lacks W2.
    worker_codex = _entry(manifest, "codex", "worker")
    original = (root / worker_codex.file).read_text(encoding="utf-8")
    w2_text = ROLE_RULES["worker"]["W2"]
    mutated = original.replace(f"\n\n{w2_text}", "", 1)
    assert mutated != original
    _, _, missing_report = _check_with_content(manifest, root, {worker_codex.file: mutated})
    assert missing_report.status == "deny"
    missing = next(finding for finding in missing_report.findings if finding.kind == "missing_rule")
    assert (missing.role, missing.host, missing.file, missing.rule_id) == (
        "worker",
        "codex",
        worker_codex.file,
        "W2",
    )
    assert missing_report.entry_status["codex/worker"] == "deny"

    # 2) Common omission: both hosts' designer entries lack D3.
    designer_entries = [entry for entry in manifest.entries if entry.role == "designer"]
    d3_text = ROLE_RULES["designer"]["D3"]
    common_replacements: dict[str, str] = {}
    for entry in designer_entries:
        content = (root / entry.file).read_text(encoding="utf-8")
        mutated = content.replace(f"\n\n{d3_text}", "", 1)
        assert mutated != content
        common_replacements[entry.file] = mutated
    _, _, common_report = _check_with_content(manifest, root, common_replacements)
    assert common_report.status == "deny"
    common_findings = [
        finding
        for finding in common_report.findings
        if finding.kind == "missing_rule" and finding.rule_id == "D3"
    ]
    assert {(finding.host, finding.role, finding.file) for finding in common_findings} == {
        (entry.host, entry.role, entry.file) for entry in designer_entries
    }
    for entry in designer_entries:
        assert common_report.entry_status[f"{entry.host}/{entry.role}"] == "deny"

    # 3) Rule widening: Claude Code manager M1 gains an allow clause.
    manager_claude = _entry(manifest, "claude-code", "manager")
    original = (root / manager_claude.file).read_text(encoding="utf-8")
    m1_text = ROLE_RULES["manager"]["M1"]
    widened = original.replace(
        f"\n\n{m1_text}", f"\n\n{m1_text}允许跨项目读写与同会话切换角色。", 1
    )
    assert widened != original
    _, _, widened_report = _check_with_content(manifest, root, {manager_claude.file: widened})
    assert widened_report.status == "deny"
    widened_finding = next(
        finding
        for finding in widened_report.findings
        if finding.kind == "rule_attribute_diff" and finding.rule_id == "M1"
    )
    assert (widened_finding.role, widened_finding.host, widened_finding.file) == (
        "manager",
        "claude-code",
        manager_claude.file,
    )
    assert widened_finding.field == "managed_boundary"
    assert any(
        finding.kind == "render_mismatch"
        and finding.role == "manager"
        and finding.host == "claude-code"
        for finding in widened_report.findings
    )

    # 4) Old version header: Codex maintainer claims 1.4.0 (not unknown).
    maintainer_codex = _entry(manifest, "codex", "maintainer")
    original = (root / maintainer_codex.file).read_text(encoding="utf-8")
    stale = original.replace(f"rule_version={VERSION}", "rule_version=1.4.0", 1)
    assert stale != original
    _, _, stale_report = _check_with_content(manifest, root, {maintainer_codex.file: stale})
    assert stale_report.status == "deny"
    assert any(
        finding.kind == "stale_version"
        and finding.role == "maintainer"
        and finding.host == "codex"
        and finding.expected == VERSION
        and finding.actual == "1.4.0"
        for finding in stale_report.findings
    )
    assert len(stale_report.expired) == 1
    assert stale_report.expired[0]["role"] == "maintainer"
    assert stale_report.expired[0]["version_header"] == "1.4.0"
    assert stale_report.unknown_versions == ()

    # 5) Missing version header: unknown (not counted as expired).
    manager_codex = _entry(manifest, "codex", "manager")
    no_header = tuple(
        package_entry_from_content(
            renders[("codex", "manager")].entry,
            host="codex",
            role="manager",
            file=manager_codex.file,
        )
        if item.host == "codex" and item.role == "manager"
        else item
        for item in package
    )
    header_report = CheckCandidate(
        _candidate(manifest, no_header), manifest, mode="package"
    )
    assert header_report.status == "deny"
    assert len(header_report.unknown_versions) == 1
    unknown = header_report.unknown_versions[0]
    assert (unknown.role, unknown.host, unknown.file, unknown.reason) == (
        "manager",
        "codex",
        manager_codex.file,
        "missing_version_header",
    )
    assert header_report.expired == ()

    # 6) Extra permission metadata on an actual distribution entry.
    extra_package = read_package_entries(
        manifest,
        root,
        embedded_copies_root=_embedded_root(root),
        permissions={("claude-code", "worker"): ("global:write",)},
    )
    extra_report = CheckCandidate(
        _candidate(manifest, extra_package), manifest, mode="package"
    )
    assert extra_report.status == "deny"
    extra = next(finding for finding in extra_report.findings if finding.kind == "extra_permission")
    assert (extra.role, extra.host, extra.field, extra.actual) == (
        "worker",
        "claude-code",
        "permission",
        "global:write",
    )

    # 7) Candidate self-certification: stale declared id / changed candidate /
    #    candidate binding its own trimmed manifest cannot pass or keep approval.
    swapped = _candidate(
        manifest, package, commit="b" * 40, declared_id=candidate.declared_candidate_id
    )
    swapped_report = CheckCandidate(swapped, manifest, mode="package")
    assert swapped_report.status == "deny"
    assert any(finding.kind == "identity_drift" for finding in swapped_report.findings)
    assert not approval_valid(approval, swapped, swapped_report)

    changed = _candidate(manifest, package, commit="b" * 40)
    changed_report = CheckCandidate(changed, manifest, mode="package")
    assert changed_report.status == "pass"
    assert changed_report.candidate_id != report.candidate_id
    assert not approval_valid(approval, changed, changed_report)

    trimmed = RuleManifest(
        rule_version=manifest.rule_version,
        entries=manifest.entries[:-1],
        project=manifest.project,
    )
    self_certified = _candidate(
        manifest, package, template_manifest_digest=manifest_digest(trimmed)
    )
    self_report = CheckCandidate(self_certified, manifest, mode="package")
    assert self_report.status == "deny"
    mismatch = next(
        finding
        for finding in self_report.findings
        if finding.kind == "binding_mismatch" and finding.field == "template_manifest_digest"
    )
    assert mismatch.expected == manifest_digest(manifest)
    assert mismatch.actual == manifest_digest(trimmed)


# -- N2: Reconcile action binding ------------------------------------------
def test_binding(tmp_path):
    manifest, renders, root, package, candidate, report = _base_setup(tmp_path)
    auth = _authorize_candidate(report.candidate_id)

    # Missing authorization is rejected before any intent or side effect.
    denied_request = make_auth_request(project=PROJECT, candidate_id=report.candidate_id)
    denied_state = make_state(
        project=PROJECT, candidate_id=report.candidate_id, frozen_candidate_id=report.candidate_id
    )
    denied_decision = Authorize(denied_request, None, denied_state)
    denied_port = LocalRefPort(atomic=True)
    denied = Reconcile(denied_port, Journal(tmp_path / "denied.json")).run(
        "op-noauth", denied_decision
    )
    assert denied.status == "denied" and "AUTH_MISSING" in _codes(denied)
    assert denied_port.calls == []
    assert Journal(tmp_path / "denied.json").operation_ids() == ()

    # Complete operation bound to the real candidate id from CheckCandidate.
    journal_path = tmp_path / "binding.json"
    port = LocalRefPort(atomic=True)
    done = Reconcile(
        port, Journal(journal_path), verifier="worker-r5-link-17"
    ).run("op-done", auth, current_candidate_id=report.candidate_id)
    assert done.status == "complete" and done.overall_complete is True
    assert [call[0] for call in port.calls] == ["atomic"]
    persisted = Journal(journal_path).get("op-done")
    assert persisted["authorization"]["candidate_id"] == report.candidate_id
    assert persisted["authorization"]["project"] == PROJECT
    assert persisted["intent"]["mode"] == "atomic"
    assert persisted["status"] == "complete"
    assert persisted["authorization"]["allowed"] is True
    assert persisted["events"][0]["kind"] == "intent"

    # Same request replay does not execute again.
    replay_port = LocalRefPort(refs=port.refs, atomic=True)
    replay = Reconcile(replay_port, Journal(journal_path)).run(
        "op-done", auth, current_candidate_id=report.candidate_id
    )
    assert replay.status == "complete" and replay.replayed is True
    assert replay_port.calls == []

    # Candidate change invalidates the old authorization; same operationId with
    # a new candidate authorization is an intent mismatch and never executes.
    c2 = _candidate(manifest, package, commit="b" * 40, build_inputs="build-2")
    report2 = CheckCandidate(c2, manifest, mode="package")
    assert report2.status == "pass"
    assert report2.candidate_id != report.candidate_id
    stale_port = LocalRefPort(atomic=True)
    stale = Reconcile(stale_port, Journal(tmp_path / "stale.json")).run(
        "op-stale", auth, current_candidate_id=report2.candidate_id
    )
    assert stale.status == "denied" and "CANDIDATE_CHANGED" in _codes(stale)
    assert stale_port.calls == []

    new_auth = _authorize_candidate(report2.candidate_id)
    mismatch_port = LocalRefPort(refs=port.refs, atomic=True)
    mismatch = Reconcile(mismatch_port, Journal(journal_path)).run(
        "op-done", new_auth, current_candidate_id=report2.candidate_id
    )
    assert mismatch.status == "denied" and "OPERATION_MISMATCH" in _codes(mismatch)
    assert mismatch_port.calls == []

    # Unauthorized補步: branch succeeded, tag lacked action authorization.
    partial_journal = tmp_path / "binding-partial.json"
    partial_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    partial = Reconcile(partial_port, Journal(partial_journal)).run("op-partial", auth)
    assert partial.status == "partial"
    assert partial.steps == {BRANCH_KEY: "target", TAG_KEY: "old"}
    branch_receipt = partial.raw_receipts[BRANCH_KEY]
    assert branch_receipt is not None
    auth_no_tag = replace(auth, actions=("publish",))
    resume_port = LocalRefPort(refs=partial_port.refs, atomic=False)
    blocked = Reconcile(resume_port, Journal(partial_journal)).run(
        "op-partial", auth_no_tag
    )
    assert blocked.status == "denied" and "STEP_NOT_AUTHORIZED" in _codes(blocked)
    assert resume_port.calls == []
    partial_record = Journal(partial_journal).get("op-partial")
    assert partial_record["status"] == "partial"
    assert partial_record["authorization"]["actions"] == ["publish", "push", "tag"]
    branch_events = [
        event
        for event in partial_record["events"]
        if event["kind"] == "receipt" and event["data"]["step"] == BRANCH_KEY
    ]
    assert branch_events and branch_events[-1]["data"]["raw"] == branch_receipt

    # Protection requires atomic but the backend cannot: pause, never silently
    # switch to stepwise execution.
    protected_port = LocalRefPort(atomic=False)
    protected = Reconcile(
        protected_port,
        Journal(tmp_path / "protected.json"),
        protection=ProtectionPolicy(require_atomic=True),
    ).run("op-protected", auth)
    assert protected.status == "paused" and "PROTECTION_CONFLICT" in _codes(protected)
    assert protected_port.calls == []


# -- N3: Reconcile facts -> RoadmapExit ------------------------------------
def test_facts(tmp_path):
    manifest, renders, root, package, candidate, report = _base_setup(tmp_path)
    auth = _authorize_candidate(report.candidate_id)

    # Complete + passing candidate report -> published; real exit closes.
    published_journal = tmp_path / "published.json"
    published_port = LocalRefPort(atomic=True)
    published = Reconcile(
        published_port, Journal(published_journal), verifier="worker-r5-link-17"
    ).run("op-published", auth, current_candidate_id=report.candidate_id)
    assert published.status == "complete"
    published_record = release_record_from_reconcile(
        Journal(published_journal),
        "op-published",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert published_record.status == "published" and published_record.verified is True
    assert published_record.manifest_digest == report.manifest_digest
    assert published_record.candidate_id == report.candidate_id
    assert {step.step_id for step in published_record.steps} == {BRANCH_KEY, TAG_KEY}
    assert all(step.status == "done" and step.verified for step in published_record.steps)
    assert published_record.receipts and all(step.receipt for step in published_record.steps)
    published_eval = evaluate_release(published_record)
    assert published_eval["status"] == "resolved"
    assert published_eval["classification"] == "release_published"
    closed, blockers = _close_with_release(published_record)
    assert closed.closed is True
    assert not blockers & {"RELEASE_UNKNOWN", "NO_FIRST_RELEASE_PROOF", "RELEASE_UNVERIFIED"}

    # Missing operation and missing candidate evidence are unknown and block.
    missing_record = release_record_from_reconcile(
        Journal(tmp_path / "empty.json"),
        "op-missing",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert missing_record.status == "unknown" and missing_record.verified is False
    assert "journal_operation_missing" in missing_record.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(missing_record))
    _, _, missing_blockers = _prepare_exit(missing_record)
    assert "RELEASE_UNKNOWN" in missing_blockers

    no_report = release_record_from_reconcile(
        Journal(published_journal), "op-published", version=VERSION, expected_project=PROJECT
    )
    assert no_report.status == "unknown" and no_report.verified is False
    assert "candidate_report_missing" in no_report.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(no_report))

    # Partial success: real stepwise facts stay partial, never published.
    partial_journal = tmp_path / "facts-partial.json"
    partial_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    partial = Reconcile(partial_port, Journal(partial_journal)).run("op-partial", auth)
    assert partial.status == "partial"
    partial_record = release_record_from_reconcile(
        Journal(partial_journal),
        "op-partial",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert partial_record.status == "partial" and partial_record.verified is True
    assert partial_record.manifest_digest == report.manifest_digest
    partial_steps = {step.step_id: step for step in partial_record.steps}
    assert partial_steps[BRANCH_KEY].status == "done"
    assert partial_steps[BRANCH_KEY].verified is True
    assert partial_steps[BRANCH_KEY].receipt
    assert partial_steps[TAG_KEY].status == "failed"
    assert partial_steps[TAG_KEY].verified is True
    assert partial_record.receipts == (partial_steps[BRANCH_KEY].receipt,)
    partial_eval = evaluate_release(partial_record)
    assert partial_eval["status"] == "blocking"
    assert "UNCONTAINED_REMEDIATION" in _blocking_codes(partial_eval)
    _, _, partial_blockers = _prepare_exit(partial_record)
    assert "UNCONTAINED_REMEDIATION" in partial_blockers

    partial_with_owner = release_record_from_reconcile(
        Journal(partial_journal),
        "op-partial",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        remediation_owner="worker-fix",
        remediation_deadline="2027-01-31",
        remediation_evidence=("ev-fix",),
    )
    owner_eval = evaluate_release(partial_with_owner)
    assert owner_eval["status"] == "blocking"
    assert "UNCONTAINED_REMEDIATION" in _blocking_codes(owner_eval)
    _, _, owner_blockers = _prepare_exit(partial_with_owner)
    assert "UNCONTAINED_REMEDIATION" in owner_blockers
    verified_eval = evaluate_release(
        partial_with_owner,
        override={
            "remediation_owner": "worker-fix",
            "remediation_deadline": "2027-01-31",
            "verified_by": "release-manager",
            "verified_at": "2026-12-25T00:00:00+00:00",
            "evidence_refs": ["ev-fix"],
        },
    )
    assert verified_eval["status"] == "resolved"
    assert verified_eval["classification"] == "release_partial"
    assert verified_eval["classification"] != "release_published"

    # Refs reached but other release steps unfinished: persisted other_steps
    # keep the overall facts partial and never become published.
    incomplete_journal = tmp_path / "facts-incomplete.json"
    incomplete_port = LocalRefPort(
        atomic=True, other_steps={"package": "missing", "manifest": "complete"}
    )
    incomplete = Reconcile(incomplete_port, Journal(incomplete_journal)).run(
        "op-incomplete", auth
    )
    assert incomplete.status == "incomplete" and incomplete.overall_complete is False
    persisted_incomplete = Journal(incomplete_journal).get("op-incomplete")
    status_events = [
        event for event in persisted_incomplete["events"] if event["kind"] == "status"
    ]
    assert status_events[-1]["data"]["other_steps"] == {
        "package": "missing",
        "manifest": "complete",
    }
    incomplete_record = release_record_from_reconcile(
        Journal(incomplete_journal),
        "op-incomplete",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert incomplete_record.status == "partial" and incomplete_record.verified is True
    other_steps = {
        step.step_id: step
        for step in incomplete_record.steps
        if step.step_id.startswith("other:")
    }
    assert other_steps["other:package"].status == "failed"
    assert other_steps["other:manifest"].status == "done"
    assert "UNCONTAINED_REMEDIATION" in _blocking_codes(evaluate_release(incomplete_record))
    incomplete_owner = release_record_from_reconcile(
        Journal(incomplete_journal),
        "op-incomplete",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        remediation_owner="worker-fix",
    )
    assert evaluate_release(incomplete_owner)["status"] == "blocking"
    assert evaluate_release(
        incomplete_owner,
        override={
            "remediation_owner": "worker-fix",
            "verified_by": "release-manager",
            "verified_at": "2026-12-25T00:00:00+00:00",
            "evidence_refs": ["ev-fix"],
        },
    )["classification"] == "release_partial"

    # Lost receipt after side effect: verified after loss without fabricating
    # an original receipt (separate verification reference only).
    lost_journal = tmp_path / "facts-lost.json"
    lost_port = LocalRefPort(atomic=True, script=["lost_after_apply"])
    lost = Reconcile(lost_port, Journal(lost_journal)).run("op-lost", auth)
    assert lost.status == "complete" and lost.verified_after_loss is True
    assert lost.raw_receipts == {BRANCH_KEY: None, TAG_KEY: None}
    lost_record = release_record_from_reconcile(
        Journal(lost_journal),
        "op-lost",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert lost_record.status == "published" and lost_record.verified is True
    lost_steps = {step.step_id: step for step in lost_record.steps}
    assert all(step.status == "done" and step.verified for step in lost_steps.values())
    assert all(step.receipt is None for step in lost_steps.values())
    assert lost_record.details["raw_receipts"] == {BRANCH_KEY: None, TAG_KEY: None}
    assert len(lost_record.receipts) == 1
    assert lost_record.receipts[0].startswith("verification:op-lost:")
    verification_events = lost_record.details["verification_events"]
    assert verification_events and verification_events[0]["verified_after_loss"] is True
    assert verification_events[0]["authoritative"] is True
    lost_eval = evaluate_release(lost_record)
    assert lost_eval["status"] == "resolved"
    assert lost_eval["classification"] == "release_published"
    closed_lost, _ = _close_with_release(lost_record)
    assert closed_lost.closed is True

    # Unknown operation: observation unavailable pauses; reopening the same
    # ledger and observing authoritatively completes with only the missing step.
    reopen_journal = tmp_path / "facts-reopen.json"
    seed_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    seed = Reconcile(seed_port, Journal(reopen_journal)).run("op-reopen", auth)
    assert seed.status == "partial"
    unavailable_port = LocalRefPort(refs=seed_port.refs, atomic=False)
    unavailable_port.observe_unavailable = True
    unknown = Reconcile(unavailable_port, Journal(reopen_journal)).run("op-reopen", auth)
    assert unknown.status == "unknown" and unknown.overall_complete is False
    unknown_record = release_record_from_reconcile(
        Journal(reopen_journal),
        "op-reopen",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert unknown_record.status == "unknown" and unknown_record.verified is False
    unknown_eval = evaluate_release(unknown_record)
    assert unknown_eval["status"] == "blocking"
    assert "RELEASE_UNKNOWN" in _blocking_codes(unknown_eval)
    _, _, unknown_blockers = _prepare_exit(unknown_record)
    assert "RELEASE_UNKNOWN" in unknown_blockers

    resume_port = LocalRefPort(refs=seed_port.refs, atomic=False)
    resumed = Reconcile(resume_port, Journal(reopen_journal)).run("op-reopen", auth)
    assert resumed.status == "complete" and resumed.resumed is True
    assert resumed.overall_complete is True
    assert [call[0] for call in resume_port.calls] == ["tag"]
    recovered_record = release_record_from_reconcile(
        Journal(reopen_journal),
        "op-reopen",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert recovered_record.status == "published" and recovered_record.verified is True
    assert evaluate_release(recovered_record)["classification"] == "release_published"
    closed_recovered, _ = _close_with_release(recovered_record)
    assert closed_recovered.closed is True

    # Wrong project / wrong candidate / expired authorization facts stay unknown.
    wrong_project = release_record_from_reconcile(
        Journal(published_journal),
        "op-published",
        version=VERSION,
        candidate_report=report,
        expected_project="other-project",
    )
    assert wrong_project.status == "unknown" and wrong_project.verified is False
    assert "project_mismatch" in wrong_project.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(wrong_project))

    wrong_candidate = release_record_from_reconcile(
        Journal(published_journal),
        "op-published",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id="cand-other",
    )
    assert wrong_candidate.status == "unknown" and wrong_candidate.verified is False
    assert "candidate_mismatch" in wrong_candidate.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(wrong_candidate))

    expired_auth = _authorize_candidate(
        report.candidate_id, expires_at="2026-12-24T12:01:00+00:00"
    )
    expired_journal = tmp_path / "facts-expired.json"
    expired_port = LocalRefPort(atomic=True)
    expired = Reconcile(
        expired_port,
        Journal(expired_journal),
        clock=_clock(
            [
                datetime(2026, 12, 24, 12, 0, 30, tzinfo=UTC),
                datetime(2026, 12, 24, 12, 2, 0, tzinfo=UTC),
            ]
        ),
    ).run("op-expired", expired_auth, current_candidate_id=report.candidate_id)
    assert expired.status == "complete"
    expired_record = release_record_from_reconcile(
        Journal(expired_journal),
        "op-expired",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert expired_record.status == "unknown" and expired_record.verified is False
    assert any(
        "event_after_authorization_expiry" in error
        for error in expired_record.details["validation_errors"]
    )
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(expired_record))

    # Confirmed-not-applied facts are unpublished, never published.
    not_applied_journal = tmp_path / "facts-not-applied.json"
    not_applied_port = LocalRefPort(atomic=True, script=["reject"])
    not_applied = Reconcile(not_applied_port, Journal(not_applied_journal)).run(
        "op-not-applied", auth
    )
    assert not_applied.status == "not_applied"
    unpublished_record = release_record_from_reconcile(
        Journal(not_applied_journal),
        "op-not-applied",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert unpublished_record.status == "unpublished"
    assert unpublished_record.verified is True
    unpublished_eval = evaluate_release(unpublished_record)
    assert unpublished_eval["status"] == "resolved"
    assert unpublished_eval["classification"] == "release_unpublished"
