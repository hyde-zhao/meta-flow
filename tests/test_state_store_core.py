"""Core store tests: snapshot, commit, events/delivery, replays and bodies."""

from __future__ import annotations

import sqlite3

import pytest

from meta_flow.state_store import (
    BUSY,
    CONFLICT,
    CONSUMER_GAP,
    CURSOR_WATERMARK_MISMATCH,
    DENIED,
    EXPIRED,
    IDEMPOTENCY_CONFLICT,
    INPUT_GAP,
    MANAGED_FIELD_MODIFIED,
    MISSING,
    PATH_NOT_APPROVED,
    STALE,
    STALE_BODY,
    DeterministicAuthorizer,
    ExclusiveBindingDouble,
    StateStoreError,
    managed_field_diff,
    customization_zones,
)
from test_state_store_support import (
    PROJECT,
    assert_error,
    bootstrap_project,
    do_commit,
    envelope,
    make_store,
    upsert,
    write_doc,
)


# --------------------------------------------------------------- snapshot/commit
def test_snapshot_entities_relations_fields_and_cursor(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    do_commit(
        store,
        "types",
        [
            upsert("requirement", "X-1", {"title": "req", "status": "effective"}),
            upsert("spec", "X-1", {"title": "spec", "status": "effective"}),
            {
                "kind": "relation",
                "id": "rel-1",
                "rel": "goal_requires",
                "src": {"kind": "goal", "id": "g1"},
                "dst": {"kind": "requirement", "id": "REQ-0033"},
                "validFrom": "2026-12-01",
                "validTo": "2027-03-01",
                "data": {"weight": 1},
            },
        ],
    )
    snap = store.snapshot(PROJECT)
    assert snap["schema"] == "meta-flow-store/1"
    assert snap["generation"] == 1
    assert snap["seq"] > 0
    assert snap["next"] is None
    kinds = {(r["kind"], r["id"]) for r in snap["rows"] if r["kind"] != "relation"}
    # independent ID namespaces per kind
    assert ("requirement", "X-1") in kinds
    assert ("spec", "X-1") in kinds
    rel_rows = [r for r in snap["rows"] if r["kind"] == "relation"]
    assert len(rel_rows) == 1
    rel = rel_rows[0]
    assert rel["src"] == {"kind": "goal", "id": "g1"}
    assert rel["dst"] == {"kind": "requirement", "id": "REQ-0033"}
    assert rel["validFrom"] == "2026-12-01" and rel["validTo"] == "2027-03-01"

    # fields filter
    filtered = store.snapshot(PROJECT, fields=["kind", "id", "rev", "data.status"])
    assert filtered["rows"]
    assert set(filtered["rows"][0]) <= {"kind", "id", "rev", "data.status"}

    # pagination cursor reuses the same watermark
    page1 = store.snapshot(PROJECT, fields=["kind", "id"], limit=2)
    assert page1["next"] is not None and len(page1["rows"]) == 2
    page2 = store.snapshot(PROJECT, fields=["kind", "id"], cursor=page1["next"], limit=2)
    assert page2["seq"] == page1["seq"]
    seen = [r["id"] for r in page1["rows"] + page2["rows"]]
    assert len(seen) == len(set((r["kind"], r["id"]) for r in page1["rows"] + page2["rows"]))

    # cross-watermark cursor rejected after new commit
    do_commit(store, "more", [upsert("requirement", "R-new", {"title": "new", "status": "effective"})])
    exc = assert_error(
        lambda: store.snapshot(PROJECT, fields=["kind", "id"], cursor=page1["next"]),
        CURSOR_WATERMARK_MISMATCH,
    )
    assert exc.rule == "cross-watermark cursor is rejected"

    # historical watermark read
    old = store.snapshot(PROJECT, at=page1["seq"], fields=["kind", "id"])
    assert ("requirement", "R-new") not in {(r["kind"], r["id"]) for r in old["rows"]}
    assert_error(lambda: store.snapshot(PROJECT, at=snap["seq"] + 999), STALE)


def test_commit_revision_monotonic_stale_and_transaction_invisible(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    receipt = do_commit(
        store,
        "create-1",
        [upsert("work", "t1", {"stage": "implement", "status": "open"})],
        evidence_refs=[{"logicalId": "ev-1", "digest": "d1"}],
    )
    assert receipt["newRev"]["work:t1"] == 1
    seq_before = store.snapshot(PROJECT)["seq"]

    receipt2 = do_commit(
        store,
        "update-1",
        [upsert("work", "t1", {"stage": "implement", "status": "open", "nextStep": "go"}, expected_rev=1)],
    )
    assert receipt2["newRev"]["work:t1"] == 2

    stale = assert_error(
        lambda: do_commit(
            store,
            "update-stale",
            [
                upsert("work", "t1", {"stage": "implement", "x": 1}, expected_rev=1),
                upsert("requirement", "REQ-0033", {"title": "changed", "version": "1.5.0", "status": "effective"}, expected_rev=1),
            ],
        ),
        STALE,
    )
    assert stale.details == {"expected": 1, "current": 2}
    # whole transaction invisible: second change not applied and no event added
    snap = store.snapshot(PROJECT)
    assert snap["seq"] == seq_before + 1
    req = [r for r in snap["rows"] if r["kind"] == "requirement" and r["id"] == "REQ-0033"][0]
    assert req["rev"] == 1 and req["data"]["title"] == "Requirement REQ-0033"
    # failed commit is not recorded idempotently, request id can be retried
    receipt3 = do_commit(
        store,
        "update-stale",
        [upsert("work", "t1", {"stage": "implement", "nextStep": "go"}, expected_rev=2)],
    )
    assert receipt3["newRev"]["work:t1"] == 3

    # relation endpoint must exist and interval must be ordered
    assert_error(
        lambda: do_commit(
            store,
            "rel-missing",
            [
                {
                    "kind": "relation",
                    "rel": "depends_on",
                    "src": {"kind": "work", "id": "t1"},
                    "dst": {"kind": "work", "id": "missing"},
                }
            ],
        ),
        INPUT_GAP,
    )
    assert_error(
        lambda: do_commit(
            store,
            "rel-interval",
            [
                {
                    "kind": "relation",
                    "rel": "depends_on",
                    "src": {"kind": "work", "id": "t1"},
                    "dst": {"kind": "work", "id": "t1"},
                    "validFrom": "2027-01-01",
                    "validTo": "2026-01-01",
                }
            ],
        ),
        "INVALID_REQUEST",
    )


def test_idempotency_same_replay_and_conflict(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    changes = [upsert("work", "t1", {"stage": "implement", "status": "open"})]
    first = do_commit(store, "req-idem", changes)
    seq_after = store.snapshot(PROJECT)["seq"]
    replay = do_commit(store, "req-idem", changes)
    assert replay == first
    assert store.snapshot(PROJECT)["seq"] == seq_after
    exc = assert_error(
        lambda: do_commit(store, "req-idem", [upsert("work", "t1", {"stage": "changed"})]),
        IDEMPOTENCY_CONFLICT,
    )
    assert "same key different parameters" in exc.rule


def test_authorization_denied_fail_closed_and_binding_handover(tmp_path):
    authorizer = DeterministicAuthorizer(allowed=[("worker-1", "sess-1", "commit")])
    binding = ExclusiveBindingDouble("worker-1", "sess-1")
    store = make_store(tmp_path, authorizer=authorizer, binding_check=binding)
    do_commit(
        store,
        "boot",
        [upsert("project", PROJECT, {"version": "1.5.0", "subprojects": ["meta-flow"]})],
    )
    # unknown session denied with actionable fields
    denied = assert_error(
        lambda: do_commit(
            store,
            "denied",
            [upsert("work", "t1", {"status": "open"})],
            actor="worker-1",
            session="sess-other",
        ),
        DENIED,
    )
    assert denied.rule and denied.alternative

    # binding handover: old session denied, new session allowed
    binding.handover("worker-2", "sess-2")
    authorizer.allow("worker-2", "sess-2", "commit")
    assert_error(
        lambda: do_commit(store, "old-bind", [upsert("work", "t2", {"status": "open"})]),
        DENIED,
    )
    ok = do_commit(
        store,
        "new-bind",
        [upsert("work", "t2", {"status": "open"})],
        actor="worker-2",
        session="sess-2",
    )
    assert ok["newRev"]["work:t2"] == 1

    # authorizer exception fails closed
    def broken(_ctx):
        raise RuntimeError("boom")

    bad_store = make_store(tmp_path, authorizer=broken, db_name="bad.sqlite")
    exc = assert_error(
        lambda: bad_store.commit(envelope(PROJECT, "x", generation=1), [upsert("a", "b", {})]),
        DENIED,
    )
    assert "failed closed" in exc.message


def test_snapshot_read_permission_double(tmp_path):
    authorizer = DeterministicAuthorizer(read_allow_all=False)
    authorizer.allow("worker-1", "sess-1", "commit")
    store = make_store(tmp_path, authorizer=authorizer)
    bootstrap_project(store)
    denied = assert_error(lambda: store.snapshot(PROJECT), DENIED)
    assert denied.rule == "read authorization"
    authorizer.allow("worker-1", "sess-1", "read")
    snap = store.snapshot(PROJECT, actor="worker-1", session="sess-1")
    assert snap["rows"]


def test_events_immutable_delivery_dedupe_gap_and_consumer_rebuild(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    events = store.list_events(PROJECT)
    assert events
    ev = events[0]
    for key in ("seq", "beforeRev", "afterRev", "requestId", "subject", "ruleVersion", "evidence", "createdAt"):
        assert key in ev
    assert ev["beforeRev"] == 0 and ev["afterRev"] == 1

    # delivery dedupe by event id
    e1, e2 = events[0]["eventId"], events[1]["eventId"]
    d1 = store.deliver("consumer-A", [e1])
    assert d1["delivered"] == [e1] and d1["lastSeq"] == events[0]["seq"]
    d1b = store.deliver("consumer-A", [e1])
    assert d1b["delivered"] == [] and d1b["duplicates"] == [e1]

    # gap detection: skipping the next event before requesting a later one
    later = events[-1]["eventId"]
    assert_error(lambda: store.deliver("consumer-A", [later]), CONSUMER_GAP)

    # rebuild consumer from snapshot and continue contiguously
    rebuilt = store.rebuild_consumer("consumer-A")
    assert rebuilt["lastSeq"] == store.snapshot(PROJECT)["seq"]
    do_commit(store, "after-rebuild", [upsert("work", "t-after", {"status": "open"})])
    pending = store.pending_delivery("consumer-A")
    assert len(pending) == 1
    delivered = store.deliver("consumer-A")
    assert delivered["delivered"] == [pending[0]["eventId"]]

    # events are append-only at the database layer too
    conn = sqlite3.connect(str(store.db_path))
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE events SET subject='mallory' WHERE seq=1")
        conn.rollback()
    finally:
        conn.close()


def test_event_replay_conflict_seals_writes_and_projection_falls_back(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    do_commit(store, "w1", [upsert("work", "t1", {"status": "open"}), upsert("work", "t2", {"status": "open"})])
    store.materialize_projection(PROJECT, "status")
    assert store.read_projection(PROJECT, "status")["fallback"] is False

    do_commit(store, "w2", [upsert("work", "t1", {"status": "open", "nextStep": "go"}, expected_rev=1)])
    proj = store.read_projection(PROJECT, "status")
    assert proj["fallback"] is True and proj["source"] == "store"
    assert store.read_projection(PROJECT, "status")["fallback"] is False

    # tamper main row to contradict replayed this-generation events
    conn = sqlite3.connect(str(store.db_path))
    try:
        conn.execute("UPDATE entities SET data='{\"status\":\"closed\"}' WHERE project=? AND kind='work' AND id='t1'", (PROJECT,))
        conn.commit()
    finally:
        conn.close()
    result = store.check_event_replay(PROJECT)
    assert result["status"] == CONFLICT
    assert any(c["entityId"] == "t1" for c in result["conflicts"])
    assert store.list_conflicts(PROJECT)

    sealed = assert_error(
        lambda: do_commit(store, "w3", [upsert("work", "t1", {"status": "open"}, expected_rev=2)]),
        CONFLICT,
    )
    assert "sealed" in sealed.message
    # unaffected entity can still be written
    ok = do_commit(store, "w4", [upsert("work", "t2", {"status": "open", "note": "ok"}, expected_rev=1)])
    assert ok["newRev"]["work:t2"] == 2
    # resolve conflict unseals writes
    store.resolve_conflict(PROJECT, "work", "t1", actor="manager-1")
    assert store.list_conflicts(PROJECT) == []
    fixed = do_commit(store, "w5", [upsert("work", "t1", {"status": "open"}, expected_rev=2)])
    assert fixed["newRev"]["work:t1"] == 3


def test_delete_event_and_snapshot_history(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    do_commit(store, "w1", [upsert("work", "t1", {"status": "open"})])
    seq1 = store.snapshot(PROJECT)["seq"]
    do_commit(store, "w2", [{"kind": "work", "id": "t1", "op": "delete", "expectedRev": 1}])
    assert all(not (r["kind"] == "work" and r["id"] == "t1") for r in store.snapshot(PROJECT)["rows"])
    old = store.snapshot(PROJECT, at=seq1)
    assert any(r["kind"] == "work" and r["id"] == "t1" and r["rev"] == 1 for r in old["rows"])


def test_body_pinning_versions_managed_fields_and_stale_body(tmp_path):
    work = tmp_path / "work"
    doc = write_doc(
        work,
        "docs/req.md",
        "---\nid: req-1\ntype: requirement\nstatus: effective\n---\n# Req\nsee [spec](spec.md) and [ext](https://example.com)\n",
    )
    write_doc(work, "docs/spec.md", "---\nid: spec-1\ntype: spec\n---\n# Spec\n")
    store = make_store(tmp_path, work_root=work)
    bootstrap_project(store)

    # path approval and missing body
    assert_error(
        lambda: store.pin_body(PROJECT, "req-1", repo="contract", commit="c1", path="docs/req.md", approved_paths=["other/**"]),
        PATH_NOT_APPROVED,
    )
    assert_error(
        lambda: store.pin_body(PROJECT, "missing", repo="contract", commit="c1", path="docs/missing.md", approved_paths=["docs/**"]),
        MISSING,
    )
    # link escaping root is rejected
    write_doc(work, "docs/escape.md", "# Bad\n[up](../../secret.md)\n")
    assert_error(
        lambda: store.pin_body(PROJECT, "escape", repo="contract", commit="c1", path="docs/escape.md", approved_paths=["docs/**"]),
        PATH_NOT_APPROVED,
    )

    v1 = store.pin_body(PROJECT, "req-1", repo="contract", commit="c1", path="docs/req.md", approved_paths=["docs/**"])
    assert v1["version"] == 1 and v1["length"] == doc.stat().st_size
    assert v1["digest"] and v1["parent"] is None and v1["repo"] == "contract" and v1["commit"] == "c1"
    assert any(r["path"] == "docs/spec.md" for r in v1["refs"])
    assert any(r["raw"] == "https://example.com" for r in store.body_info(PROJECT, "req-1", 1)["refs"]) is False

    # unassociated version is invisible to snapshot/query/publish
    assert store.query_bodies(PROJECT) == []
    assert store.publish_manifest(PROJECT) == []
    assert all(r["kind"] != "body" for r in store.snapshot(PROJECT)["rows"])

    # managed field change rejected directly
    write_doc(
        work,
        "docs/req-v2.md",
        "---\nid: req-1\ntype: requirement\nstatus: retired\n---\n# Req changed\n",
    )
    exc = assert_error(
        lambda: store.pin_body(
            PROJECT,
            "req-1",
            repo="contract",
            commit="c2",
            path="docs/req-v2.md",
            parent_version=1,
            approved_paths=["docs/**"],
        ),
        MANAGED_FIELD_MODIFIED,
    )
    assert exc.details["changes"][0]["field"] == "status"

    # valid v2 associates; then v3 from stale baseline returns STALE_BODY with both drafts
    write_doc(work, "docs/req-v2.md", "---\nid: req-1\ntype: requirement\nstatus: effective\n---\n# Req v2\n")
    v2 = store.pin_body(
        PROJECT,
        "req-1",
        repo="contract",
        commit="c2",
        path="docs/req-v2.md",
        parent_version=1,
        base_rev=1,
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-v2",
        body_refs=[{"id": "req-1", "version": 2, "owner": {"kind": "requirement", "id": "REQ-0033"}}],
    )
    assert store.publish_manifest(PROJECT)[0]["version"] == 2
    assert store.read_body(PROJECT, "req-1", 1) == doc.read_bytes()

    write_doc(work, "docs/req-v3.md", "---\nid: req-1\ntype: requirement\nstatus: effective\n---\n# Req v3 competing draft\n")
    v3 = store.pin_body(
        PROJECT,
        "req-1",
        repo="contract",
        commit="c3",
        path="docs/req-v3.md",
        parent_version=2,
        base_rev=1,
        approved_paths=["docs/**"],
    )
    stale = assert_error(
        lambda: do_commit(
            store,
            "assoc-v3",
            body_refs=[{"id": "req-1", "version": 3, "baseRev": 1, "owner": {"kind": "requirement", "id": "REQ-0033"}}],
        ),
        STALE_BODY,
    )
    assert stale.details["commonBaseline"]["version"] == 2
    assert stale.details["existingDraft"]["version"] == 2
    assert stale.details["incomingDraft"]["version"] == 3

    # human merge + re-bound approval commits
    write_doc(work, "docs/req-merged.md", "---\nid: req-1\ntype: requirement\nstatus: effective\n---\n# Merged v2+v3\n")
    v4 = store.pin_body(
        PROJECT,
        "req-1",
        repo="contract",
        commit="c4",
        path="docs/req-merged.md",
        parent_version=3,
        base_rev=2,
        merged_from=[2, 3],
        approval_ref="approval-merge-1",
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-merged",
        body_refs=[
            {
                "id": "req-1",
                "version": 4,
                "baseRev": 2,
                "approvalRef": "approval-merge-1",
                "mergedFrom": [2, 3],
                "owner": {"kind": "requirement", "id": "REQ-0033"},
            }
        ],
    )
    assert store.publish_manifest(PROJECT)[0]["version"] == 4
    assert store.read_body(PROJECT, "req-1", 4).decode("utf-8").endswith("# Merged v2+v3\n")
    assert v3["version"] == 3 and v4["version"] == 4

    # unreadable pinned bytes return MISSING and never read the worktree
    conn = sqlite3.connect(str(store.db_path))
    try:
        conn.execute("DELETE FROM bodies WHERE project=? AND body_id='req-1' AND version=2", (PROJECT,))
        conn.commit()
    finally:
        conn.close()
    assert_error(lambda: store.read_body(PROJECT, "req-1", 2), MISSING)

    # helper sanity for customization zones and managed diff
    text = "---\nid: a\nstatus: open\n---\n<!-- custom:start -->keep me<!-- custom:end -->\n"
    assert customization_zones(text)[0]["content"] == "keep me"
    assert managed_field_diff(text, text.replace("status: open", "status: closed"))[0]["field"] == "status"


def test_relation_and_body_replay_conflict_seals_writes_until_resolved(tmp_path):
    store = make_store(tmp_path)
    bootstrap_project(store)
    do_commit(
        store,
        "w1",
        [
            upsert("work", "t1", {"status": "open"}),
            {
                "kind": "relation",
                "rel": "depends_on",
                "src": {"kind": "work", "id": "t1"},
                "dst": {"kind": "work", "id": "t1"},
            },
        ],
    )
    pinned1 = store.pin_body(
        PROJECT,
        "doc-1",
        repo="contract",
        commit="c1",
        path="docs/doc.md",
        content=b"---\nid: doc-1\n---\n# Doc v1\n",
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-doc",
        body_refs=[
            {"id": "doc-1", "version": pinned1["version"], "owner": {"kind": "design", "id": "design-1"}}
        ],
    )
    relation_key = "relation:depends_on:work:t1->work:t1:"

    # tamper relation and body association rows so replay contradicts events
    store._conn.execute(
        "UPDATE relations SET data='{\"tampered\":true}' WHERE project=? AND rel='depends_on'",
        (PROJECT,),
    )
    store._conn.execute(
        "UPDATE body_assoc SET owner_id='mallory' WHERE project=? AND body_id='doc-1'",
        (PROJECT,),
    )
    store._conn.commit()
    replay = store.check_event_replay(PROJECT)
    assert replay["status"] == CONFLICT
    conflict_keys = {(c["entityKind"], c["entityId"]) for c in replay["conflicts"]}
    assert ("relation", relation_key) in conflict_keys
    assert ("body", "doc-1") in conflict_keys
    assert {"kind": "relation", "id": relation_key} in replay["sealed"]
    assert {"kind": "body", "id": "doc-1"} in replay["sealed"]

    # relation writes are sealed while the replay conflict is unresolved
    sealed_rel = assert_error(
        lambda: do_commit(
            store,
            "rel-write-sealed",
            [
                {
                    "kind": "relation",
                    "rel": "depends_on",
                    "src": {"kind": "work", "id": "t1"},
                    "dst": {"kind": "work", "id": "t1"},
                    "expectedRev": 1,
                    "data": {"write": "blocked"},
                }
            ],
        ),
        CONFLICT,
    )
    assert "sealed" in sealed_rel.message
    # body association writes for the conflicted body are sealed too
    pinned2 = store.pin_body(
        PROJECT,
        "doc-1",
        repo="contract",
        commit="c2",
        path="docs/doc.md",
        content=b"---\nid: doc-1\n---\n# Doc v2\n",
        parent_version=1,
        base_rev=1,
        approved_paths=["docs/**"],
    )
    sealed_body = assert_error(
        lambda: do_commit(
            store,
            "body-write-sealed",
            body_refs=[
                {
                    "id": "doc-1",
                    "version": pinned2["version"],
                    "baseRev": 1,
                    "owner": {"kind": "design", "id": "design-1"},
                }
            ],
        ),
        CONFLICT,
    )
    assert "sealed" in sealed_body.message
    # unrelated writes still work
    do_commit(store, "unrelated", [upsert("work", "t2", {"status": "open"})])

    # resolve both conflicts: writes are accepted again
    store.resolve_conflict(PROJECT, "relation", relation_key, actor="manager-1")
    store.resolve_conflict(PROJECT, "body", "doc-1", actor="manager-1")
    assert store.list_conflicts(PROJECT) == []
    fixed_rel = do_commit(
        store,
        "rel-write-unsealed",
        [
            {
                "kind": "relation",
                "rel": "depends_on",
                "src": {"kind": "work", "id": "t1"},
                "dst": {"kind": "work", "id": "t1"},
                "expectedRev": 1,
                "data": {"write": "accepted"},
            }
        ],
    )
    assert fixed_rel["newRev"][relation_key] == 2
    fixed_body = do_commit(
        store,
        "body-write-unsealed",
        body_refs=[
            {
                "id": "doc-1",
                "version": pinned2["version"],
                "baseRev": 1,
                "owner": {"kind": "design", "id": "design-1"},
            }
        ],
    )
    assert fixed_body["result"]["status"] == "COMMITTED"
    assert store.check_event_replay(PROJECT)["status"] == "OK"
