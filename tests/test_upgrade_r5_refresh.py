"""Compare a fresh Plan with Apply of the original plan after public inventory refresh."""

from dataclasses import replace
from pathlib import Path

import pytest
from test_upgrade_r5_support import (
    FaultRecorder,
    PowerLoss,
    host_session_evidence,
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
)

from meta_flow.upgrade_r5 import errors as err
from meta_flow.upgrade_r5.models import TARGET_VERSION

ENTRY = "CLAUDE.md"
PATHS = (
    ENTRY,
    ".claude/agents/worker.md",
    ".claude/settings.json",
    "AGENTS.md",
    ".codex/hooks.json",
)

# The clean 1.3.8 dual-host Worker has only the Claude reviewer and samples.
# In 1.5.2 each host gets its own skills, while the old samples stay in place.
PRESERVED = {f".claude/skills/skill-{name}/SKILL.md" for name in ("a", "b", "c")}
REPLACED = {
    *PATHS,
    ".meta-flow/install.yaml",
    ".meta-flow/anchors/worker.json",
    ".claude/skills/reviewer/SKILL.md",
}
CREATED = {
    f"{base}/skills/{name}/SKILL.md"
    for base in (".agents", ".claude")
    for name in ("task-execution", "self-verification", "readonly-review")
} | {".agents/skills/reviewer/SKILL.md"}


def assert_worker_upgrade(directory, root: Path) -> None:
    expected = [(p, "replace") for p in REPLACED] + [(p, "create") for p in CREATED]
    assert sorted((op.path, op.action) for op in directory.operations) == sorted(expected)
    assert sorted(directory.expected_write_set) == sorted(str(root / p) for p, _ in expected)


@pytest.mark.parametrize("source", ["register", "provider"])
@pytest.mark.parametrize("form", ["object", "mapping"])
@pytest.mark.parametrize(
    ("change", "path"),
    [(status, path) for status in ("stale", "unproven") for path in PATHS]
    + [
        (case, ENTRY)
        for case in (
            "same_path",
            "unknown",
            "both_stale",
            "static",
            "observed",
            "stale_pair",
            "unknown_pair",
            "conflict",
            "needs_migration",
        )
    ],
)
def test_refresh_before_apply(tmp_path: Path, source, form, change, path) -> None:
    actor = make_actor()
    a = make_directory(
        tmp_path, directory_id="A", host="both", dependency_group="pair", conclusion="direct"
    )
    peers = [make_directory(tmp_path, directory_id="B", host="both", dependency_group="pair")]
    if not change.endswith("_pair"):
        peers.append(make_directory(tmp_path, directory_id="C", host="both"))

    def observation(first):
        inventory = make_inventory("refresh", [first, *peers])
        return inventory.to_dict() if form == "mapping" else inventory

    current = observation(a)
    recorder = FaultRecorder()
    service = make_service(
        tmp_path,
        fault_hook=recorder,
        inventory_provider=(lambda _id: current) if source == "provider" else None,
    )
    if source == "register":
        service.register_inventory(current)
    target = service.registry.target_digest()
    roots = {d.directory_id: Path(d.root) for d in [a, *peers]}
    before = {key: snapshot(root) for key, root in roots.items()}
    original = service.plan("refresh", target, actor=actor)
    assert not original.has_conflicts_or_blockers
    assert original.directories.keys() == roots.keys()
    for key, root in roots.items():
        assert_worker_upgrade(original.directories[key], root)

    case = change.removesuffix("_pair")
    if case in ("unknown", "conflict", "needs_migration"):
        updated = replace(a, conclusion=case)
    else:
        entry = replace(
            a.entries[path],
            load_status={"both_stale": "stale", "same_path": "unproven"}.get(case, case),
            loaded_path=path if case == "same_path" else None,
        )
        updated = replace(
            a,
            entries={**a.entries, path: entry},
            load_status="stale" if case == "both_stale" else a.load_status,
        )
    current = observation(updated)
    if source == "register":
        service.register_inventory(current)
    fresh = service.plan("refresh", target, actor=actor)
    assert {key: snapshot(root) for key, root in roots.items()} == before
    assert not service.state_dir.exists()
    result = service.apply(original.plan_id, original.expected_manifest_digest, actor=actor)
    blockers = fresh.directories["A"].blockers
    rejected = {item["directory_id"]: item for item in result.rejected_directories}
    after = {key: snapshot(root) for key, root in roots.items()}
    changed = {
        key: [
            name
            for name in before[key]["files"].keys() | tree["files"].keys()
            if before[key]["files"].get(name) != tree["files"].get(name)
        ]
        for key, tree in after.items()
    }
    assert not result.authority_granted
    if case in ("observed", "static"):
        assert not fresh.has_conflicts_or_blockers and not rejected
        assert result.status == "applied_pending_reload"
        allowed = sorted(roots)
    else:
        assert blockers and not fresh.directories["A"].operations
        assert set(rejected) == {"A", "B"}
        assert rejected["B"]["code"] == err.REJECT_DEPENDENCY
        assert rejected["A"]["next_action"] == blockers[0].next_action
        assert "replan" in rejected["A"]["reason"].lower()
        if case in ("unknown", "conflict", "needs_migration"):
            assert rejected["A"]["code"] == err.REJECT_BLOCKER
            assert blockers[0].detail["conclusion"] == case
            assert case in rejected["A"]["reason"]
        else:
            assert blockers[0].code == err.BLOCKER_UNPROVEN_LOAD
            assert rejected["A"]["code"] == err.REJECT_LOAD_MISMATCH
            if case != "both_stale":
                assert path in rejected["A"]["reason"]
        assert before["A"] == after["A"] and before["B"] == after["B"]
        allowed = ["C"] if "C" in roots else []
        if allowed:
            assert result.status == "partial"
        else:
            assert result.status == "blocked" and result.run_id is None
            assert not service.state_dir.exists()

    assert result.applied_directories == allowed
    for key in allowed:
        assert_worker_upgrade(fresh.directories[key], roots[key])
    for key in roots:
        for sample in PRESERVED:
            assert after[key]["files"][sample] == before[key]["files"][sample]
    expected = sorted(p for k in allowed for p in original.directories[k].expected_write_set)
    assert sorted(result.write_set_actual) == expected
    assert not result.write_set_outside
    assert sorted(str(roots[k] / p) for k in roots for p in changed[k]) == expected
    allowed_ops = {op.op_id for k in allowed for op in original.directories[k].operations}
    assert {op_id for _, op_id in recorder.calls} == allowed_ops


@pytest.mark.parametrize("change", ["stale", "unproven", "unknown"])
def test_refresh_after_interruption(tmp_path: Path, change: str) -> None:
    actor = make_actor()
    service = make_service(tmp_path, fault_hook=FaultRecorder(crash_after_replace_count=1))
    directory = make_directory(tmp_path, directory_id="A", conclusion="direct")
    valid = make_inventory("refresh", [directory])
    service.register_inventory(valid)
    plan = service.plan("refresh", service.registry.target_digest(), actor=actor)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None

    if change == "unknown":
        updated = replace(directory, conclusion=change)
    else:
        entry = replace(directory.entries[ENTRY], load_status=change)
        updated = replace(directory, entries={**directory.entries, ENTRY: entry})
    invalid = make_inventory("refresh", [updated])
    service.register_inventory(invalid)
    interrupted = snapshot(tmp_path)
    reason = "unknown" if change == "unknown" else ENTRY
    for action in (service.resume, service.revert):
        result = action("run-0001", actor=actor)
        assert result.status == "blocked" and reason in result.message
        assert snapshot(tmp_path) == interrupted

    service.register_inventory(valid)
    assert service.resume("run-0001", actor=actor).status == "resumed_pending_reload"
    service.register_inventory(invalid)
    blocked = service.verify_reload(
        "run-0001",
        "reload",
        host_session_evidence(service, "run-0001", "reload", {"A": TARGET_VERSION}),
        actor=make_actor(session_id="reload"),
    )
    assert blocked.status == "blocked" and not blocked.authority_granted
    assert reason in blocked.mismatches[0]["reason"]
    service.register_inventory(valid)
    verified = service.verify_reload(
        "run-0001",
        "retry",
        host_session_evidence(service, "run-0001", "retry", {"A": TARGET_VERSION}),
        actor=make_actor(session_id="retry"),
    )
    assert verified.status == "verified" and verified.authority_granted
