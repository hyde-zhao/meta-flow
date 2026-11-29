"""R2-P4-T003（SP-07）：WIDP 模板、技能与安装分发一致性与负向矩阵。

覆盖：

- A1：contract 定稿模板 → source `templates/` → `templates.py` 嵌入（widp_templates）；
- A2：standards/skills/artifacts 增量分发：缺失补齐、未修改旧版更新、自定义不覆盖
  + `.new`/备份、只读报告、幂等、dry-run 不写；
- A3：全局 skills 发现（最低优先级）与项目同名覆盖；
- A4：工作区安装层（contract/templates|standards|skills）与嵌入一致、`mf doctor` 0 error。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
import yaml

from meta_flow import global_store, skills, template_sync, templates
from meta_flow.install import install_root, upgrade_project
from meta_flow.workspace import workspace_init

REPO = Path(__file__).resolve().parents[1]
TEMPLATES = REPO / "templates"
ARTIFACTS = (
    "DESIGN-PACKAGE.md",
    "RP.md",
    "DTP.md",
    "RELEASE.md",
    "SPEC-MODULE-MATRIX.md",
    "TASK.yaml",
    "WORK-PACKAGE.md",
    "VERIFICATION-RECORD.yaml",
)
DESIGN_SKILLS = (
    "design-intake.md",
    "spec-authoring.md",
    "spec-package-authoring.md",
    "spec-mapping.md",
)
# contract 中由 manager 定稿、T003 必须逐字节同步的模板（DP 由 SPEC/DP 定稿另测）。
CONTRACT_SYNCED = (
    "RP.md",
    "DTP.md",
    "RELEASE.md",
    "SPEC-MODULE-MATRIX.md",
    "TASK.yaml",
    "WORK-PACKAGE.md",
    "VERIFICATION-RECORD.yaml",
) + tuple(f"skills/{name}" for name in DESIGN_SKILLS)


def _contract_root() -> Path:
    override = os.environ.get("META_FLOW_CONTRACT_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return REPO.parent / "meta-flow-contract"


def _skill_files() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted((TEMPLATES / "skills").glob("*.md"))
    }


def test_widp_artifacts_source_and_embedded_are_identical():
    for name in ARTIFACTS:
        path = TEMPLATES / name
        assert path.is_file(), f"缺少 source 模板: {name}"
        assert templates.ARTIFACT_TEMPLATES[name] == path.read_text(
            encoding="utf-8"
        ), f"嵌入与 source 不一致: {name}"


def test_all_skills_source_and_embedded_are_identical_and_valid():
    shipped = _skill_files()
    for name, content in shipped.items():
        assert templates.SKILL_TEMPLATES[name] == content, f"嵌入与 source 不一致: {name}"
        if name.upper().startswith("INDEX"):
            continue
        assert skills.validate_skill(TEMPLATES / "skills" / name) == [], name
    for name in DESIGN_SKILLS:
        assert name in shipped


def test_dp_task_wp_vr_release_templates_carry_widp_schema():
    dp = templates.ARTIFACT_TEMPLATES["DESIGN-PACKAGE.md"]
    for marker in (
        "pipeline: WIDP",
        "requirements:",
        "mfps:",
        "specs:",
        "subprojects:",
        "spec_packages",
        "spec_acceptance",
        "manager_verdict",
    ):
        assert marker in dp, marker
    assert "related_reqs" not in dp and "related_specs" not in dp

    task = templates.ARTIFACT_TEMPLATES["TASK.yaml"]
    for marker in ("spec_package: SP-01", "spec_ids:", "spec_lite:", "scope:"):
        assert marker in task, marker

    wp = templates.ARTIFACT_TEMPLATES["WORK-PACKAGE.md"]
    for marker in ("design_package:", "spec_packages:", "tracking:", "verification:"):
        assert marker in wp, marker

    vr = templates.ARTIFACT_TEMPLATES["VERIFICATION-RECORD.yaml"]
    for marker in ("spec_package:", "spec_ids:", "work_items:", "task_refs:"):
        assert marker in vr, marker

    release = templates.ARTIFACT_TEMPLATES["RELEASE.md"]
    for marker in ("| step | executor | next_owner | evidence | gate |", "next_owner"):
        assert marker in release, marker

    rp = templates.ARTIFACT_TEMPLATES["RP.md"]
    for marker in ("工作项（WI）", "设计判定", "next_owner"):
        assert marker in rp, marker
    dtp = templates.ARTIFACT_TEMPLATES["DTP.md"]
    for marker in (
        "required outputs",
        "| O-id | artifact | path | schema | acceptance |",
        "expected_spec_packages",
        "design_gates",
    ):
        assert marker in dtp, marker


def test_contract_source_templates_are_synced():
    contract = _contract_root()
    if not (contract / "templates").is_dir():
        pytest.skip("contract 模板目录不可用")
    for relative in CONTRACT_SYNCED:
        source = TEMPLATES / relative
        target = contract / "templates" / relative
        assert target.is_file(), f"contract 缺少模板: {relative}"
        assert target.read_text(encoding="utf-8") == source.read_text(
            encoding="utf-8"
        ), f"contract/source 漂移: {relative}"


def test_contract_design_package_matches_when_manager_finalized():
    """DP 定稿为 manager 职责；contract 旧版时显式记录而非静默比较。

    T003 packet must_read 未包含 contract `templates/DESIGN-PACKAGE.md`，worker
    不得写 contract；source/嵌入/安装层由本文件其他用例保证 WIDP+SPM 结构。
    manager 更新 contract 副本后，本用例自动转为逐字节校验。
    """
    contract = _contract_root()
    target = contract / "templates" / "DESIGN-PACKAGE.md"
    if not target.is_file():
        pytest.skip("contract DESIGN-PACKAGE.md 不可用")
    text = target.read_text(encoding="utf-8")
    front_matter = text.startswith("---\n") and "type: design-package" in text.split(
        "\n---\n", 1
    )[0]
    if not front_matter:
        pytest.skip(
            "contract DESIGN-PACKAGE.md 仍是旧版（manager 待定稿；T003 不得写 contract）"
        )
    assert text == (TEMPLATES / "DESIGN-PACKAGE.md").read_text(encoding="utf-8")


def test_global_bootstrap_installs_templates_skills_and_is_idempotent(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    global_store.bootstrap()

    for name in ARTIFACTS:
        installed = home / "templates" / "artifacts" / name
        assert installed.read_text(encoding="utf-8") == templates.ARTIFACT_TEMPLATES[name]
    for name in DESIGN_SKILLS:
        installed = home / "templates" / "skills" / name
        assert installed.is_file()
        assert installed.read_text(encoding="utf-8") == templates.SKILL_TEMPLATES[name]
    assert (home / "templates" / "skills" / "spec-mapping.md").is_file()

    plan: dict = {}
    global_store.bootstrap(plan_out=plan)
    assert plan["templates"]["mutations"] == 0
    assert plan["templates"]["custom_skipped"] == []
    assert plan["templates"]["readonly"] == []


def _make_workspace(root: Path) -> Path:
    contract = root / "demo-contract"
    (contract / ".meta-flow").mkdir(parents=True)
    (contract / "workspace").mkdir(parents=True)
    (contract / ".meta-flow" / "role.yaml").write_text("role: manager\n", encoding="utf-8")
    (root / ".meta-flow").mkdir(parents=True, exist_ok=True)
    (root / ".meta-flow" / "workspace.yaml").write_text(
        yaml.safe_dump({"contract_dir": "demo-contract"}), encoding="utf-8"
    )
    return contract


def test_global_skills_discovered_with_project_override(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    global_store.bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    _make_workspace(root)

    names = {item["name"] for item in skills.discover_skills(root)}
    for name in ("design-intake", "spec-authoring", "spec-package-authoring", "spec-mapping"):
        assert name in names
    results = skills.validate_skills(root)
    assert results and all(not item["errors"] for item in results)

    custom = root / "skills" / "spec-mapping.md"
    custom.parent.mkdir()
    custom.write_text(
        "---\n"
        "name: spec-mapping\n"
        "roles: [designer]\n"
        "trigger: 项目覆盖\n"
        "inputs: [x]\n"
        "outputs: [y]\n"
        "read: [specs/]\n"
        "write: [specs/]\n"
        "---\n"
        "## 步骤\n1. x\n## 门禁\n- y\n## 失败/升级\n- BLOCKED\n"
        "## 证据\n- ledger\n## 反模式\n- 无\n",
        encoding="utf-8",
    )
    discovered = skills.discover_skills(root)
    first = next(item for item in discovered if item["name"] == "spec-mapping")
    assert Path(first["path"]) == custom


def test_sync_tree_negative_matrix(tmp_path):
    target = tmp_path / "artifacts"
    state = tmp_path / ".meta-flow" / "template-state.yaml"
    files = {"a.md": "a-v1\n", "b.md": "b-v1\n"}

    created = template_sync.sync_tree(
        "artifacts", files, target, state_path=state
    )
    assert created["created"] == ["a.md", "b.md"]
    assert (target / "a.md").read_text(encoding="utf-8") == "a-v1\n"
    assert state.is_file()

    again = template_sync.sync_tree("artifacts", files, target, state_path=state)
    assert again["mutations"] == 0
    assert again["unchanged"] == ["a.md", "b.md"]

    updated = template_sync.sync_tree(
        "artifacts",
        {"a.md": "a-v2\n", "b.md": "b-v1\n"},
        target,
        state_path=state,
    )
    assert updated["updated"] == ["a.md"]
    assert (target / "a.md").read_text(encoding="utf-8") == "a-v2\n"
    assert (target / "a.md.bak").read_text(encoding="utf-8") == "a-v1\n"

    (target / "b.md").write_text("custom\n", encoding="utf-8")
    custom = template_sync.sync_tree(
        "artifacts",
        {"a.md": "a-v2\n", "b.md": "b-v3\n"},
        target,
        state_path=state,
    )
    assert custom["custom_skipped"] == ["b.md"]
    assert (target / "b.md").read_text(encoding="utf-8") == "custom\n"
    assert (target / "b.md.new").read_text(encoding="utf-8") == "b-v3\n"

    readonly = target / "a.md"
    readonly.chmod(0o444)
    try:
        blocked = template_sync.sync_tree(
            "artifacts",
            {"a.md": "a-v4\n", "b.md": "b-v3\n"},
            target,
            state_path=state,
        )
    finally:
        readonly.chmod(0o644)
    assert blocked["readonly"] == ["a.md"]
    assert blocked["errors"]
    assert readonly.read_text(encoding="utf-8") == "a-v2\n"

    dry = template_sync.sync_tree(
        "artifacts",
        {"a.md": "a-v5\n", "b.md": "b-v4\n"},
        target,
        state_path=state,
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["updated"] == ["a.md"]
    assert dry["custom_skipped"] == ["b.md"]
    assert readonly.read_text(encoding="utf-8") == "a-v2\n"
    assert (target / "b.md").read_text(encoding="utf-8") == "custom\n"
    assert not (target / "a.md.bak").read_text(encoding="utf-8") == "a-v4\n"

    legacy_target = tmp_path / "legacy"
    legacy_target.mkdir()
    (legacy_target / "c.md").write_text("legacy-custom\n", encoding="utf-8")
    legacy = template_sync.sync_tree(
        "artifacts",
        {"c.md": "c-v1\n"},
        legacy_target,
        state_path=tmp_path / "legacy-state.yaml",
    )
    assert legacy["custom_skipped"] == ["c.md"]
    assert (legacy_target / "c.md.new").read_text(encoding="utf-8") == "c-v1\n"


def _snapshot(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        result[str(path.relative_to(root))] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return result


def test_workspace_init_distributes_and_upgrade_dry_run_does_not_write(
    tmp_path, monkeypatch
):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    global_store.bootstrap()
    project = tmp_path / "project"
    project.mkdir()
    install_root(project)
    workspace_init(project, "Demo")
    contract = project / "demo-contract"

    for relative in ARTIFACTS:
        assert (contract / "templates" / relative).read_text(
            encoding="utf-8"
        ) == templates.ARTIFACT_TEMPLATES[relative]
    for name in DESIGN_SKILLS:
        assert (contract / "skills" / name).is_file()
    assert (project / ".meta-flow" / "template-state.yaml").is_file()

    before = _snapshot(project)
    result = upgrade_project(project, dry_run=True)
    after = _snapshot(project)
    assert result["dry_run"] is True
    assert result["plan"]["global"] is not None
    assert before == after, "dry-run 不得写文件"

    real = upgrade_project(project)
    assert real["dry_run"] is False
    assert real["contract"]["distribution"]["summary"]["mutations"] == 0
