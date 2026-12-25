"""CHG-0042 rebuilt exit checks and imported project exit."""

from __future__ import annotations

import pytest
from test_roadmap_exit_support import (
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    keep_receipt,
    make_engine,
    make_main_handoff,
    make_published_release,
    revoke_receipt,
)

from meta_flow.roadmap_exit import (
    ExitError,
    ImportedExternalResult,
    ImportedItem,
    ImportedProjectState,
    ImportedSuccessorOutcome,
    InMemorySnapshotPort,
    ReleaseRecord,
    VerificationReceipt,
    imported_to_world,
    rebuild_exit_check,
)


def test_rebuild_exit_check_enumerates_effective_facts_without_recommendations() -> None:
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P4",
        responsibilities=(
            ImportedItem(
                item_id="ok-item",
                kind="responsibility",
                title="可续办任务",
                owner="worker-1",
                continuation_basis=("outcome:o1",),
                next_action="继续执行",
                evidence_refs=("ev-ok",),
            ),
            ImportedItem(
                item_id="gap-item",
                kind="requirement",
                title="缺续办依据任务",
                owner="worker-1",
                missing_basis=("spec-v2",),
                supplement_owner="manager-1",
                reverify_method="补齐 spec-v2 后按当前门复验",
                impact="需求未确认",
                deadline="2027-01-10",
            ),
            ImportedItem(
                item_id="right-item",
                kind="responsibility",
                title="带旧授权任务",
                owner="worker-2",
                continuation_basis=("outcome:o1",),
                active_right=True,
                old_authorization="old-token-item",
            ),
        ),
        successor_outcomes=(
            ImportedSuccessorOutcome(
                outcome_id="o1",
                title="已完成前置",
                conclusion="接口成果可用",
                result="accepted",
                validity="valid",
                evidence_refs=("ev-o1",),
                applicability="接口 A",
                outcome_ref="artifact://demo-project/o1",
            ),
            ImportedSuccessorOutcome(
                outcome_id="o-stale",
                title="过期结论",
                conclusion="旧结论",
                result="accepted",
                validity="stale",
            ),
            ImportedSuccessorOutcome(
                outcome_id="o-sup",
                title="被替代结论",
                conclusion="旧结论",
                result="accepted",
                validity="superseded",
            ),
        ),
        unresolved_risks=(
            ImportedItem(
                item_id="risk-1",
                kind="risk",
                title="未决风险",
                owner="manager-2",
                impact="风险尚未明确",
                next_action="转交风险负责人",
            ),
        ),
        external_results=(
            ImportedExternalResult(
                result_id="ext-1",
                title="外部审核结果",
                status="unverified",
                owner="auditor",
                impact="影响 gap-item",
                affects=("gap-item",),
                blocks_exit=True,
            ),
            ImportedExternalResult(
                result_id="ext-2",
                title="无关外部结果",
                status="unverified",
                owner="auditor",
                affects=("other-item",),
                blocks_exit=False,
            ),
            ImportedExternalResult(
                result_id="ext-3",
                title="已核实外部结果",
                status="verified",
                owner="auditor",
                affects=("ok-item",),
            ),
        ),
        releases=(
            ReleaseRecord(
                release_id="rel-1",
                version="1.5.0",
                status="published",
                manifest_digest="dg-1",
                verified=True,
                receipts=("rcpt-1",),
            ),
        ),
        legacy_authorizations=("legacy-auth-a", "legacy-auth-b"),
        recommendations=(),
        main_handoff=make_main_handoff(),
    )
    report = rebuild_exit_check(imported)
    assert report.process_records_stay_local is True
    assert report.source_recommendations == ()
    assert report.release_state == "published"
    assert len(report.releases) == 1
    assert report.releases[0]["manifest_digest"] == "dg-1"
    assert [o["outcome_id"] for o in report.successor_outcomes] == ["o1"]
    outcome = report.successor_outcomes[0]
    assert outcome["conclusion"] == "接口成果可用"
    assert outcome["outcome_ref"] == "artifact://demo-project/o1"
    assert outcome["evidence_refs"] == ["ev-o1"]
    assert "o-stale" in report.details["ignored_outcomes"]
    assert "o-sup" in report.details["ignored_outcomes"]

    assert report.old_authorizations_ignored == (
        "legacy-auth-a",
        "legacy-auth-b",
        "old-token-item",
    )
    effective = {i["item_id"]: i for i in report.effective_responsibilities}
    assert set(effective) == {"ok-item", "gap-item", "right-item"}
    assert effective["gap-item"]["missing_basis"] == ["spec-v2"]
    assert effective["gap-item"]["supplement_owner"] == "manager-1"
    assert effective["gap-item"]["paused_by"] == ["ext-1"]
    assert effective["ok-item"]["paused_by"] == []
    assert effective["right-item"]["never_use_old_authorization"] == "old-token-item"
    assert [r["item_id"] for r in report.unresolved_risks] == ["risk-1"]

    supplements = {s.item_id: s for s in report.supplement_responsibilities}
    assert "gap-item" in supplements
    assert supplements["gap-item"].owner == "manager-1"
    assert "spec-v2" in supplements["gap-item"].reason
    assert supplements["gap-item"].reverify_method == "补齐 spec-v2 后按当前门复验"

    codes = {b.code for b in report.blockers}
    assert {"INPUT_GAP", "ACTIVE_EXECUTION_RIGHT", "UNVERIFIED_EXTERNAL_FACT"} <= codes
    assert "LEGACY_UNRESOLVED" in codes
    assert report.closable is False

    summary = report.snapshot_summary
    assert set(summary) >= {
        "exitSummary",
        "unfinishedImpact",
        "transitionDecision",
        "releaseState",
        "releases",
        "oldAuthorizationsIgnored",
    }
    assert summary["releaseState"] == "published"
    assert "items" not in summary
    assert "events" not in summary
    assert "legacy-auth-a" in summary["oldAuthorizationsIgnored"]


def test_rebuild_missing_release_manifest_never_assumed_unpublished() -> None:
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P3",
        releases=(),
        release_manifest_missing=True,
        main_handoff=make_main_handoff(),
    )
    report = rebuild_exit_check(imported)
    assert report.release_state == "unknown"
    assert report.release_state != "unpublished"
    assert {b.code for b in report.blockers} == {"RELEASE_UNKNOWN"}
    assert report.snapshot_summary["releaseState"] == "unknown"
    assert report.closable is False

    world = imported_to_world(imported, main_handoff=make_main_handoff())
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P3")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"RELEASE_UNKNOWN"}
    manifest_item = item_by_id(inspect.items, "release-manifest")
    assert {r.code for r in manifest_item.blocking_reasons} == {"RELEASE_UNKNOWN"}
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(manifest_item),
            "verify",
            VerificationReceipt(verified_by="release-manager", status="published"),
        )
    assert excinfo.value.code == "NO_FIRST_RELEASE_PROOF"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(manifest_item),
            "verify",
            VerificationReceipt(verified_by="release-manager"),
        )
    assert excinfo.value.code == "RELEASE_UNKNOWN"
    engine.Settle(
        prepared.exit_id,
        item_rev(manifest_item),
        "verify",
        VerificationReceipt(
            verified_by="release-manager",
            status="unpublished",
            evidence_refs=("ev-no-release",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.release_state == "unpublished"
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.releases == ()
    assert closed.unpublished is True
    assert closed.exit_kind == "prelaunch"
    assert closed.skipped == ("P4", "P5", "P6")


def test_rebuild_external_result_only_pauses_affected_disposition_and_recovery() -> None:
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P4",
        responsibilities=(
            ImportedItem(
                item_id="blocked-item",
                kind="responsibility",
                title="依赖外部结果的任务",
                owner="worker-1",
                continuation_basis=("outcome:o1",),
                depends_on=("ext-1",),
                next_action="等待外部核实",
                impact="受外部审核影响",
                deadline="2027-02-01",
            ),
            ImportedItem(
                item_id="free-item",
                kind="responsibility",
                title="独立任务",
                owner="worker-1",
                continuation_basis=("outcome:o1",),
                next_action="继续执行",
                deadline="2027-02-02",
            ),
        ),
        external_results=(
            ImportedExternalResult(
                result_id="ext-1",
                title="外部审核结果",
                status="unverified",
                owner="auditor",
                affects=("blocked-item",),
                blocks_exit=True,
            ),
        ),
        releases=(make_published_release("1.5.0"),),
        main_handoff=make_main_handoff(),
    )
    report = rebuild_exit_check(imported)
    assert {b.code for b in report.blockers} == {
        "UNVERIFIED_EXTERNAL_FACT", "UNRESOLVED_RESPONSIBILITY",
    }
    assert any(b.target == "free-item" and b.code == "UNRESOLVED_RESPONSIBILITY"
               for b in report.blockers)
    assert report.snapshot_summary["transitionDecision"]["status"] == "pending"

    world = imported_to_world(imported, main_handoff=make_main_handoff())
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} >= {"UNVERIFIED_EXTERNAL_FACT"}
    blocked = item_by_id(inspect.items, "blocked-item")
    free = item_by_id(inspect.items, "free-item")
    fact = item_by_id(inspect.items, "ext-1")
    assert {r.code for r in blocked.blocking_reasons} >= {"UNVERIFIED_EXTERNAL_FACT"}
    assert {r.code for r in free.blocking_reasons} == {"UNRESOLVED_RESPONSIBILITY"}

    # unrelated disposition may proceed while the dependent one is paused
    engine.Settle(
        prepared.exit_id,
        item_rev(free),
        "keep",
        keep_receipt("free-owner", "2027-03-01"),
    )
    after_free = engine.Inspect(prepared.exit_id)
    blocked2 = item_by_id(after_free.items, "blocked-item")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(blocked2),
            "keep",
            keep_receipt("blocked-owner", "2027-03-01"),
        )
    assert excinfo.value.code == "UNVERIFIED_EXTERNAL_FACT"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(fact),
            "verify",
            VerificationReceipt(verified_by="auditor", status="unverified"),
        )
    assert excinfo.value.code == "UNVERIFIED_EXTERNAL_FACT"
    engine.Settle(
        prepared.exit_id,
        item_rev(fact),
        "verify",
        VerificationReceipt(
            verified_by="auditor",
            status="verified",
            evidence_refs=("ev-audit-verified",),
        ),
    )
    after_verify = engine.Inspect(prepared.exit_id)
    blocked3 = item_by_id(after_verify.items, "blocked-item")
    assert "UNVERIFIED_EXTERNAL_FACT" not in {
        r.code for r in blocked3.blocking_reasons
    }
    engine.Settle(
        prepared.exit_id,
        item_rev(blocked3),
        "keep",
        keep_receipt("blocked-owner", "2027-03-01"),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.release_state == "published"


def test_rebuild_missing_manifest_can_be_verified_published_with_proof() -> None:
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P3",
        releases=(),
        release_manifest_missing=True,
        main_handoff=make_main_handoff(),
    )
    world = imported_to_world(imported, main_handoff=make_main_handoff())
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P3")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "release-manifest")
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="release-manager",
            status="published",
            fields={
                "release_id": "rel-1.5.0",
                "version": "1.5.0",
                "manifest_digest": "dg-verified",
                "receipts": ("rcpt-verified",),
                "steps": [
                    {
                        "step_id": "publish",
                        "action": "publish",
                        "status": "done",
                        "receipt": "rcpt-publish",
                        "verified": True,
                    }
                ],
            },
            evidence_refs=("ev-release-verified",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.release_state == "published"
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.release_state == "published"
    assert closed.unpublished is False
    assert [r["manifest_digest"] for r in closed.releases] == ["dg-verified"]
    assert closed.exit_kind == "early"


def test_rebuild_imported_project_settles_old_authorizations_and_missing_basis() -> None:
    snapshot = InMemorySnapshotPort()
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P4",
        responsibilities=(
            ImportedItem(
                item_id="ok-item",
                kind="responsibility",
                title="可续办任务",
                owner="worker-1",
                continuation_basis=("outcome:o1",),
                next_action="继续执行",
            ),
            ImportedItem(
                item_id="gap-item",
                kind="requirement",
                title="缺续办依据任务",
                owner="worker-1",
                missing_basis=("spec-v2",),
                supplement_owner="manager-1",
                reverify_method="补齐 spec-v2 后复验",
                deadline="2027-01-10",
            ),
            ImportedItem(
                item_id="right-item",
                kind="responsibility",
                title="带旧授权任务",
                owner="worker-2",
                continuation_basis=("outcome:o1",),
                active_right=True,
                old_authorization="old-token-item",
            ),
        ),
        releases=(make_published_release("1.5.0"),),
        legacy_authorizations=("legacy-auth-a",),
        main_handoff=make_main_handoff(),
    )
    world = imported_to_world(imported, main_handoff=make_main_handoff())
    engine = make_engine(world, snapshot_port=snapshot, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P4")
    assert "legacy-auth-a" in prepared.ignored_old_authorizations
    assert "old-token-item" in prepared.ignored_old_authorizations
    gap = item_by_id(prepared.items, "gap-item")
    assert {r.code for r in gap.blocking_reasons} == {"INPUT_GAP"}
    assert "manager-1" in gap.blocking_reasons[0].remediation
    assert gap.recommendable is False
    assert "gap-item" in prepared.non_recommendable

    inspect = enter_closing(engine, prepared)
    right = item_by_id(inspect.items, "right:right-item")
    engine.Settle(prepared.exit_id, item_rev(right), "revoke", revoke_receipt())
    after_revoke = engine.Inspect(prepared.exit_id)
    for item_id, receiver in (
        ("ok-item", "owner-ok"),
        ("gap-item", "owner-gap"),
        ("right-item", "owner-right"),
    ):
        item = item_by_id(after_revoke.items, item_id)
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt(receiver, "2027-04-01"),
        )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    owners = {o.get("item_id"): o.get("owner") for o in closed.remaining_owners}
    assert owners["gap-item"] == "owner-gap"
    assert owners["ok-item"] == "owner-ok"
    assert owners["right-item"] == "owner-right"
    summary = snapshot.summaries[prepared.exit_id]["summary"]
    assert summary["userDecision"]["decision"] == "close"
    assert summary["remainingOwners"]
    assert "items" not in summary


def test_rebuild_release_states_unknown_and_unverified_block() -> None:
    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P4",
        releases=(
            ReleaseRecord(
                release_id="rel-unknown",
                version="1.5.1",
                status="unknown",
                verified=False,
                first_release=False,
            ),
            ReleaseRecord(
                release_id="rel-unverified",
                version="1.5.2",
                status="published",
                manifest_digest="dg-2",
                verified=False,
                first_release=False,
            ),
            ReleaseRecord(
                release_id="rel-partial",
                version="1.5.3",
                status="partial",
                verified=True,
                first_release=False,
                steps=(),
                receipts=("rcpt",),
                remediation_owner=None,
            ),
        ),
        main_handoff=make_main_handoff(),
    )
    report = rebuild_exit_check(imported)
    codes = {b.code for b in report.blockers}
    assert "RELEASE_UNKNOWN" in codes
    assert "RELEASE_UNVERIFIED" in codes
    assert "UNCONTAINED_REMEDIATION" in codes
    assert report.release_state == "unknown"
    assert report.closable is False
