"""Rebuild and recovery entries: rebuild never grants execution authority."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .clock import epoch, iso
from .errors import (
    AuthorityDenied,
    AuthorityUncertain,
    Code,
)
from .models import (
    FreshnessReceipt,
    InitReceipt,
    Lease,
    ManifestCheckReceipt,
    RebuildReceipt,
    RecoveryEvidence,
    RecoveryReceipt,
    RegistrationStatus,
    TrustedBinding,
    digest_mapping,
)
from .recovery import (
    reject_authority_material_in_snapshot,
    reject_forbidden_proof,
)


class RecoveryMixin:
    """Methods composed into :class:`AuthorityService`."""

    def _check_home_operator(self, binding: TrustedBinding) -> None:
        self._check_binding(binding)
        if binding.role == "designer":
            raise AuthorityDenied(
                "design stage rights do not include home operations",
                code=Code.ROLE_MISMATCH, obj=self.project_id, rule="home_operator",
                alternative="use the authorized home operator", evidence=binding.role,
            )

    def initialize_new_project(
        self,
        binding: TrustedBinding,
        *,
        empty_business: bool = True,
    ) -> InitReceipt:
        """Activate generation 0 for a brand-new project with empty business state.

        An existing business (non-empty manifest/snapshot) cannot be
        initialized as new: it requires a registered MoveHome handoff or
        old-end isolation.
        """
        if binding.role == "manager":
            self._check_binding(binding, require_role=False)
        else:
            self._check_home_operator(binding)
        if not empty_business:
            raise AuthorityDenied(
                "existing business data cannot initialize as a new project",
                code=Code.READ_ONLY_NO_AUTHORITY_PROOF,
                obj=f"project={self.project_id}",
                rule=(
                    "new project initialization applies only to an empty "
                    "business; existing business needs a registered handoff or "
                    "old-end isolation"
                ),
                alternative=(
                    "use MoveHome handoff registration or recovery with old-end isolation evidence"
                ),
                evidence="empty_business=False",
            )
        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            home_count = conn.execute("SELECT COUNT(*) AS c FROM homes").fetchone()["c"]
            move_count = conn.execute("SELECT COUNT(*) AS c FROM moves").fetchone()["c"]
            if (
                meta.get("state") != "uninitialized"
                or int(home_count) > 0
                or int(move_count) > 0
                or self.registry.active_leases(conn)
            ):
                raise AuthorityDenied(
                    "home is already initialized",
                    code=Code.CONFLICT,
                    obj=f"machine={self.machine_id}",
                    rule="new project initialization applies once to an empty registration",
                    alternative="use the existing home or the recovery/handoff flows",
                    evidence=f"state={meta.get('state')}",
                )
            self.registry.set_meta(conn, "state", "active")
            self.registry.set_meta(conn, "home_generation", "0")
            self.registry.set_meta(conn, "fence", "0")
            self.registry.set_meta(conn, "last_clock_at", iso(now))
            conn.execute(
                "INSERT INTO homes ("
                "generation, project_id, machine_id, state, activated_at, "
                "source_generation"
                ") VALUES (0, ?, ?, 'active', ?, 0)",
                (
                    self.project_id,
                    self.machine_id,
                    iso(now),
                ),
            )
            self.registry.append_event(
                conn,
                "home.initialized",
                now,
                actor=binding.actor_id,
                session_id=binding.session_id,
                payload={
                    "generation": 0,
                    "machine_id": self.machine_id,
                    "empty_business": True,
                },
            )
            self.registry.refresh_marker(conn, now)
            marker_digest = self.registry.marker_digest_for_conn(conn)
        return InitReceipt(
            project_id=self.project_id,
            machine_id=self.machine_id,
            home_generation=0,
            fence=0,
            marker_digest=marker_digest,
            initialized_at=iso(now),
            note="new project initialized at generation 0",
        )

    def verify_freshness(self, observed_digest: str | None = None) -> FreshnessReceipt:
        body, digest = self.registry.verify_freshness(observed_digest)
        return FreshnessReceipt(
            fresh=True,
            marker_digest=digest,
            state=str(body.get("state", "uninitialized")),
            home_generation=int(body.get("home_generation", 0)),
            fence=int(body.get("fence", 0)),
            last_event_seq=int(body.get("last_event_seq", 0)),
        )

    def registration_status(self) -> RegistrationStatus:
        with self.registry.transaction(immediate=False) as conn:
            meta = self.registry.meta(conn)
            now = epoch(self._now())
            active, expired = [], []
            for row in conn.execute(
                "SELECT lease_id, expires_at FROM leases WHERE status = 'active' ORDER BY lease_id"
            ):
                target = expired if float(row["expires_at"]) <= now else active
                target.append(row["lease_id"])
            seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM events").fetchone()
            rev_row = conn.execute("SELECT COUNT(*) AS c FROM revocations").fetchone()
            digest = self.registry.marker_digest_for_conn(conn)
        return RegistrationStatus(
            project_id=self.project_id,
            machine_id=self.machine_id,
            state=meta.get("state", "uninitialized"),
            home_generation=int(meta.get("home_generation", "0")),
            fence=int(meta.get("fence", "0")),
            last_event_seq=int(seq_row["s"]),
            revocation_count=int(rev_row["c"]),
            active_lease_ids=tuple(active),
            expired_lease_ids=tuple(expired),
            marker_digest=digest,
            db_path=str(self.registry.db_path),
            marker_path=str(self.registry.marker_path),
            lock_path=str(self.registry.lock_path),
        )

    def events(self) -> tuple[dict[str, Any], ...]:
        with self.registry.transaction(immediate=False) as conn:
            rows = conn.execute(
                "SELECT seq, kind, at, actor, session_id, payload FROM events ORDER BY seq"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item["payload"])
            except ValueError:
                pass
            result.append(item)
        return tuple(result)

    def active_leases(self) -> tuple[Lease, ...]:
        with self.registry.transaction(immediate=False) as conn:
            rows = conn.execute(
                "SELECT * FROM leases WHERE status = 'active' ORDER BY lease_id"
            ).fetchall()
        return tuple(self._lease_from_row(row) for row in rows)

    # ------------------------------------------------------------------
    # Rebuild / business manifest
    # ------------------------------------------------------------------

    def rebuild_view(
        self,
        binding: TrustedBinding,
        snapshot: Mapping[str, Any],
        *,
        target_empty: bool = True,
    ) -> RebuildReceipt:
        self._check_binding(binding, require_role=False)
        if not target_empty:
            raise AuthorityDenied(
                "rebuild requires an empty target",
                code=Code.TARGET_INVALID,
                obj="target_empty",
                rule="Rebuild is only allowed into an empty directory",
                alternative="choose an empty target directory",
                evidence="target_empty=False",
            )
        if not isinstance(snapshot, Mapping):
            raise AuthorityDenied(
                "snapshot must be a mapping",
                code=Code.INPUT_GAP,
                obj="snapshot",
                rule="rebuild input is a parsed business snapshot",
                alternative="pass the parsed checkpoint mapping",
                evidence=f"type={type(snapshot).__name__}",
            )
        project_marker = snapshot.get("projectId", snapshot.get("project_id"))
        if project_marker is None:
            raise AuthorityDenied(
                "snapshot has no project id",
                code=Code.INPUT_GAP,
                obj="snapshot.projectId",
                rule="snapshot must identify its project",
                alternative="supply a valid business snapshot",
                evidence="project_id_missing",
            )
        if str(project_marker) != self.project_id:
            raise AuthorityDenied(
                "snapshot belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={project_marker}",
                rule="snapshot project must match the current project",
                alternative="use the snapshot of the current project",
                evidence=f"current={self.project_id}",
            )
        reject_authority_material_in_snapshot(snapshot, obj="snapshot")
        try:
            digest = digest_mapping(snapshot)
        except (TypeError, ValueError) as exc:
            raise AuthorityDenied(
                "snapshot is not serializable",
                code=Code.INPUT_GAP,
                obj="snapshot",
                rule="business snapshot must be plain structured data",
                alternative="pass the parsed JSON snapshot",
                evidence=f"error={exc}",
            ) from exc
        return RebuildReceipt(
            project_id=self.project_id,
            snapshot_digest=digest,
            read_only=True,
            authority_granted=False,
            leases=(),
            requires_handoff=True,
            ignored_authority_fields=(),
            note=(
                "business view rebuilt read-only; Rebuild never grants "
                "execution authority; obtain authority through a registered "
                "MoveHome handoff or verified recovery"
            ),
        )

    def verify_business_manifest(
        self,
        binding: TrustedBinding,
        business_manifest_digest: str,
    ) -> ManifestCheckReceipt:
        self._check_binding(binding, require_role=False)
        if not isinstance(business_manifest_digest, str) or not business_manifest_digest.strip():
            raise AuthorityDenied(
                "business manifest digest is required",
                code=Code.INPUT_GAP,
                obj="business_manifest_digest",
                rule="a fresh machine first verifies the business manifest",
                alternative="compute the digest of the rebuilt business view",
                evidence="manifest_digest_empty",
            )
        body, digest = self.registry.verify_freshness()
        return ManifestCheckReceipt(
            project_id=self.project_id,
            business_manifest_digest=business_manifest_digest,
            read_only=True,
            authority_granted=False,
            marker_digest=digest,
            note=("business manifest verified read-only; no execution authority granted"),
        )

    # ------------------------------------------------------------------
    # Recovery
    # ------------------------------------------------------------------

    def recover_authority(
        self,
        binding: TrustedBinding,
        evidence: RecoveryEvidence,
    ) -> RecoveryReceipt:
        self._check_home_operator(binding)
        if not isinstance(evidence, RecoveryEvidence):
            raise AuthorityDenied(
                "recovery evidence is required",
                code=Code.INPUT_GAP,
                obj="evidence",
                rule="recovery must state its mode and proof basis",
                alternative="supply RecoveryEvidence",
                evidence=f"type={type(evidence).__name__}",
            )
        reject_forbidden_proof(evidence.proof_kind, evidence.git_commit)
        if (
            not isinstance(evidence.business_manifest_digest, str)
            or not evidence.business_manifest_digest.strip()
        ):
            raise AuthorityDenied(
                "business manifest digest is required before recovery",
                code=Code.INPUT_GAP,
                obj="business_manifest_digest",
                rule="verify the business manifest before re-issuing authority",
                alternative="compute the digest of the rebuilt business view",
                evidence="manifest_digest_empty",
            )
        ignored: list[str] = []
        if evidence.old_snapshot is not None:
            reject_authority_material_in_snapshot(evidence.old_snapshot, obj="old_snapshot")
            ignored.append("old_snapshot")
        if evidence.old_leases:
            ignored.append(f"old_leases:{len(evidence.old_leases)}")
        if evidence.old_heartbeats:
            ignored.append(f"old_heartbeats:{len(evidence.old_heartbeats)}")
        if evidence.old_events:
            ignored.append(f"old_events:{len(evidence.old_events)}")
        now = self._now()

        if evidence.mode == "single_machine":
            if not evidence.exclusive_writer:
                raise AuthorityDenied(
                    "single-machine recovery requires an exclusive writer",
                    code=Code.EXCLUSIVE_WRITER_REQUIRED,
                    obj=f"lock={self.registry.lock_path}",
                    rule="recovery verifies one exclusive writer process",
                    alternative="stop other writers and confirm exclusive_writer=True",
                    evidence="exclusive_writer=False",
                )
            with self.registry.writer_lock():
                with self.registry.transaction() as conn:
                    self.registry.require_fresh(conn)
                    meta = self.registry.meta(conn)
                    state = meta.get("state", "uninitialized")
                    if state == "uninitialized":
                        raise AuthorityDenied(
                            "protected registration is missing for in-place recovery",
                            code=Code.REGISTRATION_MISSING,
                            obj=f"machine={self.machine_id}",
                            rule=(
                                "single-machine recovery checks the local "
                                "protected registration outside the project copy"
                            ),
                            alternative=(
                                "use the fresh-machine flow with a registered "
                                "handoff or old-end isolation"
                            ),
                            evidence="state=uninitialized",
                        )
                    if state == "sealed":
                        raise AuthorityDenied(
                            "home is sealed; recover through the handoff",
                            code=Code.HOME_SEALED,
                            obj=f"machine={self.machine_id}",
                            rule="sealed homes complete MoveHome instead of recovery",
                            alternative="complete MoveHome with the bound target",
                            evidence="state=sealed",
                        )
                    if state == "retired":
                        raise AuthorityDenied(
                            "retired home cannot recover in place",
                            code=Code.HOME_RETIRED,
                            obj=f"machine={self.machine_id}",
                            rule="retired homes never resume; no timeout rollback",
                            alternative="continue on the activated target home",
                            evidence="state=retired",
                        )
                    if evidence.unknown_external_actions:
                        raise AuthorityUncertain(
                            "unknown_external_actions",
                            "unknown external actions must be verified before recovery",
                            obj=f"actions={list(evidence.unknown_external_actions)}",
                            rule=("recovery stops writing while external side effects are unknown"),
                            alternative=(
                                "verify each operation id and resubmit with confirmed side effects"
                            ),
                            evidence=(f"unknown={list(evidence.unknown_external_actions)}"),
                        )
                    recorded = conn.execute(
                        "SELECT * FROM external_actions WHERE state != 'confirmed' "
                        "ORDER BY action_id"
                    ).fetchall()
                    checks = {check.action_id: check.state for check in evidence.side_effects}
                    unconfirmed: list[str] = []
                    for rec in recorded:
                        state_value = checks.get(rec["action_id"], rec["state"])
                        if state_value not in ("confirmed", "none"):
                            unconfirmed.append(rec["action_id"])
                    for check in evidence.side_effects:
                        if check.state not in ("confirmed", "none"):
                            unconfirmed.append(check.action_id)
                    if unconfirmed:
                        raise AuthorityUncertain(
                            "unconfirmed_side_effects",
                            "side effects are not verified before recovery",
                            obj=f"actions={unconfirmed}",
                            rule=(
                                "old external effects must be verified before "
                                "all credentials are voided and generation bumped"
                            ),
                            alternative=(
                                "verify each issued operation id and resubmit "
                                "confirmed side-effect checks"
                            ),
                            evidence=f"unconfirmed={unconfirmed}",
                            details={"unconfirmed": unconfirmed},
                        )
                    body = self.registry.require_fresh(conn)
                    current_digest = self.registry.marker_digest(body)
                    if (
                        evidence.observed_marker_digest is not None
                        and evidence.observed_marker_digest != current_digest
                    ):
                        raise AuthorityUncertain(
                            "registration_stale",
                            "observed registration head is older than the protected registration",
                            obj=str(self.registry.marker_path),
                            rule=(
                                "re-issuing authority requires the latest local "
                                "protected registration, consumed challenges "
                                "and revocations"
                            ),
                            alternative=("re-read the protected registration before recovering"),
                            evidence="observed_digest_mismatch",
                            details={
                                "observed": evidence.observed_marker_digest,
                                "current": current_digest,
                            },
                        )
                    self._check_issuance_clock(meta, now)
                    generation_before = int(meta.get("home_generation", "0"))
                    fence_before = int(meta.get("fence", "0"))
                    active_rows = self.registry.active_leases(conn)
                    revoked_ids = tuple(row["lease_id"] for row in active_rows)
                    for row in active_rows:
                        conn.execute(
                            "UPDATE leases SET status = 'revoked', "
                            "reclaimed_at = ?, revoke_reason = ? "
                            "WHERE lease_id = ?",
                            (
                                epoch(now),
                                "single_machine_recovery",
                                row["lease_id"],
                            ),
                        )
                    generation_after = generation_before + 1
                    fence_after = fence_before + 1
                    self.registry.set_meta(conn, "home_generation", str(generation_after))
                    self.registry.set_meta(conn, "fence", str(fence_after))
                    self.registry.set_meta(conn, "last_clock_at", iso(now))
                    conn.execute(
                        "INSERT INTO homes ("
                        "generation, project_id, machine_id, state, "
                        "activated_at, watermark, source_machine_id, "
                        "source_generation"
                        ") VALUES (?, ?, ?, 'active', ?, ?, ?, ?)",
                        (
                            generation_after,
                            self.project_id,
                            self.machine_id,
                            iso(now),
                            evidence.business_manifest_digest,
                            self.machine_id,
                            generation_before,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO revocations ("
                        "generation, fence_before, fence_after, reason, "
                        "evidence, at, actor, session_id"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            generation_after,
                            fence_before,
                            fence_after,
                            "single_machine_recovery",
                            evidence.business_manifest_digest,
                            iso(now),
                            binding.actor_id,
                            binding.session_id,
                        ),
                    )
                    self.registry.append_event(
                        conn,
                        "authority.revoked",
                        now,
                        actor=binding.actor_id,
                        session_id=binding.session_id,
                        payload={
                            "revoked_lease_ids": list(revoked_ids),
                            "generation_before": generation_before,
                            "generation_after": generation_after,
                            "fence_after": fence_after,
                        },
                    )
                    self.registry.append_event(
                        conn,
                        "home.recovered",
                        now,
                        actor=binding.actor_id,
                        session_id=binding.session_id,
                        payload={
                            "mode": "single_machine",
                            "business_manifest_digest": (evidence.business_manifest_digest),
                            "generation_after": generation_after,
                        },
                    )
                    self.registry.refresh_marker(conn, now)
                    marker_digest = self.registry.marker_digest_for_conn(conn)
                    return RecoveryReceipt(
                        project_id=self.project_id,
                        mode="single_machine",
                        read_only=False,
                        authority_granted=True,
                        generation_before=generation_before,
                        generation_after=generation_after,
                        fence_before=fence_before,
                        fence_after=fence_after,
                        revoked_lease_ids=revoked_ids,
                        business_manifest_digest=(evidence.business_manifest_digest),
                        marker_digest=marker_digest,
                        ignored_old_records=tuple(ignored),
                        proof_kind="protected_registration",
                        note=(
                            "all old execution credentials are voided and the "
                            "home generation was bumped"
                        ),
                    )

        if evidence.mode != "fresh_machine":
            raise AuthorityDenied(
                "unknown recovery mode",
                code=Code.INPUT_GAP,
                obj=f"mode={evidence.mode}",
                rule="recovery supports single_machine or fresh_machine",
                alternative="choose one supported recovery mode",
                evidence=f"mode={evidence.mode}",
            )

        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            state = meta.get("state", "uninitialized")
            if state == "sealed":
                raise AuthorityDenied(
                    "home is sealed; recover through the handoff",
                    code=Code.HOME_SEALED,
                    obj=f"machine={self.machine_id}",
                    rule="sealed homes complete MoveHome instead of recovery",
                    alternative="complete MoveHome with the bound target",
                    evidence="state=sealed",
                )
            if state == "retired":
                raise AuthorityDenied(
                    "home is retired and cannot recover in place",
                    code=Code.HOME_RETIRED,
                    obj=f"machine={self.machine_id}",
                    rule="retired homes never resume; no timeout rollback",
                    alternative="continue on the activated target home",
                    evidence="state=retired",
                )
            body = self.registry.require_fresh(conn)
            current_digest = self.registry.marker_digest(body)
            if (
                evidence.observed_marker_digest is not None
                and evidence.observed_marker_digest != current_digest
            ):
                raise AuthorityUncertain(
                    "registration_stale",
                    "observed registration head is older than the protected registration",
                    obj=str(self.registry.marker_path),
                    rule=(
                        "re-issuing authority requires the latest local "
                        "protected registration, consumed challenges and "
                        "revocations"
                    ),
                    alternative="re-read the protected registration",
                    evidence="observed_digest_mismatch",
                    details={
                        "observed": evidence.observed_marker_digest,
                        "current": current_digest,
                    },
                )
            if state == "active":
                generation = int(meta.get("home_generation", "0"))
                fence = int(meta.get("fence", "0"))
                return RecoveryReceipt(
                    project_id=self.project_id,
                    mode="fresh_machine",
                    read_only=False,
                    authority_granted=True,
                    generation_before=generation,
                    generation_after=generation,
                    fence_before=fence,
                    fence_after=fence,
                    business_manifest_digest=evidence.business_manifest_digest,
                    marker_digest=current_digest,
                    ignored_old_records=tuple(ignored),
                    proof_kind=evidence.proof_kind or "registered_activation",
                    note=(
                        "authority comes from the registered protected "
                        "activation; freshness verified"
                    ),
                )
            if evidence.proof_kind is None:
                return RecoveryReceipt(
                    project_id=self.project_id,
                    mode="fresh_machine",
                    read_only=True,
                    authority_granted=False,
                    generation_before=0,
                    generation_after=0,
                    fence_before=0,
                    fence_after=0,
                    business_manifest_digest=evidence.business_manifest_digest,
                    marker_digest=current_digest,
                    ignored_old_records=tuple(ignored),
                    proof_kind=None,
                    note=(
                        "business manifest checked read-only; no handoff proof "
                        "or old-end isolation; execution authority not granted"
                    ),
                )
            if evidence.proof_kind == "handoff":
                raise AuthorityDenied(
                    "handoff proof is not registered in the protected registry",
                    code=Code.HANDOFF_NOT_REGISTERED,
                    obj=f"handoff={evidence.handoff_id or evidence.proof or '-'}",
                    rule=(
                        "retirement and activation must be registered outside "
                        "the project copy via MoveHome"
                    ),
                    alternative=(
                        "perform MoveHome into the target protected "
                        "registration, then acquire in a new session"
                    ),
                    evidence="activation_not_registered",
                )
            if evidence.proof_kind == "old_end_isolation":
                if (
                    not evidence.proof
                    or not str(evidence.proof).strip()
                    or evidence.source_generation is None
                    or int(evidence.source_generation) < 0
                ):
                    raise AuthorityDenied(
                        "old-end isolation proof is incomplete",
                        code=Code.PROOF_INCOMPLETE,
                        obj="proof_kind=old_end_isolation",
                        rule=("isolation proof needs evidence digest and the source generation"),
                        alternative=(
                            "record isolation evidence and source generation before activating"
                        ),
                        evidence="isolation_proof_incomplete",
                    )
                if evidence.unknown_external_actions:
                    raise AuthorityUncertain(
                        "unknown_external_actions",
                        "unknown external actions must be verified before activation",
                        obj=f"actions={list(evidence.unknown_external_actions)}",
                        rule="activation stops while side effects are unknown",
                        alternative="verify each operation id first",
                        evidence=(f"unknown={list(evidence.unknown_external_actions)}"),
                    )
                for check in evidence.side_effects:
                    if check.state not in ("confirmed", "none"):
                        raise AuthorityUncertain(
                            "unconfirmed_side_effects",
                            "side effects are not verified before activation",
                            obj=f"action={check.action_id}",
                            rule="old-end isolation requires confirmed side effects",
                            alternative="verify each issued operation id first",
                            evidence=f"state={check.state}",
                        )
                generation_after = int(evidence.source_generation) + 1
                fence_before = int(meta.get("fence", "0"))
                fence_after = fence_before + 1
                self.registry.set_meta(conn, "state", "active")
                self.registry.set_meta(conn, "home_generation", str(generation_after))
                self.registry.set_meta(conn, "fence", str(fence_after))
                self.registry.set_meta(conn, "last_clock_at", iso(now))
                conn.execute(
                    "INSERT INTO homes ("
                    "generation, project_id, machine_id, state, activated_at, "
                    "watermark, source_generation"
                    ") VALUES (?, ?, ?, 'active', ?, ?, ?)",
                    (
                        generation_after,
                        self.project_id,
                        self.machine_id,
                        iso(now),
                        evidence.business_manifest_digest,
                        int(evidence.source_generation),
                    ),
                )
                conn.execute(
                    "INSERT INTO revocations ("
                    "generation, fence_before, fence_after, reason, evidence, "
                    "at, actor, session_id"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        generation_after,
                        fence_before,
                        fence_after,
                        "old_end_isolation",
                        str(evidence.proof),
                        iso(now),
                        binding.actor_id,
                        binding.session_id,
                    ),
                )
                self.registry.append_event(
                    conn,
                    "home.activated_by_isolation",
                    now,
                    actor=binding.actor_id,
                    session_id=binding.session_id,
                    payload={
                        "proof": str(evidence.proof),
                        "generation_after": generation_after,
                        "business_manifest_digest": (evidence.business_manifest_digest),
                        "fence_before": fence_before,
                        "fence_after": fence_after,
                    },
                )
                self.registry.refresh_marker(conn, now)
                marker_digest = self.registry.marker_digest_for_conn(conn)
                return RecoveryReceipt(
                    project_id=self.project_id,
                    mode="fresh_machine",
                    read_only=False,
                    authority_granted=True,
                    generation_before=0,
                    generation_after=generation_after,
                    fence_before=fence_before,
                    fence_after=fence_after,
                    business_manifest_digest=evidence.business_manifest_digest,
                    marker_digest=marker_digest,
                    ignored_old_records=tuple(ignored),
                    proof_kind="old_end_isolation",
                    note=(
                        "old-end isolation proof registered; new generation "
                        "activated outside the project copy"
                    ),
                )
            raise AuthorityDenied(
                "unknown recovery proof kind",
                code=Code.INVALID_AUTHORITY_SOURCE,
                obj=f"proof_kind={evidence.proof_kind}",
                rule="recovery accepts only registered handoff or old-end isolation",
                alternative=("use MoveHome registration or isolation evidence"),
                evidence=f"proof_kind={evidence.proof_kind}",
            )
