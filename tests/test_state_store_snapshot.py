"""Checkpoint, export/barrier, and rebuild tests (SPEC-R5-STORE)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from meta_flow.state_store import (
    CHECKPOINT_SCHEMA,
    CORRUPT_CHECKPOINT,
    DENIED,
    PROJECT_MISMATCH,
    QUARANTINE,
    RECOVERY_POINT_PENDING,
    STALE_EXPORT,
    STALE_SEQ,
    TARGET_NOT_EMPTY,
    UNKNOWN_SCHEMA,
    StateStore,
    checkpoint,
    digest_of,
    export_checkpoint,
    mark_synced,
    rebuild,
    rebind_session,
    registry_authorizer,
    resume_pending_export,
    snapshot_barrier,
    snapshot_status,
)
from meta_flow.state_store.cutover import _recovery_baseline  # noqa: F401  (import check)
from test_state_store_support import (
    PROJECT,
    assert_error,
    bootstrap_project,
    do_commit,
    make_store,
    upsert,
    write_doc,
)


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _project_json(project: str = PROJECT) -> dict:
    return {"format": "meta-flow-project/1", "projectId": project}


def _document_set(work_root: Path, extra: dict | None = None) -> dict:
    docs = {}
    for path in sorted(work_root.rglob("*")):
        if path.is_file():
            docs[path.relative_to(work_root).as_posix()] = path.read_bytes()
    docs["project.json"] = json.dumps(_project_json()).encode("utf-8")
    if extra:
        docs.update(extra)
    return docs


def _seed_rich_store(tmp_path: Path):
    work = tmp_path / "work"
    write_doc(
        work,
        "docs/req.md",
        "---\nid: REQ-0033\ntype: requirement\nstatus: effective\n---\n# REQ-0033\nSee [decision](decision.md).\n",
    )
    write_doc(
        work,
        "docs/decision.md",
        "---\nid: ADR-013\ntype: adr\nstatus: accepted\n---\n# ADR-013\nBack to [req](req.md).\n",
    )
    write_doc(
        work,
        "docs/goal.md",
        "---\nid: g1\ntype: goal\nstatus: active\n---\n# Goal\n",
    )
    write_doc(
        work,
        "docs/design.md",
        "---\nid: design-1\ntype: design\nstatus: effective\n---\n# Design\nSee [req](req.md).\n"
        "<!-- custom:start -->\nuser customized section\n<!-- custom:end -->\n",
    )
    write_doc(
        work,
        "docs/evidence/g0.md",
        "---\nid: g0-ev\ntype: evidence\n---\n# Prior acceptance evidence g0\n",
    )
    evidence_digest = _sha256(work / "docs/evidence/g0.md")
    store = make_store(tmp_path, work_root=work, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "assets",
        [
            upsert(
                "work",
                "t1",
                {
                    "stage": "implement",
                    "continuation": "SP-01 StateStore",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "implement snapshot",
                    "requiredInputs": [{"id": "in-req", "version": 1, "docRef": {"id": "REQ-0033", "version": 1}}],
                    "blocker": None,
                    "status": "open",
                },
            ),
            upsert(
                "responsibility",
                "resp-1",
                {"scope": "meta-flow", "role": "worker", "assignee": "worker-1", "workRefs": ["t1"], "status": "active"},
            ),
            upsert(
                "dependency",
                "dep-p1",
                {
                    "artifactId": "p1",
                    "applicableVersion": "1.5.0",
                    "conclusion": "interface artifact delivered",
                    "summary": "p1 only carries its delivered result",
                    "refs": [{"logicalId": "p1", "digest": "d-p1"}],
                    "status": "delivered",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "conclusion",
                "c-g0",
                {
                    "capability": "StateStore baseline",
                    "acceptanceDecision": "PASS",
                    "applicableVersion": "1.5.0",
                    "requirementRefs": ["REQ-0033"],
                    "evidence": [{"logicalId": "g0-ev", "digest": evidence_digest}],
                    "pendingExternalActions": [
                        {"action": "publish", "owner": "manager", "status": "pending"}
                    ],
                    "status": "effective",
                },
            ),
        ],
        evidence_refs=[{"logicalId": "ev-assets", "digest": "d-ev"}],
    )
    for body_id, path, owner in (
        ("REQ-0033", "docs/req.md", {"kind": "requirement", "id": "REQ-0033"}),
        ("ADR-013", "docs/decision.md", {"kind": "decision", "id": "ADR-013"}),
        ("g1", "docs/goal.md", {"kind": "goal", "id": "g1"}),
        ("design-1", "docs/design.md", {"kind": "design", "id": "design-1"}),
    ):
        pinned = store.pin_body(
            PROJECT,
            body_id,
            repo="contract",
            commit="c1",
            path=path,
            approved_paths=["docs/**"],
        )
        do_commit(
            store,
            f"assoc-{body_id}",
            body_refs=[{"id": body_id, "version": pinned["version"], "owner": owner}],
        )
    return store, work


# ------------------------------------------------------------------ checkpoint
def test_checkpoint_contract_unchanged_exclusions_and_status(tmp_path):
    store = make_store(tmp_path, export_dir=tmp_path / "exports")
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
                    "continuation": "continue t1",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-1",
                    "nextStep": "write code",
                    "requiredInputs": [{"id": "in-1", "version": 1, "satisfied": True}],
                    "blocker": None,
                    "status": "open",
                },
            ),
            upsert("work", "t-old", {"stage": "done", "status": "closed", "continuation": "closed task detail"}),
            upsert("task_package", "old-packet", {"payload": "old task package"}),
            upsert("heartbeat", "hb-1", {"state": "working"}),
            upsert("log", "log-1", {"line": "runtime log"}),
            upsert("verification_original", "vo-1", {"raw": "historical original"}),
            upsert("defect_fixture", "fx-1", {"raw": "T107 fixture"}),
            upsert(
                "dependency",
                "d-p1",
                {
                    "artifactId": "p1",
                    "applicableVersion": "1.5.0",
                    "conclusion": "delivered interface",
                    "summary": "p1 result only",
                    "refs": [{"logicalId": "p1", "digest": "d1"}],
                    "status": "delivered",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "conclusion",
                "c1",
                {
                    "capability": "store",
                    "acceptanceDecision": "PASS",
                    "applicableVersion": "1.5.0",
                    "evidence": [{"logicalId": "ev-1", "digest": "d-ev"}],
                    "pendingExternalActions": [{"action": "push", "owner": "manager"}],
                    "status": "effective",
                },
            ),
        ],
    )
    seq = store.snapshot(PROJECT)["seq"]
    cp = checkpoint(store, PROJECT, seq)
    for key in (
        "schema",
        "projectId",
        "snapshotId",
        "revision",
        "parentDigest",
        "bodyRefs",
        "business",
        "digest",
    ):
        assert key in cp
    assert cp["schema"] == CHECKPOINT_SCHEMA
    assert cp["projectId"] == PROJECT
    assert cp["snapshotId"].startswith("snap-")
    assert cp["revision"] == 1 and cp["parentDigest"] == "genesis"
    assert cp["status"] == "READY" and cp["pendingExport"] is False

    business = cp["business"]
    assert [t["id"] for t in business["todos"]] == ["t1"]
    assert [d["id"] for d in business["dependencies"]] == ["d-p1"]
    assert [c["id"] for c in business["effectiveConclusions"]] == ["c1"]
    assert [g["id"] for g in business["goals"]] == ["g1"]
    assert business["effectiveConclusions"][0]["pendingExternalActions"][0]["action"] == "push"
    serialized = json.dumps(business, sort_keys=True)
    for forbidden in ("old-packet", "old task package", "closed task detail", "hb-1", "log-1", "vo-1", "fx-1"):
        assert forbidden not in serialized

    # repeated checkpoint without business change keeps the same revision
    again = checkpoint(store, PROJECT, seq)
    assert again["status"] == "UNCHANGED"
    assert again["revision"] == 1 and again["snapshotId"] == cp["snapshotId"] and again["digest"] == cp["digest"]

    # runtime-only events (heartbeat/log) do not create a new effective snapshot
    do_commit(store, "runtime", [upsert("heartbeat", "hb-2", {"state": "working"})])
    seq2 = store.snapshot(PROJECT)["seq"]
    runtime_cp = checkpoint(store, PROJECT, seq2)
    assert runtime_cp["status"] == "UNCHANGED" and runtime_cp["revision"] == 1

    # a business fact change creates a new revision with parent digest
    do_commit(store, "progress", [upsert("work", "t1", {"status": "open", "nextStep": "review"}, expected_rev=1)])
    seq3 = store.snapshot(PROJECT)["seq"]
    cp2 = checkpoint(store, PROJECT, seq3)
    assert cp2["revision"] == 2
    assert cp2["parentDigest"] == cp["digest"]
    assert cp2["digest"] != cp["digest"]
    assert checkpoint(store, PROJECT, seq3)["status"] == "UNCHANGED"
    assert_error(lambda: checkpoint(store, PROJECT, seq), STALE_SEQ)

    # status separates runtime revision, local snapshot and last synced
    status = snapshot_status(store, PROJECT)
    assert status["runtimeRevision"] == seq3
    assert status["runtimeRevision"] != status["localSnapshot"]["revision"]
    assert status["lastSynced"] is None
    assert status["pendingExport"] is False
    assert status["businessMatchesSnapshot"] is True
    assert_error(
        lambda: mark_synced(store, PROJECT, snapshot_id=cp2["snapshotId"], digest=cp2["digest"], authorized_by=""),
        DENIED,
    )
    record = mark_synced(
        store, PROJECT, snapshot_id=cp2["snapshotId"], digest=cp2["digest"], authorized_by="user"
    )
    assert record["authorizedBy"] == "user"
    status2 = snapshot_status(store, PROJECT)
    assert status2["lastSynced"]["snapshotId"] == cp2["snapshotId"]
    assert_error(
        lambda: mark_synced(store, PROJECT, snapshot_id=cp["snapshotId"], digest=cp["digest"], authorized_by="user"),
        STALE_EXPORT,
    )


def test_checkpoint_quarantine_wrong_project_version_and_core_relation(tmp_path):
    sub = tmp_path / "sub1"
    sub.mkdir()
    store = make_store(sub)
    bootstrap_project(store)
    do_commit(store, "bad-project", [upsert("work", "tx", {"projectId": "other-project", "status": "open"})])
    exc = assert_error(lambda: checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"]), QUARANTINE)
    assert any(r["reason"] == "wrong_project" for r in exc.details["reasons"])

    sub2 = tmp_path / "sub2"
    sub2.mkdir()
    store2 = make_store(sub2, project="proj-B")
    bootstrap_project(store2, project="proj-B")
    do_commit(
        store2,
        "bad-version",
        [upsert("requirement", "REQ-X", {"title": "x", "status": "effective", "version": "9.9.9"})],
    )
    exc2 = assert_error(
        lambda: checkpoint(store2, "proj-B", store2.snapshot("proj-B")["seq"]), QUARANTINE
    )
    assert any(r["reason"] == "conflicting_version" for r in exc2.details["reasons"])

    sub3 = tmp_path / "sub3"
    sub3.mkdir()
    store3 = make_store(sub3, project="proj-C")
    do_commit(
        store3,
        "bad-relation",
        [
            upsert(
                "project",
                "proj-C",
                {
                    "version": "1.5.0",
                    "requirementRefs": ["REQ-MISSING"],
                    "decisionRefs": [],
                },
            )
        ],
    )
    exc3 = assert_error(
        lambda: checkpoint(store3, "proj-C", store3.snapshot("proj-C")["seq"]), QUARANTINE
    )
    assert any(r["reason"] == "core_relation_unlocatable" for r in exc3.details["reasons"])


def test_checkpoint_input_gaps_owner_dependency_cycles_and_conflicts(tmp_path):
    store = make_store(tmp_path, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "gaps",
        [
            upsert(
                "work",
                "t2",
                {
                    "stage": "rework",
                    "continuation": "rework t2",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-2",
                    "nextStep": "fix review",
                    "requiredInputs": [
                        {
                            "id": "in-spec-2",
                            "version": "v1",
                            "satisfied": False,
                            "supplementBy": "designer-1",
                            "source": "contract/specs",
                            "revalidate": "attach spec and re-claim t2",
                        }
                    ],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t3",
                {
                    "stage": "design",
                    "continuation": "no owner yet",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": None,
                    "nextStep": "assign owner",
                    "requiredInputs": [],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t4",
                {"stage": "implement", "ownerRole": "worker", "assignee": "w", "requiredInputs": [], "status": "open"},
            ),
            upsert(
                "work",
                "t5",
                {"stage": "implement", "ownerRole": "worker", "assignee": "w", "requiredInputs": [], "status": "open"},
            ),
            upsert(
                "dependency",
                "d-cycle-a",
                {
                    "workId": "t4",
                    "predecessorWorkId": "t5",
                    "applicableVersion": "1.5.0",
                    "conclusion": "open",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "dependency",
                "d-cycle-b",
                {
                    "workId": "t5",
                    "predecessorWorkId": "t4",
                    "applicableVersion": "1.5.0",
                    "conclusion": "open",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "dependency",
                "d-ok",
                {
                    "artifactId": "p1",
                    "applicableVersion": "1.5.0",
                    "conclusion": "delivered interface result",
                    "summary": "p1",
                    "status": "delivered",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "dependency",
                "d-pending",
                {
                    "artifactId": "p2",
                    "applicableVersion": "unknown",
                    "conclusion": "delivered but applicability unproven",
                    "status": "delivered",
                    "applicabilityVerified": False,
                },
            ),
            upsert(
                "dependency",
                "d-edge-1",
                {
                    "workId": "t2",
                    "openPredecessorId": "t3",
                    "applicableVersion": "1.5.0",
                    "conclusion": "open",
                    "applicabilityVerified": True,
                },
            ),
            upsert(
                "dependency",
                "d-edge-2",
                {
                    "workId": "t2",
                    "openPredecessorId": "t3",
                    "applicableVersion": "1.6.0",
                    "conclusion": "open",
                    "applicabilityVerified": True,
                },
            ),
        ],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    business = cp["business"]
    gaps = business["inputGaps"]
    missing_input = [g for g in gaps if g.get("reason") == "INPUT_GAP"]
    assert len(missing_input) == 1
    gap = missing_input[0]
    assert gap["workId"] == "t2" and gap["inputId"] == "in-spec-2"
    assert gap["supplementBy"] == "designer-1"
    assert gap["source"] == "contract/specs"
    assert "re-claim t2" in gap["revalidate"]
    assert gap["blockedStep"] == "rework"
    assert any(g.get("reason") == "MISSING_OWNER" and g["workId"] == "t3" and g["to"] == "Manager" for g in gaps)
    assert any(g.get("reason") == "PENDING_REVERIFICATION" and g.get("dependencyId") == "d-pending" for g in gaps)
    assert any(d["id"] == "d-ok" for d in business["dependencies"])
    # other work can continue: t2, t3 still listed despite gaps
    assert {"t2", "t3", "t4", "t5"} <= {t["id"] for t in business["todos"]}
    # cycle and conflicting edges are not dispatchable
    assert business["cycles"]
    blocked = {(b["workId"], b["reason"]) for b in business["dispatchBlocked"]}
    assert ("t4", "dependency_cycle") in blocked and ("t5", "dependency_cycle") in blocked
    assert ("t2", "conflicting_edges") in blocked

    # supplementing the missing input removes only that gap at the next snapshot
    do_commit(
        store,
        "supplement",
        [
            upsert(
                "work",
                "t2",
                {
                    "stage": "rework",
                    "continuation": "rework t2",
                    "scope": "meta-flow",
                    "ownerRole": "worker",
                    "assignee": "worker-2",
                    "nextStep": "fix review",
                    "requiredInputs": [{"id": "in-spec-2", "version": "v1", "satisfied": True, "present": True}],
                    "status": "open",
                },
                expected_rev=1,
            )
        ],
    )
    cp2 = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    assert not any(
        g.get("reason") == "INPUT_GAP" and g.get("workId") == "t2" for g in cp2["business"]["inputGaps"]
    )
    assert cp2["revision"] == cp["revision"] + 1


def test_checkpoint_pending_export_barrier_resume_and_stale_export(tmp_path):
    state = {"fail": 1}

    def hook(payload, directory):
        if state["fail"] > 0:
            state["fail"] -= 1
            raise RuntimeError("simulated export interruption")

    store = make_store(tmp_path, export_dir=tmp_path / "exports", export_hook=hook)
    bootstrap_project(store)
    do_commit(
        store,
        "w1",
        [upsert("work", "t1", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "status": "open"})],
    )
    seq = store.snapshot(PROJECT)["seq"]
    cp = checkpoint(store, PROJECT, seq)
    assert cp["status"] == "RECORDED_PENDING_UPDATE"
    assert cp["message"] == "已记录，恢复点待更新"
    assert cp["pendingExport"] is True
    assert cp["revision"] == 1
    status = snapshot_status(store, PROJECT)
    assert status["pendingExport"] is True and status["localSnapshot"]["exported"] is False
    for purpose in ("close", "handover", "exit"):
        barrier = snapshot_barrier(store, PROJECT, purpose)
        assert barrier["allowed"] is False and barrier["code"] == RECOVERY_POINT_PENDING

    resumed = resume_pending_export(store, PROJECT)
    assert resumed["status"] == "READY" and resumed["pendingExport"] is False
    assert resumed["revision"] == 1
    assert snapshot_status(store, PROJECT)["localSnapshot"]["exported"] is True
    assert snapshot_barrier(store, PROJECT, "handover")["allowed"] is True
    exported = json.loads((tmp_path / "exports" / "current.json").read_text(encoding="utf-8"))
    assert exported["revision"] == 1 and exported["digest"] == cp["digest"]
    assert (tmp_path / "exports" / "checkpoint-r1.json").exists()

    # business change makes the old snapshot stale for the barrier
    do_commit(
        store,
        "w2",
        [upsert("work", "t1", {"stage": "implement", "ownerRole": "worker", "assignee": "w", "status": "open", "nextStep": "go"}, expected_rev=1)],
    )
    barrier = snapshot_barrier(store, PROJECT, "exit")
    assert barrier["allowed"] is False and barrier["code"] == RECOVERY_POINT_PENDING
    seq2 = store.snapshot(PROJECT)["seq"]
    cp2 = checkpoint(store, PROJECT, seq2)
    assert cp2["revision"] == 2 and cp2["parentDigest"] == cp["digest"]
    # previous readable version is retained
    assert (tmp_path / "exports" / "checkpoint-r1.json").exists()
    assert (tmp_path / "exports" / "checkpoint-r2.json").exists()
    assert snapshot_barrier(store, PROJECT, "exit")["allowed"] is True

    # stale export cannot overwrite the newer head
    assert_error(lambda: export_checkpoint(store, PROJECT, revision=1), STALE_EXPORT)


# ---------------------------------------------------------------------- rebuild
def test_rebuild_twice_matches_business_and_old_rights_ineffective(tmp_path):
    store, work = _seed_rich_store(tmp_path)
    seq = store.snapshot(PROJECT)["seq"]
    cp = checkpoint(store, PROJECT, seq)
    assert cp["bodyRefs"] and all(
        {"id", "version", "path", "digest"} <= set(ref) for ref in cp["bodyRefs"]
    )
    assert [ref["id"] for ref in cp["bodyRefs"]] == sorted(ref["id"] for ref in cp["bodyRefs"])

    docs = _document_set(work)
    target1 = tmp_path / "rebuilt-1"
    target2 = tmp_path / "rebuilt-2"
    r1 = rebuild(docs, cp, target1)
    r2 = rebuild(docs, cp, target2)
    assert r1["status"] == "REBUILT" and r2["status"] == "REBUILT"
    assert r1["businessDigest"] == r2["businessDigest"]
    assert r1["snapshotMatches"] is True
    assert r1["snapshotDigest"] == cp["digest"]
    for category in ("goals", "decisions", "todos", "dependencies", "responsibilities", "acceptanceConclusions"):
        assert r1["comparison"][category]["match"] is True, category
    assert r1["comparison"]["bodyRefs"]["match"] is True
    assert r1["gaps"] == []
    assert r1["leases"] == [] and r1["permissions"] == []
    assert r1["recoverySource"]["sourceSnapshotId"] == cp["snapshotId"]
    assert r1["recoverySource"]["generation"] == 1
    assert r1["verifiability"][0]["reverified"] is False
    assert r1["verifiability"][0]["evidence"][0]["available"] is True
    assert r1["verifiability"][0]["pendingExternalActions"][0]["verification"] == "external_effect_unknown_verify_first"
    # fresh index and current view generated in the rebuilt target
    index = json.loads((target1 / "index.json").read_text(encoding="utf-8"))
    view = json.loads((target1 / "view.json").read_text(encoding="utf-8"))
    assert index["projectId"] == PROJECT and index["snapshotId"] == cp["snapshotId"]
    assert "work" in index["ids"] and "t1" in index["ids"]["work"]
    assert view["projectId"] == PROJECT and view["rows"]
    assert r1["indexPath"].endswith("index.json") and r1["viewPath"].endswith("view.json")

    # rebuilt store: old session has no permission; re-binding grants a fresh one
    store_rebuilt = StateStore(PROJECT, target1 / "state.sqlite", create=False)
    store_rebuilt._authorizer = registry_authorizer(store_rebuilt)
    assert store_rebuilt.list_leases(PROJECT) == []
    assert store_rebuilt.list_permissions(PROJECT) == []
    assert store_rebuilt.has_permission(PROJECT, "worker-1", "sess-1", "commit") is False
    denied = assert_error(
        lambda: do_commit(
            store_rebuilt,
            "old-session",
            [upsert("work", "t1", {"status": "open", "nextStep": "x"}, expected_rev=1)],
        ),
        "DENIED",
    )
    assert denied.rule == "permission registry"
    rebind_session(store_rebuilt, PROJECT, "worker-2", "sess-new", operations=("commit", "read"))
    ok = do_commit(
        store_rebuilt,
        "new-session",
        [upsert("work", "t1", {"status": "open", "nextStep": "continue after rebuild"}, expected_rev=1)],
        actor="worker-2",
        session="sess-new",
    )
    assert ok["newRev"]["work:t1"] == 2
    assert store_rebuilt.check_event_replay(PROJECT)["status"] == "OK"
    store_rebuilt.close()
    # source store was never used by rebuild and remains consistent
    assert store.check_event_replay(PROJECT)["status"] == "OK"


def test_rebuild_quarantine_validation_matrix(tmp_path):
    store, work = _seed_rich_store(tmp_path)
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    docs = _document_set(work)

    # target must be empty
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "x.txt").write_text("x")
    assert_error(lambda: rebuild(docs, cp, non_empty), TARGET_NOT_EMPTY)

    # corrupt snapshot digest
    corrupt = json.loads(json.dumps(cp))
    corrupt["business"]["todos"][0]["nextStep"] = "tampered"
    t_corrupt = tmp_path / "q-corrupt"
    exc = assert_error(lambda: rebuild(docs, corrupt, t_corrupt), CORRUPT_CHECKPOINT)
    assert (t_corrupt / "quarantine.json").exists()
    assert any(r["reason"] == "corrupt_snapshot" for r in exc.details["reasons"])

    # unknown schema
    unknown = {"schema": "meta-flow-checkpoint/999", "projectId": PROJECT}
    assert_error(lambda: rebuild(docs, unknown, tmp_path / "q-schema"), UNKNOWN_SCHEMA)

    # project mismatch with document declaration
    docs_other = dict(docs)
    docs_other["project.json"] = json.dumps(_project_json("other-project")).encode("utf-8")
    assert_error(lambda: rebuild(docs_other, cp, tmp_path / "q-project"), PROJECT_MISMATCH)

    # same ID different content in the document set
    docs_dup = dict(docs)
    docs_dup["docs/dup.md"] = (
        "---\nid: REQ-0033\ntype: requirement\nstatus: effective\n---\n# Different content\n"
    ).encode("utf-8")
    exc_dup = assert_error(lambda: rebuild(docs_dup, cp, tmp_path / "q-dup"), QUARANTINE)
    assert any(r["reason"] == "same_id_different_content" for r in exc_dup.details["reasons"])

    # body digest mismatch
    docs_tampered = dict(docs)
    docs_tampered["docs/req.md"] = docs_tampered["docs/req.md"] + b"tampered"
    exc_body = assert_error(lambda: rebuild(docs_tampered, cp, tmp_path / "q-body"), QUARANTINE)
    assert any(r["reason"] == "body_digest_mismatch" for r in exc_body.details["reasons"])

    # defect fixture injected into formal manifest
    fixture_cp = json.loads(json.dumps(cp))
    fixture_cp["business"]["goals"].append({"id": "fx-1", "kind": "defect_fixture", "statement": "T107"})
    fixture_cp["digest"] = digest_of(
        {
            "schema": fixture_cp["schema"],
            "projectId": fixture_cp["projectId"],
            "bodyRefs": fixture_cp["bodyRefs"],
            "business": fixture_cp["business"],
        }
    )
    fixture_cp["snapshotId"] = "snap-" + fixture_cp["digest"][:24]
    exc_fx = assert_error(lambda: rebuild(docs, fixture_cp, tmp_path / "q-fixture"), QUARANTINE)
    assert any(r["reason"] == "fixture_in_formal_manifest" for r in exc_fx.details["reasons"])

    # missing relation endpoint
    rel_cp = json.loads(json.dumps(cp))
    rel_cp["business"]["relations"].append(
        {
            "rel": "goal_requires",
            "src": {"kind": "goal", "id": "g1"},
            "dst": {"kind": "requirement", "id": "REQ-UNKNOWN"},
            "validFrom": None,
            "validTo": None,
            "data": {},
        }
    )
    rel_cp["digest"] = digest_of(
        {
            "schema": rel_cp["schema"],
            "projectId": rel_cp["projectId"],
            "bodyRefs": rel_cp["bodyRefs"],
            "business": rel_cp["business"],
        }
    )
    rel_cp["snapshotId"] = "snap-" + rel_cp["digest"][:24]
    exc_rel = assert_error(lambda: rebuild(docs, rel_cp, tmp_path / "q-rel"), QUARANTINE)
    assert any(r["reason"] == "relation_endpoint_missing" for r in exc_rel.details["reasons"])

    # missing non-core body doc: ledger still built with an explicit gap
    docs_missing = dict(docs)
    del docs_missing["docs/design.md"]
    rebuilt = rebuild(docs_missing, cp, tmp_path / "rebuilt-gap")
    assert rebuilt["status"] == "REBUILT"
    assert any(g["reason"] == "MISSING_BODY" and g["id"] == "design-1" for g in rebuilt["gaps"])
    assert rebuilt["snapshotMatches"] is False
    assert rebuilt["leases"] == [] and rebuilt["permissions"] == []
    assert rebuilt["comparison"]["goals"]["match"] is True


def test_checkpoint_required_input_docref_missing_or_unassociated_is_input_gap(tmp_path):
    store = make_store(tmp_path, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "inputs",
        [
            upsert(
                "work",
                "t-unknown",
                {
                    "stage": "implement",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "nextStep": "wait",
                    "requiredInputs": [
                        {
                            "id": "in-unknown",
                            "version": 1,
                            "docRef": {"id": "SPEC-NOT-PINNED", "version": 1},
                        }
                    ],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t-unassociated",
                {
                    "stage": "implement",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "nextStep": "wait",
                    "requiredInputs": [
                        {
                            "id": "in-unassoc",
                            "version": 1,
                            "docRef": {"id": "SPEC-UNASSOCIATED", "version": 1},
                        }
                    ],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t-ok",
                {
                    "stage": "implement",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "nextStep": "go",
                    "requiredInputs": [
                        {"id": "in-ok", "version": 1, "docRef": {"id": "SPEC-ASSOCIATED", "version": 1}}
                    ],
                    "status": "open",
                },
            ),
        ],
    )
    # pinned but never associated -> still an input gap
    store.pin_body(
        PROJECT,
        "SPEC-UNASSOCIATED",
        repo="contract",
        commit="c1",
        path="docs/unassoc.md",
        content=b"---\nid: SPEC-UNASSOCIATED\n---\n# Unassociated\n",
        approved_paths=["docs/**"],
    )
    pinned = store.pin_body(
        PROJECT,
        "SPEC-ASSOCIATED",
        repo="contract",
        commit="c1",
        path="docs/assoc.md",
        content=b"---\nid: SPEC-ASSOCIATED\n---\n# Associated\n",
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc",
        body_refs=[
            {
                "id": "SPEC-ASSOCIATED",
                "version": pinned["version"],
                "owner": {"kind": "design", "id": "design-1"},
            }
        ],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    gaps = [g for g in cp["business"]["inputGaps"] if g["reason"] == "INPUT_GAP"]
    by_work = {g["workId"]: g for g in gaps}
    # docRef to a document that does not exist at all is also an input gap
    assert set(by_work) == {"t-unknown", "t-unassociated"}
    unknown_gap = by_work["t-unknown"]
    assert unknown_gap["inputId"] == "in-unknown" and unknown_gap["version"] == 1
    assert unknown_gap["supplementBy"] and unknown_gap["source"]
    assert "SPEC-NOT-PINNED@1" in unknown_gap["revalidate"]
    assert unknown_gap["blockedStep"] == "implement"
    assert "SPEC-UNASSOCIATED@1" in by_work["t-unassociated"]["revalidate"]
    assert "t-ok" not in by_work

    # pinning and associating the missing version clears only that gap
    pinned_unknown = store.pin_body(
        PROJECT,
        "SPEC-NOT-PINNED",
        repo="contract",
        commit="c1",
        path="docs/spec.md",
        content=b"---\nid: SPEC-NOT-PINNED\n---\n# Spec\n",
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-unknown",
        body_refs=[
            {
                "id": "SPEC-NOT-PINNED",
                "version": pinned_unknown["version"],
                "owner": {"kind": "design", "id": "design-1"},
            }
        ],
    )
    cp2 = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    remaining = {g["workId"] for g in cp2["business"]["inputGaps"] if g["reason"] == "INPUT_GAP"}
    assert remaining == {"t-unassociated"}


def test_checkpoint_non_open_work_is_not_effective_for_relations_or_bodies(tmp_path):
    store = make_store(tmp_path, export_dir=tmp_path / "exports")
    bootstrap_project(store)
    do_commit(
        store,
        "work-status",
        [
            upsert(
                "work",
                "t-open",
                {
                    "stage": "implement",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "requiredInputs": [],
                    "status": "open",
                },
            ),
            upsert(
                "work",
                "t-done",
                {
                    "stage": "done",
                    "ownerRole": "worker",
                    "assignee": "w",
                    "requiredInputs": [],
                    "status": "done",
                },
            ),
            {
                "kind": "relation",
                "rel": "depends_on",
                "src": {"kind": "work", "id": "t-open"},
                "dst": {"kind": "work", "id": "t-done"},
            },
        ],
    )
    store.pin_body(
        PROJECT,
        "doc-done",
        repo="contract",
        commit="c1",
        path="docs/done.md",
        content=b"---\nid: doc-done\n---\n# Done task doc\n",
        approved_paths=["docs/**"],
    )
    do_commit(
        store,
        "assoc-done",
        body_refs=[
            {"id": "doc-done", "version": 1, "owner": {"kind": "work", "id": "t-done"}}
        ],
    )
    cp = checkpoint(store, PROJECT, store.snapshot(PROJECT)["seq"])
    business = cp["business"]
    assert [t["id"] for t in business["todos"]] == ["t-open"]
    assert business["relations"] == []
    assert all(ref["id"] != "doc-done" for ref in cp["bodyRefs"])
