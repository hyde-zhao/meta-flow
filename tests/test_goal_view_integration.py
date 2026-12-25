"""Integration tests against real upstream modules (SP-01 StateStore, SP-02 ArtifactStore, SP-04 TaskFlow)."""

from __future__ import annotations

import hashlib
from dataclasses import replace

from test_goal_view_support import (
    SOURCE_REVS,
    customer_viewer,
    local_viewer,
    sample,
)

from meta_flow.artifact_store import ArtifactStore, ProjectConfig, save_project_config
from meta_flow.goal_view import (
    Acceptance,
    EvidenceItem,
    GoalView,
    TaskItem,
    evidence_from_artifact_store,
    source_from_state_snapshot,
)
from meta_flow.state_store import StateStore, digest_of
from meta_flow.task_flow import CloseRecord, TaskFlow, TaskState


def _text(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def test_task_flow_real_upstream_tasks_are_synced_and_closed_hidden():
    tf = TaskFlow()
    open_task = TaskState(
        project="p1",
        task_id="TF-OPEN",
        title="补测校验正文",
        owner="worker-a",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        stage="S1",
        round=1,
        rev=2,
        scope_paths=("src/a.py",),
        allowed_paths=("src/a.py",),
    )
    closed_task = TaskState(
        project="p1",
        task_id="TF-CLOSED",
        title="已完成历史任务",
        owner="worker-old",
        owner_role="worker",
        next_action="closed",
        result="accepted",
        open=False,
        close=CloseRecord(
            category="ACCEPTED",
            original_result="accepted",
            last_responsible="worker-old",
            close_reason="验收后正常关闭",
        ),
    )
    tf.register(open_task)
    tf.register(closed_task)
    # real TaskFlow open view is the upstream open-set authority
    upstream_open = {item["task_id"] for item in tf.views().list_tasks("p1").to_dict()["items"]}
    assert upstream_open == {"TF-OPEN"}
    view = GoalView("p1", sample("normal"))
    view.ApplyTaskFlow(
        tf,
        links={
            "TF-OPEN": {"requirement_ids": ("R1",), "capability_id": "C1", "goal_id": "G1"},
            "TF-CLOSED": {"requirement_ids": ("R1",), "capability_id": "C1", "goal_id": "G1"},
        },
        required_inputs={"TF-OPEN": [{"inputId": "IN-1", "available": False, "supplementOwner": "manager"}]},
        customer_summaries={"TF-OPEN": "校验正文持续交付"},
    )
    local_env = view.ReadViews("p1", "local", viewer=local_viewer())
    assert {item["itemId"] for item in local_env["openItems"]} == upstream_open
    item = local_env["openItems"][0]
    assert item["title"] == "补测校验正文"
    assert item["owner"] == "worker-a"
    assert item["round"] == 1 and item["rev"] == 2
    assert item["scopePaths"] == ["src/a.py"]
    assert item["requiredInputs"][0]["inputId"] == "IN-1"
    assert any("IN-1" in blocker for blocker in item["blockers"])
    env_text = _text(local_env)
    assert "TF-CLOSED" not in env_text
    assert "验收后正常关闭" not in env_text
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    customer_ids = {item["itemId"] for item in customer_env["openItems"]}
    assert customer_ids == {"TF-OPEN"}
    assert "TF-CLOSED" not in _text(customer_env)
    assert "src/a.py" not in _text(customer_env)
    # deterministic TaskFlow integration snapshot export/rebuild
    payload = view.export_snapshot()
    rebuilt = GoalView.from_snapshot("p1", payload)
    assert _text(rebuilt.ReadViews("p1", "local", viewer=local_viewer())) == _text(local_env)


def test_state_store_real_snapshot_rows_build_valid_views(tmp_path):
    store = StateStore("p1", tmp_path / "state.db")
    try:
        base = sample("normal")
        open_task = TaskItem(
            project="p1",
            task_id="SS-OPEN",
            title="补测校验正文",
            owner="worker-a",
            owner_role="worker",
            next_action="execute",
            result="in_progress",
            capability_id="C1",
            goal_id="G1",
            requirement_ids=("R1",),
            scope_paths=("src/ss.py",),
            allowed_paths=("src/ss.py",),
            customer_visible=True,
            customer_summary="校验正文持续交付",
        )
        closed_task = TaskItem(
            project="p1",
            task_id="SS-CLOSED",
            title="旧关闭任务",
            owner="worker-old",
            owner_role="worker",
            next_action="closed",
            result="accepted",
            open=False,
            closed_category="ACCEPTED",
            close_reason="旧任务已关闭原因",
        )
        changes = []
        for kind, rows in (
            ("goal", [goal.to_dict() for goal in base.goals]),
            ("capability", [cap.to_dict() for cap in base.capabilities]),
            ("requirement", [req.to_dict() for req in base.requirements]),
            ("spec", [spec.to_dict() for spec in base.specs]),
            ("acceptance", [acc.to_dict() for acc in base.acceptances]),
            ("evidence", [ev.to_dict() for ev in base.evidence]),
            ("decision", [dec.to_dict() for dec in base.decisions]),
            ("task", [open_task.to_dict(), closed_task.to_dict()]),
        ):
            for row in rows:
                data = dict(row)
                row_id = (
                    data.get("goalId")
                    or data.get("capabilityId")
                    or data.get("requirementId")
                    or data.get("specId")
                    or data.get("acceptanceId")
                    or data.get("evidenceId")
                    or data.get("decisionId")
                    or data.get("taskId")
                )
                changes.append({"op": "upsert", "kind": kind, "id": row_id, "data": data})
        envelope = {
            "operation": "seed_goal_view",
            "requestId": "req-seed-1",
            "payloadDigest": digest_of({"changes": len(changes)}),
            "project": "p1",
            "actor": "alice",
            "session": "s1",
            "generation": 1,
        }
        receipt = store.commit(envelope, changes)
        assert receipt["result"]["status"] == "COMMITTED"
        snapshot = store.snapshot("p1")
        assert snapshot["rows"]
        source = source_from_state_snapshot(
            snapshot,
            project="p1",
            as_of="2026-12-24T10:00:00Z",
            sources={"requirements": "r1", "specs": "s1"},
        )
        view = GoalView("p1", source)
        env = view.ReadViews("p1", "local", viewer=local_viewer())
        assert env["goals"][0]["status"] == "achieved"
        assert env["goals"][0]["evidenceAliases"] == ["E1"]
        assert [item["itemId"] for item in env["openItems"]] == ["SS-OPEN"]
        assert "SS-CLOSED" not in _text(env)
        # decisions preserved from state rows
        assert env["decisions"][0]["decisionId"] == "D1"
        # ApplyStateSnapshot path on an empty view merges state rows
        empty_view = GoalView("p1")
        empty_view.ApplyStateSnapshot(
            snapshot,
            sources={"requirements": "r1", "specs": "s1"},
            as_of="2026-12-24T10:00:00Z",
        )
        applied = empty_view.ReadViews("p1", "local", viewer=local_viewer())
        assert applied["goals"][0]["status"] == "achieved"
        assert [item["itemId"] for item in applied["openItems"]] == ["SS-OPEN"]
        # projection generation works on the StateStore-derived snapshot
        proj = empty_view.ProjectViews(
            "status_report",
            empty_view.current_snapshot().snapshot_id,
            SOURCE_REVS,
            "local",
            "tpl-1",
            viewer=local_viewer(),
        )
        assert proj["content"]["goals"][0]["achieved"] is True
    finally:
        store.close()


def test_artifact_store_real_evidence_state_drives_missing_and_conflict(tmp_path, monkeypatch):
    import meta_flow.artifact_store.config as cfgmod

    if hasattr(cfgmod, "_inside_git_worktree"):
        monkeypatch.setattr(cfgmod, "_inside_git_worktree", lambda path: False)
    store_root = tmp_path / "store-root"
    artifacts_dir = tmp_path / "artifacts-dir"
    config = ProjectConfig(project="p1", artifacts_dir=artifacts_dir)
    save_project_config(store_root, config)
    store = ArtifactStore("p1", store_root=store_root, actor="alice")
    data = b"evidence-bytes"
    data_digest = hashlib.sha256(data).hexdigest()
    staged = store.stage("p1", "cand-1", data_digest, len(data), "text/plain", data=data, request_id="req-stage-1")
    attached = store.attach(staged.upload_id, staged.digest, staged.index_rev)
    evidence_id = attached.evidence_id
    assert attached.status == "verified"
    items = evidence_from_artifact_store(
        store,
        [evidence_id, "e-missing"],
        aliases={evidence_id: "E1"},
        suppliers={evidence_id: "maintainer"},
        actor="alice",
    )
    by_id = {item.evidence_id: item for item in items}
    assert by_id[evidence_id].available is True and by_id[evidence_id].verified is True
    assert by_id[evidence_id].digest == f"sha256:{data_digest}"
    assert by_id[evidence_id].alias == "E1"
    assert by_id["e-missing"].available is False
    assert by_id["e-missing"].verified is False
    assert by_id["e-missing"].verification_reason == "MISSING"

    base = sample("missing_evidence")
    acceptance = replace(
        base.acceptances[0],
        evidence_refs=(evidence_id,),
        evidence_digests=((evidence_id, f"sha256:{data_digest}"),),
        outcome_alias="换机交接已验证",
    )
    source = replace(base, acceptances=(acceptance,), evidence=())
    view = GoalView("p1", source)
    view.AddEvidenceFromArtifactStore(
        store,
        [evidence_id],
        aliases={evidence_id: "E1"},
        actor="alice",
    )
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    assert env["goals"][0]["status"] == "achieved"
    assert env["goals"][0]["evidenceAliases"] == ["E1"]
    # missing evidence from real store yields missing-evidence gap
    missing_source = replace(
        base,
        acceptances=(replace(acceptance, evidence_refs=("e-missing",), evidence_digests=(("e-missing", "sha256:x"),)),),
        evidence=(),
    )
    missing_view = GoalView("p1", missing_source)
    missing_view.AddEvidenceFromArtifactStore(store, ["e-missing"], actor="alice")
    missing_env = missing_view.ReadViews("p1", "local", viewer=local_viewer())
    assert missing_env["goals"][0]["status"] == "missing_evidence"
    gap = missing_env["gaps"][0]
    assert gap["type"] == "missing_evidence"
    assert gap["owner"] == "maintainer"
    assert gap["evidenceIds"] == ["e-missing"]
    # digest mismatch against real evidence yields conflict (待核对)
    conflict_source = replace(
        base,
        acceptances=(
            replace(
                acceptance,
                evidence_refs=(evidence_id,),
                evidence_digests=((evidence_id, "sha256:expected-other"),),
            ),
        ),
        evidence=(),
    )
    conflict_view = GoalView("p1", conflict_source)
    conflict_view.AddEvidenceFromArtifactStore(store, [evidence_id], actor="alice")
    conflict_env = conflict_view.ReadViews("p1", "local", viewer=local_viewer())
    assert conflict_env["goals"][0]["status"] == "conflict"
    assert conflict_env["gaps"][0]["type"] == "conflict"


def test_task_flow_real_resolve_outcome_maps_to_acceptance():
    from meta_flow.task_flow import Actor, EvidenceRef, ReferenceLeaseAuthority, TaskFlow, TaskState

    authority = ReferenceLeaseAuthority()
    tf = TaskFlow(authority=authority)
    task = TaskState(
        project="p1",
        task_id="T-ACC",
        title="换机交接任务",
        owner="worker-a",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        stage="S1",
        round=0,
        rev=0,
    )
    tf.register(task)
    lease = authority.acquire(
        ("p1", "T-ACC"),
        stage="S1",
        round=0,
        owner="worker-a",
        owner_role="worker",
    )
    registered = tf.task("p1", "T-ACC")
    submission = tf.Submit(
        lease,
        registered.rev,
        inputs=[],
        evidence=[
            EvidenceRef(
                evidence_id="EV-1",
                digest="sha256:" + "a" * 64,
                size=1,
                media="text/plain",
                verified=True,
            )
        ],
        actor=Actor(project="p1", subject="worker-a", role="worker", session_id=lease.session_id),
        request_id="req-submit-1",
    )
    assert submission.status or submission.open
    task_after_submit = tf.task("p1", "T-ACC")
    receipt = tf.Resolve(
        task_after_submit.rev,
        "accept",
        basis="验收通过",
        task_key=("p1", "T-ACC"),
        actor=Actor(project="p1", subject="manager", role="manager"),
        request_id="req-resolve-1",
    )
    assert receipt.closed or receipt.outcome is not None or receipt.status
    outcomes = tf.list_outcomes("p1")
    assert outcomes, "real TaskFlow Resolve accept should emit an OutcomeRecord"
    outcome = outcomes[0]
    source = replace(
        sample("normal"),
        tasks=(),
        acceptances=(
            Acceptance(
                acceptance_id="A1",
                capability_id="C1",
                requirement_id="R1",
                decision="accepted",
                applicable_version="v1",
                effective=True,
                evidence_refs=("EV-1",),
                reverify_required=False,
                verified_at=outcome.to_dict().get("verifiedAt"),
                outcome_alias=outcome.to_dict().get("alias", "换机交接已验证"),
            ),
        ),
        evidence=(EvidenceItem(evidence_id="EV-1", alias="EV-1", available=True, verified=True, digest=""),),
    )
    view = GoalView("p1", source)
    view.ApplyTaskFlow(tf, links={"T-ACC": {"requirement_ids": ("R1",), "capability_id": "C1", "goal_id": "G1"}}, evidence_aliases={"EV-1": "EV-1"})
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    assert env["goals"][0]["achieved"] is True
    assert env["openItems"] == []  # accepted outcome task is closed, hidden from user entries
    assert "T-ACC" not in _text(env)
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    assert "T-ACC" not in _text(customer_env)
    assert customer_env["goals"][0]["outcomes"][0]["outcomeAlias"].startswith("outcome-")
    assert "EV-1" in customer_env["goals"][0]["outcomes"][0]["evidenceAliases"]
