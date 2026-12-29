"""R5-P4-T041. Check upgrade plans against Git's view of installed projects."""

import json
import subprocess
from pathlib import Path

import pytest
from test_upgrade_current_host import HOSTS, _files, project  # noqa: F401
from test_upgrade_r5_support import make_actor, make_directory, make_inventory, make_service

from meta_flow import install
from meta_flow.upgrade_r5 import builtin_registry


def git(root, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True, text=True, check=True,
    ).stdout


@pytest.mark.parametrize("order", [tuple(HOSTS), tuple(reversed(HOSTS))])
@pytest.mark.parametrize("custom", [True, False])
def test_untracked_hooks(project, order, custom):
    root, switch, command = project
    git(root, "init", "-q")
    rel = ".codex/hooks.json"
    hooks = root / rel
    assert not (root / ".gitignore").exists()
    if custom:
        data = json.loads(hooks.read_bytes())
        assert "Stop" not in data["hooks"]
        data["hooks"]["Stop"] = []
        hooks.write_text(json.dumps(data, indent=4) + "\n")
    original = _files(root)[rel]
    visible = f"?? {rel}\n"
    assert git(root, "status", "--porcelain", "-uall", "--", rel) == visible
    for host in order:
        switch(host)
        before = _files(root.parent)
        plan = command("plan")
        result = command("apply")
        assert result["status"] == "applied_pending_reload"
        assert _files(root)[rel] == original
        after = _files(root.parent)
        changed = {str(root.parent / p) for p in before.keys() | after.keys()
                   if before.get(p) != after.get(p)}
        assert changed == set(plan["expected_write_set"]) == set(result["write_set_actual"])
        assert not result["write_set_outside"]
        if custom:
            assert git(root, "status", "--porcelain", "-uall", "--", rel) == visible
        elif host == "codex" or order[0] == "codex":
            assert git(root, "check-ignore", "--", rel).strip() == rel
        assert not command("plan")["operations"]
        assert command("apply")["status"] == "empty"
        assert _files(root.parent) == after


@pytest.mark.parametrize("role", ["designer", "worker"])
def test_old_managed_hooks(tmp_path, role):
    registry = builtin_registry()
    service = make_service(tmp_path, registry)
    actor = make_actor(host="codex")

    def observe(version, install):
        return make_directory(
            tmp_path, directory_id=role, role=role, host="both", installed_version=version,
            install_baseline=install, with_business_docs=False,
        )

    def upgrade(name, observed):
        service.register_inventory(make_inventory(name, [observed]))
        plan = service.plan(name, registry.target_digest(), actor=actor)
        result = service.apply(plan.plan_id, plan.expected_manifest_digest, None, actor=actor)
        return plan.directories[role], result

    directory = observe("1.3.8", True)
    root = Path(directory.root)
    git(root, "init", "-q")
    rel = ".codex/hooks.json"
    hooks = root / rel
    target = registry.target_manifest("1.5.2", role, "both", "meta-flow", "meta-flow")
    assert hooks.read_bytes() != target[rel].content
    first, result = upgrade("old", directory)
    assert result.status == "applied_pending_reload"
    assert {rel, ".gitignore"} <= {op.path for op in first.operations}
    assert set(result.write_set_actual) == set(first.expected_write_set)
    assert not result.write_set_outside
    assert hooks.read_bytes() == target[rel].content
    assert "/" + rel in (root / ".gitignore").read_text().splitlines()
    assert git(root, "check-ignore", "--", rel).strip() == rel
    after = _files(root)
    repeat, again = upgrade("current", observe("1.5.2", False))
    assert not repeat.operations and not repeat.conflicts and not repeat.blockers
    assert again.status == "empty"
    assert _files(root) == after


def test_existing_rules(project):
    root, switch, command = project
    git(root, "init", "-q")
    switch("codex")
    files = builtin_registry().target_manifest("1.5.2", "worker", "both", "meta-flow", "meta-flow")
    install.ensure_gitignore(root, role="worker", files=[
        {"path": p, "user_content": p in {"AGENTS.md", "CLAUDE.md"}} for p in files
    ], dry_run=False)
    before = _files(root)[".gitignore"]
    assert ".gitignore" not in {op["path"] for op in command("plan")["operations"]}
    assert command("apply")["status"] == "applied_pending_reload"
    assert _files(root)[".gitignore"] == before


@pytest.mark.parametrize("old_block", [False, True])
def test_new_reviewer(project, old_block):
    root, switch, command = project
    git(root, "init", "-q")
    switch("codex")
    ignore = root / ".gitignore"
    reviewer = ".agents/skills/reviewer/SKILL.md"
    baseline = builtin_registry().baseline_manifest("1.5.1", "worker", "both", "meta-flow", "meta-flow")
    (root / "AGENTS.md").write_bytes(baseline["AGENTS.md"].content)
    if old_block:
        old = builtin_registry().baseline_manifest("1.5.1", "worker", "both", "meta-flow", "meta-flow")
        assert reviewer not in old
        install.ensure_gitignore(root, role="worker", files=[{"path": p} for p in old], dry_run=False)
        with ignore.open("ab") as stream:
            stream.write(b"/custom-after\n")
        peer = ".claude/skills/reviewer/SKILL.md"
        assert git(root, "check-ignore", "--", peer).strip() == peer
    plan = command("plan")
    assert {reviewer, ".gitignore"} <= {op["path"] for op in plan["operations"]}
    result = command("apply")
    assert result["status"] == "applied_pending_reload"
    assert set(result["write_set_actual"]) == set(plan["expected_write_set"])
    assert git(root, "check-ignore", "--", reviewer).strip() == reviewer
    assert git(root, "check-ignore", "--", "AGENTS.md").strip() == "AGENTS.md"
    if old_block:
        assert ignore.read_bytes().endswith(b"/custom-after\n")
        assert git(root, "check-ignore", "--", peer).strip() == peer


@pytest.mark.parametrize("order", [tuple(HOSTS), tuple(reversed(HOSTS))])
def test_upgrade_in_either_order(project, order):
    root, switch, command = project
    git(root, "init", "-q")
    ignore = root / ".gitignore"
    custom = b"# mine\r\n/private.log\r\n"
    ignore.write_bytes(custom)
    ignore.chmod(0o640)
    git(root, "add", "--", ".gitignore", "AGENTS.md")
    index = git(root, "ls-files", "--stage")
    user = [
        ".agents/skills/mine/SKILL.md", ".claude/skills/mine/SKILL.md", ".codex/mine",
        ".agents/skills/reviewer/mine", ".claude/skills/reviewer/mine", "CLAUDE.md",
    ]
    for name in user:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if not (root / name).exists():
            (root / name).write_text("mine")
    assert not (root / ".agents/skills/reviewer/SKILL.md").exists()
    protected = ["private.log"]
    for host in order:
        switch(host)
        before = _files(root.parent)
        plan = command("plan")
        assert plan["from_version"] == "1.5.1"
        assert ".gitignore" in {op["path"] for op in plan["operations"]}
        result = command("apply")
        assert result["status"] == "applied_pending_reload"
        tree = ".agents" if host == "codex" else ".claude"
        reviewer = f"{tree}/skills/reviewer/SKILL.md"
        assert (root / reviewer).is_file()
        protected.append(reviewer)
        assert not git(root, "status", "--porcelain", "-uall", "--", reviewer)
        assert git(root, "check-ignore", "--", *protected).splitlines() == protected
        visible = git(root, "ls-files", "--others", "--exclude-standard", "--", *user)
        assert set(visible.splitlines()) == set(user)
        assert git(root, "ls-files", "--stage") == index
        assert ignore.read_bytes().startswith(custom)
        assert ignore.stat().st_mode & 0o777 == 0o640
        after = _files(root.parent)
        changed = {
            str(root.parent / p) for p in before.keys() | after.keys()
            if before.get(p) != after.get(p)
        }
        assert changed == set(plan["expected_write_set"]) == set(result["write_set_actual"])
        assert not result["write_set_outside"]
        native = builtin_registry().target_manifest("1.5.2", "worker", host, "meta-flow", "meta-flow")
        files = [{"path": p, "user_content": p in {"AGENTS.md", "CLAUDE.md"}} for p in set(native) | {"AGENTS.md", "CLAUDE.md"}]
        assert not install.ensure_gitignore(root, role="worker", files=files, dry_run=True)["updated"]
        assert not command("plan")["operations"]
        assert command("apply")["status"] == "empty"
        assert _files(root.parent) == after


def test_no_repository_does_not_touch_parent(project):
    root, switch, command = project
    git(root.parent, "init", "-q")
    parent = root.parent / ".gitignore"
    parent.write_text("parent-only\n")
    switch("codex")
    before = _files(root.parent)[".gitignore"]
    plan = command("plan")
    assert ".gitignore" not in {op["path"] for op in plan["operations"]}
    assert command("apply")["status"] == "applied_pending_reload"
    assert not (root / ".gitignore").exists()
    assert _files(root.parent)[".gitignore"] == before


def test_gitignore_drift(project):
    root, switch, command = project
    git(root, "init", "-q")
    switch("codex")
    assert ".gitignore" in {op["path"] for op in command("plan")["operations"]}
    (root / ".gitignore").write_text("concurrent edit\n")
    result = command("apply", expected=4)
    assert not result["write_set_actual"] and not result["run_id"]


@pytest.mark.parametrize("problem", ["directory", "symlink", "unreadable", "partial", "reviewer"])
def test_gitignore_conflict(project, problem):
    root, switch, command = project
    git(root, "init", "-q")
    switch("codex")
    ignore = root / ".gitignore"
    if problem == "directory":
        ignore.mkdir()
    elif problem == "symlink":
        ignore.symlink_to("AGENTS.md")
    elif problem == "unreadable":
        ignore.write_bytes(b"\xff")
    elif problem == "partial":
        ignore.write_text("# >>> meta-flow install mirror >>>\n/custom\n")
    else:
        reviewer = root / ".agents/skills/reviewer/SKILL.md"
        reviewer.parent.mkdir(parents=True, exist_ok=True)
        reviewer.write_text("user version")
    plan = command("plan")
    assert (plan["conflicts"] or plan["blockers"]) and not plan["operations"]
    result = command("apply", expected=4)
    assert not result["write_set_actual"] and not result["run_id"]


@pytest.mark.parametrize("order", [tuple(HOSTS), tuple(reversed(HOSTS))])
@pytest.mark.parametrize("old_block", [False, True])
def test_untracked_entries(project, order, old_block):
    root, switch, command = project
    git(root, "init", "-q")
    entries = {"AGENTS.md", "CLAUDE.md"}
    if old_block:
        old = builtin_registry().baseline_manifest("1.5.1", "worker", "both", "meta-flow", "meta-flow")
        install.ensure_gitignore(root, role="worker", files=[{"path": p} for p in old], dry_run=False)
    for host in order:
        switch(host)
        plan = command("plan")
        result = command("apply")
        assert result["status"] == "applied_pending_reload"
        assert set(result["write_set_actual"]) == set(plan["expected_write_set"])
        assert not result["write_set_outside"]
        for entry in entries:
            assert "本地说明 0050" in (root / entry).read_text()
        visible = git(root, "ls-files", "--others", "--exclude-standard", "--", *entries)
        assert set(visible.splitlines()) == entries
        assert not command("plan")["operations"]
        assert command("apply")["status"] == "empty"
