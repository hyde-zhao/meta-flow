"""Scenario tests mapped to SPEC-R5-STORE / PLAN-R5-1.5.0 S01–S05, S08–S10, N1, R6."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from meta_flow.state_store import (
    BUSY,
    CORRUPT_CHECKPOINT,
    DENIED,
    EXPIRED,
    INPUT_GAP,
    QUARANTINE,
    READ_ONLY,
    READ_ONLY as READ_ONLY_CODE,
    RECOVERY_POINT_PENDING,
    SEALED,
    STALE,
    UNKNOWN_SCHEMA,
    StateStore,
    build_projections,
    checkpoint,
    customization_zones,
    cutover,
    digest_of,
    extract_links,
    mark_synced,
    rebuild,
    rebind_session,
    registry_authorizer,
    resume_pending_export,
    snapshot_barrier,
    snapshot_status,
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
from test_state_store_snapshot import _document_set, _project_json, _seed_rich_store, _sha256


# ------------------------------------------------------------------ S01
def test_s01_continuation_dependencies_and_input_gaps(tmp_path):
    store = make_store(tmp_path, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "s01",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "continue t1 implementation",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "implement StateStore",
                    "requiredInputs": [
                        {"id": "in-req", "version": 1, "satisfied": True},
                        {"id": "in-plan", "version": 1, "satisfied": True},
                    ],
                    "blocker": None,
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t2",
                {
                    "stage": "rework",
                    "continuation": "continue t2 rework thread",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-2",
                    "nextStep": "address review comments",
                    "requiredInputs": [
                        {
                            "id": "in-review-2",
                            "version": 2,
                            "satisfied": False,
                            "supplementBy": "reviewer-1",
                            "source": "review.md",
                            "revalidate": "attach review output and re-claim t2",
                        }
                    ],
                    "blocker": None,
                    "status": "open",
                },
            ),
            # closed predecessor details and old task package are not imported
            upsert("task_package", "old-t0-packet", {"raw": "historical package"}),
            upsert("work", "t0-closed", {"stage": "done", "status": "closed", "continuation": "old closed task"}),
            upsert(
                "dependency",
                "d-p1",
                {
                    "artifactId": "p1",
                    "predecessorId": "t0-closed",
                    "predecessorStatus": "closed",
                    "applicableVersion": "1.5.0",
                    "conclusion": "interface p1 delivered and accepted",
                    "summary": "p1 result: Snapshot/Commit contract",
                    "refs": [{"logicalId": "p1-interface", "digest": "d-p1"}],
                    "status": "delivered",
                    "applicabilityVerified": True,
                },
            ),
        ],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    business = cp["business"]
    todos = {t["id"]: t for t in business["todos"]}
    assert set(todos) == {"t1", "t2"}
    assert todos["t1"]["continuation"].startswith("continue t1")
    assert todos["t2"]["stage"] == "rework"
    assert all(d["id"] != "old-t0-packet" for d in business["todos"])
    assert "old-t0-packet" not in json.dumps(business)
    # closed predecessor contributes only its delivered result p1
    dep = [d for d in business["dependencies"] if d["id"] == "d-p1"][0]
    assert dep["artifactId"] == "p1" and dep["conclusion"].startswith("interface p1")
    assert dep["refs"] == [{"logicalId": "p1-interface", "digest": "d-p1"}]
    assert "t0-closed" not in json.dumps(business.get("todos", []))
    # only t2 has a gap; t1 remains executable; gap names id, person, source, revalidate
    gaps = business["inputGaps"]
    assert [g["workId"] for g in gaps if g["reason"] == "INPUT_GAP"] == ["t2"]
    gap = gaps[0]
    assert gap["inputId"] == "in-review-2" and gap["version"] == 2
    assert gap["supplementBy"] == "reviewer-1" and gap["source"] == "review.md"
    assert "re-claim t2" in gap["revalidate"]

    # variant where t1 is missing one input: only t1 is flagged, t2 still blocked by its own gap
    do_commit(
        store,
        "t1-missing-input",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "continue t1 implementation",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "implement StateStore",
                    "requiredInputs": [
                        {"id": "in-req", "version": 1, "satisfied": True},
                        {"id": "in-plan", "version": 1, "satisfied": False, "supplementBy": "manager"},
                    ],
                    "blocker": "missing in-plan",
                    "status": "open",
                },
                expected_rev=1,
            )
        ],
    )
    cp_variant = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    gap_work = {g["workId"] for g in cp_variant["business"]["inputGaps"] if g["reason"] == "INPUT_GAP"}
    assert gap_work == {"t1", "t2"}

    # supplement inputs: both unblocked, work items remain open and re-claimable
    do_commit(
        store,
        "supplement",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "continue t1 implementation",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "re-claim t1",
                    "requiredInputs": [
                        {"id": "in-req", "version": 1, "satisfied": True},
                        {"id": "in-plan", "version": 1, "satisfied": True},
                    ],
                    "blocker": None,
                    "status": "open",
                },
                expected_rev=2,
            ),
            upsert(
                "work",
                "t2",
                {
                    "stage": "rework",
                    "continuation": "continue t2 rework thread",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-2",
                    "nextStep": "re-claim t2",
                    "requiredInputs": [{"id": "in-review-2", "version": 2, "satisfied": True}],
                    "blocker": None,
                    "status": "open",
                },
                expected_rev=1,
            ),
        ],
    )
    cp_ok = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert not [g for g in cp_ok["business"]["inputGaps"] if g["reason"] == "INPUT_GAP"]
    assert {t["id"] for t in cp_ok["business"]["todos"]} == {"t1", "t2"}

    # rebuild current business from snapshot + documents only
    docs = {"project.json": json.dumps(_project_json()).encode("utf-8")}
    rebuilt = rebuild(docs, cp_ok, tmp_path / "rebuilt-s01")
    assert rebuilt["status"] == "REBUILT" and rebuilt["snapshotMatches"] is True
    assert rebuilt["comparison"]["dependencies"]["match"] is True
    assert rebuilt["gaps"] == []


# ------------------------------------------------------------------ S02
def test_s02_long_term_bodies_customization_and_links_survive_repath(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    store, work = _seed_rich_store(source)
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])

    expected_ids = {"REQ-0033", "ADR-013", "g1", "design-1"}
    assert {ref["id"] for ref in cp["bodyRefs"]} == expected_ids
    for ref in cp["bodyRefs"]:
        assert {"id", "version", "path", "digest"} <= set(ref)
        assert ref["digest"] == _sha256(work / ref["path"])

    # relative links resolve and stay inside the same document set after moving root
    original_design = (work / "docs/design.md").read_text(encoding="utf-8")
    refs, _external = extract_links(original_design, "docs/design.md")
    assert any(r["path"] == "docs/req.md" for r in refs)
    assert customization_zones(original_design)[0]["content"].strip() == "user customized section"

    docs = _document_set(work)
    relocated = tmp_path / "elsewhere" / "deeper" / "rebuilt"
    result = rebuild(docs, cp, relocated)
    assert result["status"] == "REBUILT" and result["snapshotMatches"] is True

    rebuilt_store = StateStore(PROJECT, relocated / "state.sqlite", create=False)
    try:
        for ref in cp["bodyRefs"]:
            stored = rebuilt_store.read_body(PROJECT, ref["id"], ref["version"])
            assert stored == (work / ref["path"]).read_bytes()
            assert _sha256_bytes(stored) == ref["digest"]
        design_bytes = rebuilt_store.read_body(PROJECT, "design-1", 1)
        design_text = design_bytes.decode("utf-8")
        assert "user customized section" in design_text
        assert customization_zones(design_text)[0]["content"].strip() == "user customized section"
        moved_refs, _ = extract_links(design_text, "docs/design.md")
        assert {r["path"] for r in moved_refs} == {r["path"] for r in refs}
        links = rebuilt_store.check_body_links(PROJECT, doc_paths=set(docs))
        assert links["ok"] is True
        bodies = rebuilt_store.query_bodies(PROJECT)
        assert {b["id"] for b in bodies} == expected_ids
    finally:
        rebuilt_store.close()

    # silent body edit stops rebuild (digest mismatch quarantine)
    tampered = dict(docs)
    tampered["docs/decision.md"] = tampered["docs/decision.md"].replace(b"ADR-013", b"ADR-999")
    exc = assert_error(lambda: rebuild(tampered, cp, tmp_path / "tampered-target"), QUARANTINE)
    assert any(r["reason"] == "body_digest_mismatch" for r in exc.details["reasons"])


def _sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ S03
def test_s03_rebuild_twice_without_source_db_and_old_tokens_ineffective(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    store, work = _seed_rich_store(source)
    store.add_lease(PROJECT, "lease-old", "worker-1")
    store.add_permission(PROJECT, "worker-1", "sess-1", "commit")
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    # leases/permissions are not business facts
    assert "lease-old" not in json.dumps(cp["business"])
    store.close()
    shutil.move(str(source / f"{PROJECT}.sqlite"), str(source / "unavailable.sqlite.bak"))
    for suffix in ("-wal", "-shm"):
        wal = source / f"{PROJECT}.sqlite{suffix}"
        if wal.exists():
            wal.unlink()

    docs = _document_set(work)
    r1 = rebuild(docs, cp, tmp_path / "empty-1")
    r2 = rebuild(docs, cp, tmp_path / "empty-2")
    assert r1["status"] == r2["status"] == "REBUILT"
    assert r1["businessDigest"] == r2["businessDigest"]
    assert r1["snapshotMatches"] and r2["snapshotMatches"]
    for category in ("goals", "decisions", "todos", "dependencies", "responsibilities", "acceptanceConclusions"):
        assert r1["comparison"][category]["match"] is True
    assert r1["leases"] == [] and r1["permissions"] == []

    rebuilt = StateStore(PROJECT, tmp_path / "empty-1" / "state.sqlite", create=False)
    rebuilt._authorizer = registry_authorizer(rebuilt)
    try:
        assert rebuilt.list_leases(PROJECT) == []
        assert rebuilt.list_permissions(PROJECT) == []
        old_denied = assert_error(
            lambda: do_commit(
                rebuilt,
                "old-token",
                [upsert("work", "t1", {"status": "open"}, expected_rev=1)],
                approvalRef="lease-old",
            ),
            DENIED,
        )
        assert old_denied.rule == "permission registry"
        rebind_session(rebuilt, PROJECT, "worker-2", "fresh-session", operations=("commit",))
        ok = do_commit(
            rebuilt,
            "fresh-token",
            [upsert("work", "t1", {"status": "open", "nextStep": "claimed by fresh session"}, expected_rev=1)],
            actor="worker-2",
            session="fresh-session",
        )
        assert ok["newRev"]["work:t1"] == 2
    finally:
        rebuilt.close()

    # corrupt snapshot and old token in input are rejected/quarantined
    bad = json.loads(json.dumps(cp))
    bad["snapshotId"] = "snap-forged"
    assert_error(lambda: rebuild(docs, bad, tmp_path / "q-bad"), CORRUPT_CHECKPOINT)
    old_token_cp = json.loads(json.dumps(cp))
    old_token_cp["business"]["oldLeases"] = [{"leaseId": "lease-old"}]
    old_token_cp["business"]["oldPermissions"] = [{"principal": "worker-1"}]
    old_token_cp["digest"] = digest_of(
        {
            "schema": old_token_cp["schema"],
            "projectId": old_token_cp["projectId"],
            "bodyRefs": old_token_cp["bodyRefs"],
            "business": old_token_cp["business"],
        }
    )
    old_token_cp["snapshotId"] = "snap-" + old_token_cp["digest"][:24]
    r_old = rebuild(docs, old_token_cp, tmp_path / "old-token-rebuilt")
    assert r_old["leases"] == [] and r_old["permissions"] == []
    rebuilt2 = StateStore(PROJECT, tmp_path / "old-token-rebuilt" / "state.sqlite", create=False)
    try:
        assert rebuilt2.list_leases(PROJECT) == [] and rebuilt2.list_permissions(PROJECT) == []
    finally:
        rebuilt2.close()


# ------------------------------------------------------------------ S04 + S10
def test_s04_s10_history_and_fixtures_not_required_and_originals_untouched(tmp_path):
    clean_dir = tmp_path / "clean"
    history_dir = tmp_path / "with-history"
    clean_dir.mkdir()
    history_dir.mkdir()
    clean = make_store(clean_dir, export_dir=clean_dir / "exports")
    history = make_store(history_dir, export_dir=history_dir / "exports")
    for store in (clean, history):
        bootstrap_project(store)
        do_commit(
            store,
            "facts",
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
                        "nextStep": "go",
                        "requiredInputs": [],
                        "status": "open",
                    },
                ),
                upsert(
                    "conclusion",
                    "c1",
                    {
                        "capability": "store",
                        "acceptanceDecision": "PASS",
                        "applicableVersion": "1.5.0",
                        "evidence": [{"logicalId": "ev-c1", "digest": "d-c1"}],
                        "pendingExternalActions": [],
                        "status": "effective",
                    },
                ),
            ],
        )
    # history store carries all old process materials that must not be prerequisites
    do_commit(
        history,
        "history",
        [
            upsert("task_package", "pkg-1", {"raw": "old task package"}),
            upsert("closed_task", "task-old", {"status": "closed", "detail": "old closed detail"}),
            upsert("task", "task-2", {"status": "closed", "detail": "closed"}),
            upsert("handoff", "handoff-temp", {"body": "temporary handoff"}),
            upsert("runtime", "state-1", {"phase": "idle"}),
            upsert("log", "log-1", {"lines": ["x"]}),
            upsert("event", "ev-old", {"raw": "old event"}),
            upsert("heartbeat", "hb-1", {"state": "working"}),
            upsert("session", "sess-old", {"owner": "worker-1"}),
            upsert("lease", "lease-old", {"holder": "worker-1"}),
            upsert("temp_auth", "auth-old", {"scope": "write"}),
            upsert("verification_original", "vo-1", {"raw": "old verification"}),
            upsert("defect_fixture", "T107", {"raw": "historical defect fixture"}),
            upsert("defect_fixture", "T121", {"raw": "rework fixture"}),
        ],
    )
    clean_cp = checkpoint(clean, PROJECT, clean.snapshot(PROJECT)["seq"])
    history_cp = checkpoint(history, PROJECT, history.snapshot(PROJECT)["seq"])
    # old history and fixtures do not change the effective snapshot at all
    assert history_cp["digest"] == clean_cp["digest"]
    assert history_cp["business"] == clean_cp["business"]
    serialized = json.dumps(history_cp["business"])
    for marker in ("T107", "T121", "pkg-1", "handoff-temp", "lease-old", "vo-1", "old verification"):
        assert marker not in serialized

    docs = {"project.json": json.dumps(_project_json()).encode("utf-8")}
    r_clean = rebuild(docs, clean_cp, tmp_path / "rebuild-clean")
    r_history = rebuild(docs, history_cp, tmp_path / "rebuild-history")
    assert r_clean["businessDigest"] == r_history["businessDigest"]
    assert r_history["snapshotMatches"] is True

    # adding isolated fixture documents to the document set does not change migration output
    docs_with_fixtures = dict(docs)
    docs_with_fixtures["fixtures/T107.md"] = (
        "---\nid: T107\ntype: defect_fixture\n---\n# Isolated regression fixture\n"
    ).encode("utf-8")
    r_fixture_docs = rebuild(docs_with_fixtures, clean_cp, tmp_path / "rebuild-fixture-docs")
    assert r_fixture_docs["businessDigest"] == r_clean["businessDigest"]
    rebuilt = StateStore(PROJECT, tmp_path / "rebuild-history" / "state.sqlite", create=False)
    try:
        assert all(not row["id"].startswith("T10") for row in rebuilt.snapshot(PROJECT)["rows"])
    finally:
        rebuilt.close()

    # original store rows are untouched by checkpoint/rebuild
    before_rows = clean.snapshot(PROJECT)["rows"]
    checkpoint(clean, PROJECT, clean.snapshot(PROJECT)["seq"])
    assert clean.snapshot(PROJECT)["rows"] == before_rows

    # fixture injected into formal manifest is quarantined
    tampered = json.loads(json.dumps(clean_cp))
    tampered["business"]["todos"].append({"id": "T107", "kind": "defect_fixture", "stage": "x"})
    tampered["digest"] = digest_of(
        {
            "schema": tampered["schema"],
            "projectId": tampered["projectId"],
            "bodyRefs": tampered["bodyRefs"],
            "business": tampered["business"],
        }
    )
    tampered["snapshotId"] = "snap-" + tampered["digest"][:24]
    exc = assert_error(lambda: rebuild(docs, tampered, tmp_path / "q-fixture"), QUARANTINE)
    assert any(r["reason"] == "fixture_in_formal_manifest" for r in exc.details["reasons"])


# ------------------------------------------------------------------ S05
def test_s05_pc2_zero_history_local_delivery_and_unverified_history(tmp_path):
    pc1 = tmp_path / "pc1"
    pc1.mkdir()
    store1 = make_store(pc1, export_dir=pc1 / "exports")
    bootstrap_project(store1)
    do_commit(
        store1,
        "pc1",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "continue t1",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "complete t1",
                    "requiredInputs": [{"id": "in-1", "version": 1, "satisfied": True}],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t2",
                {
                    "stage": "implement",
                    "continuation": "t2 needs an input provided by user",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-2",
                    "nextStep": "wait for input",
                    "requiredInputs": [{"id": "in-t2", "version": 1, "satisfied": False, "supplementBy": "user"}],
                    "status": "open",
                },
            ),
            upsert(
                "conclusion",
                "c-g0",
                {
                    "capability": "g0 accepted baseline",
                    "acceptanceDecision": "PASS",
                    "applicableVersion": "1.5.0",
                    "evidence": [{"logicalId": "ev-g0", "digest": "d-g0"}, {"logicalId": "screenshot-1", "digest": "d-shot"}],
                    "pendingExternalActions": [],
                    "status": "effective",
                },
            ),
        ],
    )
    store1.add_lease(PROJECT, "lease-pc1", "worker-1")
    store1.add_permission(PROJECT, "worker-1", "sess-pc1", "commit")
    cp = checkpoint(store1, PROJECT, store1.snapshot(PROJECT)["seq"])
    store1.close()

    # PC2 has only contract documents (project.json) and the effective snapshot: no db/logs/screenshots/cloud
    docs = {"project.json": json.dumps(_project_json()).encode("utf-8")}
    pc2 = tmp_path / "pc2"
    result = rebuild(docs, cp, pc2)
    assert result["status"] == "REBUILT" and result["snapshotMatches"] is True
    assert result["leases"] == [] and result["permissions"] == []
    assert result["gaps"] and any(g["reason"] == "INPUT_GAP" and g["workId"] == "t2" for g in result["gaps"])
    # historical conclusion kept, originals unavailable, not claimed as re-verified
    verification = result["verifiability"][0]
    assert verification["conclusionId"] == "c-g0"
    assert verification["reverified"] is False
    assert all(ev["available"] is False for ev in verification["evidence"])
    assert all(ev["claim"] == "原件不可用，未重新验证" for ev in verification["evidence"])

    pc2_store = StateStore(PROJECT, pc2 / "state.sqlite", create=False)
    pc2_store._authorizer = registry_authorizer(pc2_store)
    try:
        # old PC1 session/token is not effective; user re-binds a fresh session
        assert_error(
            lambda: do_commit(
                pc2_store,
                "pc1-token",
                [upsert("work", "t1", {"status": "open"})],
                actor="worker-1",
                session="sess-pc1",
            ),
            DENIED,
        )
        rebind_session(pc2_store, PROJECT, "worker-2", "sess-pc2", operations=("commit", "read"))
        # unrelated work continues even though t2 has an input gap
        ok = do_commit(
            pc2_store,
            "pc2-t1",
            [upsert("work", "t1", {"status": "open", "nextStep": "delivered locally without cloud"}, expected_rev=1)],
            actor="worker-2",
            session="sess-pc2",
        )
        assert ok["newRev"]["work:t1"] == 2
        assert pc2_store.check_event_replay(PROJECT)["status"] == "OK"
        # t2 still blocked by its input gap until the user supplies the input
        cp2 = checkpoint(pc2_store, PROJECT, pc2_store.snapshot(PROJECT)["seq"])
        gap = [g for g in cp2["business"]["inputGaps"] if g["workId"] == "t2"]
        assert gap and gap[0]["reason"] == "INPUT_GAP"
    finally:
        pc2_store.close()


# ------------------------------------------------------------------ S08
def test_s08_single_requirement_change_rebuilds_five_projections(tmp_path):
    store, work = _seed_rich_store(tmp_path)
    before = build_projections(store, PROJECT)
    assert before["derived"] is True
    assert set(before["projections"]) == {
        "task_packages",
        "status_report",
        "trace_matrix",
        "handoff_report",
        "verification_summary",
    }
    seq_before = store.snapshot(PROJECT)["seq"]
    old_body = store.read_body(PROJECT, "REQ-0033", 1)
    conclusion_ids_before = [c["id"] for c in before["projections"]["verification_summary"]["conclusions"]]
    evidence_ids_before = before["projections"]["verification_summary"]["conclusions"][0]["evidence"]
    resp_before = before["projections"]["handoff_report"]["explicitResponsibilities"]

    # one authoritative requirement edit: new body version + registry update
    write_doc(
        work,
        "docs/req-v2.md",
        "---\nid: REQ-0033\ntype: requirement\nstatus: effective\n---\n# REQ-0033 revised\nSee [decision](decision.md).\n",
    )
    new_body = (work / "docs/req-v2.md").read_bytes()
    pinned = store.pin_body(
        PROJECT,
        "REQ-0033",
        repo="contract",
        commit="c2",
        path="docs/req-v2.md",
        parent_version=1,
        base_rev=1,
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "req-body-v2",
        [upsert("requirement", "REQ-0033", {"title": "Requirement REQ-0033 revised", "status": "effective", "version": "1.5.0", "applicability": ["meta-flow"]}, expected_rev=1)],
        body_refs=[{"id": "REQ-0033", "version": pinned["version"], "baseRev": 1, "owner": {"kind": "requirement", "id": "REQ-0033"}}],
    )
    after = build_projections(store, PROJECT)
    assert after["derived"] is True
    # unaffected conclusions, responsibilities and evidence IDs stay identical
    assert [c["id"] for c in after["projections"]["verification_summary"]["conclusions"]] == conclusion_ids_before
    assert after["projections"]["verification_summary"]["conclusions"][0]["evidence"] == evidence_ids_before
    assert after["projections"]["handoff_report"]["explicitResponsibilities"] == resp_before
    # task packages unchanged (single requirement edit only)
    assert after["projections"]["task_packages"] == before["projections"]["task_packages"]
    # handoff responsibility view unchanged; only the edited requirement's bodyRef moved
    for key in ("openResponsibilities", "explicitResponsibilities", "dependencies", "inputGaps", "dispatchBlocked"):
        assert after["projections"]["handoff_report"][key] == before["projections"]["handoff_report"][key]
    new_refs = {b["id"]: b["version"] for b in after["projections"]["handoff_report"]["bodyRefs"]}
    assert new_refs["REQ-0033"] == 2 and new_refs["ADR-013"] == 1 and new_refs["design-1"] == 1
    # trace matrix reflects the updated requirement statement and keeps references
    row = [r for r in after["projections"]["trace_matrix"] if r["requirementId"] == "REQ-0033"][0]
    assert row["title"] == "Requirement REQ-0033 revised"
    assert row["goalIds"] == ["g1"] and "c-g0" in row["conclusionIds"]
    # derived projections are reproducible (no hand-edited copies)
    again = build_projections(store, PROJECT)
    assert again["projectionDigests"] == after["projectionDigests"]
    # previous version remains traceable through the historical snapshot
    old_snapshot = store.snapshot(PROJECT, at=seq_before)
    old_req = [r for r in old_snapshot["rows"] if r["kind"] == "requirement" and r["id"] == "REQ-0033"][0]
    assert old_req["data"]["title"] == "Requirement REQ-0033"
    old_body_row = [r for r in old_snapshot["rows"] if r["kind"] == "body" and r["id"] == "REQ-0033"][0]
    assert old_body_row["data"]["version"] == 1
    assert store.read_body(PROJECT, "REQ-0033", 1) == old_body
    assert store.read_body(PROJECT, "REQ-0033", 2) == new_body


# ------------------------------------------------------------------ S09
def test_s09_upgrade_interruption_rollback_preserves_new_content_and_customization(tmp_path):
    store, work = _seed_rich_store(tmp_path)
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp["status"] == "READY"

    # pre-cutover additions on both sides: new business fact + long-term doc change with custom zone
    do_commit(
        store,
        "pre-new",
        [upsert("work", "t-pre", {"stage": "implement", "continuation": "new before cutover", "ownerRole": "worker", "assignee": "w", "nextStep": "go", "requiredInputs": [], "status": "open"})],
    )
    old_design = store.read_body(PROJECT, "design-1", 1).decode("utf-8")
    new_design_text = old_design + "\nNew long-term paragraph before cutover.\n"
    pinned = store.pin_body(
        PROJECT,
        "design-1",
        repo="contract",
        commit="c2",
        path="docs/design-v2.md",
        content=new_design_text,
        parent_version=1,
        base_rev=1,
    )
    do_commit(
        store,
        "pre-doc",
        body_refs=[{"id": "design-1", "version": pinned["version"], "baseRev": 1, "owner": {"kind": "design", "id": "design-1"}}],
    )
    cp_pre = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp_pre["status"] == "READY"

    # interruption 1: in-flight jobs block prepare; new business continues after cancel
    busy = cutover(store, PROJECT, "man-9", "rev-9", "prepare", 1, facts={"in_flight": ["upgrade-worker"]})
    assert busy["status"] == "BUSY" and store.phase == "active"
    do_commit(
        store,
        "after-busy",
        [upsert("work", "t-pre2", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "nextStep": "go", "requiredInputs": [], "status": "open"})],
    )
    cp_pre2 = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp_pre2["status"] == "READY"

    # prepare + seal succeed; activation interrupted by uniqueness check, retried without bump
    assert cutover(store, PROJECT, "man-9", "rev-9", "prepare", 1, request_id="prep-9")["status"] == "PREPARED"
    assert cutover(store, PROJECT, "man-9", "rev-9", "seal", 1)["status"] == "SEALED"
    assert cutover(store, PROJECT, "man-9", "rev-9", "activate", 1, request_id="act-9", facts={"unique_lease": False})["status"] == "BUSY"
    assert store.generation == 1
    activated = cutover(
        store,
        PROJECT,
        "man-9",
        "rev-9",
        "activate",
        1,
        request_id="act-9",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert activated["status"] == "ACTIVATED" and store.generation == 2

    # post-cutover additions + simulated export interruption
    store._export_hook = lambda payload, directory: (_ for _ in ()).throw(RuntimeError("export interrupted"))
    do_commit(
        store,
        "post-new",
        [upsert("work", "t-post", {"stage": "implement", "continuation": "new after cutover", "ownerRole": "worker", "assignee": "w", "nextStep": "v2", "requiredInputs": [], "status": "open"})],
    )
    new_design_after = new_design_text + "\nNew paragraph after cutover.\n"
    pinned_after = store.pin_body(
        PROJECT,
        "design-1",
        repo="contract",
        commit="c3",
        path="docs/design-v3.md",
        content=new_design_after,
        parent_version=2,
        base_rev=2,
    )
    do_commit(
        store,
        "post-doc",
        body_refs=[{"id": "design-1", "version": pinned_after["version"], "baseRev": 2, "owner": {"kind": "design", "id": "design-1"}}],
    )
    cp_pending = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp_pending["status"] == "RECORDED_PENDING_UPDATE"
    assert snapshot_barrier(store, PROJECT, "handover")["allowed"] is False
    store._export_hook = None
    resumed = resume_pending_export(store, PROJECT)
    assert resumed["status"] == "READY"
    assert snapshot_barrier(store, PROJECT, "handover")["allowed"] is True

    # rollback with a lossy target keeps new head read-only and preserves new content/customization
    cp_latest = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    current_business = cp_latest["business"]
    lossy = cutover(
        store,
        PROJECT,
        "man-9",
        "rev-9",
        "rollback",
        2,
        request_id="rb-lossy",
        facts={
            "baseline_business": cp_pre2["business"],
            "rollback_target": cp_pre2["business"],
            "handover_complete": True,
            "customizations": [{"zone": 0, "text": "user customized section"}],
            "drafts": [{"id": "draft-after-cutover"}],
        },
    )
    assert lossy["status"] == "READ_ONLY_FORWARD_FIX"
    assert store.phase == "read_only"
    assert_error(
        lambda: do_commit(store, "ro-write", [upsert("work", "t-post", {"status": "open"}, expected_rev=1)]),
        READ_ONLY_CODE,
    )
    rows = store.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t-post" for r in rows)
    assert any(r["kind"] == "work" and r["id"] == "t-pre" for r in rows)
    # customization zone content untouched and new long-term text preserved
    stored_latest = store.read_body(PROJECT, "design-1", 3).decode("utf-8")
    assert "New paragraph after cutover." in stored_latest
    assert customization_zones(stored_latest)[0]["content"].strip() == "user customized section"
    assert lossy["preserved"]["customizations"] == [{"zone": 0, "text": "user customized section"}]

    sub = tmp_path / "success"
    sub.mkdir()
    store2, work2 = _seed_rich_store(sub)
    cp0 = checkpoint(store2, PROJECT, store2.snapshot(PROJECT)["seq"])
    assert cutover(store2, PROJECT, "man-9", "rev-9", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store2, PROJECT, "man-9", "rev-9", "seal", 1)["status"] == "SEALED"
    activated2 = cutover(
        store2,
        PROJECT,
        "man-9",
        "rev-9",
        "activate",
        1,
        request_id="act-ok",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert activated2["status"] == "ACTIVATED"
    assert store2.generation == 2
    do_commit(
        store2,
        "v2",
        [upsert("work", "t-v2", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "nextStep": "v2", "requiredInputs": [], "status": "open"})],
    )
    cp_v2 = checkpoint(store2, PROJECT, store2.snapshot(PROJECT)["seq"])
    success = cutover(
        store2,
        PROJECT,
        "man-9",
        "rev-9",
        "rollback",
        2,
        request_id="rb-ok",
        facts={"rollback_target": cp_v2["business"], "handover_complete": True, "drafts": [{"id": "d1"}]},
    )
    assert success["status"] == "ROLLED_BACK"
    assert store2.generation == 3
    rows2 = store2.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t-v2" for r in rows2)
    assert success["preserved"]["unregisteredDrafts"] == [{"id": "d1"}]
    assert_error(
        lambda: do_commit(store2, "old-gen", [upsert("work", "t-v2", {"status": "open"}, expected_rev=1)], generation=2),
        EXPIRED,
    )


# ------------------------------------------------------------------ N1
def test_n1_migrate_rebuild_verify_body_and_rebind_write_point(tmp_path):
    work = tmp_path / "contract"
    write_doc(
        work,
        "docs/req.md",
        "---\nid: REQ-0033\ntype: requirement\nstatus: effective\n---\n# REQ-0033\nSee [design](design.md).\n",
    )
    write_doc(
        work,
        "docs/design.md",
        "---\nid: design-1\ntype: design\nstatus: effective\n---\n# Design v1\nSee [req](req.md).\n",
    )
    store = make_store(tmp_path, work_root=work, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "n1",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "t1 continuation",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "implement",
                    "requiredInputs": [{"id": "in-req", "version": 1, "satisfied": True}],
                    "status": "open",
                },
            ),
            upsert(
                "dependency",
                "p1",
                {
                    "artifactId": "p1",
                    "applicableVersion": "1.5.0",
                    "conclusion": "p1 interface delivered",
                    "summary": "p1 result",
                    "refs": [{"logicalId": "p1", "digest": "d-p1"}],
                    "status": "delivered",
                    "applicabilityVerified": True,
                },
            ),
            upsert("task_package", "old-pkg", {"raw": "not imported"}),
        ],
    )
    for body_id, path, owner in (
        ("REQ-0033", "docs/req.md", {"kind": "requirement", "id": "REQ-0033"}),
        ("design-1", "docs/design.md", {"kind": "design", "id": "design-1"}),
    ):
        pinned = store.pin_body(
            PROJECT, body_id, repo="contract", commit="c1", path=path, approved_paths=["docs/**"]
        )
        do_commit(
            store,
            f"assoc-{body_id}",
            body_refs=[{"id": body_id, "version": pinned["version"], "owner": owner}],
        )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp["status"] == "READY"
    # old write point is sealed then handed over to the new generation
    assert cutover(store, PROJECT, "n1-manifest", "n1-rev", "prepare", 1)["status"] == "PREPARED"
    assert cutover(store, PROJECT, "n1-manifest", "n1-rev", "seal", 1)["status"] == "SEALED"
    assert_error(
        lambda: do_commit(store, "old-end", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
        SEALED,
    )
    act = cutover(
        store,
        PROJECT,
        "n1-manifest",
        "n1-rev",
        "activate",
        1,
        request_id="n1-act",
        facts={"unique_lease": True, "isolation_proof": True},
    )
    assert act["status"] == "ACTIVATED" and store.generation == 2
    assert snapshot_barrier(store, PROJECT, "handover")["allowed"] is True

    # rebuild in an empty directory from documents + effective snapshot only
    docs = _document_set(work)
    rebuilt_result = rebuild(docs, cp, tmp_path / "pc2-rebuild")
    assert rebuilt_result["status"] == "REBUILT" and rebuilt_result["snapshotMatches"] is True
    assert rebuilt_result["comparison"]["todos"]["match"] is True
    assert rebuilt_result["comparison"]["dependencies"]["match"] is True
    rebuilt = StateStore(PROJECT, tmp_path / "pc2-rebuild" / "state.sqlite", create=False)
    rebuilt._authorizer = registry_authorizer(rebuilt)
    try:
        assert rebuilt.read_body(PROJECT, "design-1", 1) == (work / "docs/design.md").read_bytes()
        assert rebuilt.read_body(PROJECT, "REQ-0033", 1) == (work / "docs/req.md").read_bytes()
        assert rebuilt.list_leases(PROJECT) == [] and rebuilt.list_permissions(PROJECT) == []
        assert_error(
            lambda: do_commit(rebuilt, "old-session", [upsert("work", "t1", {"status": "open"}, expected_rev=1)]),
            DENIED,
        )
        rebind_session(rebuilt, PROJECT, "worker-2", "rebuilt-session", operations=("commit",))
        ok = do_commit(
            rebuilt,
            "rebuilt-write",
            [upsert("work", "t1", {"status": "open", "nextStep": "re-bound and claimed"}, expected_rev=1)],
            actor="worker-2",
            session="rebuilt-session",
        )
        assert ok["newRev"]["work:t1"] == 2
    finally:
        rebuilt.close()

    # missing p1 applicability: list a re-verification instead of blocking other work
    sub = tmp_path / "missing-p1"
    sub.mkdir()
    store2 = make_store(sub, export_dir=sub / "exports")
    bootstrap_project(store2)
    do_commit(
        store2,
        "p1-unverified",
        [
            upsert("work", "t1", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "nextStep": "go", "requiredInputs": [], "status": "open"}),
            upsert("dependency", "p1", {"artifactId": "p1", "applicableVersion": "unknown", "conclusion": "delivered but unverified", "status": "delivered", "applicabilityVerified": False}),
        ],
    )
    cp_missing = checkpoint(store2, PROJECT, store2.snapshot(PROJECT)["seq"])
    gap = [g for g in cp_missing["business"]["inputGaps"] if g.get("reason") == "PENDING_REVERIFICATION"]
    assert gap and gap[0]["dependencyId"] == "p1"
    assert "re-verify" in gap[0]["revalidate"]
    assert [t["id"] for t in cp_missing["business"]["todos"]] == ["t1"]
    rebuilt_missing = rebuild({"project.json": json.dumps(_project_json()).encode("utf-8")}, cp_missing, tmp_path / "p1-rebuilt")
    assert rebuilt_missing["status"] == "REBUILT"
    assert any(g.get("reason") == "PENDING_REVERIFICATION" for g in rebuilt_missing["gaps"])


# ------------------------------------------------------------------ R6
def test_r6_exit_barriers_unknown_release_result_and_protected_rollback(tmp_path):
    from test_state_store_cutover import _post_activation_store

    store, cp2 = _post_activation_store(tmp_path / "r6")
    # closed/finished facts with exported snapshot pass close/handover/exit barriers
    barrier = snapshot_barrier(store, PROJECT, "exit")
    assert barrier["allowed"] is True and barrier["snapshotId"] == cp2["snapshotId"]
    for purpose in ("close", "handover"):
        assert snapshot_barrier(store, PROJECT, purpose)["allowed"] is True

    # new business fact without a new recovery point fails the exit barrier
    do_commit(
        store,
        "post-exit-fact",
        [upsert("work", "t-exit", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "nextStep": "go", "requiredInputs": [], "status": "open"})],
    )
    stale_barrier = snapshot_barrier(store, PROJECT, "exit")
    assert stale_barrier["allowed"] is False and stale_barrier["code"] == RECOVERY_POINT_PENDING
    cp3 = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert cp3["status"] == "READY"
    assert snapshot_barrier(store, PROJECT, "exit")["allowed"] is True

    # rollback blocked by unknown release result stays read-only and preserves new v2
    current = cp3["business"]
    unknown = cutover(
        store,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="r6-rb-unknown",
        facts={
            "baseline_business": current,
            "rollback_target": current,
            "handover_complete": True,
            "unknown_side_effects": [{"effect": "release tag result unknown"}],
            "customizations": [{"zone": 0, "content": "c1"}],
        },
    )
    assert unknown["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "unknown_side_effects" for b in unknown["blockers"])
    assert store.phase == "read_only"
    assert store.read_body(PROJECT, "doc-v1", 2).decode("utf-8").endswith("new v2 body\n")
    rows = store.snapshot(PROJECT)["rows"]
    assert any(r["kind"] == "work" and r["id"] == "t-exit" for r in rows)
    assert any(r["kind"] == "work" and r["id"] == "t2-new" for r in rows)

    # forged stages without an activated cutover state are rejected
    fresh_dir = tmp_path / "forged"
    fresh_dir.mkdir()
    fresh = make_store(fresh_dir)
    bootstrap_project(fresh)
    assert cutover(fresh, PROJECT, "m", "r", "seal", 1)["status"] == "INVALID_STAGE"
    assert cutover(fresh, PROJECT, "m", "r", "activate", 1)["status"] == "INVALID_STAGE"
    assert cutover(fresh, PROJECT, "m", "r", "rollback", 1)["status"] == "INVALID_STAGE"

    # second store: user refusal blocks compatible copy; success preserves v2 and requires fresh generation
    sub = tmp_path / "r6-ok"
    sub.mkdir()
    store2, cp_ok = _post_activation_store(sub)
    current_ok = cp_ok["business"]
    refused = cutover(
        store2,
        PROJECT,
        "man-1",
        "rev-src",
        "rollback",
        2,
        request_id="r6-refused",
        facts={"baseline_business": current_ok, "rollback_target": current_ok, "handover_complete": True, "user_refused": True},
    )
    assert refused["status"] == "READ_ONLY_FORWARD_FIX"
    assert any(b["reason"] == "user_refused" for b in refused["blockers"])
    assert store2.phase == "read_only"
    # read-only still permits reading the preserved new content
    assert store2.read_body(PROJECT, "doc-v1", 2).decode("utf-8").endswith("new v2 body\n")
    assert_error(
        lambda: do_commit(store2, "refused-write", [upsert("work", "t2-new", {"status": "open"}, expected_rev=1)]),
        READ_ONLY_CODE,
    )
