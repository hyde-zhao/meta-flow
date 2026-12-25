from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_artifact_store_support import (
    FailingPutLocal,
    FakeS3Central,
    TimeoutLocal,
    configure_project,
    digest_pair,
    expect_error,
    fake_credential_resolver,
    make_store,
    s3_cfg,
    stage_and_attach,
)

from meta_flow.artifact_store import (
    CONFLICT,
    CROSS_PROJECT,
    DENIED,
    INVALID_ARGUMENT,
    MISSING,
    NOT_CONFIGURED,
    TIMEOUT,
    UNAVAILABLE,
    AccessRequest,
    ArtifactError,
    LocalBackend,
    ProjectConfig,
    default_project_config,
    save_project_config,
)
from meta_flow.artifact_store.errors import BackendFailure


def _pending_record(data: bytes, *, evidence_id: str = "e7", summary: str = "旧结论证据") -> dict:
    digest, _ = digest_pair(data)
    return {
        "project": "A",
        "evidenceId": evidence_id,
        "candidate": "c1",
        "summary": summary,
        "digest": digest,
        "size": len(data),
        "media": "text/plain",
    }


def _switch_to_s3(store, central, base: Path, data: bytes, *, bucket: str = "bucket-a", prefix: str = "pfx"):
    _, attached, digest = stage_and_attach(store, data, evidence_id="e1")
    digest_hex = digest.split(":", 1)[1]
    key = f"{prefix}/A/e1/{digest_hex}"
    central.put(bucket, key, data)
    result = store.relocate(
        "artifact://A/e1",
        1,
        {"backend": "s3", "mode": "switch"},
        "op-switch-1",
    )
    assert result.status == "switched"
    return result, key


def test_fetch_metadata_only_does_not_access_backend_or_credentials(tmp_path):
    central = FakeS3Central()
    credential_calls = []

    def resolver(ref: str):
        credential_calls.append(ref)
        return {"token": "secret"}

    store = make_store(
        tmp_path,
        s3=s3_cfg(),
        central=central,
        credential_resolver=resolver,
    )
    stage_and_attach(store, b"meta-only")
    central.calls.clear()
    credential_calls.clear()

    result = store.fetch("e1", purpose="review")
    assert result.mode == "metadata"
    assert result.verified is True
    assert result.metadata["evidenceId"] == "e1"
    assert result.data is None
    assert central.calls == []
    assert credential_calls == []


def test_fetch_metadata_only_does_not_touch_local_backend_either(tmp_path):
    store = make_store(tmp_path)
    data = b"metadata-purity"
    _, attached, digest = stage_and_attach(store, data, evidence_id="e1")
    root = tmp_path / ".meta-flow"
    cfg = default_project_config(root, "A")

    class CountingLocal(LocalBackend):
        def __init__(self, artifacts_dir):
            super().__init__(artifacts_dir)
            self.calls: list[str] = []

        def get(self, key: str, *, timeout: float | None = None) -> bytes:
            self.calls.append("get")
            return super().get(key, timeout=timeout)

        def get_range(self, key: str, start: int, end: int, *, timeout: float | None = None) -> bytes:
            self.calls.append("get_range")
            return super().get_range(key, start, end, timeout=timeout)

        def size(self, key: str, *, timeout: float | None = None) -> int:
            self.calls.append("size")
            return super().size(key, timeout=timeout)

        def put(self, key: str, data: bytes, *, timeout: float | None = None) -> None:
            self.calls.append("put")
            super().put(key, data, timeout=timeout)

    counting = CountingLocal(cfg.artifacts_dir)
    store._backends["local"] = counting
    meta = store.fetch("e1", purpose="review")
    assert meta.mode == "metadata"
    assert meta.verified is True
    assert meta.metadata == attached.metadata
    assert "未读取原件" in meta.message
    assert counting.calls == []

    # 请求原件时才访问所选位置
    full = store.fetch("e1", "full", "review")
    assert full.data == data
    assert counting.calls == ["get"]
    # 预检按门禁需要核验本地内容
    pre = store.preflight(["e1"], purpose="gate")
    assert pre.all_usable is True
    assert counting.calls == ["get", "size", "get"]


def test_fetch_authorization_and_purpose(tmp_path):
    store = make_store(tmp_path, actor="worker")
    stage_and_attach(store, b"auth")

    err = expect_error(ArtifactError, store.fetch, "e1")
    assert err.code == DENIED and err.rule == "purpose_required"

    err = expect_error(ArtifactError, store.fetch, "e1", purpose="   ")
    assert err.code == DENIED and err.rule == "purpose_required"

    no_actor = make_store(tmp_path / "pc2", actor=None)
    no_actor.import_metadata(_pending_record(b"auth", evidence_id="e1"), actor="loader")
    err = expect_error(ArtifactError, no_actor.fetch, "e1", purpose="review")
    assert err.code == DENIED and err.rule == "actor_missing"

    for decision, reason in [(False, "authorizer_denied"), (None, "authorizer_denied"), ({"allowed": "yes"}, "authorizer_denied")]:
        denied_store = make_store(tmp_path / f"pc-{reason}-{id(decision)}")
        denied_store.import_metadata(_pending_record(b"auth", evidence_id="e1"))
        denied_store._authorizer = lambda req, value=decision: value
        err = expect_error(ArtifactError, denied_store.fetch, "e1", purpose="review")
        assert err.code == DENIED

    def raising_authorizer(req: AccessRequest):
        raise RuntimeError("boom")

    boom_store = make_store(tmp_path / "pc-boom")
    boom_store.import_metadata(_pending_record(b"auth", evidence_id="e1"))
    boom_store._authorizer = raising_authorizer
    err = expect_error(ArtifactError, boom_store.fetch, "e1", purpose="review")
    assert err.code == DENIED and err.rule == "authorizer_error"

    seen = []

    def allowing(req: AccessRequest):
        seen.append(req)
        return {"allowed": True}

    ok_store = make_store(tmp_path / "pc-ok")
    ok_store.import_metadata(_pending_record(b"auth", evidence_id="e1"))
    ok_store._authorizer = allowing
    result = ok_store.fetch("e1", purpose="review")
    assert result.mode == "metadata"
    assert seen and seen[0].action == "fetch"
    assert seen[0].purpose == "review"
    assert seen[0].project == "A"


def test_fetch_cross_project_and_missing_evidence(tmp_path):
    store = make_store(tmp_path)
    stage_and_attach(store, b"cross")
    err = expect_error(ArtifactError, store.fetch, "artifact://B/e1", purpose="review")
    assert err.code == CROSS_PROJECT and err.rule == "cross_project_reference"
    err = expect_error(ArtifactError, store.fetch, "artifact://A/../e1", purpose="review")
    assert err.code in ("INVALID_REF", "INVALID_ARGUMENT")
    err = expect_error(ArtifactError, store.fetch, "e99", purpose="review")
    assert err.code == MISSING and err.rule == "evidence_not_found"


def test_fetch_full_and_range_integrity(tmp_path):
    store = make_store(tmp_path)
    data = b"0123456789abcdef"
    _, attached, digest = stage_and_attach(store, data)
    digest_hex = digest.split(":", 1)[1]
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    path = artifacts_dir / "e1" / digest_hex

    part = store.fetch("e1", {"start": 3, "end": 7}, "preview")
    assert part.mode == "range"
    assert part.data == data[3:7]
    assert part.verified is False
    assert part.reason == "partial_range_not_verified"
    assert "不构成完整验证" in part.message

    full_slice = store.fetch("e1", (0, len(data)), "preview")
    assert full_slice.mode == "range"
    assert full_slice.verified is False

    err = expect_error(ArtifactError, store.fetch, "e1", (-1, 2), "preview")
    assert err.code == INVALID_ARGUMENT and err.rule == "range_invalid"
    err = expect_error(ArtifactError, store.fetch, "e1", (0, len(data) + 1), "preview")
    assert err.code == INVALID_ARGUMENT
    err = expect_error(ArtifactError, store.fetch, "e1", (5, 2), "preview")
    assert err.code == INVALID_ARGUMENT
    err = expect_error(ArtifactError, store.fetch, "e1", (True, 2), "preview")
    assert err.code == INVALID_ARGUMENT
    err = expect_error(ArtifactError, store.fetch, "e1", "partial", "preview")
    assert err.code == INVALID_ARGUMENT

    # 损坏同长度：完整读取报摘要冲突；区间读取不构成完整验证且长度仍一致
    path.write_bytes(b"X" * len(data))
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    assert err.details["expectedDigest"] == digest
    assert "expectedDigest" in err.details
    assert "actualDigest" in err.details
    ranged_corrupt = store.fetch("e1", (0, 4), "preview")
    assert ranged_corrupt.verified is False
    assert ranged_corrupt.data == b"XXXX"

    # 长度变化：完整读取与区间读取都先报长度冲突
    path.write_bytes(data + b"extra")
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT and err.rule == "size_mismatch"
    err = expect_error(ArtifactError, store.fetch, "e1", (0, 4), "preview")
    assert err.code == CONFLICT and err.rule == "size_mismatch"

    # 缺失：完整读取报 MISSING，不静默取其他位置
    path.unlink()
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == MISSING
    # 元数据读取仍返回原结论
    meta = store.fetch("e1", purpose="review")
    assert meta.metadata == attached.metadata


def test_fetch_local_timeout_and_unavailable_distinguished(tmp_path):
    data = b"timeout-local"
    store_timeout = make_store(tmp_path / "p1")
    stage_and_attach(store_timeout, data)
    root = tmp_path / "p1" / ".meta-flow"
    cfg = default_project_config(root, "A")
    backend = TimeoutLocal(cfg.artifacts_dir)
    store_timeout._backends["local"] = backend
    err = expect_error(ArtifactError, store_timeout.fetch, "e1", "full", "review")
    assert err.code == TIMEOUT

    class DeniedLocal(TimeoutLocal):
        def get(self, key: str, *, timeout: float | None = None) -> bytes:
            del key, timeout
            raise BackendFailure("denied", "access_denied")

    backend2 = DeniedLocal(cfg.artifacts_dir)
    store_timeout._backends["local"] = backend2
    err = expect_error(ArtifactError, store_timeout.fetch, "e1", "full", "review")
    assert err.code == DENIED


def test_s3_switch_fetch_modes_and_errors(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"remote-evidence"
    result, key = _switch_to_s3(store, central, tmp_path, data)
    assert result.primary_location == {"backend": "s3", "key": f"e1/{digest_pair(data)[1]}"}

    meta = store.fetch("e1", purpose="review")
    assert meta.verified is True
    assert meta.location == {"backend": "s3", "key": f"e1/{digest_pair(data)[1]}"}

    full = store.fetch("e1", "full", "review")
    assert full.verified is True
    assert full.data == data
    assert full.location == {"backend": "s3", "key": f"e1/{digest_pair(data)[1]}"}

    part = store.fetch("e1", (0, 5), "review")
    assert part.data == data[:5]
    assert part.verified is False

    central.timeout = True
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == TIMEOUT
    central.timeout = False

    central.offline = True
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == UNAVAILABLE
    central.offline = False

    central.denied_buckets.add("bucket-a")
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == DENIED
    central.denied_buckets.clear()

    central.delete("bucket-a", key)
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == MISSING
    # 不静默取本地原件（切换后 primary 为 s3）
    central.put("bucket-a", key, data)
    path = central.objects[("bucket-a", key)]
    central.put("bucket-a", key, b"x" * len(path))
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT and err.rule == "digest_mismatch"

    # 回执与错误不含端点、桶、前缀
    rendered = json.dumps(full.to_dict(), ensure_ascii=False)
    for secret in ("s3-a.example.test", "bucket-a", "pfx/"):
        assert secret not in rendered
    err_text = str(err)
    for secret in ("s3-a.example.test", "bucket-a"):
        assert secret not in err_text


def test_s3_not_configured_and_config_change_stale(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"config-flip"
    _switch_to_s3(store, central, tmp_path, data)

    root = tmp_path / ".meta-flow"
    cfg = default_project_config(root, "A")
    save_project_config(root, ProjectConfig(project="A", artifacts_dir=cfg.artifacts_dir, s3=None))

    meta = store.fetch("e1", purpose="review")
    assert meta.verified is False
    assert meta.reason == "configuration_missing"
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == NOT_CONFIGURED
    # 本地新增/无关任务继续，无需远端配置
    other = stage_and_attach(store, b"local-still-works")
    assert other[1].status == "verified"

    # 配置改到另一桶/前缀且用户已同步：旧核验不自动套用；完整读取按新地址核验
    configure_project(
        tmp_path,
        "A",
        s3=s3_cfg(endpoint="https://s3-b.example.test", bucket="bucket-b", prefix="pfx2"),
    )
    meta2 = store.fetch("e1", purpose="review")
    assert meta2.verified is False
    assert meta2.reason == "verification_stale"
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == MISSING

    digest_hex = digest_pair(data)[1]
    new_key = f"pfx2/A/e1/{digest_hex}"
    central.put("bucket-b", new_key, data)
    full = store.fetch("e1", "full", "review")
    assert full.verified is True
    assert full.data == data
    assert full.location == {"backend": "s3", "key": f"e1/{digest_hex}"}
    assert central.calls[-1]["bucket"] == "bucket-b"
    assert central.calls[-1]["key"] == new_key

    # 同名同键但内容不同：报摘要冲突，不利用旧成功记录
    central.put("bucket-b", new_key, b"Z" * len(data))
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT and err.rule == "digest_mismatch"


def test_s3_credential_missing_and_client_missing(tmp_path):
    central = FakeS3Central()
    make_store(
        tmp_path,
        s3=s3_cfg(credential_ref="cred:unknown"),
        central=central,
        credential_resolver=fake_credential_resolver,
    )
    # 先导入 pending 并把 primary 切到 s3 需要先有凭据；这里用已有 store 配置后移除 resolver 模拟凭据不可用
    store2 = make_store(tmp_path / "pc-b", s3=s3_cfg(), central=central)
    data = b"cred-check"
    _switch_to_s3(store2, central, tmp_path / "pc-b", data)
    store2._credential_resolver = lambda ref: None
    err = expect_error(ArtifactError, store2.fetch, "e1", "full", "review")
    assert err.code == DENIED and err.rule == "credential_missing"

    store2._credential_resolver = fake_credential_resolver
    store2._s3_client_factory = None
    err = expect_error(ArtifactError, store2.fetch, "e1", "full", "review")
    assert err.code == NOT_CONFIGURED and err.rule == "s3_client_unavailable"


# ---- Repair --------------------------------------------------------------


def test_repair_imported_pending_supplied_bytes_and_metadata_preserved(tmp_path):
    store = make_store(tmp_path)
    data = b"repaired-evidence"
    record = _pending_record(data)
    store.import_metadata(record)
    assert store.evidence_state("e7")["verified"] is False

    result = store.repair("artifact://A/e7", data)
    assert result.status == "verified"
    assert result.installed is True
    assert result.result == "verified"
    assert result.metadata == record
    assert result.location == {"backend": "local", "key": f"e7/{digest_pair(data)[1]}"}
    assert result.location_rev == 1

    state = store.evidence_state("e7")
    assert state["verified"] is True
    assert state["metadata"] == record
    assert state["locations"][-1]["role"] == "primary"
    assert state["repairs"][-1]["result"] == "verified"
    assert state["repairs"][-1]["installed"] is True
    assert store.fetch("e7", "full", "recheck").data == data
    assert store.fetch("e7", purpose="history").metadata == record

    # 再次 Repair 同字节：验证成功、不改变原结论
    again = store.repair("e7", data)
    assert again.status == "verified"
    assert again.metadata == record
    assert len(store.evidence_state("e7")["repairs"]) == 2


def test_repair_path_and_claim_validation(tmp_path):
    store = make_store(tmp_path)
    data = b"claim-check"
    record = _pending_record(data)
    store.import_metadata(record)
    src = tmp_path / "supplied.bin"
    src.write_bytes(data)

    result = store.repair(
        "e7",
        {
            "path": src,
            "project": "A",
            "candidate": "c1",
            "size": len(data),
            "digest": record["digest"],
            "media": "text/plain",
        },
    )
    assert result.installed is True
    assert store.fetch("e7", "full", "check").data == data

    # 新项目/新证据测试拒绝分支
    store2 = make_store(tmp_path / "pc2")
    store2.import_metadata(record)

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "project": "B"})
    assert err.code == CROSS_PROJECT and err.rule == "supplied_project_mismatch"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "candidate": "c9"})
    assert err.code == CONFLICT and err.rule == "candidate_mismatch"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "digest": "sha256:" + "0" * 64})
    assert err.code == CONFLICT and err.rule == "supplied_digest_mismatch"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "size": len(data) + 1})
    assert err.code == CONFLICT and err.rule == "supplied_size_mismatch"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "media": "image/png"})
    assert err.code == CONFLICT and err.rule == "supplied_media_mismatch"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": tmp_path / "none.bin"})
    assert err.code == MISSING and err.rule == "supplied_missing"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": tmp_path})
    assert err.code == INVALID_ARGUMENT and err.rule == "supplied_not_file"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "data": data})
    assert err.code == INVALID_ARGUMENT and err.rule == "supplied_source_required"

    err = expect_error(ArtifactError, store2.repair, "e7", {"path": src, "unknown": 1})
    assert err.code == INVALID_ARGUMENT and err.rule == "supplied_object_fields"

    err = expect_error(ArtifactError, store2.repair, "e7", {"backend": "s3"})
    assert err.code == INVALID_ARGUMENT and err.rule == "supplied_backend_key"

    # 错误内容不改动原元数据与历史结论
    wrong = b"Y" * len(data)
    err = expect_error(ArtifactError, store2.repair, "e7", wrong)
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    state = store2.evidence_state("e7")
    assert state["metadata"] == record
    assert state["verified"] is False
    assert state["repairs"] == []


def test_repair_conflict_then_regenerated_evidence_new_id(tmp_path):
    store = make_store(tmp_path)
    old_data = b"old-conclusion"
    record = _pending_record(old_data, evidence_id="e7")
    store.import_metadata(record)
    new_data = b"regenerated-evidence"  # 不同字节、不同长度

    err = expect_error(ArtifactError, store.repair, "e7", new_data)
    assert err.code == CONFLICT
    assert store.contract_metadata("e7") == record
    assert store.evidence_state("e7")["status"] == "pending"

    # 重新生成的证据另建 ID，原结论保留
    _, attached, digest = stage_and_attach(store, new_data, evidence_id="e8", summary="重新生成")
    assert attached.evidence_id == "e8"
    assert attached.metadata["digest"] == digest
    assert store.contract_metadata("e7") == record
    assert store.evidence_state("e7")["status"] == "pending"
    assert store.fetch("e8", "full", "verify").data == new_data


def test_repair_damaged_local_object_restores_from_supplied(tmp_path):
    store = make_store(tmp_path)
    data = b"undamaged-bytes"
    _, attached, digest = stage_and_attach(store, data)
    digest_hex = digest.split(":", 1)[1]
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    path = artifacts_dir / "e1" / digest_hex
    path.write_bytes(b"corrupted" + b"x" * (len(data) - len("corrupted")))
    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT

    repaired = store.repair("e1", data)
    assert repaired.status == "verified"
    assert repaired.installed is True
    assert repaired.metadata == attached.metadata
    assert path.read_bytes() == data
    assert store.fetch("e1", "full", "review").data == data


def test_repair_from_backend_descriptor(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"s3-recovered"
    record = _pending_record(data, evidence_id="e7")
    store.import_metadata(record)
    digest_hex = digest_pair(data)[1]
    full_key = f"pfx/A/e7/{digest_hex}"
    central.put("bucket-a", full_key, data)

    result = store.repair(
        "e7",
        {
            "backend": "s3",
            "key": f"e7/{digest_hex}",
            "project": "A",
            "candidate": "c1",
        },
        timeout=2.0,
    )
    assert result.status == "verified"
    assert store.fetch("e7", "full", "recheck").data == data
    # 仅访问当前项目前缀下的指定对象
    s3_calls = central.call_log()
    assert all(call["key"].startswith("pfx/A/") for call in s3_calls)
    assert any(call["key"] == full_key for call in s3_calls)

    other = make_store(tmp_path / "pc2", s3=s3_cfg(), central=central)
    other.import_metadata(record)
    err = expect_error(
        ArtifactError,
        other.repair,
        "e7",
        {"backend": "s3", "key": f"e7/{'0' * 64}"},
    )
    assert err.code == MISSING and err.rule == "supplied_missing"

    err = expect_error(
        ArtifactError,
        other.repair,
        "e7",
        {"backend": "s3", "key": f"_staging/{'0' * 64}"},
    )
    assert err.code == INVALID_ARGUMENT


def test_repair_artifacts_dir_unwritable_only_blocks_install(tmp_path):
    if not hasattr(Path, "read_bytes"):
        pytest.skip("unexpected")
    store = make_store(tmp_path)
    data = b"readonly-dir"
    record = _pending_record(data)
    store.import_metadata(record)
    root = tmp_path / ".meta-flow"
    cfg = default_project_config(root, "A")
    store._backends["local"] = FailingPutLocal(cfg.artifacts_dir)

    result = store.repair("e7", data)
    assert result.status == "verified_not_installed"
    assert result.installed is False
    assert result.verified_at
    assert result.metadata == record
    state = store.evidence_state("e7")
    assert state["status"] == "pending"
    assert state["verified"] is False
    assert state["repairs"][-1]["result"] == "verified_not_installed"
    assert state["repairs"][-1]["installed"] is False
    err = expect_error(ArtifactError, store.fetch, "e7", "full", "recheck")
    assert err.code == MISSING

    # 恢复可写后重试 Repair → 落盘并转为 verified
    store._backends.pop("local")
    repaired = store.repair("e7", data)
    assert repaired.status == "verified"
    assert repaired.installed is True
    assert store.fetch("e7", "full", "recheck").data == data


# ---- 逻辑引用解析与缺件局部阻断 -------------------------------------------


def test_preflight_and_resolve_partial_blocking(tmp_path):
    store = make_store(tmp_path)
    stage_and_attach(store, b"usable-evidence", evidence_id="e1")
    pending_data = b"missing-evidence"
    store.import_metadata(_pending_record(pending_data, evidence_id="e7"))

    report = store.preflight(
        ["artifact://A/e1", "artifact://A/e7", "artifact://A/e99", "artifact://B/e7", "e1"],
        purpose="gate",
    )
    assert report.all_usable is False
    assert [item.ref for item in report.usable] == ["artifact://A/e1", "artifact://A/e1"]
    by_ref = {item.ref: item for item in report.refs}
    assert by_ref["artifact://A/e1"].usable is True
    assert by_ref["artifact://A/e1"].metadata["evidenceId"] == "e1"
    e7 = by_ref["artifact://A/e7"]
    assert e7.usable is False
    assert e7.reason == "original_unavailable"
    assert "原件不可用，未重新验证" in e7.message
    assert e7.metadata["digest"] == _pending_record(pending_data)["digest"]
    assert e7.alternative and "Repair" in e7.alternative
    e99 = by_ref["artifact://A/e99"]
    assert e99.reason == "missing_metadata" and e99.metadata is None
    cross = by_ref["artifact://B/e7"]
    assert cross.reason == "cross_project_rejected" and cross.metadata is None
    assert report.to_dict()["blocked"] == [
        "artifact://A/e7",
        "artifact://A/e99",
        "artifact://B/e7",
    ]
    # 相同引用出现两次按各自条目保留
    assert len(report.refs) == 5

    single = store.resolve("artifact://A/e7", purpose="gate")
    assert single.usable is False and single.evidence_id == "e7"

    err = expect_error(ArtifactError, store.preflight, ["e1"])
    assert err.code == DENIED and err.rule == "purpose_required"

    # 补件后重核：e7 可用，局部阻断解除
    store.repair("e7", pending_data)
    after = store.preflight(["artifact://A/e1", "artifact://A/e7"], purpose="gate")
    assert after.all_usable is True
    assert store.resolve("e7", purpose="gate").usable is True


def test_preflight_unknown_metadata_does_not_search_other_projects(tmp_path):
    store = make_store(tmp_path)
    report = store.preflight(["artifact://B/e7"], purpose="gate")
    assert len(report.refs) == 1
    assert report.refs[0].usable is False
    assert report.refs[0].reason == "cross_project_rejected"
    # 本地索引中没有发生任何跨项目读取或写入
    assert store.revision() == 0
    err = expect_error(ArtifactError, store.preflight, [123], purpose="gate")
    assert err.code == INVALID_ARGUMENT


def test_evidence_state_reports_pending_location_unverified(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    _, attached, digest = stage_and_attach(store, b"pending-switch", evidence_id="e1")
    digest_hex = digest.split(":", 1)[1]
    result = store.evidence_state("e1")
    assert result["status"] == "verified"
    assert result["primaryLocation"]["backend"] == "local"
    assert result["pendingLocation"] is None
    assert result["locations"][0]["key"] == f"e1/{digest_hex}"
