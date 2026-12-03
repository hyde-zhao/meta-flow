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

import json
import re
import subprocess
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
) -> Path:
    """构造交付库版本元数据（模拟 meta-flow 布局）。"""
    src = path / "src" / "meta_flow"
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text(
        f'__version__ = "{source_version or version}"\n', encoding="utf-8"
    )
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "meta-flow"\nversion = "{pyproject or version}"\n',
        encoding="utf-8",
    )
    (path / "delivery.yaml").write_text(
        yaml.safe_dump(
            {"id": "meta-flow", "version": delivery_version or version},
            sort_keys=False,
        ),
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
    """A4：安装后 install.yaml 的 tool_version 与源码版本一致。"""
    root, _contract = env
    manifest = yaml.safe_load((root / ".meta-flow" / "install.yaml").read_text(encoding="utf-8"))
    assert manifest["tool_version"] == __version__


def test_upgrade_syncs_tool_version(env):
    """A4：升级后 install.yaml 的 tool_version 重新同步到当前源码版本。"""
    root, _contract = env
    path = root / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["tool_version"] = "0.0.0"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    upgrade_project(root)
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert manifest["tool_version"] == __version__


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
    """N1：manager/worker 锚点执行 preflight 拒绝并给出 mf role --as maintainer。"""
    root, _contract, delivery = _frozen_for_preflight(env, tmp_path)
    _authorize_release(root)
    result = verify.release_preflight(
        root, version="1.0.1", role="manager", source_dir=delivery
    )
    assert result["ok"] is False
    role_check = _preflight_check(result, "role")
    assert role_check["ok"] is False
    assert "mf role --as maintainer" in role_check["fix"]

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
        assert "mf role --as maintainer" in captured.out, captured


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

