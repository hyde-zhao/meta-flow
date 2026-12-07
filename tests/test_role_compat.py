"""SP-01 ROLE-A1（N7）：旧安装缺 project_kind 推导/warning，不绕过跨项目拒绝。"""

from __future__ import annotations

import hashlib
import json

import pytest
import yaml

from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    other = tmp_path / "other"
    other.mkdir()
    install_root(other)
    workspace_init(other, "Other")
    return {"root": root, "other": other, "tmp": tmp_path}


def _drop_project_kind(root):
    for relative in (".meta-flow/install.yaml", ".meta-flow/workspace.yaml"):
        path = root / relative
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.pop("project_kind", None)
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )


def test_legacy_install_warning(env, monkeypatch, capsys):
    """N7：legacy install.yaml 缺 project_kind → warning + 推导，不阻断角色查询。"""
    root = env["root"]
    _drop_project_kind(root)
    capsys.readouterr()
    code = main(["role", "--path", str(root), "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    data = json.loads(captured.out)
    assert data["project_id"] == "demo"
    assert data["project_kind"] == "production"
    assert any("缺少 project_kind" in item for item in data["warnings"]), data


def test_legacy_identity_does_not_bypass_cross_project_denial(env, monkeypatch, capsys):
    """N7：缺 project_kind 的推导不得绕过跨项目拒绝（锚点身份仍校验）。"""
    root, _other = env["root"], env["other"]
    _drop_project_kind(root)
    sid = "s-legacy-cross"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    anchor_dir = root / ".meta-flow" / "session-roles"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]
    (anchor_dir / f"{digest}.yaml").write_text(
        "schema: 2\n"
        "role: manager\n"
        f"root: {root}\n"
        f"cwd: {root}\n"
        f"workspace_root: {root}\n"
        "source: session-start\n"
        f"session_id: {sid}\n"
        "project_id: other\n"
        "project_kind: production\n"
        "install_scope: project-root\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code = main(["role", "--path", str(root), "--json"])
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "project mismatch" in captured.err, captured.err


def test_legacy_anchor_missing_kind_derived_with_warning(env, monkeypatch, capsys):
    """N7/R01/R03（BUG-0022 F1）：旧锚点缺 project_kind → 推导 + warning。"""
    root = env["root"]
    sid = "s-legacy-anchor-identity"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    anchor_dir = root / ".meta-flow" / "session-roles"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]
    (anchor_dir / f"{digest}.yaml").write_text(
        "schema: 2\n"
        "role: manager\n"
        f"root: {root}\n"
        f"cwd: {root}\n"
        f"workspace_root: {root}\n"
        "source: session-start\n"
        f"session_id: {sid}\n"
        "project_id: demo\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code = main(["role", "--path", str(root), "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    data = json.loads(captured.out)
    assert data["project_id"] == "demo"
    assert data["project_kind"] == "production"
    assert data["install_scope"] == "project-root"
    assert any("缺少 project_kind" in item for item in data["warnings"]), data


def test_install_maintainer_bootstrap_and_backfill(env, monkeypatch, capsys):
    """ROLE-A4：未接入项目安装 maintainer 先创建 <root>/.meta-flow/maintainer；
    project_id=pending，workspace init 回填，doctor 不再 pending warning。"""
    from meta_flow.workspace import doctor_warnings

    root = env["tmp"] / "boot"
    root.mkdir()
    capsys.readouterr()
    assert (
        main(
            [
                "install",
                "claude",
                "--agent",
                "maintainer",
                "--project-dir",
                str(root),
            ]
        )
        == 0
    )
    install_dir = root / ".meta-flow" / "maintainer"
    manifest_path = install_dir / ".meta-flow" / "install.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["role"] == "maintainer"
    assert manifest["project_id"] == "pending"
    assert manifest["project_kind"] == "pending"
    assert manifest["install_scope"] == "maintainer-standalone"
    assert (install_dir / ".claude" / "agents" / "maintainer.md").is_file()
    # ROLE-R17/A5（BUG-0022 F2）：maintainer tools 含 AskUserQuestion
    maintainer_agent = (install_dir / ".claude" / "agents" / "maintainer.md").read_text(
        encoding="utf-8"
    )
    assert "AskUserQuestion" in maintainer_agent.split("---", 2)[1]

    capsys.readouterr()
    assert (
        main(
            [
                "workspace",
                "init",
                "--project-dir",
                str(root),
                "--name",
                "Boot",
            ]
        )
        == 0
    )
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["project_id"] == "boot"
    assert manifest["project_kind"] == "production"
    warnings = doctor_warnings(root)
    assert not any("pending" in item for item in warnings), warnings


def test_next_owner_maintainer_supported(env, monkeypatch, capsys):
    """ROLE-R12：maintainer 是合法 next_owner；非法值 validate 拒绝。"""
    root = env["root"]
    from meta_flow.task import create_task, load_task, validate_task

    result = create_task(
        root,
        "维护任务",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )
    path, data = load_task(root, result["task"])
    data["next_owner"] = "maintainer"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert validate_task(root, result["task"])["ok"] is True
    data["next_owner"] = "ghost"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    validation = validate_task(root, result["task"])
    assert validation["ok"] is False
    assert any("next_owner 非法" in item for item in validation["errors"])
