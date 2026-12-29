"""Codex 加装的 Git 写集与分端技能来源。"""

import hashlib
import json
import subprocess

import pytest
import yaml
from test_install_gitignore import git, ignored, visible
from test_install_r5_entry import _prepare_inventory_snapshot
from test_upgrade_r5_support import install_files

from meta_flow import codex, install, install_r5, inventory, workspace
from meta_flow.host_adapter import CURRENT_RULE_VERSION
from meta_flow.upgrade_r5 import builtin_registry

NAMES = {"task-execution", "self-verification", "readonly-review", "reviewer"}
CODEX = {"AGENTS.md", ".codex/hooks.json"} | {
    f".agents/skills/{name}/SKILL.md" for name in NAMES
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "meta"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-config"))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    return root


def _install(root, role="worker", host="claude-code"):
    image = install_r5.render_artifact(role, host, "meta-flow", "meta-flow")
    assert not install_r5.install_artifact_files(root, image)["conflicts"]
    return {item.path for item in image.files}


def _files(root):
    return {
        p: (p.stat().st_mode, p.stat().st_mtime_ns, p.stat().st_ino, p.read_bytes())
        for p in root.rglob("*")
        if ".git" not in p.relative_to(root).parts and p.is_file()
    }


def _configure(root, **kwargs):
    before = _files(root)
    preview = codex.configure(root, dry_run=True, **kwargs)
    assert _files(root) == before
    result = codex.configure(root, **kwargs)
    after = _files(root)
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    assert preview == result and len(result) == len(changed) and set(result) == changed
    for dry_run in (True, False):
        assert not codex.configure(root, dry_run=dry_run, **kwargs)
        assert _files(root) == after
    return {p.relative_to(root).as_posix() for p in result}


def test_add_codex_git_write_set(repo):
    target = repo / ".gitignore"
    target.write_bytes(b"private/  \r\n")
    original = _install(repo)
    with target.open("ab") as stream:
        stream.write(b"local/  \r\n")
    changed = _configure(repo)
    assert changed == CODEX | {
        ".gitignore", ".meta-flow/install-state.yaml", ".meta-flow/install.yaml",
        ".meta-flow/anchors/worker.json",
    }
    assert target.read_bytes().startswith(b"private/  \r\n")
    assert target.read_bytes().endswith(b"local/  \r\n")
    assert target.read_text().count(install.GITIGNORE_BLOCK_START) == 1
    for path in original | CODEX | {".meta-flow/install-state.yaml"}:
        ignored(repo, path)
    assert git(repo, "status", "--porcelain", "-uall") == "?? .gitignore\n"


@pytest.mark.parametrize("host", ["codex", "both"])
def test_repair_missing_rules_only(repo, host):
    paths = _install(repo, host=host)
    _configure(repo)
    (repo / ".gitignore").write_text("mine/\n")
    assert _configure(repo) == {".gitignore"}
    ignored(repo, *paths)
    assert (repo / ".gitignore").read_text().startswith("mine/\n")


def test_mixed_files_stay_visible(repo):
    _install(repo)
    entry = repo / "CLAUDE.md"
    marker = "<!-- mf:user:end id=custom -->"
    assert marker in entry.read_text()
    entry.write_text(entry.read_text().replace(marker, "keep Claude instructions\n" + marker))
    settings = repo / ".claude/settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "env": {"DEMO": "mine"}}))
    original = {path: path.read_bytes() for path in (entry, settings)}
    custom = {
        ".claude/skills/reviewer/SKILL.md": "Claude reviewer",
        ".agents/skills/reviewer/SKILL.md": "Codex reviewer",
        ".agents/skills/mine/SKILL.md": "private",
        ".codex/hooks.json": '{"hooks":{"Stop":[]}}',
        "AGENTS.md": "my instructions",
    }
    for rel, data in custom.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    _configure(repo)
    visible(repo, "CLAUDE.md", ".claude/settings.json", *custom)
    assert all(path.read_bytes() == content for path, content in original.items())
    for rel, data in custom.items():
        if rel.endswith("hooks.json"):
            assert json.loads((repo / rel).read_text())["hooks"]["Stop"] == []
        else:
            assert data in (repo / rel).read_text()
    ignored(repo, ".claude/agents/worker.md", ".agents/skills/task-execution/SKILL.md")


def test_non_git(tmp_path):
    _install(tmp_path)
    target = tmp_path / ".gitignore"
    target.write_bytes(b"local/")
    assert ".gitignore" not in _configure(tmp_path)
    assert target.read_bytes() == b"local/"


@pytest.mark.parametrize("damage", ["skill", "identity", "block", "link"])
def test_refusal_is_read_only(repo, damage):
    _install(repo)
    if damage == "skill":
        skill = repo / ".agents/skills/task-execution/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("local")
    elif damage == "identity":
        path = repo / ".meta-flow/install.yaml"
        data = yaml.safe_load(path.read_bytes())
        install_r5.write_legacy_state(repo, data)
        path.write_text(yaml.safe_dump(dict(data, project_id=0)))
        (repo / ".meta-flow/anchors/worker.json").unlink()
    elif damage == "block":
        (repo / ".gitignore").write_text(install.GITIGNORE_BLOCK_START + "\n")
    else:
        target = repo / ".gitignore"
        target.rename(repo / "user")
        target.symlink_to("user")
    before = _files(repo)
    for dry_run in (True, False):
        with pytest.raises(install.InstallError):
            codex.configure(repo, dry_run=dry_run)
        assert _files(repo) == before


def test_workspace_repos_and_late_conflict(repo):
    install.install_root(repo)
    contract = repo / workspace.workspace_init(repo, "demo")["contract_dir"]
    designer = install_r5.render_artifact("designer", "claude-code", "demo", "production")
    assert not install_r5.install_artifact_files(contract, designer)["conflicts"]
    workspace.workspace_add_project(repo, "web", "web")
    sub = repo / "web"
    maintainer = repo / ".meta-flow/maintainer"
    install.install_root(maintainer, agent="maintainer", workspace_root=repo)
    skill = sub / ".agents/skills/task-execution/SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("conflict")
    before = _files(repo)
    for dry_run in (True, False):
        with pytest.raises(install.InstallError):
            codex.configure(repo, workspace=True, dry_run=dry_run)
        assert _files(repo) == before
    skill.unlink()
    changes = _configure(repo, workspace=True)
    expected = {(root / ".gitignore").relative_to(repo).as_posix() for root in (repo, contract, sub)}
    assert {p for p in changes if p.endswith(".gitignore")} == expected
    for root in (repo, contract, sub):
        ignored(root, "AGENTS.md", ".codex/hooks.json", "CLAUDE.md")
    assert not (maintainer / ".gitignore").exists()
    ignored(repo, ".meta-flow/maintainer/AGENTS.md", ".meta-flow/maintainer/CLAUDE.md")


def _inventory(tmp_path):
    snapshot, workspace, now = _prepare_inventory_snapshot(
        tmp_path, project_id="meta-flow", project_kind="meta-flow", roles=(),
        installed_version=CURRENT_RULE_VERSION,
    )
    root = workspace / "meta-flow"

    def read(missing=None):
        report = inventory.inspect("machine-a", "meta-flow", snapshot_root=snapshot, now=now)
        assert report.read_only_verified
        worker, = (d for d in report.directories if d.role == "worker")
        assert not [f for f in worker.findings if f.code == "entry_missing"]
        if missing:
            assert any(f.code == "skill_missing_manifest" and f.host == "codex"
                       and f.path == missing for f in worker.findings)
        return {
            host: {s.name: (s.path, s.digest) for s in worker.skills if s.host == host and s.effective}
            for host in worker.hosts_installed
        }

    return root, read


@pytest.mark.parametrize("add", [False, True])
def test_dual_host_sources(tmp_path, add):
    root, read = _inventory(tmp_path)
    _install(root, host="claude-code" if add else "both")
    if add:
        codex.configure(root)
    before = read()
    for host, base in (("codex", ".agents"), ("claude-code", ".claude")):
        assert set(before[host]) == NAMES
        for name in NAMES:
            rel = f"{base}/skills/{name}/SKILL.md"
            digest = hashlib.sha256((root / rel).read_bytes()).hexdigest()
            assert before[host][name] == (f"workspace/meta-flow/{rel}", digest)
        (root / base / "skills/reviewer/SKILL.md").write_text(f"local {host}")
        after = read()
        peer = "codex" if host == "claude-code" else "claude-code"
        assert after[peer] == before[peer]
        assert after[host]["reviewer"] != before[host]["reviewer"]
        before = after
    (root / ".agents/skills/reviewer/SKILL.md").unlink()
    assert "reviewer" not in read()["codex"]


def test_old_dual_host_only_shares_historical_names(tmp_path):
    root, read = _inventory(tmp_path)
    manifest = builtin_registry().target_manifest("1.5.1", "worker", "both", "meta-flow", "meta-flow")
    install_files(root, manifest)
    other = root / ".claude/skills/private/SKILL.md"
    other.parent.mkdir()
    other.write_text("only Claude")
    sources = read()
    assert "private" in sources["claude-code"] and "private" not in sources["codex"]
    assert sources["codex"]["reviewer"] == sources["claude-code"]["reviewer"]
    for name in NAMES - {"reviewer"}:
        assert "/.agents/skills/" in sources["codex"][name][0]
        assert "/.claude/skills/" in sources["claude-code"][name][0]
    native = root / ".agents/skills/reviewer/SKILL.md"
    native.parent.mkdir()
    native.write_text("local Codex")
    assert "/.agents/skills/" in read()["codex"]["reviewer"][0]


@pytest.mark.parametrize("dry_run", [True, False])
def test_blocked_hooks_parent(repo, dry_run):
    _install(repo)
    (repo / ".codex").write_text("local")
    before = _files(repo)
    with pytest.raises(install.InstallError):
        codex.configure(repo, dry_run=dry_run)
    assert _files(repo) == before


@pytest.mark.parametrize("where", ["gap", "prefix", "user", "tail", "all", "pure"])
def test_reconfigure_agents(repo, where):
    _install(repo)
    codex.configure(repo)
    entry = repo / "AGENTS.md"
    data = entry.read_bytes()
    if where in ("prefix", "all"):
        data = b"prefix\r\n" + data
    if where in ("gap", "all"):
        start = install_r5.USER_START.encode()
        data = data.replace(start, b"local notes\r\n" + start)
    if where in ("user", "all"):
        end = install_r5.USER_END.encode()
        data = data.replace(end, b"user notes\r\n" + end)
    if where in ("tail", "all"):
        data += b"tail without newline"
    entry.write_bytes(data)
    changed = _configure(repo)
    assert entry.read_bytes() == data
    pure = where == "pure"
    assert changed == (set() if pure else {".gitignore"})
    status = git(repo, "status", "--porcelain", "-uall", "--", entry.name)
    assert status == ("" if pure else "?? AGENTS.md\n")
    check = subprocess.run(["git", "check-ignore", "--", entry.name], cwd=repo,
                           capture_output=True, text=True)
    assert (check.returncode, check.stdout) == ((0, "AGENTS.md\n") if pure else (1, ""))


def test_trailing_claude_notes(repo):
    _install(repo)
    entry = repo / "CLAUDE.md"
    content = entry.read_bytes() + b"\nlocal notes\n"
    entry.write_bytes(content)
    _configure(repo)
    assert entry.read_bytes() == content
    visible(repo, "CLAUDE.md")


def test_empty_native_reviewer_directory(tmp_path):
    root, read = _inventory(tmp_path)
    install_files(root, builtin_registry().target_manifest(
        "1.5.1", "worker", "codex", "meta-flow", "meta-flow"
    ))
    shared = read()["codex"]["reviewer"]
    (root / ".agents/skills/reviewer").mkdir()
    assert read("workspace/meta-flow/.agents/skills/reviewer")["codex"]["reviewer"] == shared


@pytest.mark.parametrize("version", ["1.3.8", "1.5.0", "1.5.1"])
def test_legacy_shared_files_and_leftovers(tmp_path, version):
    root, read = _inventory(tmp_path)
    registry = builtin_registry()
    install_files(root, registry.target_manifest(version, "worker", "codex", "meta-flow", "meta-flow"))
    legacy = read()
    assert set(legacy) == {"codex"}
    for name in ("skill-a", "skill-b", "skill-c", "reviewer"):
        assert legacy["codex"][name][0].endswith(f"/.claude/skills/{name}/SKILL.md")
    install_files(root, registry.target_manifest(
        CURRENT_RULE_VERSION, "worker", "codex", "meta-flow", "meta-flow"
    ))
    current = read()
    assert set(current) == {"codex"} and set(current["codex"]) == NAMES
    assert all("/.agents/skills/" in path for path, _ in current["codex"].values())
    (root / ".agents/skills/reviewer/SKILL.md").unlink()
    assert "reviewer" not in read()["codex"]
