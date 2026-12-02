# SP-04 T012 返工 M1-M4 独立复验（R3-P3-T015）。
# 仅验证、不改实现。复验 F1 N8、F2 contract_override ledger、F3 N10。
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from meta_flow import state, task, verify
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = Path(tmp_path, "global")
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = Path(tmp_path, "demo")
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return root, Path(root, "demo-contract")


def _set_stage(contract, *, phase="P4", phase_status="active"):
    current = state.read_current(contract)
    current.update({"phase": phase, "phase_status": phase_status})
    state.write_current(contract, current)


def _ledger_events(contract):
    path = Path(contract, "state", "ledger.ndjson")
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _release_steps():
    return [
        {
            "step": "freeze",
            "executor": "manager",
            "next_owner": "maintainer",
            "evidence": "RELEASE manifest",
            "gate": "用户发布授权",
        }
    ]


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "发布完成"}]
RELEASE_VERSION = "1.0.0"


def _start_release_task(root):
    result = task.create_task(
        root,
        "发布测试",
        kind="document",
        risk="low",
        acceptance=_acceptance(),
        release_version=RELEASE_VERSION,
        release_steps=_release_steps(),
        evidence=["release.txt"],
    )
    task_id = result["task"]
    task.start_task(root, task_id)
    bundle = Path(result["bundle"])
    Path(bundle, "dev-record.md").write_text("# dev\n发布准备完成\n", encoding="utf-8")
    Path(bundle, "handoff.md").write_text("# handoff\n发布准备完成\n", encoding="utf-8")
    return task_id, bundle


def _rewrite_task(path, mutate):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


WORKSPACE_REGISTRY = Path(".meta-flow", "workspace.yaml")
WORKSPACE_MANIFEST = Path("workspace", "mf.workspace.yaml")
RELEASE_DIR = "release"
RELEASE_SUFFIX = "." + "yaml"


def _release_manifest(contract):
    return contract.joinpath(RELEASE_DIR, "RELEASE-" + RELEASE_VERSION + RELEASE_SUFFIX)

# --- F1 N8：发布门禁真实 workspace 证据 ---

def test_n8_contract_manifest_alone_counts_as_workspace_evidence(env):
    # N8 正例对照：保留 contract manifest 时视为真实证据。
    root, contract = env
    _set_stage(contract)
    root.joinpath(WORKSPACE_REGISTRY).unlink()
    result = verify.release_freeze(contract, version=RELEASE_VERSION)
    assert result["contract"]["is_workspace"] is True
    assert result["contract"]["root"] == str(contract.parent)
    manifest = yaml.safe_load(_release_manifest(contract).read_text(encoding="utf-8"))
    assert manifest["contract"]["is_workspace"] is True
    assert "contract_override" not in manifest
    events = [
        item
        for item in _ledger_events(contract)
        if item.get("event") == "release.freeze"
    ]
    assert events and events[-1]["force"] is False
    assert events[-1]["override_reason"] is None


def test_n8_workspace_registry_alone_counts_as_workspace_evidence(env):
    # N8 正例对照：保留工作区注册时可通过 workspace 反查 contract。
    root, contract = env
    _set_stage(contract)
    contract.joinpath(WORKSPACE_MANIFEST).unlink()
    result = verify.release_freeze(contract, version=RELEASE_VERSION)
    assert result["contract"]["is_workspace"] is True
    assert result["contract"]["root"] == str(root)


def test_n8_missing_evidence_fails_closed_and_force_requires_both_fields(env):
    # N8：两处证据都缺时拒绝；force 缺 reason 与 approved_by 仍拒绝且不写清单。
    root, contract = env
    _set_stage(contract)
    root.joinpath(WORKSPACE_REGISTRY).unlink()
    contract.joinpath(WORKSPACE_MANIFEST).unlink()
    manifest = _release_manifest(contract)
    with pytest.raises(verify.VerifyError, match="缺少真实 workspace"):
        verify.release_freeze(contract, version=RELEASE_VERSION)
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_freeze(contract, version=RELEASE_VERSION, force=True)
    with pytest.raises(verify.VerifyError, match="--approved-by"):
        verify.release_freeze(
            contract, version=RELEASE_VERSION, force=True, reason="复验：无 workspace 演练"
        )
    assert not manifest.exists()


def test_n8_force_override_written_to_manifest_and_ledger(env):
    # F2：contract_override 同时写 manifest 与 ledger（force、reason、approved_by）。
    root, contract = env
    _set_stage(contract)
    root.joinpath(WORKSPACE_REGISTRY).unlink()
    contract.joinpath(WORKSPACE_MANIFEST).unlink()
    verify.release_freeze(
        contract,
        version=RELEASE_VERSION,
        force=True,
        reason="复验：无 workspace 演练",
        approved_by="user",
    )
    manifest = yaml.safe_load(_release_manifest(contract).read_text(encoding="utf-8"))
    assert manifest["contract"]["is_workspace"] is False
    assert manifest["contract_override"]["reason"] == "复验：无 workspace 演练"
    assert manifest["contract_override"]["approved_by"] == "user"
    events = [
        item
        for item in _ledger_events(contract)
        if item.get("event") == "release.freeze"
    ]
    assert events, "release.freeze ledger 事件缺失"
    assert events[-1]["force"] is True
    assert events[-1]["override_reason"] == "复验：无 workspace 演练"
    assert events[-1]["approved_by"] == "user"


# --- F3 N10：release task create、validate、submit 完整性 ---

def test_n10_create_requires_steps_and_evidence(env):
    root, _contract = env
    with pytest.raises(task.TaskError, match="release_steps"):
        task.create_task(
            root,
            "发布测试",
            kind="document",
            risk="low",
            acceptance=_acceptance(),
            release_version=RELEASE_VERSION,
        )
    with pytest.raises(task.TaskError, match="evidence"):
        task.create_task(
            root,
            "发布测试",
            kind="document",
            risk="low",
            acceptance=_acceptance(),
            release_version=RELEASE_VERSION,
            release_steps=_release_steps(),
        )


def test_n10_valid_release_task_passes_validate(env):
    root, _contract = env
    task_id, _bundle = _start_release_task(root)
    assert task.validate_task(root, task_id)["ok"] is True


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda data: data.__setitem__("release_steps", []), "release_steps"),
        (lambda data: data.__setitem__("evidence", []), "evidence"),
        (lambda data: data["release_steps"][0].pop("gate"), "gate"),
        (lambda data: data["release_steps"][0].pop("next_owner"), "next_owner"),
    ],
)
def test_n10_submit_rejects_incomplete_release_task(env, mutate, match):
    # N10：缺步骤表、证据、gate、next_owner 时 submit 拒绝。
    root, _contract = env
    task_id, _bundle = _start_release_task(root)
    path, _data = task.load_task(root, task_id)
    _rewrite_task(path, mutate)
    with pytest.raises(task.TaskError, match=match):
        task.submit_task(root, task_id)
