"""Send a synthetic SessionStart event through the same CLI handler as the hosts."""

import io
import json
from pathlib import Path
from unittest.mock import patch

import yaml

from meta_flow import cli, roles


def start_session(cwd, *, session_id, source="startup", agent_type=None):
    payload = dict(
        hook_event_name="SessionStart",
        cwd=str(Path(cwd).resolve()),
        session_id=session_id,
        source=source,
        agent_type=agent_type,
    )
    with patch("sys.stdin", io.StringIO(json.dumps(payload))):
        assert cli._cmd_hook_session_start(None) == 0
    path = roles.anchor_path(Path(cwd), session_id)
    return yaml.safe_load(path.read_text()) if path and path.is_file() else None


def legacy_anchor(role, *, start, source, session_id, cwd=None, root=None):
    """Model an existing placement, including fixtures for older role layouts."""
    assert source == "session-start"
    with patch("meta_flow.workspace.detect_role", return_value=(role, root or start)):
        return start_session(cwd or start, session_id=session_id)
