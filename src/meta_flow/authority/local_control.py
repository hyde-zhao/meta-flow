"""Read-only host administration records, outside all selectable store roots."""

from __future__ import annotations

import json
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from .models import sha256_hex

ROOT = Path("/etc/meta-flow")
ADMIN_UID = 0


def _protected(path: Path) -> bytes:
    for parent in reversed(path.relative_to(ROOT).parents):
        entry = ROOT / parent
        info = entry.lstat()
        if info.st_uid != ADMIN_UID or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise ValueError("unprotected host record")
    info = path.lstat()
    if (
        info.st_uid != ADMIN_UID
        or info.st_mode & 0o022
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 4_194_304
    ):
        raise ValueError("unprotected host file")
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError("empty host exhibit")
    return raw


def exhibit(project: str, filename: str) -> bytes:
    """Only fixed names or hashed session IDs. Never follow a caller-supplied path."""
    return _protected(ROOT / sha256_hex(project) / filename)


def approved(project: str, name: str, purpose: str) -> tuple[dict, str]:
    """Verify exact bytes under the user's pinned principal, separate from the executor."""
    raw = exhibit(project, name + ".json")
    signers = ROOT / "allowed_signers"
    signature = ROOT / sha256_hex(project) / (name + ".json.sig")
    _protected(signers)
    _protected(signature)
    try:
        verification = subprocess.run(
            [
                "/usr/bin/ssh-keygen",
                "-Y",
                "verify",
                "-f",
                signers,
                "-I",
                "mf-user",
                "-n",
                "mf-r5-" + purpose,
                "-s",
                signature,
            ],
            input=raw,
            capture_output=True,
            env={"LC_ALL": "C"},
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("approval verification timeout") from exc
    if verification.returncode:
        raise ValueError("invalid user approval")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid approval")
    return data, sha256_hex(raw)


def record(project: str, name: str) -> tuple[dict, str]:
    raw = exhibit(project, name + ".json")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid host record")
    return data, sha256_hex(raw)


def current(data: dict, now: datetime, minutes: int) -> bool:
    issued = datetime.fromisoformat(data["issued"])
    expires = datetime.fromisoformat(data["expires"])
    return issued <= now < expires <= issued + timedelta(minutes=minutes)


def session_request(anchor: dict, host: str, digest: str) -> dict:
    if not digest or "actor_id" in anchor or "owner" in anchor:
        raise ValueError("expected original unnamed session")
    return {
        "host": host,
        "anchorSha256": digest,
        **{
            key: str(anchor[key])
            for key in (
                "project_id",
                "session_id",
                "root",
                "role",
                "updated_at",
                "workspace_root",
                "contract_dir",
                "project_kind",
                "source",
            )
        },
    }


class MissingAssignment(ValueError):
    """No assignment exists. An invalid or unsigned record is a separate failure."""


def session_actor(anchor: dict, host: str, now: datetime, digest: str) -> str:
    """Old hosts can use an independently provisioned assignment for this session."""
    values = [anchor[k] for k in ("actor_id", "owner") if k in anchor]
    if not values:
        sid = anchor["session_id"]
        request = session_request(anchor, host, digest)
        name = "session-" + sha256_hex(sid)
        try:
            assignment, _ = approved(anchor["project_id"], name, "session")
        except FileNotFoundError as exc:
            missing = Path(exc.filename).name if exc.filename else ""
            if missing in {"allowed_signers", name + ".json.sig"}:
                raise ValueError("missing approval signature or signers") from exc
            if missing not in {ROOT.name, sha256_hex(anchor["project_id"]), name + ".json"}:
                raise
            raise MissingAssignment(name) from exc
        if not current(assignment, now, 480):
            raise ValueError("session assignment expired or outside validity")
        if (
            any(assignment[k] != value for k, value in request.items())
            or set(assignment) != set(request) | {"actor_id", "issued", "expires"}
        ):
            raise ValueError("session assignment mismatch")
        values = [assignment["actor_id"]]
    actor = values[0]
    if (
        not isinstance(actor, str)
        or not actor.strip()
        or actor != actor.strip()
        or any(value != actor for value in values)
    ):
        raise ValueError("missing or inconsistent actor")
    return actor
