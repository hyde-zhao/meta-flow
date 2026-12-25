from __future__ import annotations

import json

import pytest
from test_artifact_store_support import (
    FaultOnce,
    digest_pair,
    expect_error,
    make_store,
    stage_and_attach,
)

from meta_flow.artifact_store import (
    CONFLICT,
    CROSS_PROJECT,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    LIMIT_EXCEEDED,
    MISSING,
    STALE,
    ArtifactError,
    Policy,
    default_project_config,
    load_project_config,
)


def test_stage_attach_fetch_roundtrip(tmp_path):
    store = make_store(tmp_path)
    data = b"hello artifact e1\n"
    staged, attached, digest = stage_and_attach(store, data)

    assert staged.status == "staged"
    assert staged.index_rev == 0
    assert attached.evidence_id == "e1"
    assert attached.status == "verified"
    assert attached.verified_at
    assert attached.location == {
        "backend": "local",
        "key": f"e1/{digest.split(':', 1)[1]}",
    }
    assert attached.location_rev == 1
    assert attached.index_rev == 1
    assert attached.metadata == {
        "project": "A",
        "evidenceId": "e1",
        "candidate": "c1",
        "summary": "证据摘要",
        "digest": digest,
        "size": len(data),
        "media": "text/plain",
    }
    assert store.revision() == 1

    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    assert (artifacts_dir / "e1" / digest.split(":", 1)[1]).read_bytes() == data

    meta = store.fetch("e1", purpose="review")
    assert meta.mode == "metadata"
    assert meta.verified is True
    assert meta.metadata == attached.metadata
    assert meta.data is None

    full = store.fetch("e1", "full", "review")
    assert full.mode == "full"
    assert full.verified is True
    assert full.data == data
    assert full.verified_at


def test_stage_integrity_validation_and_cleanup(tmp_path):
    store = make_store(tmp_path)
    data = b"payload"
    good_digest, _ = digest_pair(data)
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir

    wrong_digest = "sha256:" + "0" * 64
    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        wrong_digest,
        len(data),
        "text/plain",
        {"summary": "坏摘要"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    assert not (artifacts_dir / "_staging").exists() or not list(
        (artifacts_dir / "_staging").glob("*.obj")
    )

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        good_digest,
        len(data) + 2,
        "text/plain",
        {"summary": "错长度"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "size_mismatch"

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        good_digest,
        1,
        "text/plain",
        {"summary": "超长"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "size_mismatch"

    assert store.revision() == 0
    staged = store.stage("A", "c1", good_digest, len(data), "text/plain", {"summary": "正常"}, data=data)
    assert staged.upload_id.startswith("up-")
    attached = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert attached.evidence_id == "e1"


def test_stage_digest_normalization_and_request_id_idempotency(tmp_path):
    store = make_store(tmp_path)
    data = b"request-id-payload"
    _, digest_hex = digest_pair(data)

    staged1 = store.stage(
        "A", "c1", digest_hex.upper(), len(data), "text/plain", {"summary": "重试"}, data=data, request_id="req-1"
    )
    staged2 = store.stage(
        "A", "c1", f"SHA256:{digest_hex}", len(data), "text/plain", {"summary": "重试"}, data=data, request_id="req-1"
    )
    assert staged1.upload_id == staged2.upload_id
    assert staged1.digest == staged2.digest == f"sha256:{digest_hex}"
    assert staged1.created_at == staged2.created_at

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c2",
        digest_hex,
        len(data),
        "text/plain",
        {"summary": "重试"},
        data=data,
        request_id="req-1",
    )
    assert err.code == IDEMPOTENCY_CONFLICT and err.rule == "request_reused_with_different_params"

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest_hex,
        len(data),
        "text/plain",
        {"summary": "重试"},
        data=b"x" * len(data),
        request_id="req-1",
    )
    assert err.code == CONFLICT and err.rule == "digest_mismatch"

    # 仅按请求号查询原结果（不再提供字节）
    queried = store.stage(
        "A", "c1", digest_hex, len(data), "text/plain", {"summary": "重试"}, request_id="req-1"
    )
    assert queried.upload_id == staged1.upload_id


def test_stage_policy_and_argument_errors(tmp_path):
    store = make_store(tmp_path)
    data = b"abc"
    digest, _ = digest_pair(data)

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x", "max_bytes": 2},
        data=data,
    )
    assert err.code == LIMIT_EXCEEDED

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "image/png",
        {"summary": "x", "allowed_media": ["text/plain"]},
        data=data,
    )
    assert err.code == DENIED and err.rule == "media_not_allowed"

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x"},
        data=data,
        source=tmp_path / "file.bin",
    )
    assert err.code == INVALID_ARGUMENT

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x"},
    )
    assert err.code == INVALID_ARGUMENT

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        "not-a-digest",
        len(data),
        "text/plain",
        {"summary": "x"},
        data=data,
    )
    assert err.code == INVALID_ARGUMENT

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x", "unknown": True},
        data=data,
    )
    assert err.code == INVALID_ARGUMENT

    err = expect_error(
        ArtifactError,
        store.stage,
        "B",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x"},
        data=data,
    )
    assert err.code == CROSS_PROJECT


def test_stage_source_file_and_missing_source(tmp_path):
    store = make_store(tmp_path)
    data = b"from-source-file"
    digest, _ = digest_pair(data)
    src = tmp_path / "source.bin"
    src.write_bytes(data)

    staged = store.stage("A", "c1", digest, len(data), "application/octet-stream", {"summary": "文件"}, source=src)
    attached = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert attached.status == "verified"
    assert store.fetch("e1", "full", "check").data == data

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "application/octet-stream",
        {"summary": "缺文件"},
        source=tmp_path / "missing.bin",
    )
    assert err.code == MISSING and err.rule == "source_missing"


def test_stage_write_failure_only_stops_that_object(tmp_path):
    store = make_store(tmp_path)
    data = b"first"
    digest, _ = digest_pair(data)
    fault = FaultOnce("stage_after_write")
    store._fault_injector = fault

    with pytest.raises(RuntimeError):
        store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "中断"}, data=data, request_id="req-fail")

    # 其他对象不受影响
    other = b"second"
    other_digest, _ = digest_pair(other)
    staged_other = store.stage("A", "c2", other_digest, len(other), "text/plain", {"summary": "正常"}, data=other)
    assert staged_other.status == "staged"

    # 原请求号重试成功（未留下重复登记）
    retried = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "中断"}, data=data, request_id="req-fail")
    assert retried.upload_id.startswith("up-")
    attached = store.attach(retried.upload_id, "v1", retried.index_rev)
    assert attached.status == "verified"


def test_stage_before_record_reuses_staged_object(tmp_path):
    store = make_store(tmp_path)
    data = b"reuse-staged"
    digest, digest_hex = digest_pair(data)
    fault = FaultOnce("stage_before_record")
    store._fault_injector = fault
    with pytest.raises(RuntimeError):
        store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "x"}, data=data, request_id="req-reuse")

    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    staged_files = list((artifacts_dir / "_staging").glob("*.obj"))
    assert len(staged_files) == 1
    assert staged_files[0].read_bytes() == data

    staged = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "x"}, data=data, request_id="req-reuse")
    staged_files = list((artifacts_dir / "_staging").glob("*.obj"))
    assert len(staged_files) == 1
    attached = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert attached.evidence_id == "e1"
    assert attached.location["key"] == f"e1/{digest_hex}"


def test_attach_pending_then_bytes_arrive(tmp_path):
    store = make_store(tmp_path)
    data = b"pending-later"
    digest, digest_hex = digest_pair(data)
    staged = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "待证"}, data=data)
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    staged_path = artifacts_dir / "_staging" / f"{staged.upload_id}.obj"
    saved = staged_path.read_bytes()
    staged_path.unlink()

    pending = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert pending.status == "pending"
    assert pending.evidence_id == "e1"
    assert pending.verified_at is None
    assert pending.location_rev == 0
    state = store.evidence_state("e1")
    assert state["status"] == "pending"
    assert state["verified"] is False
    meta = store.fetch("e1", purpose="gate")
    assert meta.verified is False
    assert meta.reason == "original_unavailable"
    assert "原件不可用，未重新验证" in meta.message

    # 同参数重试仍为 pending；字节仍缺失
    again = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert again.status == "pending"

    err = expect_error(
        ArtifactError, store.attach, staged.upload_id, "v2", staged.index_rev
    )
    assert err.code == IDEMPOTENCY_CONFLICT

    # 字节补齐后按同一上传重试 → 读回核验并关联
    staged_path.write_bytes(saved)
    verified = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert verified.status == "verified"
    assert verified.evidence_id == "e1"
    assert verified.location_rev == 1
    assert verified.location["key"] == f"e1/{digest_hex}"
    assert store.fetch("e1", "full", "gate").data == data


def test_attach_file_written_but_registration_failed_retry(tmp_path):
    store = make_store(tmp_path)
    data = b"promoted-before-register"
    digest, digest_hex = digest_pair(data)
    staged = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "x"}, data=data)
    fault = FaultOnce("attach_after_promote")
    store._fault_injector = fault
    with pytest.raises(RuntimeError):
        store.attach(staged.upload_id, "v1", staged.index_rev)

    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    final_path = artifacts_dir / "e1" / digest_hex
    assert final_path.read_bytes() == data
    assert store.revision() == 0

    result = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert result.status == "verified"
    assert result.location["key"] == f"e1/{digest_hex}"
    assert store.revision() == 1
    assert store.fetch("e1", "full", "verify").data == data

    replay = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert replay.evidence_id == result.evidence_id
    assert replay.verified_at == result.verified_at
    assert store.revision() == 1
    err = expect_error(ArtifactError, store.attach, staged.upload_id, "v2", staged.index_rev)
    assert err.code == IDEMPOTENCY_CONFLICT and err.rule == "upload_already_attached"


def test_attach_before_record_fault_then_retry(tmp_path):
    store = make_store(tmp_path)
    data = b"before-record"
    digest, _ = digest_pair(data)
    staged = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "x"}, data=data)
    store._fault_injector = FaultOnce("attach_before_record")
    with pytest.raises(RuntimeError):
        store.attach(staged.upload_id, "v1", staged.index_rev)
    assert store.revision() == 0
    result = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert result.status == "verified"
    assert store.revision() == 1


def test_attach_expected_rev_and_missing_upload(tmp_path):
    store = make_store(tmp_path)
    d1, _ = digest_pair(b"one")
    d2, _ = digest_pair(b"two")
    s1 = store.stage("A", "c1", d1, 3, "text/plain", {"summary": "1"}, data=b"one")
    s2 = store.stage("A", "c2", d2, 3, "text/plain", {"summary": "2"}, data=b"two")
    assert s1.upload_id != s2.upload_id

    assert store.attach(s1.upload_id, "v1", 0).evidence_id == "e1"
    err = expect_error(ArtifactError, store.attach, s2.upload_id, "v1", 0)
    assert err.code == STALE
    assert err.details["currentRev"] == 1
    assert err.details["expectedRev"] == 0
    attached2 = store.attach(s2.upload_id, "v1", 1)
    assert attached2.evidence_id == "e2"
    assert store.revision() == 2

    err = expect_error(ArtifactError, store.attach, "up-does-not-exist", "v1", 2)
    assert err.code == MISSING and err.rule == "upload_not_found"


def test_import_metadata_pending_and_attach_explicit_id(tmp_path):
    store = make_store(tmp_path)
    data = b"imported-evidence"
    digest, _ = digest_pair(data)
    record = {
        "project": "A",
        "evidenceId": "e7",
        "candidate": "c1",
        "summary": "旧结论引用的证据",
        "digest": digest,
        "size": len(data),
        "media": "text/plain",
    }
    imported = store.import_metadata(record)
    assert imported.created is True
    assert imported.status == "pending"
    assert imported.index_rev == 1
    assert store.contract_metadata("e7") == record
    state = store.evidence_state("e7")
    assert state["status"] == "pending"
    assert state["verified"] is False

    # 同 ID 同内容幂等
    again = store.import_metadata(record)
    assert again.created is False
    assert again.index_rev == 1

    # 同 ID 异内容拒绝
    bad = dict(record)
    bad["digest"] = "sha256:" + "1" * 64
    err = expect_error(ArtifactError, store.import_metadata, bad)
    assert err.code == CONFLICT and err.rule == "same_id_different_content"

    # 多余字段（本机位置等）不得进入契约元数据
    extra = dict(record)
    extra["path"] = "/tmp/local"
    err = expect_error(ArtifactError, store.import_metadata, extra)
    assert err.code == INVALID_ARGUMENT and err.rule == "metadata_fields"

    bad_project = dict(record)
    bad_project["project"] = "B"
    err = expect_error(ArtifactError, store.import_metadata, bad_project)
    assert err.code == CROSS_PROJECT

    # Stage 使用同 ID 且元数据兼容，Attach 后从 pending 转 verified
    staged = store.stage(
        "A", "c1", digest, len(data), "text/plain", {"summary": "", "evidence_id": "e7"}, data=data
    )
    assert staged.index_rev == 1
    attached = store.attach(staged.upload_id, "v1", 1)
    assert attached.evidence_id == "e7"
    assert attached.status == "verified"
    assert attached.metadata["summary"] == "旧结论引用的证据"
    assert store.fetch("e7", "full", "recheck").data == data


def test_stage_pending_metadata_mismatch_rejected(tmp_path):
    store = make_store(tmp_path)
    data = b"pending-mismatch"
    digest, _ = digest_pair(data)
    store.import_metadata(
        {
            "project": "A",
            "evidenceId": "e7",
            "candidate": "c1",
            "summary": "summary-old",
            "digest": digest,
            "size": len(data),
            "media": "text/plain",
        }
    )
    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c2",
        digest,
        len(data),
        "text/plain",
        {"summary": "x", "evidence_id": "e7"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "pending_metadata_mismatch"

    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "summary-new", "evidence_id": "e7"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "summary_mismatch"


def test_stage_evidence_id_collision_with_verified(tmp_path):
    store = make_store(tmp_path)
    stage_and_attach(store, b"first", evidence_id="e7")
    data = b"second"
    digest, _ = digest_pair(data)
    err = expect_error(
        ArtifactError,
        store.stage,
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x", "evidence_id": "e7"},
        data=data,
    )
    assert err.code == CONFLICT and err.rule == "evidence_already_verified"

    # 自动编号跳过已占用 ID
    staged = store.stage("A", "c1", digest, len(data), "text/plain", {"summary": "x"}, data=data)
    attached = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert attached.evidence_id == "e1"


def test_receipts_do_not_leak_local_paths(tmp_path):
    store = make_store(tmp_path)
    staged, attached, _ = stage_and_attach(store, b"receipt-safe")
    root_text = str(tmp_path)
    for payload in (staged.to_dict(), attached.to_dict(), store.evidence_state("e1")):
        rendered = json.dumps(payload, ensure_ascii=False)
        assert root_text not in rendered
        assert ".meta-flow" not in rendered
        assert "/tmp" not in rendered

    cfg = load_project_config(tmp_path / ".meta-flow", "A")
    assert cfg.project == "A"
    assert Policy.coerce({"actor": "worker"}).actor == "worker"
