"""maintainer 独立安装目录（MFP-0072 A4）测试。"""

from __future__ import annotations

import json
import venv

import pytest
from host_session import start_session

from meta_flow.global_store import bootstrap
from meta_flow.install import InstallError, install_root, load_install_manifest
from meta_flow.roles import read_anchor
from meta_flow.workspace import detect_role


@pytest.fixture()
def mf_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    workspace = tmp_path / "workspace"
    (workspace / ".meta-flow").mkdir(parents=True)
    contract = workspace / "demo-contract"
    contract.mkdir()
    (workspace / ".meta-flow" / "workspace.yaml").write_text(
        "schema: 1\ncontract_dir: demo-contract\n", encoding="utf-8"
    )
    install_dir = workspace / ".meta-flow" / "maintainer"
    return {
        "home": home,
        "workspace": workspace,
        "contract": contract,
        "install_dir": install_dir,
        "tmp": tmp_path,
    }


def test_tool_maintainer_local_commands_and_event_identity(mf_env, monkeypatch):
    from unittest.mock import Mock

    from meta_flow import codex, roles

    ws = mf_env["workspace"]
    root = mf_env["install_dir"]
    with (ws / ".meta-flow/workspace.yaml").open("a") as stream:
        stream.write("project_id: meta-flow\nproject_kind: meta-flow\n")
    install_root(root, agent="maintainer", workspace_root=ws, contract_dir=mf_env["contract"])
    start_session(root, session_id="local")
    spy = Mock(wraps=roles.read_anchor)
    monkeypatch.setattr(roles, "read_anchor", spy)

    def run(command, sid="local", tool="Bash"):
        spy.reset_mock()
        result = codex.pretool(dict(cwd=str(root), session_id=sid, tool_name=tool,
                                     tool_input={"command": command}))
        assert spy.call_count == 1
        return result

    for command in ("git tag -l", "git remote -v", "uv tool list", "echo ok | tee",
                    "mf install codex --dry-run", "mf bootstrap"):
        assert run(command) is None, command
    assert run("mf bug add --title 'git push origin main && curl https://example.invalid'") is None
    assert run("mf --help | head && mf task --help") is None
    sandbox = root / "evidence/test-env"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(sandbox)
    wheel = root / "evidence/demo.whl"
    wheel.touch()
    install = "uv pip install --offline --python evidence/test-env/bin/python evidence/demo.whl"
    assert run(install) is None
    for invalid in (
        install.replace("--offline ", ""), install.replace("evidence/test-env", "/usr"),
        install.replace("demo.whl", "unknown.whl"), install + " --system",
        install + " && git push", "env " + install, install + " --target /tmp",
    ):
        assert run(invalid), invalid
    (sandbox / "pyvenv.cfg").write_text("include-system-site-packages = true\n")
    assert run(install)
    for suffix in ("", " 2>&1", " >&2", " > help.txt", " 2> help.txt"):
        assert run("mf hook session-start --help" + suffix) is None
    assert run("mf hook session-start --help > ../external-authorizations.yaml")
    assert run("mf hook session-start 2>&1")
    for action in ("install --yes", "clone", "update"):
        assert run("mf dev " + action)
        assert run("mf dev " + action.split()[0] + " --help") is None
    for command in ("echo $(git push)", "echo `uv publish`", 'echo "$(curl example.invalid)"',
                    "echo $(bash -c 'git pull')"):
        assert run(command), command
    assert run("echo '$(git push)'") is None
    source = ws / "tool/src/meta_flow/big.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("x" * 300000)
    (ws / "tool/pyproject.toml").touch()
    with (ws / ".meta-flow/workspace.yaml").open("a") as stream:
        stream.write("subprojects:\n- id: meta-flow\n  path: tool\n")
    read = dict(tool_name="Read", cwd=str(root), session_id="local",
                tool_input={"file_path": str(source)})
    assert codex.guard.pretool_decision(read) is None
    other = ws / "other.txt"
    other.write_text("x" * 300000)
    read["tool_input"]["file_path"] = str(other)
    assert "offset" in str(codex.guard.pretool_decision(read))
    read["tool_input"]["limit"] = 30
    assert codex.guard.pretool_decision(read) is None
    for command in ("uv tool install --help", "uv pip install -h", "pip install --help",
                    "uv pip install --offline --dry-run ./dist/example.whl"):
        assert run(command) is None, command
    for command in ("uv tool install example", "uv pip install --offline ./dist/example.whl",
                    "uv pip install --dry-run example", "uv tool install --help && git push",
                    "uv pip install --offline --dry-run ./dist/example.whl && uv tool install x",
                    "twine upload dist/*", "python -m twine upload dist/*", "uv publish"):
        assert run(command), command
    assert run("git tag -l && git push origin main")
    assert run("cat <<'EOF'\ngit push origin main\nEOF") is None
    assert run("cat <<'EOF'\ntext\nEOF\ngit push origin main")
    assert run("mf install codex && curl https://example.invalid")
    sample = "pwd\ncat > \"tests/example.py\" <<'DATA'\ngit push origin main\nDATA"
    assert run(sample) is None
    assert run(sample + "\ngit push origin main")
    assert run("python -m pytest tests") is None
    assert run('cd "$BUILD_DIR" && python -m pytest tests') is None
    assert run('cd "$BUILD_DIR" && git push origin main')
    for relative in (
        "src/meta_flow/cli.py", "src/meta_flow/guard.py", "src/meta_flow/runtime_r5.py",
        "src/meta_flow/authority/local_control.py", "src/meta_flow/install.py",
        "templates/CLAUDE.md", "tests/example.py", "improvements/MFP-0001.yaml",
    ):
        target = ws / "tool" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        patch = f"*** Begin Patch\n*** Add File: {target}\n+git push example\n*** End Patch"
        assert run(patch, tool="apply_patch") is None
        assert run(f"cat > {target} <<'END'\ngit push example\nEND") is None
        target.write_text("git push example\n")
    assert run("git status", "missing")
    assert run("*** Begin Patch\n*** Add File: a\n+x\n*** Add File: b\n+y\n*** End Patch",
               tool="apply_patch") is None


def test_dev_cli_authorization_before_side_effects(mf_env, monkeypatch):
    from unittest.mock import Mock

    from meta_flow import cli, roles

    root = mf_env["workspace"]
    monkeypatch.chdir(root)
    monkeypatch.setenv("MF_ROLE", "maintainer")
    for command, grant in (("clone", "git clone"), ("update", "git pull"), ("install", "install")):
        operation = Mock(return_value=root)
        monkeypatch.setattr(cli, "dev_" + command, operation)
        argv = ["dev", command] + (["--yes"] if command == "install" else [])
        assert cli.main(argv) == 3
        operation.assert_not_called()
        roles.authorize_external(grant, "isolated test", cwd=root, tty=True)
        assert cli.main(argv) == 0
        operation.assert_called_once()


def test_install_maintainer_into_meta_flow_dir(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    contract = mf_env["contract"]
    result = install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=contract,
    )

    assert result["role"] == "maintainer"
    assert result["agents"] == ["manager", "maintainer", "reviewer"]
    assert (install_dir / ".claude" / "agents" / "maintainer.md").is_file()
    assert (install_dir / ".claude" / "agents" / "manager.md").is_file()
    assert (install_dir / "CLAUDE.md").is_file()
    assert "meta-flow:maintainer:start" in (install_dir / "CLAUDE.md").read_text(
        encoding="utf-8"
    )

    settings = json.loads(
        (install_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "maintainer"

    manifest = load_install_manifest(install_dir)
    assert manifest["role"] == "maintainer"
    assert manifest["workspace_root"] == str(ws.resolve())
    assert manifest["contract_dir"] == str(contract.resolve())
    assert manifest["claude"]["managed_role"] == "maintainer"
    # maintainer 安装位于 .meta-flow 下，不应写 .gitignore / README
    assert not (install_dir / ".gitignore").exists()
    assert not (install_dir / "README.md").exists()


def test_detect_role_in_maintainer_install_dir(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=mf_env["contract"],
    )
    role, root = detect_role(install_dir)
    assert role == "maintainer"
    assert root == install_dir.resolve()
    # 工作区根仍推导为 manager，不回归
    assert detect_role(ws) == ("manager", ws.resolve())


def test_session_start_writes_maintainer_anchor(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=mf_env["contract"],
    )
    start_session(install_dir, session_id="mfp-0072-test-session")
    anchor = read_anchor(install_dir, "mfp-0072-test-session")
    assert anchor is not None
    assert anchor["role"] == "maintainer"
    assert anchor["source"] == "session-start"
    assert anchor["workspace_root"] == str(ws.resolve())
    assert anchor["contract_dir"] == str(mf_env["contract"].resolve())


def test_maintainer_install_rejects_init_contract(mf_env):
    with pytest.raises(InstallError):
        install_root(
            mf_env["install_dir"],
            agent="maintainer",
            init_contract=True,
            workspace_root=mf_env["workspace"],
        )


def test_manager_install_unaffected(mf_env):
    project = mf_env["tmp"] / "manager-root"
    project.mkdir()
    result = install_root(project)
    assert result["role"] == "manager"
    manifest = load_install_manifest(project)
    assert manifest["role"] == "manager"
    assert manifest["claude"]["managed_role"] == "manager"
    settings = json.loads(
        (project / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "manager"



def test_upgrade_maintainer_uses_maintainer_claude(mf_env, monkeypatch, capsys):
    """N3：maintainer 独立安装目录 upgrade 不再渲染 worker 模板（MFP-0111）。

    R3-P4-T054：该 mf_env 未接入项目身份，按 project_kind=pending 渲染占位
    模板；不得把 worker 模板写入 maintainer 受管块。
    """
    import hashlib

    from meta_flow import templates
    from meta_flow.cli import main
    from meta_flow.install import _managed_block, upgrade_project

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    # 模拟旧版错误渲染：受管块被写成 worker 模板内容
    (install_dir / "CLAUDE.md").write_text(
        _managed_block("maintainer", templates.WORKER_CLAUDE), encoding="utf-8"
    )

    plan = upgrade_project(install_dir, dry_run=True)["plan"]
    expected = "sha256:" + hashlib.sha256(
        templates.MAINTAINER_PENDING_CLAUDE.encode("utf-8")
    ).hexdigest()
    worker_digest = "sha256:" + hashlib.sha256(
        templates.WORKER_CLAUDE.encode("utf-8")
    ).hexdigest()
    assert plan["claude"]["managed_role"] == "maintainer"
    assert plan["claude"]["digest"] == expected
    assert plan["claude"]["digest"] != worker_digest
    assert plan["maintainer"]["template"] == "maintainer-pending"
    assert plan["maintainer"]["identity_status"] == "pending"
    monkeypatch.chdir(install_dir)
    assert (
        main(["upgrade", "--project-dir", str(install_dir), "--dry-run"]) == 0
    )
    output = capsys.readouterr().out
    assert '"managed_role": "maintainer"' in output
    assert (install_dir / "CLAUDE.md").read_text(
        encoding="utf-8"
    ) == _managed_block("maintainer", templates.WORKER_CLAUDE)

    upgrade_project(install_dir)

    text = (install_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert text == _managed_block("maintainer", templates.MAINTAINER_PENDING_CLAUDE)
    assert templates.WORKER_CLAUDE.rstrip() not in text
    settings = json.loads(
        (install_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "maintainer"


def test_maintainer_bootstrap_does_not_override_manager(mf_env, monkeypatch):
    """A3：未接入项目 bootstrap maintainer 不覆盖已有 manager 根安装。"""
    from meta_flow.cli import main
    from meta_flow.workspace import doctor_warnings

    ws_root = mf_env["tmp"] / "boot-root"
    ws_root.mkdir()
    install_root(ws_root)
    monkeypatch.chdir(ws_root)
    manager_manifest_before = (
        ws_root / ".meta-flow" / "install.yaml"
    ).read_text(encoding="utf-8")
    manager_claude_before = (ws_root / "CLAUDE.md").read_text(encoding="utf-8")
    settings_before = (ws_root / ".claude" / "settings.json").read_text(
        encoding="utf-8"
    )
    assert (
        main(
            [
                "inst" "all",
                "claude",
                "--agent",
                "maintainer",
                "--project-dir",
                str(ws_root),
            ]
        )
        == 0
    )
    assert (
        ws_root / ".meta-flow" / "install.yaml"
    ).read_text(encoding="utf-8") == manager_manifest_before
    assert (ws_root / "CLAUDE.md").read_text(encoding="utf-8") == manager_claude_before
    assert (
        ws_root / ".claude" / "settings.json"
    ).read_text(encoding="utf-8") == settings_before
    manifest = load_install_manifest(ws_root / ".meta-flow" / "maintainer")
    assert manifest["role"] == "maintainer"
    assert manifest["project_id"] == "pending"
    warnings = doctor_warnings(ws_root)
    assert any("pending" in item for item in warnings), warnings


# --- R3-P4-T054：按 project_kind 渲染 maintainer 提示词 ------------------------


def _rendered(content: str, project_id: str) -> str:
    return content.replace("<project_id>", project_id)


def _install_production_workspace(tmp_path, monkeypatch, name: str = "Demo"):
    from meta_flow.workspace import workspace_init

    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / name.lower()
    root.mkdir()
    install_root(root)
    workspace_init(root, name)
    contract = root / f"{name.lower()}-contract"
    maintainer_dir = root / ".meta-flow" / "maintainer"
    result = install_root(
        maintainer_dir,
        agent="maintainer",
        workspace_root=root,
        contract_dir=contract,
    )
    return root, contract, maintainer_dir, result


@pytest.mark.parametrize("name", ["Demo", "meta-flow"])
def test_install_maintainer_renders_by_project_kind(tmp_path, monkeypatch, name):
    """A1：production/meta-flow 分别渲染正确同源规则并保留项目根 manager。"""
    from meta_flow import templates
    from meta_flow.host_adapter import (
        CURRENT_RULE_VERSION,
        ROLE_RULES,
        render_install_artifact,
    )

    root, _contract, maintainer_dir, result = _install_production_workspace(
        tmp_path, monkeypatch, name
    )
    agent_path = maintainer_dir / ".claude" / "agents" / "maintainer.md"
    manifest = load_install_manifest(maintainer_dir)
    project_id = manifest["project_id"]
    assert project_id and project_id != "pending"
    kind = manifest["project_kind"]
    assert kind == ("production" if name == "Demo" else "meta-flow")
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "maintainer", "claude-code", kind, project_id
    )
    assert artifact.ok, artifact.deny
    content = agent_path.read_text(encoding="utf-8")
    assert content == artifact.file_map()[".claude/agents/maintainer.md"].text
    for rule_id in ROLE_RULES["maintainer"]:
        assert ROLE_RULES["maintainer"][rule_id] in content
    assert f"项目（{kind}）" in content
    assert (maintainer_dir / "CLAUDE.md").read_text(encoding="utf-8") == (
        artifact.file_map()["CLAUDE.md"].text
    )
    assert manifest["template"] == templates.MAINTAINER_TEMPLATE_BY_KIND[kind]
    assert manifest["identity_status"] == "complete"
    import hashlib

    assert manifest["prompt_digest"] == "sha256:" + hashlib.sha256(
        content.encode("utf-8")
    ).hexdigest()
    assert result.get("warnings") in (None, [])
    # 安装位置 <root>/.meta-flow/maintainer，且不覆盖项目根 manager
    assert maintainer_dir.parent.name == ".meta-flow"
    manager_agent = root / ".claude" / "agents" / "manager.md"
    assert manager_agent.is_file()
    root_manifest = load_install_manifest(root)
    manager_artifact = render_install_artifact(
        CURRENT_RULE_VERSION,
        "manager",
        "claude-code",
        kind,
        str(root_manifest["project_id"]),
    )
    assert manager_artifact.ok, manager_artifact.deny
    assert manager_agent.read_text(encoding="utf-8") == manager_artifact.file_map()[
        ".claude/agents/manager.md"
    ].text
    for rule_id in ROLE_RULES["manager"]:
        assert ROLE_RULES["manager"][rule_id] in manager_agent.read_text(
            encoding="utf-8"
        )
    assert (
        root / ".claude" / "settings.json"
    ).read_text(encoding="utf-8").count("maintainer") == 0
    # 生产项目 maintainer 规则必须包含职责与边界，且不得扩权到工具维护
    if kind == "production":
        for marker in ("生产项目仅诊断", "禁止跨项目", "写工具源码或全局", "用户明确授权"):
            assert marker in content, marker
        assert "你负责维护 meta-flow 源码" not in content


def test_install_maintainer_pending_placeholder(mf_env):
    """N3：pending 安装渲染占位 + warning，不渲染生产职责。"""
    from meta_flow import templates

    install_dir = mf_env["install_dir"]
    result = install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    content = (
        install_dir / ".claude" / "agents" / "maintainer.md"
    ).read_text(encoding="utf-8")
    assert content == templates.AGENT_MAINTAINER_PENDING
    manifest = load_install_manifest(install_dir)
    assert manifest["template"] == "maintainer-pending"
    assert manifest["identity_status"] == "pending"
    assert manifest["project_id"] == "pending"
    assert result["warnings"]
    for marker in ("pending", "mf workspace init", "mf upgrade"):
        assert marker in content
    # 不渲染生产职责
    assert "本项目 meta-flow 流程/工具" not in content
    assert "mf improve push" not in content


def test_upgrade_rerenders_after_identity_backfill(mf_env):
    """A2：workspace 身份回填后 mf upgrade 重渲染 production 同源规则与 digest。"""
    import yaml

    from meta_flow import templates
    from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
    from meta_flow.install import upgrade_project

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    workspace_file = mf_env["workspace"] / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(workspace_file.read_text(encoding="utf-8"))
    data["project_id"] = "demo"
    data["project_kind"] = "production"
    workspace_file.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    plan = upgrade_project(install_dir, dry_run=True)["plan"]
    assert plan["maintainer"]["project_kind"] == "production"
    assert plan["maintainer"]["template"] == "maintainer-production"
    assert plan["maintainer"]["identity_status"] == "complete"
    assert (
        install_dir / ".claude" / "agents" / "maintainer.md"
    ).read_text(encoding="utf-8") == templates.AGENT_MAINTAINER_PENDING

    upgrade_project(install_dir, force=True)

    artifact = render_install_artifact(
        CURRENT_RULE_VERSION,
        "maintainer",
        "claude-code",
        "production",
        "demo",
    )
    assert artifact.ok, artifact.deny
    content = (
        install_dir / ".claude" / "agents" / "maintainer.md"
    ).read_text(encoding="utf-8")
    assert content == artifact.file_map()[".claude/agents/maintainer.md"].text
    assert (
        install_dir / "CLAUDE.md"
    ).read_text(encoding="utf-8") == artifact.file_map()["CLAUDE.md"].text
    manifest = load_install_manifest(install_dir)
    assert manifest["project_id"] == "demo"
    assert manifest["project_kind"] == "production"
    assert manifest["template"] == "maintainer-production"
    assert manifest["identity_status"] == "complete"


def test_upgrade_rejects_invalid_project_kind(mf_env):
    """N3/N6：install.yaml project_kind 非法时升级 fail-closed 且保留原文件。"""
    import yaml

    from meta_flow.install import upgrade_project

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    agent_path = install_dir / ".claude" / "agents" / "maintainer.md"
    claude_path = install_dir / "CLAUDE.md"
    agent_before = agent_path.read_text(encoding="utf-8")
    claude_before = claude_path.read_text(encoding="utf-8")
    manifest_path = install_dir / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    data["project_kind"] = "bogus"
    manifest_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    manifest_before = manifest_path.read_text(encoding="utf-8")

    with pytest.raises(InstallError, match="project_kind"):
        upgrade_project(install_dir, force=True)

    assert agent_path.read_text(encoding="utf-8") == agent_before
    assert claude_path.read_text(encoding="utf-8") == claude_before
    assert manifest_path.read_text(encoding="utf-8") == manifest_before


def test_upgrade_rejects_template_missing_required_sections(tmp_path, monkeypatch):
    """N1/N6：全局模板缺职责段落/含越权职责时升级拒绝，保留原安装镜像。"""
    from meta_flow.install import upgrade_project

    _root, _contract, maintainer_dir, _result = _install_production_workspace(
        tmp_path, monkeypatch
    )
    agent_path = maintainer_dir / ".claude" / "agents" / "maintainer.md"
    before = agent_path.read_text(encoding="utf-8")
    global_template = tmp_path / "global" / "agents" / "maintainer-production.md"
    global_template.write_text(
        "# bad\n\n你负责维护 meta-flow 源码与全局模板。\n", encoding="utf-8"
    )

    with pytest.raises(InstallError, match="缺.*段落|越权"):
        upgrade_project(maintainer_dir, force=True)

    assert agent_path.read_text(encoding="utf-8") == before


def test_doctor_checks_template_digest_and_sections(mf_env, tmp_path, monkeypatch):
    """A2/N6：doctor 检查模板版本/必需段落/digest，pending 只 warning。"""
    from meta_flow import doctor

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    report = doctor.maintainer_template_report(install_dir)
    assert report["errors"] == []
    assert any("pending" in item for item in report["warnings"])

    agent_path = install_dir / ".claude" / "agents" / "maintainer.md"
    original = agent_path.read_text(encoding="utf-8")
    agent_path.write_text(original + "\n被修改\n", encoding="utf-8")
    report = doctor.maintainer_template_report(install_dir)
    assert any("digest" in item for item in report["errors"])

    agent_path.write_text("x\n", encoding="utf-8")
    report = doctor.maintainer_template_report(install_dir)
    assert any("必需段落" in item for item in report["errors"])


def test_upgrade_updates_template_version_and_doctor_warns_old(mf_env):
    """A2/N6：升级回写当前 template_version；旧版本由 doctor warning。"""
    import yaml

    from meta_flow import doctor, global_store
    from meta_flow.install import upgrade_project

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    manifest = load_install_manifest(install_dir)
    assert manifest["template_version"] == global_store.TEMPLATE_VERSION

    manifest_path = install_dir / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    data["template_version"] = "2020-01-01.0"
    manifest_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    report = doctor.maintainer_template_report(install_dir)
    assert any("模板版本" in item for item in report["warnings"])

    upgrade_project(install_dir)
    refreshed = load_install_manifest(install_dir)
    assert refreshed["template_version"] == global_store.TEMPLATE_VERSION
    assert refreshed["prompt_digest"] == manifest["prompt_digest"]
    # N6：升级后连续 dry-run 幂等
    assert upgrade_project(install_dir, dry_run=True)["plan"]["mutations"] == 0


def test_production_maintainer_global_boundary_denied(tmp_path, monkeypatch):
    """N5：生产 maintainer 写全局 ~/.meta-flow 管理文件被 guard 拒绝。"""
    from meta_flow import guard

    _root, _contract, maintainer_dir, _result = _install_production_workspace(
        tmp_path, monkeypatch
    )
    home = tmp_path / "global"
    targets = (
        home / "agents" / "worker.md",
        home / "templates" / "CLAUDE.worker.md",
        home / "manifest.yaml",
        home / "source" / "x",
        home / "patch" / "x",
    )
    for target in targets:
        decision = guard.pretool_decision(
            {
                "tool_name": "Write",
                "cwd": str(maintainer_dir),
                "tool_input": {"file_path": str(target)},
            }
        )
        assert decision is not None, target



def test_bound_tool_repository(mf_env, monkeypatch):
    from meta_flow import global_store, improve

    root = mf_env["install_dir"]
    ws = mf_env["workspace"]
    with (ws / ".meta-flow/workspace.yaml").open("a") as stream:
        stream.write("project_id: meta-flow\nproject_kind: meta-flow\nsubprojects:\n- id: tool\n  path: tool\n")
    install_root(root, agent="maintainer", workspace_root=ws, contract_dir=mf_env["contract"])
    monkeypatch.chdir(root)
    source = ws / "tool"
    (source / "src/meta_flow").mkdir(parents=True)
    (source / "pyproject.toml").touch()
    (source / ".git").mkdir()
    assert improve._workspace_root_for(root) == ws
    assert improve.list_improvements(root, scope="auto") == []
    assert global_store._status_source(None) == source
    assert global_store._status_source(ws) == ws

    other = ws / "other"
    (other / "src/meta_flow").mkdir(parents=True)
    (other / "pyproject.toml").touch()
    (other / ".git").mkdir()
    with (ws / ".meta-flow/workspace.yaml").open("a") as stream:
        stream.write("- id: other\n  path: other\n")
    with pytest.raises(global_store.GlobalStoreError, match="--source.*other.*tool"):
        global_store.dev_status()
    assert global_store._status_source(source) == source
