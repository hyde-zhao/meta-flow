from __future__ import annotations

import json

import pytest
from test_artifact_store_support import (
    FakeS3Central,
    FaultOnce,
    configure_project,
    digest_pair,
    expect_error,
    make_store,
    s3_cfg,
    stage_and_attach,
)

from meta_flow.artifact_store import (
    CONFLICT,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    MISSING,
    NOT_CONFIGURED,
    STALE,
    TIMEOUT,
    UNAVAILABLE,
    ArtifactError,
    default_project_config,
)


def _s3_key(evidence_id: str, data: bytes, *, prefix: str = "pfx", project: str = "A") -> str:
    return f"{prefix}/{project}/{evidence_id}/{digest_pair(data)[1]}"


def test_archive_success_keeps_local_original_and_scope_single_object(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data1 = b"archive-one"
    data2 = b"untouched-two"
    _, attached1, digest1 = stage_and_attach(store, data1, evidence_id="e1")
    _, attached2, _ = stage_and_attach(store, data2, evidence_id="e2")
    key1 = _s3_key("e1", data1)
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    local_path = artifacts_dir / "e1" / digest1.split(":", 1)[1]

    result = store.relocate(
        "artifact://A/e1",
        1,
        {"backend": "s3", "mode": "archive"},
        "op-archive-1",
    )
    assert result.status == "archived"
    assert result.mode == "archive"
    assert result.target == {"backend": "s3", "key": f"e1/{digest1.split(':', 1)[1]}"}
    assert result.reused_target is False
    assert result.location_rev == 2
    assert result.primary_location == {"backend": "local", "key": f"e1/{digest1.split(':', 1)[1]}"}
    assert central.get("bucket-a", key1) == data1
    assert local_path.read_bytes() == data1  # 保留本地原件
    # 仅处理 e1，不触碰 e2
    assert ("bucket-a", _s3_key("e2", data2)) not in central.objects
    assert all("e2" not in call["key"] for call in central.call_log())

    state = store.evidence_state("e1")
    assert state["primaryLocation"] == {"backend": "local", "key": f"e1/{digest1.split(':', 1)[1]}"}
    assert [loc["role"] for loc in state["locations"]] == ["primary", "archive"]
    assert state["locations"][-1]["backend"] == "s3"
    assert state["locations"][-1]["key"] == f"e1/{digest1.split(':', 1)[1]}"
    assert state["verified"] is True
    assert store.evidence_state("e2")["locationRev"] == 1

    # 同操作号重试：返回原回执，不重复写入/登记
    puts_before = len(central.call_log("put"))
    replay = store.relocate("artifact://A/e1", 1, {"backend": "s3", "mode": "archive"}, "op-archive-1")
    assert replay.to_dict() == result.to_dict()
    assert len(central.call_log("put")) == puts_before
    assert store.evidence_state("e1")["locationRev"] == 2

    # 操作号被用于不同参数：拒绝
    err = expect_error(
        ArtifactError,
        store.relocate,
        "e2",
        1,
        {"backend": "s3", "mode": "archive"},
        "op-archive-1",
    )
    assert err.code == IDEMPOTENCY_CONFLICT and err.rule == "operation_id_reused"

    # 回执不含端点/桶/前缀/本机路径
    rendered = json.dumps(result.to_dict(), ensure_ascii=False)
    for secret in ("s3-a.example.test", "bucket-a", "pfx", str(tmp_path), ".meta-flow"):
        assert secret not in rendered

    op = store.operation_status("op-archive-1")
    assert op["status"] == "archived"
    assert op["receipt"]["status"] == "archived"


def test_archive_verifies_source_before_writing_target(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"source-check"
    _, _, digest = stage_and_attach(store, data, evidence_id="e1")
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    path = artifacts_dir / "e1" / digest.split(":", 1)[1]
    path.write_bytes(b"bad" + b"x" * (len(data) - 3))

    err = expect_error(
        ArtifactError,
        store.relocate,
        "e1",
        1,
        {"backend": "s3", "mode": "archive"},
        "op-source-bad",
    )
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    assert central.call_log("put") == []
    assert not central.objects
    assert store.operation_status("op-source-bad")["status"] == "intent"

    # 补件重核后同操作号可继续：目标仍不存在，按源核验结果写入
    store.repair("e1", data)
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-source-bad")
    assert done.status == "archived"
    assert central.get("bucket-a", _s3_key("e1", data)) == data


def test_archive_fault_after_write_reuses_orphan_on_retry(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central, fault_injector=FaultOnce("relocate_after_write"))
    data = b"after-write-fault"
    stage_and_attach(store, data, evidence_id="e1")
    with pytest.raises(RuntimeError):
        store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-after-write")

    assert central.get("bucket-a", _s3_key("e1", data)) == data
    assert len(central.call_log("put")) == 1
    op = store.operation_status("op-after-write")
    assert op["status"] == "intent"
    assert store.evidence_state("e1")["locationRev"] == 1

    # 重试按操作号查证：已存在目标读回复核后复用，不再写一次
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-after-write")
    assert done.status == "archived"
    assert done.reused_target is True
    assert len(central.call_log("put")) == 1
    assert done.location_rev == 2


def test_archive_fault_after_intent_then_retry(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central, fault_injector=FaultOnce("relocate_after_intent"))
    data = b"intent-only"
    stage_and_attach(store, data, evidence_id="e1")
    with pytest.raises(RuntimeError):
        store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-intent")
    assert central.call_log() == []
    op = store.operation_status("op-intent")
    assert op["status"] == "intent"
    assert op["target"] == {"backend": "s3", "mode": "archive", "key": f"e1/{digest_pair(data)[1]}"}

    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-intent")
    assert done.status == "archived"
    assert central.get("bucket-a", _s3_key("e1", data)) == data
    assert len(central.call_log("put")) == 1


def test_archive_existing_target_matching_reused_or_conflict_not_overwritten(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"preexisting-target"
    stage_and_attach(store, data, evidence_id="e1")
    key = _s3_key("e1", data)
    central.put("bucket-a", key, data)

    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-existing")
    assert done.status == "archived"
    assert done.reused_target is True
    assert central.call_log("put") == []

    central2 = FakeS3Central()
    store2 = make_store(tmp_path / "pc2", project="A", s3=s3_cfg(), central=central2)
    store2.import_metadata(
        {
            "project": "A",
            "evidenceId": "e1",
            "candidate": "c1",
            "summary": "s",
            "digest": digest_pair(data)[0],
            "size": len(data),
            "media": "text/plain",
        }
    )
    # 本地先有正确原件，目标已有不同内容
    root2 = tmp_path / "pc2" / ".meta-flow"
    artifacts_dir2 = default_project_config(root2, "A").artifacts_dir
    path2 = artifacts_dir2 / "e1" / digest_pair(data)[1]
    path2.parent.mkdir(parents=True, exist_ok=True)
    path2.write_bytes(data)
    store2.repair("e1", data)
    central2.put("bucket-a", key, b"Z" * len(data))
    err = expect_error(ArtifactError, store2.relocate, "e1", 1, {"backend": "s3", "mode": "archive"}, "op-conflict")
    assert err.code == CONFLICT and err.rule == "target_content_mismatch"
    assert central2.get("bucket-a", key) == b"Z" * len(data)  # 不覆盖目标已有内容
    assert central2.call_log("put") == []
    assert store2.operation_status("op-conflict")["status"] != "archived"


def test_archive_target_timeout_then_retry_after_reconnect(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"timeout-archive"
    stage_and_attach(store, data, evidence_id="e1")
    central.timeout = True
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "archive"}, "op-timeout")
    assert err.code == TIMEOUT
    assert store.operation_status("op-timeout")["status"] == "intent"
    assert store.evidence_state("e1")["locationRev"] == 1

    central.timeout = False
    central.offline = True
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "archive"}, "op-timeout")
    assert err.code == UNAVAILABLE
    central.offline = False

    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-timeout")
    assert done.status == "archived"
    assert central.get("bucket-a", _s3_key("e1", data)) == data


def test_archive_config_changed_keeps_unverified(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central, fault_injector=FaultOnce("relocate_after_intent"))
    data = b"config-change-archive"
    stage_and_attach(store, data, evidence_id="e1")
    with pytest.raises(RuntimeError):
        store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-cfg")

    configure_project(
        tmp_path,
        "A",
        s3=s3_cfg(endpoint="https://s3-b.example.test", bucket="bucket-b", prefix="pfx2"),
    )
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "archive"}, "op-cfg")
    assert err.code == STALE and err.rule == "target_config_changed"
    op = store.operation_status("op-cfg")
    assert op["status"] == "stale_config"
    assert central.call_log("put") == []
    assert store.evidence_state("e1")["locationRev"] == 1

    # 新配置下用户同步/重新发起新操作号
    key_b = f"pfx2/A/e1/{digest_pair(data)[1]}"
    central.put("bucket-b", key_b, data)
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "archive"}, "op-cfg-new")
    assert done.status == "archived"
    assert central.get("bucket-b", key_b) == data


def test_archive_target_config_missing_rejected(tmp_path):
    store = make_store(tmp_path)  # 未配置 S3
    data = b"no-s3"
    stage_and_attach(store, data, evidence_id="e1")
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "archive"}, "op-no-s3")
    assert err.code == NOT_CONFIGURED and err.rule == "s3_not_configured"
    err = expect_error(ArtifactError, store.operation_status, "op-no-s3")
    assert err.code == MISSING


def test_relocate_expected_location_rev_and_validation(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"rev-check"
    stage_and_attach(store, data, evidence_id="e1")
    done = store.relocate("e1", 1, {"backend": "s3"}, "op-rev-1")
    assert done.location_rev == 2

    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3"}, "op-rev-stale")
    assert err.code == STALE and err.rule == "location_rev_stale"
    assert err.details["currentLocationRev"] == 2

    err = expect_error(ArtifactError, store.relocate, "e1", 2, {"backend": "s3"}, "bad op id")
    assert err.code == INVALID_ARGUMENT and err.rule == "operation_id_format"
    err = expect_error(ArtifactError, store.relocate, "e1", -1, {"backend": "s3"}, "op-neg")
    assert err.code == INVALID_ARGUMENT
    err = expect_error(ArtifactError, store.relocate, "e1", True, {"backend": "s3"}, "op-bool")
    assert err.code == INVALID_ARGUMENT
    err = expect_error(ArtifactError, store.relocate, "e99", 0, {"backend": "s3"}, "op-missing-ev")
    assert err.code == MISSING and err.rule == "evidence_not_found"

    for target in [
        "s3",
        {"backend": "s3", "extra": 1},
        {"backend": "gcs"},
        {"backend": "s3", "mode": "copy"},
        {"backend": "s3", "key": "../e1"},
        {"backend": "s3", "key": "_staging/x"},
        {"backend": "s3", "key": "/abs"},
    ]:
        err = expect_error(ArtifactError, store.relocate, "e1", 2, target, "op-bad-target")
        assert err.code == INVALID_ARGUMENT

    # 同位置归档/切换被拒绝
    key = f"e1/{digest_pair(data)[1]}"
    store2 = make_store(tmp_path / "pc2", s3=s3_cfg(), central=central)
    stage_and_attach(store2, data, evidence_id="e1")
    err = expect_error(
        ArtifactError, store2.relocate, "e1", 1, {"backend": "local", "key": key}, "op-same-local"
    )
    assert err.code == INVALID_ARGUMENT and err.rule == "archive_target_same_as_primary"
    err = expect_error(
        ArtifactError, store2.relocate, "e1", 1, {"backend": "local", "mode": "switch", "key": key}, "op-same-switch"
    )
    assert err.code == INVALID_ARGUMENT and err.rule == "switch_target_same_as_primary"

    no_actor = make_store(tmp_path / "pc-noactor", s3=s3_cfg(), central=central, actor=None)
    no_actor.import_metadata(
        {
            "project": "A",
            "evidenceId": "e1",
            "candidate": "c1",
            "summary": "s",
            "digest": digest_pair(data)[0],
            "size": len(data),
            "media": "text/plain",
        },
        actor="loader",
    )
    err = expect_error(ArtifactError, no_actor.relocate, "e1", 0, {"backend": "s3"}, "op-no-actor")
    assert err.code == DENIED and err.rule == "actor_missing"


def test_archive_to_local_other_key(tmp_path):
    store = make_store(tmp_path)
    data = b"local-archive-copy"
    stage_and_attach(store, data, evidence_id="e1")
    target_key = f"archive/e1/{digest_pair(data)[1]}"
    done = store.relocate("e1", 1, {"backend": "local", "key": target_key}, "op-local-archive")
    assert done.status == "archived"
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    assert (artifacts_dir / target_key).read_bytes() == data
    # 原 primary 保留
    assert (artifacts_dir / "e1" / digest_pair(data)[1]).read_bytes() == data
    assert done.primary_location == {"backend": "local", "key": f"e1/{digest_pair(data)[1]}"}


def test_switch_verifies_target_without_copy_and_keeps_originals(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"switch-display"
    _, _, digest = stage_and_attach(store, data, evidence_id="e1")
    digest_hex = digest.split(":", 1)[1]
    key = _s3_key("e1", data)
    central.put("bucket-a", key, data)
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    local_path = artifacts_dir / "e1" / digest_hex

    result = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch")
    assert result.status == "switched"
    assert result.mode == "switch"
    assert result.primary_location == {"backend": "s3", "key": f"e1/{digest_hex}"}
    assert result.location_rev == 2
    assert central.call_log("put") == []  # 不搬数据
    assert local_path.read_bytes() == data
    state = store.evidence_state("e1")
    assert state["verified"] is True
    assert state["primaryLocation"] == {"backend": "s3", "key": f"e1/{digest_hex}"}
    assert state["pendingLocation"] is None
    roles = [loc["role"] for loc in state["locations"]]
    assert roles == ["primary", "previous", "primary"]
    assert state["locations"][1]["backend"] == "local"

    full = store.fetch("e1", "full", "review")
    assert full.data == data
    assert full.location == {"backend": "s3", "key": f"e1/{digest_hex}"}
    before_calls = len(central.call_log())
    replay = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch")
    assert replay.to_dict() == result.to_dict()
    assert len(central.call_log()) == before_calls


def test_switch_target_missing_keeps_unverified_then_retry_success(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"switch-missing"
    _, _, digest = stage_and_attach(store, data, evidence_id="e1")
    digest_hex = digest.split(":", 1)[1]

    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-missing")
    assert err.code == MISSING and err.rule == "switch_target_missing"
    op = store.operation_status("op-switch-missing")
    assert op["status"] == "unverified"
    state = store.evidence_state("e1")
    assert state["primaryLocation"] == {"backend": "local", "key": f"e1/{digest_hex}"}
    assert state["locationRev"] == 1
    assert state["pendingLocation"]["backend"] == "s3"
    assert state["pendingLocation"]["key"] == f"e1/{digest_hex}"
    assert state["verified"] is True  # 原位置仍保留原结论，目标未核不切换到 primary

    # 用户同步目标后按同一操作号重试
    central.put("bucket-a", _s3_key("e1", data), data)
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-missing")
    assert done.status == "switched"
    assert store.evidence_state("e1")["pendingLocation"] is None
    assert store.evidence_state("e1")["locationRev"] == 2


def test_switch_target_conflict_keeps_unverified(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"switch-conflict"
    stage_and_attach(store, data, evidence_id="e1")
    key = _s3_key("e1", data)
    central.put("bucket-a", key, b"W" * len(data))

    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-conflict")
    assert err.code == CONFLICT and err.rule == "switch_target_conflict"
    assert store.operation_status("op-switch-conflict")["status"] == "unverified"
    state = store.evidence_state("e1")
    assert state["primaryLocation"]["backend"] == "local"
    assert state["locationRev"] == 1
    assert state["pendingLocation"]["backend"] == "s3"

    # 用户纠正目标内容后同一操作号重试
    central.put("bucket-a", key, data)
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-conflict")
    assert done.status == "switched"


def test_switch_timeout_and_unavailable_keep_unverified(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"switch-timeout"
    stage_and_attach(store, data, evidence_id="e1")
    central.put("bucket-a", _s3_key("e1", data), data)
    central.timeout = True
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-timeout")
    assert err.code == TIMEOUT
    assert store.operation_status("op-switch-timeout")["status"] == "unverified"
    assert store.evidence_state("e1")["locationRev"] == 1
    central.timeout = False

    central.offline = True
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-timeout")
    assert err.code == UNAVAILABLE
    central.offline = False

    done = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-timeout")
    assert done.status == "switched"
    assert central.call_log("put") == []


def test_switch_config_changed_after_intent_stale_unverified(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central, fault_injector=FaultOnce("relocate_after_intent"))
    data = b"switch-config-change"
    stage_and_attach(store, data, evidence_id="e1")
    central.put("bucket-a", _s3_key("e1", data), data)
    with pytest.raises(RuntimeError):
        store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-cfg")

    configure_project(
        tmp_path,
        "A",
        s3=s3_cfg(endpoint="https://s3-b.example.test", bucket="bucket-b", prefix="pfx2"),
    )
    err = expect_error(ArtifactError, store.relocate, "e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-cfg")
    assert err.code == STALE and err.rule == "target_config_changed"
    assert store.operation_status("op-switch-cfg")["status"] == "stale_config"
    state = store.evidence_state("e1")
    assert state["primaryLocation"]["backend"] == "local"
    assert state["locationRev"] == 1

    # 新配置新操作号：用户已同步目标后可切换
    key_b = f"pfx2/A/e1/{digest_pair(data)[1]}"
    central.put("bucket-b", key_b, data)
    done = store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-cfg-new")
    assert done.status == "switched"
    full = store.fetch("e1", "full", "review")
    assert full.data == data
    assert central.calls[-1]["bucket"] == "bucket-b"


def test_switch_same_logical_key_after_backend_switch_to_new_bucket(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"same-key-new-bucket"
    stage_and_attach(store, data, evidence_id="e1")
    digest_hex = digest_pair(data)[1]
    rel_key = f"e1/{digest_hex}"
    central.put("bucket-a", _s3_key("e1", data), data)
    store.relocate("e1", 1, {"backend": "s3", "mode": "switch"}, "op-switch-a")
    assert store.evidence_state("e1")["locationRev"] == 2

    configure_project(
        tmp_path,
        "A",
        s3=s3_cfg(endpoint="https://s3-b.example.test", bucket="bucket-b", prefix="pfx2"),
    )
    central.put("bucket-b", f"pfx2/A/{rel_key}", data)
    done = store.relocate("e1", 2, {"backend": "s3", "mode": "switch"}, "op-switch-b")
    assert done.status == "switched"
    assert store.evidence_state("e1")["locationRev"] == 3
    assert store.fetch("e1", "full", "review").data == data
    assert central.calls[-1]["bucket"] == "bucket-b"


def test_operation_status_errors_and_sanitization(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"op-status"
    stage_and_attach(store, data, evidence_id="e1")
    done = store.relocate("e1", 1, {"backend": "s3"}, "op-status-1")
    status = store.operation_status("op-status-1")
    assert status["status"] == "archived"
    assert status["receipt"] == done.to_dict()
    rendered = json.dumps(status, ensure_ascii=False)
    for secret in ("s3-a.example.test", "bucket-a", "pfx", str(tmp_path)):
        assert secret not in rendered

    err = expect_error(ArtifactError, store.operation_status, "missing-op")
    assert err.code == MISSING and err.rule == "operation_not_found"
    err = expect_error(ArtifactError, store.operation_status, "bad op")
    assert err.code == INVALID_ARGUMENT
    no_actor = make_store(tmp_path / "pc2", s3=s3_cfg(), central=central, actor=None)
    err = expect_error(ArtifactError, no_actor.operation_status, "op-status-1")
    assert err.code == DENIED
