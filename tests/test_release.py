"""release freeze 阶段策略矩阵（BUG-0016 / R0-P4-T023）。

VERSION.md §6（2026-11-26 用户确认）：
- P1/P2 禁止冻结/发布；
- P3 active 仅允许 alpha/预发布；P3 exited/done 后允许正式发布；
- P4/P5 修复/补丁可随时冻结，不要求阶段结束或 P5 退出。
阶段门属用户门禁：--force 只能绕过技术校验，不能绕过阶段策略。

MFP-0028：pyproject/源码常量/RELEASE-NOTES/delivery.yaml/release 清单/tag
必须版本一致；release freeze/check 不一致时失败，不得静默沿用旧版本号。
"""

from __future__ import annotations

import inspect
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from meta_flow import __version__, guard, roadmap, roles, state, task, verify
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root, upgrade_project
from meta_flow.workspace import workspace_add_project, workspace_init


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return root, root / "demo-contract"


def _set_stage(contract, *, phase, phase_status="active"):
    current = state.read_current(contract)
    current.update({"phase": phase, "phase_status": phase_status})
    state.write_current(contract, current)


@pytest.mark.parametrize("phase", ["P1", "P2"])
def test_release_rejected_for_planning_and_design(env, phase):
    root, contract = env
    _set_stage(contract, phase=phase)
    with pytest.raises(verify.VerifyError, match="不允许冻结发布"):
        verify.release_freeze(root, version="1.0.0")


@pytest.mark.parametrize("phase", ["P1", "P2"])
def test_force_cannot_bypass_stage_gate(env, phase):
    root, contract = env
    _set_stage(contract, phase=phase)
    with pytest.raises(verify.VerifyError, match="不允许冻结发布"):
        verify.release_freeze(
            root, version="1.0.0", force=True, reason="尝试绕过", approved_by="user"
        )


def test_p3_active_rejects_formal_version_even_with_force(env):
    root, contract = env
    _set_stage(contract, phase="P3", phase_status="active")
    with pytest.raises(verify.VerifyError, match="仅允许 alpha/预发布"):
        verify.release_freeze(root, version="1.0.0")
    # +build 元数据不等于预发布（正式版本）
    with pytest.raises(verify.VerifyError, match="仅允许 alpha/预发布"):
        verify.release_freeze(root, version="1.0.0+build.1")
    with pytest.raises(verify.VerifyError, match="仅允许 alpha/预发布"):
        verify.release_freeze(
            root, version="1.0.0", force=True, reason="尝试绕过", approved_by="user"
        )


def test_p3_active_allows_prerelease(env):
    root, contract = env
    _set_stage(contract, phase="P3", phase_status="active")
    result = verify.release_freeze(root, version="1.0.0-alpha.1")
    assert result["version"] == "1.0.0-alpha.1"
    assert result["stage"] == {"phase": "P3", "phase_status": "active"}
    assert result["published"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.0.0-alpha.1.yaml").read_text(encoding="utf-8")
    )
    assert manifest["stage"] == {"phase": "P3", "phase_status": "active"}


@pytest.mark.parametrize("status", ["exited", "done"])
def test_p3_completed_allows_formal_release(env, status):
    root, contract = env
    _set_stage(contract, phase="P3", phase_status=status)
    result = verify.release_freeze(root, version="1.0.0")
    assert result["version"] == "1.0.0"


@pytest.mark.parametrize("phase", ["P4", "P5"])
@pytest.mark.parametrize("status", ["active", "exited", "done"])
def test_p4_p5_patch_release_allowed(env, phase, status):
    root, contract = env
    _set_stage(contract, phase=phase, phase_status=status)
    result = verify.release_freeze(root, version="1.0.1", note="P4/P5 patch")
    assert result["version"] == "1.0.1"
    assert result["stage"] == {"phase": phase, "phase_status": status}
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.0.1.yaml").read_text(encoding="utf-8")
    )
    assert manifest["stage"] == {"phase": phase, "phase_status": status}
    assert manifest["note"] == "P4/P5 patch"
    assert manifest["published"] is False


def test_p4_patch_release_keeps_version_policy(env):
    root, contract = env
    _set_stage(contract, phase="P4", phase_status="active")
    with pytest.raises(verify.VerifyError, match="MAJOR"):
        verify.release_freeze(root, version="2.0.0")
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_freeze(root, version="2.0.0", force=True)
    forced = verify.release_freeze(
        root,
        version="2.0.0",
        force=True,
        reason="用户批准的例外",
        approved_by="product-owner",
    )
    assert forced["version"] == "2.0.0"
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-2.0.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["override"]["reason"] == "用户批准的例外"
    assert manifest["override"]["approved_by"] == "product-owner"


# --- MFP-0028：版本单源与发布一致性校验 ---


def _make_delivery(
    path: Path,
    version: str,
    *,
    pyproject: str | None = None,
    source_version: str | None = None,
    delivery_version: str | None = None,
    notes_version: str | None = None,
    source_rel: str = "src/meta_flow/__init__.py",
    pyproject_rel: str = "pyproject.toml",
    version_sources: dict | None = None,
) -> Path:
    """构造交付库版本元数据（默认模拟 meta-flow 布局；可指定 production 布局）。"""
    src = path / source_rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(
        f'__version__ = "{source_version or version}"\n', encoding="utf-8"
    )
    pyproject_path = path / pyproject_rel
    pyproject_path.parent.mkdir(parents=True, exist_ok=True)
    pyproject_path.write_text(
        f'[project]\nname = "meta-flow"\nversion = "{pyproject or version}"\n',
        encoding="utf-8",
    )
    delivery_data: dict = {
        "id": "meta-flow",
        "version": delivery_version or version,
    }
    if version_sources is not None:
        delivery_data["version_sources"] = version_sources
    (path / "delivery.yaml").write_text(
        yaml.safe_dump(delivery_data, sort_keys=False),
        encoding="utf-8",
    )
    (path / "RELEASE-NOTES.md").write_text(
        f"# 发布说明\n\n## {notes_version or version}（测试发布）\n", encoding="utf-8"
    )
    return path


def _git_init_with_commit(path: Path) -> None:
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "release"], check=True, capture_output=True
    )


def _freeze(env, version: str = "1.0.1"):
    root, contract = env
    _set_stage(contract, phase="P4")
    verify.release_freeze(root, version=version)
    return root, contract


def test_repository_version_single_source():
    """MFP-0028 防复发：交付仓自身 pyproject/源码常量/RELEASE-NOTES/delivery.yaml 一致。"""
    repo = Path(__file__).resolve().parents[1]
    pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
    source = (repo / "src" / "meta_flow" / "__init__.py").read_text(encoding="utf-8")
    notes = (repo / "RELEASE-NOTES.md").read_text(encoding="utf-8")
    delivery = yaml.safe_load((repo / "delivery.yaml").read_text(encoding="utf-8"))
    assert verify._parse_pyproject_version(pyproject) == __version__
    assert verify._parse_source_version(source) == __version__
    assert str(delivery["version"]) == __version__
    assert re.search(rf"^##\s+{re.escape(__version__)}", notes, re.MULTILINE)


def test_install_manifest_tool_version_sync(env):
    """A4：安装后 install.yaml 的版本字段（schema 3）与源码版本一致。"""
    root, _contract = env
    manifest = yaml.safe_load((root / ".meta-flow" / "install.yaml").read_text(encoding="utf-8"))
    assert manifest["version"] == __version__
    assert manifest["rule_version"] == __version__
    assert manifest.get("tool_version", __version__) == __version__


def test_upgrade_syncs_tool_version(env):
    """A4：升级后 install.yaml 的版本字段重新同步到当前源码版本。"""
    root, _contract = env
    path = root / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["version"] = "0.0.0"
    data["rule_version"] = "0.0.0"
    if "tool_version" in data:
        data["tool_version"] = "0.0.0"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    upgrade_project(root)
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert manifest["version"] == __version__
    assert manifest["rule_version"] == __version__
    assert manifest.get("tool_version", __version__) == __version__


def test_release_check_passes_when_sources_consistent(env, tmp_path):
    root, _contract = _freeze(env)
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    result = verify.release_check(root, version="1.0.1", source_dir=delivery)
    assert result["ok"] is True, result["errors"]
    names = {item["name"] for item in result["checks"]}
    assert {
        "release_manifest",
        "pyproject",
        "source_version",
        "delivery_yaml",
        "release_notes",
        "git_tag",
    } <= names


def test_release_check_skips_missing_tag_without_require_tag(env, tmp_path):
    root, _contract = _freeze(env)
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    result = verify.release_check(root, version="1.0.1", source_dir=delivery)
    tag = next(item for item in result["checks"] if item["name"] == "git_tag")
    assert tag["skipped"] is True


@pytest.mark.parametrize(
    ("field", "check_name"),
    [
        ("pyproject", "pyproject"),
        ("source_version", "source_version"),
        ("delivery_version", "delivery_yaml"),
        ("notes_version", "release_notes"),
    ],
)
def test_release_check_detects_version_drift(env, tmp_path, field, check_name):
    """任一处版本不一致（MFP-0028）时必须失败，不能静默。"""
    root, _contract = _freeze(env)
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1", **{field: "0.1.1"})
    result = verify.release_check(root, version="1.0.1", source_dir=delivery)
    assert result["ok"] is False
    failed = {item["name"] for item in result["checks"] if not item["ok"]}
    assert check_name in failed
    assert result["errors"]


def test_release_check_requires_release_manifest(env, tmp_path):
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    result = verify.release_check(root, version="1.0.1", source_dir=delivery)
    assert result["ok"] is False
    failed = {item["name"] for item in result["checks"] if not item["ok"]}
    assert "release_manifest" in failed


def test_release_freeze_rejects_version_mismatch(env, tmp_path):
    """冻结前校验交付版本单源；不一致时不写清单（MFP-0028）。"""
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1", source_version="0.1.1")
    with pytest.raises(verify.VerifyError, match="版本一致性校验失败"):
        verify.release_freeze(root, version="1.0.1", source_dir=delivery)
    assert not (contract / "release" / "RELEASE-1.0.1.yaml").exists()


def test_release_freeze_accepts_consistent_delivery(env, tmp_path):
    root, _contract = env
    _set_stage(_contract, phase="P4")
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    result = verify.release_freeze(root, version="1.0.1", source_dir=delivery)
    assert result["version"] == "1.0.1"


def test_release_check_require_tag(env, tmp_path):
    root, _contract = _freeze(env)
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    _git_init_with_commit(delivery)
    result = verify.release_check(root, version="1.0.1", source_dir=delivery, require_tag=True)
    assert result["ok"] is False
    failed = {item["name"] for item in result["checks"] if not item["ok"]}
    assert "git_tag" in failed
    subprocess.run(["git", "-C", str(delivery), "tag", "v1.0.1"], check=True)
    result = verify.release_check(root, version="1.0.1", source_dir=delivery, require_tag=True)
    assert result["ok"] is True, result["errors"]


def test_release_check_detects_wrong_tag_content(env, tmp_path):
    """v1.0.1 tag 指向 0.1.1 的提交（MFP-0028 实际场景）时必须失败。"""
    root, _contract = _freeze(env)
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1", source_version="0.1.1")
    _git_init_with_commit(delivery)
    subprocess.run(["git", "-C", str(delivery), "tag", "v1.0.1"], check=True)
    # 工作区修复源码版本，但 tag 仍指向旧提交
    (delivery / "src" / "meta_flow" / "__init__.py").write_text(
        '__version__ = "1.0.1"\n', encoding="utf-8"
    )
    result = verify.release_check(root, version="1.0.1", source_dir=delivery, require_tag=True)
    assert result["ok"] is False
    failed = {item["name"] for item in result["checks"] if not item["ok"]}
    assert "git_tag_source_version" in failed


def test_dev_install_self_check_and_manifest_sync(tmp_path, monkeypatch):
    """A1：dev install 强制重装并自检 mf --version；假成功非零退出。"""
    from meta_flow import global_store

    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "global"))
    global_store.bootstrap()
    source = tmp_path / "source"
    (source / "src" / "meta_flow").mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        '[project]\nname = "meta-flow"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    (source / "src" / "meta_flow" / "__init__.py").write_text(
        '__version__ = "9.9.9"\n', encoding="utf-8"
    )

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    calls = []

    def fake_run(args, cwd=None):
        calls.append(list(args))
        if args[0] == "uv":
            return Result()
        return Result(stdout="mf 9.9.9\n")

    monkeypatch.setattr(global_store, "_run", fake_run)
    global_store.dev_install(source=source, yes=True)
    assert calls[0] == ["uv", "tool", "install", "--force", str(source)]
    assert ["mf", "--version"] in calls
    manifest = global_store.load_manifest()
    assert manifest["tool_version"] == "9.9.9"
    assert manifest["source_dir"] == str(source)

    def stale_run(args, cwd=None):
        if args[0] == "uv":
            return Result()
        return Result(stdout="mf 9.9.8\n")

    monkeypatch.setattr(global_store, "_run", stale_run)
    with pytest.raises(global_store.GlobalStoreError, match="安装后自检失败"):
        global_store.dev_install(source=source, yes=True)
    assert global_store.load_manifest()["tool_version"] == "9.9.9"


# --- SP-02：R2 版本/发布/branch（freeze V.R.patch、release list、release task、roadmap branch） ---


def _setup_r2(root, contract, *, phase="P3", phase_status="exited"):
    roadmap.plan(
        root,
        "R2",
        title="v1.2 发布列车",
        version_target="1.2.0",
        goal="R2 流程改造",
        activate=True,
    )
    _set_stage(contract, phase=phase, phase_status=phase_status)


def _write_release_task(
    contract,
    *,
    status="accepted",
    release_version="1.2.0",
    task_id="R2-P3-T900",
):
    bundle = contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / "T900"
    bundle.mkdir(parents=True, exist_ok=True)
    data = {
        "id": task_id,
        "title": f"发布 {release_version}",
        "kind": "document",
        "status": status,
        "roadmap": "R2",
        "phase": "P3",
        "delivery": "meta-flow",
        "release_version": release_version,
        "next_owner": "manager",
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "发布完成"}],
    }
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return task_id


def _r2_delivery(tmp_path, version="1.2.0", branch="main"):
    delivery = _make_delivery(tmp_path / "delivery", version)
    _git_init_with_commit(delivery)
    subprocess.run(
        ["git", "-C", str(delivery), "branch", "-M", "main"],
        check=True,
        capture_output=True,
    )
    if branch != "main":
        subprocess.run(
            ["git", "-C", str(delivery), "checkout", "-b", branch],
            check=True,
            capture_output=True,
        )
    return delivery


def test_r2_version_mapping_allows_1_2_0_without_force(env):
    """SPEC-R2-VERSION §7.2：x=V、y=R、z=0；R2/1.2.0 不要求 --force。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    assert result["version"] == "1.2.0"
    assert result["kind"] == "first"
    assert result["release_task"] == "R2-P3-T900"
    assert result["published"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["schema"] == 2
    assert manifest["roadmap"] == "R2"
    assert manifest["kind"] == "first"
    assert manifest["release_task"] == "R2-P3-T900"
    assert manifest["stage"] == {"phase": "P3", "phase_status": "exited"}
    current = state.read_current(contract)
    assert current["release"]["version"] == "1.2.0"


def test_r2_rejects_version_mapping_mismatch_even_with_force(env):
    """R2+：y≠R 或 x≠V 拒绝，--force 不可绕过版本公式。"""
    root, contract = env
    _setup_r2(root, contract)
    with pytest.raises(verify.VerifyError, match="V.R.patch"):
        verify.release_freeze(
            root, version="1.3.0", force=True, reason="例外", approved_by="user"
        )
    with pytest.raises(verify.VerifyError, match="V.R.patch"):
        verify.release_freeze(
            root, version="2.2.0", force=True, reason="例外", approved_by="user"
        )


def test_r2_first_formal_release_must_be_x_y_0(env):
    root, contract = env
    _setup_r2(root, contract)
    with pytest.raises(verify.VerifyError, match="首个正式发布必须为"):
        verify.release_freeze(root, version="1.2.1")


def test_r2_z_rules_and_multi_version(env):
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, release_version="1.2.0")
    verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    _set_stage(contract, phase="P4", phase_status="active")
    _write_release_task(contract, release_version="1.2.3")
    verify.release_freeze(root, version="1.2.3", task="R2-P3-T900")
    with pytest.raises(verify.VerifyError, match="重复"):
        verify.release_freeze(root, version="1.2.3", task="R2-P3-T900")
    with pytest.raises(verify.VerifyError, match="严格递增"):
        verify.release_freeze(root, version="1.2.2", task="R2-P3-T900")
    listed = verify.release_list(root)
    assert [item["version"] for item in listed["releases"]] == ["1.2.0", "1.2.3"]
    assert [item["kind"] for item in listed["releases"]] == ["first", "maintenance"]
    assert listed["latest"] == "1.2.3"


def test_release_task_link_validations(env):
    root, contract = env
    _setup_r2(root, contract)
    with pytest.raises(verify.VerifyError, match="--task"):
        verify.release_freeze(root, version="1.2.0")
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_freeze(root, version="1.2.0", force=True)
    forced = verify.release_freeze(
        root, version="1.2.0", force=True, reason="用户批准的例外", approved_by="user"
    )
    assert forced["release_task"] is None
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["release_task_override"]["approved_by"] == "user"

    _write_release_task(contract, release_version="1.2.0")
    with pytest.raises(verify.VerifyError, match="release_version"):
        verify.release_freeze(root, version="1.2.1", task="R2-P3-T900")
    _write_release_task(contract, status="ready", release_version="1.2.1")
    with pytest.raises(verify.VerifyError, match="accepted 或 submitted"):
        verify.release_freeze(root, version="1.2.1", task="R2-P3-T900")
    _write_release_task(contract, status="submitted", release_version="1.2.1")
    result = verify.release_freeze(root, version="1.2.1", task="R2-P3-T900")
    assert result["release_task"] == "R2-P3-T900"


def test_roadmap_branch_record_show_and_clear(env):
    root, contract = env
    _setup_r2(root, contract, phase="P5", phase_status="active")
    view = roadmap.set_maintenance_branch(root)
    assert view["maintenance_branch"] is None
    assert view["default_branch"] == "r2-maint"
    with pytest.raises(roadmap.RoadmapError, match="批准"):
        roadmap.set_maintenance_branch(root, name="")
    data = roadmap.set_maintenance_branch(root, name="", approved_by="user")
    assert data["maintenance_branch"] == "r2-maint"
    assert state.read_current(contract)["maintenance_branch"] == "r2-maint"
    assert roadmap.show(root)["current"]["maintenance_branch"] == "r2-maint"
    assert roadmap.phase_view(root)["maintenance_branch"] == "r2-maint"
    with pytest.raises(roadmap.RoadmapError, match="main"):
        roadmap.set_maintenance_branch(root, name="main", approved_by="user")
    cleared = roadmap.set_maintenance_branch(root, clear=True)
    assert cleared["cleared"] is True
    assert "maintenance_branch" not in state.read_current(contract)
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "roadmap.branch" in ledger
    assert "roadmap.branch.clear" in ledger


def test_roadmap_branch_requires_p5(env):
    root, contract = env
    _setup_r2(root, contract, phase="P4", phase_status="active")
    with pytest.raises(roadmap.RoadmapError, match="P5"):
        roadmap.set_maintenance_branch(root, name="r2-maint", approved_by="user")


def test_freeze_branch_observation_and_maintenance_branch(env, tmp_path):
    root, contract = env
    _setup_r2(root, contract, phase="P5", phase_status="active")
    _write_release_task(contract)
    delivery = _r2_delivery(tmp_path, "1.2.0", "r2-maint")
    with pytest.raises(verify.VerifyError, match="不是 main"):
        verify.release_freeze(
            root, version="1.2.0", task="R2-P3-T900", source_dir=delivery
        )
    roadmap.set_maintenance_branch(root, name="", approved_by="user")
    result = verify.release_freeze(
        root, version="1.2.0", task="R2-P3-T900", source_dir=delivery
    )
    assert result["branch"] == "r2-maint"
    assert result["maintenance_branch"] == "r2-maint"
    assert result["commit"]
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["branch"] == "r2-maint"
    assert manifest["maintenance_branch"] == "r2-maint"
    assert manifest["commit"] == result["commit"]
    assert manifest["worktree_dirty"] is False


def test_freeze_rejects_detached_head(env, tmp_path):
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    delivery = _r2_delivery(tmp_path, "1.2.0", "main")
    subprocess.run(
        ["git", "-C", str(delivery), "checkout", "--detach"],
        check=True,
        capture_output=True,
    )
    with pytest.raises(verify.VerifyError, match="detached"):
        verify.release_freeze(
            root, version="1.2.0", task="R2-P3-T900", source_dir=delivery
        )


def test_release_list_cli_json(env, capsys):
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    capsys.readouterr()
    assert main(["release", "list", "--project-dir", str(root), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["roadmap"] == "R2"
    assert data["releases"][0]["version"] == "1.2.0"
    assert data["releases"][0]["release_task"] == "R2-P3-T900"


def test_roadmap_branch_cli(env, capsys):
    root, contract = env
    _setup_r2(root, contract, phase="P5", phase_status="active")
    capsys.readouterr()
    assert (
        main(
            [
                "roadmap",
                "branch",
                "--project-dir",
                str(root),
                "--use",
                "--approved-by",
                "user",
                "--json",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["maintenance_branch"] == "r2-maint"


def test_legacy_release_manifest_read_only_and_listed(env):
    """R0/R1 历史清单只读兼容：无 branch/kind/release_task 也可 list/show，且不改写。"""
    root, contract = env
    path = contract / "release" / "RELEASE-1.0.0.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "project_version": "1.0.0",
                "roadmap": "R1",
                "stage": {"phase": "P5", "phase_status": "exited"},
                "frozen_at": "2026-01-01T00:00:00+00:00",
                "status": "frozen",
                "published": False,
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    data = verify.release_list(root)
    assert [item["version"] for item in data["releases"]] == ["1.0.0"]
    assert data["releases"][0]["kind"] == "first"
    assert data["releases"][0]["branch"] is None
    assert data["releases"][0]["release_task"] is None
    assert verify.show_release(root, "1.0.0")["schema"] == 1
    assert path.read_text(encoding="utf-8") == before


def _commit_contract(contract):
    for command in (
        ["git", "-C", str(contract), "add", "-A"],
        [
            "git",
            "-C",
            str(contract),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "contract sync",
        ],
    ):
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_release_gate_uses_real_contract_evidence(env):
    """A4 INV-4：发布门禁记录真实 contract 证据；发布不等于关闭。"""
    from meta_flow import skills
    from meta_flow.workspace import doctor

    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    state.refresh_current(contract)
    upgrade_project(root)
    assert doctor(root) == []
    for path in (contract / "skills").glob("*.md"):
        if path.name.upper().startswith("INDEX"):
            continue
        assert skills.validate_skill(path) == [], path.name
    _commit_contract(contract)
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    info = result["contract"]
    assert info["is_workspace"] is True
    assert info["commit"]
    assert info["dirty"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["contract"]["commit"] == info["commit"]
    assert manifest["published"] is False
    assert state.read_current(contract)["phase"] == "P3"
    roadmap_data = yaml.safe_load(
        (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
    )
    assert roadmap_data["roadmaps"][0]["status"] == "active"

    def snapshot():
        return {
            path.relative_to(contract).as_posix(): path.read_bytes()
            for path in contract.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }

    before = snapshot()
    upgraded = upgrade_project(root, dry_run=True)
    assert upgraded["dry_run"] is True
    assert snapshot() == before


def test_release_task_requires_steps_and_evidence(env):
    """A8：release task 步骤表与证据缺失时拒绝创建或交接。"""
    root, _contract = env
    acceptance = [{"id": "A1", "method": "artifact", "expect": "发布完成"}]
    steps = [
        {
            "step": "freeze",
            "executor": "manager",
            "next_owner": "maintainer",
            "evidence": "RELEASE manifest",
            "gate": "用户发布授权",
        }
    ]
    with pytest.raises(task.TaskError, match="release_steps"):
        task.create_task(
            root,
            "发布 1.0.0",
            kind="document",
            risk="low",
            acceptance=acceptance,
            release_version="1.0.0",
        )
    with pytest.raises(task.TaskError, match="evidence"):
        task.create_task(
            root,
            "发布 1.0.0",
            kind="document",
            risk="low",
            acceptance=acceptance,
            release_version="1.0.0",
            release_steps=steps,
        )
    result = task.create_task(
        root,
        "发布 1.0.0",
        kind="document",
        risk="low",
        acceptance=acceptance,
        release_version="1.0.0",
        release_steps=steps,
        evidence=["evidence/release.txt"],
    )
    _path, data = task.load_task(root, result["task"])
    assert data["release_version"] == "1.0.0"
    assert data["release_steps"] == steps
    path, raw = task.load_task(root, result["task"])
    raw["release_steps"] = []
    path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    validation = task.validate_task(root, result["task"])
    assert validation["ok"] is False
    assert any("release_steps" in item for item in validation["errors"])
    with pytest.raises(task.TaskError, match="release_version"):
        task.create_task(
            root,
            "发布",
            kind="document",
            risk="low",
            acceptance=acceptance,
            release_version="1.0",
        )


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


def _release_acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "发布完成"}]


def _start_release_task(root, contract, version="1.0.0"):
    result = task.create_task(
        root,
        f"发布 {version}",
        kind="document",
        risk="low",
        acceptance=_release_acceptance(),
        release_version=version,
        release_steps=_release_steps(),
        evidence=["release.txt"],
    )
    task_id = result["task"]
    task.start_task(root, task_id)
    bundle = Path(result["bundle"])
    bundle.joinpath("dev-record.md").write_text(
        "# dev\n发布准备完成\n", encoding="utf-8"
    )
    bundle.joinpath("handoff.md").write_text(
        "# handoff\n发布准备完成\n", encoding="utf-8"
    )
    return task_id, bundle


def _rewrite_task(path, mutate):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def test_release_gate_fails_closed_without_workspace_evidence(env):
    """N8/INV-4：缺真实 workspace 证据 fail-closed；--force 需原因与批准并进 ledger。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    # 模拟仅有临时 fixture：同时删除工作区绑定与 contract manifest 两处证据。
    (contract / "workspace" / "mf.workspace.yaml").unlink()
    (root / ".meta-flow" / "workspace.yaml").unlink()

    with pytest.raises(verify.VerifyError, match="缺少真实 workspace"):
        verify.release_freeze(contract, version="1.2.0", task="R2-P3-T900")
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_freeze(contract, version="1.2.0", task="R2-P3-T900", force=True)
    with pytest.raises(verify.VerifyError, match="--approved-by"):
        verify.release_freeze(
            contract,
            version="1.2.0",
            task="R2-P3-T900",
            force=True,
            reason="仅临时 fixture 验证",
        )

    result = verify.release_freeze(
        contract,
        version="1.2.0",
        task="R2-P3-T900",
        force=True,
        reason="仅临时 fixture 验证",
        approved_by="user",
    )
    assert result["contract"]["is_workspace"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["contract_override"]["reason"] == "仅临时 fixture 验证"
    assert manifest["contract_override"]["approved_by"] == "user"
    ledger = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    events = [
        item
        for item in ledger
        if item.get("event") == "release.freeze" and item.get("version") == "1.2.0"
    ]
    assert events, "release.freeze ledger 事件缺失"
    assert events[-1]["force"] is True
    assert events[-1]["override_reason"] == "仅临时 fixture 验证"
    assert events[-1]["approved_by"] == "user"


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda data: data.__setitem__("release_steps", []), "release_steps"),
        (lambda data: data.__setitem__("evidence", []), "evidence"),
        (lambda data: data["release_steps"][0].pop("gate"), "gate"),
    ],
)
def test_release_task_submit_rejects_incomplete(env, mutate, match):
    """N10：release task 缺步骤表/证据/步骤字段时 submit 拒绝。"""
    root, contract = env
    task_id, _bundle = _start_release_task(root, contract)
    path, _data = task.load_task(root, task_id)
    _rewrite_task(path, mutate)
    with pytest.raises(task.TaskError, match=match):
        task.submit_task(root, task_id)


def test_release_task_step_fields_required_everywhere(env):
    """N10：步骤缺 gate/next_owner 时 create/validate/submit 均拒绝。"""
    root, contract = env
    for field in ("gate", "next_owner"):
        steps = _release_steps()
        steps[0].pop(field)
        with pytest.raises(task.TaskError, match=f"缺少 {field}"):
            task.create_task(
                root,
                "发布 1.0.0",
                kind="document",
                risk="low",
                acceptance=_release_acceptance(),
                release_version="1.0.0",
                release_steps=steps,
                evidence=["release.txt"],
            )

    task_id, _bundle = _start_release_task(root, contract)
    path, _data = task.load_task(root, task_id)
    _rewrite_task(path, lambda data: data["release_steps"][0].pop("next_owner"))
    validation = task.validate_task(root, task_id)
    assert validation["ok"] is False
    assert any("next_owner" in item for item in validation["errors"])
    with pytest.raises(task.TaskError, match="next_owner"):
        task.submit_task(root, task_id)


# --- MFP-0118：发布/升级 preflight（A1/A2，N1–N7） ---


def _authorize_release(root):
    for action in ("release", "git push", "git tag"):
        roles.authorize_external(action, "preflight 测试", cwd=root, tty=True)


def _preflight_delivery(tmp_path, version="1.0.1"):
    """一致的交付库（git main）并创建 annotated 发布 tag。"""
    delivery = _r2_delivery(tmp_path, version)
    subprocess.run(
        [
            "git",
            "-C",
            str(delivery),
            "tag",
            "-a",
            f"v{version}",
            "-m",
            f"Release {version}",
        ],
        check=True,
        capture_output=True,
    )
    return delivery


def _frozen_for_preflight(env, tmp_path, version="1.0.1"):
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _preflight_delivery(tmp_path, version)
    verify.release_freeze(root, version=version)
    return root, contract, delivery


def _preflight_check(result, name):
    return next(item for item in result["checks"] if item["name"] == name)


def test_release_preflight_passes_and_gates_release_check(env, tmp_path):
    """A1：固定清单全通过并写记录；release check 读取通过记录。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is True, result["errors"]
    names = {item["name"] for item in result["checks"]}
    assert {
        "role",
        "external_authorization",
        "global_templates",
        "workspace_upgrade",
        "doctor",
        "skill_validate",
        "release_consistency",
        "push_guard",
    } <= names
    record_path = root / ".meta-flow" / "release-preflight" / "1.0.1.yaml"
    assert record_path.is_file()
    record = yaml.safe_load(record_path.read_text(encoding="utf-8"))
    assert record["ok"] is True
    assert record["manifest_digest"]

    assert (
        main(
            [
                "release",
                "check",
                "--project-dir",
                str(root),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
                "--json",
            ]
        )
        == 0
    )


def test_release_preflight_role_mismatch_denied(env, tmp_path, monkeypatch, capsys):
    """N1：角色不匹配时交给已绑定的 Maintainer 会话。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    result = verify.release_preflight(
        root, version="1.0.1", role="manager", source_dir=delivery
    )
    assert result["ok"] is False
    role_check = _preflight_check(result, "role")
    assert role_check["ok"] is False
    assert "已绑定的 Maintainer 会话" in role_check["fix"]

    for anchor_role, cwd in (("manager", root), ("worker", tmp_path)):
        monkeypatch.setenv("MF_ROLE", anchor_role)
        monkeypatch.chdir(cwd)
        capsys.readouterr()
        assert (
            main(
                [
                    "release",
                    "preflight",
                    "--project-dir",
                    str(root),
                    "--version",
                    "1.0.1",
                    "--source-dir",
                    str(delivery),
                ]
            )
            == 1
        )
        captured = capsys.readouterr()
        assert "已绑定的 Maintainer 会话" in captured.out, captured


def test_release_preflight_missing_authorization_denied(env, tmp_path, capsys):
    """N2/N7：缺外部授权 deny + 修复命令；失败记录阻止继续冻结。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is False
    auth_check = _preflight_check(result, "external_authorization")
    assert auth_check["ok"] is False
    assert "authorize-external" in auth_check["fix"]
    record_path = root / ".meta-flow" / "release-preflight" / "1.0.1.yaml"
    assert yaml.safe_load(record_path.read_text(encoding="utf-8"))["ok"] is False

    # N7：失败记录存在时，freeze 被拒绝（未创建新版本即被 preflight 门挡住）。
    failed = root / ".meta-flow" / "release-preflight" / "1.0.2.yaml"
    failed.write_text(
        yaml.safe_dump(
            {"schema": 1, "version": "1.0.2", "ok": False, "errors": ["测试"]},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "freeze",
                "--project-dir",
                str(root),
                "--version",
                "1.0.2",
            ]
        )
        == 1
    )
    assert "preflight" in capsys.readouterr().err


def test_release_preflight_detects_global_template_drift(env, tmp_path):
    """N3：全局 agents/CLAUDE 旧模板必须检出，修复指向 mf bootstrap --force。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    stale = tmp_path / "global" / "agents" / "worker.md"
    stale.write_text(
        stale.read_text(encoding="utf-8") + "\n<!-- old template -->\n",
        encoding="utf-8",
    )
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is False
    template_check = _preflight_check(result, "global_templates")
    assert template_check["ok"] is False
    assert "bootstrap --force" in template_check["fix"]


@pytest.mark.parametrize("target", ["root", "subproject"])
def test_release_preflight_detects_pending_upgrade(env, tmp_path, target):
    """N4：workspace/子项目安装版本落后时 deny，修复指向 mf upgrade。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    if target == "subproject":
        workspace_add_project(root, "frontend", "frontend")
        project = root / "frontend"
    else:
        project = root
    install_path = project / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(install_path.read_text(encoding="utf-8"))
    data["version"] = "0.0.0"
    data["rule_version"] = "0.0.0"
    data["tool_version"] = "0.0.0"
    install_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is False
    upgrade_check = _preflight_check(result, "workspace_upgrade")
    assert upgrade_check["ok"] is False
    assert "mf upgrade" in upgrade_check["fix"]
    assert "tool_version=0.0.0" in upgrade_check["detail"]


def test_release_preflight_push_guard_tag_and_illegal(env, tmp_path):
    """N6/INV-3：授权 annotated tag/管道 push 通过；未授权与 --all/--mirror 拒绝。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    push_check = _preflight_check(result, "push_guard")
    assert push_check["ok"] is True, push_check["detail"]
    probe = {item["name"]: item for item in push_check["extra"]["checks"]}
    assert probe["tag_push_authorized"]["ok"] is True
    assert probe["tag_push_authorized"]["skipped"] is False
    assert "授权" in probe["tag_push_unauthorized_denied"]["detail"]
    assert probe["push_全量_denied"]["ok"] is True
    assert probe["push_镜像_denied"]["ok"] is True
    assert probe["push_pipeline_authorized"]["ok"] is True

    # 轻量 tag 即使授权也拒绝（annotated 要求）。
    subprocess.run(
        ["git", "-C", str(delivery), "tag", "-d", "v1.0.1"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(delivery), "tag", "v1.0.1"],
        check=True,
        capture_output=True,
    )
    probe = guard.release_preflight_push_probe(
        contract,
        "1.0.1",
        role="maintainer",
        source_dir=delivery,
        workspace_root=root,
    )
    tag_check = next(
        item for item in probe["checks"] if item["name"] == "tag_push_authorized"
    )
    assert tag_check["ok"] is False
    assert "annotated" in tag_check["detail"]


def test_release_check_requires_preflight_record(env, tmp_path, capsys):
    """N7：跳过 preflight 直接 release check 拒绝（fail-closed）。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "check",
                "--project-dir",
                str(root),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
                "--json",
            ]
        )
        == 1
    )
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert any("release_preflight" in error for error in data["errors"])
    assert not (root / ".meta-flow" / "release-preflight" / "1.0.1.yaml").exists()


def _write_preflight_record(contract, root, version, **overrides):
    record_path = root / ".meta-flow" / "release-preflight" / f"{version}.yaml"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "version": version,
        "ok": True,
        "tool_version": __version__,
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "manifest_digest": verify._release_manifest_digest(contract, version),
    }
    data.update(overrides)
    record_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return record_path


def _write_maintainer_install(root, contract, *, tool_version):
    maintainer = root / ".meta-flow" / "maintainer"
    (maintainer / ".meta-flow").mkdir(parents=True, exist_ok=True)
    data = yaml.safe_load(
        (root / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    data.update(
        {
            "role": "maintainer",
            "install_scope": "maintainer-standalone",
            "project_dir": str(maintainer),
            "workspace_root": str(root),
            "contract_dir": str(contract),
            "agents": ["manager", "maintainer", "reviewer"],
            "version": tool_version,
            "rule_version": tool_version,
            "tool_version": tool_version,
        }
    )
    path = maintainer / ".meta-flow" / "install.yaml"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return maintainer


def test_release_preflight_detects_stale_maintainer_install(env, tmp_path):
    """A1/R1：<root>/.meta-flow/maintainer 存在 install.yaml 时纳入检查。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    maintainer = _write_maintainer_install(root, contract, tool_version="0.0.0")

    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is False
    upgrade_check = _preflight_check(result, "workspace_upgrade")
    assert "maintainer" in upgrade_check["detail"]
    assert "tool_version=0.0.0" in upgrade_check["detail"]
    assert str(maintainer) in upgrade_check["fix"]


def test_release_preflight_skips_missing_maintainer_install(env, tmp_path):
    """A1/R1：maintainer 目录未安装（无 install.yaml）不判失败。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    (root / ".meta-flow" / "maintainer").mkdir(parents=True)

    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is True, result["errors"]


def test_release_preflight_fixes_only_failed_and_in_fixed_order(env, tmp_path):
    """A4：只有失败项带 fix；修复顺序与 UPGRADE §6.1 一致。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    # 制造多个失败：全局模板漂移 + 根/contract/maintainer/子项目版本落后 +
    # 角色不匹配 + 缺外部授权。
    stale = tmp_path / "global" / "agents" / "worker.md"
    stale.write_text(
        stale.read_text(encoding="utf-8") + "\n<!-- old template -->\n",
        encoding="utf-8",
    )
    workspace_add_project(root, "frontend", "frontend")
    contract_install = contract / ".meta-flow" / "install.yaml"
    if not contract_install.is_file():
        contract_data = yaml.safe_load(
            (root / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
        )
        contract_data.update(
            {"project_dir": str(contract), "contract_dir": str(contract)}
        )
        contract_install.parent.mkdir(parents=True, exist_ok=True)
        contract_install.write_text(
            yaml.safe_dump(contract_data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    for target in (root, contract):
        install_path = target / ".meta-flow" / "install.yaml"
        if not install_path.is_file():
            continue
        data = yaml.safe_load(install_path.read_text(encoding="utf-8"))
        data["version"] = "0.0.0"
        data["rule_version"] = "0.0.0"
        data["tool_version"] = "0.0.0"
        install_path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    maintainer = _write_maintainer_install(root, contract, tool_version="0.0.0")
    frontend_install = root / "frontend" / ".meta-flow" / "install.yaml"
    frontend_data = yaml.safe_load(frontend_install.read_text(encoding="utf-8"))
    frontend_data["version"] = "0.0.0"
    frontend_data["rule_version"] = "0.0.0"
    frontend_data["tool_version"] = "0.0.0"
    frontend_install.write_text(
        yaml.safe_dump(frontend_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    result = verify.release_preflight(
        root, version="1.0.1", role="manager", source_dir=delivery
    )
    assert result["ok"] is False
    checks = {item["name"]: item for item in result["checks"]}
    # 通过项不得携带 fix（CLI 不再对通过项打印修复命令）。
    assert "fix" not in checks["release_consistency"]
    # The fixture also sets rule_version to 0.0.0, invalidating Skill bindings.
    assert "0.0.0" in checks["skill_validate"]["detail"]
    assert checks["skill_validate"]["ok"] is False
    assert "mf skill validate" in checks["skill_validate"]["fix"]
    # 失败项 fix 非空。
    for name in ("global_templates", "workspace_upgrade", "doctor", "role",
                 "external_authorization"):
        assert checks[name]["ok"] is False
        assert checks[name]["fix"]

    fixes = result["fixes"]
    joined = "\n".join(fixes)
    positions = [
        joined.index("mf dev install --yes"),
        joined.index("mf bootstrap --force"),
        joined.index("mf upgrade --project-dir"),
        joined.index("mf doctor"),
        joined.index("mf skill validate"),
        joined.index("已绑定的 Maintainer 会话"),
        joined.index("authorize-external"),
    ]
    assert positions == sorted(positions), fixes
    # upgrade 目标顺序：根 → contract → maintainer → 子项目。
    upgrade_fix = checks["workspace_upgrade"]["fix"]
    target_positions = [
        upgrade_fix.index(str(root)),
        upgrade_fix.index(str(contract)),
        upgrade_fix.index(str(maintainer)),
        upgrade_fix.index(str(root / "frontend")),
    ]
    assert target_positions == sorted(target_positions), upgrade_fix


def test_release_preflight_cli_success_prints_no_fix(env, tmp_path, monkeypatch, capsys):
    """A4：CLI 成功不打印任何“修复/修复顺序”。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    monkeypatch.setenv("MF_ROLE", "maintainer")
    monkeypatch.chdir(root)
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(root),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "修复:" not in out
    assert "修复顺序:" not in out


def test_release_preflight_cli_failure_prints_only_failed_fixes(
    env, tmp_path, monkeypatch, capsys
):
    """A4：失败时只打印失败项修复，通过项 fix 不打印。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    # 角色不匹配 + 缺授权：只打印这两类失败项修复。
    monkeypatch.setenv("MF_ROLE", "manager")
    monkeypatch.chdir(root)
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(root),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
            ]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "已绑定的 Maintainer 会话" in out
    assert "authorize-external" in out
    assert "修正 skill front matter" not in out


def test_release_preflight_reset_failed_record(env, tmp_path):
    """A3：--reset 只删除失败记录、写 ledger，不改变 manifest/tag。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    record = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert record["ok"] is False  # 缺外部授权 → 失败记录
    record_path = root / ".meta-flow" / "release-preflight" / "1.0.1.yaml"
    assert record_path.is_file()
    manifest_path = contract / "release" / "RELEASE-1.0.1.yaml"
    manifest_before = manifest_path.read_bytes()
    tag_before = subprocess.run(
        ["git", "-C", str(delivery), "rev-parse", "v1.0.1"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    result = verify.release_preflight_reset(
        root, version="1.0.1", reason="清除失败记录后重试", role="maintainer"
    )
    assert result["ok"] is True
    assert not record_path.exists()
    assert manifest_path.read_bytes() == manifest_before
    tag_after = subprocess.run(
        ["git", "-C", str(delivery), "rev-parse", "v1.0.1"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert tag_after == tag_before
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "release.preflight.reset" in ledger
    assert "清除失败记录后重试" in ledger

    # 无失败记录时拒绝，且 reason 必填。
    with pytest.raises(verify.VerifyError, match="没有 preflight 记录"):
        verify.release_preflight_reset(root, version="1.0.1", reason="再次重置")
    record_path.write_text(
        yaml.safe_dump({"schema": 1, "version": "1.0.1", "ok": False}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_preflight_reset(root, version="1.0.1", reason="  ")


def test_release_preflight_reset_rejects_passing_record(env, tmp_path):
    """A3：通过状态的记录不允许 reset（避免误删有效门禁证据）。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    assert result["ok"] is True, result["errors"]
    record_path = root / ".meta-flow" / "release-preflight" / "1.0.1.yaml"
    with pytest.raises(verify.VerifyError, match="通过状态"):
        verify.release_preflight_reset(root, version="1.0.1", reason="不应删除")
    assert record_path.is_file()


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"expires_at": "2000-01-01T00:00:00+00:00"}, "过期"),
        ({"tool_version": "0.0.0"}, "tool_version"),
        ({"manifest_digest": "sha256:deadbeef"}, "manifest 在 preflight 之后变更"),
    ],
)
def test_release_check_preflight_gate_states(env, tmp_path, overrides, needle):
    """R5：过期/tool_version 不一致/digest 漂移均 fail-closed。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    _write_preflight_record(contract, root, "1.0.1", **overrides)
    result = verify.release_check(
        root, version="1.0.1", source_dir=delivery, require_preflight=True
    )
    assert result["ok"] is False
    assert any(needle in error for error in result["errors"]), result["errors"]


def test_release_check_tag_missing_is_skipped(env, tmp_path):
    """R5：tag 未创建且未 --require-tag 时 SKIP，不影响版本一致性结果。"""
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _r2_delivery(tmp_path, "1.0.1")  # 不创建 tag
    verify.release_freeze(root, version="1.0.1")
    result = verify.release_check(root, version="1.0.1", source_dir=delivery)
    assert result["ok"] is True, result["errors"]
    tag_check = next(item for item in result["checks"] if item["name"] == "git_tag")
    assert tag_check["skipped"] is True
    assert "git_tag" in result["skipped"]

    forced = verify.release_check(
        root, version="1.0.1", source_dir=delivery, require_tag=True
    )
    assert forced["ok"] is False
    assert any("git_tag" in error for error in forced["errors"])


def test_release_api_preflight_default_boundary(env, tmp_path):
    """A2/R2：API require_preflight 默认 False；True/False 对照与文档边界。"""
    root, contract, delivery = _frozen_for_preflight(env, tmp_path)
    assert (
        inspect.signature(verify.release_check)
        .parameters["require_preflight"]
        .default
        is False
    )
    assert (
        inspect.signature(verify.release_freeze)
        .parameters["require_preflight"]
        .default
        is False
    )
    assert "不是防篡改安全边界" in (verify.release_check.__doc__ or "")
    assert "同一 OS 用户" in (verify.release_freeze.__doc__ or "")
    assert "R4" in (verify.release_freeze.__doc__ or "")

    # API 默认/显式 False：无记录可通过（内部语义，调用方负责门禁）。
    for kwargs in ({}, {"require_preflight": False}):
        result = verify.release_check(
            root, version="1.0.1", source_dir=delivery, **kwargs
        )
        assert result["ok"] is True, result["errors"]
        assert "release_preflight" not in {item["name"] for item in result["checks"]}

    # True：无记录拒绝。
    result = verify.release_check(
        root, version="1.0.1", source_dir=delivery, require_preflight=True
    )
    assert result["ok"] is False
    assert any("release_preflight" in error for error in result["errors"])

    # freeze API 对照：失败记录在默认 False 下不阻断，True 下拒绝。
    failed = _write_preflight_record(
        contract, root, "1.0.2", ok=False, errors=["测试失败"]
    )
    assert failed.is_file()
    assert verify.release_freeze(root, version="1.0.2")["version"] == "1.0.2"
    _write_preflight_record(contract, root, "1.0.3", ok=False, errors=["测试失败"])
    with pytest.raises(verify.VerifyError, match="preflight"):
        verify.release_freeze(root, version="1.0.3", require_preflight=True)

    # 文档边界与恢复步骤可回归检查。
    repo = Path(__file__).resolve().parents[1]
    upgrade_doc = (repo / "docs" / "UPGRADE-1.3.2.md").read_text(encoding="utf-8")
    manual_doc = (repo / "docs" / "USER-MANUAL-1.3.2-UPDATES.md").read_text(
        encoding="utf-8"
    )
    smoke_doc = (
        repo / "docs" / "templates" / "RELEASE-SMOKE-1.3.2.md"
    ).read_text(encoding="utf-8")
    for doc in (upgrade_doc, manual_doc):
        assert "不是防篡改安全边界" in doc
        assert "同一 OS 用户" in doc
        assert "release.preflight.reset" in doc
        assert "R4" in doc
    assert ".meta-flow/maintainer" in upgrade_doc
    assert "<根>/.meta-flow/maintainer" in smoke_doc


# --- MFP-0119：production 版本源配置与交付库目录解析 ---


def _production_delivery(
    tmp_path,
    version="1.0.1",
    *,
    source_rel="script/ptm_team/__init__.py",
    version_sources=None,
):
    """production 布局 fixture：source 在 script/ 下，delivery.yaml 显式配置。"""
    return _make_delivery(
        tmp_path / "ptm-team",
        version,
        source_rel=source_rel,
        version_sources=version_sources
        if version_sources is not None
        else {"pyproject": "pyproject.toml", "source": source_rel},
    )


def _checks_by_name(checks):
    return {item["name"]: item for item in checks}


def _register_subprojects(monkeypatch, entries):
    """模拟 workspace 注册表（workspace_add_project 要求已安装 worker）。"""
    monkeypatch.setattr(
        "meta_flow.workspace.registered_subprojects",
        lambda contract: [
            {"id": name, "path": str(path)} for name, path in entries
        ],
    )


def _write_delivery_task(
    contract,
    *,
    task_id="R1-P4-T900",
    project_dir=None,
    delivery="meta-flow",
    release_version="1.0.1",
):
    roadmap_id, phase = task_id.split("-")[:2]
    bundle = (
        contract
        / "roadmap"
        / roadmap_id
        / "phases"
        / phase
        / "tasks"
        / task_id.split("-")[-1]
    )
    bundle.mkdir(parents=True, exist_ok=True)
    data = {
        "id": task_id,
        "title": f"发布 {release_version}",
        "kind": "document",
        "status": "accepted",
        "roadmap": roadmap_id,
        "phase": phase,
        "delivery": delivery,
        "release_version": release_version,
        "next_owner": "manager",
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "发布完成"}],
    }
    if project_dir is not None:
        data["project_dir"] = str(project_dir)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return task_id


def test_version_sources_production_layout(tmp_path):
    """A1/A3：production 布局（source 在 script/）按配置路径校验。"""
    delivery = _production_delivery(tmp_path)
    checks = _checks_by_name(
        verify.delivery_version_checks(delivery, "1.0.1", require_tag=False)
    )
    assert checks["pyproject"]["ok"] is True
    assert checks["source_version"]["ok"] is True
    assert checks["source_version"]["path"].endswith(
        "script/ptm_team/__init__.py"
    )
    assert "src/meta_flow/__init__.py" not in checks["source_version"]["path"]


def test_version_sources_partial_config_uses_defaults(tmp_path):
    """A1：只配置 source 时 pyproject 仍用默认路径。"""
    delivery = _make_delivery(
        tmp_path / "partial",
        "1.0.1",
        source_rel="script/pkg/__init__.py",
        version_sources={"source": "script/pkg/__init__.py"},
    )
    checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
    assert checks["pyproject"]["path"].endswith("pyproject.toml")
    assert checks["pyproject"]["skipped"] is False
    assert checks["source_version"]["path"].endswith("script/pkg/__init__.py")
    assert all(item["ok"] for item in checks.values())


def test_version_sources_empty_mapping_uses_defaults(tmp_path):
    """A1：空映射 = 默认路径（不是关闭）。"""
    delivery = _make_delivery(
        tmp_path / "defaults", "1.0.1", version_sources={}
    )
    checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
    assert checks["source_version"]["path"].endswith("src/meta_flow/__init__.py")
    assert checks["pyproject"]["path"].endswith("pyproject.toml")
    assert checks["source_version"]["skipped"] is False


def test_version_sources_false_skips_checks(tmp_path):
    """A1：显式 false 关闭检查（SKIP 不算失败）。"""
    delivery = _make_delivery(
        tmp_path / "off",
        "1.0.1",
        version_sources={"pyproject": False, "source": False},
    )
    (delivery / "src" / "meta_flow" / "__init__.py").unlink()
    (delivery / "pyproject.toml").unlink()
    checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
    assert checks["pyproject"]["skipped"] is True
    assert checks["source_version"]["skipped"] is True
    assert checks["pyproject"]["ok"] is True
    assert checks["source_version"]["ok"] is True
    assert "声明关闭" in checks["source_version"]["detail"]


def test_version_sources_rejects_invalid_paths(tmp_path):
    """A1：绝对路径、.. 越界、非字符串（除 false）按配置错误失败。"""
    cases = [
        ("source", str(tmp_path / "evil.py"), "绝对路径"),
        ("source", "../evil.py", ".."),
        ("pyproject", 123, "相对路径字符串或 false"),
    ]
    for index, (key, value, marker) in enumerate(cases):
        delivery = _make_delivery(
            tmp_path / f"invalid-{index}",
            "1.0.1",
            version_sources={key: value},
        )
        checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
        name = "pyproject" if key == "pyproject" else "source_version"
        assert checks[name]["ok"] is False
        assert checks[name]["skipped"] is False
        assert marker in checks[name]["detail"]


def test_version_sources_non_mapping_fails(tmp_path):
    """A1：version_sources 必须是映射。"""
    delivery = _make_delivery(
        tmp_path / "non-mapping", "1.0.1", version_sources="script/x.py"
    )
    checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
    for name in ("pyproject", "source_version"):
        assert checks[name]["ok"] is False
        assert "必须是映射" in checks[name]["detail"]


def test_version_sources_missing_path_is_actionable(tmp_path):
    """A1：显式配置路径缺失时给出配置修复提示。"""
    delivery = _make_delivery(
        tmp_path / "missing",
        "1.0.1",
        version_sources={"source": "script/pkg/__init__.py"},
    )
    checks = _checks_by_name(verify.delivery_version_checks(delivery, "1.0.1"))
    assert checks["source_version"]["ok"] is False
    detail = checks["source_version"]["detail"]
    assert "version_sources.source" in detail
    assert "script/pkg/__init__.py" in detail
    assert "设为 false" in detail


def test_version_sources_tag_uses_configured_path(tmp_path):
    """A3：tag 内读取同一配置路径。"""
    delivery = _production_delivery(tmp_path)
    _git_init_with_commit(delivery)
    subprocess.run(
        ["git", "-C", str(delivery), "tag", "v1.0.1"], check=True
    )
    checks = _checks_by_name(
        verify.delivery_version_checks(delivery, "1.0.1", require_tag=True)
    )
    assert checks["git_tag_source_version"]["ok"] is True
    assert checks["git_tag_pyproject"]["ok"] is True


def test_version_sources_tag_missing_configured_path(tmp_path):
    """A3：tag 指向的提交缺少配置路径时失败且给出路径。"""
    delivery = _make_delivery(tmp_path / "tag-miss", "1.0.1")
    _git_init_with_commit(delivery)
    subprocess.run(
        ["git", "-C", str(delivery), "tag", "v1.0.1"], check=True
    )
    script = delivery / "script" / "pkg" / "__init__.py"
    script.parent.mkdir(parents=True)
    script.write_text('__version__ = "1.0.1"\n', encoding="utf-8")
    data = yaml.safe_load((delivery / "delivery.yaml").read_text(encoding="utf-8"))
    data["version_sources"] = {"source": "script/pkg/__init__.py"}
    (delivery / "delivery.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    checks = _checks_by_name(
        verify.delivery_version_checks(delivery, "1.0.1", require_tag=True)
    )
    assert checks["source_version"]["ok"] is True
    assert checks["git_tag_source_version"]["ok"] is False
    assert "script/pkg/__init__.py" in checks["git_tag_source_version"]["detail"]


def test_version_sources_tag_checks_skip_when_disabled(tmp_path):
    """A1/A3：关闭 source 时 tag 内源码检查同步 SKIP。"""
    delivery = _make_delivery(
        tmp_path / "tag-off",
        "1.0.1",
        version_sources={"pyproject": False, "source": False},
    )
    _git_init_with_commit(delivery)
    subprocess.run(
        ["git", "-C", str(delivery), "tag", "v1.0.1"], check=True
    )
    checks = _checks_by_name(
        verify.delivery_version_checks(delivery, "1.0.1", require_tag=True)
    )
    assert checks["git_tag_pyproject"]["skipped"] is True
    assert checks["git_tag_source_version"]["skipped"] is True
    assert checks["git_tag"]["ok"] is True


def test_resolve_source_dir_workspace_unique_candidate(env, tmp_path, monkeypatch):
    """A2：未传 --source-dir 时按 workspace 注册表唯一候选解析。"""
    _root, contract = env
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    _register_subprojects(monkeypatch, [("demo-delivery", delivery)])
    resolved = verify._resolve_source_dir(None, contract)
    assert resolved == delivery.resolve()


def test_resolve_source_dir_multiple_candidates_fail_closed(env, tmp_path, monkeypatch):
    """A2：多候选 fail-closed，列出候选并提示 --source-dir。"""
    _root, contract = env
    first = _make_delivery(tmp_path / "delivery-a", "1.0.1")
    second = _make_delivery(tmp_path / "delivery-b", "1.0.1")
    _register_subprojects(
        monkeypatch, [("delivery-a", first), ("delivery-b", second)]
    )
    with pytest.raises(verify.VerifyError, match="--source-dir") as excinfo:
        verify._resolve_source_dir(None, contract)
    message = str(excinfo.value)
    assert str(first.resolve()) in message
    assert str(second.resolve()) in message


def test_resolve_source_dir_cwd_candidate(env, tmp_path, monkeypatch):
    """A2：cwd 在候选内时使用 cwd。"""
    _root, contract = env
    first = _make_delivery(tmp_path / "delivery-a", "1.0.1")
    second = _make_delivery(tmp_path / "delivery-b", "1.0.1")
    _register_subprojects(
        monkeypatch, [("delivery-a", first), ("delivery-b", second)]
    )
    monkeypatch.chdir(second)
    assert verify._resolve_source_dir(None, contract) == second.resolve()


def test_resolve_source_dir_release_task_project_dir(env, tmp_path, monkeypatch):
    """A2：release task 的 project_dir 绑定优先于注册表。"""
    _root, contract = env
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    task_id = _write_delivery_task(contract, project_dir=delivery)
    resolved = verify._resolve_source_dir(
        None, contract, release_task=task_id, roadmap_id="R1"
    )
    assert resolved == delivery.resolve()

    other = _make_delivery(tmp_path / "delivery-other", "1.0.1")
    _register_subprojects(monkeypatch, [("delivery-other", other)])
    resolved = verify._resolve_source_dir(
        None, contract, release_task=task_id, roadmap_id="R1"
    )
    assert resolved == delivery.resolve()


def test_resolve_source_dir_release_task_delivery_matches_registry(
    env, tmp_path, monkeypatch
):
    """A2：release task 只写 delivery 时按注册表 id 匹配。"""
    _root, contract = env
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    _register_subprojects(monkeypatch, [("demo-delivery", delivery)])
    task_id = _write_delivery_task(
        contract, delivery="demo-delivery", project_dir=None
    )
    resolved = verify._resolve_source_dir(
        None, contract, release_task=task_id, roadmap_id="R1"
    )
    assert resolved == delivery.resolve()


def test_resolve_source_dir_legacy_sibling_fallback(env, tmp_path, monkeypatch):
    """A2：无可用注册候选时回退旧名称同级目录（老工作区兼容）。"""
    root, contract = env
    legacy = _make_delivery(root / "demo", "1.0.1")
    empty = tmp_path / "empty-cwd"
    empty.mkdir()
    monkeypatch.chdir(empty)
    assert verify._resolve_source_dir(None, contract) == legacy.resolve()


def test_release_check_uses_workspace_registry_when_source_omitted(
    env, tmp_path, monkeypatch
):
    """A2：release check 未传 --source-dir 时走 workspace 注册表。"""
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    verify.release_freeze(root, version="1.0.1", source_dir=delivery)
    _register_subprojects(monkeypatch, [("demo-delivery", delivery)])
    result = verify.release_check(root, version="1.0.1")
    assert result["ok"] is True, result["errors"]
    assert result["source_dir"] == str(delivery.resolve())


def test_release_check_uses_release_task_project_dir(env, tmp_path):
    """A2：freeze/check 按清单 release_task 的 project_dir 解析（无 --source-dir）。"""
    root, contract = env
    _set_stage(contract, phase="P4")
    delivery = _make_delivery(tmp_path / "delivery", "1.0.1")
    task_id = _write_delivery_task(contract, project_dir=delivery)
    frozen = verify.release_freeze(root, version="1.0.1", task=task_id)
    assert frozen["version"] == "1.0.1"
    result = verify.release_check(root, version="1.0.1")
    assert result["ok"] is True, result["errors"]
    assert result["source_dir"] == str(delivery.resolve())


def test_release_docs_cover_production_version_sources():
    """A5：README/UPGRADE/USER-MANUAL 更新覆盖配置、语义与错误示例。"""
    repo = Path(__file__).resolve().parents[1]
    upgrade = (repo / "docs" / "UPGRADE-1.3.2.md").read_text(encoding="utf-8")
    manual = (repo / "docs" / "USER-MANUAL-1.3.2-UPDATES.md").read_text(
        encoding="utf-8"
    )
    readme = (repo / "README.md").read_text(encoding="utf-8")
    combined = "\n".join((upgrade, manual, readme))
    for marker in (
        "version_sources",
        "pyproject",
        "source: false",
        "--source-dir",
        "绝对路径",
        "..",
    ):
        assert marker in combined
    for text in (upgrade, readme):
        assert "branch_override" not in text


def _write_plain_task(
    contract,
    *,
    task_id,
    status,
    kind="implement",
    release_version=None,
    owner="worker",
    executor="worker",
    pipeline=None,
):
    bundle = contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / f"T{task_id[-3:]}"
    bundle.mkdir(parents=True, exist_ok=True)
    data = {
        "id": task_id,
        "title": f"任务 {task_id}",
        "kind": kind,
        "status": status,
        "roadmap": "R2",
        "phase": "P3",
        "delivery": "meta-flow",
        "owner_role": owner,
        "executor_role": executor,
        "next_owner": "worker",
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "完成"}],
    }
    if release_version:
        data["release_version"] = release_version
    if pipeline is not None:
        data["pipeline"] = pipeline
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return task_id


def _pipeline_release_pipeline(
    *,
    stage="S3",
    stage_status="in_progress",
    s2_status="passed",
    s2_verdict="PASS",
    disabled=False,
):
    stages = [
        {
            "id": "S1",
            "kind": "prepare",
            "status": "passed",
            "allowed_paths": ["pyproject.toml"],
            "inherit_task_paths": True,
            "verdict": None,
        },
        {
            "id": "S2",
            "kind": "review",
            "status": s2_status,
            "allowed_paths": [],
            "inherit_task_paths": False,
            "verdict": s2_verdict,
        },
        {
            "id": "S3",
            "kind": "publish",
            "status": stage_status,
            "allowed_paths": ["pyproject.toml"],
            "inherit_task_paths": True,
            "verdict": None,
            "lease": (
                {"session_id": "maintainer-session"}
                if stage_status == "in_progress"
                else None
            ),
        },
        {
            "id": "S4",
            "kind": "smoke",
            "status": "planned",
            "allowed_paths": ["pyproject.toml"],
            "inherit_task_paths": True,
            "verdict": None,
        },
        {
            "id": "S5",
            "kind": "final-review",
            "status": "planned",
            "allowed_paths": [],
            "inherit_task_paths": False,
            "verdict": None,
        },
    ]
    pipeline = {
        "template": "release",
        "current_stage": stage,
        "stages": stages,
        "rounds": [],
    }
    if disabled:
        pipeline["disabled"] = True
    return pipeline


def _write_pipeline_release_task(
    contract, *, status="in_progress", pipeline=None, task_id="R2-P3-T900"
):
    return _write_plain_task(
        contract,
        task_id=task_id,
        status=status,
        kind="document",
        release_version="1.2.0",
        pipeline=pipeline or _pipeline_release_pipeline(),
    )


def test_release_pipeline_s3_publish_allows_freeze(env):
    """A1/0140：pipeline:release S3 publish in_progress + S2 PASS 可 freeze。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_pipeline_release_task(contract)
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    assert result["release_task"] == "R2-P3-T900"
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["release_task"] == "R2-P3-T900"
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert '"release_task": "R2-P3-T900"' in ledger


@pytest.mark.parametrize(
    "pipeline",
    [
        _pipeline_release_pipeline(stage="S1", stage_status="in_progress"),
        _pipeline_release_pipeline(stage="S4", stage_status="in_progress"),
        _pipeline_release_pipeline(stage="S5", stage_status="in_progress"),
        _pipeline_release_pipeline(stage="S3", stage_status="planned"),
        _pipeline_release_pipeline(s2_status="submitted", s2_verdict=None),
        _pipeline_release_pipeline(s2_status="passed", s2_verdict="NEEDS_REWORK"),
        _pipeline_release_pipeline(disabled=True),
    ],
)
def test_release_pipeline_wrong_windows_rejected(env, pipeline):
    """A1/0140 负向：非 S3 publish / S2 未 PASS / disabled 回退 in_progress 拒绝。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_pipeline_release_task(contract, pipeline=pipeline)
    with pytest.raises(verify.VerifyError, match="合法窗口"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")


def test_release_pipeline_legacy_in_progress_rejected(env):
    """A1/0140：legacy（无 pipeline）仍只认 accepted|submitted。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="in_progress")
    with pytest.raises(verify.VerifyError, match="合法窗口"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")


def test_release_pipeline_disabled_accepted_falls_back(env):
    """A1/U8：失败回退同卡 legacy（disabled=true）后 accepted/submitted 仍可发布。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_pipeline_release_task(
        contract,
        status="accepted",
        pipeline=_pipeline_release_pipeline(disabled=True),
    )
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    assert result["release_task"] == "R2-P3-T900"


def test_release_aggregate_gate_relaxes_cards(env):
    """A3/0141：聚合门只严格发布相关卡；其他/管理 draft 卡放宽且可审计。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted")
    _write_plain_task(contract, task_id="R2-P3-T901", status="draft")
    _write_plain_task(
        contract,
        task_id="R2-P3-T902",
        status="draft",
        kind="review",
        owner="manager",
        executor="manager",
    )
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    relaxed = {item["task"] for item in manifest["gate_relaxed"]}
    assert {"R2-P3-T901", "R2-P3-T902"} <= relaxed
    assert any("聚合门放宽" in item for item in manifest["warnings"])
    assert result["release_task"] == "R2-P3-T900"
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "release.gate.relaxed" in ledger


@pytest.mark.parametrize(
    "status", ["ready", "blocked", "in_progress", "rework", "submitted"]
)
def test_release_aggregate_gate_strict_for_unversioned_tasks(env, status):
    """A3/A5 INV-6 负向：无 release_version 的同 roadmap 未完成任务保持严格。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted")
    _write_plain_task(contract, task_id="R2-P3-T901", status=status)
    with pytest.raises(verify.VerifyError, match="发布相关任务未验收"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    assert not (contract / "release" / "RELEASE-1.2.0.yaml").exists()


def test_release_aggregate_gate_relaxes_other_version_card(env):
    """A3/A5：其他版本卡（release_version 非空且 != 目标）放宽且可审计。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted")
    _write_plain_task(
        contract,
        task_id="R2-P3-T901",
        status="ready",
        kind="document",
        release_version="1.1.0",
    )
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    relaxed = {item["task"]: item for item in manifest["gate_relaxed"]}
    assert relaxed["R2-P3-T901"]["reason"] == "other_version"
    assert manifest["tasks"]["unfinished"] == []
    assert result["release_task"] == "R2-P3-T900"
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "release.gate.relaxed" in ledger


def test_release_aggregate_gate_relaxes_manager_card(env):
    """A3/A5：管理卡（MANAGER_CARD_KINDS 且 manager 执行）放宽且可审计。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted")
    _write_plain_task(
        contract,
        task_id="R2-P3-T902",
        status="submitted",
        kind="verify",
        owner="manager",
        executor="manager",
    )
    verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    relaxed = {item["task"]: item for item in manifest["gate_relaxed"]}
    assert relaxed["R2-P3-T902"]["reason"] == "manager_card"
    assert manifest["tasks"]["unfinished"] == []


def test_release_single_card_rejects_duplicate_release_task(env):
    """A3/0141：同版本未取消的重复发布卡拒绝；superseded 放宽并可审计。"""
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted", task_id="R2-P3-T900")
    _write_plain_task(
        contract,
        task_id="R2-P3-T901",
        status="submitted",
        kind="document",
        release_version="1.2.0",
    )
    with pytest.raises(verify.VerifyError, match="发布单卡"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    path = (
        contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / "T901" / "TASK.yaml"
    )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["superseded"] = True
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(verify.VerifyError, match="替代待核实"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T900", force=True)
    path.with_name("SUPERSEDED.md").write_text(
        "superseded_by: R2-P3-T900\nbasis: CHG-0008\n", encoding="utf-8"
    )
    decision = contract / "requirements" / "changes" / "CHG-0008.md"
    decision.parent.mkdir(parents=True, exist_ok=True)
    decision.write_text("R2-P3-T901 → R2-P3-T900\n", encoding="utf-8")
    with pytest.raises(verify.VerifyError, match="已替代"):
        verify.release_freeze(root, version="1.2.0", task="R2-P3-T901", force=True)
    result = verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    assert result["release_task"] == "R2-P3-T900"


def test_release_preflight_single_release_authorization(env, tmp_path):
    """A3/0141：一次 release scope 授权覆盖 freeze/tag/push（可审计回执）。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    roles.authorize_external("release", "一次 release 授权", cwd=root, tty=True)
    result = verify.release_preflight(
        root, version="1.0.1", role="maintainer", source_dir=delivery
    )
    auth = _preflight_check(result, "external_authorization")
    assert auth["ok"] is True, auth
    assert auth["extra"]["scope"] == "release"
    record = yaml.safe_load(
        (root / ".meta-flow" / "release-preflight" / "1.0.1.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert record["authorization"]["actions"] == [
        "freeze",
        "tag",
        "push",
        "install-smoke",
        "upgrade",
    ]
    assert _preflight_check(result, "push_guard")["ok"] is True, _preflight_check(
        result, "push_guard"
    )



def test_freeze_plan_has_no_side_effects_and_scopes_ordinary_r5_tasks(env, monkeypatch):
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract, status="submitted")
    from meta_flow import task_links

    row = dict(id="R2-P3-T901", source="r5", status="submitted", target_version=None)
    monkeypatch.setattr(task_links, "task_links", lambda *_: {row["id"]: row})
    opts = dict(version="1.2.0", task="R2-P3-T900", dry_run=True)

    def snapshot():
        return {p: p.read_bytes() for p in contract.rglob("*") if p.is_file()}

    before = snapshot()
    blocked = verify.release_freeze(root, **opts)
    assert not blocked["ok"] and blocked["unfinished"] == [row["id"]]
    row["target_version"] = "1.2.0"
    assert not verify.release_freeze(root, **opts)["ok"]
    row["target_version"] = "1.2.1"
    preview = verify.release_freeze(root, **opts)
    assert preview["ok"] and not preview["unfinished"]
    assert next(t for t in preview["tasks"] if t["id"] == row["id"])["reason"] == "other_version"
    assert snapshot() == before
    verify.release_freeze(root, version="1.2.0", task="R2-P3-T900")
    record = yaml.safe_load((contract / "release/RELEASE-1.2.0.yaml").read_text())
    assert record["gate_relaxed"][0]["reason"] == "other_version"


def test_requirement_scope_preview_matches_frozen_manifest(env, monkeypatch):
    from meta_flow import req, task_links

    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    opts = dict(version="1.2.0", task="R2-P3-T900")
    old = dict(id="REQ-0001", title="first", priority="must", status="accepted", roadmap="R2")
    current = dict(old, id="REQ-0002", status="implemented")
    future = dict(old, id="REQ-0003", status="in_design", target_version="R2/1.2.1",
                  linked_tasks=["R2-P3-T901"])
    path = contract / "requirements/REQUIREMENTS.yaml"
    requirements = [old, current, future]
    path.write_text(yaml.safe_dump({"requirements": requirements}))
    directory = contract / "release"
    directory.mkdir(exist_ok=True)
    prior = directory / "RELEASE-1.1.0.yaml"
    prior.write_text(yaml.safe_dump(dict(
        project_version="1.1.0", roadmap="R2", status="published", published=True,
        requirements=[old],
    )))
    tasks = {
        "R2-P3-T901": dict(id="R2-P3-T901", source="r5", target_version="1.2.1",
                           status="submitted", inputs={"requirements": []}),
        "R2-P3-T902": dict(id="R2-P3-T902", source="r5", target_version="1.2.0",
                           status="accepted", inputs={"requirements": [current["id"]]}),
    }
    monkeypatch.setattr(task_links, "task_links", lambda *_: tasks)
    assert req.trace_requirement(contract, future["id"])["tasks"][0]["id"] == "R2-P3-T901"
    assert not tasks["R2-P3-T901"]["inputs"]["requirements"]
    before = prior.read_bytes(), path.read_bytes()
    plan = verify.release_freeze(root, dry_run=True, **opts)
    assert plan["blocking_requirements"] == [current["id"]]
    assert [r["reason"] for r in plan["requirement_scope"]] == [
        "already_published", "current_version", "future_version",
    ]
    assert (prior.read_bytes(), path.read_bytes()) == before
    with pytest.raises(verify.VerifyError, match="1 个需求"):
        verify.release_freeze(root, **opts)
    assert not (directory / "RELEASE-1.2.0.yaml").exists()

    current["status"] = "verified"
    path.write_text(yaml.safe_dump({"requirements": requirements}))
    preview = verify.release_freeze(root, dry_run=True, **opts)
    assert preview["ok"]
    verify.release_freeze(root, **opts)
    frozen = yaml.safe_load((directory / "RELEASE-1.2.0.yaml").read_text())
    assert frozen["requirement_scope"] == preview["requirement_scope"]
    assert [r["id"] for r in frozen["requirements"]] == [current["id"]]
    assert frozen["requirements"][0]["sha256"] == verify._requirement_digest(current)
    assert prior.read_bytes() == before[0]


@pytest.mark.parametrize(("target", "versions", "expected"), [
    (None, [], "unresolved"),
    ("R3/1.2.1", [], "unresolved"),
    ("invalid", [], "unresolved"),
    ("1.1.0", [], "unresolved"),
    ("1.2.1", [], "future_version"),
    (None, ["1.2.1"], "future_version"),
    ("1.2.1", [None], "unresolved"),
    ("1.2.1", ["1.2.2"], "unresolved"),
    ("1.2.1", ["1.2.0"], "current_version"),
    (None, ["1.2.0", "1.2.1"], "current_version"),
])
def test_requirement_scope_ambiguous_and_current_stay_strict(target, versions, expected):
    item = dict(id="REQ-0001", roadmap="R2", status="accepted")
    if target is not None:
        item["target_version"] = target
    tasks = [dict(id=f"R2-P3-T{i}", release_version=v, status="accepted",
                  inputs={"requirements": [item["id"]]}) for i, v in enumerate(versions)]
    row, = verify._requirement_scope([item], tasks, [], "R2", "1.2.0")
    assert row["reason"] == expected
    assert row["included"] == (expected != "future_version")
    item["linked_tasks"] = ["R2-P3-T999"]
    assert verify._requirement_scope([item], tasks, [], "R2", "1.2.0")[0]["included"]


def test_requirement_scope_publication_requires_unchanged_snapshot():
    item = dict(id="REQ-0001", roadmap="R2", status="accepted", title="title", priority="must")
    snapshot = dict(item, sha256=verify._requirement_digest(item))
    data = dict(published=True, status="published", requirements=[snapshot])
    entry = dict(data=data, version="1.2.0", manifest="RELEASE-1.2.0.yaml")

    def included(req, tasks=()):
        return verify._requirement_scope([req], tasks, [entry], "R2", "1.2.1")[0]["included"]

    assert not included(item)
    assert included(dict(item, description="new work"))
    assert included(dict(item, status="in_design"))
    task = dict(id="R2-P4-T001", inputs={"requirements": [item["id"]]}, status="accepted")
    assert included(item, [task])
    assert included(item, [dict(task, release_version="1.2.1")])
    data.update(published=False, status="frozen")
    assert included(item)
    data.update(published=True, status="published")
    entry.update(version="1.2.0-rc1", manifest="RELEASE-1.2.0-rc1.yaml")
    assert included(item)


def test_freeze_early_preflight_recovery_preserves_check_gate(env):
    root, contract = env
    _setup_r2(root, contract)
    _write_release_task(contract)
    opts = dict(version="1.2.0", task="R2-P3-T900", require_preflight=True)
    assert not verify.release_preflight(root, version="1.2.0", role="manager")["ok"]
    record = verify.preflight_record_path(contract, "1.2.0")
    before = record.read_bytes()
    plan = verify.release_freeze(root, dry_run=True, **opts)
    assert not plan["ok"]
    assert "preflight --reset --version 1.2.0 --reason" in plan["errors"][0]
    assert record.read_bytes() == before
    record.write_text("[invalid")
    with pytest.raises(verify.VerifyError, match="--reset"):
        verify.release_freeze(root, **opts)
    verify.release_preflight_reset(root, version="1.2.0", reason="wrong order", role="maintainer")
    assert verify.release_freeze(root, dry_run=True, **opts)["ok"]
    verify.release_freeze(root, **opts)
    assert verify._preflight_gate_error(contract, "1.2.0")
    assert "release.preflight.reset" in (contract / "state/ledger.ndjson").read_text()
