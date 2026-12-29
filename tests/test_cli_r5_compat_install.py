"""R5-P3-T031 compatibility/identity/upgrade regression tests.

Security card R5-P3-T031 negative-matrix nodes:
* N1 ``test_binding``  – subdirectory impersonation / cross-project / misbinding deny.
* N2 ``test_custom``   – forced upgrade must not silently drop custom content or backups.
* N3 ``test_rules``    – local stale global template cannot replace canonical rule entry.

All operations use isolated temporary HOME/META_FLOW_HOME and temporary
projects; no real installation, network, Git commit/push or external action.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import improve
from meta_flow.cli import main
from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULE_IDS,
    ROLE_RULES,
    bind_installed,
    load_session_from_anchor,
    read_install_snapshot,
    render_install_artifact,
    validate_install_artifacts,
)
from meta_flow.install import install_root, load_install_manifest
from meta_flow.upgrade_r5 import builtin_registry
from meta_flow.workspace import workspace_add_project, workspace_init


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("META_FLOW_HOME", str(home / ".meta-flow"))
    for name in (
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "MF_ROLE",
        "MF_ACTOR",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        result[path.relative_to(root).as_posix()] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return result


def _anchor(
    root: Path,
    session_id: str,
    *,
    role: str,
    host: str,
    project_id: str,
) -> Path:
    now = datetime.now(UTC).isoformat()
    lines = [
        "schema: 3",
        f"role: {role}",
        f"host: {host}",
        f"project_id: {project_id}",
        f"session_id: {session_id}",
        "source: session-start",
        f"root: {root}",
        "active: true",
        f"updated_at: {now}",
    ]
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] + ".yaml"
    path = root / ".meta-flow" / "session-roles" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _setup_manager_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    _isolate(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    assert main(["upgrade", "--project-dir", str(project)]) == 0
    workspace = yaml.safe_load(
        (project / ".meta-flow" / "workspace.yaml").read_text(encoding="utf-8")
    )
    contract = project / str(workspace["contract_dir"])
    return project, contract


def test_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """N1: identity comes from the controlled manifest, not directory names."""
    _isolate(tmp_path, monkeypatch)
    project = tmp_path / "ws"
    project.mkdir()
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")

    alpha = project / "alpha"
    contract = project / "demo-contract"
    install_yaml = alpha / ".meta-flow" / "install.yaml"
    state_yaml = alpha / ".meta-flow" / "install-state.yaml"
    assert install_yaml.is_file()
    assert state_yaml.is_file()
    canonical_before = install_yaml.read_bytes()
    state_before = state_yaml.read_bytes()
    assert b"workspace_root" not in canonical_before
    assert b"project_id: demo" in canonical_before
    canonical_artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "worker", "claude-code", "production", "demo"
    )
    assert canonical_artifact.ok
    assert (
        canonical_before
        == canonical_artifact.file_map()[".meta-flow/install.yaml"].content
    )
    legacy_manifest = load_install_manifest(alpha)
    assert legacy_manifest["project_id"] == "demo"
    assert legacy_manifest["workspace_root"] == str(project.resolve())

    # Positive: canonical subproject resolves workspace identity, not dir name.
    assert improve.project_identity(alpha) == ("demo", "production", alpha.resolve())
    assert improve.namespace_kind(alpha) == "production"

    monkeypatch.chdir(alpha)
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["improve", "new", "--local", "--title", "本地兼容改进"]) == 0
    mfp = alpha / ".meta-flow" / "improvements" / "MFP-demo-0001.yaml"
    assert mfp.is_file()
    assert not (
        alpha / ".meta-flow" / "improvements" / "MFP-0001.yaml"
    ).exists()
    data = yaml.safe_load(mfp.read_text(encoding="utf-8"))
    assert data["id"] == "MFP-demo-0001"
    assert data["source"]["project"] == "demo"
    assert data["source"]["project_id"] == "demo"

    log = contract / "state" / "READ-LOG.ndjson"
    records = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        item.get("tool") == "mf improve new --local"
        and item.get("path") == str(mfp)
        for item in records
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert main(["context", "log", "--project-dir", str(project), "--json"]) == 0
    queried = json.loads(capsys.readouterr().out)
    assert any(
        item.get("tool") == "mf improve new --local"
        and item.get("path") == str(mfp)
        for item in queried
    )

    # Canonical manifest bytes/digest and legacy binding state remain untouched.
    assert install_yaml.read_bytes() == canonical_before
    assert state_yaml.read_bytes() == state_before
    snapshot = read_install_snapshot(
        alpha,
        role="worker",
        host="claude-code",
        project_id="demo",
        project_kind="production",
    )
    assert snapshot.ok, snapshot.findings

    # Legacy schema1 install (no install-state) still resolves workspace binding.
    legacy_ws = tmp_path / "legacy-ws"
    legacy_alpha = legacy_ws / "legacy-alpha"
    _write_yaml(
        legacy_ws / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": "demo",
            "project_kind": "production",
            "contract_dir": "legacy-contract",
            "subprojects": [
                {
                    "id": "legacy-alpha",
                    "path": "legacy-alpha",
                    "delivery": "legacy-alpha",
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        legacy_alpha / ".meta-flow" / "install.yaml",
        {
            "schema": 1,
            "role": "worker",
            "project_id": "demo",
            "project_kind": "production",
            "install_scope": "subproject",
            "workspace_root": str(legacy_ws),
            "contract_dir": str(legacy_ws / "legacy-contract"),
        },
    )
    assert improve.project_identity(legacy_alpha) == (
        "demo",
        "production",
        legacy_alpha.resolve(),
    )
    assert improve.namespace_kind(legacy_alpha) == "production"

    # Negative: manifest/workspace identity mismatch is denied (错绑).
    mis_ws = tmp_path / "mis-ws"
    mis_alpha = mis_ws / "mis-alpha"
    _write_yaml(
        mis_ws / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": "demo",
            "project_kind": "production",
            "contract_dir": "mis-contract",
            "subprojects": [
                {
                    "id": "mis-alpha",
                    "path": "mis-alpha",
                    "delivery": "mis-alpha",
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        mis_alpha / ".meta-flow" / "install-state.yaml",
        {
            "schema": 1,
            "role": "worker",
            "project_id": "alien",
            "project_kind": "production",
            "workspace_root": str(mis_ws),
            "contract_dir": str(mis_ws / "mis-contract"),
            "r5_canonical": True,
        },
    )
    _write_yaml(
        mis_alpha / ".meta-flow" / "install.yaml",
        {
            "version": CURRENT_RULE_VERSION,
            "project_id": "alien",
            "project_kind": "production",
            "project_type": "production",
            "role": "worker",
            "host": "claude-code",
            "install_scope": "subproject",
            "schema": 3,
            "rule_version": CURRENT_RULE_VERSION,
        },
    )
    with pytest.raises(improve.ImproveError) as misbound:
        improve.project_identity(mis_alpha)
    assert "绑定不一致" in str(misbound.value)
    with pytest.raises(improve.ImproveError) as kind_mismatch:
        improve.project_kind(mis_alpha)
    assert "绑定不一致" in str(kind_mismatch.value)

    # Negative: canonical install.yaml vs legacy state identity mismatch (错绑).
    canon_mis = tmp_path / "canon-mis"
    canon_alpha = canon_mis / "canon-alpha"
    _write_yaml(
        canon_mis / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": "demo",
            "project_kind": "production",
            "contract_dir": "canon-contract",
            "subprojects": [
                {
                    "id": "canon-alpha",
                    "path": "canon-alpha",
                    "delivery": "canon-alpha",
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        canon_alpha / ".meta-flow" / "install-state.yaml",
        {
            "schema": 1,
            "role": "worker",
            "project_id": "demo",
            "project_kind": "production",
            "workspace_root": str(canon_mis),
            "contract_dir": str(canon_mis / "canon-contract"),
            "r5_canonical": True,
        },
    )
    _write_yaml(
        canon_alpha / ".meta-flow" / "install.yaml",
        {
            "version": CURRENT_RULE_VERSION,
            "project_id": "other",
            "project_kind": "production",
            "project_type": "production",
            "role": "worker",
            "host": "claude-code",
            "install_scope": "subproject",
            "schema": 3,
            "rule_version": CURRENT_RULE_VERSION,
        },
    )
    with pytest.raises(improve.ImproveError) as canonical_mismatch:
        improve.project_identity(canon_alpha)
    # The local installation check can reject the conflicting pair before
    # canonical workspace resolution. Both diagnostics identify this boundary.
    message = str(canonical_mismatch.value)
    assert "canonical 清单" in message or (
        "install.yaml project_id=other" in message
        and "本地安装状态 project_id=demo 不一致" in message
    )

    # Negative: subdirectory cannot impersonate workspace/registered subproject.
    rogue = project / "rogue"
    rogue.mkdir()
    with pytest.raises(improve.ImproveError) as unregistered:
        improve.project_identity(rogue)
    assert "缺少自身安装清单" in str(unregistered.value)
    _write_yaml(
        rogue / ".meta-flow" / "install-state.yaml",
        {
            "schema": 1,
            "role": "worker",
            "project_id": "demo",
            "project_kind": "production",
            "workspace_root": str(project),
            "contract_dir": str(contract),
            "r5_canonical": True,
        },
    )
    with pytest.raises(improve.ImproveError) as rogue_registered:
        improve.project_identity(rogue)
    assert "未在 workspace.yaml 注册" in str(rogue_registered.value)

    # Negative: contract root without registered identity is denied (缺失).
    bad_contract = tmp_path / "bad-contract"
    (bad_contract / ".meta-flow").mkdir(parents=True)
    (bad_contract / "workspace").mkdir()
    (bad_contract / ".meta-flow" / "role.yaml").write_text(
        "role: manager\n", encoding="utf-8"
    )
    with pytest.raises(improve.ImproveError) as missing_identity:
        improve.project_identity(bad_contract)
    assert "contract 缺少已注册 project_id" in str(missing_identity.value)

    # Negative: cross-project MFP ID is denied (串项目).
    with pytest.raises(improve.ImproveError) as cross_project:
        improve.find_improvement(alpha, "MFP-other-0001")
    assert "MFP 项目段 other" in str(cross_project.value)


def test_custom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N2: forced upgrade preserves user content, skills and existing backups."""
    project, contract = _setup_manager_project(tmp_path, monkeypatch)
    mirror = project / ".claude" / "agents" / "manager.md"
    old_mirror = mirror.read_text(encoding="utf-8")
    assert "（升级保留此区域内容）" in old_mirror
    assert f"rule-version: {CURRENT_RULE_VERSION}" in old_mirror
    custom_user = "用户区：升级必须保留。"
    old_mirror = old_mirror.replace("（升级保留此区域内容）", custom_user)
    old_mirror = old_mirror.replace(
        f"rule-version: {CURRENT_RULE_VERSION}", "rule-version: 1.3.8"
    )
    mirror.write_text(old_mirror, encoding="utf-8")

    # A customized file left by a previous version is outside the new install set.
    previous = builtin_registry().target_manifest("1.5.1", "manager", "claude-code", "production", "demo")
    rel = ".claude/skills/skill-a/SKILL.md"
    skill = project / rel
    assert not skill.exists()
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill_custom = previous[rel].content.decode("utf-8") + "\n<!-- 用户定制技能 -->\n"
    skill.write_text(skill_custom, encoding="utf-8")
    reviewer = project / ".claude" / "skills" / "reviewer" / "SKILL.md"
    reviewer_custom = (
        reviewer.read_text(encoding="utf-8") + "\n<!-- 受保护 reviewer 定制 -->\n"
    )
    reviewer.write_text(reviewer_custom, encoding="utf-8")
    settings_path = project / ".claude" / "settings.json"
    settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
    settings_data["customUserSetting"] = {"keep": True}
    settings_path.write_text(
        json.dumps(settings_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    settings_before = settings_path.read_bytes()
    existing_backup = mirror.with_suffix(mirror.suffix + ".bak")
    existing_backup.write_text("# 既有备份保留\n", encoding="utf-8")
    existing_sidecar = mirror.with_suffix(mirror.suffix + ".new")
    existing_sidecar.write_text("# 既有新模板副本保留\n", encoding="utf-8")
    contract_custom = contract / "standards" / "CONTEXT.md"
    contract_custom.write_text("# 项目自定义标准\n保留。\n", encoding="utf-8")
    contract_before = _tree_digest(contract)

    # Negative: upgrade without --force refuses to overwrite custom content.
    assert main(["upgrade", "--project-dir", str(project)]) != 0
    assert mirror.read_text(encoding="utf-8") == old_mirror
    assert skill.read_text(encoding="utf-8") == skill_custom
    assert reviewer.read_text(encoding="utf-8") == reviewer_custom
    assert settings_path.read_bytes() == settings_before
    assert existing_backup.read_text(encoding="utf-8") == "# 既有备份保留\n"
    assert existing_sidecar.read_text(encoding="utf-8") == "# 既有新模板副本保留\n"
    assert not mirror.with_suffix(mirror.suffix + ".bak.1").exists()
    assert _tree_digest(contract) == contract_before

    # Positive: --force writes canonical rules but preserves custom/user/backups.
    assert main(["upgrade", "--project-dir", str(project), "--force"]) == 0
    mirrored = mirror.read_text(encoding="utf-8")
    assert ROLE_RULES["manager"]["G"] in mirrored
    for rule_id in ("M1", "M2", "M3", "M4"):
        assert ROLE_RULES["manager"][rule_id] in mirrored
    assert f"rule-version: {CURRENT_RULE_VERSION}" in mirrored
    assert mirrored.count(custom_user) == 1
    assert skill.read_text(encoding="utf-8") == skill_custom
    assert reviewer.read_text(encoding="utf-8") == reviewer_custom
    settings_after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings_after.get("customUserSetting") == {"keep": True}
    assert settings_after.get("agent") == "manager"
    assert existing_backup.read_text(encoding="utf-8") == "# 既有备份保留\n"
    assert existing_sidecar.read_text(encoding="utf-8") == "# 既有新模板副本保留\n"
    assert (
        mirror.with_suffix(mirror.suffix + ".bak.1").read_text(encoding="utf-8")
        == old_mirror
    )
    # Contract sync only preserves existing contract files (possible .new sidecar);
    # no pre-existing contract file content is modified.
    contract_after = _tree_digest(contract)
    for relative, digest in contract_before.items():
        assert contract_after.get(relative) == digest, relative
    assert (
        contract_custom.read_text(encoding="utf-8")
        == "# 项目自定义标准\n保留。\n"
    )


def test_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N3: stale local global templates cannot replace canonical rule entries."""
    home = _isolate(tmp_path, monkeypatch)
    project = tmp_path / "project"
    (project / ".meta-flow").mkdir(parents=True)
    contract = project / "project-contract"
    (contract / "workspace").mkdir(parents=True)
    _write_yaml(
        project / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": "demo",
            "project_kind": "production",
            "contract_dir": "project-contract",
            "subprojects": [],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {
            "project": {
                "id": "demo",
                "name": "Demo",
                "kind": "production",
            },
            "subprojects": [],
        },
    )
    _write_yaml(
        contract / ".meta-flow" / "role.yaml",
        {"role": "manager", "project_id": "demo", "project_kind": "production"},
    )
    (contract / "workspace" / "CLAUDE.md").write_text(
        "# Contract workspace\n", encoding="utf-8"
    )
    assert main(["bootstrap"]) == 0
    global_home = home / ".meta-flow"
    old_global_manager = (
        "# 旧本地全局 manager 模板\n旧规则正文-不得成为权威入口\n"
    )
    (global_home / "agents").mkdir(parents=True, exist_ok=True)
    (global_home / "agents" / "manager.md").write_text(
        old_global_manager, encoding="utf-8"
    )
    (global_home / "templates").mkdir(parents=True, exist_ok=True)
    (global_home / "templates" / "CLAUDE.manager.md").write_text(
        "# 旧本地 CLAUDE manager 模板\n", encoding="utf-8"
    )

    assert main(["install", "claude", "--project-dir", str(project)]) == 0
    assert main(["upgrade", "--project-dir", str(project), "--force"]) == 0
    project_id = "demo"
    project_kind = "production"

    claude_artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "manager", "claude-code", project_kind, project_id
    )
    assert claude_artifact.ok, claude_artifact.deny
    mirror = project / ".claude" / "agents" / "manager.md"
    claude_text = mirror.read_text(encoding="utf-8")
    assert (
        claude_text
        == claude_artifact.file_map()[".claude/agents/manager.md"].text
    )
    assert old_global_manager not in claude_text
    assert (global_home / "agents" / "manager.md").read_text(
        encoding="utf-8"
    ) == old_global_manager
    for rule_id in ROLE_RULE_IDS["manager"]:
        assert ROLE_RULES["manager"][rule_id] in claude_text
    claude_validation = validate_install_artifacts(claude_artifact, project)
    assert claude_validation.ok, claude_validation.findings

    assert main(["install", "codex", "--project-dir", str(project), "--workspace"]) == 0
    both_artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "manager", "both", project_kind, project_id
    )
    assert both_artifact.ok, both_artifact.deny
    agents_text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert agents_text == both_artifact.file_map()["AGENTS.md"].text
    assert old_global_manager not in agents_text
    for rule_id in ROLE_RULE_IDS["manager"]:
        assert ROLE_RULES["manager"][rule_id] in agents_text
    validation = validate_install_artifacts(both_artifact, project)
    assert validation.ok, validation.findings
    for host in ("claude-code", "codex"):
        snapshot = read_install_snapshot(
            project,
            role="manager",
            host=host,
            project_id=project_id,
            project_kind=project_kind,
        )
        assert snapshot.ok, (host, snapshot.findings)

    # Negative: local stale global template replacing the canonical entry is denied.
    canonical_bytes = mirror.read_bytes()
    mirror.write_text(old_global_manager, encoding="utf-8")
    bad_validation = validate_install_artifacts(both_artifact, project)
    assert bad_validation.ok is False
    assert bad_validation.findings
    _anchor(
        project,
        "sess-n3-manager",
        role="manager",
        host="claude-code",
        project_id=project_id,
    )
    session = load_session_from_anchor(
        project,
        "sess-n3-manager",
        role="manager",
        host="claude-code",
        project_id=project_id,
    )
    assert session is not None
    binding = bind_installed(
        project, role="manager", host="claude-code", session=session
    )
    assert binding.ok is False
    assert binding.deny is not None
    assert binding.deny.reason
    mirror.write_bytes(canonical_bytes)
