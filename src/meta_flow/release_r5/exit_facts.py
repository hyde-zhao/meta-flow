"""Release Reconcile journal -> RoadmapExit release facts (SP-10 + SP-05, CHG-0044).

Maps the persistent ``release_r5.reconcile.Journal`` record for one operation
into the public ``meta_flow.roadmap_exit.ReleaseRecord`` consumed by
``evaluate_release``/``RoadmapExit``.  Facts are taken only from the journal
(authorization, intent, observations, raw receipts, verification events and
status); no completion or authorization is inferred or hand-written.

Fail-closed rules:
- missing operation, invalid/revoked/expired authorization, events recorded
  after authorization expiry, project/candidate mismatch, missing or failing
  candidate report, unverified steps or missing authoritative observation all
  yield ``status="unknown", verified=False``;
- partial success stays ``partial`` (with the real per-step facts and receipts);
  unknown/conflict/intent stays ``unknown``;
- only an authoritative, complete reconciliation with a passing package-mode
  candidate report becomes ``published``;
- receipts-lost-then-verified-complete keeps the step receipt empty (never
  fabricates an original receipt) and records a separate verification reference.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from meta_flow.roadmap_exit import ReleaseRecord, ReleaseStep

from .candidate import CandidateCheckReport
from .common import digest, is_exact_object, parse_time
from .reconcile import Journal

_SOURCE = "release_r5.reconcile"


def _open_journal(journal: Journal | str | Path) -> Journal:
    if isinstance(journal, Journal):
        return journal
    if isinstance(journal, (str, Path)):
        return Journal(journal)
    raise TypeError(f"unsupported journal source: {type(journal)!r}")


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _receipt_ref(raw: Any) -> str:
    if isinstance(raw, Mapping):
        receipt_id = raw.get("receipt_id")
        if _nonempty(receipt_id):
            return str(receipt_id).strip()
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return digest(raw, prefix="receipt:")


def _latest_status_field(
    events: Sequence[Mapping[str, Any]], key: str
) -> tuple[Any, Mapping[str, Any] | None]:
    for event in reversed(events):
        if event.get("kind") != "status":
            continue
        data = event.get("data")
        if isinstance(data, Mapping) and key in data:
            return data.get(key), event
    return None, None


def _persisted_other_steps(events: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Merge persisted other_steps facts across all status events (oldest first).

    A legacy writer that reopened an incomplete operation without resupplying
    other_steps could persist an empty map on a later ``complete`` status.
    Reading the whole history preserves the earlier unfinished facts so old
    false-complete journals can never map to ``published``.
    """
    persisted: dict[str, str] = {}
    for event in events:
        if event.get("kind") != "status":
            continue
        data = event.get("data")
        if not isinstance(data, Mapping):
            continue
        stored = data.get("other_steps")
        if isinstance(stored, Mapping):
            persisted.update({str(key): str(value) for key, value in stored.items()})
    return persisted


def _authoritative_observation(
    events: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
    available: list[Mapping[str, Any]] = []
    for event in events:
        if event.get("kind") != "observation":
            continue
        data = event.get("data")
        if (
            isinstance(data, Mapping)
            and data.get("available") is True
            and data.get("authoritative") is True
        ):
            available.append(data)
    return (available[-1] if available else {}), available


def _state_for(
    update: Mapping[str, Any],
    state_map: Mapping[str, Any],
    obs_refs: Mapping[str, Any],
) -> str:
    step_key = f"{update.get('kind')}:{update.get('ref')}"
    state = state_map.get(step_key)
    if isinstance(state, str):
        return state
    ref = str(update.get("ref"))
    if ref in obs_refs:
        observed = obs_refs[ref]
        if observed == update.get("new_value"):
            return "target"
        if observed == update.get("old_value"):
            return "old"
        return "deviated"
    return "unknown"


def _validate_authorization(
    auth: Any,
    updates: Any,
    events: Sequence[Mapping[str, Any]],
    *,
    version: str,
    expected_project: str | None,
    expected_candidate_id: str | None,
    candidate_report: CandidateCheckReport | None,
    record_status: str,
) -> list[str]:
    errors: list[str] = []
    if not _nonempty(version):
        errors.append("version_missing")
    if not isinstance(auth, Mapping):
        return [*errors, "authorization_missing"]
    if auth.get("allowed") is not True or auth.get("status") != "allowed":
        errors.append("authorization_not_allowed")
    if auth.get("revoked") is not False:
        errors.append("authorization_revoked_or_unknown")
    for field in ("grant_id", "user", "project", "candidate_id", "expires_at"):
        if not _nonempty(auth.get(field)):
            errors.append(f"authorization_{field}_missing")
    for field in ("actions", "targets"):
        value = auth.get(field)
        if not isinstance(value, list) or not value:
            errors.append(f"authorization_{field}_missing")
    if not isinstance(updates, list) or not updates:
        errors.append("intent_updates_missing")
    else:
        for index, update in enumerate(updates):
            if not isinstance(update, Mapping):
                errors.append(f"intent_update_invalid:{index}")
                continue
            kind = update.get("kind")
            ref = update.get("ref")
            new_value = update.get("new_value")
            old_value = update.get("old_value")
            if (
                kind not in {"branch", "tag"}
                or not _nonempty(ref)
                or not is_exact_object(new_value)
                or (old_value is not None and not is_exact_object(old_value))
            ):
                errors.append(f"intent_update_invalid:{index}")
    if expected_project is not None and auth.get("project") != expected_project:
        errors.append("project_mismatch")
    if expected_candidate_id is not None and auth.get("candidate_id") != expected_candidate_id:
        errors.append("candidate_mismatch")
    expires = None
    try:
        expires = parse_time(auth.get("expires_at"))
    except (ValueError, TypeError):
        errors.append("authorization_expiry_invalid")
    if not events:
        errors.append("events_missing")
    if expires is not None:
        for event in events:
            try:
                when = parse_time(event.get("at"))
            except (ValueError, TypeError):
                errors.append(f"event_timestamp_invalid:seq={event.get('seq')}")
                continue
            if when > expires:
                errors.append(f"event_after_authorization_expiry:seq={event.get('seq')}")
                break
    if candidate_report is not None:
        if not isinstance(candidate_report, CandidateCheckReport):
            errors.append("candidate_report_type_invalid")
        else:
            if candidate_report.status != "pass":
                errors.append("candidate_report_not_pass")
            if candidate_report.mode != "package":
                errors.append("candidate_report_mode_invalid")
            if candidate_report.evidence_valid is not True:
                errors.append("candidate_report_evidence_invalid")
            if candidate_report.project != auth.get("project"):
                errors.append("candidate_report_project_mismatch")
            if candidate_report.candidate_id != auth.get("candidate_id"):
                errors.append("candidate_report_candidate_mismatch")
            if not _nonempty(candidate_report.manifest_digest):
                errors.append("candidate_report_manifest_missing")
    elif record_status == "complete":
        errors.append("candidate_report_missing")
    return errors


def _step(
    update: Mapping[str, Any],
    *,
    status: str,
    verified: bool,
    receipt: str | None,
    observed: Any,
    note: str = "",
) -> ReleaseStep:
    kind = str(update.get("kind"))
    ref = str(update.get("ref"))
    return ReleaseStep(
        step_id=f"{kind}:{ref}",
        action=kind,
        status=status,
        receipt=receipt,
        expected=str(update.get("new_value")) if update.get("new_value") is not None else None,
        observed=str(observed) if observed is not None else None,
        verified=verified,
        note=note,
    )


def _other_steps_map(other_steps: Any) -> list[ReleaseStep]:
    if not isinstance(other_steps, Mapping):
        return []
    steps: list[ReleaseStep] = []
    for key in sorted(other_steps):
        value = str(other_steps[key]).strip().lower()
        if value == "complete":
            status, verified = "done", True
        elif value in {"failed", "missing", "rejected"}:
            status, verified = "failed", True
        elif value == "pending":
            status, verified = "pending", False
        else:
            status, verified = "unknown", False
        steps.append(
            ReleaseStep(
                step_id=f"other:{key}",
                action="other_step",
                status=status,
                receipt=None,
                expected=str(key),
                observed=str(other_steps[key]),
                verified=verified,
                note="other release action",
            )
        )
    return steps


def release_record_from_reconcile(
    journal: Journal | str | Path,
    operation_id: str,
    *,
    version: str,
    candidate_report: CandidateCheckReport | None = None,
    expected_project: str | None = None,
    expected_candidate_id: str | None = None,
    first_release: bool = True,
    release_id: str | None = None,
    remediation_owner: str | None = None,
    remediation_deadline: str | None = None,
    remediation_evidence: Sequence[str] = (),
    source: str = _SOURCE,
) -> ReleaseRecord:
    """Map one durable Reconcile operation into a RoadmapExit ReleaseRecord."""

    resolved_journal = _open_journal(journal)
    resolved_release_id = release_id or f"release:{operation_id}"
    remediation_tuple = tuple(str(item) for item in remediation_evidence)
    version_text = version.strip() if isinstance(version, str) else ""
    record = resolved_journal.get(operation_id)
    if record is None:
        return ReleaseRecord(
            release_id=resolved_release_id,
            version=version_text,
            status="unknown",
            manifest_digest=None,
            candidate_id=None,
            verified=False,
            first_release=first_release,
            steps=(),
            receipts=(),
            evidence_refs=(f"release-r5:journal:{operation_id}",),
            remediation_owner=remediation_owner,
            remediation_deadline=remediation_deadline,
            remediation_evidence=remediation_tuple,
            details={
                "source": source,
                "operation_id": operation_id,
                "journal_status": "missing",
                "fact_status": "missing_operation",
                "validation_errors": ["journal_operation_missing"],
            },
        )

    auth = record.get("authorization")
    intent = record.get("intent") if isinstance(record.get("intent"), Mapping) else {}
    raw_events = record.get("events")
    events = [event for event in raw_events if isinstance(event, Mapping)] if isinstance(raw_events, list) else []
    updates = intent.get("updates") if isinstance(intent.get("updates"), list) else []
    record_status = str(record.get("status") or "unknown")

    report = candidate_report
    effective_expected_project = expected_project
    if effective_expected_project is None and isinstance(report, CandidateCheckReport):
        effective_expected_project = report.project
    errors = _validate_authorization(
        auth,
        updates,
        events,
        version=version,
        expected_project=effective_expected_project,
        expected_candidate_id=expected_candidate_id,
        candidate_report=candidate_report,
        record_status=record_status,
    )
    if not isinstance(auth, Mapping):
        auth = {}

    state_field, _ = _latest_status_field(events, "states")
    state_map = dict(state_field) if isinstance(state_field, Mapping) else {}
    other_field, latest_status_event = _latest_status_field(events, "other_steps")
    persisted_other = _persisted_other_steps(events)
    if persisted_other:
        other_steps = dict(persisted_other)
    else:
        other_steps = dict(other_field) if isinstance(other_field, Mapping) else {}
    latest_obs, _ = _authoritative_observation(events)
    obs_authoritative = bool(latest_obs)
    obs_refs = latest_obs.get("refs") if isinstance(latest_obs.get("refs"), Mapping) else {}
    obs_states = latest_obs.get("states") if isinstance(latest_obs.get("states"), Mapping) else {}
    if not state_map and isinstance(obs_states, Mapping):
        state_map = dict(obs_states)

    if record_status in {"complete", "incomplete", "partial", "not_applied"} and not obs_authoritative:
        errors.append("authoritative_observation_missing")
    if record_status == "complete" and other_field is None:
        errors.append("other_steps_missing")
    if record_status == "incomplete" and not other_steps:
        errors.append("other_steps_missing")

    receipt_by_step: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if event.get("kind") != "receipt":
            continue
        data = event.get("data")
        if isinstance(data, Mapping) and _nonempty(data.get("step")):
            receipt_by_step[str(data.get("step"))] = event

    verification_events = [
        event
        for event in events
        if event.get("kind") == "verification" and isinstance(event.get("data"), Mapping)
    ]

    def verification_ref(step_key: str, ref: str, new_value: Any) -> str | None:
        for event in verification_events:
            data = event.get("data") or {}
            if data.get("verified_after_loss") is not True or data.get("authoritative") is not True:
                continue
            refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
            missing = [str(item) for item in (data.get("missing_receipts") or [])]
            if step_key in missing and refs.get(ref) == new_value:
                return f"verification:{operation_id}:{event.get('seq')}"
        return None

    proof_refs: list[str] = []
    evidence_refs: list[str] = [f"release-r5:journal:{operation_id}"]
    if _nonempty(auth.get("grant_id")):
        evidence_refs.append(f"release-r5:authorization:{str(auth.get('grant_id')).strip()}")
    raw_prerequisite_ids = record.get("prerequisite_evidence_ids")
    prerequisite_evidence_ids = (
        [str(item).strip() for item in raw_prerequisite_ids if _nonempty(item)]
        if isinstance(raw_prerequisite_ids, list)
        else []
    )
    for evidence_id in prerequisite_evidence_ids:
        evidence_refs.append(f"release-r5:prerequisite:{evidence_id}")
    raw_receipts: dict[str, Any] = {}
    receipt_events: dict[str, dict[str, Any]] = {}
    steps: list[ReleaseStep] = []
    steps_verified = True

    for update in updates:
        if not isinstance(update, Mapping):
            continue
        kind = str(update.get("kind"))
        ref = str(update.get("ref"))
        step_key = f"{kind}:{ref}"
        new_value = update.get("new_value")
        old_value = update.get("old_value")
        state = _state_for(update, state_map, obs_refs)
        observed = obs_refs.get(ref) if ref in obs_refs else None
        receipt_event = receipt_by_step.get(step_key)
        receipt_data = receipt_event.get("data") if receipt_event is not None else None
        info = receipt_data if isinstance(receipt_data, Mapping) else {}
        raw = info.get("raw")
        lost = bool(info.get("lost"))
        rejected = bool(info.get("rejected"))
        unavailable = bool(info.get("unavailable"))
        raw_present = bool(receipt_event is not None and raw is not None and not (lost or rejected or unavailable))
        receipt_id = _receipt_ref(raw) if raw_present else None
        raw_receipts[step_key] = raw if raw_present else None
        receipt_events[step_key] = {
            "present": receipt_event is not None,
            "lost": lost,
            "rejected": rejected,
            "unavailable": unavailable,
            "seq": receipt_event.get("seq") if receipt_event is not None else None,
            "at": receipt_event.get("at") if receipt_event is not None else None,
            "note": str(info.get("note") or ""),
        }
        v_ref = verification_ref(step_key, ref, new_value)
        if raw_present:
            note = ""
        elif lost:
            note = "receipt_lost"
        elif rejected:
            note = "step_rejected"
        elif unavailable:
            note = "port_unavailable"
        elif receipt_event is not None:
            note = "no_raw_receipt"
        else:
            note = "no_receipt_event"

        if record_status in {"complete", "incomplete"}:
            if state != "target" or not (ref in obs_refs and obs_refs[ref] == new_value):
                errors.append(f"step_not_verified_target:{step_key}")
                steps.append(
                    _step(
                        update,
                        status="unknown",
                        verified=False,
                        receipt=None,
                        observed=observed,
                        note="state/observation not target",
                    )
                )
                steps_verified = False
                continue
            if receipt_id is not None:
                steps.append(
                    _step(update, status="done", verified=True, receipt=receipt_id, observed=observed)
                )
                proof_refs.append(receipt_id)
            elif v_ref is not None:
                steps.append(
                    _step(
                        update,
                        status="done",
                        verified=True,
                        receipt=None,
                        observed=observed,
                        note="receipt_lost_verified_after_loss",
                    )
                )
                proof_refs.append(v_ref)
                evidence_refs.append(v_ref)
            else:
                steps.append(
                    _step(
                        update,
                        status="done",
                        verified=False,
                        receipt=None,
                        observed=observed,
                        note=note or "receipt_unverified",
                    )
                )
                steps_verified = False
                if record_status == "complete":
                    errors.append(f"step_receipt_unverified:{step_key}")
            continue

        if record_status == "partial":
            if state == "target" and ref in obs_refs and obs_refs[ref] == new_value:
                if receipt_id is not None:
                    steps.append(
                        _step(update, status="done", verified=True, receipt=receipt_id, observed=observed)
                    )
                    proof_refs.append(receipt_id)
                elif v_ref is not None:
                    steps.append(
                        _step(
                            update,
                            status="done",
                            verified=True,
                            receipt=None,
                            observed=observed,
                            note="receipt_lost_verified_after_loss",
                        )
                    )
                    proof_refs.append(v_ref)
                    evidence_refs.append(v_ref)
                else:
                    steps.append(
                        _step(
                            update,
                            status="done",
                            verified=False,
                            receipt=None,
                            observed=observed,
                            note="observed_target_receipt_missing",
                        )
                    )
                    steps_verified = False
            elif state == "old":
                old_verified = bool(
                    obs_authoritative and ref in obs_refs and obs_refs[ref] == old_value
                )
                steps.append(
                    _step(
                        update,
                        status="failed",
                        verified=old_verified,
                        receipt=None,
                        observed=observed,
                        note="step_not_applied",
                    )
                )
                if not old_verified:
                    steps_verified = False
            else:
                steps.append(
                    _step(
                        update,
                        status="unknown",
                        verified=False,
                        receipt=None,
                        observed=observed,
                        note=f"state={state}",
                    )
                )
                steps_verified = False
            continue

        if record_status == "not_applied":
            old_ok = ref in obs_refs and obs_refs[ref] == old_value
            verified = bool(obs_authoritative and state == "old" and old_ok)
            if not (state == "old" and old_ok):
                errors.append(f"not_applied_observation_conflict:{step_key}")
            if rejected:
                note = "backend rejected step (not applied)"
            elif lost:
                note = "receipt lost; authoritative observation confirmed old refs"
            else:
                note = "confirmed not applied"
            steps.append(
                _step(
                    update,
                    status="failed",
                    verified=verified,
                    receipt=None,
                    observed=observed,
                    note=note,
                )
            )
            if not verified:
                steps_verified = False
            continue

        if state == "target":
            step_status = "done"
        elif state == "old":
            step_status = "failed"
        else:
            step_status = "unknown"
        steps.append(
            _step(
                update,
                status=step_status,
                verified=False,
                receipt=receipt_id,
                observed=observed,
                note=f"journal status={record_status}; not verified complete",
            )
        )
        steps_verified = False

    other_mapped = _other_steps_map(other_steps)
    if record_status in {"complete", "incomplete"}:
        if other_mapped:
            steps.extend(other_mapped)
            if record_status == "complete" and any(
                step.status != "done" or not step.verified for step in other_mapped
            ):
                errors.append("other_steps_incomplete")
            if record_status == "incomplete" and any(
                not step.verified for step in other_mapped
            ):
                steps_verified = False
        elif record_status == "incomplete":
            steps.append(
                ReleaseStep(
                    step_id="other:unknown",
                    action="other_step",
                    status="unknown",
                    verified=False,
                    note="other release steps not persisted",
                )
            )
            steps_verified = False
    elif record_status == "partial" and other_mapped:
        steps.extend(other_mapped)
        if any(not step.verified for step in other_mapped):
            steps_verified = False
    elif record_status == "not_applied" and other_mapped:
        steps.extend(other_mapped)
        if any(step.status != "failed" or not step.verified for step in other_mapped):
            steps_verified = False

    if errors:
        final_status = "unknown"
        final_verified = False
    elif record_status == "complete":
        final_status = "published"
        final_verified = bool(steps_verified and obs_authoritative)
    elif record_status in {"incomplete", "partial"}:
        final_status = "partial"
        final_verified = bool(steps_verified and obs_authoritative)
    elif record_status == "not_applied":
        final_status = "unpublished"
        final_verified = bool(steps_verified and obs_authoritative)
    else:
        final_status = "unknown"
        final_verified = False

    manifest_digest: str | None = None
    candidate_id = str(auth.get("candidate_id")) if _nonempty(auth.get("candidate_id")) else None
    if isinstance(report, CandidateCheckReport) and not any(
        "candidate_report_" in error for error in errors
    ):
        manifest_digest = report.manifest_digest
        candidate_id = report.candidate_id
        evidence_refs.append(f"candidate-report:{report.candidate_id}:{report.fingerprint}")

    for ref_value in proof_refs:
        if ref_value not in evidence_refs:
            evidence_refs.append(ref_value)

    verification_details = []
    for event in verification_events:
        data = event.get("data") or {}
        verification_details.append(
            {
                "seq": event.get("seq"),
                "at": event.get("at"),
                "actor": event.get("actor"),
                "verified_after_loss": data.get("verified_after_loss") is True,
                "authoritative": data.get("authoritative") is True,
                "missing_receipts": [str(item) for item in (data.get("missing_receipts") or [])],
                "ref": f"verification:{operation_id}:{event.get('seq')}",
            }
        )
    last_event_at = events[-1].get("at") if events else None
    details: dict[str, Any] = {
        "source": source,
        "operation_id": operation_id,
        "journal_status": record_status,
        "fact_status": final_status,
        "mode": intent.get("mode") if isinstance(intent, Mapping) else None,
        "authorization": {
            key: auth.get(key)
            for key in (
                "status",
                "allowed",
                "grant_id",
                "user",
                "project",
                "candidate_id",
                "actions",
                "targets",
                "branch",
                "expires_at",
                "permit_retry",
                "revoked",
            )
        },
        "states": {str(key): str(value) for key, value in state_map.items()},
        "other_steps": {str(key): str(value) for key, value in other_steps.items()},
        "prerequisite_evidence_ids": prerequisite_evidence_ids,
        "authorization_id": auth.get("grant_id"),
        "raw_receipts": raw_receipts,
        "receipt_events": receipt_events,
        "verification_events": verification_details,
        "validation_errors": list(dict.fromkeys(errors)),
        "candidate_report": (
            {
                "candidate_id": report.candidate_id,
                "fingerprint": report.fingerprint,
                "manifest_digest": report.manifest_digest,
                "mode": report.mode,
                "status": report.status,
            }
            if isinstance(report, CandidateCheckReport)
            else None
        ),
        "manifest_digest": manifest_digest,
        "authoritative_observation": obs_authoritative,
        "last_event_at": last_event_at,
    }
    published_at = None
    if final_status == "published":
        if latest_status_event is not None:
            published_at = latest_status_event.get("at")
        elif events:
            published_at = events[-1].get("at")
    return ReleaseRecord(
        release_id=resolved_release_id,
        version=version_text,
        status=final_status,
        manifest_digest=manifest_digest,
        candidate_id=candidate_id,
        verified=final_verified,
        first_release=first_release,
        steps=tuple(steps),
        receipts=tuple(dict.fromkeys(proof_refs)),
        evidence_refs=tuple(dict.fromkeys(evidence_refs)),
        remediation_owner=remediation_owner,
        remediation_deadline=remediation_deadline,
        remediation_evidence=remediation_tuple,
        published_at=published_at,
        details=details,
    )


__all__ = ["release_record_from_reconcile"]
