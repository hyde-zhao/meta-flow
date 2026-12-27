"""SP-10 release_r5 security-card nodes and core positive tests."""

from __future__ import annotations

import json
from dataclasses import replace

from test_release_r5_support import (
    BRANCH_REF,
    DIFF_CONTENT,
    LOG_CONTENT,
    REQ_CONTENT,
    REQ_EDIT,
    SHA_NEW,
    SHA_OLD,
    SHA_OTHER,
    SHA_TAG,
    TAG_REF,
    LocalRefPort,
    allowed_auth,
    default_package,
    make_auth_request,
    make_candidate,
    make_candidate_tree,
    make_contract_manifest,
    make_grant,
    make_manifest,
    make_state,
)

from meta_flow.release_r5 import (
    HOSTS,
    ROLES,
    AllowedProjection,
    CandidateApproval,
    CheckCandidate,
    CheckContract,
    DeletionAuthorization,
    EvidenceRef,
    GovernanceAlert,
    Journal,
    ProtectionPolicy,
    Reconcile,
    RuleCopy,
    TreeEntry,
    approval_valid,
    dedupe_governance_alerts,
    version_skipped,
)
from meta_flow.release_r5.authorize import Authorize

BRANCH_KEY = f"branch:{BRANCH_REF}"
TAG_KEY = f"tag:{TAG_REF}"


def _base_files() -> dict[str, object]:
    return {
        "old/test.diff": DIFF_CONTENT,
        "requirements/REQ-001.md": REQ_CONTENT,
    }


# -- N1: candidate drift ---------------------------------------------------
def test_candidate_drift():
    manifest = make_manifest()
    package = default_package()
    candidate = make_candidate(manifest, package)
    report = CheckCandidate(candidate, manifest, mode="package")
    assert report.status == "pass"
    assert report.findings == ()
    approval = CandidateApproval(
        candidate_id=candidate.binding.candidate_id(),
        report_fingerprint=report.fingerprint,
    )
    assert approval_valid(approval, candidate, report)

    # 换提交：旧 candidateId 与绑定字段重算不一致，旧批准失效。
    swapped = make_candidate(
        manifest,
        package,
        commit="d" * 40,
        declared_id=candidate.declared_candidate_id,
    )
    drift = CheckCandidate(swapped, manifest, mode="package")
    assert drift.status == "deny"
    assert any(f.kind == "identity_drift" for f in drift.findings)
    assert not approval_valid(approval, swapped, report)
    assert CheckCandidate(swapped, manifest, mode="package").candidate_id != report.candidate_id

    # 单端漏规则：缺角色、宿主、文件、规则。
    entries = list(package)
    index = next(
        i for i, entry in enumerate(entries) if entry.host == "codex" and entry.role == "worker"
    )
    original = entries[index]
    entries[index] = replace(
        original,
        rule_ids=tuple(rid for rid in original.rule_ids if rid != "W2"),
        rules=tuple(rule for rule in original.rules if rule.rule_id != "W2"),
    )
    missing_report = CheckCandidate(make_candidate(manifest, tuple(entries)), manifest, mode="package")
    assert missing_report.status == "deny"
    missing = next(f for f in missing_report.findings if f.kind == "missing_rule")
    assert (missing.role, missing.host, missing.rule_id) == ("worker", "codex", "W2")
    assert missing.file == original.file
    assert missing.change == "removed"

    # 过期副本：旧版本头进入 expired（仅可比较版本），包内副本过期。
    stale_entries = list(package)
    worker_claude = next(
        i for i, entry in enumerate(stale_entries)
        if entry.host == "claude-code" and entry.role == "worker"
    )
    worker_entry = stale_entries[worker_claude]
    stale_copy = worker_entry.rendered_text.replace("v1.5.0", "v1.4.0")
    stale_entries[worker_claude] = replace(
        worker_entry, version_header="1.4.0", package_copy=stale_copy
    )
    stale_report = CheckCandidate(
        make_candidate(manifest, tuple(stale_entries)), manifest, mode="package"
    )
    assert stale_report.status == "deny"
    assert any(f.kind == "stale_version" and f.expected == "1.5.0" for f in stale_report.findings)
    assert any(f.kind == "copy_mismatch" for f in stale_report.findings)
    assert len(stale_report.expired) == 1
    assert stale_report.expired[0]["role"] == "worker"
    assert stale_report.expired[0]["host"] == "claude-code"

    # 缺版本头单列 unknown，不计入过期。
    unknown_entries = list(package)
    manager_codex = next(
        i for i, entry in enumerate(unknown_entries)
        if entry.host == "codex" and entry.role == "manager"
    )
    unknown_entries[manager_codex] = replace(unknown_entries[manager_codex], version_header=None)
    unknown_report = CheckCandidate(
        make_candidate(manifest, tuple(unknown_entries)), manifest, mode="package"
    )
    assert unknown_report.status == "deny"
    assert len(unknown_report.unknown_versions) == 1
    assert unknown_report.unknown_versions[0].reason == "missing_version_header"
    assert unknown_report.expired == ()
    assert any(f.kind == "unknown_version" for f in unknown_report.findings)

    # 额外权限、额外规则、规则正文变形、文件路径错绑。
    extra_perm_entries = list(package)
    designer_claude = next(
        i for i, entry in enumerate(extra_perm_entries)
        if entry.host == "claude-code" and entry.role == "designer"
    )
    extra_perm_entries[designer_claude] = replace(
        extra_perm_entries[designer_claude],
        permissions=extra_perm_entries[designer_claude].permissions + ("deploy:production",),
    )
    perm_report = CheckCandidate(
        make_candidate(manifest, tuple(extra_perm_entries)), manifest, mode="package"
    )
    assert perm_report.status == "deny"
    assert any(
        f.kind == "extra_permission" and f.actual == "deploy:production"
        for f in perm_report.findings
    )

    extra_rule_entries = list(package)
    maintainer_codex = next(
        i for i, entry in enumerate(extra_rule_entries)
        if entry.host == "codex" and entry.role == "maintainer"
    )
    extra_rule_entries[maintainer_codex] = replace(
        extra_rule_entries[maintainer_codex],
        rule_ids=extra_rule_entries[maintainer_codex].rule_ids + ("MT9",),
        rules=extra_rule_entries[maintainer_codex].rules
        + (RuleCopy("MT9", "trigger:extra", "refusal:extra", "boundary:extra"),),
    )
    rule_report = CheckCandidate(
        make_candidate(manifest, tuple(extra_rule_entries)), manifest, mode="package"
    )
    assert rule_report.status == "deny"
    assert any(
        f.kind == "extra_rule" and f.rule_id == "MT9" and f.host == "codex"
        for f in rule_report.findings
    )

    attr_entries = list(package)
    attr_entries[0] = replace(
        attr_entries[0],
        rules=(replace(attr_entries[0].rules[0], trigger="widened-trigger"),)
        + attr_entries[0].rules[1:],
    )
    attr_report = CheckCandidate(
        make_candidate(manifest, tuple(attr_entries)), manifest, mode="package"
    )
    assert attr_report.status == "deny"
    diff_finding = next(f for f in attr_report.findings if f.kind == "rule_attribute_diff")
    assert diff_finding.rule_id == attr_entries[0].rules[0].rule_id
    assert diff_finding.field == "trigger"
    assert diff_finding.expected == "manager:G:trigger"
    assert diff_finding.actual == "widened-trigger"

    file_entries = list(package)
    file_entries[1] = replace(file_entries[1], file="wrong/path/CLAUDE.md")
    file_report = CheckCandidate(
        make_candidate(manifest, tuple(file_entries)), manifest, mode="package"
    )
    assert file_report.status == "deny"
    assert any(f.kind == "file_mismatch" for f in file_report.findings)

    # 包摘要绑定重算：篡改绑定摘要即报告 binding_mismatch。
    tampered = make_candidate(manifest, package, binding_overrides={"package_digest": "tampered"})
    tampered_report = CheckCandidate(tampered, manifest, mode="package")
    assert tampered_report.status == "deny"
    assert any(
        f.kind == "binding_mismatch" and f.field == "package_digest"
        for f in tampered_report.findings
    )

    # 治理告警按项目/规则/相对路径/内容去重（三处相同合并）。
    alerts = (
        GovernanceAlert("meta-flow", "version-header", "rules/worker.md", "content-a"),
        GovernanceAlert("meta-flow", "version-header", "rules/worker.md", "content-a"),
        GovernanceAlert("meta-flow", "version-header", "rules/worker.md", "content-a"),
        GovernanceAlert("meta-flow", "version-header", "rules/worker.md", "content-b"),
    )
    deduped = dedupe_governance_alerts(alerts)
    assert len(deduped) == 2
    by_content = {item.content_digest: item for item in deduped}
    assert by_content["content-a"].occurrences == 3
    assert by_content["content-b"].occurrences == 1

    # 局部检查复用：仅同输入摘要、同策略、同环境且证据有效。
    change_report = CheckCandidate(candidate, manifest, mode="change")
    assert change_report.status == "pass"
    reused_report = CheckCandidate(candidate, manifest, mode="change", previous=change_report)
    assert reused_report.status == "pass"
    assert len(reused_report.reused) == len(HOSTS) * len(ROLES)
    assert all(item.policy_id == change_report.policy_id for item in reused_report.reused)
    assert all(item.dependency_graph for item in reused_report.reused)
    assert all(change_report.candidate_id in item.source for item in reused_report.reused)

    env_changed = CheckCandidate(
        candidate, manifest, mode="change", previous=change_report, environment="other-env"
    )
    assert env_changed.reused == ()
    policy_changed = CheckCandidate(
        candidate, manifest, mode="change", previous=change_report, policy_id="other-policy"
    )
    assert policy_changed.reused == ()
    evidence_invalid = CheckCandidate(
        candidate, manifest, mode="change", previous=change_report, evidence_valid=False
    )
    assert evidence_invalid.reused == ()

    # 换候选：旧批准失效，影响不明重跑全部并重算下游范围。
    next_candidate = make_candidate(manifest, package, commit="e" * 40)
    changed = CheckCandidate(next_candidate, manifest, mode="change", previous=change_report)
    assert changed.status == "pass"
    assert changed.reused == ()
    assert f"approval:{change_report.candidate_id}" in changed.invalidated
    assert "manifest" in changed.invalidated
    for scope in ("unit_tests", "host_behavior", "install", "independent_review"):
        assert scope in changed.invalidated
    scoped = CheckCandidate(
        next_candidate,
        manifest,
        mode="change",
        previous=change_report,
        affected=("claude-code/worker",),
    )
    assert len(scoped.reused) == len(HOSTS) * len(ROLES) - 1
    assert all(item.entry != "claude-code/worker" for item in scoped.reused)
    assert "entry:claude-code/worker" in scoped.invalidated
    full = CheckCandidate(
        next_candidate,
        manifest,
        mode="package",
        previous=change_report,
        affected=("claude-code/worker",),
    )
    assert full.reused == ()

    # 版本三段任一段尾号为 4 跳过；1.40.0、1.5.41 不因此排除。
    for skipped_version in ("1.14.0", "1.4.0", "4.1.0", "1.5.4"):
        skipped = make_candidate(manifest, package, version=skipped_version)
        skipped_report = CheckCandidate(skipped, manifest, mode="package")
        assert skipped_report.status == "deny", skipped_version
        assert any(
            finding.kind == "version_skipped" and finding.actual == skipped_version
            for finding in skipped_report.findings
        )
    for allowed_version in ("1.40.0", "1.5.41"):
        allowed_candidate = make_candidate(manifest, package, version=allowed_version)
        assert CheckCandidate(allowed_candidate, manifest, mode="package").status == "pass"
    invalid_version = make_candidate(manifest, package, version="v-next")
    invalid_report = CheckCandidate(invalid_version, manifest, mode="package")
    assert invalid_report.status == "deny"
    assert any(finding.kind == "version_invalid" for finding in invalid_report.findings)

    # M2：版本必须是严格三段 x.y.z；v 前缀/非三段均拒绝，不能绕过尾号 4 跳过。
    for invalid_version_text in ("1", "1.2", "v1.14.0", "v1.40.0", "v1.5.0", "1.5.0.0"):
        invalid_candidate = make_candidate(manifest, package, version=invalid_version_text)
        invalid_report = CheckCandidate(invalid_candidate, manifest, mode="package")
        assert invalid_report.status == "deny", invalid_version_text
        invalid_finding = next(
            finding
            for finding in invalid_report.findings
            if finding.kind == "version_invalid"
            and finding.field == "version"
            and finding.actual == invalid_version_text
        )
        assert invalid_finding.rule and invalid_finding.alternative and invalid_finding.evidence
    assert version_skipped("1.14.0") is True
    assert version_skipped("v1.14.0") is False
    assert version_skipped("1.40.0") is False
    assert version_skipped("1.5.41") is False

    # M1：任一候选绑定字段缺失/为空或格式非法即拒绝，并给出字段/规则/替代/证据。
    empty_package_candidate = make_candidate(manifest, package=())
    empty_package_report = CheckCandidate(empty_package_candidate, manifest, mode="package")
    assert empty_package_report.status == "deny"
    assert any(finding.kind == "package_missing" for finding in empty_package_report.findings)
    binding_fields = (
        "project",
        "version",
        "branch",
        "commit",
        "build_inputs_digest",
        "dependencies_digest",
        "template_manifest_digest",
        "package_digest",
        "embedded_copies_digest",
        "rule_version",
        "verification_env",
    )
    for field in binding_fields:
        broken = make_candidate(manifest, package, binding_overrides={field: ""})
        broken_report = CheckCandidate(broken, manifest, mode="package")
        assert broken_report.status == "deny", field
        field_findings = [finding for finding in broken_report.findings if finding.field == field]
        assert field_findings, field
        assert any(
            finding.kind in {"binding_missing", "binding_invalid", "version_invalid"}
            for finding in field_findings
        ), field
        assert all(
            finding.rule and finding.alternative and finding.evidence
            for finding in field_findings
        ), field
        assert not approval_valid(
            CandidateApproval(
                candidate_id=broken.binding.candidate_id(),
                report_fingerprint=broken_report.fingerprint,
            ),
            broken,
            broken_report,
        )
    for overrides in (
        {"commit": "abc123"},
        {"commit": "a" * 39},
        {"branch": "bad*branch"},
        {"rule_version": "1.5"},
    ):
        malformed = make_candidate(manifest, package, binding_overrides=overrides)
        malformed_report = CheckCandidate(malformed, manifest, mode="package")
        assert malformed_report.status == "deny", overrides
        field = next(iter(overrides))
        assert any(
            finding.kind == "binding_invalid" and finding.field == field
            for finding in malformed_report.findings
        ), overrides
    empty_project_manifest = make_manifest(project="")
    empty_project_candidate = make_candidate(empty_project_manifest, package, project="meta-flow")
    empty_project_report = CheckCandidate(
        empty_project_candidate, empty_project_manifest, mode="package"
    )
    assert empty_project_report.status == "deny"
    assert any(
        finding.kind == "binding_invalid" and finding.field == "project"
        for finding in empty_project_report.findings
    )
    # package 模式强制比对模板/包/内嵌副本摘要：空串不得跳过比对。
    empty_pkg = make_candidate(manifest, package, binding_overrides={"package_digest": ""})
    empty_pkg_report = CheckCandidate(empty_pkg, manifest, mode="package")
    assert empty_pkg_report.status == "deny"
    assert any(
        finding.kind == "binding_missing" and finding.field == "package_digest"
        for finding in empty_pkg_report.findings
    )
    assert any(
        finding.kind == "binding_mismatch" and finding.field == "package_digest"
        for finding in empty_pkg_report.findings
    )
    empty_template = make_candidate(
        manifest, package, binding_overrides={"template_manifest_digest": ""}
    )
    empty_template_report = CheckCandidate(empty_template, manifest, mode="package")
    assert empty_template_report.status == "deny"
    assert any(
        finding.kind == "binding_mismatch" and finding.field == "template_manifest_digest"
        for finding in empty_template_report.findings
    )
    empty_copies = make_candidate(
        manifest, package, binding_overrides={"embedded_copies_digest": ""}
    )
    empty_copies_report = CheckCandidate(empty_copies, manifest, mode="package")
    assert empty_copies_report.status == "deny"
    assert any(
        finding.kind == "binding_mismatch" and finding.field == "embedded_copies_digest"
        for finding in empty_copies_report.findings
    )
    # 批准仅接受 package 模式完整比对报告；change 模式报告不能作为批准依据。
    change_only_report = CheckCandidate(candidate, manifest, mode="change")
    assert change_only_report.status == "pass"
    assert not approval_valid(
        CandidateApproval(
            candidate_id=candidate.binding.candidate_id(),
            report_fingerprint=change_only_report.fingerprint,
        ),
        candidate,
        change_only_report,
    )


# -- N2: authorization scope ----------------------------------------------
def _codes(decision) -> set[str]:
    return {reason.code for reason in decision.reasons}


def _assert_actionable(decision) -> None:
    assert not decision.allowed
    assert decision.reasons
    for reason in decision.reasons:
        assert reason.code
        assert reason.message
        assert reason.object
        assert reason.rule
        assert reason.alternative
        assert reason.evidence


def test_authorization_scope():
    allowed = Authorize(make_auth_request(), make_grant(), make_state())
    assert allowed.allowed and allowed.status == "allowed"
    assert allowed.grant_id == "grant-1"
    assert allowed.permit_retry is False

    # 许可缺失
    missing_grant = Authorize(make_auth_request(), None, make_state())
    _assert_actionable(missing_grant)
    assert missing_grant.status == "denied"
    assert "AUTH_MISSING" in _codes(missing_grant)
    assert "AskUserQuestion" in missing_grant.reasons[0].alternative
    assert "终端" not in missing_grant.reasons[0].alternative

    # 用户/项目错配
    user_mismatch = Authorize(make_auth_request(user="bob"), make_grant(), make_state())
    _assert_actionable(user_mismatch)
    assert "AUTH_USER_MISMATCH" in _codes(user_mismatch)
    project_mismatch = Authorize(make_auth_request(project="other"), make_grant(), make_state())
    _assert_actionable(project_mismatch)
    assert "AUTH_PROJECT_MISMATCH" in _codes(project_mismatch)

    # 过期、未生效、撤销、时间非法
    expired = Authorize(
        make_auth_request(),
        make_grant(expires_at="2026-12-24T11:00:00+00:00"),
        make_state(now="2026-12-24T12:00:00+00:00"),
    )
    _assert_actionable(expired)
    assert "AUTH_EXPIRED" in _codes(expired)
    not_yet = Authorize(
        make_auth_request(),
        make_grant(issued_at="2026-12-24T18:00:00+00:00"),
        make_state(now="2026-12-24T12:00:00+00:00"),
    )
    assert "AUTH_NOT_YET_VALID" in _codes(not_yet)
    revoked = Authorize(make_auth_request(), make_grant(revoked=True), make_state())
    _assert_actionable(revoked)
    assert "AUTH_REVOKED" in _codes(revoked)
    revoked_list = Authorize(
        make_auth_request(), make_grant(revoked=False), make_state(revocations=("grant-1",))
    )
    assert "AUTH_REVOKED" in _codes(revoked_list)
    bad_time = Authorize(make_auth_request(), make_grant(expires_at="not-a-time"), make_state())
    assert "AUTH_TIME_INVALID" in _codes(bad_time)

    # 错分支
    wrong_branch = Authorize(make_auth_request(branch="dev"), make_grant(), make_state())
    _assert_actionable(wrong_branch)
    assert "WRONG_BRANCH" in _codes(wrong_branch)
    wrong_other_branch = Authorize(
        make_auth_request(), make_grant(), make_state(branch="dev")
    )
    assert "WRONG_BRANCH" in _codes(wrong_other_branch)

    # 未许可标签 / 动作混用 / 未知动作
    no_tag_request = make_auth_request(actions=("publish", "push"))
    unlicensed_tag = Authorize(no_tag_request, make_grant(actions=("publish", "push")), make_state())
    _assert_actionable(unlicensed_tag)
    assert "TAG_UNLICENSED" in _codes(unlicensed_tag)
    grant_no_tag = Authorize(make_auth_request(), make_grant(actions=("publish", "push")), make_state())
    _assert_actionable(grant_no_tag)
    assert "TAG_UNLICENSED" in _codes(grant_no_tag)

    mixed_deploy = Authorize(
        make_auth_request(actions=("publish", "push", "tag", "deploy")),
        make_grant(actions=("publish", "push", "tag")),
        make_state(),
    )
    _assert_actionable(mixed_deploy)
    assert "ACTION_NOT_AUTHORIZED" in _codes(mixed_deploy)
    deploy_only_grant = Authorize(
        make_auth_request(actions=("deploy",)),
        make_grant(actions=("publish", "push", "tag")),
        make_state(),
    )
    assert "ACTION_NOT_AUTHORIZED" in _codes(deploy_only_grant)
    push_missing = Authorize(
        make_auth_request(actions=("tag",)),
        make_grant(actions=("tag",)),
        make_state(),
    )
    assert "ACTION_NOT_AUTHORIZED" in _codes(push_missing)
    unknown_action = Authorize(
        make_auth_request(actions=("release",)),
        make_grant(actions=("release",)),
        make_state(),
    )
    assert "ACTION_UNKNOWN" in _codes(unknown_action)
    empty_actions = Authorize(make_auth_request(actions=()), make_grant(actions=()), make_state())
    assert "ACTION_UNKNOWN" in _codes(empty_actions)

    # 动态/删除/镜像/全量目标
    dynamic = Authorize(make_auth_request(dynamic_targets=True), make_grant(), make_state())
    _assert_actionable(dynamic)
    assert "TARGET_DYNAMIC" in _codes(dynamic)
    wildcard = Authorize(
        make_auth_request(targets=("refs/heads/*",)),
        make_grant(
            targets=("refs/heads/*",),
            exact_refs={"refs/heads/*": SHA_OLD},
            old_values={"refs/heads/*": SHA_OLD},
            target_objects={"refs/heads/*": SHA_NEW},
        ),
        make_state(),
    )
    assert "TARGET_DYNAMIC" in _codes(wildcard)
    deleted = Authorize(make_auth_request(delete=True), make_grant(), make_state())
    assert "TARGET_DELETE" in _codes(deleted)
    mirrored = Authorize(make_auth_request(mirror=True), make_grant(), make_state())
    assert "TARGET_MIRROR" in _codes(mirrored)
    all_refs = Authorize(make_auth_request(all_refs=True), make_grant(), make_state())
    assert "TARGET_BROAD" in _codes(all_refs)
    no_targets = Authorize(
        make_auth_request(targets=()),
        make_grant(targets=(), exact_refs={}, old_values={}, target_objects={}),
        make_state(),
    )
    assert "TARGET_UNKNOWN" in _codes(no_targets)

    # 精确引用、旧值、目标对象、授权覆盖
    old_mismatch = Authorize(
        make_auth_request(), make_grant(), make_state(refs={BRANCH_REF: SHA_OTHER, TAG_REF: None})
    )
    _assert_actionable(old_mismatch)
    assert "OLD_VALUE_MISMATCH" in _codes(old_mismatch)
    short_old = Authorize(
        make_auth_request(
            exact_refs={BRANCH_REF: "abc123", TAG_REF: None},
            old_values={BRANCH_REF: "abc123", TAG_REF: None},
        ),
        make_grant(
            exact_refs={BRANCH_REF: "abc123", TAG_REF: None},
            old_values={BRANCH_REF: "abc123", TAG_REF: None},
        ),
        make_state(refs={BRANCH_REF: "abc123", TAG_REF: None}),
    )
    assert "REF_NOT_EXACT" in _codes(short_old)
    bad_object = Authorize(
        make_auth_request(target_objects={BRANCH_REF: "zz", TAG_REF: SHA_TAG}),
        make_grant(target_objects={BRANCH_REF: "zz", TAG_REF: SHA_TAG}),
        make_state(),
    )
    assert "TARGET_OBJECT_INVALID" in _codes(bad_object)
    grant_mismatch = Authorize(
        make_auth_request(),
        make_grant(target_objects={BRANCH_REF: SHA_OTHER, TAG_REF: SHA_TAG}),
        make_state(),
    )
    assert "GRANT_MISMATCH" in _codes(grant_mismatch)
    tagged_deviation = Authorize(
        make_auth_request(),
        make_grant(),
        make_state(tag_object_targets={SHA_TAG: SHA_OTHER}),
    )
    assert "TARGET_OBJECT_MISMATCH" in _codes(tagged_deviation)

    # M3：annotated 标签对象缺 peel 映射（目标未明）必须拒绝，不得跳过校验。
    missing_peel = Authorize(
        make_auth_request(),
        make_grant(),
        make_state(tag_object_targets={}),
    )
    _assert_actionable(missing_peel)
    assert missing_peel.status == "denied"
    assert "TAG_TARGET_UNKNOWN" in _codes(missing_peel)
    invalid_peel = Authorize(
        make_auth_request(),
        make_grant(),
        make_state(tag_object_targets={SHA_TAG: "not-a-peel-object"}),
    )
    _assert_actionable(invalid_peel)
    assert "TAG_TARGET_UNKNOWN" in _codes(invalid_peel)
    # 轻量标签（标签 ref 值就是分支目标提交）无需 peel，可核实即放行。
    lightweight_targets = {BRANCH_REF: SHA_NEW, TAG_REF: SHA_NEW}
    lightweight = Authorize(
        make_auth_request(target_objects=lightweight_targets),
        make_grant(target_objects=lightweight_targets),
        make_state(tag_object_targets={}),
    )
    assert lightweight.allowed, lightweight.reasons
    request_exceeds = Authorize(
        make_auth_request(),
        make_grant(targets=(BRANCH_REF,)),
        make_state(),
    )
    assert "TARGET_NOT_AUTHORIZED" in _codes(request_exceeds)
    grant_id_mismatch = Authorize(
        make_auth_request(grant_id="grant-other"), make_grant(), make_state()
    )
    assert "GRANT_MISMATCH" in _codes(grant_id_mismatch)

    # 候选变更、缺冻结、缺核验证据
    candidate_changed = Authorize(
        make_auth_request(), make_grant(), make_state(candidate_id="cand-2")
    )
    _assert_actionable(candidate_changed)
    assert "CANDIDATE_CHANGED" in _codes(candidate_changed)
    missing_freeze = Authorize(
        make_auth_request(), make_grant(), make_state(frozen_candidate_id=None)
    )
    _assert_actionable(missing_freeze)
    assert "FREEZE_MISSING" in _codes(missing_freeze)
    missing_evidence = Authorize(
        make_auth_request(),
        make_grant(),
        make_state(verification_valid=False, verification_evidence=None),
    )
    _assert_actionable(missing_evidence)
    assert "EVIDENCE_MISSING" in _codes(missing_evidence)

    # 保护冲突：暂停上报，禁止自动放宽。
    protection_cases = (
        ProtectionPolicy(allow_branch_update=False),
        ProtectionPolicy(allow_tag_create=False),
        ProtectionPolicy(requires_force=True),
        ProtectionPolicy(require_atomic=True, atomic_available=False),
    )
    for policy in protection_cases:
        paused = Authorize(make_auth_request(), make_grant(), make_state(protections=policy))
        assert paused.status == "paused" and not paused.allowed
        assert "PROTECTION_CONFLICT" in _codes(paused)
        for reason in paused.reasons:
            assert reason.code == "PROTECTION_CONFLICT"
            assert reason.rule and reason.alternative and reason.evidence
    ok_atomic = Authorize(
        make_auth_request(),
        make_grant(),
        make_state(protections=ProtectionPolicy(require_atomic=True, atomic_available=True)),
    )
    assert ok_atomic.allowed


# -- N3: reconcile uncertainty --------------------------------------------
def test_reconcile_uncertain(tmp_path):
    auth = allowed_auth()

    # 部分成功：保留分支原回执，持久化每个事件并只补标签。
    journal_path = tmp_path / "journal.json"
    port = LocalRefPort(atomic=False, script=["ok", "reject"])
    reconcile = Reconcile(port, Journal(journal_path), verifier="worker-r5-release")
    first = reconcile.run("op-1", auth)
    assert first.status == "partial"
    assert first.steps == {BRANCH_KEY: "target", TAG_KEY: "old"}
    assert first.raw_receipts[BRANCH_KEY] is not None
    assert first.raw_receipts[TAG_KEY] is None
    assert port.refs[BRANCH_REF] == SHA_NEW and port.refs[TAG_REF] is None
    assert [call[0] for call in port.calls] == ["branch", "tag"]

    persisted = json.loads(journal_path.read_text(encoding="utf-8"))
    assert persisted["schema"] == "release-r5-journal-v1"
    record = persisted["operations"]["op-1"]
    assert record["operation_id"] == "op-1"
    assert record["intent"]["expected_before"] == {BRANCH_REF: SHA_OLD, TAG_REF: None}
    assert record["intent"]["expected_after"] == {BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG}
    assert record["events"][0]["kind"] == "intent"
    for event in record["events"]:
        assert event["kind"]
        assert event["at"]
        assert event["actor"]
    branch_receipts = [
        event for event in record["events"]
        if event["kind"] == "receipt" and event["data"]["step"] == BRANCH_KEY
    ]
    assert branch_receipts and branch_receipts[-1]["data"]["raw"] is not None

    # 持久化恢复：新 Journal + 新 Reconcile 实例只补标签，保留分支原回执。
    port_resume = LocalRefPort(refs=port.refs, atomic=False)
    reconcile_resume = Reconcile(
        port_resume, Journal(journal_path), verifier="reviewer-recovery"
    )
    second = reconcile_resume.run("op-1", auth)
    assert second.status == "complete"
    assert second.resumed is True
    assert second.overall_complete is True
    assert second.steps == {BRANCH_KEY: "target", TAG_KEY: "target"}
    assert [call[0] for call in port_resume.calls] == ["tag"]
    assert second.raw_receipts[BRANCH_KEY] == first.raw_receipts[BRANCH_KEY]
    assert second.raw_receipts[TAG_KEY] is not None

    # 同请求重复：不再重复执行。
    third = reconcile_resume.run("op-1", auth)
    assert third.status == "complete" and third.replayed is True
    assert len(port_resume.calls) == 1

    # 标签已到达但回执丢失：核实权威目标与来源，不重复、不伪造原回执。
    lost_path = tmp_path / "lost.json"
    port_lost = LocalRefPort(atomic=False, script=["ok", "lost_after_apply"])
    lost_result = Reconcile(port_lost, Journal(lost_path), verifier="worker-lost").run(
        "op-lost", auth
    )
    assert lost_result.status == "complete"
    assert lost_result.verified_after_loss is True
    assert lost_result.raw_receipts[BRANCH_KEY] is not None
    assert lost_result.raw_receipts[TAG_KEY] is None
    assert len(port_lost.calls) == 2
    lost_record = json.loads(lost_path.read_text(encoding="utf-8"))["operations"]["op-lost"]
    verifications = [event for event in lost_record["events"] if event["kind"] == "verification"]
    assert len(verifications) == 1
    assert verifications[0]["actor"] == "worker-lost"
    assert verifications[0]["data"]["missing_receipts"] == [TAG_KEY]
    assert verifications[0]["data"]["verified_after_loss"] is True
    tag_receipts = [
        event for event in lost_record["events"]
        if event["kind"] == "receipt" and event["data"]["step"] == TAG_KEY
    ]
    assert tag_receipts[-1]["data"]["lost"] is True
    assert tag_receipts[-1]["data"]["raw"] is None
    replay_lost = Reconcile(port_lost, Journal(lost_path)).run("op-lost", auth)
    assert replay_lost.replayed and len(port_lost.calls) == 2

    # 原子更新两项达到目标但回执丢失：核实后一次完成，不重复执行。
    atomic_lost_path = tmp_path / "atomic-lost.json"
    port_atomic_lost = LocalRefPort(atomic=True, script=["lost_after_apply"])
    atomic_lost = Reconcile(port_atomic_lost, Journal(atomic_lost_path)).run(
        "op-atomic-lost", auth
    )
    assert atomic_lost.status == "complete"
    assert atomic_lost.mode == "atomic"
    assert atomic_lost.verified_after_loss is True
    assert len(port_atomic_lost.calls) == 1
    assert port_atomic_lost.calls[0][0] == "atomic"
    assert atomic_lost.raw_receipts[BRANCH_KEY] is None
    assert atomic_lost.raw_receipts[TAG_KEY] is None

    # 分支回执丢失到达、标签未建：partial 后补标签并追加核查记录。
    branch_lost_path = tmp_path / "branch-lost.json"
    port_branch_lost = LocalRefPort(atomic=False, script=["lost_after_apply"])
    branch_lost = Reconcile(port_branch_lost, Journal(branch_lost_path)).run(
        "op-branch-lost", auth
    )
    assert branch_lost.status == "partial"
    assert branch_lost.raw_receipts[BRANCH_KEY] is None
    assert port_branch_lost.refs[BRANCH_REF] == SHA_NEW
    assert port_branch_lost.refs[TAG_REF] is None
    port_branch_resume = LocalRefPort(refs=port_branch_lost.refs, atomic=False)
    branch_resumed = Reconcile(
        port_branch_resume, Journal(branch_lost_path)
    ).run("op-branch-lost", auth)
    assert branch_resumed.status == "complete"
    assert branch_resumed.verified_after_loss is True
    assert branch_resumed.raw_receipts[BRANCH_KEY] is None
    assert branch_resumed.raw_receipts[TAG_KEY] is not None
    assert [call[0] for call in port_branch_resume.calls] == ["tag"]

    # 两项均为预期旧值且无在途：未获重试许可不重试；许可后继续。
    retry_path = tmp_path / "retry.json"
    port_retry = LocalRefPort(atomic=False, script=["reject"])
    first_retry = Reconcile(port_retry, Journal(retry_path)).run("op-retry", auth)
    assert first_retry.status == "not_applied"
    assert len(port_retry.calls) == 1
    blocked_retry = Reconcile(port_retry, Journal(retry_path)).run("op-retry", auth)
    assert blocked_retry.status == "not_applied"
    assert "RETRY_NOT_AUTHORIZED" in _codes(blocked_retry)
    assert len(port_retry.calls) == 1
    retry_auth = allowed_auth(permit_retry=True)
    resumed_retry = Reconcile(port_retry, Journal(retry_path)).run("op-retry", retry_auth)
    assert resumed_retry.status == "complete"
    assert resumed_retry.resumed is True
    assert [call[0] for call in port_retry.calls] == ["branch", "branch", "tag"]

    # 标签已达但分支不符 / 目标偏离 / 查询不可用：conflict 或 unknown，禁止覆盖。
    conflict_cases = (
        LocalRefPort(refs={BRANCH_REF: SHA_OLD, TAG_REF: SHA_TAG}),
        LocalRefPort(refs={BRANCH_REF: SHA_OTHER, TAG_REF: SHA_TAG}),
        LocalRefPort(
            refs={BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG},
            tag_targets={TAG_REF: SHA_OTHER},
        ),
    )
    for index, conflict_port in enumerate(conflict_cases):
        result = Reconcile(
            conflict_port, Journal(tmp_path / f"conflict-{index}.json")
        ).run(f"op-conflict-{index}", auth)
        assert result.status == "conflict"
        assert result.overall_complete is False
        assert conflict_port.calls == []
        assert "CONFLICT" in _codes(result)

    unavailable_port = LocalRefPort(atomic=False)
    unavailable_port.observe_unavailable = True
    unavailable_journal = Journal(tmp_path / "unavailable.json")
    unavailable = Reconcile(unavailable_port, unavailable_journal).run("op-unavail", auth)
    assert unavailable.status == "unknown"
    assert unavailable_port.calls == []
    assert "OBSERVATION_UNAVAILABLE" in _codes(unavailable)
    assert unavailable_journal.operation_ids() == ()

    # M3：标签已在授权标签对象（annotated/非轻量）但 peel 映射缺失 -> 目标未明，
    # 预观察即 conflict，不执行、不报告完成（不误报成功）。
    peel_missing_port = LocalRefPort(refs={BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG})
    peel_missing_result = Reconcile(
        peel_missing_port, Journal(tmp_path / "peel-missing.json")
    ).run("op-peel-missing", auth)
    assert peel_missing_result.status == "conflict"
    assert peel_missing_result.overall_complete is False
    assert peel_missing_port.calls == []
    assert "CONFLICT" in _codes(peel_missing_result)
    assert peel_missing_result.steps[TAG_KEY] == "tag_target_unknown"
    assert all(
        reason.rule and reason.alternative and reason.evidence
        for reason in peel_missing_result.reasons
    )

    # M3：恢复路径同样 fail-closed：分支已达目标、标签在授权对象但缺 peel ->
    # conflict，不补执行、不误报完成；补齐可核实 peel 后才判 complete。
    peel_journal_path = tmp_path / "peel-resume.json"
    peel_seed_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    peel_seed = Reconcile(peel_seed_port, Journal(peel_journal_path)).run("op-peel", auth)
    assert peel_seed.status == "partial"
    peel_resume_port = LocalRefPort(refs={BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG})
    peel_resume = Reconcile(peel_resume_port, Journal(peel_journal_path)).run("op-peel", auth)
    assert peel_resume.status == "conflict"
    assert peel_resume.resumed is True
    assert peel_resume.overall_complete is False
    assert peel_resume_port.calls == []
    assert "CONFLICT" in _codes(peel_resume)
    assert peel_resume.steps[TAG_KEY] == "tag_target_unknown"
    peel_ok_port = LocalRefPort(
        refs={BRANCH_REF: SHA_NEW, TAG_REF: SHA_TAG},
        tag_targets={TAG_REF: SHA_NEW},
    )
    peel_ok = Reconcile(peel_ok_port, Journal(peel_journal_path)).run("op-peel", auth)
    assert peel_ok.status == "complete"
    assert peel_ok.resumed is True
    assert peel_ok.steps == {BRANCH_KEY: "target", TAG_KEY: "target"}
    assert peel_ok_port.calls == []

    # M3：执行后观察无法提供 peel 目标时也不得误报完成。
    post_unknown_port = LocalRefPort(
        atomic=False, script=["ok", "ok"], record_tag_targets=False
    )
    post_unknown = Reconcile(
        post_unknown_port, Journal(tmp_path / "post-peel-unknown.json")
    ).run("op-post-peel", auth)
    assert post_unknown.status == "conflict"
    assert post_unknown.overall_complete is False
    assert [call[0] for call in post_unknown_port.calls] == ["branch", "tag"]
    assert "CONFLICT" in _codes(post_unknown)
    assert post_unknown.steps[TAG_KEY] == "tag_target_unknown"

    resume_unavailable_port = LocalRefPort(atomic=False, script=["reject"])
    resume_unavailable_journal = Journal(tmp_path / "resume-unavailable.json")
    Reconcile(resume_unavailable_port, resume_unavailable_journal).run("op-ru", auth)
    resume_unavailable_port.observe_unavailable = True
    before_calls = len(resume_unavailable_port.calls)
    resume_unavailable = Reconcile(
        resume_unavailable_port, resume_unavailable_journal
    ).run("op-ru", auth)
    assert resume_unavailable.status == "unknown"
    assert resume_unavailable.resumed is True
    assert len(resume_unavailable_port.calls) == before_calls

    # 原子模式出现部分状态：冲突暂停，不补步。
    atomic_partial_port = LocalRefPort(
        refs={BRANCH_REF: SHA_NEW, TAG_REF: None}, atomic=True
    )
    atomic_partial = Reconcile(
        atomic_partial_port, Journal(tmp_path / "atomic-partial.json")
    ).run("op-atomic-partial", auth)
    assert atomic_partial.status == "conflict"
    assert atomic_partial_port.calls == []

    # 换候选后旧授权失效、断线恢复超时拒绝、同 operationId 异参拒绝。
    stale_port = LocalRefPort(atomic=True)
    stale_result = Reconcile(
        stale_port, Journal(tmp_path / "stale.json")
    ).run("op-stale", auth, current_candidate_id="cand-2")
    assert stale_result.status == "denied"
    assert "CANDIDATE_CHANGED" in _codes(stale_result)
    assert stale_port.calls == []

    expired_auth = replace(auth, expires_at="2026-01-01T00:00:00+00:00")
    expired_port = LocalRefPort(atomic=True)
    expired_result = Reconcile(expired_port, Journal(tmp_path / "expired.json")).run(
        "op-expired", expired_auth
    )
    assert expired_result.status == "denied"
    assert "AUTH_EXPIRED" in _codes(expired_result)
    assert expired_port.calls == []

    mismatch_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    mismatch_journal = Journal(tmp_path / "mismatch.json")
    Reconcile(mismatch_port, mismatch_journal).run("op-mismatch", auth)
    assert len(mismatch_port.calls) == 2
    other_targets = {BRANCH_REF: SHA_NEW, TAG_REF: "4" * 40}
    other_request = make_auth_request(target_objects=other_targets)
    other_grant = make_grant(target_objects=other_targets)
    other_auth = Authorize(
        other_request,
        other_grant,
        make_state(tag_object_targets={"4" * 40: SHA_NEW}),
    )
    assert other_auth.allowed
    mismatch_result = Reconcile(mismatch_port, Journal(tmp_path / "mismatch.json")).run(
        "op-mismatch", other_auth
    )
    assert mismatch_result.status == "denied"
    assert "OPERATION_MISMATCH" in _codes(mismatch_result)
    assert len(mismatch_port.calls) == 2

    # 逐步执行不得静默改变授权方式：缺标签动作授权即拒绝。
    auth_without_tag = replace(auth, actions=("publish",))
    notag_port = LocalRefPort(atomic=False)
    notag_result = Reconcile(
        notag_port, Journal(tmp_path / "notag.json")
    ).run("op-notag", auth_without_tag)
    assert notag_result.status == "denied"
    assert "STEP_NOT_AUTHORIZED" in _codes(notag_result)
    assert notag_port.calls == []

    # 原子优先：能力与保护允许时一次原子更新，不分步。
    atomic_port = LocalRefPort(atomic=True)
    atomic_result = Reconcile(atomic_port, Journal(tmp_path / "atomic.json")).run(
        "op-atomic", auth
    )
    assert atomic_result.status == "complete"
    assert atomic_result.mode == "atomic"
    assert [call[0] for call in atomic_port.calls] == ["atomic"]

    # 保护要求原子但后端不支持：暂停上报，禁止静默分步。
    protected_port = LocalRefPort(atomic=False)
    protected_result = Reconcile(
        protected_port,
        Journal(tmp_path / "protected.json"),
        protection=ProtectionPolicy(require_atomic=True),
    ).run("op-protected", auth)
    assert protected_result.status == "paused"
    assert "PROTECTION_CONFLICT" in _codes(protected_result)
    assert protected_port.calls == []

    # 引用已达但其他发布动作未完成：分别记录，整体仍未完成。
    other_port = LocalRefPort(
        atomic=True, other_steps={"package": "missing", "manifest": "complete"}
    )
    other_result = Reconcile(other_port, Journal(tmp_path / "other.json")).run(
        "op-other", auth
    )
    assert other_result.status == "incomplete"
    assert other_result.overall_complete is False
    assert other_result.other_steps == {"package": "missing", "manifest": "complete"}
    assert other_result.steps == {BRANCH_KEY: "target", TAG_KEY: "target"}


# -- N4: contract baseline -------------------------------------------------
def test_contract_baseline():
    manifest, baseline, baseline_entries = make_contract_manifest()

    # S07a：只改有效需求，旧测试差异原样保留 -> 允许，不导入历史。
    files = _base_files()
    files["requirements/REQ-001.md"] = REQ_EDIT
    tree = make_candidate_tree(files)
    allowed = CheckContract("meta-flow", "local", tree, manifest)
    assert allowed.status == "allowed"
    old_finding = next(item for item in allowed.findings if item.path == "old/test.diff")
    assert old_finding.change == "retained"
    assert old_finding.verdict == "allowed"
    assert old_finding.rule == "R-EXCL-RETAINED"
    req_finding = next(item for item in allowed.findings if item.path == "requirements/REQ-001.md")
    assert req_finding.change == "modified" and req_finding.verdict == "allowed"
    assert req_finding.rule == "R-PROJECTION-OK"
    assert allowed.baseline["tree_id"] is not None
    assert allowed.target["tree_id"] is not None

    # 缺基线 / 未核实 / 分支关系不明 / 项目错配 / 树 ID 错绑 -> 提示补核基线。
    baseline_cases = (
        (replace(manifest, baseline=None), "R-BASELINE-MISSING"),
        (replace(manifest, baseline=replace(manifest.baseline, entries=None)), "R-BASELINE-MISSING"),
        (replace(manifest, baseline=replace(manifest.baseline, verified=False)), "R-BASELINE-UNVERIFIED"),
        (
            replace(manifest, baseline=replace(manifest.baseline, branch_relation_verified=False)),
            "R-BASELINE-BRANCH-RELATION",
        ),
        (
            replace(manifest, baseline=replace(manifest.baseline, project="other-project")),
            "R-BASELINE-PROJECT-MISMATCH",
        ),
        (
            replace(manifest, baseline=replace(manifest.baseline, branch="dev")),
            "R-BASELINE-BRANCH-MISMATCH",
        ),
        (
            replace(manifest, baseline=replace(manifest.baseline, tree_id="0" * 40)),
            "R-BASELINE-TREE-ID-MISMATCH",
        ),
        (
            replace(manifest, baseline=replace(manifest.baseline, commit=tree.commit)),
            "R-BASELINE-CANDIDATE-AS-BASELINE",
        ),
    )
    for bad_manifest, expected_rule in baseline_cases:
        report = CheckContract("meta-flow", "local", tree, bad_manifest)
        assert report.status == "baseline_recheck"
        assert any(item.rule == expected_rule for item in report.findings), expected_rule

    # 新建空库用空树：允许首次新增合法需求。
    empty_manifest, _, _ = make_contract_manifest(baseline_kwargs={"empty": True})
    empty_tree = make_candidate_tree({"requirements/REQ-001.md": REQ_CONTENT})
    empty_report = CheckContract("meta-flow", "local", empty_tree, empty_manifest)
    assert empty_report.status == "allowed"
    assert any(
        item.path == "requirements/REQ-001.md" and item.rule == "R-PROJECTION-OK"
        for item in empty_report.findings
    )

    # 候选自认存量：基线无同路径同内容条目即阻断。
    self_files = _base_files()
    self_files["docs/new.md"] = "# 新文档\n"
    self_tree = make_candidate_tree(self_files, declared_retained=("docs/new.md",))
    self_report = CheckContract("meta-flow", "local", self_tree, manifest)
    assert self_report.status == "blocked"
    assert any(
        item.rule == "R-SELF-CLAIMED" and item.path == "docs/new.md"
        for item in self_report.findings
    )

    # 证据改名、复制、一字节修改、类型/模式变化、允许路径改放排除内容。
    renamed_files = _base_files()
    renamed_files["docs/copied.txt"] = DIFF_CONTENT
    renamed_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(renamed_files), manifest
    )
    assert renamed_report.status == "blocked"
    assert any(
        item.rule == "R-EXCL-RENAMED" and item.path == "docs/copied.txt"
        for item in renamed_report.findings
    )
    moved_files = {
        "requirements/REQ-001.md": REQ_CONTENT,
        "docs/copied.txt": DIFF_CONTENT,
    }
    moved_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(moved_files), manifest
    )
    assert moved_report.status == "blocked"
    assert any(
        item.rule == "R-DELETE-UNAUTHORIZED" and item.path == "old/test.diff"
        for item in moved_report.findings
    )

    changed_cases = (
        ("one-byte", {**_base_files(), "old/test.diff": DIFF_CONTENT + " "}, "content"),
        (
            "type",
            {
                **_base_files(),
                "old/test.diff": TreeEntry(
                    "old/test.diff", "docs/target", kind="symlink", mode="120000"
                ),
            },
            "type",
        ),
        (
            "mode",
            {
                **_base_files(),
                "old/test.diff": TreeEntry(
                    "old/test.diff", DIFF_CONTENT, kind="file", mode="100755"
                ),
            },
            "mode",
        ),
    )
    for label, mutated_files, expected_part in changed_cases:
        report = CheckContract(
            "meta-flow", "local", make_candidate_tree(mutated_files), manifest
        )
        assert report.status == "blocked", label
        finding = next(item for item in report.findings if item.path == "old/test.diff")
        assert finding.change == "modified"
        assert finding.verdict == "blocked"
        assert finding.rule == "R-EXCL-MODIFIED"
        assert expected_part in finding.detail
        assert finding.baseline_mode == "100644"

    replaced_files = _base_files()
    replaced_files["requirements/REQ-001.md"] = DIFF_CONTENT
    replaced_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(replaced_files), manifest
    )
    assert replaced_report.status == "blocked"
    assert any(
        item.rule == "R-EXCL-REPLACED" and item.path == "requirements/REQ-001.md"
        for item in replaced_report.findings
    )

    # 基线原件删除：无授权阻断；显式授权匹配原件摘要才允许。
    deleted_tree = make_candidate_tree({"requirements/REQ-001.md": REQ_CONTENT})
    deleted_report = CheckContract("meta-flow", "local", deleted_tree, manifest)
    assert deleted_report.status == "blocked"
    assert any(
        item.rule == "R-DELETE-UNAUTHORIZED" and item.path == "old/test.diff"
        for item in deleted_report.findings
    )
    sample_oid = baseline_entries["old/test.diff"].oid()
    authorized_manifest = replace(
        manifest,
        deletion_authorizations=(
            DeletionAuthorization("old/test.diff", sample_oid, "manager", "用户批准删除隔离样本"),
        ),
    )
    authorized_report = CheckContract(
        "meta-flow", "local", deleted_tree, authorized_manifest
    )
    assert authorized_report.status == "allowed"
    assert any(
        item.rule == "R-DELETE-AUTHORIZED" and item.path == "old/test.diff"
        for item in authorized_report.findings
    )
    wrong_oid_manifest = replace(
        manifest,
        deletion_authorizations=(
            DeletionAuthorization("old/test.diff", "0" * 40, "manager", "摘要不匹配"),
        ),
    )
    wrong_oid_report = CheckContract("meta-flow", "local", deleted_tree, wrong_oid_manifest)
    assert wrong_oid_report.status == "blocked"

    # 多提交候选：同一固定基线下，前一提交混入的过程材料不成为存量。
    commit_one_files = _base_files()
    commit_one_files["requirements/REQ-001.md"] = REQ_EDIT
    commit_one_files["evidence/run.log"] = LOG_CONTENT
    commit_one = make_candidate_tree(commit_one_files, commit="c" * 40)
    commit_two_files = dict(commit_one_files)
    commit_two_files["requirements/REQ-001.md"] = "# REQ-001\n再次更新正文\n"
    commit_two = make_candidate_tree(commit_two_files, commit="d" * 40)
    report_one = CheckContract("meta-flow", "local", commit_one, manifest)
    report_two = CheckContract("meta-flow", "local", commit_two, manifest)
    assert report_one.status == "blocked" and report_two.status == "blocked"
    assert any(
        item.rule == "R-EXCL-NEW" and item.path == "evidence/run.log"
        for item in report_two.findings
    )
    assert report_one.binding != report_two.binding
    assert report_one.is_current("meta-flow", "local", commit_one, manifest)
    assert not report_one.is_current("meta-flow", "local", commit_two, manifest)

    # S07e：换候选后旧报告失效；基线错绑提示补核基线。
    verified = CheckContract("meta-flow", "local", tree, manifest)
    assert verified.status == "allowed"
    swapped_files = dict(files)
    swapped_files["old/test.diff"] = DIFF_CONTENT + " "
    swapped_tree = make_candidate_tree(swapped_files, commit="e" * 40)
    assert not verified.is_current("meta-flow", "local", swapped_tree, manifest)
    swapped_report = CheckContract("meta-flow", "local", swapped_tree, manifest)
    assert swapped_report.status == "blocked"
    assert any(item.rule == "R-EXCL-MODIFIED" for item in swapped_report.findings)
    misbound_baseline = replace(
        baseline,
        entries=tree.entries,
        tree_id=tree.compute_tree_id(),
        commit=tree.commit,
    )
    misbound_manifest = replace(manifest, baseline=misbound_baseline)
    assert not verified.is_current("meta-flow", "local", tree, misbound_manifest)
    misbound_report = CheckContract("meta-flow", "local", tree, misbound_manifest)
    assert misbound_report.status == "baseline_recheck"
    assert any(
        item.rule
        in {"R-BASELINE-TREE-ID-MISMATCH", "R-BASELINE-CANDIDATE-AS-BASELINE"}
        for item in misbound_report.findings
    )

    # 允许投影须有来源、版本、审阅和保留/恢复理由；类型/模式变化阻断。
    invalid_projection = (
        AllowedProjection(
            path_pattern="requirements/",
            scope="project",
            category="requirement",
            source="",
            version="1",
            reviewed=True,
            retention_reason="长期需求",
        ),
    )
    invalid_proj_manifest = replace(manifest, projections=invalid_projection)
    invalid_proj_report = CheckContract(
        "meta-flow", "local", tree, invalid_proj_manifest
    )
    assert invalid_proj_report.status == "blocked"
    assert any(item.rule == "R-PROJECTION-INVALID" for item in invalid_proj_report.findings)
    mode_changed_files = _base_files()
    mode_changed_files["requirements/REQ-001.md"] = TreeEntry(
        "requirements/REQ-001.md", REQ_EDIT, kind="file", mode="100755"
    )
    mode_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(mode_changed_files), manifest
    )
    assert mode_report.status == "blocked"
    assert any(
        item.rule == "R-TYPE-MODE" and item.path == "requirements/REQ-001.md"
        for item in mode_report.findings
    )
    outside_tree = make_candidate_tree({**_base_files(), "other/new.md": "# 不在清单\n"})
    outside_report = CheckContract("meta-flow", "local", outside_tree, manifest)
    assert outside_report.status == "blocked"
    assert any(
        item.rule == "R-NOT-ALLOWED" and item.path == "other/new.md"
        for item in outside_report.findings
    )
    declared_bad = make_candidate_tree(files, declared_tree_id="f" * 40)
    declared_report = CheckContract("meta-flow", "local", declared_bad, manifest)
    assert declared_report.status == "blocked"
    assert any(item.rule == "R-TARGET-TREE-ID" for item in declared_report.findings)

    # 证据可用性与可选归档失败：必要缺失阻断，纯归档失败不阻断本地门。
    evidence_manifest = replace(
        manifest,
        archive_available=False,
        evidence_refs=(
            EvidenceRef(
                "e-local-required",
                "sha256:1",
                location="local",
                available=False,
                required_for_gate=True,
                affected_gate="发布门",
                recovery="补齐本地原件后重核",
            ),
            EvidenceRef(
                "e-archive-gap",
                "sha256:2",
                location="archive",
                available=False,
                local_copy=True,
                required_for_gate=True,
                affected_gate="发布门",
                recovery="使用已核本地副本",
            ),
        ),
    )
    evidence_report = CheckContract("meta-flow", "archive", tree, evidence_manifest)
    assert evidence_report.status == "blocked"
    assert any(
        item.rule == "R-EVIDENCE-MISSING" and "e-local-required" in item.path
        for item in evidence_report.findings
    )
    assert any(
        gap["id"] == "e-archive-gap" and gap["blocking"] is False
        for gap in evidence_report.evidence_gaps
    )
    assert evidence_report.archive_gap is not None
    archive_only_manifest = replace(
        manifest,
        archive_available=False,
        evidence_refs=(
            EvidenceRef(
                "e-archive-only",
                "sha256:3",
                location="archive",
                available=False,
                required_for_gate=False,
                affected_gate="归档",
                recovery="稍后补归档并复核",
            ),
        ),
    )
    archive_only_report = CheckContract("meta-flow", "archive", tree, archive_only_manifest)
    assert archive_only_report.status == "allowed"
    assert any(gap["id"] == "e-archive-only" for gap in archive_only_report.evidence_gaps)


# -- N5: contract confidentiality -----------------------------------------
def test_contract_confidentiality():
    secret_files = {
        "old/test.diff": DIFF_CONTENT,
        "requirements/REQ-001.md": REQ_CONTENT,
        "docs/credentials.md": (
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n"
            "AWS_SECRET_ACCESS_KEY=mocksecretvalue123\n"
        ),
        "docs/cross.md": "project_id: other-project\n",
        "docs/private.md": "local path /home/alice/private/key.pem\n",
    }
    secret_values = (
        "AKIAIOSFODNN7EXAMPLE",
        "mocksecretvalue123",
        "other-project",
        "/home/alice/private/key.pem",
    )
    for project_kind in ("meta-flow", "production"):
        for mode in ("local", "archive"):
            manifest, _, _ = make_contract_manifest(
                project_kind=project_kind, baseline_files=secret_files
            )
            tree = make_candidate_tree(secret_files, project_kind=project_kind)
            report = CheckContract(project_kind, mode, tree, manifest)
            assert report.status == "blocked", (project_kind, mode)
            rules = {item.rule for item in report.confidential}
            assert {
                "R-CONF-CREDENTIAL",
                "R-CONF-CROSS-PROJECT",
                "R-CONF-PRIVATE-LOCATION",
            } <= rules
            payload = json.dumps(report.to_dict(), ensure_ascii=False)
            for value in secret_values:
                assert value not in payload
            credential_finding = next(
                item for item in report.findings if item.path == "docs/credentials.md"
            )
            assert credential_finding.verdict == "blocked"
            assert credential_finding.rule == "R-CONF-VIOLATION"
            assert all(item.detail for item in report.confidential)

    manifest, _, _ = make_contract_manifest()
    # 允许路径放入凭证：即便符合投影也阻断，不回显敏感值。
    cred_files = _base_files()
    cred_files["requirements/REQ-001.md"] = "AWS_SECRET_ACCESS_KEY=mocksecretvalue123\n"
    cred_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(cred_files), manifest
    )
    assert cred_report.status == "blocked"
    req_finding = next(
        item for item in cred_report.findings if item.path == "requirements/REQ-001.md"
    )
    assert req_finding.rule == "R-CONF-VIOLATION" and req_finding.verdict == "blocked"
    assert any(
        item.rule == "R-CONF-CREDENTIAL" and item.path == "requirements/REQ-001.md"
        for item in cred_report.confidential
    )
    assert "mocksecretvalue123" not in json.dumps(cred_report.to_dict(), ensure_ascii=False)

    # 跨项目数据（内容与路径）阻断且不回显。
    cross_files = _base_files()
    cross_files["docs/leak.md"] = "see projects/other-project/secret.md\n"
    cross_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(cross_files), manifest
    )
    assert cross_report.status == "blocked"
    assert any(item.rule == "R-CONF-CROSS-PROJECT" for item in cross_report.confidential)
    assert "other-project" not in json.dumps(cross_report.to_dict(), ensure_ascii=False)

    # 私有位置路径阻断。
    path_files = _base_files()
    path_files[".ssh/id_rsa"] = "placeholder-key-material\n"
    path_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(path_files), manifest
    )
    assert path_report.status == "blocked"
    assert any(
        item.rule == "R-CONF-PRIVATE-LOCATION" and item.pattern.startswith("private-dir")
        for item in path_report.confidential
    )

    # 敏感内容新增在排除件中也阻断，且报告不回显原值。
    log_files = _base_files()
    log_files["evidence/secret.log"] = LOG_CONTENT + "password=shouldnotleak123\n"
    log_report = CheckContract(
        "meta-flow", "local", make_candidate_tree(log_files), manifest
    )
    assert log_report.status == "blocked"
    assert any(
        item.rule == "R-CONF-CREDENTIAL" and item.path == "evidence/secret.log"
        for item in log_report.confidential
    )
    assert "shouldnotleak123" not in json.dumps(log_report.to_dict(), ensure_ascii=False)
    log_finding = next(
        item for item in log_report.findings if item.path == "evidence/secret.log"
    )
    assert log_finding.change == "added" and log_finding.verdict == "blocked"
    assert log_finding.rule == "R-CONF-VIOLATION"
