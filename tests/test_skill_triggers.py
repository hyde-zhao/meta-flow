"""Local CLI coverage for the R5 project-bound skills."""

import json

import pytest
from test_install_r5_entry import (
    _anchor,
    _install_138_baseline,
    _seed_workspace,
    isolated_env,  # noqa: F401
)

from meta_flow import cli
from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
from meta_flow.host_adapter.artifacts import extract_skill_references

NAMES = {
    "manager": ("requirements-triage", "task-orchestration", "closure-check"),
    "designer": ("design-option-compare", "requirement-mapping", "joint-verification-plan"),
    "worker": ("task-execution", "self-verification", "readonly-review"),
    "maintainer": ("project-install-diagnosis", "project-upgrade-rehearsal", "release-candidate-check"),
}
HOSTS = {"codex": ".agents", "claude-code": ".claude"}


def command(root, *args):
    return cli.main([*args, "--project-dir", str(root)])


@pytest.mark.parametrize("role", NAMES)
@pytest.mark.parametrize("kind", ["production", "meta-flow"])
def test_role_guidance_reaches_both_skill_trees(role, kind):
    expected = {
        "manager": ("工程依据", "验证场景", "L2"),
        "designer": ("局部重构", "取代关系", "双方实证"),
        "worker": ("交 Designer", "生效范围", "实证风险"),
        "maintainer": ("客户隔离", "实测", "工作安排"),
    }
    artifact = render_install_artifact(CURRENT_RULE_VERSION, role, "both", kind, "demo")
    assert artifact.ok
    assert tuple(item["skill"] for item in artifact.skill_triggers) == NAMES[role]
    files = artifact.file_map()
    for name, duty in zip(NAMES[role], expected[role], strict=True):
        copies = [files[f"{base}/skills/{name}/SKILL.md"] for base in HOSTS.values()]
        assert copies[0].content == copies[1].content
        assert duty in copies[0].text.split("## 门禁")[0]
        assert all(item.policy == "managed" for item in copies)


@pytest.mark.parametrize("host", HOSTS)
def test_single_host_and_damaged_trigger(isolated_env, capsys, host):  # noqa: F811
    root = isolated_env / "single"
    artifact = render_install_artifact(CURRENT_RULE_VERSION, "worker", host, "production", project_id="demo")
    for item in artifact.files:
        target = root / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content)
    for name in NAMES["worker"]:
        capsys.readouterr()
        assert command(root, "skill", "show", name, "--json") == 0
        path = json.loads(capsys.readouterr().out)["path"]
        assert path == str(root / HOSTS[host] / "skills" / name / "SKILL.md")
    entry = root / ("AGENTS.md" if host == "codex" else ".claude/agents/worker.md")
    original = entry.read_text()
    assert set(extract_skill_references(original + " skill:other")) == {*NAMES["worker"], "other"}
    _anchor(root, "check", role="worker", host=host, project_id="demo")
    assert command(root, "host", "status", "--host", host, "--json") == 0
    assert command(root, "host", "bind", "--host", host, "--session", "check", "--json") == 0
    assert command(root, "skill", "validate", "--json") == 0
    for bad in ("领取=>task-execution", "领取->readonly-review", "领取->unknown"):
        entry.write_text(original.replace("领取->task-execution", bad))
        for args in (
            ["host", "status", "--host", host],
            ["host", "bind", "--host", host, "--session", "check"],
            ["skill", "validate"],
        ):
            capsys.readouterr()
            assert command(root, *args, "--json") != 0
            output = capsys.readouterr().out
            assert "task-execution" in output and str(entry.relative_to(root)) in output
            assert CURRENT_RULE_VERSION in output and "worker" in output


def install(paths):
    root = paths["root"]
    assert command(root, "install", "claude") == 0
    assert command(paths["contract"], "install", "designer", "--workspace-root", str(root)) == 0
    assert (
        command(
            paths["worker"],
            "install",
            "worker",
            "--workspace-root",
            str(root),
            "--contract-dir",
            str(paths["contract"]),
        )
        == 0
    )
    assert command(root, "install", "codex", "--workspace") == 0


@pytest.mark.parametrize("host", HOSTS)
def test_broken_skills(isolated_env, capsys, host):  # noqa: F811
    paths = _seed_workspace(isolated_env / "project", "demo", "production")
    install(paths)
    root = paths["worker"]
    _anchor(root, "check", role="worker", host=host, project_id="demo")
    missing, old, broken = [
        root / HOSTS[host] / "skills" / name / "SKILL.md" for name in NAMES["worker"]
    ]
    missing.unlink()
    old.write_text(old.read_text().replace(CURRENT_RULE_VERSION, "1.3.8"))
    broken.write_text(f"---\nname: [\nversion: {CURRENT_RULE_VERSION}\n---\n")
    for args in (
        ["host", "status", "--host", host],
        ["host", "bind", "--host", host, "--session", "check"],
        ["skill", "validate"],
    ):
        capsys.readouterr()
        assert command(root, *args, "--json") != 0
        output = capsys.readouterr().out
        assert not json.loads(output)["ok"]
        for path in (missing, old, broken):
            assert str(path.relative_to(root)) in output
        assert "1.3.8" in output and CURRENT_RULE_VERSION in output and "worker" in output
    assert command(root, "skill", "show", "self-verification") != 0


@pytest.mark.parametrize("damaged", HOSTS)
@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("task-execution", "SKILL_MISSING"),
        ("self-verification", "SKILL_VERSION_MISMATCH"),
        ("readonly-review", "SKILL_INVALID"),
        ("task-execution", "SKILL_INVALID"),
    ],
)
def test_both_hosts_check_each_copy(isolated_env, capsys, damaged, name, code):  # noqa: F811
    paths = _seed_workspace(isolated_env / "project", "demo", "production")
    install(paths)
    root = paths["worker"]
    commands = []
    for host in HOSTS:
        session = f"check-{host}"
        _anchor(root, session, role="worker", host=host, project_id="demo")
        commands.append(("host", "status", "--host", host))
        commands.append(("host", "bind", "--host", host, "--session", session))
    commands.append(("skill", "validate"))
    reviewer = root / ".claude/skills/reviewer/SKILL.md"
    reviewer.write_text(reviewer.read_text() + "custom reviewer\n")
    entry = root / "AGENTS.md"
    entry.write_text(entry.read_text().replace("（升级保留此区域内容）", "user content"))
    custom = {p: p.read_bytes() for p in (reviewer, entry)}
    path = root / HOSTS[damaged] / "skills" / name / "SKILL.md"
    original = path.read_bytes()

    def run(args, expected):
        capsys.readouterr()
        rc = command(root, *args, "--json")
        result = json.loads(capsys.readouterr().out)
        assert rc == expected, (args, rc, result.get("binding", {}).get("deny"))
        assert result["ok"] is (expected == 0)
        if args[1] == "status":
            snapshot = result["snapshot"]
            assert snapshot["metadata"]["host"] == "both"
            assert {s["host"] for s in snapshot["skills"]} == {args[3]}
        return result

    for args in commands:
        run(args, 0)
    if code == "SKILL_MISSING":
        path.unlink()
    elif code == "SKILL_VERSION_MISMATCH":
        path.write_bytes(original.replace(CURRENT_RULE_VERSION.encode(), b"1.3.8"))
    elif name == "task-execution":
        # Valid metadata and matching version, but the stop condition is reversed.
        altered = original.decode().replace("立即停写", "继续写入")
        assert altered.encode() != original
        path.write_text(altered)
    else:
        path.write_text(f"---\nname: [\nversion: {CURRENT_RULE_VERSION}\n---\n")
    for args in commands:
        result = run(args, 3 if args[0] == "host" else 1)
        if args[0] == "skill":
            errors = [row for row in result["results"] if row["errors"]]
            assert [(row["host"], row["name"]) for row in errors] == [(damaged, name)]
            message = errors[0]["errors"][0]
        else:
            if args[1] == "status":
                findings = result["snapshot"]["findings"]
            else:
                denial = result["binding"]["deny"]
                assert denial["reason"] == code
                findings = denial["context"]["findings"]
            (finding,) = findings
            assert finding["code"] == code and finding["host"] == damaged
            message = finding["message"]
        for part in (damaged, "worker", name, CURRENT_RULE_VERSION, str(path.relative_to(root)), "恢复"):
            assert part in message
        if code == "SKILL_VERSION_MISMATCH":
            assert "1.3.8" in message
    path.write_bytes(original)
    for args in commands:
        run(args, 0)
    assert {p: p.read_bytes() for p in custom} == custom


@pytest.mark.parametrize("legacy", [False, True])
def test_distribute_and_repair(isolated_env, capsys, legacy, monkeypatch):  # noqa: F811
    paths = _seed_workspace(isolated_env / "project", "demo", "production")
    monkeypatch.chdir(paths["root"])
    if not legacy:
        install(paths)
    for role, key in (("manager", "root"), ("designer", "contract"), ("worker", "worker")):
        root = paths[key]
        if legacy:
            _install_138_baseline(root, role=role, project_id="demo", project_kind="production")
            assert command(root, "upgrade") == 0
        reviewer = root / ".claude/skills/reviewer/SKILL.md"
        reviewer.write_text(reviewer.read_text() + "custom reviewer\n")
        agents = root / "AGENTS.md"
        agents.write_text(agents.read_text().replace("（升级保留此区域内容）", "user content"))
        originals = {p: p.read_bytes() for p in (agents, reviewer)}
        reviewer_agent = root / ".claude/agents/reviewer.md"
        reviewer_agent.write_text("local reviewer\n")
        originals[reviewer_agent] = reviewer_agent.read_bytes()
        skills = [
            root / base / "skills" / name / "SKILL.md"
            for name in NAMES[role]
            for base in HOSTS.values()
        ]
        for path in skills:
            originals[path] = path.read_bytes()
            path.unlink()
        assert command(root, "install", "codex") == 0
        assert {p: p.read_bytes() for p in originals} == originals
        for path in skills:
            path.unlink()
        assert command(root, "upgrade", "--dry-run") == 0
        assert not any(p.exists() for p in skills)
        for _ in range(2):
            assert command(root, "upgrade") == 0
            assert {p: p.read_bytes() for p in originals} == originals
        for host in HOSTS:
            capsys.readouterr()
            assert command(root, "host", "status", "--host", host, "--json") == 0
            snapshot = json.loads(capsys.readouterr().out)["snapshot"]
            assert any(
                set(e.get("skill_references", [])) == set(NAMES[role]) for e in snapshot["entries"]
            )
        assert command(root, "skill", "validate") == 0
        for name in NAMES[role]:
            capsys.readouterr()
            assert command(root, "skill", "show", name, "--json") == 0
            skill = json.loads(capsys.readouterr().out)
            assert skill["meta"]["roles"] == [role]
            assert skill["meta"]["version"] == CURRENT_RULE_VERSION
            assert "## 步骤" in skill["body"]
