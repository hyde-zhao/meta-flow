import itertools

import pytest

from meta_flow import guard
from meta_flow.authorization import agent_allowed

ROLES = ("manager", "maintainer", "designer", "worker", "reviewer")


@pytest.mark.parametrize("action", ["start", "dispatch"])
def test_agent_matrix(action):
    for role, target in itertools.product(ROLES, ROLES + ("custom",)):
        expected = role == "maintainer" or (
            role == "manager" and target in {"worker", "reviewer"}
        )
        assert agent_allowed(role, action, target) == expected
    assert not agent_allowed("maintainer", action, "")
    assert not agent_allowed("maintainer", "grant", "worker")


@pytest.mark.parametrize("tool", ["Agent", "Task"])
def test_agent_event(tool, tmp_path):
    metadata = tmp_path / ".meta-flow"
    metadata.mkdir()
    (metadata / "workspace.yaml").write_text("project_id: demo\n")
    event = dict(tool_name=tool, cwd=str(tmp_path), session_id="sid",
                 tool_input={"subagent_type": "worker"})
    anchor = dict(source="session-start", role="manager", session_id="sid",
                  project_id="demo", root=tmp_path)
    assert guard.pretool_decision(event, anchor=anchor) is None
    assert guard.pretool_decision(event, anchor={**anchor, "session_id": "other"})
    assert guard.pretool_decision(event, anchor={**anchor, "role": "worker"})
    assert guard.pretool_decision(event, anchor={**anchor, "project_id": "other"})
    event["tool_input"] = {"subagent_type": "maintainer", "prompt": "worker"}
    assert guard.pretool_decision(event, anchor=anchor)
    event["tool_input"] = {}
    assert guard.pretool_decision(event, anchor=anchor)


def test_quoted_document_substitutions():
    command = "python3 <<'PY'\ntext = \"\"\"\n示例 `codex exec -C meta-flow`\n\"\"\"\nPY"
    assert guard._external_action_info(command) == (None, False)
    assert guard._external_action_info(command + "\necho $(git push)")[0]
    assert guard._external_action_info("cat <<EOF\n$(git push)\nEOF")[0]
    assert guard._external_action_info("cat <<'EOF'\n$(git push)\nEOF")[0] is None
    assert guard._external_action_info(command.replace("python3", "bash"))[0]


def test_compound_literal_file_keeps_following_operations():
    command = "cd docs; cat > report.md <<'END'\ngit push\nEND\nwhoami"
    cleaned = guard._literal_file_input(command)
    assert "git push" not in cleaned and "report.md" in cleaned and "whoami" in cleaned
    assert guard._external_action_info(cleaned + "\ngit push")[0]
    for raw in (command.replace("'END'", "END"), command.replace("cat", "bash")):
        assert guard._literal_file_input(raw) == raw


def test_filter_value_is_not_a_path(tmp_path):
    expression = " or ".join("filter_" + str(i) for i in range(80))
    for program in ("pytest", "python -m pytest", "uv run pytest"):
        paths, _, unsafe, _ = guard._bash_extract(
            f"{program} -k '{expression}' tests/example.py", tmp_path
        )
        assert paths == [tmp_path / "tests/example.py"]
        assert not unsafe


def test_text_and_explicit_operations_are_separate():
    assert guard._external_action_info("local-tool exec python git") == (None, False)
    command = "python3 <<'PY'\nmessage = '''\ngit push\n'''\nPY"
    assert guard._external_action_info(command) == (None, False)
    assert guard._external_action_info(command + "\nuv publish")[0] == "publish"
