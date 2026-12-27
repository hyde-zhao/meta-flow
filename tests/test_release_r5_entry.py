"""R5-P3-T023: authoritative TaskFlow submit receipts as release prerequisites
with strict authorization separation (CHG-0045, DESIGN-R5-ENTRY §3.3).

Security-card evidence nodes (roadmap/R5/phases/P3/security/T023-Release.yaml):
- N1 Receipt validity (tamper/withdraw/rework/old-round/closed-expired):
  ``tests/test_release_r5_entry.py::test_stale``
- N2 Candidate binding (project/candidate/artifact/missing bypass):
  ``tests/test_release_r5_entry.py::test_mismatch``
- N3 Independent authorization (no grant/evidence or receipt-as-grant):
  ``tests/test_release_r5_entry.py::test_grant``

All TaskFlow/Authority/StateStore instances are real production services in
isolated temporary directories; only the external Git ref backend uses the
local ``LocalRefPort`` double (no network, install, push or publish action).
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
    default_package,
    make_auth_request,
    make_candidate,
    make_grant,
    make_manifest,
    make_state,
)
from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    make_engine,
    make_world,
)
from test_task_flow_support import evidence as evidence_ref
from test_task_flow_support import (
    make_task,
    manager,
    worker,
    write,
)

from meta_flow.authority import ManualClock, TrustedBinding
from meta_flow.release_r5 import (
    Authorize,
    CheckCandidate,
    FromTaskReceipt,
    Journal,
    PrecheckRelease,
    PrerequisiteRequirement,
    PrerequisiteVerdict,
    Reconcile,
    VerifyPrerequisites,
    release_record_from_reconcile,
)
from meta_flow.release_r5.authorize import AuthorizationGrant
from meta_flow.roadmap_exit import evaluate_release
from meta_flow.task_flow import (
    TaskFlowError,
    TaskSubmitRecord,
    open_production_task_flow,
    read_task_submit_records,
)

PROJECT = "meta-flow"
MACHINE = "machine-a"
WORKER_ID = "worker-r5-entry-23"
SESSION = "sess-23"
SESSION_R2 = "sess-23-r2"
START = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
VERSION = "1.5.0"
BRANCH_KEY = f"branch:{BRANCH_REF}"
TAG_KEY = f"tag:{TAG_REF}"


def _codes(result: Any) -> set[str]:
    return {reason.code for reason in getattr(result, "reasons", ())}


def _blocking_codes(decision: dict[str, Any]) -> set[str]:
    return {
        reason.code
        for reason in decision.get("blocking_reasons", ())
        if hasattr(reason, "code")
    }


def _binding(
    actor_id: str = WORKER_ID,
    session_id: str = SESSION,
    *,
    role: str = "worker",
    host: str = "claude-code",
) -> TrustedBinding:
    return TrustedBinding(
        project_id=PROJECT,
        actor_id=actor_id,
        role=role,
        session_id=session_id,
        host=host,
        machine_id=MACHINE,
    )


def _open_runtime(
    base: Path,
    bindings: list[TrustedBinding] | None = None,
    *,
    clock: ManualClock | None = None,
    initialize_home: bool = True,
):
    project_dir = base / "project"
    protected_dir = base / "protected"
    state_dir = base / "state"
    project_dir.mkdir(parents=True, exist_ok=True)
    protected_dir.mkdir(parents=True, exist_ok=True)
    return open_production_task_flow(
        project_id=PROJECT,
        project_dir=project_dir,
        protected_dir=protected_dir,
        state_dir=state_dir,
        machine_id=MACHINE,
        bindings=bindings or [_binding(), _binding(session_id=SESSION_R2)],
        clock=clock or ManualClock(START),
        initialize_home=initialize_home,
        default_ttl_seconds=300.0,
    )


def _task(task_id: str, *, with_review: bool = True):
    return make_task(
        task_id,
        project=PROJECT,
        with_review=with_review,
        allowed_paths=("src/a/**",),
        scope_paths=("src/a/**",),
    )


def _submit_real(
    base: Path,
    *,
    task_id: str = "t1",
    with_review: bool = True,
    evidence_id: str = "ev-1",
    evidence_digest: str = "ev-digest-1",
    file_path: str = "src/a/mod.py",
    file_digest: str = "d1",
    previous_digest: str | None = "d0",
    request_id: str = "submit-1",
    clock: ManualClock | None = None,
):
    clock = clock or ManualClock(START)
    bindings = [_binding(), _binding(session_id=SESSION_R2)]
    runtime = _open_runtime(base, bindings, clock=clock)
    runtime.flow.register(_task(task_id, with_review=with_review))
    lease = runtime.lease_port.acquire(
        (PROJECT, task_id),
        stage="S1",
        round=0,
        owner=WORKER_ID,
        owner_role="worker",
        scope_digest="",
        host="claude-code",
        session_id=SESSION,
        expected_rev=0,
        now=clock.now(),
    )
    receipt = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, task_id).rev,
        [],
        [evidence_ref(evidence_id, evidence_digest, 16)],
        files=[
            write(
                file_path,
                digest=file_digest,
                previous_digest=previous_digest,
            )
        ],
        request_id=request_id,
        actor=worker(PROJECT, WORKER_ID, SESSION),
        now=clock.now(),
    )
    assert receipt.status == "submitted"
    records = runtime.flow.task_submit_records(PROJECT, task_id)
    assert len(records) == 1
    record = records[0]
    assert record.receipt_id == receipt.submission.submission_id
    assert record.receipt_state == "valid", record.receipt_state_detail
    return runtime, clock, receipt, record


def _candidate_report(
    *,
    project: str = PROJECT,
    version: str = VERSION,
    commit: str = "a" * 40,
):
    manifest = make_manifest(project=project, version=version)
    candidate = make_candidate(
        manifest,
        default_package(version),
        project=project,
        version=version,
        commit=commit,
    )
    report = CheckCandidate(candidate, manifest, mode="package")
    assert report.status == "pass", report.findings
    return manifest, candidate, report


def _requirement(
    record: TaskSubmitRecord,
    report: Any,
    *,
    req_id: str = "req-1",
    project: str = PROJECT,
    version: str = VERSION,
    round_no: int | None = 0,
    artifact_digest: str | None = None,
) -> PrerequisiteRequirement:
    return PrerequisiteRequirement(
        requirement_id=req_id,
        task_id=record.task_id,
        stage=record.stage,
        round=round_no,
        project_id=project,
        version=version,
        candidate_id=report.candidate_id,
        artifact_digest=(
            record.artifact_digest if artifact_digest is None else artifact_digest
        ),
    )


def _auth_decision(candidate_id: str, **grant_overrides: Any):
    """Build an independent user authorization decision (no prerequisites)."""
    request = make_auth_request(project=PROJECT, candidate_id=candidate_id)
    grant = make_grant(project=PROJECT, candidate_id=candidate_id, **grant_overrides)
    state = make_state(
        project=PROJECT, candidate_id=candidate_id, frozen_candidate_id=candidate_id
    )
    decision = Authorize(request, grant, state)
    assert decision.allowed, decision.reasons
    return decision


def _precheck_ok(record: TaskSubmitRecord):
    manifest, candidate, report = _candidate_report()
    requirement = _requirement(record, report)
    precheck = PrecheckRelease(
        candidate=candidate,
        candidate_report=report,
        requirements=[requirement],
        records=[record],
    )
    assert precheck.ok, precheck.reasons
    assert precheck.verdict.ok
    return candidate, report, requirement, precheck


# -- A1/A2/A3 positive path ------------------------------------------------
def test_positive(tmp_path):
    runtime, clock, receipt, record = _submit_real(tmp_path / "positive")
    try:
        # A1: authoritative record fields come from the real service and
        # durable persistence read-back.
        assert record.project_id == PROJECT
        assert record.task_id == "t1"
        assert record.stage == "S1" and record.round == 0
        assert record.current_round == 0 and record.current_stage == "S2"
        assert record.owner == WORKER_ID
        assert record.owner_role == "worker"
        assert record.session_id == SESSION
        assert record.host == "claude-code"
        assert record.lease_fence >= 1
        assert record.revision == receipt.submission.revision
        assert record.task_revision >= record.revision
        assert record.scope_digest
        assert record.artifact_digest.startswith("sha256:")
        assert record.evidence_refs == ("ev-1",)
        assert record.evidence_digests == (("ev-1", "ev-digest-1"),)
        assert record.file_digests == (("src/a/mod.py", "d1"),)
        assert record.submitted_at
        assert record.operation_id.startswith("Submit:")
        assert record.request_digest
        assert record.source_digest_valid() is True

        candidate, report, requirement, precheck = _precheck_ok(record)
        assert precheck.candidate_id == report.candidate_id
        assert precheck.project == PROJECT
        assert precheck.version == VERSION
        assert precheck.evidence == precheck.verdict.evidence
        item = precheck.evidence[0]
        assert item.matched is True
        assert item.receipt_id == record.receipt_id
        assert item.source_digest == record.source_digest
        assert item.project_id == PROJECT
        assert item.candidate_id == report.candidate_id
        assert item.version == VERSION
        assert item.task_id == "t1"
        assert item.stage == "S1"
        assert item.round_no == 0
        assert item.receipt_state == "valid"
        assert item.artifact_digest == record.artifact_digest

        direct = FromTaskReceipt(record, requirement, candidate=candidate)
        assert direct.matched is True
        assert direct.evidence_id == item.evidence_id
        verdict = VerifyPrerequisites(
            [direct],
            candidate_id=report.candidate_id,
            requirements=[requirement],
            candidate_report=report,
            candidate_binding=candidate,
        )
        assert verdict.ok is True
        assert verdict.missing == () and verdict.mismatch == () and verdict.stale == ()

        # A2/N3: prerequisite verdict cannot replace the independent user grant.
        request = make_auth_request(project=PROJECT, candidate_id=report.candidate_id)
        grant = make_grant(project=PROJECT, candidate_id=report.candidate_id)
        state = make_state(
            project=PROJECT,
            candidate_id=report.candidate_id,
            frozen_candidate_id=report.candidate_id,
        )
        no_grant = Authorize(
            request,
            None,
            state,
            prerequisites=precheck.verdict,
            require_prerequisites=True,
        )
        assert no_grant.allowed is False
        assert "AUTH_MISSING" in _codes(no_grant)

        decision = Authorize(
            request,
            grant,
            state,
            prerequisites=precheck.verdict,
            require_prerequisites=True,
        )
        assert decision.allowed is True, decision.reasons
        assert decision.grant_id == "grant-1"

        journal_path = tmp_path / "positive" / "journal.json"
        port = LocalRefPort(atomic=True)
        result = Reconcile(port, Journal(journal_path), verifier=WORKER_ID).run(
            "op-positive",
            decision,
            current_candidate_id=report.candidate_id,
            prerequisites=precheck.verdict,
        )
        assert result.status == "complete" and result.overall_complete is True
        assert [call[0] for call in port.calls] == ["atomic"]

        persisted = Journal(journal_path).get("op-positive")
        assert persisted is not None
        assert persisted["authorization"]["grant_id"] == "grant-1"
        assert persisted["prerequisite_evidence_ids"] == [item.evidence_id]
        assert persisted["intent"]["prerequisite_evidence_ids"] == [item.evidence_id]
        assert persisted["intent"]["prerequisites"]["evidence_ids"] == [item.evidence_id]
        assert persisted["intent"]["prerequisites"]["receipt_ids"] == [record.receipt_id]
        assert persisted["intent"]["prerequisites"]["ok"] is True
        assert persisted["authorization"]["grant_id"] != item.evidence_id

        # Replay with the same prerequisite verdict remains idempotent.
        replay_port = LocalRefPort(refs=port.refs, atomic=True)
        replay = Reconcile(replay_port, Journal(journal_path)).run(
            "op-positive",
            decision,
            current_candidate_id=report.candidate_id,
            prerequisites=precheck.verdict,
        )
        assert replay.replayed is True and replay.status == "complete"
        assert replay_port.calls == []

        # Reopen without evidence cannot bypass the recorded prerequisite gate.
        bypass_port = LocalRefPort(refs=port.refs, atomic=True)
        bypass = Reconcile(bypass_port, Journal(journal_path)).run(
            "op-positive",
            decision,
            current_candidate_id=report.candidate_id,
        )
        assert bypass.status == "denied"
        assert "EVIDENCE_MISSING" in _codes(bypass)
        assert bypass_port.calls == []

        # Release→Exit facts carry evidence ids and authorization id separately.
        release_record = release_record_from_reconcile(
            Journal(journal_path),
            "op-positive",
            version=VERSION,
            candidate_report=report,
            expected_project=PROJECT,
            expected_candidate_id=report.candidate_id,
        )
        assert release_record.status == "published"
        assert release_record.verified is True
        assert release_record.details["prerequisite_evidence_ids"] == [item.evidence_id]
        assert release_record.details["authorization_id"] == "grant-1"
        assert "release-r5:authorization:grant-1" in release_record.evidence_refs
        assert f"release-r5:prerequisite:{item.evidence_id}" in release_record.evidence_refs
        evaluation = evaluate_release(release_record)
        assert evaluation["classification"] == "release_published"
        assert evaluation["status"] == "resolved"

        world = make_world(project=PROJECT, phase="P4", releases=(release_record,))
        engine = make_engine(world, authorized_user="alice")
        prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
        blockers = {blocker.code for blocker in prepared.blockers}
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
        assert closed.closed is True
        assert clock.now() == START
    finally:
        runtime.state_store.close()


# -- N1: receipt validity (tamper / withdraw / rework / old round / closed) --
def test_stale(tmp_path):
    # 1) Tampered record (fields changed after authoritative export).
    runtime, clock, receipt, record = _submit_real(tmp_path / "stale-tamper")
    try:
        manifest, candidate, report = _candidate_report()
        requirement = _requirement(record, report)
        tampered = replace(record, owner="other-worker")
        assert tampered.source_digest_valid() is False
        item = FromTaskReceipt(tampered, requirement, candidate=candidate)
        assert item.matched is False
        assert "source_digest_mismatch" in item.mismatch
        # Artifact digest tampering is also detected by the source digest.
        artifact_tampered = replace(record, artifact_digest="sha256:" + "0" * 64)
        item2 = FromTaskReceipt(artifact_tampered, requirement, candidate=candidate)
        assert item2.matched is False
        assert "source_digest_mismatch" in item2.mismatch

        # 2) Withdrawn submission invalidates the receipt after re-export.
        assert receipt.submission is not None
        withdrawn = runtime.flow.Withdraw(
            receipt.submission.submission_id,
            expected_rev=runtime.flow.task(PROJECT, "t1").rev,
            actor=worker(PROJECT, WORKER_ID, SESSION),
            request_id="withdraw-1",
            reason="superseded before release",
            now=clock.now(),
        )
        assert withdrawn.status == "withdrawn"
        refreshed = read_task_submit_records(
            runtime.state_store, PROJECT, task_id="t1"
        )
        assert len(refreshed) == 1
        assert refreshed[0].receipt_state == "withdrawn"
        assert refreshed[0].source_digest_valid() is True
        withdrawn_item = FromTaskReceipt(
            refreshed[0], requirement, candidate=candidate
        )
        assert withdrawn_item.matched is False
        assert "receipt_state_withdrawn" in withdrawn_item.stale
        precheck = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[requirement],
            records=[refreshed[0]],
        )
        assert precheck.ok is False
        assert any("withdrawn" in code for code in precheck.stale)
    finally:
        runtime.state_store.close()

    # 3) Rework opens a new round: the old-round receipt is invalid.
    rework_base = tmp_path / "stale-rework"
    runtime2, clock2, receipt2, record2 = _submit_real(rework_base, task_id="t-rew")
    try:
        manifest, candidate, report = _candidate_report()
        requirement = _requirement(record2, report)
        before = runtime2.flow.task(PROJECT, "t-rew")
        rework = runtime2.flow.Resolve(
            before.rev,
            "rework",
            "negative matrix missing",
            remaining=["add negative matrix tests"],
            task_key=(PROJECT, "t-rew"),
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            request_id="rework-1",
            new_session_id=SESSION_R2,
            now=clock2.now(),
        )
        assert rework.status == "rework"
        assert rework.lease is not None and rework.lease.round == 1
        refreshed = read_task_submit_records(
            runtime2.state_store, PROJECT, task_id="t-rew"
        )
        assert refreshed[0].receipt_state in {"reworked", "stale_round"}
        assert refreshed[0].current_round == 1
        assert refreshed[0].round == 0
        reworked_item = FromTaskReceipt(
            refreshed[0], requirement, candidate=candidate
        )
        assert reworked_item.matched is False
        assert any(
            code.startswith("receipt_state_") for code in reworked_item.stale
        )
        assert "round_not_current" in reworked_item.stale
        # Old-round requirement also mismatches a new round receipt.
        stale_round_req = replace(requirement, round=0)
        assert stale_round_req.round == 0

        # Prompt/candidate auth without prerequisites would pass; with the
        # stale evidence verdict the release gates deny with zero calls.
        verdict = VerifyPrerequisites(
            [reworked_item],
            candidate_id=report.candidate_id,
            requirements=[requirement],
            candidate_report=report,
            candidate_binding=candidate,
        )
        assert verdict.ok is False
        assert verdict.stale
        decision = _auth_decision(report.candidate_id)
        denied_port = LocalRefPort(atomic=True)
        denied = Reconcile(denied_port, Journal(tmp_path / "stale-rework" / "j.json")).run(
            "op-rework-stale",
            decision,
            current_candidate_id=report.candidate_id,
            prerequisites=verdict,
            require_prerequisites=True,
        )
        assert denied.status == "denied"
        assert "EVIDENCE_MISMATCH" in _codes(denied)
        assert denied_port.calls == []
        assert Journal(tmp_path / "stale-rework" / "j.json").operation_ids() == ()
        runtime2.lease_port.revoke(rework.lease, reason="cleanup", now=clock2.now())
    finally:
        runtime2.state_store.close()

    # 4) Task closed with final rejection (unaccepted) invalidates the receipt.
    runtime3, clock3, receipt3, record3 = _submit_real(
        tmp_path / "stale-closed", task_id="t-closed", with_review=False
    )
    try:
        manifest, candidate, report = _candidate_report()
        requirement = _requirement(record3, report)
        before = runtime3.flow.task(PROJECT, "t-closed")
        rejected = runtime3.flow.Resolve(
            before.rev,
            "final_reject",
            "verified duplicate proposal; no commitment abandoned",
            formal_disposition=True,
            task_key=(PROJECT, "t-closed"),
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            now=clock3.now(),
        )
        assert rejected.closed is True
        refreshed = read_task_submit_records(
            runtime3.state_store, PROJECT, task_id="t-closed"
        )
        assert refreshed[0].receipt_state == "closed_unaccepted"
        item = FromTaskReceipt(refreshed[0], requirement, candidate=candidate)
        assert item.matched is False
        assert "receipt_state_closed_unaccepted" in item.stale
        # Requirement pointing to a future/other round also rejects.
        future_req = replace(requirement, round=1)
        round_item = FromTaskReceipt(refreshed[0], future_req, candidate=candidate)
        assert round_item.matched is False
        assert "round_mismatch" in round_item.mismatch
    finally:
        runtime3.state_store.close()

    # 5) Withdraw + same-round resubmit: the old withdrawn receipt is rejected
    # while the unique current valid receipt passes the controlled precheck.
    runtime4, clock4, receipt4, record4 = _submit_real(
        tmp_path / "stale-resubmit", task_id="t-resubmit"
    )
    try:
        manifest, candidate, report = _candidate_report()
        old_requirement = _requirement(record4, report)
        before_withdraw = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[old_requirement],
            records=[record4],
        )
        assert before_withdraw.ok is True
        assert receipt4.submission is not None
        withdrawn = runtime4.flow.Withdraw(
            receipt4.submission.submission_id,
            expected_rev=runtime4.flow.task(PROJECT, "t-resubmit").rev,
            actor=worker(PROJECT, WORKER_ID, SESSION),
            request_id="withdraw-resubmit",
            reason="fix evidence before release",
            now=clock4.now(),
        )
        assert withdrawn.status == "withdrawn"
        assert withdrawn.lease is not None and withdrawn.lease.round == 0
        after_withdraw = read_task_submit_records(
            runtime4.state_store, PROJECT, task_id="t-resubmit"
        )
        assert len(after_withdraw) == 1
        assert after_withdraw[0].receipt_state == "withdrawn"
        # Without a current valid receipt the controlled precheck fails.
        withdraw_only = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[old_requirement],
            records=after_withdraw,
        )
        assert withdraw_only.ok is False
        assert any("withdrawn" in code for code in withdraw_only.stale)
        clock4.advance(5.0)
        task_now = runtime4.flow.task(PROJECT, "t-resubmit")
        again = runtime4.flow.Submit(
            withdrawn.lease,
            task_now.rev,
            [],
            [evidence_ref("ev-resubmit", "ev-resubmit-digest", 24)],
            files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
            request_id="submit-resubmit",
            actor=worker(PROJECT, WORKER_ID, SESSION),
            now=clock4.now(),
        )
        assert again.status == "submitted" and again.submission is not None
        history = read_task_submit_records(
            runtime4.state_store, PROJECT, task_id="t-resubmit"
        )
        assert len(history) == 2
        old_record = next(
            item
            for item in history
            if item.receipt_id == receipt4.submission.submission_id
        )
        new_record = next(
            item
            for item in history
            if item.receipt_id == again.submission.submission_id
        )
        assert old_record.receipt_state == "withdrawn"
        assert new_record.receipt_state == "valid", new_record.receipt_state_detail
        assert new_record.source_digest_valid() is True
        assert [item.receipt_state for item in history] == ["withdrawn", "valid"]
        new_requirement = _requirement(new_record, report)
        # Old withdrawn receipt alone is rejected, even with the new requirement.
        for old_requirement_check in (old_requirement, new_requirement):
            old_only = PrecheckRelease(
                candidate=candidate,
                candidate_report=report,
                requirements=[old_requirement_check],
                records=[old_record],
            )
            assert old_only.ok is False
            assert any("withdrawn" in code for code in old_only.stale)
        # Full history (old withdrawn + new valid) selects the unique valid
        # receipt; the naive first-match selection (old) would have failed.
        full_history = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[new_requirement],
            records=history,
        )
        assert full_history.ok is True, full_history.reasons
        assert [item.receipt_id for item in full_history.evidence] == [
            new_record.receipt_id
        ]
        assert full_history.verdict.ok is True
        new_only = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[new_requirement],
            records=[new_record],
        )
        assert new_only.ok is True
        # Multiple current-valid matches remain ambiguous and fail closed.
        duplicate_valid = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[new_requirement],
            records=[new_record, new_record],
        )
        assert duplicate_valid.ok is False
        assert any("ambiguous_receipt" in code for code in duplicate_valid.mismatch)
        # Missing/empty/forged receipt history stays fail-closed as well.
        assert (
            PrecheckRelease(
                candidate=candidate,
                candidate_report=report,
                requirements=[new_requirement],
                records=[],
            ).ok
            is False
        )
        failed_submit = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[new_requirement],
            records=[None],
        )
        assert failed_submit.ok is False
        assert any("receipt_missing" in code for code in failed_submit.missing)
        forged_dict = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[new_requirement],
            records=[new_record.to_dict()],
        )
        assert forged_dict.ok is False
        assert "record_type_invalid" in forged_dict.mismatch
        # A stale requirement tied to the withdrawn artifact cannot ride on
        # the full history: only the current valid record is selected.
        stale_artifact_requirement = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[old_requirement],
            records=history,
        )
        assert stale_artifact_requirement.ok is False
        assert any(
            "artifact_digest_mismatch" in code
            for code in stale_artifact_requirement.mismatch
        )
    finally:
        runtime4.state_store.close()


# -- N2: candidate binding (project / candidate / artifact / missing bypass) --
def test_mismatch(tmp_path):
    runtime, clock, receipt, record = _submit_real(tmp_path / "mismatch")
    try:
        manifest, candidate, report = _candidate_report()
        requirement = _requirement(record, report)
        item = FromTaskReceipt(record, requirement, candidate=candidate)
        assert item.matched is True
        base_verdict = VerifyPrerequisites(
            [item],
            candidate_id=report.candidate_id,
            requirements=[requirement],
            candidate_report=report,
            candidate_binding=candidate,
        )
        assert base_verdict.ok is True

        # Wrong project in requirement / candidate report.
        wrong_project_req = replace(requirement, project_id="other-project")
        wrong_project_item = FromTaskReceipt(
            record, wrong_project_req, candidate=candidate
        )
        assert wrong_project_item.matched is False
        assert "project_mismatch" in wrong_project_item.mismatch
        assert (
            PrecheckRelease(
                candidate=candidate,
                candidate_report=report,
                requirements=[wrong_project_req],
                records=[record],
            ).ok
            is False
        )

        # Wrong candidate: old evidence verified against a new candidate id.
        other_manifest, other_candidate, other_report = _candidate_report(
            commit="b" * 40
        )
        assert other_report.candidate_id != report.candidate_id
        changed_verdict = VerifyPrerequisites(
            [item],
            candidate_id=other_report.candidate_id,
            requirements=[requirement],
            candidate_report=other_report,
            candidate_binding=other_candidate,
        )
        assert changed_verdict.ok is False
        assert changed_verdict.stale
        assert any("candidate" in code for code in changed_verdict.stale)
        # Requirement pinned to another candidate than the supplied binding.
        other_req = replace(requirement, candidate_id=other_report.candidate_id)
        candidate_mismatch_item = FromTaskReceipt(
            record, other_req, candidate=candidate
        )
        assert candidate_mismatch_item.matched is False
        assert "candidate_mismatch" in candidate_mismatch_item.mismatch

        # Wrong artifact digest.
        wrong_artifact_req = replace(
            requirement, artifact_digest="sha256:" + "f" * 64
        )
        wrong_artifact_item = FromTaskReceipt(
            record, wrong_artifact_req, candidate=candidate
        )
        assert wrong_artifact_item.matched is False
        assert "artifact_digest_mismatch" in wrong_artifact_item.mismatch
        assert (
            PrecheckRelease(
                candidate=candidate,
                candidate_report=report,
                requirements=[wrong_artifact_req],
                records=[record],
            ).ok
            is False
        )

        # Candidate report must bind the same candidate and package digest.
        wrong_report = replace(report, package_digest="sha256:" + "e" * 64)
        report_check = PrecheckRelease(
            candidate=candidate,
            candidate_report=wrong_report,
            requirements=[requirement],
            records=[record],
        )
        assert report_check.ok is False
        assert "candidate_report_package_mismatch" in report_check.mismatch
        other_report_check = PrecheckRelease(
            candidate=candidate,
            candidate_report=other_report,
            requirements=[requirement],
            records=[record],
        )
        assert other_report_check.ok is False
        assert other_report_check.stale or other_report_check.mismatch

        # Missing evidence / omitted inputs cannot bypass fail-closed checks.
        missing_receipt = FromTaskReceipt(None, requirement, candidate=candidate)
        assert missing_receipt.matched is False
        assert "receipt_missing" in missing_receipt.missing
        for bad_evidence in (None, [], ()):  # type: ignore[assignment]
            missing_verdict = VerifyPrerequisites(
                bad_evidence,
                candidate_id=report.candidate_id,
                requirements=[requirement],
            )
            assert missing_verdict.ok is False
            assert missing_verdict.missing
        empty_requirements = VerifyPrerequisites(
            [item], candidate_id=report.candidate_id, requirements=[]
        )
        assert empty_requirements.ok is False
        assert "requirements_missing" in empty_requirements.missing
        no_requirements = VerifyPrerequisites(
            [item], candidate_id=report.candidate_id, requirements=None
        )
        assert no_requirements.ok is False

        omitted_records = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[requirement],
            records=None,
        )
        assert omitted_records.ok is False
        assert "records_missing" in omitted_records.missing
        empty_records = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[requirement],
            records=[],
        )
        assert empty_records.ok is False
        missing_report = PrecheckRelease(
            candidate=candidate,
            candidate_report=None,
            requirements=[requirement],
            records=[record],
        )
        assert missing_report.ok is False
        assert "candidate_report_missing" in missing_report.missing
        no_requirements_precheck = PrecheckRelease(
            candidate=candidate,
            candidate_report=report,
            requirements=[],
            records=[record],
        )
        assert no_requirements_precheck.ok is False
        assert "requirements_missing" in no_requirements_precheck.missing
        no_candidate = PrecheckRelease(
            candidate=None,
            candidate_report=report,
            requirements=[requirement],
            records=[record],
        )
        assert no_candidate.ok is False
        assert "candidate_missing" in no_candidate.missing

        # Reconcile controlled gate: omitting prerequisites is rejected with
        # zero backend calls; no journal intent is registered.
        decision = _auth_decision(report.candidate_id)
        bypass_journal = tmp_path / "mismatch" / "bypass.json"
        bypass_port = LocalRefPort(atomic=True)
        denied = Reconcile(bypass_port, Journal(bypass_journal)).run(
            "op-bypass",
            decision,
            current_candidate_id=report.candidate_id,
            require_prerequisites=True,
        )
        assert denied.status == "denied"
        assert "EVIDENCE_MISSING" in _codes(denied)
        assert bypass_port.calls == []
        assert Journal(bypass_journal).operation_ids() == ()
        # Passing a mismatched verdict is also denied with zero calls.
        mismatch_port = LocalRefPort(atomic=True)
        denied2 = Reconcile(mismatch_port, Journal(bypass_journal)).run(
            "op-mismatch",
            decision,
            current_candidate_id=report.candidate_id,
            prerequisites=changed_verdict,
            require_prerequisites=True,
        )
        assert denied2.status == "denied"
        assert mismatch_port.calls == []
        assert Journal(bypass_journal).operation_ids() == ()

        # F1: an ok=True verdict with empty/malformed evidence or missing
        # requirements/fields must fail closed at the shared gate; a forged
        # PrerequisiteVerdict can never authorize or execute a release.
        forged_verdicts = {
            "empty_evidence": PrerequisiteVerdict(
                ok=True, candidate_id=report.candidate_id
            ),
            "empty_evidence_with_requirements": PrerequisiteVerdict(
                ok=True,
                candidate_id=report.candidate_id,
                version=VERSION,
                requirements=("req-1",),
            ),
            "empty_requirements": replace(base_verdict, requirements=()),
            "matched_false": replace(
                base_verdict, evidence=(replace(item, matched=False),)
            ),
            "withdrawn_state": replace(
                base_verdict, evidence=(replace(item, receipt_state="withdrawn"),)
            ),
            "missing_source_digest": replace(
                base_verdict, evidence=(replace(item, source_digest=""),)
            ),
            "missing_receipt_id": replace(
                base_verdict, evidence=(replace(item, receipt_id=""),)
            ),
            "missing_artifact_digest": replace(
                base_verdict, evidence=(replace(item, artifact_digest=""),)
            ),
            "wrong_project": replace(
                base_verdict,
                evidence=(replace(item, project_id="other-project"),),
            ),
            "wrong_candidate": replace(
                base_verdict,
                evidence=(replace(item, candidate_id="cand-other"),),
            ),
            "wrong_requirement": replace(
                base_verdict,
                evidence=(replace(item, requirement_id="req-other"),),
            ),
            "duplicate_evidence": replace(base_verdict, evidence=(item, item)),
            "nonempty_verdict_missing": replace(
                base_verdict, missing=("req-1",)
            ),
            "empty_version": replace(base_verdict, version=""),
            "version_mismatch": replace(
                base_verdict, evidence=(replace(item, version="1.4.0"),)
            ),
        }
        request = make_auth_request(project=PROJECT, candidate_id=report.candidate_id)
        grant = make_grant(project=PROJECT, candidate_id=report.candidate_id)
        state = make_state(
            project=PROJECT,
            candidate_id=report.candidate_id,
            frozen_candidate_id=report.candidate_id,
        )
        allowed_codes = {
            "EVIDENCE_MISSING",
            "EVIDENCE_MISMATCH",
            "CANDIDATE_CHANGED",
        }
        for name, forged in forged_verdicts.items():
            denied_auth = Authorize(
                request,
                grant,
                state,
                prerequisites=forged,
                require_prerequisites=True,
            )
            assert denied_auth.allowed is False, name
            assert _codes(denied_auth) & allowed_codes, name
            forged_port = LocalRefPort(atomic=True)
            forged_journal = tmp_path / "mismatch" / f"forged-{name}.json"
            denied_run = Reconcile(forged_port, Journal(forged_journal)).run(
                f"op-forged-{name}",
                _auth_decision(report.candidate_id),
                current_candidate_id=report.candidate_id,
                prerequisites=forged,
                require_prerequisites=True,
            )
            assert denied_run.status == "denied", name
            assert _codes(denied_run) & allowed_codes, name
            assert forged_port.calls == [], name
            assert Journal(forged_journal).operation_ids() == (), name
        # Even without require_prerequisites, passing a forged verdict is
        # denied (only omitting the parameter entirely keeps legacy behavior).
        denied_optional = Authorize(
            request,
            grant,
            state,
            prerequisites=forged_verdicts["empty_evidence"],
            require_prerequisites=False,
        )
        assert denied_optional.allowed is False
        # Hardened VerifyPrerequisites also rejects stripped evidence/fields.
        for stripped in (
            replace(item, receipt_id="", artifact_digest="", submitted_at=""),
            replace(item, requirement_id=""),
        ):
            stripped_verdict = VerifyPrerequisites(
                [stripped],
                candidate_id=report.candidate_id,
                requirements=[requirement],
                candidate_report=report,
                candidate_binding=candidate,
            )
            assert stripped_verdict.ok is False
        missing_artifact_req = replace(requirement, artifact_digest=None)
        no_artifact_verdict = VerifyPrerequisites(
            [item],
            candidate_id=report.candidate_id,
            requirements=[missing_artifact_req],
            candidate_report=report,
            candidate_binding=candidate,
        )
        assert no_artifact_verdict.ok is False
        # Control: the genuine verdict still passes with a valid grant.
        genuine = Authorize(
            request,
            grant,
            state,
            prerequisites=base_verdict,
            require_prerequisites=True,
        )
        assert genuine.allowed is True, genuine.reasons
    finally:
        runtime.state_store.close()


# -- N3: independent user authorization -------------------------------------
def test_grant(tmp_path):
    runtime, clock, receipt, record = _submit_real(tmp_path / "grant")
    try:
        candidate, report, requirement, precheck = _precheck_ok(record)
        verdict = precheck.verdict
        request = make_auth_request(project=PROJECT, candidate_id=report.candidate_id)
        state = make_state(
            project=PROJECT,
            candidate_id=report.candidate_id,
            frozen_candidate_id=report.candidate_id,
        )

        # No user grant: deny even when prerequisite evidence is complete.
        no_grant = Authorize(
            request,
            None,
            state,
            prerequisites=verdict,
            require_prerequisites=True,
        )
        assert no_grant.allowed is False
        assert "AUTH_MISSING" in _codes(no_grant)
        denied_port = LocalRefPort(atomic=True)
        denied = Reconcile(
            denied_port, Journal(tmp_path / "grant" / "no-grant.json")
        ).run("op-no-grant", no_grant, prerequisites=verdict)
        assert denied.status == "denied"
        assert "AUTH_MISSING" in _codes(denied)
        assert denied_port.calls == []
        assert Journal(tmp_path / "grant" / "no-grant.json").operation_ids() == ()
        # No grant and no evidence: still AUTH_MISSING (no receipt-derived grant).
        no_grant_no_evidence = Authorize(
            request, None, state, require_prerequisites=True
        )
        assert no_grant_no_evidence.allowed is False
        assert "AUTH_MISSING" in _codes(no_grant_no_evidence)

        grant = make_grant(project=PROJECT, candidate_id=report.candidate_id)
        # Valid grant but missing/invalid prerequisite evidence is denied.
        missing_evidence = Authorize(
            request, grant, state, require_prerequisites=True
        )
        assert missing_evidence.allowed is False
        assert "EVIDENCE_MISSING" in _codes(missing_evidence)

        bad_verdict = VerifyPrerequisites(
            [],
            candidate_id=report.candidate_id,
            requirements=[requirement],
        )
        assert bad_verdict.ok is False
        missing_verdict_decision = Authorize(
            request,
            grant,
            state,
            prerequisites=bad_verdict,
            require_prerequisites=True,
        )
        assert missing_verdict_decision.allowed is False
        assert "EVIDENCE_MISSING" in _codes(missing_verdict_decision)

        # F1/N3: a forged PrerequisiteVerdict(ok=True, evidence=()) cannot
        # substitute for validated evidence or user authorization.
        forged_empty_verdict = PrerequisiteVerdict(
            ok=True, candidate_id=report.candidate_id
        )
        forged_auth = Authorize(
            request,
            grant,
            state,
            prerequisites=forged_empty_verdict,
            require_prerequisites=True,
        )
        assert forged_auth.allowed is False
        assert "EVIDENCE_MISSING" in _codes(forged_auth)
        forged_port = LocalRefPort(atomic=True)
        forged_journal = tmp_path / "grant" / "forged-empty.json"
        forged_run = Reconcile(forged_port, Journal(forged_journal)).run(
            "op-forged-empty",
            _auth_decision(report.candidate_id),
            current_candidate_id=report.candidate_id,
            prerequisites=forged_empty_verdict,
            require_prerequisites=True,
        )
        assert forged_run.status == "denied"
        assert "EVIDENCE_MISSING" in _codes(forged_run)
        assert forged_port.calls == []
        assert Journal(forged_journal).operation_ids() == ()

        other_manifest, other_candidate, other_report = _candidate_report(
            commit="c" * 40
        )
        stale_verdict = VerifyPrerequisites(
            precheck.evidence,
            candidate_id=other_report.candidate_id,
            requirements=[requirement],
            candidate_report=other_report,
            candidate_binding=other_candidate,
        )
        assert stale_verdict.ok is False
        stale_decision = Authorize(
            request,
            grant,
            state,
            prerequisites=stale_verdict,
            require_prerequisites=True,
        )
        assert stale_decision.allowed is False
        assert "CANDIDATE_CHANGED" in _codes(stale_decision)

        # Receipts/evidence cannot be passed as user authorization objects.
        for fake_grant in (record, precheck.evidence[0], precheck, record.to_dict()):
            denied_fake = Authorize(
                request,
                fake_grant,  # type: ignore[arg-type]
                state,
                prerequisites=verdict,
                require_prerequisites=True,
            )
            assert denied_fake.allowed is False
            assert "AUTH_MISSING" in _codes(denied_fake)
        with pytest.raises(TypeError):
            AuthorizationGrant(**record.to_dict())  # type: ignore[arg-type]

        # Reconcile directly rejects a receipt/evidence object as authorization.
        for fake_auth in (record, precheck.evidence[0], precheck):
            fake_port = LocalRefPort(atomic=True)
            journal_path = tmp_path / "grant" / f"fake-{type(fake_auth).__name__}.json"
            result = Reconcile(fake_port, Journal(journal_path)).run(
                "op-fake",
                fake_auth,  # type: ignore[arg-type]
                prerequisites=verdict,
                require_prerequisites=True,
            )
            assert result.status == "denied"
            assert "AUTH_MISSING" in _codes(result)
            assert fake_port.calls == []
            assert Journal(journal_path).operation_ids() == ()

        # Valid independent grant + valid evidence is allowed (control case).
        allowed = Authorize(
            request,
            grant,
            state,
            prerequisites=verdict,
            require_prerequisites=True,
        )
        assert allowed.allowed is True, allowed.reasons
        assert allowed.grant_id == "grant-1"
        # Grant record carries no evidence fields; evidence carries no grant fields.
        assert not hasattr(grant, "evidence_id")
        assert not hasattr(precheck.evidence[0], "user")
        assert not hasattr(precheck.evidence[0], "actions")
        assert not hasattr(precheck.evidence[0], "exact_refs")

        # Authorize legacy call without prerequisites stays compatible.
        legacy = Authorize(
            request,
            make_grant(project=PROJECT, candidate_id=report.candidate_id),
            make_state(
                project=PROJECT,
                candidate_id=report.candidate_id,
                frozen_candidate_id=report.candidate_id,
            ),
        )
        assert legacy.allowed is True
    finally:
        runtime.state_store.close()


# -- A3: restart read-back and fault retry ---------------------------------
def test_restart(tmp_path):
    base = tmp_path / "restart"
    runtime, clock, receipt, record = _submit_real(base)
    original = record.to_dict()
    try:
        runtime.state_store.close()
        # Closed/unreadable persistent state fails closed (not empty success).
        with pytest.raises(TaskFlowError) as excinfo:
            runtime.flow.task_submit_records(PROJECT)
        assert excinfo.value.code == "UNCERTAIN"
    except Exception:
        raise
    restarted = _open_runtime(base, [_binding(), _binding(session_id=SESSION_R2)], clock=ManualClock(START), initialize_home=False)
    try:
        records = read_task_submit_records(
            restarted.state_store, PROJECT, task_id="t1"
        )
        assert len(records) == 1
        reopened = records[0]
        assert reopened.to_dict() == original
        assert reopened.receipt_id == receipt.submission.submission_id
        assert reopened.receipt_state == "valid"
        assert reopened.source_digest_valid() is True
        assert restarted.flow.task_submit_records(PROJECT) == records
        candidate, report, requirement, precheck = _precheck_ok(reopened)
        assert precheck.ok is True
        # Durable restart keeps the receipt usable as prerequisite evidence.
        direct = FromTaskReceipt(reopened, requirement, candidate=candidate)
        assert direct.matched is True
    finally:
        restarted.state_store.close()


def test_fault_retry(tmp_path):
    # TaskFlow read failure recovers after reopening the durable runtime.
    base = tmp_path / "fault"
    runtime, clock, receipt, record = _submit_real(base)
    runtime.state_store.close()
    with pytest.raises(TaskFlowError) as excinfo:
        read_task_submit_records(runtime.state_store, PROJECT)
    assert excinfo.value.code == "UNCERTAIN"
    recovered = _open_runtime(
        base,
        [_binding(), _binding(session_id=SESSION_R2)],
        clock=ManualClock(START),
        initialize_home=False,
    )
    try:
        records = recovered.flow.task_submit_records(PROJECT)
        assert len(records) == 1 and records[0].to_dict() == record.to_dict()
        candidate, report, requirement, precheck = _precheck_ok(records[0])
        assert precheck.ok is True
        # Release backend rejection (not applied) can be retried under an
        # explicit permit_retry grant with the same prerequisite evidence.
        auth = _auth_decision(report.candidate_id)
        journal_path = tmp_path / "fault" / "retry.json"
        rejecting_port = LocalRefPort(atomic=True, script=["reject"])
        first = Reconcile(rejecting_port, Journal(journal_path), verifier=WORKER_ID).run(
            "op-retry",
            auth,
            current_candidate_id=report.candidate_id,
            prerequisites=precheck.verdict,
        )
        assert first.status == "not_applied"
        persisted_first = Journal(journal_path).get("op-retry")
        assert persisted_first["prerequisite_evidence_ids"] == [
            precheck.evidence[0].evidence_id
        ]
        assert rejecting_port.calls and len(rejecting_port.calls) == 1

        retry_auth = _auth_decision(report.candidate_id, permit_retry=True)
        retry_port = LocalRefPort(refs=rejecting_port.refs, atomic=True)
        retried = Reconcile(retry_port, Journal(journal_path), verifier=WORKER_ID).run(
            "op-retry",
            retry_auth,
            current_candidate_id=report.candidate_id,
            prerequisites=precheck.verdict,
        )
        assert retried.status == "complete" and retried.resumed is True
        assert [call[0] for call in retry_port.calls] == ["atomic"]
        persisted = Journal(journal_path).get("op-retry")
        assert persisted["status"] == "complete"
        assert persisted["prerequisite_evidence_ids"] == [
            precheck.evidence[0].evidence_id
        ]
        assert persisted["authorization"]["grant_id"] == "grant-1"

        # Receipt-lost-after-apply retry path still records prerequisites and
        # never fabricates an original receipt.
        lost_journal = tmp_path / "fault" / "lost.json"
        lost_port = LocalRefPort(atomic=True, script=["lost_after_apply"])
        lost = Reconcile(lost_port, Journal(lost_journal), verifier=WORKER_ID).run(
            "op-lost",
            auth,
            current_candidate_id=report.candidate_id,
            prerequisites=precheck.verdict,
        )
        assert lost.status == "complete" and lost.verified_after_loss is True
        assert lost.raw_receipts == {BRANCH_KEY: None, TAG_KEY: None}
        lost_record = release_record_from_reconcile(
            Journal(lost_journal),
            "op-lost",
            version=VERSION,
            candidate_report=report,
            expected_project=PROJECT,
            expected_candidate_id=report.candidate_id,
        )
        assert lost_record.status == "published" and lost_record.verified is True
        assert lost_record.details["prerequisite_evidence_ids"] == [
            precheck.evidence[0].evidence_id
        ]
        assert all(step.receipt is None for step in lost_record.steps)
    finally:
        recovered.state_store.close()


# -- BUG-0053 regressions: legacy false complete + missing other_steps -------
def test_bug0053_legacy_false_complete(tmp_path):
    _manifest, candidate, report = _candidate_report()
    auth = _auth_decision(report.candidate_id)
    journal_path = tmp_path / "legacy-false.json"
    seeded_port = LocalRefPort(
        atomic=True, other_steps={"package": "missing", "manifest": "complete"}
    )
    seeded = Reconcile(seeded_port, Journal(journal_path)).run(
        "op-false", auth, current_candidate_id=report.candidate_id
    )
    assert seeded.status == "incomplete" and seeded.overall_complete is False

    # Simulate a pre-fix writer that reopened without resupplying other_steps
    # and persisted a false complete with an empty other_steps map.
    journal = Journal(journal_path)
    journal.set_status(
        "op-false",
        "complete",
        "2026-12-24T12:00:00+00:00",
        "worker-r5-legacy",
        {"states": dict(seeded.steps), "other_steps": {}},
    )
    legacy_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-false",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert legacy_record.status == "unknown"
    assert legacy_record.verified is False
    assert "other_steps_incomplete" in legacy_record.details["validation_errors"]
    legacy_eval = evaluate_release(legacy_record)
    assert legacy_eval["classification"] != "release_published"
    assert "RELEASE_UNKNOWN" in _blocking_codes(legacy_eval)

    # Reopening the legacy false-complete journal repairs it to incomplete
    # without executing any backend call.
    reopen_port = LocalRefPort(
        refs=seeded_port.refs, atomic=True, tag_targets=seeded_port.tag_targets
    )
    reopened = Reconcile(reopen_port, Journal(journal_path)).run(
        "op-false", auth, current_candidate_id=report.candidate_id
    )
    assert reopened.status == "incomplete" and reopened.overall_complete is False
    assert reopened.replayed is True
    assert "OTHER_STEPS_INCOMPLETE" in _codes(reopened)
    assert reopen_port.calls == []
    repaired = Journal(journal_path).get("op-false")
    assert repaired["status"] == "incomplete"
    repaired_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-false",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert repaired_record.status == "partial"
    assert repaired_record.status != "published"
    assert "UNCONTAINED_REMEDIATION" in _blocking_codes(evaluate_release(repaired_record))

    # Explicit trusted resupply completes only the missing facts.
    resupply_port = LocalRefPort(
        refs=seeded_port.refs, atomic=True, tag_targets=seeded_port.tag_targets
    )
    resupplied = Reconcile(resupply_port, Journal(journal_path)).run(
        "op-false",
        auth,
        current_candidate_id=report.candidate_id,
        other_steps={"package": "complete", "manifest": "complete"},
    )
    assert resupplied.status == "complete" and resupplied.overall_complete is True
    assert resupply_port.calls == []
    published = release_record_from_reconcile(
        Journal(journal_path),
        "op-false",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert published.status == "published" and published.verified is True
    assert evaluate_release(published)["classification"] == "release_published"


def test_bug0053_missing_other_steps(tmp_path):
    _manifest, candidate, report = _candidate_report()
    auth = _auth_decision(report.candidate_id)
    journal_path = tmp_path / "missing-other.json"
    port = LocalRefPort(atomic=True)
    seeded = Reconcile(port, Journal(journal_path)).run(
        "op-missing", auth, current_candidate_id=report.candidate_id
    )
    assert seeded.status == "complete"

    # Simulate an incomplete status persisted without any other_steps facts
    # (missing diagnostic must never be inferred as complete).
    Journal(journal_path).set_status(
        "op-missing",
        "incomplete",
        "2026-12-24T12:00:00+00:00",
        "worker-r5-legacy",
        {"states": dict(seeded.steps), "other_steps": {}},
    )
    legacy_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-missing",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert legacy_record.status == "unknown"
    assert legacy_record.verified is False
    assert "other_steps_missing" in legacy_record.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(legacy_record))

    # Reopen without resupply reports the actionable OTHER_STEPS_MISSING
    # diagnostic and does not re-execute refs already at target.
    fresh_port = LocalRefPort(
        refs=port.refs, atomic=True, tag_targets=port.tag_targets
    )
    reopened = Reconcile(fresh_port, Journal(journal_path)).run(
        "op-missing", auth, current_candidate_id=report.candidate_id
    )
    assert reopened.status == "incomplete" and reopened.overall_complete is False
    assert "OTHER_STEPS_MISSING" in _codes(reopened)
    assert fresh_port.calls == []
    missing_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-missing",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert missing_record.status == "unknown"
    assert missing_record.verified is False
    assert missing_record.status != "published"
    assert "other_steps_missing" in missing_record.details["validation_errors"]
    assert "RELEASE_UNKNOWN" in _blocking_codes(evaluate_release(missing_record))

    # Supplying complete facts resolves the diagnostic.
    resupply_port = LocalRefPort(
        refs=port.refs, atomic=True, tag_targets=port.tag_targets
    )
    resupplied = Reconcile(resupply_port, Journal(journal_path)).run(
        "op-missing",
        auth,
        current_candidate_id=report.candidate_id,
        other_steps={"package": "complete"},
    )
    assert resupplied.status == "complete" and resupplied.overall_complete is True
    assert resupply_port.calls == []
    published = release_record_from_reconcile(
        Journal(journal_path),
        "op-missing",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert published.status == "published" and published.verified is True
    assert evaluate_release(published)["classification"] == "release_published"


def test_legacy_compat(tmp_path):
    _manifest, candidate, report = _candidate_report()
    decision = _auth_decision(report.candidate_id)
    journal_path = tmp_path / "legacy.json"
    port = LocalRefPort(atomic=True)
    result = Reconcile(port, Journal(journal_path), verifier=WORKER_ID).run(
        "op-legacy", decision, current_candidate_id=report.candidate_id
    )
    assert result.status == "complete"
    persisted = Journal(journal_path).get("op-legacy")
    assert persisted is not None
    assert "prerequisite_evidence_ids" not in persisted
    assert "prerequisites" not in persisted["intent"]
    assert persisted["authorization"]["grant_id"] == "grant-1"
    replay_port = LocalRefPort(refs=port.refs, atomic=True)
    replay = Reconcile(replay_port, Journal(journal_path), verifier=WORKER_ID).run(
        "op-legacy", decision, current_candidate_id=report.candidate_id
    )
    assert replay.replayed is True and replay_port.calls == []


def test_supplemental_receipts_for_one_requirement(tmp_path):
    from meta_flow.release_r5.prerequisites import evaluate_prerequisite_gate

    first, _, _, a = _submit_real(tmp_path / "a")
    second, _, _, b = _submit_real(tmp_path / "b", task_id="t2", file_digest="d2")
    try:
        _, candidate, report = _candidate_report()
        reqs = [_requirement(record, report, req_id="REQ-0040") for record in (a, b)]

        def check(reqs, records):
            return PrecheckRelease(candidate=candidate, candidate_report=report,
                                   requirements=reqs, records=records)

        def gate(verdict):
            return evaluate_prerequisite_gate(
                verdict, candidate_id=report.candidate_id, project=PROJECT, require=True
            )

        for order in (reqs, reqs[::-1]):
            result = check(order, [a, b])
            assert result.ok, result.reasons
            assert len(result.evidence) == 2
            assert not gate(result.verdict)
            assert not gate(replace(result.verdict, evidence=result.evidence[::-1]))
            assert gate(replace(result.verdict, required_receipts=()))
            x, y = result.evidence
            for invalid in ((x,), (x, x), (x, y, y), (x, replace(y, receipt_id=x.receipt_id)),
                            (x, replace(y, artifact_digest=x.artifact_digest))):
                assert gate(replace(result.verdict, evidence=invalid))
        assert not check(reqs, [a]).ok
        assert not check(reqs + [reqs[0]], [a, b]).ok
        assert not check([reqs[0], replace(reqs[0], round=None)], [a]).ok
        assert not check([reqs[0], replace(reqs[1], artifact_digest=a.artifact_digest)], [a, b]).ok
        assert not check(reqs, [a, replace(b, receipt_state="withdrawn")]).ok
        assert not check(reqs, [a, b, b]).ok
    finally:
        first.state_store.close()
        second.state_store.close()
