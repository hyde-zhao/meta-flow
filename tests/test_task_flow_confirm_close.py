"""ConfirmClose tests: abnormal close, per-item user confirmation, retries,
concurrency, timeout, wrong user, active lease, unknown effects and in-flight
disconnect before/after commit."""

from __future__ import annotations

import json

from test_task_flow_support import (
    acquire,
    at,
    make_flow,
    make_task,
    manager,
    worker,
)

from meta_flow.task_flow import (
    CloseCategory,
    ConfirmationProof,
    ExceptionItemSpec,
    ExceptionSpec,
    ExternalEffect,
    ItemDecision,
    TaskFlowError,
)


def _expect_error(fn, code: str, rule: str | None = None):
    try:
        fn()
    except TaskFlowError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc}"
        if rule is not None:
            assert exc.rule == rule, f"expected rule {rule}, got {exc.rule}"
        return exc
    raise AssertionError(f"expected TaskFlowError {code}")


def two_item_spec(
    request_id: str = "exc-1",
    *,
    authorized_user: str | None = "alice",
    expires_at=None,
    has_responsibility_destination: bool = True,
    prompt_text: str | None = None,
) -> ExceptionSpec:
    return ExceptionSpec(
        reason="终止试点",
        loss="终止将失去换机验证",
        disposition_plan="由 Manager 留存风险与缺口",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=expires_at or at(hours=2),
        request_id=request_id,
        items=(
            ExceptionItemSpec(
                item_id="i1",
                description="还有 1 项未验证",
                impact="终止将失去换机验证",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
            ExceptionItemSpec(
                item_id="i2",
                description="试点环境未回收",
                impact="可能保留外部副作用",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
        ),
        authorized_user=authorized_user,
        has_responsibility_destination=has_responsibility_destination,
        prompt_text=prompt_text,
    )


def make_request(
    flow,
    *,
    task_id: str = "t1",
    request_id: str = "exc-1",
    spec: ExceptionSpec | None = None,
    now=None,
):
    now = now or at(minutes=1)
    task = flow.task("A", task_id)
    return flow.Resolve(
        task.rev,
        "cancel",
        "terminate pilot",
        exception=spec or two_item_spec(request_id),
        task_key=("A", task_id),
        actor=manager("A"),
        request_id=f"resolve-{request_id}",
        now=now,
    )


def item_proof(
    decisions: dict[str, str],
    *,
    user: str = "alice",
    at_time=None,
    basis: str = "用户逐项原话",
    credential_valid: bool = True,
    quote_prefix: str = "选择",
) -> ConfirmationProof:
    when = at_time or at(minutes=5)
    items = tuple(
        ItemDecision(
            item_id=item_id,
            decision=decision,
            user_identity=user,
            quote_or_selection=f"{quote_prefix}:{decision}",
            at=when,
            basis=basis,
            credential_valid=credential_valid,
        )
        for item_id, decision in decisions.items()
    )
    return ConfirmationProof(
        user_identity=user,
        decision="confirm",
        quote_or_selection=quote_prefix,
        at=when,
        basis=basis,
        credential_valid=credential_valid,
        items=items,
    )


def test_abnormal_request_freezes_execution_revokes_lease_and_prompts_per_item():
    flow = make_flow([make_task("t1", with_review=False, title="试点")])
    acquire(flow, "A", "t1", now=at())
    receipt = make_request(flow, now=at(minutes=1))
    assert receipt.open is True
    assert receipt.closed is False
    assert receipt.status == "awaiting_user"
    assert receipt.result == "awaiting_user"
    assert receipt.next_owner == "user"
    assert receipt.next_action == "await-user-confirmation"
    assert receipt.request is not None
    req = receipt.request
    assert req.request_id == "exc-1"
    assert req.project == "A"
    assert req.task_id == "t1"
    assert req.original_result == "in_progress"
    assert req.reason == "终止试点"
    assert req.loss == "终止将失去换机验证"
    assert req.disposition_plan == "由 Manager 留存风险与缺口"
    assert req.responsible_person == "manager1"
    assert req.evidence_version == "v1"
    assert req.revision == receipt.new_rev
    assert len(req.items) == 2
    assert "还有 1 项未验证" in req.prompt_text
    assert "确认放弃本项" in req.prompt_text
    assert "保留返工" in req.prompt_text
    assert "manager1" in req.prompt_text
    assert any("lease:" in r for r in req.rights)
    assert "abandon_unfinished" in req.abnormal_factors
    assert "valid_execution_right" in req.abnormal_factors
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.frozen is True
    assert stored.result == "awaiting_user"
    assert stored.close is None
    assert stored.current_lease is None
    assert stored.pending_exception is not None
    assert stored.pending_exception.request_id == "exc-1"
    assert flow.authority.current_lease(("A", "t1"), now=at(minutes=1)) is None
    # frozen: new execution blocked
    pre = flow.Preflight(("A", "t1"), "S1", [], [], now=at(minutes=2))
    assert pre.actionable is False
    assert any(r.rule == "exception_confirmation_freeze" for r in pre.blocking_reasons)
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds[-2:] == ["exception_requested", "execution_frozen"]


def test_per_item_user_confirmation_closes_once_and_records_each_item():
    flow = make_flow([make_task("t1", with_review=False, title="试点")])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    # missing one item -> pending, not closed
    partial = flow.ConfirmClose(
        req_id,
        "confirm",
        item_proof({"i1": "confirm_abandon"}, at_time=at(minutes=2)),
        now=at(minutes=2),
    )
    assert partial.open is True
    assert partial.closed is False
    assert partial.status == "pending"
    assert partial.details["reason"] == "items_not_individually_confirmed"
    assert flow.task("A", "t1").open is True
    assert flow.task("A", "t1").close is None
    # complete all items -> closes in same transaction
    closed = flow.ConfirmClose(
        req_id,
        "confirm",
        item_proof(
            {"i1": "confirm_abandon", "i2": "confirm_abandon"},
            at_time=at(minutes=3),
            basis="用户逐项确认原话",
        ),
        now=at(minutes=3),
    )
    assert closed.closed is True
    assert closed.open is False
    assert closed.status == "closed"
    assert closed.result == "abnormal_terminated"
    assert closed.close_category == CloseCategory.ABNORMAL_USER_CONFIRMED.value
    assert closed.close is not None
    close = closed.close
    assert close.category == "abnormal_user_confirmed"
    assert close.original_result == "in_progress"
    assert close.last_responsible == "manager1"
    assert close.confirmed_by == "alice"
    assert close.confirmation_basis == "用户逐项确认原话"
    assert close.confirmation_time == at(minutes=3)
    assert len(close.confirmation_records) == 2
    assert {r.item_id for r in close.confirmation_records} == {"i1", "i2"}
    for rec in close.confirmation_records:
        assert rec.user_identity == "alice"
        assert rec.quote_or_selection.startswith("选择:")
        assert rec.at == at(minutes=3)
        assert rec.basis == "用户逐项确认原话"
        assert rec.request_id == req_id
    assert "缺口: 终止将失去换机验证" in close.close_reason
    assert close.close_reason.startswith("终止试点")
    stored = flow.task("A", "t1")
    assert stored.open is False
    assert stored.frozen is False
    assert stored.result == "abnormal_terminated"
    assert stored.close is not None
    assert stored.pending_exception is None
    assert stored.exception_requests[0].status == "consumed"
    assert stored.exception_requests[0].consumed is True
    assert stored.exception_requests[0].decision == "confirm"
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds[-3:] == ["confirmation_recorded", "result_recorded", "task_closed"]
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=4))
    assert validation.ok is True


def test_duplicate_confirmation_returns_original_result_and_consumes_once():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    proof = item_proof(
        {"i1": "confirm_abandon", "i2": "confirm_abandon"}, at_time=at(minutes=2)
    )
    first = flow.ConfirmClose(req_id, "confirm", proof, now=at(minutes=2))
    assert first.closed is True
    events_before = len(flow.events("A", "t1"))
    rev_before = flow.task("A", "t1").rev
    replay = flow.ConfirmClose(req_id, "confirm", proof, now=at(minutes=3))
    assert replay.replayed is True
    assert replay.closed is True
    assert replay.seq == first.seq
    assert replay.request is not None and replay.request.consumed is True
    assert len(flow.events("A", "t1")) == events_before
    assert flow.task("A", "t1").rev == rev_before
    assert [e["kind"] for e in flow.events("A", "t1")].count("task_closed") == 1
    # different decision on consumed request is refused
    _expect_error(
        lambda: flow.ConfirmClose(
            req_id,
            "reject",
            ConfirmationProof(
                user_identity="alice",
                decision="reject",
                quote_or_selection="拒绝",
                at=at(minutes=4),
                basis="user changed mind",
            ),
            now=at(minutes=4),
        ),
        "CONFLICT",
        "confirmation_single_consumption",
    )


def test_reject_keeps_open_restores_responsibility_and_old_request_cannot_flip():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    reject_proof = ConfirmationProof(
        user_identity="alice",
        decision="reject",
        quote_or_selection="不同意放弃，保留返工",
        at=at(minutes=2),
        basis="用户明确拒绝",
    )
    rejected = flow.ConfirmClose(req_id, "reject", reject_proof, now=at(minutes=2))
    assert rejected.open is True
    assert rejected.closed is False
    assert rejected.status == "retained"
    assert rejected.next_owner == "manager1"
    assert rejected.next_action == "retained-after-user-decision"
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.frozen is False
    assert stored.result == "in_progress"
    assert stored.close is None
    req = stored.exception_requests[0]
    assert req.status == "rejected"
    assert req.decision == "reject"
    assert len(req.confirmation_records) == 2
    assert all(r.decision == "reject" and r.user_identity == "alice" for r in req.confirmation_records)
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds[-2:] == ["confirmation_recorded", "exception_retained"]
    # old request cannot later close the task (same request id, different params)
    _expect_error(
        lambda: flow.ConfirmClose(
            req_id,
            "confirm",
            item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "idempotency_key_params",
    )
    assert flow.task("A", "t1").open is True
    # replaying the same rejection returns original receipt
    replay = flow.ConfirmClose(req_id, "reject", reject_proof, now=at(minutes=4))
    assert replay.replayed is True
    assert replay.status == "retained"


def test_no_reply_timeout_invalid_credential_and_missing_proof_do_not_close():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(
        flow,
        request_id="exc-exp",
        spec=two_item_spec("exc-exp", expires_at=at(minutes=5)),
        now=at(minutes=1),
    )
    req_id = created.request.request_id
    pending = flow.ConfirmClose(req_id, "pending", None, now=at(minutes=2))
    assert pending.status == "pending"
    assert pending.open is True
    assert pending.closed is False
    assert flow.task("A", "t1").rev == created.new_rev
    bad_cred = item_proof(
        {"i1": "confirm_abandon", "i2": "confirm_abandon"},
        at_time=at(minutes=2),
        credential_valid=False,
    )
    resubmit = flow.ConfirmClose(req_id, "confirm", bad_cred, now=at(minutes=2))
    assert resubmit.status == "resubmit_required"
    assert resubmit.details["reason"] == "credential_invalid"
    assert resubmit.closed is False
    assert flow.task("A", "t1").rev == created.new_rev
    # timeout at/after expiry -> resubmit required, request expired, still open
    late = flow.ConfirmClose(
        req_id,
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}, at_time=at(minutes=6)),
        now=at(minutes=6),
    )
    assert late.status == "resubmit_required"
    assert late.details["reason"] == "expired"
    assert late.closed is False
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.close is None
    assert stored.exception_requests[0].status == "expired"
    assert stored.frozen is True
    assert [e["kind"] for e in flow.events("A", "t1")][-1] == "exception_expired"


def test_wrong_user_is_denied_and_task_stays_open():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    wrong = item_proof(
        {"i1": "confirm_abandon", "i2": "confirm_abandon"},
        user="mallory",
        at_time=at(minutes=2),
    )
    exc = _expect_error(
        lambda: flow.ConfirmClose(req_id, "confirm", wrong, now=at(minutes=2)),
        "DENIED",
        "confirmation_user_authorized",
    )
    assert exc.details["actual"] == "mallory"
    assert exc.details["authorized"] == "alice"
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.close is None
    assert stored.exception_requests[0].status == "pending"


def test_user_can_choose_retain_or_transfer_per_item_keeps_open():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    proof = item_proof(
        {"i1": "confirm_abandon", "i2": "retain_rework"}, at_time=at(minutes=2)
    )
    retained = flow.ConfirmClose(req_id, "confirm", proof, now=at(minutes=2))
    assert retained.open is True
    assert retained.closed is False
    assert retained.status == "retained"
    assert retained.details["item_choices"] == {
        "i1": "confirm_abandon",
        "i2": "retain_rework",
    }
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.close is None
    assert stored.frozen is False
    req = stored.exception_requests[0]
    assert req.status == "retained"
    assert req.item("i1").confirmed_choice == "confirm_abandon"
    assert req.item("i2").confirmed_choice == "retain_rework"
    assert req.item("i2").confirmation is not None
    assert req.item("i2").confirmation.decision == "retain_rework"
    # old mixed retention cannot later close with different params
    _expect_error(
        lambda: flow.ConfirmClose(
            req_id,
            "confirm",
            item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "idempotency_key_params",
    )
    assert flow.task("A", "t1").open is True


def test_single_item_top_level_proof_fallback():
    flow = make_flow([make_task("t1", with_review=False)])
    spec = ExceptionSpec(
        reason="还有 1 项未验证，终止将失去换机验证。",
        loss="终止将失去换机验证",
        disposition_plan="由 Manager 留存风险",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=at(hours=2),
        request_id="exc-single",
        items=(
            ExceptionItemSpec(
                item_id="item-1",
                description="还有 1 项未验证",
                impact="终止将失去换机验证",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
        ),
        authorized_user="alice",
    )
    make_request(flow, request_id="exc-single", spec=spec, now=at(minutes=1))
    proof = ConfirmationProof(
        user_identity="alice",
        decision="confirm",
        quote_or_selection="确认放弃本项",
        at=at(minutes=2),
        basis="用户原话",
        credential_valid=True,
    )
    closed = flow.ConfirmClose("exc-single", "confirm", proof, now=at(minutes=2))
    assert closed.closed is True
    assert closed.close.confirmed_by == "alice"
    assert closed.close.confirmation_records[0].quote_or_selection == "确认放弃本项"


def test_business_input_change_invalidates_old_confirmation_requiring_resubmit():
    flow = make_flow([make_task("t1", with_review=False)])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    # simulate a business change after the request was issued (revision bump)
    stored = flow.task("A", "t1")
    stored.rev += 1
    stored.evidence_version = "v2"
    flow.register(stored, overwrite=True)
    result = flow.ConfirmClose(
        req_id,
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}, at_time=at(minutes=3)),
        now=at(minutes=3),
    )
    assert result.open is True
    assert result.closed is False
    assert result.status == "resubmit_required"
    assert result.details["reason"] == "business_inputs_changed"
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.close is None
    assert stored.frozen is True
    assert stored.next_action == "reapply-exception-request"
    assert stored.exception_requests[0].status == "invalidated"
    assert [e["kind"] for e in flow.events("A", "t1")][-1] == "exception_invalidated"
    # confirming with the invalidated request again still needs a new request
    again = flow.ConfirmClose(
        req_id,
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
        now=at(minutes=4),
    )
    assert again.closed is False
    assert again.status == "resubmit_required"


def test_concurrent_different_requests_only_current_revision_succeeds():
    flow = make_flow([make_task("t1", with_review=False)])
    make_request(flow, request_id="exc-1", now=at(minutes=1))
    make_request(flow, request_id="exc-2", now=at(minutes=2))
    stored = flow.task("A", "t1")
    assert stored.exception_requests[0].request_id == "exc-1"
    assert stored.exception_requests[0].status == "superseded"
    assert stored.exception_requests[0].invalidated_reason == "new_exception_request"
    assert stored.exception_requests[0].superseded_by == "exc-2"
    assert stored.pending_exception.request_id == "exc-2"
    old = flow.ConfirmClose(
        "exc-1",
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
        now=at(minutes=3),
    )
    assert old.closed is False
    assert old.status == "resubmit_required"
    assert flow.task("A", "t1").open is True
    new = flow.ConfirmClose(
        "exc-2",
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}, at_time=at(minutes=4)),
        now=at(minutes=4),
    )
    assert new.closed is True
    assert new.request.request_id == "exc-2"
    assert [e["kind"] for e in flow.events("A", "t1")].count("task_closed") == 1


def test_active_lease_unknown_effects_and_no_destination_refuse_even_with_consent():
    # active lease at confirmation time
    flow = make_flow([make_task("t1", with_review=False)])
    make_request(flow, now=at(minutes=1))
    acquire(flow, "A", "t1", now=at(minutes=2))
    _expect_error(
        lambda: flow.ConfirmClose(
            "exc-1",
            "confirm",
            item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "close_with_active_lease",
    )
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.exception_requests[0].status == "pending"
    assert stored.exception_requests[0].consumed is False
    # revoke lease and confirm succeeds
    lease = flow.authority.current_lease(("A", "t1"), now=at(minutes=3))
    assert lease is not None
    flow.authority.revoke(lease, reason="yield", now=at(minutes=3))
    ok = flow.ConfirmClose(
        "exc-1",
        "confirm",
        item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}, at_time=at(minutes=4)),
        now=at(minutes=4),
    )
    assert ok.closed is True

    # unknown external effects
    flow2 = make_flow(
        [
            make_task(
                "t1",
                with_review=False,
                in_flight=(
                    ExternalEffect("fx1", "external deployment", status="unknown", verified=False),
                ),
            )
        ]
    )
    make_request(flow2, now=at(minutes=1))
    _expect_error(
        lambda: flow2.ConfirmClose(
            "exc-1",
            "confirm",
            item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
            now=at(minutes=2),
        ),
        "CONFLICT",
        "unknown_external_effect",
    )
    assert flow2.task("A", "t1").open is True
    assert flow2.task("A", "t1").exception_requests[0].status == "pending"

    # no responsibility destination
    flow3 = make_flow([make_task("t1", with_review=False)])
    make_request(
        flow3,
        spec=two_item_spec(has_responsibility_destination=False),
        now=at(minutes=1),
    )
    _expect_error(
        lambda: flow3.ConfirmClose(
            "exc-1",
            "confirm",
            item_proof({"i1": "confirm_abandon", "i2": "confirm_abandon"}),
            now=at(minutes=2),
        ),
        "CONFLICT",
        "no_responsibility_destination",
    )
    assert flow3.task("A", "t1").open is True


def test_disconnect_before_after_confirmation_and_deidentified_result_queries():
    flow = make_flow([make_task("t1", with_review=False, title="试点")])
    created = make_request(flow, now=at(minutes=1))
    req_id = created.request.request_id
    proof = item_proof(
        {"i1": "confirm_abandon", "i2": "confirm_abandon"},
        at_time=at(minutes=2),
        basis="用户确认原话",
    )
    # disconnect before commit: no record -> cannot assume consent
    assert flow.task("A", "t1").open is True
    assert flow.task("A", "t1").close is None
    assert flow.task("A", "t1").exception_requests[0].consumed is False
    internal = manager("A", "auditor", "sess-audit", internal_audit=True)
    user_actor = worker("A", "viewer", "sess-view")
    # after commit response lost -> reconnect with same request id returns original, consumes once
    first = flow.ConfirmClose(req_id, "confirm", proof, now=at(minutes=2))
    assert first.closed is True
    reconnect = flow.ConfirmClose(req_id, "confirm", proof, now=at(minutes=3))
    assert reconnect.replayed is True
    assert reconnect.closed is True
    assert [e["kind"] for e in flow.events("A", "t1")].count("task_closed") == 1
    assert [e["kind"] for e in flow.events("A", "t1")].count("confirmation_recorded") == 1

    internal_view = flow.QueryResult(
        "A", "ConfirmClose", req_id, actor=internal, audience="internal"
    )
    assert internal_view["task_id"] == "t1"
    assert internal_view["close"]["category"] == "abnormal_user_confirmed"
    assert internal_view["close"]["close_reason"].startswith("终止试点")
    assert "manager1" in internal_view["close"]["last_responsible"]
    assert internal_view["request"]["request_id"] == req_id
    assert len(internal_view["request"]["confirmation_records"]) == 2

    user_view = flow.QueryResult(
        "A", "ConfirmClose", req_id, actor=user_actor, audience="user"
    )
    blob = json.dumps(user_view, ensure_ascii=False)
    assert user_view["status"] == "closed"
    assert user_view["open"] is False
    assert user_view["outcome_alias"].startswith("outcome-")
    assert "task_id" not in user_view
    assert "close" not in user_view
    assert "request" not in user_view
    assert "successor" not in user_view
    assert "t1" not in blob
    assert "终止试点" not in blob
    assert "用户确认原话" not in blob
    assert "manager1" not in blob
    # audience=internal without internal_audit does not leak internals
    not_allowed = flow.QueryResult(
        "A", "ConfirmClose", req_id, actor=user_actor, audience="internal"
    )
    assert "close" not in not_allowed
    assert "task_id" not in not_allowed


def test_cancel_without_exception_spec_builds_default_request_and_closed_rejects_commands():
    flow = make_flow([make_task("t1", with_review=False)])
    receipt = flow.Resolve(
        0,
        "cancel",
        "terminate unfinished work",
        remaining=["one open item"],
        task_key=("A", "t1"),
        actor=manager("A"),
        request_id="resolve-cancel-default",
        now=at(minutes=1),
    )
    assert receipt.open is True
    assert receipt.request is not None
    assert receipt.request.request_id.startswith("req:A:t1:")
    assert receipt.request.loss == "one open item"
    assert receipt.request.prompt_text
    req_id = receipt.request.request_id
    closed = flow.ConfirmClose(
        req_id,
        "confirm",
        ConfirmationProof(
            user_identity="manager1",
            decision="confirm",
            quote_or_selection="确认终止",
            at=at(minutes=2),
            basis="Manager 确认终止",
            credential_valid=True,
        ),
        now=at(minutes=2),
    )
    assert closed.closed is True
    # closed task rejects new business commands
    _expect_error(
        lambda: flow.Resolve(
            flow.task("A", "t1").rev,
            "accept",
            "new command after close",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=3),
        ),
        "TASK_CLOSED",
        "closed_rejects_commands",
    )
    pre = flow.Preflight(("A", "t1"), "S1", [], [], now=at(minutes=3))
    assert any(r.code == "TASK_CLOSED" for r in pre.blocking_reasons)
    _expect_error(
        lambda: flow.ConfirmClose(
            "unknown-request",
            "confirm",
            ConfirmationProof(user_identity="manager1", basis="x", quote_or_selection="y", at=at(minutes=4)),
            now=at(minutes=4),
        ),
        "NOT_FOUND",
        "exception_request_exists",
    )
