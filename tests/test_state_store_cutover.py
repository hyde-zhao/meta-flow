"""Cutover protocol tests: prepare, seal, activate, rollback and failures."""

from __future__ import annotations

import json

from meta_flow.state_store import (
    CONFLICT_OWNER_DECISION,
    EXPIRED,
    INVALID_REQUEST,
    READ_ONLY,
    SEALED,
    BUSY,
    checkpoint,
    cutover,
)
from test_state_store_support import (
    PROJECT,
    assert_error,
    bootstrap_project,
    do_commit,
    make_store,
    upsert,
    write_doc,
)


def _ready_store(tmp_path, *, checkpoint_now=True, **kwargs):
    store = make_store(tmp_path, export_dir=tmp_path / "exports", **kwargs)
    bootstrap_project(store)
    do_commit(
        store,
        "w1",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "t1",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "build",
                    "requiredInputs": [],
                    "status": "open",
                },
            )
        ],
    )
    cp = None
    if checkpoint_now:
        cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    return store, cp


def test_cutover_happy_path_activate_idempotent_and_old_generation_rejected(tmp_path):
    store, cp = _ready_store(tmp_path)
    assert cp["status"] == "READY"
    seq_before = store.snapshot(PROJECT)["seq"]

    prep = cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1, request_id="prep-1")
    assert prep["status"] == "PREPARED"
    assert prep["baseline"]["kind"] == "old_running_watermark"
    assert prep["baseline"]["watermark"] == seq_before
    assert prep["generation"] == 1 and prep["phase"] == "prepared"
    assert prep["recoverablePoint"]["snapshotId"] == cp["snapshotId"]

    # quiesced during preparation
    assert_error(
        lambda: do_commit(store, "during-prep", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        BUSY,
    )

    seal = cutover(store, PROJECT, "man-1", "rev-src", "seal", 1, request_id="seal-1")
    assert seal["status"] == "SEALED" and seal["phase"] == "sealed"
    assert_error(
        lambda: do_commit(store, "old-write", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        SEALED,
    )

    # uniqueness check failure keeps sealed and does not bump generation
    busy = cutover(
        store, PROJECT, "man-1", "rev-src", "activate", 1, request_id="act-x", facts={"unique_lease": False}
    )
    assert busy["status"] == "BUSY" and busy["generation"] == 1
    assert store.phase == "sealed"

    act = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-1",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert act["status"] == "ACTIVATED"
    assert act["generation"] == 2 and act["oldGeneration"] == 1
    assert act["phase"] == "active"
    assert act["recoverySource"]["sourceGeneration"] == 1
    assert act["recoverySource"]["sourceRevision"] == "rev-src"
    assert act["recoverySource"]["sourceSnapshotId"] == cp["snapshotId"]

    # old generation envelope is refused after activation
    assert_error(
        lambda: do_commit(
            store,
            "old-gen",
            [upsert("work", "t1", {"status": "open"}, expected_rev=1)],
            generation=1,
        ),
        EXPIRED,
    )
    ok = do_commit(
        store,
        "new-gen",
        [upsert("work", "t1", {"status": "open", "nextStep": "post-activate"}, expected_rev=1)],
    )
    assert ok["newRev"]["work:t1"] == 2
    assert store.check_event_replay(PROJECT)["status"] == "OK"

    # reconnect with same activation request is idempotent: no second generation bump
    retry = cutover(
        store, PROJECT, "man-1", "rev-src", "activate", 1, request_id="act-1"
    )
    assert retry["status"] == "ACTIVATED" and retry.get("idempotent") is True
    assert retry["generation"] == 2 and store.generation == 2
    other = cutover(store, PROJECT, "man-1", "rev-src", "activate", 1, request_id="act-other")
    assert other["status"] == "STALE_GENERATION" and store.generation == 2

    # wrong expected generation at prepare
    stale = cutover(store, PROJECT, "man-2", "rev-2", "prepare", 1)
    assert stale["status"] == "STALE_GENERATION"
    assert stale["differences"][0]["field"] == "generation"


def test_cutover_prepare_failures_abort_and_seal_cancel(tmp_path):
    store, _cp = _ready_store(tmp_path, checkpoint_now=False)
    # in-flight clients prevent isolation -> BUSY, old write point stays active
    no_rebuild = cutover(
        store, PROJECT, "man-1", "rev-src", "prepare", 1, facts={"rebuild_ok": False}
    )
    assert no_rebuild["status"] == "BUSY" and store.phase == "active"
    assert no_rebuild["differences"][0]["field"] == "side_by_side_rebuild"
    busy = cutover(
        store, PROJECT, "man-1", "rev-src", "prepare", 1, facts={"in_flight": ["client-1", "job-2"]}
    )
    assert busy["status"] == "BUSY" and store.phase == "active"
    assert busy["differences"][0]["items"] == ["client-1", "job-2"]
    ok = do_commit(
        store, "old-write-ok", [upsert("work", "t1", {"status": "open", "note": "still active"}, expected_rev=1)]
    )
    assert ok["newRev"]["work:t1"] == 2

    # source drift cancels preparation, only verified old point remains
    drift = cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1, facts={"source_drift": True})
    assert drift["status"] == "STALE" and store.phase == "active"

    prep = cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)
    assert prep["status"] == "PREPARED"
    # seal without exported recovery point cancels preparation back to active
    pending = cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)
    assert pending["status"] == "RECOVERY_POINT_PENDING"
    assert "恢复点待更新" in pending["message"]
    assert store.phase == "active"
    assert do_commit(
        store, "after-cancel", [upsert("work", "t1", {"status": "open", "note": "after cancel"}, expected_rev=2)]
    )["newRev"]["work:t1"] == 3

    # abort_prepare restores original write point
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    abort = cutover(store, PROJECT, "man-1", "rev-src", "abort_prepare", 1)
    assert abort["status"] == "ABORTED_PREPARE" and store.phase == "active"
    assert do_commit(
        store, "after-abort", [upsert("work", "t1", {"status": "open", "note": "after abort"}, expected_rev=3)]
    )["newRev"]["work:t1"] == 4

    # seal source drift cancels preparation
    checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    drift_seal = cutover(store, PROJECT, "man-1", "rev-src", "seal", 1, facts={"source_drift": True})
    assert drift_seal["status"] == "STALE" and store.phase == "active"
    assert do_commit(
        store, "after-seal-drift", [upsert("work", "t1", {"status": "open", "note": "x"}, expected_rev=4)]
    )["newRev"]["work:t1"] == 5

    # seal in-flight cancels preparation
    checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    busy_seal = cutover(
        store, PROJECT, "man-1", "rev-src", "seal", 1, facts={"in_flight": ["release-job"]}
    )
    assert busy_seal["status"] == "BUSY" and store.phase == "active"

    # mismatch between prepare and seal manifests is stale and cancels preparation
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    mismatch = cutover(store, PROJECT, "man-other", "rev-src", "seal", 1)
    assert mismatch["status"] == "STALE" and store.phase == "active"

    # unknown step
    assert_error(
        lambda: cutover(store, PROJECT, "man-1", "rev-src", "unknown", 1), INVALID_REQUEST
    )


def test_cutover_no_old_watermark_baseline_and_isolation_proof_readonly(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty = make_store(empty_dir, export_dir=empty_dir / "exports")
    assert empty.snapshot(PROJECT)["seq"] == 0
    prep = cutover(
        empty,
        PROJECT,
        "manifest-stable",
        "approved-rev-1",
        "prepare",
        1,
        facts={"baseline": {"kind": "approved_input_set", "version": "approved-rev-1", "digest": "manifest-stable", "note": "latest approved sample"}},
    )
    assert prep["status"] == "PREPARED"
    assert prep["baseline"]["kind"] == "approved_input_set"
    assert prep["baseline"]["version"] == "approved-rev-1"
    assert prep["baseline"]["digest"] == "manifest-stable"
    assert prep["baseline"]["note"] == "latest approved sample"
    # no old ledger was searched or created
    assert empty.list_events(PROJECT) == []
    abort = cutover(empty, PROJECT, "manifest-stable", "approved-rev-1", "abort_prepare", 1)
    assert abort["status"] == "ABORTED_PREPARE"
    empty.close()

    sub = tmp_path / "readonly"
    sub.mkdir()
    store, _cp = _ready_store(sub)
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    ro = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-ro",
        facts={"unique_lease": True, "isolation_proof": False},
    )
    assert ro["status"] == "READ_ONLY"
    assert ro["generation"] == 1 and store.phase == "read_only"
    assert "isolation proof missing" in ro["reason"]
    assert_error(
        lambda: do_commit(store, "ro-write", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        READ_ONLY,
    )
    # data remains visible read-only
    rows = store.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t1" for r in rows)
    # no recovery source row registered for a generation that never activated
    conn_rows = store._conn.execute(
        "SELECT COUNT(*) AS c FROM recovery_source WHERE project=?", (PROJECT,)
    ).fetchone()
    assert conn_rows["c"] == 0
    # old approvals cannot be replayed in the sealed/read-only state
    assert_error(
        lambda: do_commit(
            store,
            "replay-old-approval",
            [upsert("work", "t1", {"status": "open"}, expected_rev=1)],
            approvalRef="old-approval",
        ),
        READ_ONLY,
    )


def _post_activation_store(tmp_path):
    store, cp1 = _ready_store(tmp_path)
    body_dir = tmp_path / "docs"
    writer = write_doc(body_dir, "docs/custom.md", "---\nid: doc-v1\n---\n<!-- custom:start -->c1<!-- custom:end -->\n")
    assert body_dir  # silence unused warning
    pinned = store.pin_body(
        PROJECT,
        "doc-v1",
        repo="contract",
        commit="c1",
        path="docs/custom.md",
        content=writer.read_bytes(),
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-doc-v1",
        body_refs=[{"id": "doc-v1", "version": pinned["version"], "owner": {"kind": "design", "id": "design-1"}}],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp["status"] == "READY"
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    act = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-1",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert act["status"] == "ACTIVATED" and store.generation == 2
    # new content added after migration (v2 business fact and v2 long-term document)
    do_commit(
        store,
        "new-v2",
        [upsert("work", "t2-new", {"stage": "implement", "ownerRole": "worker", "assignee": "w2", "nextStep": "v2", "status": "open"})],
    )
    pinned2 = store.pin_body(
        PROJECT,
        "doc-v1",
        repo="contract",
        commit="c2",
        path="docs/custom.md",
        content="---\nid: doc-v1\n---\n<!-- custom:start -->c1<!-- custom:end -->\nnew v2 body\n".encode("utf-8"),
        parent_version=1,
        base_rev=1,
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-doc-v2",
        body_refs=[
            {"id": "doc-v1", "version": pinned2["version"], "baseRev": 1, "owner": {"kind": "design", "id": "design-1"}}
        ],
    )
    cp2 = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp2["status"] == "READY"
    return store, cp2


def test_rollback_conflict_loss_readonly_and_success(tmp_path):
    store, cp2 = _post_activation_store(tmp_path)
    current = cp2["business"]
    preservation = {
        "drafts": [{"id": "draft-1", "path": "docs/draft.md"}],
        "customizations": [{"zone": 0, "content": "c1"}],
        "unknown_side_effects": [],
    }

    # concurrent changes preserve both drafts and require owner decision
    conflict = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-1",
        facts={"concurrent_changes": [{"draftA": "v2-a", "draftB": "v2-b"}]},
    )
    assert conflict["status"] == CONFLICT_OWNER_DECISION
    assert conflict["twoDrafts"][0] == {"draftA": "v2-a", "draftB": "v2-b"}
    assert conflict["preserved"]["longTermBodies"]
    assert conflict["preserved"]["longTermBodies"][0]["version"] == 2
    assert store.phase == "read_only"
    # new v2 content is still present, never overwritten
    rows = store.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t2-new" for r in rows)

    # rollback from read_only with lossy target stays read-only and preserves v2
    lossy = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-2",
        facts={
            "baseline_business": current,
            "rollback_target": {"goals": [], "decisions": [], "todos": [], "dependencies": [], "responsibilities": [], "effectiveConclusions": []},
            "handover_complete": True,
            **preservation,
        },
    )
    assert lossy["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "latest_effective_fact_not_representable_in_target" for b in lossy["blockers"])
    assert lossy["differences"]
    assert store.phase == "read_only"
    assert any(r["kind"] == "work" and r["id"] == "t2-new" for r in store.snapshot(PROJECT)["rows"])
    assert lossy["preserved"]["unregisteredDrafts"] == preservation["drafts"]
    assert lossy["preserved"]["customizations"] == preservation["customizations"]


def test_rollback_blockers_and_successful_compatible_copy(tmp_path):
    sub = tmp_path / "loss"
    sub.mkdir()
    store, cp2 = _post_activation_store(sub)
    current = cp2["business"]

    # lingering leases block enabling the compatible copy
    leases = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-lease",
        facts={"baseline_business": current, "rollback_target": current, "handover_complete": True, "lingering_leases": ["lease-1"]},
    )
    assert leases["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "lingering_leases" for b in leases["blockers"])
    assert store.phase == "read_only"

    sub2 = tmp_path / "unknown"
    sub2.mkdir()
    store2, cp2b = _post_activation_store(sub2)
    current2 = cp2b["business"]
    unknown = cutover(
        store2,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-unknown",
        facts={
            "baseline_business": current2,
            "rollback_target": current2,
            "handover_complete": True,
            "unknown_side_effects": [{"effect": "release receipt unknown"}],
        },
    )
    assert unknown["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "unknown_side_effects" for b in unknown["blockers"])

    sub3 = tmp_path / "refused"
    sub3.mkdir()
    store3, cp2c = _post_activation_store(sub3)
    current3 = cp2c["business"]
    refused = cutover(
        store3,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-refused",
        facts={"baseline_business": current3, "rollback_target": current3, "handover_complete": True, "user_refused": True},
    )
    assert refused["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "user_refused" for b in refused["blockers"])

    sub4 = tmp_path / "success"
    sub4.mkdir()
    store4, cp2d = _post_activation_store(sub4)
    current4 = cp2d["business"]
    facts = {
        "baseline_business": current4,
        "rollback_target": current4,
        "handover_complete": True,
        "drafts": [{"id": "draft-2"}],
        "customizations": [{"zone": 0}],
    }
    ok = cutover(store4, PROJECT, "man-1", "rev-src", "rollback", 2, request_id="rb-ok", facts=facts)
    assert ok["status"] == "ROLLED_BACK"
    assert ok["generation"] == 3 and store4.generation == 3
    assert store4.phase == "active"
    assert ok["preserved"]["unregisteredDrafts"] == [{"id": "draft-2"}]
    assert ok["preserved"]["customizations"] == [{"zone": 0}]
    assert ok["preserved"]["latestBusinessSnapshot"]["revision"] == cp2d["revision"]
    # v2 business fact and v2 body are preserved after rollback
    rows = store4.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t2-new" for r in rows)
    assert store4.read_body(PROJECT, "doc-v1", 2).decode("utf-8").endswith("new v2 body\n")
    # old generation token is rejected; fresh generation writes work
    assert_error(
        lambda: do_commit(
            store4,
            "old-gen-after-rollback",
            [upsert("work", "t2-new", {"status": "open"}, expected_rev=1)],
            generation=2,
        ),
        EXPIRED,
    )
    ok_write = do_commit(
        store4,
        "new-gen-after-rollback",
        [upsert("work", "t2-new", {"status": "open", "note": "fixed forward"}, expected_rev=1)],
    )
    assert ok_write["newRev"]["work:t2-new"] == 2
    assert store4.check_event_replay(PROJECT)["status"] == "OK"
    # three-way diff was computed (baseline vs current vs target)
    assert isinstance(ok["differences"], list)

    # rollback without any cutover state is rejected
    sub5 = tmp_path / "nostate"
    sub5.mkdir()
    fresh = make_store(sub5)
    bootstrap_project(fresh)
    bad = cutover(fresh, PROJECT, "man-1", "rev-src", "rollback", 1)
    assert bad["status"] == "INVALID_STAGE"


def test_activate_requires_explicit_unique_lease_and_isolation_proof(tmp_path):
    store, _cp = _ready_store(tmp_path)
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"

    def recovery_rows() -> int:
        return store._conn.execute(
            "SELECT COUNT(*) AS c FROM recovery_source WHERE project=?", (PROJECT,)
        ).fetchone()["c"]

    # missing facts entirely: fail-closed -> BUSY, stay sealed, no generation bump
    missing = cutover(store, PROJECT, "man-1", "rev-src", "activate", 1, request_id="act-missing")
    assert missing["status"] == "BUSY" and missing["generation"] == 1
    assert store.generation == 1 and store.phase == "sealed"
    assert recovery_rows() == 0
    # empty facts and missing unique_lease likewise stay sealed
    empty = cutover(
        store, PROJECT, "man-1", "rev-src", "activate", 1, request_id="act-empty", facts={}
    )
    assert empty["status"] == "BUSY" and store.generation == 1 and store.phase == "sealed"
    no_lease = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-no-lease",
        facts={"isolation_proof": True},
    )
    assert no_lease["status"] == "BUSY" and store.generation == 1 and store.phase == "sealed"
    assert recovery_rows() == 0
    # explicit unique_lease but missing isolation_proof -> READ_ONLY, no bump/recovery source
    ro = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-no-proof",
        facts={"unique_lease": True},
    )
    assert ro["status"] == "READ_ONLY" and ro["generation"] == 1
    assert store.generation == 1 and store.phase == "read_only"
    assert recovery_rows() == 0
    assert_error(
        lambda: do_commit(store, "ro-write", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        READ_ONLY,
    )

    # both explicit proofs still activate exactly once
    sub = tmp_path / "both"
    sub.mkdir()
    store2, _cp2 = _ready_store(sub)
    assert cutover(store2, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store2, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    ok = cutover(
        store2,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-ok",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert ok["status"] == "ACTIVATED" and store2.generation == 2 and store2.phase == "active"


def test_sealed_and_read_only_cannot_be_unlocked_by_prepare_or_abort(tmp_path):
    sealed_dir = tmp_path / "sealed"
    sealed_dir.mkdir()
    store, _cp = _ready_store(sealed_dir)
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    # idempotent re-entry while prepared is allowed
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    for step in ("prepare", "seal", "abort_prepare"):
        res = cutover(store, PROJECT, "man-1", "rev-src", step, 1)
        assert res["status"] == "INVALID_STAGE" and res["phase"] == "sealed"
        assert store.phase == "sealed"
    assert_error(
        lambda: do_commit(store, "sealed-write", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        SEALED,
    )

    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    store2, _cp2 = _ready_store(ro_dir)
    assert cutover(store2, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store2, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    ro = cutover(
        store2,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-ro",
        facts={"unique_lease": True, "isolation_proof": False},
    )
    assert ro["status"] == "READ_ONLY" and store2.phase == "read_only"
    for step in ("prepare", "seal", "abort_prepare"):
        res = cutover(store2, PROJECT, "man-1", "rev-src", step, 1)
        assert res["status"] == "INVALID_STAGE" and res["phase"] == "read_only"
        assert store2.phase == "read_only"
    assert store2.generation == 1
    assert_error(
        lambda: do_commit(store2, "readonly-write", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        READ_ONLY,
    )


def test_rollback_requires_activated_state_and_does_not_repeat_generation_bump(tmp_path):
    # prepare + abort clears state: rollback cannot bump generation
    aborted_dir = tmp_path / "aborted"
    aborted_dir.mkdir()
    store, _cp = _ready_store(aborted_dir)
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "abort_prepare", 1)["status"] == "ABORTED_PREPARE"
    rb = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        1,
        request_id="rb-no-state",
        facts={"handover_complete": True},
    )
    assert rb["status"] == "INVALID_STAGE" and store.generation == 1 and store.phase == "active"

    # sealed but never activated: rollback rejected, no bump, no recovery source
    sealed_dir = tmp_path / "sealed"
    sealed_dir.mkdir()
    store2, _c2 = _ready_store(sealed_dir)
    assert cutover(store2, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store2, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    rb2 = cutover(
        store2,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        1,
        request_id="rb-sealed",
        facts={"handover_complete": True},
    )
    assert rb2["status"] == "INVALID_STAGE" and store2.generation == 1 and store2.phase == "sealed"
    assert (
        store2._conn.execute(
            "SELECT COUNT(*) AS c FROM recovery_source WHERE project=?", (PROJECT,)
        ).fetchone()["c"]
        == 0
    )

    # cancelled preparation (seal failure) also clears the stale state
    pending_dir = tmp_path / "pending"
    pending_dir.mkdir()
    store3, _c3 = _ready_store(pending_dir, checkpoint_now=False)
    assert cutover(store3, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store3, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "RECOVERY_POINT_PENDING"
    rb3 = cutover(
        store3,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        1,
        request_id="rb-cancelled",
        facts={"handover_complete": True},
    )
    assert rb3["status"] == "INVALID_STAGE" and store3.generation == 1 and store3.phase == "active"

    # activated cutover: one rollback bumps once; same request is idempotent;
    # a new request cannot bump a second generation.
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    store4, cp2 = _post_activation_store(ok_dir)
    current = cp2["business"]
    facts = {"baseline_business": current, "rollback_target": current, "handover_complete": True}
    ok = cutover(store4, PROJECT, "man-1", "rev-src", "rollback", 2, request_id="rb-once", facts=facts)
    assert ok["status"] == "ROLLED_BACK" and store4.generation == 3

    def gen3_rows() -> int:
        return store4._conn.execute(
            "SELECT COUNT(*) AS c FROM recovery_source WHERE project=? AND generation=3", (PROJECT,)
        ).fetchone()["c"]

    assert gen3_rows() == 1
    retry = cutover(store4, PROJECT, "man-1", "rev-src", "rollback", 2, request_id="rb-once", facts=facts)
    assert retry["status"] == "ROLLED_BACK" and retry.get("idempotent") is True
    assert store4.generation == 3 and gen3_rows() == 1
    retry_current = cutover(
        store4, PROJECT, "man-1", "rev-src", "rollback", 3, request_id="rb-once", facts=facts
    )
    assert retry_current["status"] == "ROLLED_BACK" and retry_current.get("idempotent") is True
    assert store4.generation == 3 and gen3_rows() == 1
    second = cutover(
        store4, PROJECT, "man-1", "rev-src", "rollback", 3, request_id="rb-second", facts=facts
    )
    assert second["status"] == "INVALID_STAGE" and store4.generation == 3 and gen3_rows() == 1


def test_rollback_three_way_comparison_covers_requirements_relations_project_and_gaps(tmp_path):
    store, _cp = _ready_store(tmp_path)
    do_commit(
        store,
        "extra-facts",
        [
            upsert(
                "work",
                "t-gap",
                {
                    "stage": "implement",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "nextStep": "wait for spec",
                    "requiredInputs": [
                        {"id": "in-missing", "version": 1, "docRef": {"id": "SPEC-MISSING", "version": 1}}
                    ],
                    "status": "open",
                },
            ),
            {
                "kind": "relation",
                "rel": "goal_requires",
                "src": {"kind": "goal", "id": "g1"},
                "dst": {"kind": "requirement", "id": "REQ-0033"},
            },
        ],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp["status"] == "READY"
    current = cp["business"]
    assert [r["id"] for r in current["requirements"]] == ["REQ-0033"]
    assert current["relations"] and current["inputGaps"]
    assert cutover(store, PROJECT, "man-1", "rev-src", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-1", "rev-src", "seal", 1)["status"] == "SEALED"
    act = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "activate",
        1,
        request_id="act-1",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert act["status"] == "ACTIVATED" and store.generation == 2

    def target_without(category: str) -> dict:
        target = json.loads(json.dumps(current))
        if category == "project":
            target.pop("project", None)
        else:
            target[category] = []
        return target

    for category, expected_id in (
        ("requirements", "REQ-0033"),
        ("relations", None),
        ("inputGaps", None),
        ("project", "project"),
    ):
        res = cutover(
            store,
            PROJECT,
            "man-1",
            "rev-src",
            "rollback",
            2,
            request_id=f"rb-missing-{category}",
            facts={
                "baseline_business": current,
                "rollback_target": target_without(category),
                "handover_complete": True,
            },
        )
        assert res["status"] == "READ_ONLY_FORWARD_FIX", category
        assert store.phase == "read_only" and store.generation == 2
        lost = [
            b
            for b in res["blockers"]
            if b.get("reason") == "latest_effective_fact_not_representable_in_target"
        ]
        assert any(b["category"] == category for b in lost), (category, lost)
        assert any(d["category"] == category for d in res["differences"])
        if expected_id is not None:
            assert any(b["category"] == category and b["id"] == expected_id for b in lost)

    # the same comparison passes when the target carries every effective fact
    ok = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="rb-full",
        facts={
            "baseline_business": current,
            "rollback_target": json.loads(json.dumps(current)),
            "handover_complete": True,
        },
    )
    assert ok["status"] == "ROLLED_BACK" and store.generation == 3
