"""packet 与 review-packet 瘦身及证据组织测试（R3-P4-T011）。"""

from __future__ import annotations

import json

import pytest

from meta_flow import verify
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    create_task,
    packet_text,
    start_task,
    submit_task,
)
from meta_flow.workspace import workspace_init

DOT = chr(46)


@pytest.fixture()
def task_env(tmp_path, monkeypatch):
    home = tmp_path.joinpath("global")
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path.joinpath("demo")
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return {"root": root, "contract": root.joinpath("demo-contract")}


def _acceptance():
    return [
        {"id": "A1", "method": "artifact", "expect": "完成"},
        {"id": "A2", "method": "artifact", "expect": "覆盖"},
    ]


def _bundle(contract, task_id):
    return contract.joinpath(
        "roadmap", "R1", "phases", "P1", "tasks", "T" + task_id[-3:]
    )


def _write_process_files(bundle):
    bundle.joinpath("dev-record" + DOT + "md").write_text(
        "# dev" + chr(10) + "实现完成" + chr(10), encoding="utf-8"
    )
    bundle.joinpath("handoff" + DOT + "md").write_text(
        "# handoff" + chr(10) + "完成" + chr(10), encoding="utf-8"
    )


def _ledger_events(contract):
    path = contract.joinpath("state", "ledger" + DOT + "ndjson")
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_packet_does_not_embed_full_task_or_input_text(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    standards = contract.joinpath("standards")
    tests_dir = root.joinpath("tests")
    tests_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.joinpath("sample" + DOT + "py").write_text("print(1)" + chr(10), encoding="utf-8")
    standards.mkdir(parents=True, exist_ok=True)
    body = "# 标准正文" + chr(10) + "UNIQUE-STANDARD-BODY" + "x" * 40
    standards.joinpath("DEMO" + DOT + "md").write_text(body, encoding="utf-8")
    ref = "standards" + chr(47) + "DEMO" + DOT + "md"
    create_task(
        root,
        "瘦身任务",
        risk="low",
        allowed_paths=["tests" + chr(47) + "**"],
        acceptance=_acceptance(),
        inputs={"standards": [ref]},
    )
    text = packet_text(root, "R1-P1-T001")
    assert "## Task summary" in text
    assert "## Inputs (index)" in text
    assert "UNIQUE-STANDARD-BODY" not in text
    assert "mf context expand" in text
    assert "## Acceptance" in text
    assert "## Allowed paths" in text
    assert "must_read" in text
    assert "## Process paths (explicit)" in text
    assert "- next_owner:" in text
    assert "## Code entry index" in text
    # 完整 TASK.yaml 的机器字段不再整体嵌入
    assert "process_paths: [handoff" not in text
    assert "acceptance:" not in text.split("## Task summary")[1].split("## Inputs")[0]


def test_review_packet_uses_summary_stat_hunk_and_evidence_index(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "评审瘦身",
        risk="high",
        review_mode="independent",
        allowed_paths=["tests" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    bundle = _bundle(contract, task_id)
    _write_process_files(bundle)
    submit_task(root, task_id)

    dev_tail = "y" * 5000 + "DEV-TAIL-UNIQUE"
    handoff_tail = "z" * 5000 + "HANDOFF-TAIL-UNIQUE"
    bundle.joinpath("dev-record" + DOT + "md").write_text(
        "# dev" + chr(10) + "实现完成" + chr(10) + dev_tail, encoding="utf-8"
    )
    bundle.joinpath("handoff" + DOT + "md").write_text(
        "# handoff" + chr(10) + "完成" + chr(10) + handoff_tail, encoding="utf-8"
    )
    evidence = bundle.joinpath("evidence")
    evidence.mkdir(parents=True, exist_ok=True)
    evidence.joinpath("A1" + DOT + "md").write_text(
        "A1 汇总" + chr(10), encoding="utf-8"
    )
    evidence.joinpath("A2" + DOT + "log").write_text(
        "A2 证据" + chr(10), encoding="utf-8"
    )
    rel = "tests" + chr(47) + "example" + DOT + "py"
    slash = chr(47)
    diff = (
        "diff --git a" + slash + rel + " b" + slash + rel + chr(10)
        + "index 1111111" + DOT * 2 + "2222222 100644" + chr(10)
        + "--- a" + slash + rel + chr(10)
        + "+++ b" + slash + rel + chr(10)
        + "@@ -1,2 +1,3 @@" + chr(10)
        + " line" + chr(10)
        + "+added line" + chr(10)
        + "-removed line" + chr(10)
    )
    evidence.joinpath("diff" + DOT + "patch").write_text(diff, encoding="utf-8")
    start_task(root, review_id)
    text = packet_text(root, review_id, review=True)
    assert "REVIEW PACKET" in text
    assert "## Target summary" in text
    assert "## Evidence summary (sha256)" in text
    assert "sha256:" in text
    assert "### diff stat" in text
    assert rel + ": +1 -1" in text
    assert "### 关键 hunk" in text
    assert "diff --git" in text
    assert "## Evidence index" in text
    assert "A1" in text and "A2" in text
    assert "review_scope" in text
    # 不复制完整 dev-record 与 handoff
    assert "DEV-TAIL-UNIQUE" not in text
    assert "HANDOFF-TAIL-UNIQUE" not in text


def test_submit_fragmented_evidence_warns_without_blocking(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root,
        "证据任务",
        risk="low",
        allowed_paths=["tests" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    start_task(root, "R1-P1-T001")
    bundle = _bundle(contract, "R1-P1-T001")
    _write_process_files(bundle)
    evidence = bundle.joinpath("evidence")
    evidence.mkdir(parents=True, exist_ok=True)
    for index in range(25):
        evidence.joinpath("frag-" + str(index) + DOT + "log").write_text(
            "x", encoding="utf-8"
        )
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"
    warnings = data.get("evidence_warnings") or []
    assert warnings
    assert any("碎片化" in item for item in warnings)
    assert any("A1" in item or "A2" in item for item in warnings)
    events = _ledger_events(contract)
    assert any(
        event.get("event") == "task.evidence.warning"
        and event.get("task") == "R1-P1-T001"
        for event in events
    )


def test_verify_fragmented_evidence_warns_without_blocking(task_env):
    root = task_env["root"]
    evidence = ["e" + str(index) + DOT + "log" for index in range(10)]
    record = verify.record_verification(
        root,
        layer="implementation",
        scope="证据组织",
        result="PASS",
        evidence=evidence,
        result_digest="sha256:abc",
    )
    assert record.get("warnings")
    assert any("碎片化" in item for item in record["warnings"])
    index = verify.evidence_index(root)
    assert index.get("warnings")
    assert any("碎片化" in item for item in index["warnings"])
