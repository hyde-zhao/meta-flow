"""TaskFlow delivery checks in an isolated workspace."""

import hashlib

import pytest
import yaml
from test_cli_r5_rework import _anchor_file, _args, _fail, _run, _stage_evidence, _write_yaml
from test_task_file_access import INPUT
from test_task_file_access import layout as layout

from meta_flow import guard

LEFT = "R5-P4-T041"
RIGHT = "R5-P4-T042"
FILE = "project/tests/helper.py"
OTHER = "project/src/other.py"


def create(call, task, name, *options, review=True):
    return call(
        "manager",
        "create",
        "--task-id",
        task,
        "--title",
        "delivery",
        "--path-base",
        "workspace",
        "--target-version",
        "1.5.2",
        "--allowed-path",
        name,
        *(["--review-stage", "S2"] if review else []),
        *options,
    )


def submit(layout, capsys, task, name, content):
    ws, call, _ = layout
    call("worker", "start", task)
    path = ws.root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    evidence = _stage_evidence(
        capsys, ws, ws.store_root, request_id="e-" + task, data=content.encode()
    )
    return call(
        "worker",
        "submit",
        task,
        "--file",
        name + ":added",
        "--round-registration",
        name,
        "--evidence",
        evidence,
    )


def test_remove_overlapping_directory(layout, capsys):
    ws, call, _ = layout
    create(
        call,
        LEFT,
        FILE,
        "--read-path",
        "project/tests",
        "--read-path",
        INPUT,
        "--review-read-path",
        "project/tests",
    )
    args = ("configure", LEFT, "--expected-rev", "0", "--drop-read-dir")
    _fail(capsys, _args(ws, ws.store_root, "manager", "r5", "task", *args, INPUT))
    updated = call("manager", *args, "project/tests")["task"]
    assert updated["rev"] == 1
    assert updated["stages"][0]["read_paths"] == [INPUT]
    assert updated["stages"][1]["read_paths"] == ["project/tests"]
    assert submit(layout, capsys, LEFT, FILE, "test")["task"]["stage"] == "S2"


@pytest.mark.parametrize("conflicting_target", [True, False])
def test_explicit_single_file_handoff(layout, capsys, conflicting_target):
    ws, call, _ = layout
    create(call, LEFT, FILE, review=False)
    submit(layout, capsys, LEFT, FILE, "original")
    create(call, RIGHT, FILE, "--allowed-path", OTHER)
    digest = "sha256:" + hashlib.sha256(b"original").hexdigest()
    config = ("configure", RIGHT, "--expected-rev", "0", "--handoff-untracked", FILE, LEFT)
    _fail(capsys, _args(ws, ws.store_root, "manager", "r5", "task", *config, digest))
    call("manager", "resolve", LEFT, "--result", "accept", "--basis", "accepted")
    _fail(capsys, _args(ws, ws.store_root, "manager", "r5", "task", *config, digest + "1"))
    result = call("manager", *config, digest)
    assert result["receipt"]["detail"]["handoff"]["source"] == LEFT
    if conflicting_target:
        third = "R5-P4-T043"
        create(call, third, FILE)
        _fail(
            capsys,
            _args(
                ws, ws.store_root, "manager", "r5", "task", "configure", third, *config[2:], digest
            ),
            rule="maintenance_state",
        )
        return
    call("worker", "start", RIGHT)
    ev = _stage_evidence(capsys, ws, ws.store_root, request_id="next", data=b"result")
    args = ("submit", RIGHT, "--evidence", ev, "--file")

    def refused(*options):
        _fail(capsys, _args(ws, ws.store_root, "worker", "r5", "task", *args, *options))

    register = ("--round-registration", FILE)
    refused(FILE, *register)
    (ws.root / FILE).write_text("changed")
    refused(FILE)
    refused(FILE + ":added", *register)
    refused(FILE, *register, "--previous-digest", "bad")
    (ws.root / OTHER).write_text("report")
    refused(OTHER, "--round-registration", OTHER)
    task = call(
        "worker",
        *args,
        FILE + ":modified",
        *register,
        "--file",
        OTHER + ":added",
        "--round-registration",
        OTHER,
    )["task"]
    change, report = task["submissions"][-1]["files"]
    assert change["change"] == "modified" and not change["tracked"]
    assert change["previous_digest"] == digest and change["first_created_scope"] == [FILE]
    assert report["change"] == "added" and report["previous_digest"] is None
    assert task["next_action"] == "independent-review"
    assert call("manager", "show", LEFT)["task"]["result"] == "accepted"


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_overlapping_reviews(layout, monkeypatch, capsys, host):
    ws, call, _ = layout
    for task, name, other in [(LEFT, FILE, OTHER), (RIGHT, OTHER, FILE)]:
        create(call, task, name, "--review-read-path", INPUT, "--review-read-path", other)
        submit(layout, capsys, task, name, task)

    def expand(name, task=None):
        path = name.removeprefix("contract/").removeprefix("project/")
        return _run(
            capsys,
            [
                "context",
                "expand",
                path,
                "--reason",
                "packet_missing",
                *(["--review-task", task] if task else []),
            ],
        )

    assert expand(FILE, LEFT)[0] != 0
    ws.worker_anchor("review")
    anchor = _anchor_file(ws.root, "review")
    _write_yaml(
        anchor,
        {
            **yaml.safe_load(anchor.read_text()),
            "agent_type": "reviewer",
            "host": host,
            "actor_id": "independent",
        },
    )
    ws.use(monkeypatch, "review")
    if host == "codex":
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        monkeypatch.setenv("CODEX_THREAD_ID", "review")
    for task, name in [(LEFT, FILE), (RIGHT, OTHER)]:
        assert expand(name)[0] != 0
        assert expand(INPUT)[0] != 0
        assert expand(name, task)[1].endswith(task + "\n")
        assert expand(INPUT, task)[1].endswith("input\n")
        command = f".venv/bin/mf context expand {name.removeprefix('project/')} --review-task {task} --reason packet_missing"
        assert not guard.pretool_decision(
            dict(
                tool_name="Bash",
                session_id="review",
                cwd=str(ws.project),
                tool_input={"command": command},
            )
        )
    assert expand(FILE, "missing")[0] != 0
    assert expand("project/delivery.yaml", LEFT)[0] != 0
    (ws.root / FILE).write_text("drift")
    assert expand(FILE, LEFT)[0] != 0
    assert expand(FILE, RIGHT)[0] != 0
    (ws.root / FILE).write_text(LEFT)
    _write_yaml(
        ws.root / ".meta-flow/policy.yaml",
        {
            "deny": [
                dict(id="blocked", subject="reviewer", operation="file.read", object=INPUT),
            ]
        },
    )
    assert expand(INPUT, LEFT)[0] != 0
    review = _args(
        ws,
        ws.store_root,
        "worker",
        "r5",
        "task",
        "resolve",
        LEFT,
        "--result",
        "PASS",
        "--verdict",
        "PASS",
        "--basis",
        "checked",
    )
    code, out, err = _run(capsys, review)
    assert code == 0 and "manager-accept" in out, err
    assert expand(FILE, LEFT)[0] != 0
    assert expand(OTHER, RIGHT)[1].endswith(RIGHT + "\n")
