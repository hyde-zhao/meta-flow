"""Three-way document merge and permission/per-file conflict rules."""

from __future__ import annotations

import os
from pathlib import Path

from test_upgrade_r5_support import (
    customise_managed_section,
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
)

from meta_flow.upgrade_r5 import builtin_registry, documents
from meta_flow.upgrade_r5 import errors as err


def _marker_doc(body: str, user: str = "默认用户区") -> bytes:
    return (
        "# 文档\n\n"
        "<!-- mf:managed:start id=body -->\n"
        f"{body}\n"
        "<!-- mf:managed:end id=body -->\n"
        "<!-- mf:user:start id=custom -->\n"
        f"{user}\n"
        "<!-- mf:user:end id=custom -->\n"
    ).encode()


def test_merge_different_sections_preserves_user_digest() -> None:
    base = _marker_doc("规则 v1")
    current = _marker_doc("规则 v1", user="用户编辑区")
    candidate = _marker_doc("规则 v2", user="默认用户区")
    outcome = documents.three_way_merge(base, current, candidate)
    assert outcome.ok and outcome.changed
    assert outcome.merged is not None
    text = outcome.merged.decode("utf-8")
    assert "规则 v2" in text and "用户编辑区" in text
    assert "默认用户区" not in text
    assert outcome.user_section_digest
    parsed_current = documents.parse_document(current)
    assert documents._user_content_digest(
        documents._logical_blocks(parsed_current)
    ) == outcome.user_section_digest
    assert "body" in outcome.merged_sections


def test_merge_same_section_conflict() -> None:
    base = _marker_doc("规则 v1")
    current = _marker_doc("用户也改规则")
    candidate = _marker_doc("规则 v2")
    outcome = documents.three_way_merge(base, current, candidate)
    assert not outcome.ok
    assert outcome.code == err.CONFLICT_SAME_SECTION
    assert outcome.conflict_section == "body"


def test_merge_candidate_cannot_modify_user_section() -> None:
    base = _marker_doc("规则 v1")
    current = _marker_doc("规则 v1")
    candidate = _marker_doc("规则 v2", user="工具篡改用户区")
    outcome = documents.three_way_merge(base, current, candidate)
    assert not outcome.ok
    assert outcome.code == err.CONFLICT_TOOL_MODIFIED_USER


def test_merge_missing_baseline_unparseable_and_structure_conflict() -> None:
    base = _marker_doc("规则 v1")
    current = _marker_doc("规则 v1", user="u")
    candidate = _marker_doc("规则 v2")
    assert documents.three_way_merge(None, current, candidate).code == (
        err.CONFLICT_MISSING_BASELINE
    )
    broken = b"<!-- mf:managed:start id=body -->\nno end\n"
    outcome = documents.three_way_merge(base, current, broken)
    assert not outcome.ok and outcome.code == err.CONFLICT_UNPARSEABLE
    current_broken = b"<!-- mf:user:start id=x -->\nunterminated\n"
    outcome2 = documents.three_way_merge(base, current_broken, candidate)
    assert not outcome2.ok and outcome2.code == err.CONFLICT_UNPARSEABLE
    # Adding another user section changes structure on current side.
    restructured = _marker_doc("规则 v1", user="u") + (
        b"<!-- mf:user:start id=extra -->\nxtra\n<!-- mf:user:end id=extra -->\n"
    )
    outcome3 = documents.three_way_merge(base, restructured, candidate)
    assert not outcome3.ok and outcome3.code == err.CONFLICT_STRUCTURE


def test_customizable_only_user_section_changes_allowed() -> None:
    base = _marker_doc("规则 v1")
    current = _marker_doc("规则 v1", user="用户改")
    assert documents.current_only_changed_user_sections(base, current) is True
    current_managed = _marker_doc("规则 v1 用户改")
    assert documents.current_only_changed_user_sections(base, current_managed) is False
    plain_base = b"plain v1\n"
    plain_current = b"plain v2\n"
    assert documents.current_only_changed_user_sections(plain_base, plain_current) is False


def test_plan_same_section_conflict_stops_directory(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-conflict", installed_version="1.3.8")
    root = Path(directory.root)
    customise_managed_section(root / "CLAUDE.md", "入口规则版本 1.3.8", "入口规则版本 1.3.8 用户改动")
    before = snapshot(root)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-c", [directory]))
    plan = service.plan("inv-c", registry.target_digest("1.5.0"), actor=actor)
    dp = plan.directories["worker-conflict"]
    conflict = next(c for c in dp.conflicts if c.path == "CLAUDE.md")
    assert conflict.code == err.CONFLICT_SAME_SECTION
    assert dp.operations == []
    assert plan.write_set == []
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert snapshot(root) == before
    assert not (tmp_path / "state").exists()


def test_plan_rejects_symlink_escape(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-symlink", installed_version="1.3.8")
    root = Path(directory.root)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("outside content\n", encoding="utf-8")
    victim = root / ".claude/agents/worker.md"
    victim.unlink()
    victim.symlink_to(outside)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-link", [directory]))
    plan = service.plan("inv-link", registry.target_digest("1.5.0"), actor=actor)
    dp = plan.directories["worker-symlink"]
    conflict = next(c for c in dp.conflicts if c.path == ".claude/agents/worker.md")
    assert conflict.code == err.CONFLICT_UNSAFE_PATH
    assert dp.operations == [] and plan.write_set == []
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert outside.read_text(encoding="utf-8") == "outside content\n"
    assert victim.is_symlink()


def test_plan_permission_diff_not_auto_merged(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-perm", installed_version="1.3.8")
    root = Path(directory.root)
    os.chmod(root / ".claude/settings.json", 0o600)
    before = snapshot(root)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-p", [directory]))
    plan = service.plan("inv-p", registry.target_digest("1.5.0"), actor=actor)
    dp = plan.directories["worker-perm"]
    conflict = next(c for c in dp.conflicts if c.path == ".claude/settings.json")
    assert conflict.code == err.CONFLICT_PERMISSION_DIFF
    assert plan.write_set == []
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert snapshot(root) == before
