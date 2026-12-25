from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import yaml
from test_artifact_store_support import (
    FakeS3Central,
    digest_pair,
    expect_error,
    make_store,
    s3_cfg,
    stage_and_attach,
)

from meta_flow.artifact_store import (
    CONFIG_INVALID,
    CONFLICT,
    INVALID_ARGUMENT,
    INVALID_REF,
    STATE_INVALID,
    ArtifactError,
    LocalBackend,
    ProjectConfig,
    S3Settings,
    backend_fingerprint,
    default_credential_resolver,
    default_project_config,
    format_ref,
    load_project_config,
    normalize_digest,
    parse_ref,
    project_home,
    save_project_config,
    validate_relative_key,
    validate_s3_settings,
)
from meta_flow.artifact_store.errors import BackendFailure
from meta_flow.artifact_store.refs import canonical_object_key


def test_default_config_and_missing_config_local_startup(tmp_path):
    root = tmp_path / ".meta-flow"
    cfg = default_project_config(root, "A")
    assert cfg.project == "A"
    assert cfg.artifacts_dir == (root / "projects" / "A" / "artifacts").resolve()
    assert cfg.s3 is None

    # 配置缺失也不影响本地启动与写入
    store = make_store(tmp_path)
    assert not (root / "projects" / "A" / "config.yaml").exists()
    _, attached, _ = stage_and_attach(store, b"no-config")
    assert attached.status == "verified"
    loaded = load_project_config(root, "A")
    assert loaded == cfg


def test_config_save_load_roundtrip_and_fingerprint(tmp_path):
    root = tmp_path / ".meta-flow"
    artifacts = tmp_path / "data" / "artifacts-a"
    cfg = ProjectConfig(project="A", artifacts_dir=artifacts, s3=s3_cfg())
    save_project_config(root, cfg)
    loaded = load_project_config(root, "A")
    assert loaded.project == "A"
    assert loaded.artifacts_dir == artifacts.resolve()
    assert loaded.s3 == S3Settings(
        endpoint="https://s3-a.example.test",
        bucket="bucket-a",
        prefix="pfx",
        credential_ref="cred:fake",
    )
    config_file = project_home(root, "A") / "config.yaml"
    assert config_file.exists()
    assert (config_file.stat().st_mode & 0o777) == 0o600
    data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert data["schema"] == 1
    assert data["project"] == "A"
    assert data["s3"]["bucket"] == "bucket-a"

    fp_local = backend_fingerprint(loaded, "local")
    fp_s3 = backend_fingerprint(loaded, "s3")
    assert fp_local and fp_local.startswith("sha256:")
    assert fp_s3 and fp_s3.startswith("sha256:")
    assert "data" not in fp_local and "bucket-a" not in fp_s3

    other = ProjectConfig(
        project="A",
        artifacts_dir=tmp_path / "data" / "artifacts-b",
        s3=s3_cfg(bucket="bucket-b"),
    )
    assert backend_fingerprint(other, "local") != fp_local
    assert backend_fingerprint(other, "s3") != fp_s3
    no_s3 = ProjectConfig(project="A", artifacts_dir=artifacts, s3=None)
    assert backend_fingerprint(no_s3, "s3") is None
    assert backend_fingerprint(other, "unknown") is None

    # 修改凭据引用也改变指纹（旧核验不套用到新映射）
    cred_changed = ProjectConfig(
        project="A",
        artifacts_dir=artifacts,
        s3=s3_cfg(credential_ref="cred:other"),
    )
    assert backend_fingerprint(cred_changed, "s3") != fp_s3


def test_config_artifacts_dir_must_be_outside_git_worktree(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    root = repo / ".meta-flow"
    cfg = ProjectConfig(project="A", artifacts_dir=repo / "artifacts", s3=None)
    err = expect_error(ArtifactError, save_project_config, root, cfg)
    assert err.code == CONFIG_INVALID and err.rule == "artifacts_dir_inside_git"
    assert not (repo / "artifacts").exists()

    # 默认 artifacts 在 Git 工作树内：写入操作拒绝，不退回契约库
    store = make_store(repo)
    data = b"inside-git"
    digest, _ = digest_pair(data)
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
    )
    assert err.code == CONFIG_INVALID and err.rule == "artifacts_dir_inside_git"

    # 配置本身也不得落在 Git 工作树内
    outside = tmp_path / "outside-data"
    cfg_outside = ProjectConfig(project="A", artifacts_dir=outside, s3=None)
    err = expect_error(ArtifactError, save_project_config, root, cfg_outside)
    assert err.code == CONFIG_INVALID and err.rule == "config_inside_git"


def test_config_validation_errors(tmp_path):
    root = tmp_path / ".meta-flow"

    err = expect_error(
        ArtifactError,
        save_project_config,
        root,
        ProjectConfig(project="A", artifacts_dir=Path("relative/dir"), s3=None),
    )
    assert err.code == CONFIG_INVALID and err.rule == "artifacts_dir_not_absolute"

    file_path = tmp_path / "occupy"
    file_path.write_bytes(b"x")
    err = expect_error(
        ArtifactError,
        save_project_config,
        root,
        ProjectConfig(project="A", artifacts_dir=file_path, s3=None),
    )
    assert err.code == CONFIG_INVALID and err.rule == "artifacts_dir_not_directory"

    for bad_endpoint in ["", "ftp://x", "https://", "https://x y", 123]:
        err = expect_error(
            ArtifactError,
            validate_s3_settings,
            S3Settings(endpoint=bad_endpoint, bucket="bucket-a", prefix="p", credential_ref="cred:x"),
        )
        assert err.code == CONFIG_INVALID
    for bad_bucket in ["", "../bucket", "a/b", "bad bucket", None]:
        err = expect_error(
            ArtifactError,
            validate_s3_settings,
            S3Settings(endpoint="https://s3.example", bucket=bad_bucket, prefix="p", credential_ref="cred:x"),
        )
        assert err.code == CONFIG_INVALID
    for bad_prefix in ["../x", "a//b", "a/../b", "bad prefix"]:
        err = expect_error(
            ArtifactError,
            validate_s3_settings,
            S3Settings(endpoint="https://s3.example", bucket="bucket", prefix=bad_prefix, credential_ref="cred:x"),
        )
        assert err.code == CONFIG_INVALID
    err = expect_error(
        ArtifactError,
        validate_s3_settings,
        S3Settings(endpoint="https://s3.example", bucket="bucket", prefix="p", credential_ref=""),
    )
    assert err.code == CONFIG_INVALID

    # 非法 YAML/字段/项目错绑 fail-closed
    config_file = project_home(root, "A") / "config.yaml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("not: [valid", encoding="utf-8")
    err = expect_error(ArtifactError, load_project_config, root, "A")
    assert err.code == CONFIG_INVALID

    config_file.write_text(
        yaml.safe_dump({"schema": 1, "project": "A", "artifacts_dir": str(tmp_path / "d"), "extra": 1}),
        encoding="utf-8",
    )
    err = expect_error(ArtifactError, load_project_config, root, "A")
    assert err.code == CONFIG_INVALID and err.rule == "config_unknown_fields"

    config_file.write_text(
        yaml.safe_dump({"schema": 2, "project": "A"}),
        encoding="utf-8",
    )
    err = expect_error(ArtifactError, load_project_config, root, "A")
    assert err.code == CONFIG_INVALID and err.rule == "config_schema"

    config_file.write_text(
        yaml.safe_dump({"schema": 1, "project": "B", "artifacts_dir": str(tmp_path / "d")}),
        encoding="utf-8",
    )
    err = expect_error(ArtifactError, load_project_config, root, "A")
    assert err.code == CONFIG_INVALID and err.rule == "config_project_mismatch"

    config_file.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "project": "A",
                "artifacts_dir": str(tmp_path / "d"),
                "s3": {"endpoint": "https://s3.example", "bucket": "bucket", "extra": True},
            }
        ),
        encoding="utf-8",
    )
    err = expect_error(ArtifactError, load_project_config, root, "A")
    assert err.code == CONFIG_INVALID and err.rule == "s3_config_unknown_fields"


def test_default_credential_resolver_uses_env_ref_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MF_TEST_CRED", "secret-value")
    assert default_credential_resolver("env:MF_TEST_CRED") == "secret-value"
    assert default_credential_resolver("env:MF_MISSING_CRED") is None
    assert default_credential_resolver("cred:fake") is None
    assert default_credential_resolver("env:BAD NAME") is None


def test_two_project_bindings_and_two_storage_modes(tmp_path):
    central_a = FakeS3Central()
    central_b = FakeS3Central()
    store_meta_local = make_store(tmp_path / "meta-local", project="meta-flow")
    store_meta_archive = make_store(
        tmp_path / "meta-archive", project="meta-flow", s3=s3_cfg(prefix="meta"), central=central_a
    )
    store_prod_local = make_store(tmp_path / "prod-local", project="prod-a")
    store_prod_archive = make_store(
        tmp_path / "prod-archive",
        project="prod-a",
        s3=s3_cfg(prefix="prod"),
        central=central_b,
    )
    for store, prefix in [
        (store_meta_local, None),
        (store_meta_archive, "meta"),
        (store_prod_local, None),
        (store_prod_archive, "prod"),
    ]:
        data = f"data-{store.project}".encode()
        digest, _ = digest_pair(data)
        staged, attached, _ = stage_and_attach(store, data, candidate="c1", summary="证据")
        meta = store.contract_metadata("e1")
        assert set(meta.keys()) == {"project", "evidenceId", "candidate", "summary", "digest", "size", "media"}
        assert meta["project"] == store.project
        if prefix is not None:
            done = store.relocate("e1", 1, {"backend": "s3"}, "op-arch")
            assert done.status == "archived"
            central = central_a if store.project == "meta-flow" else central_b
            assert all(call["key"].startswith(f"{prefix}/{store.project}/") for call in central.call_log())
        full = store.fetch("e1", "full", "check")
        assert full.data == data
        rendered = json.dumps(attached.to_dict(), ensure_ascii=False)
        assert str(tmp_path) not in rendered
        assert ".meta-flow" not in rendered
        assert "s3-a.example.test" not in rendered

    # 项目配置互不串用
    assert load_project_config(tmp_path / "meta-local" / ".meta-flow", "meta-flow").s3 is None
    assert load_project_config(tmp_path / "prod-archive" / ".meta-flow", "prod-a").s3.prefix == "prod"
    assert not (tmp_path / "meta-local" / ".meta-flow" / "projects" / "prod-a").exists()


def test_logical_refs_digest_keys_and_path_validation():
    assert parse_ref("artifact://A/e7") == ("A", "e7")
    assert format_ref("A", "e7") == "artifact://A/e7"
    assert format_ref("meta-flow", "e-1") == "artifact://meta-flow/e-1"
    for bad in ["", "e7", "artifact://A", "artifact://A/e7/x", "artifact://A/../e7", "artifact://A/e7?x=1", "artifact://B/"]:
        err = expect_error(ArtifactError, parse_ref, bad)
        assert err.code in (INVALID_REF, INVALID_ARGUMENT)

    assert normalize_digest("A" * 64) == ("sha256:" + "a" * 64, "a" * 64)
    assert normalize_digest("sha256:" + "b" * 64) == ("sha256:" + "b" * 64, "b" * 64)
    for bad in ["", "abc", "sha256:xyz", "sha256:" + "g" * 64, 123, None]:
        err = expect_error(ArtifactError, normalize_digest, bad)
        assert err.code == INVALID_ARGUMENT
    assert canonical_object_key("e7", "c" * 64) == f"e7/{'c' * 64}"
    err = expect_error(ArtifactError, canonical_object_key, "../e7", "c" * 64)
    assert err.code == INVALID_ARGUMENT

    for good in ["e7/abc", "_staging/up-1.obj"]:
        assert validate_relative_key(good, allow_staging=True) == good
    for bad in ["", "/abs", "../x", "a/../b", "a//b", "a/./b", "a\\b", "a\x00b", "_staging/x"]:
        err = expect_error(ArtifactError, validate_relative_key, bad)
        assert err.code == INVALID_ARGUMENT


def test_stage_rejects_traversal_ids(tmp_path):
    store = make_store(tmp_path)
    data = b"ids"
    digest, _ = digest_pair(data)
    for ev_id in ["../evil", "e7/../x", "e7/x", ".", "", "a" * 80]:
        err = expect_error(
            ArtifactError,
            store.stage,
            "A",
            "c1",
            digest,
            len(data),
            "text/plain",
            {"summary": "x", "evidence_id": ev_id},
            data=data,
        )
        assert err.code == INVALID_ARGUMENT
    err = expect_error(
        ArtifactError,
        store.stage,
        "../A",
        "c1",
        digest,
        len(data),
        "text/plain",
        {"summary": "x"},
        data=data,
    )
    assert err.code == INVALID_ARGUMENT


def test_local_backend_rejects_symlink_escape(tmp_path):
    store = make_store(tmp_path)
    data = b"symlink-guard"
    _, _, digest = stage_and_attach(store, data, evidence_id="e1")
    digest_hex = digest.split(":", 1)[1]
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    evidence_dir = artifacts_dir / "e1"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / digest_hex).write_bytes(data)
    shutil.rmtree(evidence_dir)
    os.symlink(outside, evidence_dir)

    err = expect_error(ArtifactError, store.fetch, "e1", "full", "review")
    assert err.code == CONFLICT and err.rule in ("symlink_not_allowed", "path_escape")

    backend = LocalBackend(artifacts_dir)
    failure = expect_error(BackendFailure, backend.get, f"e1/{digest_hex}")
    assert failure.kind == "conflict"


def test_corrupt_or_mismatched_index_fails_closed(tmp_path):
    store = make_store(tmp_path)
    root = tmp_path / ".meta-flow"
    index_path = project_home(root, "A") / "index.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text("{not-json", encoding="utf-8")
    err = expect_error(ArtifactError, store.revision)
    assert err.code == STATE_INVALID and err.rule == "index_corrupt"
    err = expect_error(ArtifactError, store.fetch, "e1", purpose="review")
    assert err.code == STATE_INVALID

    index_path.write_text(json.dumps({"schema": 99, "project": "A"}), encoding="utf-8")
    err = expect_error(ArtifactError, store.revision)
    assert err.code == STATE_INVALID and err.rule == "index_schema"

    index_path.write_text(json.dumps({"schema": 1, "project": "B"}), encoding="utf-8")
    err = expect_error(ArtifactError, store.revision)
    assert err.code == STATE_INVALID and err.rule == "index_project_mismatch"

    index_path.write_text(json.dumps({"schema": 1, "project": "A", "evidence": []}), encoding="utf-8")
    err = expect_error(ArtifactError, store.revision)
    assert err.code == STATE_INVALID and err.rule == "index_structure"


def test_no_contract_writes_no_auto_sync_and_no_delete(tmp_path):
    contract_dir = tmp_path / "contract"
    contract_dir.mkdir()
    (contract_dir / "REQ.md").write_text("# 契约内容\n", encoding="utf-8")
    before = {
        path.relative_to(contract_dir): path.read_bytes()
        for path in contract_dir.rglob("*")
        if path.is_file()
    }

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
    data = b"local-only"
    staged, attached, digest = stage_and_attach(store, data, evidence_id="e1")
    # 本地新增/读取不触发远端请求与凭据解析
    store.fetch("e1", "full", "local")
    store.repair("e1", data)
    assert central.calls == []
    assert credential_calls == []
    assert store.contract_metadata("e1")["project"] == "A"

    # 明确归档仅写指定目标，不删除本地原件，也不改动契约
    store.relocate("e1", 1, {"backend": "s3"}, "op-explicit")
    root = tmp_path / ".meta-flow"
    artifacts_dir = default_project_config(root, "A").artifacts_dir
    local_path = artifacts_dir / "e1" / digest.split(":", 1)[1]
    assert local_path.read_bytes() == data
    assert central.calls and all(call["op"] in ("get", "put", "head", "get_range") for call in central.calls)

    after = {
        path.relative_to(contract_dir): path.read_bytes()
        for path in contract_dir.rglob("*")
        if path.is_file()
    }
    assert after == before
    # 本地存储不包含指向契约的登记；后端不提供列举/删除接口
    from meta_flow.artifact_store import S3Backend

    assert not hasattr(S3Backend, "delete")
    assert not hasattr(S3Backend, "list")
    assert not hasattr(central, "list")


def test_pending_preflight_and_repair_do_not_leak_config_values(tmp_path):
    central = FakeS3Central()
    store = make_store(tmp_path, s3=s3_cfg(), central=central)
    data = b"leak-check"
    store.import_metadata(
        {
            "project": "A",
            "evidenceId": "e7",
            "candidate": "c1",
            "summary": "s",
            "digest": digest_pair(data)[0],
            "size": len(data),
            "media": "text/plain",
        }
    )
    report = store.preflight(["e7"], purpose="gate")
    rendered = json.dumps(report.to_dict(), ensure_ascii=False)
    for secret in ("s3-a.example.test", "bucket-a", "pfx", "cred:fake", str(tmp_path), ".meta-flow"):
        assert secret not in rendered
    repaired = store.repair("e7", data)
    rendered = json.dumps(repaired.to_dict(), ensure_ascii=False)
    for secret in ("s3-a.example.test", "bucket-a", "pfx", "cred:fake", str(tmp_path), "top-secret-token"):
        assert secret not in rendered
