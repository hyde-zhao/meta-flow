"""SPEC-R5-BLOB 验收场景与 PLAN-R5-1.5.0 S05–S07、O / N1、R4 夹具。

这些测试使用隔离目录、内存 S3 替身与故障注入；真实 S3 与真实双机留作
获授权后的联合验证，不在本文件声称实测。
"""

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
    CROSS_PROJECT,
    DENIED,
    MISSING,
    ArtifactError,
    default_project_config,
    digest_of_bytes,
)

# ---- S05：PC2 零历史启动、有限重建与本次核验分开 ---------------------------


def test_s05_pc2_zero_history_startup_and_limited_recovery(tmp_path):
    # PC1 已验收成果 g0 的当前证据 e7（保留结论与逻辑引用）
    pc1 = tmp_path / "pc1"
    store1 = make_store(pc1, project="A")
    data = b"g0 accepted evidence payload"
    _, attached1, digest = stage_and_attach(store1, data, evidence_id="e7", summary="g0 验收证据")
    contract_record = store1.contract_metadata("artifact://A/e7")
    assert set(contract_record.keys()) == {
        "project",
        "evidenceId",
        "candidate",
        "summary",
        "digest",
        "size",
        "media",
    }

    # PC2：只有契约元数据与当前有效快照；无原数据库、历史过程目录、S3 或凭据
    pc2 = tmp_path / "pc2"
    credential_attempts: list[str] = []

    def no_credentials(ref: str):
        credential_attempts.append(ref)
        return None

    store2 = make_store(pc2, project="A", actor="worker", credential_resolver=no_credentials)
    pc2_root = pc2 / ".meta-flow"
    # 启动构造不探测远端、不创建历史库、不遍历历史
    assert not (pc2_root / "projects" / "A").exists()
    assert credential_attempts == []

    err = expect_error(ArtifactError, store2.fetch, "artifact://A/e7", purpose="history")
    assert err.code == MISSING and err.rule == "evidence_not_found"

    imported = store2.import_metadata(contract_record)
    assert imported.status == "pending" and imported.created is True
    meta = store2.fetch("artifact://A/e7", purpose="查看历史结论")
    assert meta.mode == "metadata"
    assert meta.verified is False
    assert meta.reason == "original_unavailable"
    assert "原件不可用，未重新验证" in meta.message
    assert meta.metadata == contract_record  # 历史结论保留且不变
    assert credential_attempts == []
    assert store2.evidence_state("e7")["repairs"] == []

    # 无关本地任务继续：不需要 e7 原件、不需要 S3、不需要历史过程库
    _, local_attach, _ = stage_and_attach(
        store2, b"pc2 local new work", evidence_id="e1", summary="PC2 本地新增"
    )
    assert local_attach.status == "verified"
    assert store2.fetch("e1", "full", "本地交付").data == b"pc2 local new work"
    report = store2.preflight(["artifact://A/e7", "artifact://A/e1"], purpose="gate")
    by_ref = {item.ref: item for item in report.refs}
    assert by_ref["artifact://A/e7"].usable is False
    assert by_ref["artifact://A/e1"].usable is True
    assert report.all_usable is False

    # 缺旧日志/截图等直接跳过：本地只存在当前引用 e7 与本次新增 e1
    index = json.loads((pc2_root / "projects" / "A" / "index.json").read_text(encoding="utf-8"))
    assert set(index["evidence"].keys()) == {"e7", "e1"}
    artifacts_dir = default_project_config(pc2_root, "A").artifacts_dir
    public_dirs = sorted(
        path.name for path in artifacts_dir.iterdir() if path.is_dir() and not path.name.startswith("_")
    )
    assert public_dirs == ["e1"]

    # 用户人工补给当前工作所需原件：按同一引用核项目/候选/长度/摘要后重核
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    supplied = incoming / "manual-e7.bin"
    supplied.write_bytes(data)
    repaired = store2.repair(
        "artifact://A/e7",
        {"path": supplied, "project": "A", "candidate": "c1"},
    )
    assert repaired.status == "verified" and repaired.installed is True
    assert repaired.metadata == contract_record  # 原结论保留
    state = store2.evidence_state("e7")
    assert state["verified"] is True
    assert state["repairs"][-1]["result"] == "verified"
    assert state["repairs"][-1]["at"] == repaired.verified_at  # 本次核验时间单独记录
    assert state["repairs"][-1]["digest"] == digest
    full = store2.fetch("artifact://A/e7", "full", "复核 g0")
    assert full.data == data and full.verified is True
    assert full.metadata == contract_record
    assert store2.preflight(["artifact://A/e7", "artifact://A/e1"], purpose="gate").all_usable is True


# ---- S06：用户指定对象、补件与局部阻断 -------------------------------------


def test_s06_manual_supply_and_localized_blocking(tmp_path):
    store = make_store(tmp_path, project="A", actor="worker")
    data = b"required e7 bytes"
    digest, _ = digest_pair(data)
    store.import_metadata(
        {
            "project": "A",
            "evidenceId": "e7",
            "candidate": "c1",
            "summary": "依赖 e7 的验证",
            "digest": digest,
            "size": len(data),
            "media": "text/plain",
        }
    )
    _, unattached_local, _ = stage_and_attach(
        store, b"unrelated local deliverable", evidence_id="e2", summary="无关本地任务"
    )
    assert unattached_local.status == "verified"

    # 完全未提供 e7：可启动、查结论、执行无关任务；只阻断依赖 e7 的步骤
    before = store.preflight(["artifact://A/e7", "artifact://A/e2"], purpose="gate")
    assert before.all_usable is False
    e7_before = before.refs[0]
    assert e7_before.usable is False
    assert e7_before.reason == "original_unavailable"
    assert "原件不可用，未重新验证" in e7_before.message
    assert e7_before.metadata["summary"] == "依赖 e7 的验证"  # 仍能查看原结论
    assert before.refs[1].usable is True
    err = expect_error(ArtifactError, store.fetch, "e7", "full", "依赖 e7")
    assert err.code == MISSING
    assert store.fetch("e2", "full", "无关任务").data == b"unrelated local deliverable"

    # 仅按文件名不能放行：同名错误内容被摘要拒绝，原结论不变
    equal_length_wrong = tmp_path / "e7.bin"
    equal_length_wrong.write_bytes(b"X" * len(data))
    err = expect_error(ArtifactError, store.repair, "e7", equal_length_wrong)
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    assert store.evidence_state("e7")["status"] == "pending"
    assert store.evidence_state("e7")["repairs"] == []
    assert store.preflight(["e7"], purpose="gate").refs[0].usable is False

    # 正确内容但声明错项目/候选：分别拒绝，不按路径或文件名采用
    correct = tmp_path / "arbitrary-name.bin"  # 名称与引用无关
    correct.write_bytes(data)
    err = expect_error(ArtifactError, store.repair, "e7", {"path": correct, "project": "B"})
    assert err.code == CROSS_PROJECT and err.rule == "supplied_project_mismatch"
    err = expect_error(ArtifactError, store.repair, "e7", {"path": correct, "candidate": "c9"})
    assert err.code == CONFLICT and err.rule == "candidate_mismatch"
    assert store.evidence_state("e7")["repairs"] == []

    # 提供匹配原件后重核：仅 e7 解除阻断，e2 不受影响
    repaired = store.repair(
        "e7", {"path": correct, "project": "A", "candidate": "c1", "size": len(data), "digest": digest}
    )
    assert repaired.status == "verified" and repaired.installed is True
    assert store.fetch("e7", "full", "依赖 e7").data == data
    assert store.fetch("e2", "full", "无关任务").data == b"unrelated local deliverable"
    after = store.preflight(["artifact://A/e7", "artifact://A/e2"], purpose="gate")
    assert after.all_usable is True


# ---- S06：换端不同地址/桶/前缀、按需核验、不自动复制 -----------------------


def test_s06_cross_end_addresses_switch_and_no_copy(tmp_path):
    central = FakeS3Central()
    pc_a = tmp_path / "pc-a"
    pc_b = tmp_path / "pc-b"
    credential_a: list[str] = []
    credential_b: list[str] = []

    def resolve_a(ref: str):
        credential_a.append(ref)
        return {"token": "secret-A"}

    def resolve_b(ref: str):
        credential_b.append(ref)
        return {"token": "secret-B"}
    store_a = make_store(
        pc_a,
        project="A",
        s3=s3_cfg(
            endpoint="https://s3-east.example",
            bucket="shared-bucket",
            prefix="shared",
            credential_ref="cred:fake",
        ),
        central=central,
        credential_resolver=resolve_a,
    )
    data = b"cross-end shared evidence"
    _, _, digest = stage_and_attach(store_a, data, evidence_id="e7", summary="换端证据")
    digest_hex = digest.split(":", 1)[1]
    rel_key = f"e7/{digest_hex}"
    full_key = f"shared/A/{rel_key}"

    # 用户负责把原件同步到共享存储；工具不自动上传
    central.put("shared-bucket", full_key, data)
    assert central.call_log("put") == []
    switched_a = store_a.relocate("e7", 1, {"backend": "s3", "mode": "switch"}, "op-a-switch")
    assert switched_a.status == "switched"
    assert central.call_log("put") == []  # 切换已有后端只核目标，不搬数据
    full_a = store_a.fetch("e7", "full", "pc-a 使用")
    assert full_a.data == data
    assert full_a.location == {"backend": "s3", "key": rel_key}
    last_a = central.calls[-1]
    assert last_a["endpoint"] == "https://s3-east.example"
    assert last_a["bucket"] == "shared-bucket"
    assert last_a["key"] == full_key
    contract_record = store_a.contract_metadata("e7")

    # 乙：不同地址、同一桶/前缀；仅有契约元数据与本机映射
    store_b = make_store(
        pc_b,
        project="A",
        s3=s3_cfg(
            endpoint="https://s3-west.example",
            bucket="shared-bucket",
            prefix="shared",
            credential_ref="cred:other",
        ),
        central=central,
        credential_resolver=resolve_b,
    )
    store_b.import_metadata(contract_record)
    state_b0 = store_b.evidence_state("e7")
    assert state_b0["status"] == "pending" and state_b0["primaryLocation"]["backend"] == "local"

    puts_before = len(central.call_log("put"))
    switched_b = store_b.relocate("e7", 0, {"backend": "s3", "mode": "switch"}, "op-b-switch")
    assert switched_b.status == "switched"
    assert len(central.call_log("put")) == puts_before
    assert central.calls[-1]["endpoint"] == "https://s3-west.example"
    assert central.calls[-1]["bucket"] == "shared-bucket"
    assert central.calls[-1]["key"] == full_key
    full_b = store_b.fetch("e7", "full", "pc-b 按需核验")
    assert full_b.data == data
    assert full_b.location == {"backend": "s3", "key": rel_key}
    assert store_b.contract_metadata("e7") == contract_record  # 逻辑索引不变
    # 没有把原件静默复制到乙的本地 artifacts
    pc_b_root = pc_b / ".meta-flow"
    artifacts_b = default_project_config(pc_b_root, "A").artifacts_dir
    assert not (artifacts_b / "e7").exists()
    # 检查没有自动遍历/跨项目探测：全部调用都在当前项目前缀的指定对象上
    for call in central.call_log():
        assert call["key"].startswith("shared/A/")
        assert "B/" not in call["key"]
    assert credential_a and credential_b and credential_a != credential_b
    for payload in (switched_b.to_dict(), full_b.to_dict(), store_b.evidence_state("e7")):
        rendered = json.dumps(payload, ensure_ascii=False)
        for secret in (
            "s3-east.example",
            "s3-west.example",
            "shared-bucket",
            "shared/",
            "secret-A",
            "secret-B",
            "cred:fake",
        ):
            assert secret not in rendered

    # 切到用户已同步的另一桶和前缀：同一逻辑引用按本机新映射核验，不搬全库
    configure_project(
        pc_b,
        "A",
        s3=s3_cfg(
            endpoint="https://s3-west.example",
            bucket="bucket-other",
            prefix="other",
            credential_ref="cred:other",
        ),
    )
    other_full = f"other/A/{rel_key}"
    central.put("bucket-other", other_full, data)
    current_rev = store_b.evidence_state("e7")["locationRev"]
    switched_b2 = store_b.relocate(
        "e7", current_rev, {"backend": "s3", "mode": "switch"}, "op-b-switch-other"
    )
    assert switched_b2.status == "switched"
    assert len(central.call_log("put")) == puts_before
    assert central.calls[-1]["bucket"] == "bucket-other"
    assert central.calls[-1]["key"] == other_full
    full_b2 = store_b.fetch("e7", "full", "pc-b 新桶")
    assert full_b2.data == data
    assert full_b2.location == {"backend": "s3", "key": rel_key}

    # 同名同键但内容不同（空桶/未同步）：目标缺失保持未核，旧配置成功记录不套用
    configure_project(
        pc_b,
        "A",
        s3=s3_cfg(
            endpoint="https://s3-west.example",
            bucket="empty-bucket",
            prefix="other",
            credential_ref="cred:other",
        ),
    )
    rev_before_empty = store_b.evidence_state("e7")["locationRev"]
    err = expect_error(
        ArtifactError,
        store_b.relocate,
        "e7",
        rev_before_empty,
        {"backend": "s3", "mode": "switch"},
        "op-b-switch-empty",
    )
    assert err.code == MISSING and err.rule == "switch_target_missing"
    state_empty = store_b.evidence_state("e7")
    assert state_empty["pendingLocation"]["backend"] == "s3"
    assert state_empty["verified"] is False
    assert state_empty["verificationReason"] == "verification_stale"
    assert store_b.preflight(["e7"], purpose="gate").refs[0].usable is False
    assert central.call_log("put") == []  # 不要求搬迁全库，也不自动复制

    # 恢复正确映射后可重新核验使用
    configure_project(
        pc_b,
        "A",
        s3=s3_cfg(
            endpoint="https://s3-west.example",
            bucket="bucket-other",
            prefix="other",
            credential_ref="cred:other",
        ),
    )
    assert store_b.preflight(["e7"], purpose="gate").all_usable is True


# ---- S07：两类项目 × 本地/归档两种配置的同一存储规则 -----------------------


def test_s07_two_project_types_and_storage_settings(tmp_path):
    results: dict[tuple[str, str], dict] = {}
    for project in ("meta-flow", "prod-1"):
        for mode in ("local", "archive"):
            base = tmp_path / f"{project}-{mode}"
            central = FakeS3Central()
            store = (
                make_store(base, project=project, s3=s3_cfg(prefix="pfx"), central=central)
                if mode == "archive"
                else make_store(base, project=project)
            )
            data = f"evidence for {project} {mode}".encode()
            _, attached, _ = stage_and_attach(store, data, evidence_id="e7", summary="关键证据摘要")
            metadata = store.contract_metadata("e7")
            assert list(metadata.keys()) == [
                "project",
                "evidenceId",
                "candidate",
                "summary",
                "digest",
                "size",
                "media",
            ]
            assert metadata["project"] == project
            rendered_meta = json.dumps(metadata, ensure_ascii=False)
            for forbidden in (str(base), ".meta-flow", "s3-a.example.test", "bucket-a", "pfx", "cred:fake"):
                assert forbidden not in rendered_meta
            if mode == "archive":
                done = store.relocate("e7", 1, {"backend": "s3"}, "op-s07")
                assert done.status == "archived"
                assert all(call["key"].startswith(f"pfx/{project}/e7/") for call in central.call_log())
                assert len(central.call_log("put")) == 1
            else:
                assert central.calls == []
            assert store.fetch("e7", "full", "verify").data == data
            state = store.evidence_state("e7")
            rendered_state = json.dumps(state, ensure_ascii=False)
            assert str(base) not in rendered_state
            results[(project, mode)] = {"metadata": metadata, "attached": attached.to_dict()}

    # 两类项目与两种配置使用同一 7 字段元数据契约与核验规则
    for payload in results.values():
        assert set(payload["metadata"]) == {
            "project",
            "evidenceId",
            "candidate",
            "summary",
            "digest",
            "size",
            "media",
        }
        assert payload["attached"]["status"] == "verified"


# ---- O 矩阵：待证/缺失/冲突/不可访问分别区分，摘要不符禁过门 ----------------


def test_o_matrix_pending_missing_conflict_inaccessible_and_gate_block(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, project="A", s3=s3_cfg(), central=central)

    # 待证：契约元数据存在但无字节
    pending_data = b"o-pending"
    store.import_metadata(
        {
            "project": "A",
            "evidenceId": "e7",
            "candidate": "c1",
            "summary": "待证",
            "digest": digest_pair(pending_data)[0],
            "size": len(pending_data),
            "media": "text/plain",
        }
    )
    # 本地已验证但文件损坏（同长度）
    _, _, digest_e2 = stage_and_attach(store, b"good-e2-data", evidence_id="e2")
    root = tmp_path / ".meta-flow"
    artifacts = default_project_config(root, "A").artifacts_dir
    e2_path = artifacts / "e2" / digest_e2.split(":", 1)[1]
    e2_path.write_bytes(b"X" * len(b"good-e2-data"))
    # 本地已验证但文件缺失
    _, _, digest_e3 = stage_and_attach(store, b"good-e3-data", evidence_id="e3")
    e3_path = artifacts / "e3" / digest_e3.split(":", 1)[1]
    e3_path.unlink()
    # 本地正常
    _, _, _ = stage_and_attach(store, b"good-e1-data", evidence_id="e1")

    report = store.preflight(["e7", "e1", "e2", "e3"], purpose="gate")
    by_id = {item.evidence_id: item for item in report.refs}
    assert by_id["e7"].usable is False
    assert by_id["e7"].reason == "original_unavailable"  # 待证
    assert by_id["e1"].usable is True
    assert by_id["e2"].usable is False
    assert by_id["e2"].reason == "content_conflict"  # 摘要不符禁过门
    assert by_id["e3"].usable is False
    assert by_id["e3"].reason == "original_missing"  # 缺失
    assert report.all_usable is False

    # 完整读取分别给出不同错误码，缺证不判通过
    err = expect_error(ArtifactError, store.fetch, "e7", "full", "gate")
    assert err.code == MISSING
    err = expect_error(ArtifactError, store.fetch, "e2", "full", "gate")
    assert err.code == CONFLICT
    err = expect_error(ArtifactError, store.fetch, "e3", "full", "gate")
    assert err.code == MISSING
    assert store.fetch("e1", "full", "gate").data == b"good-e1-data"

    # 远端主位置：超时/不可达/无权/缺失/冲突分别区分
    data4 = b"good-e4-data"
    _, _, digest_e4 = stage_and_attach(store, data4, evidence_id="e4")
    digest_hex4 = digest_e4.split(":", 1)[1]
    full_key4 = f"pfx/A/e4/{digest_hex4}"
    central.put("bucket-a", full_key4, data4)
    store.relocate("e4", 1, {"backend": "s3", "mode": "switch"}, "op-e4-switch")

    central.timeout = True
    entry = store.preflight(["e4"], purpose="gate").refs[0]
    assert entry.usable is False and entry.reason == "original_timeout"
    central.timeout = False

    central.offline = True
    entry = store.preflight(["e4"], purpose="gate").refs[0]
    assert entry.usable is False and entry.reason == "original_inaccessible"
    central.offline = False

    central.denied_buckets.add("bucket-a")
    entry = store.preflight(["e4"], purpose="gate").refs[0]
    assert entry.usable is False and entry.reason == "denied"
    central.denied_buckets.clear()

    central.delete("bucket-a", full_key4)
    entry = store.preflight(["e4"], purpose="gate").refs[0]
    assert entry.usable is False and entry.reason == "original_missing"

    central.put("bucket-a", full_key4, b"Y" * len(data4))
    entry = store.preflight(["e4"], purpose="gate").refs[0]
    assert entry.usable is False and entry.reason == "content_conflict"
    assert store.preflight(["e1"], purpose="gate").all_usable is True

    # 历史结论始终可查
    assert store.fetch("e2", purpose="history").metadata["summary"] == "证据摘要"
    assert store.fetch("e4", purpose="history").metadata["digest"] == digest_e4


# ---- N1 / R4：中断重试、关联对象丢失、补给重核与字节核对 --------------------


def test_r4_interrupted_attach_and_stage_retry_and_repair_after_loss(tmp_path):
    store = make_store(tmp_path, project="A", actor="worker")
    data = b"e2 evidence bytes"
    digest, digest_hex = digest_pair(data)

    staged = store.stage(
        "A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "e2 证据", "evidence_id": "e2"},
        data=data,
        request_id="req-e2",
    )
    # 本地写 e2 后断状态提交（读回前/登记前中断）
    store._fault_injector = FaultOnce("attach_before_record")
    with pytest.raises(RuntimeError):
        store.attach(staged.upload_id, "v1", staged.index_rev)
    assert store.revision() == 0
    err = expect_error(ArtifactError, store.fetch, "e2", "full", "gate")
    assert err.code == MISSING  # 待证不推进

    # 按原参数重试：只登记一次，不重复提交
    attached = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert attached.evidence_id == "e2"
    assert attached.status == "verified"
    assert store.revision() == 1
    replay = store.attach(staged.upload_id, "v1", staged.index_rev)
    assert replay.to_dict() == attached.to_dict()
    assert store.revision() == 1
    assert store.fetch("e2", "full", "gate").data == data

    # 中断文件写：重试同一请求号后继续；对象之间互不影响
    data3 = b"e3 write interrupted"
    digest3, digest_hex3 = digest_pair(data3)
    store._fault_injector = FaultOnce("stage_after_write")
    with pytest.raises(RuntimeError):
        store.stage(
            "A",
            "c1",
            digest3,
            len(data3),
            "text/plain",
            {"summary": "e3 证据", "evidence_id": "e3"},
            data=data3,
            request_id="req-e3",
        )
    staged3 = store.stage(
        "A",
        "c1",
        digest3,
        len(data3),
        "text/plain",
        {"summary": "e3 证据", "evidence_id": "e3"},
        data=data3,
        request_id="req-e3",
    )
    store._fault_injector = None
    attached3 = store.attach(staged3.upload_id, "v1", staged3.index_rev)
    assert attached3.evidence_id == "e3"
    assert store.fetch("e3", "full", "gate").data == data3

    # 模拟关联对象丢失：本地 e2 文件消失，读取报缺失，预检局部阻断
    root = tmp_path / ".meta-flow"
    artifacts = default_project_config(root, "A").artifacts_dir
    e2_path = artifacts / "e2" / digest_hex
    e2_path.unlink()
    err = expect_error(ArtifactError, store.fetch, "e2", "full", "gate")
    assert err.code == MISSING
    blocked = store.preflight(["e2", "e3"], purpose="gate")
    by_id = {item.evidence_id: item for item in blocked.refs}
    assert by_id["e2"].usable is False
    assert by_id["e2"].reason == "original_missing"
    assert by_id["e3"].usable is True  # 无关对象继续

    # 无权读取：拒绝（即使原件缺失也不得绕过权限）
    store._authorizer = lambda req: False if req.action == "fetch" else True
    err = expect_error(ArtifactError, store.fetch, "e2", "full", "gate")
    assert err.code == DENIED
    store._authorizer = None

    # 错摘要补给不得放行，历史结论与修复记录不变
    wrong = b"e2 evidence byteZ"  # 等长错摘要
    err = expect_error(ArtifactError, store.repair, "e2", wrong)
    assert err.code == CONFLICT and err.rule == "digest_mismatch"
    state = store.evidence_state("e2")
    assert state["metadata"]["digest"] == digest
    assert state["repairs"] == []
    assert state["verified"] is False

    # 用户补给 e2 后重核：逐字节核对一致，恢复可读并记录本次结果
    supplied = tmp_path / "supplied-e2.bin"
    supplied.write_bytes(data)
    repaired = store.repair("e2", {"path": supplied, "project": "A", "candidate": "c1"})
    assert repaired.status == "verified" and repaired.installed is True
    restored = store.fetch("e2", "full", "重核")
    assert restored.data == data
    assert restored.data == supplied.read_bytes()
    assert digest_of_bytes(restored.data)[0] == digest
    assert e2_path.read_bytes() == data
    state_after = store.evidence_state("e2")
    assert state_after["verified"] is True
    assert state_after["repairs"][-1]["result"] == "verified"
    assert state_after["metadata"]["digest"] == digest
    assert store.preflight(["e2", "e3"], purpose="gate").all_usable is True
    assert store.fetch("e3", "full", "无关").data == data3
