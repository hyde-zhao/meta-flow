"""T118：所有写入只使用临时工作区。"""

import json

import pytest
import yaml

from meta_flow import cli, state, task, verify
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.superseded import exclusion
from meta_flow.workspace import workspace_init

OLD = "R1-P1-T011"
NEW = "R1-P1-T022"
REASON = f"superseded-by CHG-0088 旧发布已由 {NEW} 接替"
MARKER = f"superseded_by: {NEW}\nbasis: CHG-0088\n"


def write_card(contract, task_id, **fields):
    path = contract / "roadmap/R1/phases/P1/tasks" / task_id[-4:] / "TASK.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "id": task_id,
        "status": "ready",
        "kind": "document",
        "owner_role": "worker",
        "executor_role": "worker",
        "next_owner": "worker",
        "title": "发布准备",
        "depends_on": [],
        "release_version": "1.0.0",
        **fields,
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def read(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home"))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    contract = root / "demo-contract"
    old = write_card(contract, OLD)
    write_card(contract, NEW, status="accepted", next_owner="manager")
    old.with_name("SUPERSEDED.md").write_text(MARKER, encoding="utf-8")
    decision = contract / "requirements/changes/CHG-0088.md"
    decision.parent.mkdir(parents=True, exist_ok=True)
    decision.write_text(f"{OLD} → {NEW}\n", encoding="utf-8")
    return root, contract, old, decision


def snapshot(contract):
    return {p: p.read_bytes() for p in contract.rglob("*") if p.is_file()}


def test_legacy_candidate_and_start(env):
    root, contract, old, decision = env
    old.with_name("SUPERSEDED.md").write_text(
        f"# R1-P1-T012 SUPERSEDED\n- T011/T013：旧卡由 **{NEW}**\n（回退）取代。\n"
        "## 前置清理（CHG-0088）\n工具缺口 MFP-0055\n",
        encoding="utf-8",
    )
    second = write_card(
        contract,
        "R1-P1-T012",
        next_owner="maintainer",
        pipeline={
            "template": "release",
            "current_stage": "S3",
            "stages": [
                {"id": "S3", "status": "ready", "executor_role": "maintainer", "evidence": ["a"]},
            ],
        },
    )
    second.with_name("SUPERSEDED.md").write_text(
        f"回退任务：**{NEW}**（release_version 1.0.0）承载后续 freeze。\n"
        "- 后续任务：roadmap/R1/phases/P1/tasks/T022/\n## 清理（CHG-0088）\n已恢复（blocked→ready）\n",
        encoding="utf-8",
    )
    decision.write_text(
        "两卡已被 CHG-0077/T022 legacy 单 release 取代：\n"
        "   - T011（document）\n   - T012（pipeline S3）\n",
        encoding="utf-8",
    )
    assert "标题" in exclusion(contract, old, read(old))["diagnostic"]
    write_card(contract, "R1-P1-T017", status="rejected")
    normal = task.create_task(
        root,
        "普通任务",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )["task"]
    data = task.summary(root)
    assert data["counts"]["ready"] == 3 and data["ready_count"] == 1
    assert data["ready_tasks"] == [normal]
    assert [x["id"] for x in data["next"]] == [normal]
    assert [x["id"] for x in task.plan_tasks(root)["ready"]] == [normal]
    assert state.refresh_current(contract)["next_action"] == {"type": "execute", "task": normal}
    assert len(data["excluded_tasks"]) == 2
    before = snapshot(contract)
    for item in data["excluded_tasks"]:
        assert (item["state"], item["superseded_by"], item["basis"]) == (
            "superseded",
            NEW,
            "CHG-0088",
        )
        source = item["id"]
        assert NEW in task.prompt_text(root, source)
        assert "禁止执行" in task.packet_text(root, source)
        for action in (task.start_task, task.rework_task, task.release_task, task.dispatch_review):
            with pytest.raises(task.TaskError, match="已替代"):
                action(root, source)
        with pytest.raises(verify.VerifyError, match="已替代"):
            verify.release_freeze(root, task=source, version="1.0.0", force=True)
        assert "已替代" in verify._release_task_error(contract, "R1", source, "1.0.0")
    assert snapshot(contract) == before
    assert "responsible_agent: worker" in task.prompt_text(root, normal)
    assert task.start_task(root, normal)["status"] == "in_progress"


def assert_unverified(root, contract, old, reason=REASON):
    before = snapshot(contract)
    relation = exclusion(contract, old, read(old))
    assert relation["state"] == "unverified" and relation["diagnostic"]
    assert not task.next_tasks(root)
    assert not task.plan_tasks(root)["ready"]
    with pytest.raises(task.TaskError, match="待核实"):
        task.start_task(root, OLD)
    with pytest.raises(task.TaskError, match="待核实"):
        task.supersede_task(root, OLD, reason)
    for selected in (OLD, NEW):
        with pytest.raises(verify.VerifyError, match="替代待核实"):
            verify.release_freeze(root, version="1.0.0", task=selected, force=True)
    assert snapshot(contract) == before


@pytest.mark.parametrize("kind", ["marker", "listing", "MFP", "BUG"])
def test_conflicting_legacy_and_yaml_evidence(env, monkeypatch, kind):
    root, contract, old, decision = env
    monkeypatch.chdir(root)
    monkeypatch.setenv("MF_ROLE", "manager")
    marker = old.with_name("SUPERSEDED.md")
    reason = REASON
    if kind == "marker":
        marker.write_text(
            f"回退任务：**{NEW}**（release_version 1.0.0）承载后续 freeze。\n"
            "- 后续任务：roadmap/R1/phases/P1/tasks/T022/\n"
            "## 清理（CHG-0088）\n保留旧卡，撤销替代。\n",
            encoding="utf-8",
        )
    elif kind == "listing":
        decision.write_text(
            "两卡已被 CHG-0077/T022 legacy 单 release 取代：\n"
            f"   - T011（document）：{OLD} → R1-P1-T033\n"
            "   - T012（pipeline S3）\n",
            encoding="utf-8",
        )
    else:
        ref = f"{kind}-0088"
        reason = reason.replace("CHG-0088", ref)
        marker.write_text(MARKER.replace("CHG-0088", ref), encoding="utf-8")
        folder = contract / ("improvements" if kind == "MFP" else "roadmap/R1/bugs")
        folder.mkdir(parents=True, exist_ok=True)
        record = folder / f"{ref}.yaml"
        fields = f"id: {ref}\ntask: {OLD}\nsuperseded_by: {NEW}\nstatus: approved\n"
        record.write_text(fields, encoding="utf-8")
        assert exclusion(contract, old, read(old))["basis"] == ref
        record.write_text(
            fields.replace("superseded_by:", "superseded_by: R1-P1-T033\nsuperseded_by:"),
            encoding="utf-8",
        )
    assert_unverified(root, contract, old, reason)


def test_fail_closed_and_recompute(env, monkeypatch):
    root, contract, old, decision = env
    marker = old.with_name("SUPERSEDED.md")
    target = old.parent.parent / "T022/TASK.yaml"
    monkeypatch.setenv("MF_ROLE", "manager")

    for text in (
        "",
        "# 历史提及 " + NEW,
        MARKER.splitlines()[0],
        MARKER.replace(NEW, OLD),
        MARKER.replace("CHG-0088", "BUG-9999"),
        MARKER + "后续任务：R1-P1-T023\n",
        MARKER + "superseded_by: R1-P1-T024\n",
        MARKER + "basis: MFP-9999\n",
        MARKER + "source: R1-P1-T023\n",
        MARKER + f"{OLD} → R1-P1-T033\n",
        MARKER + f"{OLD} superseded_by: R1-P1-T033\n",
        MARKER + f"{OLD} 被 R1-P1-T033 取代\n",
        "## 已撤销\n" + MARKER,
        MARKER + "保留旧卡，撤销替代。\n",
        f"否决提案：由 {NEW} 取代。CHG-0088",
        f"示例：后续任务：{NEW}\nCHG-0088",
    ):
        marker.write_text(text, encoding="utf-8")
        assert_unverified(root, contract, old)
    marker.unlink()
    marker.symlink_to(decision)
    assert_unverified(root, contract, old)
    marker.unlink()
    marker.write_text(MARKER, encoding="utf-8")
    for text in (
        f"{OLD} 历史引用 {NEW}",
        f"{OLD} → {NEW}\n{OLD} → R1-P1-T023",
        f"否决提案：{OLD} → {NEW}，保留旧卡。",
        f"撤销：{OLD} -> {NEW}",
        f"## 历史示例\n{OLD} → {NEW}",
        f"\x60\x60\x60\n{OLD} → {NEW}\n\x60\x60\x60",
        f"{OLD} → {NEW}\n已撤销，保留原任务。",
        f"> status: rejected\n{OLD} → {NEW}",
        f"否决提案：{OLD} 由 {NEW} 取代",
        "历史示例：两卡已被 CHG-0077/T022 legacy 单 release 取代：\n- T011",
        "两卡已被 CHG-0077/T022 legacy 单 release 取代：\n- T011\n已撤销",
    ):
        decision.write_text(text, encoding="utf-8")
        assert_unverified(root, contract, old)
    decision.write_text(f"{OLD} → {NEW}\n{NEW} → {OLD}", encoding="utf-8")
    target.with_name("SUPERSEDED.md").write_text(MARKER.replace(NEW, OLD), encoding="utf-8")
    assert_unverified(root, contract, old)
    target.with_name("SUPERSEDED.md").unlink()
    target.write_text("id: R1-P1-T023", encoding="utf-8")
    assert_unverified(root, contract, old)
    target.unlink()
    assert_unverified(root, contract, old)
    write_card(contract, NEW, status="accepted")
    assert exclusion(contract, old, read(old))["state"] == "superseded"


def test_consistent_independent_mappings(env):
    _, contract, old, decision = env
    old.with_name("SUPERSEDED.md").write_text(MARKER + f"{OLD} -> {NEW}\n", encoding="utf-8")
    decision.write_text(
        f"# CHG-0088\n> status: approved\n{OLD} → {NEW}\n{OLD} 被 {NEW} 取代\n", encoding="utf-8"
    )
    assert exclusion(contract, old, read(old))["state"] == "superseded"


@pytest.mark.parametrize("status", ["ready", "draft"])
def test_explicit_cancel_preserves_pipeline(env, monkeypatch, status):
    root, contract, old, _ = env
    pipeline = {
        "template": "release",
        "current_stage": "S3",
        "stages": [
            {
                "id": "S1",
                "kind": "prepare",
                "status": "passed",
                "lease": {"owner": "writer", "expires_at": "2025-01-01T00:00:00Z"},
                "evidence": ["prepare.md"],
            },
            {
                "id": "S2",
                "kind": "review",
                "status": "passed",
                "lease": {"owner": "reviewer", "expires_at": "2025-01-02T00:00:00Z"},
                "evidence": ["review.md"],
            },
            {"id": "S3", "status": "ready", "executor_role": "maintainer", "evidence": ["a"]},
        ],
    }
    write_card(
        contract, OLD, status=status, pipeline=pipeline, depends_on=[NEW], next_owner="maintainer"
    )
    ledger = contract / "state/ledger.ndjson"
    before = ledger.read_bytes()
    successor = old.parent.parent / "T022/TASK.yaml"
    target = successor.read_bytes()
    monkeypatch.setenv("MF_ROLE", "manager")
    data = task.supersede_task(root, OLD, REASON)
    assert data["status"] == "cancelled" and data["rejection_reason"] == REASON
    assert read(old)["pipeline"] == pipeline and read(old)["depends_on"] == [NEW]
    assert successor.read_bytes() == target
    assert ledger.read_bytes().startswith(before)
    record = json.loads(ledger.read_bytes()[len(before) :])
    assert record["event"] == "task.supersede" and record["task"] == OLD
    assert (record["from"], record["to"], record["role"]) == (status, "cancelled", "manager")
    assert record["superseded_by"] == NEW and record["basis"] == "CHG-0088"
    assert record["reason"] == REASON and record["ts"] and record["actor"]
    assert not task.summary(root)["excluded_tasks"]
    assert not task.plan_tasks(root)["excluded_tasks"]
    assert NEW in task.prompt_text(root, OLD)
    after = snapshot(contract)
    with pytest.raises(task.TaskError):
        task.supersede_task(root, OLD, REASON)
    assert snapshot(contract) == after


def test_cancel_rejects_occupied_stages(env, monkeypatch):
    root, contract, _, _ = env
    monkeypatch.setenv("MF_ROLE", "manager")
    for stage in (
        {"id": "S3", "status": "ready", "lease": {"owner": "busy"}},
        {"id": "S3", "status": "passed", "lease": {"owner": "busy"}},
        {"id": "S3", "status": "in_progress"},
        {"id": "S3", "status": "submitted"},
        {"id": "S2", "status": "in_progress"},
        {"id": "S2", "status": "submitted"},
        {"id": "S2", "status": "ready", "lease": {"owner": "busy"}},
    ):
        stages = [stage]
        if stage["id"] != "S3":
            stages.append({"id": "S3", "status": "ready"})
        pipeline = {"template": "release", "current_stage": "S3", "stages": stages}
        write_card(contract, OLD, pipeline=pipeline)
        before = snapshot(contract)
        with pytest.raises(task.TaskError, match="仍占用"):
            task.supersede_task(root, OLD, REASON)
        assert snapshot(contract) == before


def test_negative_no_effect_and_rollback(env, monkeypatch):
    root, contract, old, _ = env

    def denied(reason=REASON):
        before = snapshot(contract)
        with pytest.raises(task.TaskError):
            task.supersede_task(root, OLD, reason)
        assert snapshot(contract) == before

    for role in ("worker", "designer", "maintainer"):
        monkeypatch.setenv("MF_ROLE", role)
        denied()
    monkeypatch.setenv("MF_ROLE", "manager")
    for reason in (
        "",
        "CHG-0088",
        "superseded-by",
        "superseded-by CHG-9999",
        REASON + " BUG-0001",
        REASON.replace(NEW, "R1-P1-T023"),
    ):
        denied(reason)
    for fields in (
        {"owner_role": "manager"},
        {"executor_role": "designer"},
        {"kind": "review"},
        {"kind": "implement"},
        {"status": "blocked"},
        {"status": "in_progress"},
        {"lease": {"owner": "busy"}},
        {"pipeline": {"stages": [{"lease": {"owner": "busy"}}]}},
    ):
        write_card(contract, OLD, **fields)
        denied()
    write_card(contract, OLD)
    marker = old.with_name("SUPERSEDED.md")
    marker.unlink()
    denied()
    marker.write_text(MARKER, encoding="utf-8")
    append = task.ledger_append

    def fail(contract, event):
        append(contract, event)
        raise OSError("ledger write failed")

    monkeypatch.setattr(task, "ledger_append", fail)
    denied()


def test_cli(env, monkeypatch, capsys):
    root, contract, _, _ = env
    args = ["task", "supersede", OLD, "--project-dir", str(root), "--reason", REASON]
    monkeypatch.setattr(cli, "_effective_role", lambda args: ("worker", root))
    before = snapshot(contract)
    assert cli.main(args) == 3
    assert snapshot(contract) == before
    monkeypatch.setattr(cli, "_effective_role", lambda args: ("manager", root))
    assert cli.main(["task", "next", "--project-dir", str(root)]) == 0
    assert NEW in capsys.readouterr().out
    assert cli.main(args) == 0
    assert "cancelled" in capsys.readouterr().out


def test_other_basis_and_dependency_gate(env, monkeypatch):
    root, contract, old, _ = env
    marker = old.with_name("SUPERSEDED.md")
    for ref, where in (("MFP-0088", "improvements"), ("BUG-0088", "roadmap/R1/bugs")):
        record = contract / where / f"{ref}.yaml"
        record.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(MARKER.replace("CHG-0088", ref), encoding="utf-8")
        fields = f"id: {ref}\ntask: {OLD}\nsuperseded_by: {NEW}\n"
        record.write_text(fields + "status: rejected\n", encoding="utf-8")
        assert exclusion(contract, old, read(old))["state"] == "unverified"
        record.write_text(fields, encoding="utf-8")
        assert exclusion(contract, old, read(old))["basis"] == ref
    write_card(contract, OLD, status="accepted")
    write_card(contract, "R1-P1-T033", depends_on=[OLD])
    assert not task.next_tasks(root)
    assert not state.task_summary(contract)["ready_tasks"]
    assert not task.plan_tasks(root)["ready"]
    assert "已替代" in verify._release_task_error(contract, "R1", OLD, "1.0.0")
    write_card(contract, OLD)
    monkeypatch.setenv("MF_ROLE", "manager")
    task.supersede_task(root, OLD, REASON.replace("CHG-0088", "BUG-0088"))
    assert not task.next_tasks(root)


def test_superseded_review_cannot_be_selected_by_its_parent(env):
    root, contract, old, _ = env
    write_card(contract, OLD, kind="review", reviews="R1-P1-T033")
    write_card(contract, "R1-P1-T033", status="submitted", reviewed_by_task=OLD)
    assert state.refresh_current(contract)["next_action"]["type"] == "blocked_decision"
    with pytest.raises(task.TaskError, match="已替代"):
        task.accept_task(root, "R1-P1-T033")
    write_card(contract, OLD, status="submitted")
    write_card(contract, "R1-P1-T033", kind="review", reviews=OLD)
    before = snapshot(contract)
    with pytest.raises(task.TaskError, match="已替代"):
        task.start_task(root, "R1-P1-T033")
    with pytest.raises(task.TaskError, match="已替代"):
        task.dispatch_review(root, "R1-P1-T033", host="manual")
    assert not task.next_tasks(root)
    assert snapshot(contract) == before
