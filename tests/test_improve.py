"""MFP 改进包测试：生命周期、导入冲突、消费去重、移动登记与清理（R3-P4-T073）。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow.global_store import bootstrap
from meta_flow.improve import (
    MFP_GRANULARITY_RULES,
    ImproveError,
    archive_improvement,
    archive_index,
    cleanup_improvements,
    dedup_check,
    find_improvement,
    import_improvement,
    namespace_kind,
    new_improvement,
    project_identity,
    reconcile_source,
    source_import,
    source_update,
    submit_improvement,
    validate_improvement,
)
from meta_flow.install import install_root, install_worker
from meta_flow.workspace import (
    resolve_contract,
    workspace_add_project,
    workspace_init,
)


def _init_project(tmp_path, monkeypatch, *, name="Demo", kind="production", project_id=None):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, name)
    # production 命名空间以“已注册子项目的工作区”为界；standalone install 保持 legacy。
    sub = root / "frontend"
    install_worker(sub, "frontend", workspace_root=root)
    workspace_add_project(root, "frontend", str(sub))
    workspace = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    data["project_kind"] = kind
    if project_id:
        data["project_id"] = project_id
    workspace.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return {
        "root": root,
        "contract": resolve_contract(root),
        "home": home,
        "tmp": tmp_path,
        "project_id": str(data.get("project_id") or project_id or "demo"),
        "kind": kind,
    }


@pytest.fixture()
def mfp_env(tmp_path, monkeypatch):
    return _init_project(tmp_path, monkeypatch)


@pytest.fixture()
def meta_env(tmp_path, monkeypatch):
    return _init_project(tmp_path, monkeypatch, kind="meta-flow")


def _fill(path, **overrides):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.update(
        {
            "problem": "CLI 缺少 X 命令，阻塞任务推进",
            "context": {
                "scenario": "worker 需要 X",
                "reproduction": ["运行 mf X", "得到 invalid choice"],
                "expected": "mf X 正常执行",
                "actual": "invalid choice",
                "evidence": [{"path": "logs/mf-X.log", "note": "命令输出"}],
                "affected": ["cli"],
            },
            "acceptance": [
                {
                    "id": "A1",
                    "method": "automated",
                    "command": "mf X --help",
                    "expect": "exit_code=0",
                }
            ],
            "testing_plan": "uv run pytest tests/test_cli.py",
            "privacy": {"sanitized": True, "removed": []},
        }
    )
    data.update(overrides)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return data


def _write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _package(root):
    return _fill(new_improvement(root, "测试改进包"))


def _source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname='meta-flow'\n", encoding="utf-8")
    return source


def _write_inbox(home, data, *, name="MFP-0001", project="demo"):
    inbox = home / "improvements" / "inbox" / project
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{name}.yaml"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _ledger(contract):
    path = contract / "state" / "ledger.ndjson"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _moves(contract, action=None):
    events = [item for item in _ledger(contract) if item.get("event") == "mfp.moved"]
    if action is None:
        return events
    return [item for item in events if item.get("action") == action]


# ---------------------------------------------------------------- A1 生产/元项目 ID 与路径


def test_production_new_validate_submit_namespace(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    path = new_improvement(root, "生产项目工具缺口")
    assert path.parent == mfp_env["home"] / "improvements" / "drafts" / pid
    assert path.stem == f"MFP-{pid}-0001"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert validate_improvement(data, project_id=pid, project_kind="production")
    data = _fill(path)
    assert validate_improvement(data, project_id=pid, project_kind="production") == []

    inbox = submit_improvement(root, data["id"])
    assert inbox == mfp_env["home"] / "improvements" / "inbox" / pid / f"{data['id']}.yaml"
    submitted = yaml.safe_load(inbox.read_text(encoding="utf-8"))
    assert submitted["status"] == "submitted"
    assert submitted["lifecycle"]["lifecycle_status"] == "submitted"
    assert path.is_file(), "submit 不删除 draft（保留来源/审计）"
    assert [item.get("action") for item in _moves(mfp_env["contract"])].count("submit") == 1


def test_production_contract_mfp_seq_rejected_n1(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    data = _package(root)
    legacy = mfp_env["contract"] / "improvements" / "MFP-0001.yaml"
    _write_yaml(legacy, {**data, "id": "MFP-0001"})
    with pytest.raises(ImproveError):
        submit_improvement(root, "MFP-0001")
    with pytest.raises(ImproveError):
        find_improvement(root, "MFP-0001")
    errors = validate_improvement(
        {**data, "id": "MFP-0001"}, project_id=pid, project_kind="production"
    )
    assert any("MFP-" + pid in error for error in errors)
    assert legacy.read_text(encoding="utf-8")
    assert not (mfp_env["home"] / "improvements" / "inbox" / pid / "MFP-0001.yaml").exists()


def test_new_via_production_contract_writes_drafts(mfp_env):
    """从 production contract 入口执行 new 也不得写 contract 正文（N1 防绕过）。"""
    pid = mfp_env["project_id"]
    path = new_improvement(mfp_env["contract"], "contract 入口新建")
    assert path.parent == mfp_env["home"] / "improvements" / "drafts" / pid
    assert not (mfp_env["contract"] / "improvements" / path.name).exists()


def _init_registered_contract(
    tmp_path, monkeypatch, *, name="Quant Lab", contract_name="quant-contract"
):
    """真实形态（BUG-0036）：注册 project_id=quant-lab，contract 目录名 quant-contract。"""
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "quant-lab-r2"
    root.mkdir()
    install_root(root)
    workspace_init(root, name, contract_dir=contract_name)
    workspace_add_project(root, "quant-work", "quant-work")
    return {
        "root": root,
        "contract": root / contract_name,
        "home": home,
        "tmp": tmp_path,
        "project_id": "quant-lab",
    }


@pytest.fixture()
def registered_env(tmp_path, monkeypatch):
    return _init_registered_contract(tmp_path, monkeypatch)


def test_contract_identity_uses_registered_project_id(registered_env):
    """A1：contract 路径按注册身份解析，不得由目录名 quant-contract 推导。"""
    contract = registered_env["contract"]
    pid = registered_env["project_id"]
    assert project_identity(contract)[:2] == (pid, "production")
    assert project_identity(registered_env["root"])[:2] == (pid, "production")
    assert namespace_kind(contract) == "production"

    from_contract = new_improvement(contract, "contract 入口")
    assert from_contract.parent == registered_env["home"] / "improvements" / "drafts" / pid
    assert from_contract.stem == f"MFP-{pid}-0001"
    data = _fill(from_contract)
    assert data["source"]["project"] == pid
    assert not (contract / "improvements" / from_contract.name).exists()

    from_root = new_improvement(registered_env["root"], "root 入口")
    assert from_root.parent == from_contract.parent
    assert from_root.stem == f"MFP-{pid}-0002"


def test_contract_submit_find_uses_registered_namespace(registered_env, capsys):
    """A2：submit/find/CLI 与注册 project_id 同源；存量 MFP-quant-lab-* 可正常处理。"""
    from meta_flow.cli import main

    contract = registered_env["contract"]
    pid = registered_env["project_id"]
    data = _fill(new_improvement(contract, "提交/查找"))
    inbox = submit_improvement(contract, data["id"])
    assert inbox == (
        registered_env["home"] / "improvements" / "inbox" / pid / f"{data['id']}.yaml"
    )
    assert find_improvement(registered_env["root"], data["id"]).parent.name == pid

    # 存量 MFP-quant-lab-*：find/submit 均可用
    legacy_path = (
        registered_env["home"] / "improvements" / "drafts" / pid / f"MFP-{pid}-0007.yaml"
    )
    _write_yaml(legacy_path, {**data, "id": f"MFP-{pid}-0007"})
    assert find_improvement(contract, f"MFP-{pid}-0007") == legacy_path
    legacy_inbox = submit_improvement(contract, f"MFP-{pid}-0007")
    assert legacy_inbox == (
        registered_env["home"] / "improvements" / "inbox" / pid / f"MFP-{pid}-0007.yaml"
    )

    # 错误提示使用注册 project_id（不是目录名 slug quant）
    with pytest.raises(ImproveError, match=f"当前项目 {pid}"):
        find_improvement(contract, "MFP-other-lab-0001")

    # CLI handler 与 API 同源（contract 路径 + 不同 cwd）
    capsys.readouterr()
    assert (
        main(
            [
                "improve",
                "submit",
                "--project-dir",
                str(contract),
                f"MFP-{pid}-0007",
            ]
        )
        == 0
    )
    assert f"inbox/{pid}/MFP-{pid}-0007.yaml" in capsys.readouterr().out


def test_cleanup_uses_registered_project_id(registered_env, capsys):
    """A2：cleanup 报告/迁移目标使用注册 project_id（contract 与 workspace 入口一致）。"""
    from meta_flow.cli import main

    contract = registered_env["contract"]
    root = registered_env["root"]
    pid = registered_env["project_id"]
    drafts = registered_env["home"] / "improvements" / "drafts" / pid
    misplaced = contract / "improvements" / "MFP-0001.yaml"
    _write_yaml(
        misplaced,
        {
            "id": "MFP-0001",
            "title": "contract 误创建",
            "source": {"project": pid, "role": "manager", "mf_version": "1.3.3"},
            "problem": "非空包需要迁移",
            "context": {},
            "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
            "testing_plan": "pytest",
            "privacy": {"sanitized": True, "removed": []},
        },
    )

    report = cleanup_improvements(contract, move_to_drafts=True)
    assert report["project_id"] == pid
    assert [item["action"] for item in report["actions"]] == ["move-to-drafts"]
    assert report["actions"][0]["target"] == str(drafts / f"MFP-{pid}-0001.yaml")
    assert cleanup_improvements(root)["project_id"] == pid

    capsys.readouterr()
    assert (
        main(
            [
                "improve",
                "cleanup",
                "--project-dir",
                str(contract),
                "--move-to-drafts",
                "--json",
            ]
        )
        == 0
    )
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["project_id"] == pid
    assert cli_report["actions"][0]["target"] == str(drafts / f"MFP-{pid}-0001.yaml")

    applied = cleanup_improvements(
        contract, apply=True, move_to_drafts=True, authorized_by="user", reason="T087 清理"
    )
    assert applied["project_id"] == pid
    target = drafts / f"MFP-{pid}-0001.yaml"
    assert not misplaced.exists()
    moved = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert moved["id"] == f"MFP-{pid}-0001"
    assert moved["original_id"] == "MFP-0001"

    # CLI new 从 contract 入口同样写入注册命名空间
    capsys.readouterr()
    assert main(["improve", "new", "--project-dir", str(contract), "--title", "CLI 入口"]) == 0
    assert f"drafts/{pid}/" in capsys.readouterr().out


def test_identity_prefers_workspace_registry_over_contract_manifest(registered_env):
    """A1：workspace 注册表优先于 contract registry / install.yaml 的陈旧值。"""
    contract = registered_env["contract"]
    root = registered_env["root"]
    pid = registered_env["project_id"]

    registry = contract / "workspace" / "mf.workspace.yaml"
    registry_data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    registry_data["project"]["id"] = "stale-contract-id"
    registry.write_text(
        yaml.safe_dump(registry_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert project_identity(contract)[0] == pid
    assert new_improvement(contract, "workspace 注册优先").parent.name == pid

    manifest = root / ".meta-flow" / "install.yaml"
    install_data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    install_data["project_id"] = "stale-install-id"
    manifest.write_text(
        yaml.safe_dump(install_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert project_identity(root)[0] == pid


def test_identity_falls_back_to_contract_registry(registered_env):
    """A1：workspace 未注册该 contract 时退回 contract workspace registry。"""
    contract = registered_env["contract"]
    pid = registered_env["project_id"]
    workspace = registered_env["root"] / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    data["contract_dir"] = "unregistered-contract"
    workspace.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert project_identity(contract) == (pid, "production", contract)


def test_identity_pending_placeholder_treated_as_missing(registered_env):
    """R1：workspace/contract registry 的 pending 占位视为缺失，继续下一来源。"""
    from meta_flow.identity import PENDING

    contract = registered_env["contract"]
    root = registered_env["root"]
    pid = registered_env["project_id"]
    home = registered_env["home"]

    # workspace.yaml project_id=pending → 继续 contract registry（quant-lab）
    workspace = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    data["project_id"] = PENDING
    workspace.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert project_identity(contract)[:2] == (pid, "production")
    created = new_improvement(contract, "workspace pending 回退")
    assert created.parent == home / "improvements" / "drafts" / pid
    assert created.stem == f"MFP-{pid}-0001"
    assert not (home / "improvements" / "drafts" / PENDING).exists()
    assert not list((home / "improvements").rglob(f"MFP-{PENDING}-*"))

    # contract registry 的 project.id 同样 pending → 继续 install.yaml；
    # 三个来源全部 pending/缺失时 fail-closed，不得写 drafts/pending 或 MFP-pending-*
    registry = contract / "workspace" / "mf.workspace.yaml"
    registry_data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    registry_data["project"]["id"] = PENDING
    registry.write_text(
        yaml.safe_dump(registry_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    install = contract / ".meta-flow" / "install.yaml"
    if install.is_file():
        install_data = yaml.safe_load(install.read_text(encoding="utf-8"))
        install_data["project_id"] = PENDING
        install.write_text(
            yaml.safe_dump(install_data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    with pytest.raises(ImproveError, match="已注册 project_id"):
        project_identity(contract)
    with pytest.raises(ImproveError, match="已注册 project_id"):
        new_improvement(contract, "全部 pending")
    assert not (home / "improvements" / "drafts" / PENDING).exists()
    assert not list((home / "improvements").rglob(f"MFP-{PENDING}-*"))


def test_identity_install_manifest_source_and_missing_registry_fail_closed(
    tmp_path, monkeypatch
):
    """A1：install.yaml 可提供身份；无任何注册来源时 fail-closed，不按目录名猜。"""
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    bare = tmp_path / "loose-contract"
    (bare / ".meta-flow").mkdir(parents=True)
    (bare / "workspace").mkdir()
    (bare / ".meta-flow" / "role.yaml").write_text(
        "role: manager\nworkspace_root: ..\n", encoding="utf-8"
    )
    install = bare / ".meta-flow" / "install.yaml"
    install.write_text(
        yaml.safe_dump(
            {"role": "designer", "project_id": "quant-lab", "project_kind": "production"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert project_identity(bare)[:2] == ("quant-lab", "production")

    install.unlink()
    with pytest.raises(ImproveError, match="已注册 project_id"):
        project_identity(bare)
    with pytest.raises(ImproveError, match="已注册 project_id"):
        new_improvement(bare, "缺少注册")


def test_production_local_draft_channel_compatible(mfp_env):
    """生产 worker 的 legacy 本地草稿通道保留：只写 .meta-flow，不写 contract。"""
    pid = mfp_env["project_id"]
    path = new_improvement(mfp_env["root"], "本地草稿", local=True)
    assert path.parent == mfp_env["root"] / ".meta-flow" / "improvements"
    assert path.stem == f"MFP-{pid}-0001"
    assert not (mfp_env["contract"] / "improvements" / path.name).exists()
    log = mfp_env["contract"] / "state" / "READ-LOG.ndjson"
    assert "local-mfp" in log.read_text(encoding="utf-8")


def test_metaflow_keeps_unqualified_id_and_local(meta_env):
    root = meta_env["root"]
    path = new_improvement(root, "meta-flow 契约缺陷")
    assert path.parent == meta_env["contract"] / "improvements"
    assert path.stem == "MFP-0001"
    local = new_improvement(root, "worker 本地缺陷", local=True)
    assert local.parent == root / ".meta-flow" / "improvements"
    assert local.stem == "MFP-0001"
    _fill(path)
    inbox = submit_improvement(root, "MFP-0001")
    assert inbox == meta_env["home"] / "improvements" / "inbox" / meta_env["project_id"] / "MFP-0001.yaml"


# ---------------------------------------------------------------- A2 导入冲突/重编号（N2–N4/N8）


def test_import_same_digest_noop_and_renumber(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    data = _package(root)
    incoming = _write_yaml(mfp_env["tmp"] / "incoming.yaml", data)
    first = import_improvement(root, incoming, reason="merge")
    assert first == mfp_env["home"] / "improvements" / "drafts" / pid / f"{data['id']}.yaml"
    before = first.read_bytes()
    second = import_improvement(root, incoming)
    assert second == first
    assert first.read_bytes() == before, "同 ID 同 digest 必须 no-op，不改原 bytes"

    changed = dict(data, problem="另一个完全不同的缺陷描述")
    incoming2 = _write_yaml(mfp_env["tmp"] / "incoming2.yaml", changed)
    with pytest.raises(ImproveError):
        import_improvement(root, incoming2)
    assert first.read_bytes() == before, "默认拒绝时目标 bytes 不变（N2）"

    renamed = import_improvement(root, incoming2, renumber=True, reason="同 ID 冲突")
    renamed_data = yaml.safe_load(renamed.read_text(encoding="utf-8"))
    assert renamed_data["id"] != data["id"]
    assert renamed_data["original_id"] == data["id"]
    assert renamed_data["source_project"] == pid
    assert renamed_data["renumbered_at"]
    assert renamed_data["renumber_reason"] == "同 ID 冲突"
    assert any(item.get("action") == "renumber" for item in _moves(mfp_env["contract"]))
    # 原包仍在且未被覆盖
    assert first.is_file() and first.read_bytes() == before


def test_import_project_qualified_id_preserved(mfp_env):
    root = mfp_env["root"]
    data = _package(root)
    # 项目 ID 原样保留（允许连字符），不 slug 化/截断。
    workspace = root / ".meta-flow" / "workspace.yaml"
    ws_data = yaml.safe_load(workspace.read_text(encoding="utf-8"))
    ws_data["project_id"] = "demo-lab"
    workspace.write_text(
        yaml.safe_dump(ws_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    qualified = {**data, "id": "MFP-demo-lab-0009", "source": {**data["source"], "project": "demo-lab"}}
    incoming = _write_yaml(mfp_env["tmp"] / "qualified.yaml", qualified)
    target = import_improvement(root, incoming)
    assert target.name == "MFP-demo-lab-0009.yaml"
    assert target.parent.name == "demo-lab"
    loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert loaded["id"] == "MFP-demo-lab-0009"
    assert "original_id" not in loaded


def test_import_cross_project_id_renumber_n3(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    data = _package(root)
    other = {**data, "id": "MFP-other-lab-0001", "source": {**data["source"], "project": "other-lab"}}
    incoming = _write_yaml(mfp_env["tmp"] / "other.yaml", other)
    with pytest.raises(ImproveError):
        import_improvement(root, incoming)
    target = import_improvement(root, incoming, renumber=True, reason="跨项目同号")
    loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert loaded["id"].startswith(f"MFP-{pid}-")
    assert loaded["original_id"] == "MFP-other-lab-0001"
    assert loaded["source_project"] == "other-lab"


def test_import_forged_source_project_n8(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    data = _package(root)
    forged = {
        **data,
        "id": f"MFP-{pid}-0001",
        "source": {**data["source"], "project": "forged-project"},
    }
    incoming = _write_yaml(mfp_env["tmp"] / "forged.yaml", forged)
    with pytest.raises(ImproveError):
        import_improvement(root, incoming)
    target = import_improvement(root, incoming, renumber=True, reason="伪造来源显式重编号")
    loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert loaded["source_project"] == "forged-project"
    assert loaded["original_id"] == f"MFP-{pid}-0001"


@pytest.mark.parametrize(
    "bad_id",
    [
        "MFP-0001/../../x",
        "MFP-０００１",
        "MFP-..-0001",
        "MFP-0001/x",
        "a/b",
        "MFP-0001\\x",
    ],
)
def test_import_unsafe_id_rejected_n4(mfp_env, bad_id):
    root = mfp_env["root"]
    data = _package(root)
    incoming = _write_yaml(
        mfp_env["tmp"] / "unsafe.yaml", {**data, "id": bad_id}
    )
    drafts = mfp_env["home"] / "improvements" / "drafts"
    before = sorted(path.name for path in drafts.rglob("*.yaml"))
    with pytest.raises(ImproveError):
        import_improvement(root, incoming, renumber=True)
    assert sorted(path.name for path in drafts.rglob("*.yaml")) == before
    assert not [path for path in mfp_env["tmp"].rglob("escaped*")]


def test_new_rejects_symlink_drafts_dir(mfp_env):
    pid = mfp_env["project_id"]
    outside = mfp_env["tmp"] / "outside"
    outside.mkdir()
    drafts = mfp_env["home"] / "improvements" / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    (drafts / pid).symlink_to(outside)
    with pytest.raises(ImproveError):
        new_improvement(mfp_env["root"], "符号链接越界")
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------- A3 消费/去重/archive index（N7）


def _submit_one(mfp_env, root):
    data = _package(root)
    submit_improvement(root, data["id"])
    return data["id"]


def test_source_import_idempotent_and_consumed(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    mfp_id = _submit_one(mfp_env, root)
    source = _source(mfp_env["tmp"])
    ref = f"{pid}/{mfp_id}"

    first = source_import(ref, source=source, kind="requirement", contract=mfp_env["contract"])
    assert first["decision"] == "write"
    open_path = source / "improvements" / "open" / f"{mfp_id}.yaml"
    assert open_path.is_file()
    opened = yaml.safe_load(open_path.read_text(encoding="utf-8"))
    assert opened["lifecycle"]["consumed_by"] == "import"
    assert opened["lifecycle"]["lifecycle_status"] == "accepted"
    assert first["record"] == "REQ-0001"

    open_bytes = open_path.read_bytes()
    second = source_import(ref, source=source, kind="requirement", contract=mfp_env["contract"])
    assert second["decision"] == "noop"
    assert open_path.read_bytes() == open_bytes
    assert len(list((source / "improvements" / "open").glob("MFP-*.yaml"))) == 1
    assert len(list((source / "improvements" / "records").glob("REQ-*.yaml"))) == 1
    assert len(_moves(mfp_env["contract"], "import")) == 1


def test_source_import_conflict_and_renumber(mfp_env, tmp_path):
    """source_import 同 ID 不同内容默认拒绝；--renumber 写 original_id/source_project。"""
    pid = mfp_env["project_id"]
    source = _source(tmp_path)
    data = _package(mfp_env["root"])
    data["id"] = "MFP-0001"
    inbox = _write_inbox(mfp_env["home"], data, name="MFP-0001", project=pid)
    first = source_import(
        f"{pid}/MFP-0001", source=source, kind="requirement", contract=mfp_env["contract"]
    )
    assert first["mfp"] == "MFP-0001"
    open_path = source / "improvements" / "open" / "MFP-0001.yaml"
    before = open_path.read_bytes()

    changed = {**data, "problem": "source 导入冲突内容"}
    _write_yaml(inbox, changed)
    with pytest.raises(ImproveError):
        source_import(
            f"{pid}/MFP-0001", source=source, kind="requirement", contract=mfp_env["contract"]
        )
    assert open_path.read_bytes() == before, "默认拒绝时已有副本 bytes 不变（N2）"

    renamed = source_import(
        f"{pid}/MFP-0001",
        source=source,
        kind="requirement",
        renumber=True,
        reason="source 冲突重编号",
        contract=mfp_env["contract"],
    )
    assert renamed["decision"] == "renumbered"
    assert renamed["mfp"] == "MFP-0002"
    assert renamed["original_id"] == "MFP-0001"
    renamed_path = source / "improvements" / "open" / "MFP-0002.yaml"
    renamed_data = yaml.safe_load(renamed_path.read_text(encoding="utf-8"))
    assert renamed_data["original_id"] == "MFP-0001"
    assert renamed_data["source_project"] == pid
    assert open_path.read_bytes() == before


def test_archive_idempotent_and_index_derived(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    mfp_id = _submit_one(mfp_env, root)
    source = _source(mfp_env["tmp"])
    ref = f"{pid}/{mfp_id}"
    source_import(ref, source=source, kind="requirement", contract=mfp_env["contract"])

    first = archive_improvement(ref, source=source, contract=mfp_env["contract"])
    assert first["decision"] == "write"
    archive_path = source / "improvements" / "archive" / f"{mfp_id}.yaml"
    archived = yaml.safe_load(archive_path.read_text(encoding="utf-8"))
    assert archived["status"] == "archived"
    assert archived["lifecycle"]["consumed_by"] == "archive"
    assert archived["lifecycle"]["lifecycle_status"] == "accepted"

    # 手工篡改 index 后，派生读取与 sync 仍以 archive lifecycle 为准
    index_path = source / "improvements" / "archive" / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index["mfps"]:
        if entry.get("id") == mfp_id:
            entry["status"] = "resolved"
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    derived = archive_index(source, derive=True)
    entry = next(item for item in derived["mfps"] if item["id"] == mfp_id)
    assert entry["status"] == "accepted-not-resolved"
    assert entry["lifecycle_status"] == "accepted"

    from meta_flow.improve import sync_improvements

    state = sync_improvements(
        root, source=source, actor_role="maintainer"
    )
    assert state["mfps"][mfp_id]["status"] == "accepted-not-resolved"

    second = archive_improvement(ref, source=source, contract=mfp_env["contract"])
    assert second["decision"] == "noop"
    assert len(list((source / "improvements" / "archive").glob("MFP-*.yaml"))) == 1

    # 已归档后 import 不重复创建，且不产生新 open 副本
    third = source_import(ref, source=source, kind="requirement", contract=mfp_env["contract"])
    assert third["decision"] == "noop"
    assert len(list((source / "improvements" / "open").glob("MFP-*.yaml"))) == 1


def test_archive_conflict_rejected_n7(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    mfp_id = _submit_one(mfp_env, root)
    source = _source(mfp_env["tmp"])
    ref = f"{pid}/{mfp_id}"
    source_import(ref, source=source, kind="requirement", contract=mfp_env["contract"])
    archive_improvement(ref, source=source, contract=mfp_env["contract"])
    archive_path = source / "improvements" / "archive" / f"{mfp_id}.yaml"
    data = yaml.safe_load(archive_path.read_text(encoding="utf-8"))
    data["title"] = "篡改后的标题"
    _write_yaml(archive_path, data)
    with pytest.raises(ImproveError):
        archive_improvement(ref, source=source, contract=mfp_env["contract"])


def test_archive_requires_maintainer(mfp_env):
    root = mfp_env["root"]
    pid = mfp_env["project_id"]
    mfp_id = _submit_one(mfp_env, root)
    source = _source(mfp_env["tmp"])
    with pytest.raises(ImproveError):
        archive_improvement(
            f"{pid}/{mfp_id}", source=source, actor_role="worker"
        )


# ---------------------------------------------------------------- A4 ledger mfp.moved


def test_ledger_covers_submit_import_archive_renumber_cleanup(mfp_env):
    root = mfp_env["root"]
    contract = mfp_env["contract"]
    pid = mfp_env["project_id"]
    mfp_id = _submit_one(mfp_env, root)
    source = _source(mfp_env["tmp"])
    ref = f"{pid}/{mfp_id}"
    source_import(ref, source=source, kind="requirement", contract=contract)
    archive_improvement(ref, source=source, contract=contract)

    # 触发 renumber
    data = _package(root)
    forged = {
        **data,
        "id": f"MFP-{pid}-0099",
        "source": {**data["source"], "project": "forged"},
    }
    import_improvement(
        root,
        _write_yaml(mfp_env["tmp"] / "forged-ledger.yaml", forged),
        renumber=True,
        reason="ledger renumber",
    )

    # 触发 cleanup
    contract_improvements = contract / "improvements"
    skeleton = {
        "id": "MFP-0001",
        "title": "probe",
        "source": {"project": pid, "role": "manager", "mf_version": "1.3.3"},
        "problem": "",
        "context": {},
        "acceptance": [],
        "testing_plan": "",
        "privacy": {"sanitized": True, "removed": []},
    }
    _write_yaml(contract_improvements / "MFP-0001.yaml", skeleton)
    cleanup_improvements(
        contract,
        apply=True,
        discard_empty=True,
        authorized_by="user",
        reason="ledger cleanup",
    )

    actions = {item.get("action") for item in _moves(contract)}
    assert {"submit", "import", "archive", "renumber", "cleanup"} <= actions
    for event in _moves(contract):
        assert event.get("mover_role")
        assert event.get("source_project") is not None
        assert event.get("mfp_id")
        assert event.get("status")
        assert event.get("at")
        assert event.get("dedupe_key")
        assert "target_dir" in event


# ---------------------------------------------------------------- N5/N6 cleanup


def _skeleton(pid):
    return {
        "id": "MFP-0001",
        "title": "probe",
        "source": {"project": pid, "role": "manager", "mf_version": "1.3.3"},
        "problem": "",
        "context": {},
        "acceptance": [],
        "testing_plan": "",
        "privacy": {"sanitized": True, "removed": []},
    }


def test_cleanup_dry_run_does_not_write(mfp_env):
    contract = mfp_env["contract"]
    pid = mfp_env["project_id"]
    directory = contract / "improvements"
    _write_yaml(directory / "MFP-0001.yaml", _skeleton(pid))
    non_empty = _skeleton(pid)
    non_empty.update(
        {
            "id": "MFP-0002",
            "problem": "非空包",
            "context": {
                "scenario": "s",
                "reproduction": ["r"],
                "expected": "e",
                "actual": "a",
                "evidence": ["ev"],
                "affected": ["x"],
            },
            "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
            "testing_plan": "pytest",
        }
    )
    _write_yaml(directory / "MFP-0002.yaml", non_empty)
    before = {path.name: path.read_bytes() for path in directory.glob("MFP-*.yaml")}
    drafts = mfp_env["home"] / "improvements" / "drafts" / pid

    report = cleanup_improvements(contract)
    assert report["apply"] is False
    assert {item["action"] for item in report["actions"]} == {"discard-empty", "move-to-drafts"}
    assert not drafts.exists(), "dry-run 不得创建 drafts 或写文件"
    after = {path.name: path.read_bytes() for path in directory.glob("MFP-*.yaml")}
    assert after == before


def test_cleanup_apply_requires_authorization(mfp_env):
    contract = mfp_env["contract"]
    pid = mfp_env["project_id"]
    skeleton_path = _write_yaml(
        contract / "improvements" / "MFP-0001.yaml", _skeleton(pid)
    )
    with pytest.raises(ImproveError):
        cleanup_improvements(contract, apply=True, discard_empty=True)
    assert skeleton_path.is_file()
    with pytest.raises(ImproveError):
        cleanup_improvements(
            contract, apply=True, discard_empty=True, authorized_by="user"
        )
    assert skeleton_path.is_file()


def test_cleanup_apply_discard_empty_and_move_nonempty(mfp_env):
    contract = mfp_env["contract"]
    pid = mfp_env["project_id"]
    directory = contract / "improvements"
    _write_yaml(directory / "MFP-0001.yaml", _skeleton(pid))
    non_empty = _skeleton(pid)
    non_empty.update(
        {
            "id": "MFP-0002",
            "problem": "非空包需要迁移",
            "context": {
                "scenario": "s",
                "reproduction": ["r"],
                "expected": "e",
                "actual": "a",
                "evidence": ["ev"],
                "affected": ["x"],
            },
            "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
            "testing_plan": "pytest",
        }
    )
    non_empty_path = _write_yaml(directory / "MFP-0002.yaml", non_empty)

    report = cleanup_improvements(
        contract,
        apply=True,
        discard_empty=True,
        authorized_by="user",
        reason="测试清理 skeleton",
    )
    assert any(item["status"] == "applied" for item in report["actions"])
    assert not (directory / "MFP-0001.yaml").exists()
    assert non_empty_path.is_file(), "未选择 move-to-drafts 时不得删除非空包"
    assert len(_moves(contract, "cleanup")) == 1

    report = cleanup_improvements(
        contract,
        apply=True,
        move_to_drafts=True,
        authorized_by="user",
        reason="测试迁移非空包",
    )
    assert not non_empty_path.exists()
    drafts = mfp_env["home"] / "improvements" / "drafts" / pid
    targets = list(drafts.glob("MFP-*.yaml"))
    assert len(targets) == 1
    moved = yaml.safe_load(targets[0].read_text(encoding="utf-8"))
    assert moved["original_id"] == "MFP-0002"
    assert moved["id"].startswith(f"MFP-{pid}-")
    assert len(_moves(contract, "cleanup")) == 2


def test_cleanup_reports_invalid_and_symlink_without_partial_write(mfp_env):
    contract = mfp_env["contract"]
    directory = contract / "improvements"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "MFP-0001.yaml").write_text("not: [valid", encoding="utf-8")
    outside = mfp_env["tmp"] / "outside.yaml"
    outside.write_text("original", encoding="utf-8")
    (directory / "MFP-0002.yaml").symlink_to(outside)

    report = cleanup_improvements(contract)
    assert report["conflicts"]
    assert (directory / "MFP-0001.yaml").read_text(encoding="utf-8") == "not: [valid"
    assert (directory / "MFP-0002.yaml").is_symlink()
    assert outside.read_text(encoding="utf-8") == "original"


# ---------------------------------------------------------------- reconcile（source 对账）


def test_reconcile_source_dry_run_and_apply(mfp_env):
    source = _source(mfp_env["tmp"])
    data = {
        "id": "MFP-0001",
        "title": "重复包",
        "status": "accepted",
        "source": {"project": "demo", "role": "worker", "mf_version": "1.3.3"},
        "problem": "p",
        "context": {},
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
        "testing_plan": "pytest",
        "privacy": {"sanitized": True, "removed": []},
    }
    _write_yaml(source / "improvements" / "open" / "MFP-0001.yaml", data)
    _write_yaml(source / "improvements" / "inbox" / "MFP-0001.yaml", data)

    dry = reconcile_source(source, contract=mfp_env["contract"])
    assert dry["apply"] is False
    assert len(dry["duplicates"]) == 1
    assert dry["missing_lifecycle"]
    assert (source / "improvements" / "inbox" / "MFP-0001.yaml").is_file()

    with pytest.raises(ImproveError):
        reconcile_source(source, apply=True, contract=mfp_env["contract"])

    applied = reconcile_source(
        source,
        apply=True,
        authorized_by="user",
        reason="测试对账",
        contract=mfp_env["contract"],
    )
    assert applied["apply"] is True
    assert not (source / "improvements" / "inbox" / "MFP-0001.yaml").exists()
    open_path = source / "improvements" / "open" / "MFP-0001.yaml"
    opened = yaml.safe_load(open_path.read_text(encoding="utf-8"))
    assert opened["lifecycle"]["consumed_by"] == "import"
    assert (source / "improvements" / "archive" / "reconcile-plan.json").is_file()
    assert _moves(mfp_env["contract"], "cleanup")


# ---------------------------------------------------------------- N14 路径穿越/符号链接（保留回归）


@pytest.mark.parametrize(
    "bad_id",
    ["../../escaped", "/tmp/x", "a/b", "a\\b", "..", ".", "", "MFP-0001/../../x"],
)
def test_source_import_rejects_unsafe_content_id(mfp_env, tmp_path, bad_id):
    data = _package(mfp_env["root"])
    data["id"] = bad_id
    _write_inbox(mfp_env["home"], data, project=mfp_env["project_id"])
    source = _source(tmp_path)
    with pytest.raises(ImproveError):
        source_import(
            f"{mfp_env['project_id']}/MFP-0001", source=source, kind="requirement"
        )
    assert not [p for p in tmp_path.rglob("escaped*") if p.is_file()]


@pytest.mark.parametrize(
    "ref",
    ["../etc/passwd", "demo/../../x", "/tmp/MFP-0001", "demo/..%2f", "demo/../MFP-0001"],
)
def test_source_import_rejects_unsafe_ref(mfp_env, tmp_path, ref):
    source = _source(tmp_path)
    with pytest.raises(ImproveError):
        source_import(ref, source=source, kind="requirement")


def test_source_import_rejects_symlink_escape(mfp_env, tmp_path):
    data = _package(mfp_env["root"])
    data["id"] = "MFP-0001"
    _write_inbox(mfp_env["home"], data, project=mfp_env["project_id"])
    source = _source(tmp_path)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (source / "improvements").mkdir()
    (source / "improvements" / "open").symlink_to(outside_dir)
    with pytest.raises(ImproveError):
        source_import(
            f"{mfp_env['project_id']}/MFP-0001", source=source, kind="requirement"
        )
    assert list(outside_dir.iterdir()) == []

    (source / "improvements" / "open").unlink()
    (source / "improvements" / "open").mkdir()
    outside_file = tmp_path / "outside.yaml"
    outside_file.write_text("original", encoding="utf-8")
    (
        source / "improvements" / "open" / "MFP-0001.yaml"
    ).symlink_to(outside_file)
    with pytest.raises(ImproveError):
        source_import(
            f"{mfp_env['project_id']}/MFP-0001", source=source, kind="requirement"
        )
    assert outside_file.read_text(encoding="utf-8") == "original"


def test_source_import_chain_rejects_traversal(mfp_env, tmp_path):
    data = _package(mfp_env["root"])
    data["id"] = "../../escaped2"
    _write_inbox(mfp_env["home"], data, project=mfp_env["project_id"])
    source = _source(tmp_path)
    with pytest.raises(ImproveError):
        source_import(
            f"{mfp_env['project_id']}/MFP-0001", source=source, kind="requirement"
        )
    assert not [p for p in tmp_path.rglob("escaped2*") if p.is_file()]


def test_source_import_missing_id_uses_inbox_filename(mfp_env, tmp_path):
    data = _package(mfp_env["root"])
    data.pop("id", None)
    _write_inbox(mfp_env["home"], data, name="MFP-0007", project=mfp_env["project_id"])
    source = _source(tmp_path)
    result = source_import(
        f"{mfp_env['project_id']}/MFP-0007", source=source, kind="requirement"
    )
    assert result["mfp"] == "MFP-0007"
    assert (source / "improvements" / "open" / "MFP-0007.yaml").is_file()


def test_source_update_rejects_unsafe_id(mfp_env, tmp_path):
    data = _package(mfp_env["root"])
    source = _source(tmp_path)
    open_dir = source / "improvements" / "open"
    open_dir.mkdir(parents=True)
    _write_yaml(open_dir / "MFP-0001.yaml", data)
    evil = source / "improvements" / "evil.yaml"
    evil.write_text("original", encoding="utf-8")
    for bad_id in ("../evil", "/tmp/x", "a/b", "..", ""):
        with pytest.raises(ImproveError):
            source_update(bad_id, "verified", source=source)
    assert evil.read_text(encoding="utf-8") == "original"
    target = source_update("MFP-0001", "verified", source=source)
    assert target.parent.name == "closed"
    assert (source / "improvements" / "closed" / "MFP-0001.yaml").is_file()


def test_source_update_rejects_unsafe_record_ref(mfp_env, tmp_path):
    data = _package(mfp_env["root"])
    data["source_record"] = "../../evil-record"
    source = _source(tmp_path)
    open_dir = source / "improvements" / "open"
    open_dir.mkdir(parents=True)
    _write_yaml(open_dir / "MFP-0001.yaml", data)
    outside = tmp_path / "evil-record.yaml"
    outside.write_text("original", encoding="utf-8")
    with pytest.raises(ImproveError):
        source_update("MFP-0001", "verified", source=source)
    assert outside.read_text(encoding="utf-8") == "original"
    assert not (source / "improvements" / "closed" / "evil-record.yaml").exists()


# ---------------------------------------------------------------- ROLE-R21 粒度/去重规则（保留）


def test_mfp_granularity_rules_exported():
    assert "ROLE-R21" in MFP_GRANULARITY_RULES
    assert "合并条件" in MFP_GRANULARITY_RULES
    assert "拆分条件" in MFP_GRANULARITY_RULES
    assert "不可拆分" in MFP_GRANULARITY_RULES
    assert "context.affected" in MFP_GRANULARITY_RULES


def test_dedup_check_empty_when_no_mfps(mfp_env):
    assert dedup_check(mfp_env["root"], "新增 CLI 命令") == []


def test_dedup_check_returns_similar_mfp(mfp_env):
    _fill(new_improvement(mfp_env["root"], "增加 CLI 命令支持"))
    results = dedup_check(mfp_env["root"], "新增 CLI 命令处理")
    assert len(results) >= 1
    assert "similarity" in results[0]
    assert results[0]["similarity"] >= 1


def test_dedup_check_no_overlap_returns_empty(mfp_env):
    _fill(new_improvement(mfp_env["root"], "增加 CLI 命令支持"))
    assert dedup_check(mfp_env["root"], "数据库迁移工具") == []


def test_dedup_check_sorted_by_similarity(mfp_env):
    _fill(new_improvement(mfp_env["root"], "增加 CLI 命令支持"))
    _fill(new_improvement(mfp_env["root"], "CLI 命令验证和支持"))
    results = dedup_check(mfp_env["root"], "CLI 命令增加支持功能")
    assert len(results) >= 1
    sims = [item["similarity"] for item in results]
    assert sims == sorted(sims, reverse=True)


def test_dedup_check_empty_title_returns_empty(mfp_env):
    new_improvement(mfp_env["root"], "增加 CLI 命令支持")
    assert dedup_check(mfp_env["root"], "") == []


def test_dedup_check_threshold_controls_sensitivity(mfp_env):
    _fill(new_improvement(mfp_env["root"], "增加 CLI 功能"))
    results_t1 = dedup_check(mfp_env["root"], "CLI 更新", threshold=1)
    results_t5 = dedup_check(mfp_env["root"], "CLI 更新", threshold=5)
    assert len(results_t1) >= len(results_t5)


def test_cli_import_renumber_and_cleanup_negative(mfp_env, capsys):
    """CLI 入口：import --renumber 与 cleanup dry-run/apply 授权门（入口×变形证据）。"""
    from meta_flow.cli import main

    root = mfp_env["root"]
    contract = mfp_env["contract"]
    pid = mfp_env["project_id"]
    data = _package(root)
    changed = {**data, "problem": "CLI 入口冲突内容"}
    incoming = _write_yaml(mfp_env["tmp"] / "cli-incoming.yaml", changed)

    assert (
        main(
            [
                "improve",
                "import",
                "--project-dir",
                str(root),
                "--from",
                str(incoming),
            ]
        )
        != 0
    )
    capsys.readouterr()
    rc = main(
        [
            "improve",
            "import",
            "--project-dir",
            str(root),
            "--from",
            str(incoming),
            "--renumber",
            "--reason",
            "cli 冲突重编号",
        ]
    )
    assert rc == 0
    renamed = [
        path
        for path in (mfp_env["home"] / "improvements" / "drafts" / pid).glob("MFP-*.yaml")
        if path.stem != data["id"]
    ]
    assert renamed
    assert yaml.safe_load(renamed[0].read_text(encoding="utf-8"))["original_id"] == data["id"]

    _write_yaml(contract / "improvements" / "MFP-0001.yaml", _skeleton(pid))
    capsys.readouterr()
    assert main(["improve", "cleanup", "--project-dir", str(contract), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is False
    assert report["actions"]
    # 未授权 apply 返回非零（ImproveError rc=3）
    assert (
        main(
            [
                "improve",
                "cleanup",
                "--project-dir",
                str(contract),
                "--apply",
                "--discard-empty",
            ]
        )
        == 3
    )
    # 授权 apply 成功
    assert (
        main(
            [
                "improve",
                "cleanup",
                "--project-dir",
                str(contract),
                "--apply",
                "--discard-empty",
                "--authorized-by",
                "user",
                "--reason",
                "cli cleanup",
            ]
        )
        == 0
    )
    assert not (contract / "improvements" / "MFP-0001.yaml").exists()
