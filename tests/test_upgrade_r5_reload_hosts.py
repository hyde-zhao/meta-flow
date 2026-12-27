"""R5-P3-T022 F4-R: per directory x run x host persisted dual-host reload.

Covers independent new sessions per host, order independence, restart
continuation from the ledger, stale/expired anchor invalidation, disk drift
invalidation and missing second-host failure without authorization.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_upgrade_r5_support import (
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    write_file,
)

from meta_flow.host_adapter import disk_probe_fixture
from meta_flow.state_store import StateStore
from meta_flow.upgrade_r5 import errors as err

TWO_HOSTS = ("claude-code", "codex")
PROJECT_ID = "meta-flow"
PROJECT_KIND = "meta-flow"


def _tools_for(host: str) -> dict[str, str]:
    prefix = "" if host == "claude-code" else "codex exec "
    return {
        "identity": f"{prefix}mf role --json",
        "claim": f"{prefix}mf task start",
        "verify": f"{prefix}mf task show --packet",
        "receipt": f"{prefix}mf task prompt",
        "handoff": f"{prefix}mf task submit --handoff",
    }


def _capabilities(host: str) -> dict[str, dict[str, Any]]:
    return {
        capability: {
            "tool": tool,
            "safe_equivalent": True,
            "semantics": capability,
        }
        for capability, tool in _tools_for(host).items()
    }


def _host_semantics() -> dict[str, dict[str, dict[str, Any]]]:
    return {host: _capabilities(host) for host in TWO_HOSTS}


def _host_evidence() -> dict[str, dict[str, str]]:
    return {
        "claude-code": {
            "settings_selection": ".claude/settings.json -> agent",
            "tool_events": "Claude Code tool events (isolated fixture)",
        },
        "codex": {
            "project_entry": "AGENTS.md project entry",
            "thread_events": "Codex thread events (isolated fixture)",
        },
    }


def _behavior() -> dict[str, Any]:
    return {
        "observed": True,
        "basis": "isolated_fixture",
        "events": [
            {
                "requirement": "isolated-authorized-read",
                "observed": "allow",
                "description": "读取获准材料",
            }
        ],
    }


def _probe_provider(role: str):
    def provider(dir_id: str, host: str, binding: Any, snapshot_obj: Any) -> dict[str, Any]:
        del dir_id, binding
        return disk_probe_fixture(
            snapshot_obj.root,
            role=role,
            host=host,
            project_kind=PROJECT_KIND,
            project_id=PROJECT_ID,
            behavior=_behavior(),
            capabilities=_capabilities(host),
            host_semantics=_host_semantics(),
            host_evidence=_host_evidence(),
            evidence_level="isolated",
        )

    return provider


def _write_session_anchor(
    root: Path,
    *,
    session_id: str,
    role: str,
    host: str,
    active: bool = True,
) -> None:
    lines = [
        f"role: {role}",
        f"host: {host}",
        f"project_id: {PROJECT_ID}",
        f"session_id: {session_id}",
        "source: session-start",
        f"root: {root}",
        f"active: {'true' if active else 'false'}",
        "updated_at: 2026-12-25T02:30:00+00:00",
    ]
    write_file(
        root / ".meta-flow" / "session-roles" / f"{session_id}.yaml",
        "\n".join(lines) + "\n",
    )


def _both_fresh_run(
    tmp_path: Path,
    *,
    directory_id: str,
    state_name: str,
    store_name: str,
) -> tuple[Any, Any, Path, Any, str]:
    store = StateStore(PROJECT_ID, tmp_path / store_name)
    directory = make_directory(
        tmp_path,
        directory_id=directory_id,
        role="worker",
        host="both",
        installed_version=None,
        with_business_docs=False,
    )
    root = Path(directory.root)
    service = make_service(tmp_path, state_name=state_name, store_adapter=store)
    inventory_id = f"inv-{state_name}"
    service.register_inventory(make_inventory(inventory_id, [directory]))
    actor = make_actor()
    plan = service.plan(
        inventory_id, service.registry.target_digest(), actor=actor
    )
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "applied_pending_reload"
    return store, service, root, applied, directory_id


def test_both_hosts_evidence_restart_order_and_reuse(tmp_path: Path) -> None:
    store, service, root, applied, dir_id = _both_fresh_run(
        tmp_path,
        directory_id="both-reverse",
        state_name="state-both-reverse",
        store_name="both-reverse.sqlite",
    )
    provider = _probe_provider("worker")
    _write_session_anchor(root, session_id="rev-codex", role="worker", host="codex")
    first = service.verify_reload_from_disk(
        applied.run_id,
        "rev-codex",
        actor=make_actor(session_id="rev-codex"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert first.status == "pending_host_evidence", first.mismatches
    assert first.authority_granted is False and first.block_cleared is False
    assert any(
        item.get("host") == "claude-code"
        and item.get("reason") == "host_evidence_pending"
        for item in first.mismatches
    )

    # Restart: new service and StateStore continue from the persisted ledger.
    store.close()
    restarted_store = StateStore(PROJECT_ID, tmp_path / "both-reverse.sqlite")
    restarted = make_service(
        tmp_path, state_name="state-both-reverse", store_adapter=restarted_store
    )
    _write_session_anchor(
        root, session_id="rev-claude", role="worker", host="claude-code"
    )
    final = restarted.verify_reload_from_disk(
        applied.run_id,
        "rev-claude",
        actor=make_actor(session_id="rev-claude"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert final.status == "verified", final.mismatches
    assert final.authority_granted is True and final.block_cleared is True
    assert {check["host"] for check in final.disk_host_checks} == {
        "claude-code",
        "codex",
    }
    assert {check["session_id"] for check in final.disk_host_checks} == {
        "rev-codex",
        "rev-claude",
    }
    ledger = restarted.state.read_ledger(applied.run_id)
    hosts = ledger["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts["codex"]["session_id"] == "rev-codex"
    assert hosts["claude-code"]["session_id"] == "rev-claude"
    assert {record["status"] for record in hosts.values()} == {"consumed"}

    # Consumed per-host evidence is not reused; a fresh single-host call is pending.
    _write_session_anchor(
        root, session_id="rev-claude-2", role="worker", host="claude-code"
    )
    again = restarted.verify_reload_from_disk(
        applied.run_id,
        "rev-claude-2",
        actor=make_actor(session_id="rev-claude-2"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert again.status == "pending_host_evidence", again.mismatches
    assert again.authority_granted is False and again.block_cleared is False
    ledger_again = restarted.state.read_ledger(applied.run_id)
    assert ledger_again["authority_granted"] is False
    hosts_again = ledger_again["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts_again["claude-code"]["status"] == "verified_pending"
    assert hosts_again["codex"]["status"] == "consumed"
    restarted_store.close()


def test_both_hosts_evidence_expires_with_stale_anchor(tmp_path: Path) -> None:
    store, service, root, applied, dir_id = _both_fresh_run(
        tmp_path,
        directory_id="both-expiry",
        state_name="state-both-expiry",
        store_name="both-expiry.sqlite",
    )
    provider = _probe_provider("worker")
    _write_session_anchor(
        root, session_id="exp-claude", role="worker", host="claude-code"
    )
    first = service.verify_reload_from_disk(
        applied.run_id,
        "exp-claude",
        actor=make_actor(session_id="exp-claude"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert first.status == "pending_host_evidence", first.mismatches
    _write_session_anchor(
        root,
        session_id="exp-claude",
        role="worker",
        host="claude-code",
        active=False,
    )
    _write_session_anchor(root, session_id="exp-codex", role="worker", host="codex")
    expired = service.verify_reload_from_disk(
        applied.run_id,
        "exp-codex",
        actor=make_actor(session_id="exp-codex"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert expired.status == "blocked"
    assert expired.authority_granted is False and expired.block_cleared is False
    assert any(
        item.get("host") == "claude-code"
        and item.get("reason") == "host_session_anchor_expired"
        for item in expired.mismatches
    )
    ledger = service.state.read_ledger(applied.run_id)
    hosts = ledger["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts["claude-code"]["status"] == "invalidated"
    assert hosts["claude-code"]["reason"] == "host_session_anchor_expired"
    assert "codex" not in hosts

    # Recovery requires a fresh independent session for the expired host.
    _write_session_anchor(
        root, session_id="exp-claude-2", role="worker", host="claude-code"
    )
    recovered_claude = service.verify_reload_from_disk(
        applied.run_id,
        "exp-claude-2",
        actor=make_actor(session_id="exp-claude-2"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert recovered_claude.status == "pending_host_evidence", recovered_claude.mismatches
    _write_session_anchor(root, session_id="exp-codex-2", role="worker", host="codex")
    recovered = service.verify_reload_from_disk(
        applied.run_id,
        "exp-codex-2",
        actor=make_actor(session_id="exp-codex-2"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert recovered.status == "verified", recovered.mismatches
    ledger = service.state.read_ledger(applied.run_id)
    hosts = ledger["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts["claude-code"]["session_id"] == "exp-claude-2"
    assert hosts["codex"]["session_id"] == "exp-codex-2"
    store.close()


def test_both_hosts_evidence_drift_invalidates_pending(tmp_path: Path) -> None:
    store, service, root, applied, dir_id = _both_fresh_run(
        tmp_path,
        directory_id="both-drift",
        state_name="state-both-drift",
        store_name="both-drift.sqlite",
    )
    provider = _probe_provider("worker")
    _write_session_anchor(
        root, session_id="drift-claude", role="worker", host="claude-code"
    )
    first = service.verify_reload_from_disk(
        applied.run_id,
        "drift-claude",
        actor=make_actor(session_id="drift-claude"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert first.status == "pending_host_evidence", first.mismatches
    role_file = root / ".claude/agents/worker.md"
    original = role_file.read_bytes()
    role_file.write_bytes(original + b"\ndrift\n")
    _write_session_anchor(root, session_id="drift-codex", role="worker", host="codex")
    drift = service.verify_reload_from_disk(
        applied.run_id,
        "drift-codex",
        actor=make_actor(session_id="drift-codex"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert drift.status == "blocked"
    assert drift.authority_granted is False and drift.block_cleared is False
    assert any(item.get("code") == err.REJECT_DRIFT for item in drift.mismatches)
    ledger = service.state.read_ledger(applied.run_id)
    hosts = ledger["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts["claude-code"]["status"] == "invalidated"
    assert "drift" in str(hosts["claude-code"]["reason"])
    assert "codex" not in hosts

    role_file.write_bytes(original)
    _write_session_anchor(
        root, session_id="drift-claude-2", role="worker", host="claude-code"
    )
    re_claude = service.verify_reload_from_disk(
        applied.run_id,
        "drift-claude-2",
        actor=make_actor(session_id="drift-claude-2"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert re_claude.status == "pending_host_evidence", re_claude.mismatches
    _write_session_anchor(root, session_id="drift-codex-2", role="worker", host="codex")
    re_final = service.verify_reload_from_disk(
        applied.run_id,
        "drift-codex-2",
        actor=make_actor(session_id="drift-codex-2"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert re_final.status == "verified", re_final.mismatches
    store.close()


def test_both_hosts_second_host_failure_does_not_authorize(
    tmp_path: Path,
) -> None:
    store, service, root, applied, dir_id = _both_fresh_run(
        tmp_path,
        directory_id="both-failure",
        state_name="state-both-failure",
        store_name="both-failure.sqlite",
    )
    provider = _probe_provider("worker")
    _write_session_anchor(
        root, session_id="fail-claude", role="worker", host="claude-code"
    )
    first = service.verify_reload_from_disk(
        applied.run_id,
        "fail-claude",
        actor=make_actor(session_id="fail-claude"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert first.status == "pending_host_evidence", first.mismatches
    agents_file = root / "AGENTS.md"
    original_agents = agents_file.read_bytes()
    original_mode = agents_file.stat().st_mode & 0o777
    agents_file.unlink()
    _write_session_anchor(root, session_id="fail-codex", role="worker", host="codex")
    failed = service.verify_reload_from_disk(
        applied.run_id,
        "fail-codex",
        actor=make_actor(session_id="fail-codex"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert failed.status == "blocked"
    assert failed.authority_granted is False and failed.block_cleared is False
    assert any(item.get("host") == "codex" for item in failed.mismatches)
    ledger = service.state.read_ledger(applied.run_id)
    assert ledger["authority_granted"] is False
    hosts = ledger["reload_host_evidence"][applied.run_id][dir_id]
    assert hosts["claude-code"]["status"] == "invalidated"
    assert hosts["claude-code"]["reason"] == "directory_integrity_drift"

    agents_file.write_bytes(original_agents)
    agents_file.chmod(original_mode)
    _write_session_anchor(
        root, session_id="fail-claude-2", role="worker", host="claude-code"
    )
    re_claude = service.verify_reload_from_disk(
        applied.run_id,
        "fail-claude-2",
        actor=make_actor(session_id="fail-claude-2"),
        probe_fixture_for=provider,
        host="claude-code",
    )
    assert re_claude.status == "pending_host_evidence", re_claude.mismatches
    _write_session_anchor(root, session_id="fail-codex-2", role="worker", host="codex")
    re_final = service.verify_reload_from_disk(
        applied.run_id,
        "fail-codex-2",
        actor=make_actor(session_id="fail-codex-2"),
        probe_fixture_for=provider,
        host="codex",
    )
    assert re_final.status == "verified", re_final.mismatches
    store.close()
