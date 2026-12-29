"""用独立临时仓核验安装镜像与用户文件的实际 Git 可见性。"""

import json
import subprocess

import pytest

from meta_flow import codex, install, install_r5, workspace


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-config"))
    root = tmp_path / "demo"
    root.mkdir()
    git(root, "init", "-q")
    return root


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True)


def probe_visible(root, *paths):
    for path in paths:
        target = root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        with target.open("x") as stream:
            stream.write("mine\n")
    visible(root, *paths)


def visible(root, *paths):
    for path in paths:
        assert (root / path).is_file(), path
    status = git(root, "status", "--porcelain", "-uall").splitlines()
    assert {"?? " + path for path in paths} <= set(status)


def ignored(root, *paths):
    assert all((root / path).is_file() for path in paths)
    assert set(git(root, "check-ignore", "--", *paths).splitlines()) == set(paths)


def artifact(host):
    return install_r5.render_artifact("worker", host, "meta-flow", "meta-flow")


@pytest.mark.parametrize("host", ["codex", "claude-code", "both"])
def test_actual_artifacts_and_user_files(repo, host):
    image = artifact(host)
    paths = {item.path for item in image.files}
    preview = install_r5.install_artifact_files(repo, image, dry_run=True)
    assert preview["gitignore"]["updated"] and preview["gitignore"]["dry_run"]
    assert {p.name for p in repo.iterdir()} == {".git"}
    result = install_r5.install_artifact_files(repo, image)
    assert not result["conflicts"] and result["gitignore"]["updated"]
    ignored(repo, *paths)
    assert git(repo, "status", "--porcelain", "-uall") == "?? .gitignore\n"
    assert not install_r5.install_artifact_files(repo, image)["gitignore"]["updated"]
    others = {item.path for item in artifact("both").files} - paths
    probe_visible(
        repo,
        *others,
        "docs/CLAUDE.md",
        "examples/AGENTS.md",
        "src/main.py",
        "templates/.codex/hooks.json",
        "docs/.meta-flow/install.yaml",
        ".claude/settings.local.json",
        ".codex/config.toml",
        ".meta-flow/local.txt",
        ".claude/skills/mine/SKILL.md",
        ".agents/skills/mine/SKILL.md",
        ".agents/skills/task-execution/notes.md",
        ".meta-flow/anchors/mine.json",
        ".claude/agents/designer.md",
        ".codex/skills/mine/SKILL.md",
    )
    assert not install.ensure_gitignore(repo)["updated"]


@pytest.mark.parametrize("first,second", [("codex", "claude-code"), ("claude-code", "codex")])
def test_sequential_hosts_and_old_block(repo, first, second):
    target = repo / ".gitignore"
    before, after = b"private/\r\n\r\n", b"# keep\nlocal/  \n"
    old = f"{install.GITIGNORE_BLOCK_START}\n.claude/\n.meta-flow/\nCLAUDE.md\n{install.GITIGNORE_BLOCK_END}\n"
    target.write_bytes(before + old.encode() + after)
    for host in (first, second):
        assert not install_r5.install_artifact_files(repo, artifact(host))["conflicts"]
    ignored(repo, *(item.path for item in artifact("both").files))
    probe_visible(repo, "docs/CLAUDE.md", ".claude/skills/custom/SKILL.md", ".meta-flow/local.txt")
    assert target.read_text().count(install.GITIGNORE_BLOCK_START) == 1
    install.remove_gitignore(repo)
    assert target.read_bytes() == before + after


@pytest.mark.parametrize("position", ["generated", "prefix", "gap", "user", "tail"])
def test_manager_workspace_import_on_codex_install(repo, position):
    install.install_root(repo, init_contract=True)
    entry = repo / "CLAUDE.md"
    original = entry.read_bytes()
    assert install_r5.restore_entry_text(original.decode(), "manager") == (
        "@demo-contract/workspace/CLAUDE.md"
    )
    ignored(repo, "CLAUDE.md")
    offset = {
        "prefix": 0,
        "gap": original.index(install_r5.USER_START.encode()),
        "user": original.index(install_r5.USER_END.encode()),
        "tail": len(original),
    }
    expected = original
    if position != "generated":
        at = offset[position]
        expected = original[:at] + b"local notes\r\n" + original[at:]
        entry.write_bytes(expected)

    def snapshot():
        return {
            path: path.read_bytes()
            for path in repo.rglob("*")
            if ".git" not in path.relative_to(repo).parts and path.is_file()
        }

    before = snapshot()
    preview = codex.configure(repo, dry_run=True)
    assert snapshot() == before
    assert repo / ".gitignore" in preview
    assert codex.configure(repo) == preview
    after = snapshot()
    assert set(preview) == {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    assert entry.read_bytes() == expected
    ignored(repo, "AGENTS.md")
    if position != "generated":
        visible(repo, "CLAUDE.md")
    else:
        ignored(repo, "CLAUDE.md")
    assert codex.configure(repo, dry_run=True) == []
    assert codex.configure(repo) == []
    assert snapshot() == after


def test_workspace_and_subproject(repo):
    install.install_root(repo)
    contract = workspace.workspace_init(repo, "demo")["contract_dir"]
    assert not install.install_root(repo, force=True)["gitignore"]["updated"]
    assert not install.upgrade_project(repo, dry_run=True)["plan"]["gitignore"]["updated"]
    workspace.workspace_add_project(repo, "web", "web")
    sub = repo / "web"
    ignored(
        repo,
        "CLAUDE.md",
        ".meta-flow/boundary.json",
        ".meta-flow/state/snapshot.json",
        ".meta-flow/workspace.yaml",
        ".meta-flow/template-state.yaml",
        "mf.workspace.yaml",
        ".meta-flow/install-state.yaml",
        ".claude/agents/reviewer.md",
    )
    ignored(repo / contract, ".meta-flow/role.yaml")
    visible(repo / contract, "workspace/CLAUDE.md", "templates/README.md", "skills/INDEX.md")
    for root in (repo, sub):
        manifest = install.load_install_manifest(root)
        ignored(root, *(f["path"] for f in manifest["files"]), ".claude/settings.json")
    visible(sub, "README.md", "delivery.yaml", "RELEASE-NOTES.md", "USER-MANUAL.md")
    probe_visible(
        sub,
        "src/main.py",
        "docs/CLAUDE.md",
        ".claude/agents/manager.md",
    )
    assert not workspace.doctor(repo)
    assert workspace.workspace_sync(repo, check=True)["ok"]
    maintainer = repo / ".meta-flow/maintainer"
    install.install_root(maintainer, agent="maintainer", workspace_root=repo)
    assert not (maintainer / ".gitignore").exists()
    ignored(
        repo, ".meta-flow/maintainer/CLAUDE.md", ".meta-flow/maintainer/.meta-flow/install.yaml"
    )
    probe_visible(repo, ".meta-flow/maintainer/local.txt")


def test_attach_and_non_git(repo, tmp_path):
    contract = repo / "existing"
    (contract / "roadmap").mkdir(parents=True)
    git(contract, "init", "-q")
    (contract / "roadmap/ROADMAP.yaml").write_text("roadmaps: []\n")
    (contract / ".gitignore").write_text("private/\n")
    install.install_root(repo)
    workspace.workspace_attach(repo, "demo", contract_dir=contract)
    ignored(repo, ".meta-flow/workspace.yaml", ".meta-flow/anchors/manager.json")
    ignored(contract, ".meta-flow/role.yaml")
    assert (contract / ".gitignore").read_text().startswith("private/\n")
    other = tmp_path / "non-git"
    other.mkdir()
    (other / ".gitignore").write_text("mine/")
    result = install_r5.install_artifact_files(other, artifact("codex"))
    assert result["gitignore"]["skipped"] == "not-a-git-repo"
    assert (other / ".gitignore").read_text() == "mine/"


def test_visible_rejects_deleted_reviewer(repo):
    reviewer = ".claude/agents/reviewer.md"
    target = repo / reviewer
    target.parent.mkdir(parents=True)
    target.write_text("mine\n")
    target.unlink()
    with pytest.raises(AssertionError, match="reviewer"):
        visible(repo, reviewer)
    assert not target.exists()


def test_preserved_reviewer_is_visible(repo):
    install.install_root(repo, init_contract=True)
    reviewer = ".claude/agents/reviewer.md"
    sub = repo / "sub"
    (sub / reviewer).parent.mkdir(parents=True)
    (sub / reviewer).write_text("mine\n")
    install.install_worker(sub, "sub", workspace_root=repo)
    visible(sub, reviewer)
    assert (sub / reviewer).read_text() == "mine\n"


def test_mixed_config_and_existing_sidecar_are_visible(repo):
    user = {
        ".codex/hooks.json": '{"hooks": {"Stop": []}}',
        ".claude/settings.json": '{"env": {"DEMO": "mine"}}',
        ".claude/settings.json.new": "mine",
        ".agents/skills/reviewer/SKILL.md": "custom reviewer",
        ".claude/skills/skill-a/SKILL.md": "custom skill",
    }
    for name, text in user.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    for _ in range(2):
        result = install_r5.install_artifact_files(repo, artifact("both"))
        assert not result["conflicts"]
        visible(repo, *user)
        hooks = json.loads((repo / ".codex/hooks.json").read_text())
        assert hooks["hooks"]["Stop"] == []
        settings = json.loads((repo / ".claude/settings.json").read_text())
        assert settings["env"]["DEMO"] == "mine"
        for name in (
            ".claude/settings.json.new",
            ".agents/skills/reviewer/SKILL.md",
            ".claude/skills/skill-a/SKILL.md",
        ):
            assert (repo / name).read_text() == user[name]
        ignored(repo, ".claude/agents/worker.md", ".agents/skills/task-execution/SKILL.md")


def test_repair_registered_hosts_and_uninstall(repo):
    install.install_root(repo, init_contract=True)
    codex.configure(repo)
    target = repo / ".gitignore"
    target.write_text("local/\n")
    assert install.ensure_gitignore(repo, dry_run=True)["updated"]
    assert target.read_text() == "local/\n"
    assert install.ensure_gitignore(repo)["updated"]
    assert not install.ensure_gitignore(repo)["updated"]
    ignored(repo, "CLAUDE.md", ".claude/agents/reviewer.md", "AGENTS.md", ".codex/hooks.json")
    install.uninstall_claude(repo)
    ignored(repo, "AGENTS.md", ".codex/hooks.json", ".agents/skills/closure-check/SKILL.md")
    assert target.read_text().startswith("local/\n")
    assert "/.claude/" not in target.read_text()


def test_partial_install_and_conflict_do_not_claim_missing_files(repo):
    image = artifact("codex")
    install_r5.install_artifact_files(repo, image, only_paths={"AGENTS.md"})
    assert not (repo / ".gitignore").exists()
    skill = ".agents/skills/task-execution/SKILL.md"
    probe_visible(repo, skill)
    result = install_r5.install_artifact_files(repo, image, dry_run=True)
    assert skill in result["conflicts"]
    assert not (repo / ".gitignore").exists()


def test_previous_codex_without_a_block_and_runtime_paths(repo):
    install_r5.install_artifact_files(repo, artifact("codex"), manage_gitignore=False)
    assert not (repo / ".gitignore").exists()
    install_r5.install_artifact_files(repo, artifact("claude-code"))
    ignored(repo, *(item.path for item in artifact("both").files))
    paths = [
        ".meta-flow/session-roles/test.yaml",
        ".meta-flow/grants/grants.yaml",
        ".meta-flow/handoffs/test.md",
        ".meta-flow/dev-records/test.md",
        ".meta-flow/improvements/test.yaml",
        "src/__pycache__/test.pyc",
    ]
    for rel in paths:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).touch()
    ignored(repo, *paths)


def test_legacy_mixed_config_and_entry_stay_visible(repo):
    (repo / "CLAUDE.md").write_text("local instructions\n")
    (repo / ".claude").mkdir()
    (repo / ".claude/settings.json").write_text('{"env": {"DEMO": "mine"}}')
    for _ in range(2):
        install.install_root(repo)
        visible(repo, "CLAUDE.md", ".claude/settings.json")
        assert "local instructions" in (repo / "CLAUDE.md").read_text().splitlines()
        settings = json.loads((repo / ".claude/settings.json").read_text())
        assert settings["env"]["DEMO"] == "mine"
        ignored(repo, ".claude/agents/manager.md", ".meta-flow/install.yaml")
