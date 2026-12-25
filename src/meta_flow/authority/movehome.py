"""MoveHome: cross-machine takeover with sealed -> retired -> activation."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .clock import from_iso, iso
from .errors import (
    AuthorityConflict,
    AuthorityDenied,
    AuthorityUncertain,
    Code,
)
from .models import (
    HomeBinding,
    InFlightAction,
    MoveReceipt,
    RetireCredential,
    TargetBinding,
    Watermark,
    canonical_json,
    sha256_hex,
)
from .registry import ProtectedRegistry, _is_within, registry_db_path


class MoveHomeMixin:
    """Methods composed into :class:`AuthorityService`."""

    def _validate_target_binding(
        self,
        target: TargetBinding,
        *,
        require_observed_watermark: bool,
    ) -> dict[str, Any]:
        if not isinstance(target, TargetBinding):
            raise AuthorityDenied(
                "target binding is required",
                code=Code.TARGET_INVALID,
                obj="targetBinding",
                rule="MoveHome binds the designated target write point",
                alternative="supply a TargetBinding with project, machine and protected dir",
                evidence=f"type={type(target).__name__}",
            )
        if target.project_id != self.project_id:
            raise AuthorityDenied(
                "target binding belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={target.project_id}",
                rule="handoff is project-scoped",
                alternative="use the target binding of the current project",
                evidence=f"current_project={self.project_id}",
            )
        if not isinstance(target.machine_id, str) or not target.machine_id.strip():
            raise AuthorityDenied(
                "target machine id is missing",
                code=Code.TARGET_INVALID,
                obj="targetBinding.machineId",
                rule="the target write point must be machine-bound",
                alternative="resolve the target machine binding",
                evidence="target_machine_empty",
            )
        if target.machine_id == self.machine_id:
            raise AuthorityDenied(
                "target write point must be a different machine",
                code=Code.TARGET_INVALID,
                obj=f"machine={target.machine_id}",
                rule="cross-machine takeover requires a distinct target write point",
                alternative="bind MoveHome to the target machine's protected registration",
                evidence="target_machine_equals_source",
            )
        protected = Path(target.protected_dir).expanduser().resolve()
        if protected == self.protected_dir:
            raise AuthorityDenied(
                "target shares the source protected registration directory",
                code=Code.TARGET_INVALID,
                obj=str(protected),
                rule="source and target need separate protected registrations",
                alternative="use a distinct protected directory on the target machine",
                evidence="target_protected_equals_source",
            )
        if _is_within(protected, self.project_dir):
            raise AuthorityDenied(
                "target protected directory is inside the source project copy",
                code=Code.REGISTRATION_UNSAFE,
                obj=str(protected),
                rule="protected registration must stay outside any project copy",
                alternative="place target registration outside the project roots",
                evidence=f"source_project={self.project_dir}",
            )
        project_dir: Path | None = None
        if target.project_dir is not None:
            project_dir = Path(target.project_dir).expanduser().resolve()
            if _is_within(protected, project_dir):
                raise AuthorityDenied(
                    "target protected directory is inside the target project copy",
                    code=Code.REGISTRATION_UNSAFE,
                    obj=str(protected),
                    rule="protected registration must stay outside any project copy",
                    alternative="place target registration outside the project roots",
                    evidence=f"target_project={project_dir}",
                )
        if require_observed_watermark and target.observed_watermark is None:
            raise AuthorityDenied(
                "target has not presented its observed snapshot watermark",
                code=Code.STALE_SNAPSHOT,
                obj=f"target={target.machine_id}",
                rule="both ends must present the current business snapshot watermark",
                alternative="read the latest valid snapshot on the target first",
                evidence="observed_watermark_missing",
            )
        payload = {
            "project": target.project_id,
            "machine": target.machine_id,
            "protected_dir": str(protected),
            "project_dir": str(project_dir) if project_dir else "",
        }
        return {
            "project_id": target.project_id,
            "machine_id": target.machine_id,
            "protected_dir": protected,
            "project_dir": project_dir,
            "target_digest": sha256_hex(canonical_json(payload)),
        }

    def _validate_watermark(self, watermark: Watermark, target: TargetBinding) -> Watermark:
        if (
            not isinstance(watermark, Watermark)
            or not isinstance(watermark.revision, int)
            or watermark.revision < 0
            or not isinstance(watermark.digest, str)
            or not watermark.digest.strip()
        ):
            raise AuthorityDenied(
                "watermark is missing or malformed",
                code=Code.INPUT_GAP,
                obj="watermark",
                rule="MoveHome binds the latest business snapshot watermark",
                alternative="supply revision and digest of the latest valid snapshot",
                evidence="watermark_invalid",
            )
        observed = target.observed_watermark
        if observed is None:
            raise AuthorityDenied(
                "target has not presented its observed snapshot watermark",
                code=Code.STALE_SNAPSHOT,
                obj=f"target={target.machine_id}",
                rule="stale snapshots must not activate",
                alternative="read the latest valid snapshot on the target first",
                evidence="observed_watermark_missing",
            )
        if observed.revision < watermark.revision:
            raise AuthorityDenied(
                "target snapshot is older than the source watermark",
                code=Code.STALE_SNAPSHOT,
                obj=f"target_revision={observed.revision}",
                rule="stale snapshots must not activate",
                alternative="re-read the latest valid business snapshot on target",
                evidence=f"source_revision={watermark.revision}",
            )
        if observed.revision > watermark.revision:
            raise AuthorityDenied(
                "source watermark is older than the target snapshot",
                code=Code.WATERMARK_MISMATCH,
                obj=f"source_revision={watermark.revision}",
                rule="both ends must agree on the current business snapshot",
                alternative="re-read and reconcile the snapshot on both ends",
                evidence=f"target_revision={observed.revision}",
            )
        if observed.digest != watermark.digest:
            raise AuthorityDenied(
                "source and target snapshot digests differ",
                code=Code.WATERMARK_MISMATCH,
                obj=f"revision={watermark.revision}",
                rule="handoff must bind one identical business snapshot",
                alternative="re-read and reconcile the snapshot on both ends",
                evidence="digest_mismatch",
            )
        return watermark

    def _challenge_digest(self, challenge: str) -> str:
        if (
            not isinstance(challenge, str)
            or len(challenge.strip()) < 16
            or len(set(challenge.strip())) < 4
        ):
            raise AuthorityDenied(
                "transfer challenge is missing or too weak",
                code=Code.CHALLENGE_INVALID,
                obj="challenge",
                rule="MoveHome requires a high-entropy unique challenge",
                alternative="generate a fresh random challenge (>= 16 characters)",
                evidence=f"length={len(challenge) if isinstance(challenge, str) else 0}",
            )
        return sha256_hex(f"{self.project_id}:{challenge.strip()}")

    @staticmethod
    def _validate_source_binding(source: HomeBinding, meta: Mapping[str, str]) -> None:
        if not isinstance(source, HomeBinding):
            raise AuthorityDenied(
                "source home binding is required",
                code=Code.INPUT_GAP,
                obj="source",
                rule="MoveHome requires the source home binding",
                alternative="supply HomeBinding(project, machine, generation)",
                evidence=f"type={type(source).__name__}",
            )
        if source.project_id != meta.get("project_id"):
            raise AuthorityDenied(
                "source binding belongs to another project",
                code=Code.PROJECT_MISMATCH,
                obj=f"project={source.project_id}",
                rule="handoff is project-scoped",
                alternative="use the source binding of the current project",
                evidence=f"registry_project={meta.get('project_id')}",
            )
        if source.machine_id != meta.get("machine_id"):
            raise AuthorityDenied(
                "source binding belongs to another machine",
                code=Code.MACHINE_MISMATCH,
                obj=f"machine={source.machine_id}",
                rule="the source home must match the protected registration",
                alternative="use the current machine binding",
                evidence=f"registry_machine={meta.get('machine_id')}",
            )
        current_generation = int(meta.get("home_generation", "0"))
        if int(source.generation) != current_generation:
            raise AuthorityDenied(
                "source generation is not the current home generation",
                code=Code.OLD_GENERATION,
                obj=f"source_generation={source.generation}",
                rule="MoveHome source must be the current home generation",
                alternative="read the current protected registration and retry",
                evidence=f"current_generation={current_generation}",
            )

    def _validate_move_replay(
        self,
        existing: Mapping[str, Any],
        info: Mapping[str, Any],
        source: HomeBinding,
        watermark: Watermark,
        target: TargetBinding,
    ) -> None:
        if (
            existing["target_digest"] != info["target_digest"]
            or existing["target_machine_id"] != target.machine_id
        ):
            raise AuthorityDenied(
                "challenge is already bound to a different target",
                code=Code.CHALLENGE_REUSED,
                obj=f"move={existing['move_id']}",
                rule="transfer challenge is unique and single-target",
                alternative="generate a new challenge for a different target",
                evidence=f"bound_target={existing['target_machine_id']}",
            )
        if int(existing["source_generation"]) != int(source.generation):
            raise AuthorityDenied(
                "challenge is already bound to another source generation",
                code=Code.CHALLENGE_REUSED,
                obj=f"move={existing['move_id']}",
                rule="transfer challenge binds one source generation",
                alternative="use the original generation/challenge or a new challenge",
                evidence=f"bound_generation={existing['source_generation']}",
            )
        if (
            int(existing["watermark_revision"]) != watermark.revision
            or existing["watermark_digest"] != watermark.digest
        ):
            raise AuthorityDenied(
                "challenge is already bound to another watermark",
                code=Code.CHALLENGE_REUSED,
                obj=f"move={existing['move_id']}",
                rule="idempotent challenge retries must repeat the exact request",
                alternative="repeat the original MoveHome request or use a new challenge",
                evidence="watermark_mismatch_on_replay",
            )

    def _peek_target(
        self,
        info: Mapping[str, Any],
        ch_digest: str,
        source_machine: str,
        source_generation: int,
        watermark: Watermark,
    ) -> tuple[str, dict[str, Any] | None]:
        db_path = registry_db_path(self.project_id, info["protected_dir"])
        if not db_path.exists():
            return "uninitialized", None
        try:
            reg = ProtectedRegistry(
                self.project_id,
                info["protected_dir"],
                info["machine_id"],
                project_dir=info["project_dir"],
                busy_timeout_ms=self.registry.busy_timeout_ms,
                max_retries=self.registry.max_retries,
            )
        except AuthorityDenied as exc:
            if exc.code in (Code.MACHINE_MISMATCH, Code.PROJECT_MISMATCH):
                raise AuthorityDenied(
                    "target protected registration belongs to another binding",
                    code=Code.TARGET_BINDING_MISMATCH,
                    obj=f"target={info['machine_id']}",
                    rule="target protected registration must match the target binding",
                    alternative="use the target machine's own protected registration",
                    evidence=f"underlying={exc.code}",
                ) from exc
            raise
        with reg.transaction(immediate=False) as conn:
            meta = reg.meta(conn)
            state = meta.get("state", "uninitialized")
            if state == "uninitialized":
                return "uninitialized", None
            if state == "active":
                act = conn.execute(
                    "SELECT * FROM activations WHERE project_id = ?",
                    (self.project_id,),
                ).fetchone()
                if act is None:
                    return "active_other", None
                act_dict = dict(act)
                if self._activation_matches(
                    act_dict,
                    ch_digest,
                    source_machine,
                    source_generation,
                    watermark,
                    info,
                ):
                    return "activated_same", act_dict
                if act["challenge_digest"] == ch_digest:
                    return "challenge_conflict", act_dict
                return "active_other", act_dict
            if state in ("sealed", "retired"):
                return "retired", None
            return state, None

    @staticmethod
    def _activation_matches(
        act: Mapping[str, Any],
        ch_digest: str,
        source_machine: str,
        source_generation: int,
        watermark: Watermark,
        info: Mapping[str, Any],
    ) -> bool:
        return (
            act["challenge_digest"] == ch_digest
            and act["source_machine_id"] == source_machine
            and int(act["source_generation"]) == int(source_generation)
            and act["machine_id"] == info["machine_id"]
            and int(act["watermark_revision"]) == watermark.revision
            and act["watermark_digest"] == watermark.digest
        )

    def _ensure_target_registry(self, info: Mapping[str, Any]) -> ProtectedRegistry:
        try:
            return ProtectedRegistry(
                self.project_id,
                info["protected_dir"],
                info["machine_id"],
                project_dir=info["project_dir"],
                busy_timeout_ms=self.registry.busy_timeout_ms,
                max_retries=self.registry.max_retries,
            )
        except AuthorityDenied as exc:
            if exc.code in (Code.MACHINE_MISMATCH, Code.PROJECT_MISMATCH):
                raise AuthorityDenied(
                    "target protected registration belongs to another binding",
                    code=Code.TARGET_BINDING_MISMATCH,
                    obj=f"target={info['machine_id']}",
                    rule="target protected registration must match the target binding",
                    alternative="use the target machine's own protected registration",
                    evidence=f"underlying={exc.code}",
                ) from exc
            raise

    def _receipt_from_move_row(
        self,
        row: Mapping[str, Any],
        *,
        idempotent_replay: bool,
        resumed: bool = False,
    ) -> MoveReceipt:
        payload: dict[str, Any] = {}
        raw_receipt = row.get("activation_receipt_json")
        if raw_receipt:
            try:
                payload = json.loads(raw_receipt)
            except ValueError:
                payload = {}
        retire_credential = None
        raw_retire = row.get("retire_credential_json")
        if raw_retire:
            retire_credential = RetireCredential.from_dict(json.loads(raw_retire))
        activated_generation = int(
            payload.get("activated_generation", int(row["source_generation"]) + 1)
        )
        activated_raw = row.get("activated_at") or payload.get("activated_at")
        activated_at = from_iso(activated_raw) if activated_raw else self._now()
        return MoveReceipt(
            move_id=row["move_id"],
            seal_id=row["seal_id"] or payload.get("seal_id", ""),
            retire_id=row["retire_id"] or payload.get("retire_id", ""),
            project_id=self.project_id,
            source_machine_id=row["source_machine_id"],
            source_generation=int(row["source_generation"]),
            target_machine_id=row["target_machine_id"],
            activated_generation=activated_generation,
            watermark=Watermark(int(row["watermark_revision"]), str(row["watermark_digest"])),
            state=row["state"],
            activated_at=activated_at,
            idempotent_replay=idempotent_replay,
            resumed=resumed,
            retire_credential=retire_credential,
        )

    def move_home(
        self,
        source: HomeBinding,
        target_binding: TargetBinding,
        challenge: str,
        watermark: Watermark,
        *,
        in_flight_actions: Sequence[InFlightAction] = (),
        fault_hook: Callable[[str], None] | None = None,
    ) -> MoveReceipt:
        if not isinstance(source, HomeBinding):
            raise AuthorityDenied(
                "source home binding is required",
                code=Code.INPUT_GAP,
                obj="source",
                rule="MoveHome requires the source home binding",
                alternative="supply HomeBinding(project, machine, generation)",
                evidence=f"type={type(source).__name__}",
            )
        info = self._validate_target_binding(target_binding, require_observed_watermark=True)
        wm = self._validate_watermark(watermark, target_binding)
        ch_digest = self._challenge_digest(challenge)
        self._check_drained_actions(tuple(in_flight_actions), obj_prefix="in_flight_actions")
        hook = fault_hook if fault_hook is not None else self.fault_hook

        with self.registry.transaction(immediate=False) as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            self._validate_source_binding(source, meta)
            existing_row = conn.execute(
                "SELECT * FROM moves WHERE challenge_digest = ?", (ch_digest,)
            ).fetchone()
            existing = dict(existing_row) if existing_row is not None else None
            source_state = meta.get("state", "uninitialized")

        started_existing = existing is not None
        if existing is not None:
            self._validate_move_replay(existing, info, source, wm, target_binding)
            if existing["state"] == "activated":
                return self._receipt_from_move_row(existing, idempotent_replay=True)
            move_id = existing["move_id"]
        else:
            if source_state == "sealed":
                raise AuthorityDenied(
                    "source home is sealed for an existing handoff",
                    code=Code.HOME_SEALED,
                    obj=f"machine={self.machine_id}",
                    rule="sealed home only continues the bound target/challenge",
                    alternative=(
                        "continue the original target/challenge or inspect the "
                        "protected registration"
                    ),
                    evidence="state=sealed",
                )
            if source_state == "retired":
                raise AuthorityDenied(
                    "source home is retired; no timeout rollback exists",
                    code=Code.HOME_RETIRED,
                    obj=f"machine={self.machine_id}",
                    rule="retired homes never resume",
                    alternative="complete the handoff on the activated target",
                    evidence="state=retired",
                )
            if source_state == "uninitialized":
                raise AuthorityDenied(
                    "source home is not activated",
                    code=Code.HOME_NOT_ACTIVE,
                    obj=f"machine={self.machine_id}",
                    rule="only an active home can hand off",
                    alternative="activate the source home first",
                    evidence="state=uninitialized",
                )
            if source_state != "active":
                raise AuthorityDenied(
                    "source home state does not allow handoff",
                    code=Code.CONFLICT,
                    obj=f"state={source_state}",
                    rule="MoveHome starts from the active home",
                    alternative="inspect the protected registration",
                    evidence=f"state={source_state}",
                )
            target_state, _ = self._peek_target(
                info,
                ch_digest,
                source.machine_id,
                source.generation,
                wm,
            )
            if target_state == "activated_same":
                raise AuthorityUncertain(
                    "registration_inconsistent",
                    "target is already activated with this challenge but the "
                    "source registration has no matching move",
                    obj=f"target={target_binding.machine_id}",
                    rule=(
                        "retirement and activation must both be present before reissuing authority"
                    ),
                    alternative=(
                        "inspect both protected registrations; stop writing until reconciled"
                    ),
                    evidence="target_activated_without_source_move",
                )
            if target_state == "challenge_conflict":
                raise AuthorityDenied(
                    "target consumed this challenge for another source",
                    code=Code.CHALLENGE_REUSED,
                    obj=f"target={target_binding.machine_id}",
                    rule="transfer challenge is unique across attempts",
                    alternative="generate a fresh challenge",
                    evidence="target_challenge_conflict",
                )
            if target_state == "active_other":
                raise AuthorityDenied(
                    "target write point is already active",
                    code=Code.TARGET_ALREADY_ACTIVE,
                    obj=f"target={target_binding.machine_id}",
                    rule="target must be unactivated; old end must be retired",
                    alternative="use a clean target write point",
                    evidence="target_active",
                )
            if target_state == "retired":
                raise AuthorityDenied(
                    "target write point was retired and cannot be activated again",
                    code=Code.TARGET_RETIRED,
                    obj=f"target={target_binding.machine_id}",
                    rule="retired targets never activate another generation",
                    alternative="use a different clean target write point",
                    evidence="target_retired",
                )
            if target_state != "uninitialized":
                raise AuthorityDenied(
                    "target write point state is not usable",
                    code=Code.TARGET_INVALID,
                    obj=f"target={target_binding.machine_id}",
                    rule="target must be unactivated",
                    alternative="use a clean target write point",
                    evidence=f"target_state={target_state}",
                )
            if hook is not None:
                hook("before_seal")
            now = self._now()
            with self.registry.transaction() as conn:
                self.registry.require_fresh(conn)
                meta = self.registry.meta(conn)
                self._validate_source_binding(source, meta)
                if meta.get("state") != "active":
                    raise AuthorityConflict(
                        "source home state changed during sealing",
                        code=Code.CONFLICT,
                        obj=f"machine={self.machine_id}",
                        rule="seal starts from the active home",
                        alternative="re-read the protected registration and retry",
                        evidence=f"state={meta.get('state')}",
                    )
                active = self.registry.active_leases(conn)
                if active:
                    ids = [row["lease_id"] for row in active]
                    raise AuthorityDenied(
                        "source still holds active execution rights",
                        code=Code.SOURCE_NOT_QUIESCENT,
                        obj=f"leases={ids}",
                        rule="old right must be released before sealing",
                        alternative="yield leases or reclaim expired ones before MoveHome",
                        evidence=f"active_leases={ids}",
                        details={"lease_ids": ids},
                    )
                self._check_issuance_clock(meta, now)
                move_id = f"MV-{uuid.uuid4().hex[:16]}"
                seal_id = f"SEAL-{uuid.uuid4().hex[:16]}"
                watermark_json = canonical_json({"revision": wm.revision, "digest": wm.digest})
                self.registry.set_meta(conn, "state", "sealed")
                self.registry.set_meta(conn, "last_clock_at", iso(now))
                updated = conn.execute(
                    "UPDATE homes SET state = 'sealed', seal_id = ?, "
                    "challenge_digest = ?, watermark = ? WHERE generation = ?",
                    (seal_id, ch_digest, watermark_json, source.generation),
                )
                if updated.rowcount == 0:
                    conn.execute(
                        "INSERT INTO homes ("
                        "generation, project_id, machine_id, state, activated_at, "
                        "seal_id, challenge_digest, watermark, source_generation"
                        ") VALUES (?, ?, ?, 'sealed', ?, ?, ?, ?, ?)",
                        (
                            source.generation,
                            self.project_id,
                            self.machine_id,
                            iso(now),
                            seal_id,
                            ch_digest,
                            watermark_json,
                            source.generation,
                        ),
                    )
                conn.execute(
                    "INSERT INTO moves ("
                    "move_id, challenge_digest, target_digest, "
                    "target_machine_id, target_protected_dir, target_project_dir, "
                    "source_generation, source_machine_id, state, seal_id, "
                    "watermark_revision, watermark_digest, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'sealed', ?, ?, ?, ?, ?)",
                    (
                        move_id,
                        ch_digest,
                        info["target_digest"],
                        target_binding.machine_id,
                        str(info["protected_dir"]),
                        (str(info["project_dir"]) if info["project_dir"] is not None else None),
                        source.generation,
                        self.machine_id,
                        seal_id,
                        wm.revision,
                        wm.digest,
                        iso(now),
                        iso(now),
                    ),
                )
                conn.execute(
                    "INSERT INTO consumed_challenges ("
                    "challenge_digest, move_id, target_machine_id, "
                    "source_generation, state, consumed_at"
                    ") VALUES (?, ?, ?, ?, 'sealed', ?)",
                    (
                        ch_digest,
                        move_id,
                        target_binding.machine_id,
                        source.generation,
                        iso(now),
                    ),
                )
                self.registry.append_event(
                    conn,
                    "home.sealed",
                    now,
                    actor="move_home",
                    payload={
                        "move_id": move_id,
                        "seal_id": seal_id,
                        "target_machine_id": target_binding.machine_id,
                        "source_generation": source.generation,
                        "watermark": {
                            "revision": wm.revision,
                            "digest": wm.digest,
                        },
                    },
                )
                self.registry.refresh_marker(conn, now)
            if hook is not None:
                hook("after_seal")

        with self.registry.transaction(immediate=False) as conn:
            self.registry.require_fresh(conn)
            row = conn.execute("SELECT * FROM moves WHERE move_id = ?", (move_id,)).fetchone()
            if row is None:
                raise AuthorityConflict(
                    "move record disappeared from the protected registration",
                    code=Code.CONFLICT,
                    obj=f"move={move_id}",
                    rule="move state lives in the protected registration",
                    alternative="inspect the protected registration",
                    evidence="move_not_found",
                )
            move_state = row["state"]
        if move_state == "sealed":
            now = self._now()
            with self.registry.transaction() as conn:
                self.registry.require_fresh(conn)
                meta = self.registry.meta(conn)
                row = conn.execute("SELECT * FROM moves WHERE move_id = ?", (move_id,)).fetchone()
                if row is None or row["state"] != "sealed":
                    raise AuthorityConflict(
                        "move state changed during retirement",
                        code=Code.CONFLICT,
                        obj=f"move={move_id}",
                        rule="seal->retire is atomic per phase",
                        alternative="re-read the protected registration and retry",
                        evidence="move_state_changed",
                    )
                if meta.get("state") != "sealed":
                    raise AuthorityConflict(
                        "source home state changed during retirement",
                        code=Code.CONFLICT,
                        obj=f"machine={self.machine_id}",
                        rule="seal->retire is atomic per phase",
                        alternative="re-read the protected registration and retry",
                        evidence=f"state={meta.get('state')}",
                    )
                self._check_issuance_clock(meta, now)
                retire_id = f"RET-{uuid.uuid4().hex[:16]}"
                fence_before = int(meta.get("fence", "0"))
                fence_after = fence_before + 1
                self.registry.set_meta(conn, "state", "retired")
                self.registry.set_meta(conn, "fence", str(fence_after))
                self.registry.set_meta(conn, "last_clock_at", iso(now))
                conn.execute(
                    "UPDATE homes SET state = 'retired', retired_at = ?, "
                    "retire_id = ? WHERE generation = ?",
                    (iso(now), retire_id, source.generation),
                )
                credential = RetireCredential(
                    move_id=move_id,
                    retire_id=retire_id,
                    project_id=self.project_id,
                    source_machine_id=self.machine_id,
                    source_generation=source.generation,
                    target_machine_id=target_binding.machine_id,
                    target_digest=info["target_digest"],
                    watermark_revision=wm.revision,
                    watermark_digest=wm.digest,
                    retired_at=iso(now),
                    challenge_digest=ch_digest,
                )
                credential = credential.with_signature(
                    self.registry.sign(credential.signing_payload())
                )
                conn.execute(
                    "UPDATE moves SET state = 'retired', retire_id = ?, "
                    "retired_at = ?, updated_at = ?, retire_credential_json = ? "
                    "WHERE move_id = ?",
                    (
                        retire_id,
                        iso(now),
                        iso(now),
                        canonical_json(credential.to_dict()),
                        move_id,
                    ),
                )
                conn.execute(
                    "UPDATE consumed_challenges SET state = 'retired' WHERE challenge_digest = ?",
                    (ch_digest,),
                )
                self.registry.append_event(
                    conn,
                    "home.retired",
                    now,
                    actor="move_home",
                    payload={
                        "move_id": move_id,
                        "retire_id": retire_id,
                        "fence_before": fence_before,
                        "fence_after": fence_after,
                        "watermark": {
                            "revision": wm.revision,
                            "digest": wm.digest,
                        },
                    },
                )
                self.registry.refresh_marker(conn, now)
            if hook is not None:
                hook("after_retire")

        with self.registry.transaction(immediate=False) as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            row = conn.execute("SELECT * FROM moves WHERE move_id = ?", (move_id,)).fetchone()
            if row is None:
                raise AuthorityConflict(
                    "move record disappeared from the protected registration",
                    code=Code.CONFLICT,
                    obj=f"move={move_id}",
                    rule="move state lives in the protected registration",
                    alternative="inspect the protected registration",
                    evidence="move_not_found",
                )
            move_state = row["state"]
            row_dict = dict(row)
            source_fence = int(meta.get("fence", "0"))

        if move_state != "activated":
            if move_state != "retired":
                raise AuthorityConflict(
                    "move is not retired before activation",
                    code=Code.CONFLICT,
                    obj=f"move={move_id}",
                    rule="sealed -> retired -> activated order is enforced",
                    alternative="inspect the protected registration",
                    evidence=f"state={move_state}",
                )
            target_registry = self._ensure_target_registry(info)
            activated_now = False
            now = self._now()
            with target_registry.transaction() as conn:
                target_registry.require_fresh(conn)
                target_meta = target_registry.meta(conn)
                target_state = target_meta.get("state", "uninitialized")
                activation = conn.execute(
                    "SELECT * FROM activations WHERE project_id = ?",
                    (self.project_id,),
                ).fetchone()
                if target_state == "active":
                    if activation is not None and self._activation_matches(
                        dict(activation),
                        ch_digest,
                        source.machine_id,
                        source.generation,
                        wm,
                        info,
                    ):
                        pass
                    elif activation is not None and activation["challenge_digest"] == ch_digest:
                        raise AuthorityDenied(
                            "target consumed this challenge for another source",
                            code=Code.CHALLENGE_REUSED,
                            obj=f"target={target_binding.machine_id}",
                            rule="transfer challenge is unique across attempts",
                            alternative="generate a fresh challenge",
                            evidence="target_challenge_conflict",
                        )
                    else:
                        raise AuthorityDenied(
                            "target write point is already active",
                            code=Code.TARGET_ALREADY_ACTIVE,
                            obj=f"target={target_binding.machine_id}",
                            rule="target must be unactivated before activation",
                            alternative="use a clean target write point",
                            evidence="target_active",
                        )
                elif target_state == "uninitialized":
                    new_generation = source.generation + 1
                    target_fence = source_fence + 1
                    payload = {
                        "move_id": move_id,
                        "seal_id": row_dict["seal_id"],
                        "retire_id": row_dict["retire_id"],
                        "project_id": self.project_id,
                        "source_machine_id": self.machine_id,
                        "source_generation": source.generation,
                        "target_machine_id": target_binding.machine_id,
                        "activated_generation": new_generation,
                        "watermark": {
                            "revision": wm.revision,
                            "digest": wm.digest,
                        },
                        "activated_at": iso(now),
                    }
                    target_registry.set_meta(conn, "state", "active")
                    target_registry.set_meta(conn, "home_generation", str(new_generation))
                    target_registry.set_meta(conn, "fence", str(target_fence))
                    target_registry.set_meta(conn, "last_clock_at", iso(now))
                    conn.execute(
                        "INSERT INTO homes ("
                        "generation, project_id, machine_id, state, "
                        "activated_at, seal_id, retire_id, challenge_digest, "
                        "watermark, source_machine_id, source_generation"
                        ") VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)",
                        (
                            new_generation,
                            self.project_id,
                            target_binding.machine_id,
                            iso(now),
                            row_dict["seal_id"],
                            row_dict["retire_id"],
                            ch_digest,
                            canonical_json(payload["watermark"]),
                            self.machine_id,
                            source.generation,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO activations ("
                        "project_id, machine_id, generation, source_machine_id, "
                        "source_generation, challenge_digest, retire_id, "
                        "watermark_revision, watermark_digest, activated_at, "
                        "receipt_json"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            self.project_id,
                            target_binding.machine_id,
                            new_generation,
                            self.machine_id,
                            source.generation,
                            ch_digest,
                            row_dict["retire_id"],
                            wm.revision,
                            wm.digest,
                            iso(now),
                            canonical_json(payload),
                        ),
                    )
                    conn.execute(
                        "INSERT INTO consumed_challenges ("
                        "challenge_digest, move_id, target_machine_id, "
                        "source_generation, state, consumed_at"
                        ") VALUES (?, ?, ?, ?, 'activated', ?)",
                        (
                            ch_digest,
                            move_id,
                            target_binding.machine_id,
                            source.generation,
                            iso(now),
                        ),
                    )
                    target_registry.append_event(
                        conn,
                        "home.activated",
                        now,
                        actor="move_home",
                        payload=payload,
                    )
                    target_registry.refresh_marker(conn, now)
                    activated_now = True
                else:
                    raise AuthorityDenied(
                        "target write point was retired or sealed",
                        code=Code.TARGET_RETIRED,
                        obj=f"target={target_binding.machine_id}",
                        rule="retired targets never activate another generation",
                        alternative="use a clean target write point",
                        evidence=f"target_state={target_state}",
                    )
            if activated_now and hook is not None:
                hook("after_target_activation")

        now = self._now()
        with self.registry.transaction() as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            row = conn.execute("SELECT * FROM moves WHERE move_id = ?", (move_id,)).fetchone()
            if row is None:
                raise AuthorityConflict(
                    "move record disappeared from the protected registration",
                    code=Code.CONFLICT,
                    obj=f"move={move_id}",
                    rule="move state lives in the protected registration",
                    alternative="inspect the protected registration",
                    evidence="move_not_found",
                )
            if row["state"] != "activated":
                if row["state"] != "retired":
                    raise AuthorityConflict(
                        "move state does not allow activation completion",
                        code=Code.CONFLICT,
                        obj=f"move={move_id}",
                        rule="activation completes only from retired",
                        alternative="inspect the protected registration",
                        evidence=f"state={row['state']}",
                    )
                fence_before = int(meta.get("fence", "0"))
                fence_after = fence_before + 1
                activated_at = iso(now)
                payload = {
                    "move_id": move_id,
                    "seal_id": row["seal_id"],
                    "retire_id": row["retire_id"],
                    "project_id": self.project_id,
                    "source_machine_id": self.machine_id,
                    "source_generation": source.generation,
                    "target_machine_id": target_binding.machine_id,
                    "activated_generation": source.generation + 1,
                    "watermark": {
                        "revision": wm.revision,
                        "digest": wm.digest,
                    },
                    "activated_at": activated_at,
                }
                conn.execute(
                    "UPDATE moves SET state = 'activated', activated_at = ?, "
                    "updated_at = ?, activation_receipt_json = ? WHERE move_id = ?",
                    (
                        activated_at,
                        activated_at,
                        canonical_json(payload),
                        move_id,
                    ),
                )
                conn.execute(
                    "UPDATE consumed_challenges SET state = 'activated' WHERE challenge_digest = ?",
                    (ch_digest,),
                )
                self.registry.set_meta(conn, "fence", str(fence_after))
                self.registry.append_event(
                    conn,
                    "move.activated",
                    now,
                    actor="move_home",
                    payload={
                        "move_id": move_id,
                        "target_machine_id": target_binding.machine_id,
                        "activated_generation": source.generation + 1,
                        "fence_before": fence_before,
                        "fence_after": fence_after,
                    },
                )
                self.registry.refresh_marker(conn, now)
            final_row = conn.execute("SELECT * FROM moves WHERE move_id = ?", (move_id,)).fetchone()
            receipt_row = dict(final_row)
        return self._receipt_from_move_row(
            receipt_row, idempotent_replay=False, resumed=started_existing
        )

    def reissue_retire_credential(
        self,
        source: HomeBinding,
        target_binding: TargetBinding,
    ) -> RetireCredential:
        if not isinstance(source, HomeBinding):
            raise AuthorityDenied(
                "source home binding is required",
                code=Code.INPUT_GAP,
                obj="source",
                rule="reissue requires the source home binding",
                alternative="supply HomeBinding(project, machine, generation)",
                evidence=f"type={type(source).__name__}",
            )
        info = self._validate_target_binding(target_binding, require_observed_watermark=False)
        with self.registry.transaction(immediate=False) as conn:
            self.registry.require_fresh(conn)
            meta = self.registry.meta(conn)
            self._validate_source_binding(source, meta)
            rows = conn.execute(
                "SELECT * FROM moves WHERE target_digest = ? "
                "AND target_machine_id = ? AND source_generation = ? "
                "ORDER BY created_at DESC, move_id DESC",
                (
                    info["target_digest"],
                    target_binding.machine_id,
                    source.generation,
                ),
            ).fetchall()
            if not rows:
                raise AuthorityDenied(
                    "no recorded retirement exists for this target",
                    code=Code.TARGET_MISMATCH,
                    obj=f"target={target_binding.machine_id}",
                    rule=(
                        "a retire credential is re-issued only for the same "
                        "target of a recorded retirement"
                    ),
                    alternative="use the original target binding or start a new handoff",
                    evidence="move_not_found_for_target",
                )
            row = rows[0]
            if row["state"] == "sealed":
                raise AuthorityDenied(
                    "retirement has not happened yet",
                    code=Code.NOT_RETIRED,
                    obj=f"move={row['move_id']}",
                    rule="retire credential exists only after sealed -> retired",
                    alternative="complete MoveHome retirement and retry",
                    evidence="state=sealed",
                )
            raw = row["retire_credential_json"]
            if not raw:
                raise AuthorityDenied(
                    "retire credential was not recorded",
                    code=Code.NOT_RETIRED,
                    obj=f"move={row['move_id']}",
                    rule="retire credential is persisted with the retirement",
                    alternative="inspect the protected registration",
                    evidence="retire_credential_missing",
                )
            credential = RetireCredential.from_dict(json.loads(raw))
            if not self.registry.verify_signature(
                credential.signing_payload(), credential.signature
            ):
                raise AuthorityDenied(
                    "recorded retire credential failed signature verification",
                    code=Code.CREDENTIAL_INVALID,
                    obj=f"move={row['move_id']}",
                    rule="retire credentials are signed by the source registry",
                    alternative="stop writing and investigate registration integrity",
                    evidence="retire_signature_mismatch",
                )
            return credential

    def verify_retire_credential(self, credential: RetireCredential | Mapping[str, Any]) -> bool:
        if isinstance(credential, Mapping):
            try:
                credential = RetireCredential.from_dict(credential)
            except (KeyError, TypeError, ValueError):
                return False
        if not isinstance(credential, RetireCredential):
            return False
        if credential.project_id != self.project_id:
            return False
        return self.registry.verify_signature(credential.signing_payload(), credential.signature)

    def list_moves(self) -> tuple[dict[str, Any], ...]:
        with self.registry.transaction(immediate=False) as conn:
            rows = conn.execute("SELECT * FROM moves ORDER BY created_at, move_id").fetchall()
            return tuple(dict(row) for row in rows)
