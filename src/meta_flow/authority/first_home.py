"""Local first-home registration. Business generations are never lease generations."""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import local_control
from .clock import iso
from .errors import AuthorityDenied, Code
from .models import canonical_json, digest_mapping, sha256_hex
from .registry import registry_db_path


def _require(ok: bool, rule: str) -> None:
    if not ok:
        raise AuthorityDenied(
            "首次登记证据不足、已失效或存在其他写点",
            code=Code.READ_ONLY_NO_AUTHORITY_PROOF,
            obj="local authority",
            rule=rule,
            alternative="保持只读，核实受保护登记和原始来源，已有登记走交接或旧端隔离",
            evidence=rule,
        )


def _identity(paths):
    registered = registry_db_path(paths.project_id, paths.protected_dir)
    identity: dict[str, Any] = {
        "project": paths.project_id,
        "registry": str(registered),
        "db": str(paths.db_path),
    }
    for name, path in (("registry", registered), ("db", paths.db_path)):
        _require(
            path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
            "original_local_files",
        )
        stat = path.stat()
        identity[name + "Identity"] = [stat.st_dev, stat.st_ino]
    return identity


def home_index(project: str) -> Path:
    return Path.home() / ".meta-flow" / "writer-homes" / (sha256_hex(project) + ".json")


def check_local_home(
    paths, registry=None, *, reserve: bool = False, required: bool = False
) -> None:
    """Pin one private database pair per local account, independent of --store-root."""
    base = Path.home() / ".meta-flow"
    pin = home_index(paths.project_id)
    registered = registry_db_path(paths.project_id, paths.protected_dir)
    default = registry_db_path(
        paths.project_id, base / "projects" / paths.project_home.name / "protected"
    )
    _require(default == registered or not default.exists(), "existing_default_registry")
    # A host cutover order also fences old, unindexed custom roots before
    # opening them. Its expiry never releases a competing writer.
    try:
        audit, _ = local_control.record(paths.project_id, "cutover")
        _require(audit["candidate"]["home"] == _identity(paths), "exclusive_cutover_target")
    except FileNotFoundError:
        pass
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise OSError("invalid host cutover record") from exc
    if not reserve and not pin.exists():
        _require(not required, "missing_local_home_index")
        return
    _require(
        not pin.is_symlink()
        and not pin.parent.is_symlink()
        and not pin.resolve().is_relative_to(paths.project_dir),
        "private_home_index",
    )
    identity = _identity(paths)
    if reserve and not pin.exists():
        pin.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = pin.with_suffix("." + secrets.token_hex(16))
        try:
            with tmp.open("x", encoding="utf8") as handle:
                json.dump(
                    {
                        "home": identity,
                        "signature": registry.sign(canonical_json(identity).encode()),
                    },
                    handle,
                )
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp, pin)
            except FileExistsError:
                pass
            fd = os.open(pin.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)
    try:
        saved = json.loads(pin.read_text(encoding="utf8"))
        _require(saved["home"] == identity, "single_local_writer")
        if registry is not None:
            _require(
                registry.verify_signature(canonical_json(identity).encode(), saved["signature"]),
                "same_protected_registry",
            )
    except (KeyError, ValueError, TypeError) as exc:
        raise OSError("invalid protected home index") from exc


def _pristine(conn, meta):
    _require(
        meta["state"] == "uninitialized"
        and meta["home_generation"] == "0"
        and meta["fence"] == "0"
        and not meta["last_clock_at"],
        "no_previous_home",
    )
    for table in (
        "homes",
        "moves",
        "activations",
        "consumed_challenges",
        "leases",
        "revocations",
        "handoffs",
        "external_actions",
        "heartbeats",
        "renew_log",
        "events",
    ):
        _require(
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None, f"empty_{table}"
        )


def _matches_legacy_view(view_seq, snapshot, source, flow):
    """Legacy receipts recorded either the store or the projected GoalView watermark."""
    if type(view_seq) is not int or view_seq not in (3, 4):
        return False
    if view_seq == snapshot["seq"]:
        return True

    # Replay the two inputs of the original CLI view, without opening artifacts.
    # TaskFlow was loaded before the lock, so bind it to the verified task first.
    from ..goal_view import GoalView

    tasks = flow.tasks()
    if (
        len(tasks) != 1
        or digest_mapping(tasks[0].to_dict()) != source["taskDigest"]
        or tasks[0].evidence_refs
        or flow.list_outcomes()
    ):
        return False
    view = GoalView(source["project"])
    view.ApplyStateSnapshot(snapshot)
    projected = view.ApplyTaskFlow(flow)
    facts = view.snapshot_source(projected.snapshot_id)
    return (
        projected.generation == source["generation"]
        and projected.seq == view_seq
        and facts is not None
        and facts.open_task_ids() == {source["taskId"]}
    )


def _verify_legacy(runtime, candidate, digests, marker_type):
    """Compare the historical receipts against the locked, replayed source."""
    home, source = candidate["home"], candidate["source"]
    project, task_id = source["project"], source["taskId"]

    def original(name):
        raw = local_control.exhibit(project, name)
        _require(sha256_hex(raw) == digests[name], "legacy_" + name)
        return raw

    # The pre-migration audit and post-migration maintenance receipt predate
    # our inode pin. Check whole path tokens, never a common path prefix.
    marker = {"file": candidate["originalMarkerSha256"], "core": candidate["marker"]}
    records = [original("custody.raw")]
    for name in ("command-audit.raw", "maintenance.raw"):
        text = original(name).decode()
        records.append(text.encode())
        tokens = [home["db"], home["registry"]]
        if name == "maintenance.raw":
            tokens.append(marker[marker_type])
        for token in tokens:
            _require(
                re.search(
                    r"""(?:^|[\s'":=,\[])""" + re.escape(token) + r"""(?=$|[\s'",}\]])""", text
                )
                is not None,
                "historical_pair_" + name,
            )
    _require(len(set(records)) == 3, "distinct_historical_pairing")
    rows = {}
    for name, seq in (("before-resume-0426/r5-snapshot.json", 0), ("production-snapshot.json", 3)):
        receipt = json.loads(original(name))
        snapshot = runtime.state_store.snapshot(
            project, at=seq, actor=runtime.binding.actor_id, session=runtime.binding.session_id
        )
        _require(
            receipt["ok"] is True
            and receipt["project"] == project
            and receipt["dbPath"] == home["db"]
            and canonical_json(receipt["snapshot"]) == canonical_json(snapshot),
            "historical_snapshot_" + str(seq),
        )
        rows = {row["kind"]: row["data"] for row in snapshot["rows"]}
    task, resume = rows["task_flow_task"], rows["task_flow_resume"]
    revision = sha256_hex(original("TASK.yaml"))
    applied = json.loads(original("production-apply.json"))
    continuation = json.loads(original("continuation.json"))
    production = continuation["production"]
    _require(isinstance(production, dict), "production_continuation")

    def field(key):
        if key in production and key in continuation:
            _require(production[key] == continuation[key], "conflicting_continuation")
        return production[key] if key in production else continuation[key]

    def none_active(value):
        return value == [] or value == {} or (type(value) is int and value == 0)

    def single_task(value):
        return value == [task_id] or (type(value) is int and value == 1)

    stages = task["stages"]
    _require(
        applied["project"] == project
        and applied["task"] == task_id
        and applied["revision"] == field("revision") == resume["revision"]
        and resume["revision"] in (revision, "sha256:" + revision)
        and applied["stage"] == task["stage"] == stages[0]["stage_id"]
        and applied["stage_status"] == stages[0]["status"] == "ready"
        and applied["owner"] == task["owner"]
        and single_task(applied["open_tasks"])
        and none_active(applied["leases"])
        and applied["isolated"] is False
        and applied["seq"] == 3,
        "historical_application",
    )
    _require(
        production["db_path"] == home["db"]
        and field("isolated") is False
        and isinstance(field("verified_as_of"), str)
        and field("verified_as_of").strip()
        and field("generation") == 1
        and field("before_seq") == 0
        and field("seq") == field("rows") == 3
        and _matches_legacy_view(field("view_seq"), snapshot, source, runtime.flow)
        and single_task(field("open_tasks"))
        and (field("execution_right") is None or field("execution_right") is False)
        and field("authority_state") == "uninitialized"
        and none_active(field("active_leases"))
        and none_active(field("submission_records")),
        "historical_continuation",
    )


def _verify_evidence(candidate, runtime, now):
    """Authenticate the independent, current host decision and its original exhibits."""
    project = candidate["source"]["project"]
    audit, digest = local_control.approved(project, "cutover", "cutover")
    _require(
        audit["decision"] == "exclusive-first"
        and audit["verifier"].strip()
        and audit["verifier"] != candidate["principal"]["actor"]
        and audit["candidate"] == candidate
        and local_control.current(audit, now, 30),
        "independent_current_cutover",
    )
    # The separate custodian checks the actual offline records, including
    # legacy formats. Never turn a post-hoc observation into an old signature.
    originals = {}
    for name in ("inventory", "ledger"):
        originals[name] = sha256_hex(local_control.exhibit(project, name + ".raw"))
        _require(originals[name] == audit["digests"][name], "verified_" + name)
    exhibits = {}
    for name in ("isolation", "external"):
        data, actual = local_control.record(project, name)
        _require(actual == audit["digests"][name], "original_" + name)
        exhibits[name] = data
    source, home = candidate["source"], candidate["home"]
    isolation, external = exhibits["isolation"], exhibits["external"]
    _require(
        isolation["project"] == external["project"] == project
        and isolation["inventory"] == "complete"
        and isolation["target"] == home["db"]
        and isolation["otherWriters"] == isolation["unknown"] == []
        and external["status"] == "reconciled"
        and external["pending"] == external["unknown"] == []
        and isolation["evidence"] == originals["inventory"]
        and external["evidence"] == originals["ledger"],
        "verified_writer_isolation_and_external_reconciliation",
    )
    if audit["format"] == "1.3.6":
        _verify_legacy(runtime, candidate, audit["digests"], audit["markerType"])
        return digest
    _require(audit["format"] == "state-info", "supported_receipts")
    registry = runtime.authority.registry
    _require(
        sha256_hex(local_control.exhibit(project, "pairing.raw")) == audit["digests"]["pairing"],
        "verified_pairing",
    )
    for name in ("before", "after", "task", "resume"):
        data, actual = local_control.record(project, name)
        _require(actual == audit["digests"][name], "original_" + name)
        exhibits[name] = data
    for name, seq, count in (("before", 0, 0), ("after", 3, 3)):
        info = exhibits[name]
        auth = info["authority"]
        _require(
            info["ok"] is True
            and info["project"]["id"] == project
            and info["paths"]["taskFlowDbPath"] == home["db"]
            and auth["project_id"] == project
            and auth["machine_id"] == candidate["principal"]["machine"]
            and auth["db_path"] == home["registry"]
            and auth["marker_path"] == str(registry.marker_path)
            and auth["marker_digest"] == candidate["marker"]
            and auth["state"] == "uninitialized"
            and auth["home_generation"] == auth["fence"] == auth["last_event_seq"] == 0
            and auth["active_lease_ids"] == []
            and auth["revocation_count"] == 0
            and info["store"]["generation"] == 1
            and info["store"]["seq"] == seq
            and info["store"]["rowCount"] == count,
            "paired_" + name,
        )
    card, resume = exhibits["task"], exhibits["resume"]
    _require(
        card["ok"] is True
        and resume["ok"] is True
        and card["project"] == resume["project"] == project
        and card["dbPath"] == home["db"]
        and digest_mapping(card["task"]) == source["taskDigest"]
        and digest_mapping(resume["receipt"]) == source["resumeDigest"],
        "original_card_and_resume",
    )
    return digest


def first_home(runtime, proof: str | None, *, inspect: bool = False, claim=None) -> dict[str, Any]:
    """Verify or activate a direct first claim, or process Manager resume approval."""
    from ..task_flow.first_import import source_manifest

    service, binding = runtime.authority, runtime.binding
    registry = service.registry
    service._check_binding(binding, require_role=False)
    if claim is None:
        _require(binding.role == "manager", "manager_session_required")
    else:
        from ..task_flow.authority_adapter import to_authority_task

        service._check_binding(binding)
        assignment = to_authority_task(claim)
        _require(
            proof is None and assignment.dispatchable
            and assignment.executor_role == binding.role
            and assignment.owner in (None, binding.actor_id),
            "first_card_assignee",
        )
    principal = {
        "actor": binding.actor_id,
        "session": binding.session_id,
        "host": binding.host,
        "machine": binding.machine_id,
        "root": str(runtime.paths.project_dir),
        "target": str(runtime.paths.db_path),
    }
    with registry.writer_lock(), runtime.state_store.transaction() as db:
        with registry.transaction() as conn:
            meta = registry.meta(conn)
            now = service._now()
            if meta["state"] == "active" and claim is not None:
                registry.require_fresh(conn)
                return {"active": True}
            if meta["state"] == "active":
                _require(bool(proof) and "first_receipt" in meta, "no_existing_authority")
                result = json.loads(meta["first_receipt"])
                _require(
                    result["approval"] == sha256_hex(proof)
                    and result["principal"] == principal
                    and meta["home_generation"] == "1",
                    "original_activation_only",
                )
                registry.require_fresh(conn)
                return result
            _pristine(conn, meta)
            source = source_manifest(db, service.project_id, meta["created_at"])
            plan = json.loads(meta.get("first_plan", "{}"))
            candidate = {
                "source": source,
                "principal": principal,
                "registered": meta["created_at"],
                "home": _identity(runtime.paths),
                "marker": registry.marker_digest_for_conn(conn),
            }
            if proof is None:
                marker = registry.require_fresh(conn)
                _require(
                    datetime.fromisoformat(marker["updated_at"])
                    <= datetime.fromisoformat(source["importedAt"]),
                    "signed_registry_predates_import",
                )
                candidate["originalMarkerSha256"] = sha256_hex(registry.marker_path.read_bytes())
                if claim is not None:
                    _require(
                        source["seq"] == 2 and "first_plan" not in meta
                        and source["taskDigest"] == digest_mapping(claim.to_dict()),
                        "original_direct_card",
                    )
                if inspect:
                    return {"candidate": candidate}
            else:
                candidate["originalMarkerSha256"] = plan["originalMarkerSha256"]
                if registry.marker_file_digest() == candidate["marker"]:
                    _require(
                        sha256_hex(registry.marker_path.read_bytes())
                        == candidate["originalMarkerSha256"],
                        "same_original_marker",
                    )
            if claim is not None:
                check_local_home(runtime.paths, registry, reserve=True)
                audit = "local-first-card"
                approval = digest_mapping(candidate)
            else:
                _require("resumeKey" in source, "direct_card_activates_on_start")
                context = {**candidate, "audit": _verify_evidence(candidate, runtime, now)}
                if proof is None:
                    check_local_home(runtime.paths, registry, reserve=True)
                    if not plan or datetime.fromisoformat(plan["expires"]) <= now:
                        plan = {
                            **context,
                            "issued": iso(now),
                            "expires": iso(now + timedelta(minutes=10)),
                            "nonce": secrets.token_hex(24),
                            "marker": registry.marker_file_digest(),
                        }
                        registry.set_meta(conn, "first_plan", canonical_json(plan))
                    _require(all(plan[k] == v for k, v in context.items()), "pending_manager_session")
                    return {
                        **source,
                        "audit": context["audit"],
                        "expires": plan["expires"],
                        "proof": registry.sign(canonical_json(plan).encode()),
                    }

                _require(
                    bool(plan)
                    and proof.isascii()
                    and all(plan[k] == v for k, v in context.items())
                    and registry.verify_signature(canonical_json(plan).encode(), proof)
                    and datetime.fromisoformat(plan["issued"])
                    <= now
                    < datetime.fromisoformat(plan["expires"]),
                    "current_manager_approval",
                )
                check_local_home(runtime.paths, registry, required=True)
                audit = context["audit"]
                approval = sha256_hex(proof)
            old_marker = registry.marker_digest_for_conn(conn)
            _require(claim is not None or old_marker == plan["marker"], "unchanged_registration")
            observed = registry.marker_file_digest()
            result = {
                **source,
                "principal": principal,
                "audit": audit,
                "approval": approval,
                "homeGeneration": 1,
                "fence": 1,
                "activatedAt": iso(now),
            }
            for key, value in (
                ("state", "active"),
                ("home_generation", "1"),
                ("fence", "1"),
                ("last_clock_at", iso(now)),
                ("first_receipt", canonical_json(result)),
            ):
                registry.set_meta(conn, key, value)
            conn.execute(
                "INSERT INTO homes (generation,project_id,machine_id,state,activated_at,"
                "source_generation) VALUES (1,?,?,'active',?,0)",
                (service.project_id, service.machine_id, iso(now)),
            )
            conn.execute(
                "INSERT INTO activations (project_id,machine_id,generation,"
                "challenge_digest,watermark_revision,watermark_digest,activated_at,"
                "receipt_json) VALUES (?,?,1,?,?,?,?,?)",
                (
                    service.project_id,
                    service.machine_id,
                    result["approval"],
                    source["seq"],
                    source["sourceDigest"],
                    iso(now),
                    canonical_json(result),
                ),
            )
            registry.append_event(
                conn,
                "home.first_import",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload=result,
            )
            # If power was lost after marker replacement but before SQLite COMMIT,
            # only the exact signed prospective head may complete the same request.
            _require(
                observed in (old_marker, registry.marker_digest_for_conn(conn)),
                "verified_activation_marker",
            )
            registry.refresh_marker(conn, now)
        return result
