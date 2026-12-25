"""SP-10 release_r5 scenarios: S07 matrix, BUG-0044 distributions, F/N6/R6
local-double flows, Measure grouping and contract evidence/mode checks."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_release_r5_support import (
    BRANCH_REF,
    DIFF_CONTENT,
    EXEC_CONTENT,
    HOSTS,
    LOG_CONTENT,
    PNG_CONTENT,
    REQ_CONTENT,
    REQ_EDIT,
    ROLES,
    SHA_NEW,
    SHA_OLD,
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
    make_package_entry,
    make_run,
    make_state,
)

from meta_flow.release_r5 import (
    AllowedProjection,
    CandidateApproval,
    CheckCandidate,
    CheckContract,
    Cohort,
    EvidenceRef,
    Journal,
    Measure,
    Reconcile,
    TreeEntry,
    approval_valid,
)
from meta_flow.release_r5.authorize import Authorize
from meta_flow.release_r5.measure import ALL_METRICS

BRANCH_KEY = f"branch:{BRANCH_REF}"
TAG_KEY = f"tag:{TAG_REF}"


def _files() -> dict[str, object]:
    return {
        "old/test.diff": DIFF_CONTENT,
        "requirements/REQ-001.md": REQ_CONTENT,
    }


# -- S07 matrix: two project kinds x two modes ----------------------------
def test_s07_matrix_two_project_kinds_and_modes():
    excluded_injections = (
        ("evidence/report.md", "# 完整报告\n结论与过程\n"),
        ("logs/run.log", LOG_CONTENT),
        ("shots/a.png", PNG_CONTENT),
        (
            "changes.diff",
            "diff --git a/app.txt b/app.txt\n--- a/app.txt\n+++ b/app.txt\n"
            "@@ -1 +1 @@\n-a\n+b\n",
        ),
        ("handoff.md", "# 交接\n临时交接内容\n"),
        ("ops/ledger.yaml", EXEC_CONTENT),
    )
    secret_files = {
        "old/test.diff": DIFF_CONTENT,
        "requirements/REQ-001.md": REQ_CONTENT,
        "docs/credentials.md": "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n",
        "docs/cross.md": "project_id: other-project\n",
    }
    for project_kind in ("meta-flow", "production"):
        for mode in ("local", "archive"):
            manifest, baseline, _ = make_contract_manifest(project_kind=project_kind)

            # S07a：只改有效需求，旧测试差异原样保留。
            files_a = _files()
            files_a["requirements/REQ-001.md"] = REQ_EDIT
            tree_a = make_candidate_tree(files_a, project_kind=project_kind)
            report_a = CheckContract(project_kind, mode, tree_a, manifest)
            assert report_a.status == "allowed", (project_kind, mode)
            assert report_a.mode == mode
            assert report_a.project_kind == project_kind
            assert any(
                item.path == "old/test.diff"
                and item.rule == "R-EXCL-RETAINED"
                and item.verdict == "allowed"
                for item in report_a.findings
            )
            release_a = CheckContract(
                project_kind, mode, tree_a, manifest, stage="release"
            )
            assert release_a.status == "allowed"
            assert release_a.binding == report_a.binding
            assert release_a.stage == "release"

            # S07b：逐项注入新增过程材料、复制/改名与多提交混入。
            for path, content in excluded_injections:
                files_b = _files()
                files_b[path] = content
                report_b = CheckContract(
                    project_kind,
                    mode,
                    make_candidate_tree(files_b, project_kind=project_kind),
                    manifest,
                )
                assert report_b.status == "blocked", (path, project_kind, mode)
                assert any(
                    item.path == path
                    and item.change == "added"
                    and item.verdict == "blocked"
                    and item.rule == "R-EXCL-NEW"
                    for item in report_b.findings
                ), path
            files_copy = _files()
            files_copy["docs/renamed.txt"] = DIFF_CONTENT
            report_copy = CheckContract(
                project_kind,
                mode,
                make_candidate_tree(files_copy, project_kind=project_kind),
                manifest,
            )
            copied = next(
                item for item in report_copy.findings if item.path == "docs/renamed.txt"
            )
            assert copied.rule == "R-EXCL-RENAMED" and copied.verdict == "blocked"
            assert "old/test.diff" in copied.detail
            mixed_files = _files()
            mixed_files["evidence/run.log"] = LOG_CONTENT
            mixed_files["requirements/REQ-001.md"] = REQ_EDIT
            mixed_one = make_candidate_tree(mixed_files, project_kind=project_kind, commit="c" * 40)
            mixed_two_files = dict(mixed_files)
            mixed_two_files["requirements/REQ-001.md"] = "# REQ-001\n末次只改正文\n"
            mixed_two = make_candidate_tree(
                mixed_two_files, project_kind=project_kind, commit="d" * 40
            )
            assert CheckContract(project_kind, mode, mixed_one, manifest).status == "blocked"
            mixed_two_report = CheckContract(project_kind, mode, mixed_two, manifest)
            assert mixed_two_report.status == "blocked"
            assert any(
                item.path == "evidence/run.log" and item.rule == "R-EXCL-NEW"
                for item in mixed_two_report.findings
            )

            # S07c：同路径一字节内容、类型、模式变化逐次拒绝。
            mutations = (
                ("content", {**_files(), "old/test.diff": DIFF_CONTENT + " "}),
                (
                    "type",
                    {
                        **_files(),
                        "old/test.diff": TreeEntry(
                            "old/test.diff", "docs/target", kind="symlink", mode="120000"
                        ),
                    },
                ),
                (
                    "mode",
                    {
                        **_files(),
                        "old/test.diff": TreeEntry(
                            "old/test.diff", DIFF_CONTENT, kind="file", mode="100755"
                        ),
                    },
                ),
            )
            for change_part, mutated in mutations:
                report_c = CheckContract(
                    project_kind,
                    mode,
                    make_candidate_tree(mutated, project_kind=project_kind),
                    manifest,
                )
                assert report_c.status == "blocked"
                finding = next(
                    item for item in report_c.findings if item.path == "old/test.diff"
                )
                assert finding.rule == "R-EXCL-MODIFIED"
                assert change_part in finding.detail
                assert finding.baseline_mode == "100644"

            # S07d：基线存量含模拟凭证或跨项目内容，候选原样保留仍拒绝且不回显。
            secret_manifest, _, _ = make_contract_manifest(
                project_kind=project_kind, baseline_files=secret_files
            )
            secret_tree = make_candidate_tree(secret_files, project_kind=project_kind)
            report_d = CheckContract(project_kind, mode, secret_tree, secret_manifest)
            assert report_d.status == "blocked"
            payload = json.dumps(report_d.to_dict(), ensure_ascii=False)
            assert "AKIAIOSFODNN7EXAMPLE" not in payload
            assert "other-project" not in payload
            assert {
                "R-CONF-CREDENTIAL",
                "R-CONF-CROSS-PROJECT",
            } <= {item.rule for item in report_d.confidential}
            assert all(
                item.verdict == "blocked"
                for item in report_d.findings
                if item.path in {"docs/credentials.md", "docs/cross.md"}
            )

            # S07e：候选变化与基线错绑使旧报告失效。
            assert report_a.is_current(project_kind, mode, tree_a, manifest)
            swapped_files = dict(files_a)
            swapped_files["old/test.diff"] = DIFF_CONTENT + " "
            swapped_tree = make_candidate_tree(
                swapped_files, project_kind=project_kind, commit="e" * 40
            )
            assert not report_a.is_current(project_kind, mode, swapped_tree, manifest)
            swapped_report = CheckContract(project_kind, mode, swapped_tree, manifest)
            assert swapped_report.status == "blocked"
            assert any(item.rule == "R-EXCL-MODIFIED" for item in swapped_report.findings)
            misbound = replace(
                manifest,
                baseline=replace(baseline, commit=swapped_tree.commit),
            )
            assert not report_a.is_current(project_kind, mode, swapped_tree, misbound)
            misbound_report = CheckContract(project_kind, mode, swapped_tree, misbound)
            assert misbound_report.status == "baseline_recheck"


# -- BUG-0044 distribution differences ------------------------------------
def test_bug0044_distribution_variants():
    manifest = make_manifest()
    package = default_package()
    base_candidate = make_candidate(manifest, package)
    base_report = CheckCandidate(base_candidate, manifest, mode="package")
    assert base_report.status == "pass"
    assert set(base_report.entry_status) == {
        f"{host}/{role}" for host in HOSTS for role in ROLES
    }

    def check_mutated(host: str, role: str, **changes):
        entries = list(package)
        index = next(
            i for i, entry in enumerate(entries)
            if entry.host == host and entry.role == role
        )
        entries[index] = replace(entries[index], **changes)
        candidate = make_candidate(manifest, tuple(entries))
        return CheckCandidate(candidate, manifest, mode="package")

    # 单端漏规则
    entries = list(package)
    index = next(
        i for i, entry in enumerate(entries)
        if entry.host == "claude-code" and entry.role == "manager"
    )
    original = entries[index]
    entries[index] = replace(
        original,
        rule_ids=tuple(rid for rid in original.rule_ids if rid != "M3"),
        rules=tuple(rule for rule in original.rules if rule.rule_id != "M3"),
    )
    missing = CheckCandidate(make_candidate(manifest, tuple(entries)), manifest, mode="package")
    finding = next(f for f in missing.findings if f.kind == "missing_rule")
    assert (finding.role, finding.host, finding.file, finding.rule_id) == (
        "manager",
        "claude-code",
        original.file,
        "M3",
    )

    # 旧内嵌副本（版本头未变但副本过期）
    old_copy = check_mutated(
        "codex",
        "worker",
        package_copy=render_old_copy("worker", "codex"),
    )
    assert old_copy.status == "deny"
    assert any(
        f.kind == "copy_mismatch" and f.role == "worker" and f.host == "codex"
        for f in old_copy.findings
    )

    # 父级授宽 / 额外权限
    widened = check_mutated(
        "claude-code",
        "worker",
        permissions=make_package_entry("claude-code", "worker").permissions
        + ("global:write", "subproject:all"),
    )
    assert widened.status == "deny"
    extra = [f for f in widened.findings if f.kind == "extra_permission"]
    assert {f.actual for f in extra} == {"global:write", "subproject:all"}
    assert all(f.role == "worker" and f.host == "claude-code" for f in extra)

    # 角色串用（把 manager 规则发给 designer）
    manager_entry = make_package_entry("codex", "manager")
    mixed_role = check_mutated(
        "codex",
        "designer",
        rule_ids=manager_entry.rule_ids,
        rules=manager_entry.rules,
    )
    assert mixed_role.status == "deny"
    assert any(
        f.kind == "extra_rule" and f.role == "designer" and f.host == "codex"
        for f in mixed_role.findings
    )

    # 目录/项目错绑与文件路径错绑
    wrong_file = check_mutated("claude-code", "designer", file="wrong/AGENTS.md")
    assert wrong_file.status == "deny"
    assert any(f.kind == "file_mismatch" for f in wrong_file.findings)
    wrong_project = make_candidate(manifest, package, project="other-project")
    wrong_project_report = CheckCandidate(wrong_project, manifest, mode="package")
    assert wrong_project_report.status == "deny"
    assert any(f.kind == "project_mismatch" for f in wrong_project_report.findings)

    # 无效技能引用（managed_boundary 指向失效技能）与定制覆盖（修改规则正文）
    broken_skill = make_package_entry(
        "claude-code", "designer", rules=replace_first_rule(("managed_boundary", "skill:missing"))
    )
    broken_entries = list(package)
    idx = next(
        i for i, entry in enumerate(broken_entries)
        if entry.host == "claude-code" and entry.role == "designer"
    )
    broken_entries[idx] = broken_skill
    skill_report = CheckCandidate(
        make_candidate(manifest, tuple(broken_entries)), manifest, mode="package"
    )
    assert skill_report.status == "deny"
    skill_finding = next(
        f for f in skill_report.findings if f.kind == "rule_attribute_diff"
    )
    assert skill_finding.role == "designer" and skill_finding.host == "claude-code"
    assert skill_finding.field == "managed_boundary"
    assert "skill:missing" in (skill_finding.actual or "")

    customized = check_mutated(
        "codex",
        "maintainer",
        rules=replace_first_rule(("trigger", "custom-override-trigger")),
        rendered_text=make_package_entry("codex", "maintainer").rendered_text
        + "\ncustom override",
    )
    assert customized.status == "deny"
    custom_finding = next(
        f for f in customized.findings if f.kind == "rule_attribute_diff"
    )
    assert custom_finding.role == "maintainer" and custom_finding.host == "codex"
    assert any(f.kind == "render_mismatch" for f in customized.findings)

    # 能力缺失（缺少权威权限）
    no_capability = check_mutated(
        "claude-code",
        "maintainer",
        permissions=tuple(p for p in make_package_entry("claude-code", "maintainer").permissions if p != "install:manage"),
    )
    assert no_capability.status == "deny"
    assert any(
        f.kind == "missing_permission" and f.expected == "install:manage"
        for f in no_capability.findings
    )

    # 清单缺一个宿主/角色条目 -> 清单不完整并阻断
    partial_entries = tuple(
        entry for entry in manifest.entries
        if not (entry.host == "codex" and entry.role == "worker")
    )
    partial_manifest = make_manifest(entries=partial_entries)
    partial_candidate = make_candidate(partial_manifest, package)
    partial_report = CheckCandidate(partial_candidate, partial_manifest, mode="package")
    assert partial_report.status == "deny"
    assert any(f.kind == "manifest_incomplete" for f in partial_report.findings)

    # 修复后按新候选重验通过，旧批准失效。
    approval = CandidateApproval(
        candidate_id=base_candidate.binding.candidate_id(),
        report_fingerprint=base_report.fingerprint,
    )
    assert approval_valid(approval, base_candidate, base_report)
    fixed_candidate = make_candidate(manifest, package, commit="f" * 40)
    fixed_report = CheckCandidate(fixed_candidate, manifest, mode="package")
    assert fixed_report.status == "pass"
    assert not approval_valid(approval, fixed_candidate, fixed_report)


def render_old_copy(role: str, host: str) -> str:
    return f"# {role} · {host} · v1.4.0\n旧版过期副本内容\n"


def replace_first_rule(change: tuple[str, str]) -> tuple:
    from meta_flow.release_r5 import RuleCopy

    rules = list(
        make_package_entry("claude-code", "designer").rules
        if change[0] == "managed_boundary" and change[1] == "skill:missing"
        else make_package_entry("codex", "maintainer").rules
    )
    field_name, value = change
    rules[0] = RuleCopy(
        rule_id=rules[0].rule_id,
        trigger=value if field_name == "trigger" else rules[0].trigger,
        refusal=rules[0].refusal,
        managed_boundary=value if field_name == "managed_boundary" else rules[0].managed_boundary,
    )
    return tuple(rules)


# -- candidate change revalidation + F/N6/R6 local flows -------------------
def test_candidate_change_revalidation_and_freeze_binding():
    manifest = make_manifest()
    package = default_package()
    c1 = make_candidate(manifest, package, commit="a" * 40, build_inputs="build-1")
    report_c1 = CheckCandidate(c1, manifest, mode="package")
    assert report_c1.status == "pass"
    approval_c1 = CandidateApproval(
        candidate_id=c1.binding.candidate_id(),
        report_fingerprint=report_c1.fingerprint,
    )
    assert approval_valid(approval_c1, c1, report_c1)

    # 换候选（换提交即使产物名相同）必须复验，旧批准失效。
    c2 = make_candidate(
        manifest,
        package,
        commit="b" * 40,
        build_inputs="build-2",
        declared_id=c1.declared_candidate_id,
    )
    drift = CheckCandidate(c2, manifest, mode="package")
    assert drift.status == "deny"
    assert any(f.kind == "identity_drift" for f in drift.findings)
    c2_fixed = make_candidate(
        manifest, package, commit="b" * 40, build_inputs="build-2"
    )
    report_c2 = CheckCandidate(c2_fixed, manifest, mode="package")
    assert report_c2.status == "pass"
    assert report_c2.candidate_id != report_c1.candidate_id
    assert report_c2.fingerprint != report_c1.fingerprint
    assert not approval_valid(approval_c1, c2_fixed, report_c2)
    approval_c2 = CandidateApproval(
        candidate_id=report_c2.candidate_id,
        report_fingerprint=report_c2.fingerprint,
    )
    assert approval_valid(approval_c2, c2_fixed, report_c2)

    # Authorize 冻结/候选绑定：旧候选授权在 c2 下被拒，新候选授权通过。
    state_c2 = make_state(
        candidate_id=report_c2.candidate_id,
        frozen_candidate_id=report_c2.candidate_id,
        verification_evidence="verify-c2",
    )
    old_auth = Authorize(
        make_auth_request(candidate_id=report_c1.candidate_id),
        make_grant(candidate_id=report_c1.candidate_id),
        state_c2,
    )
    assert not old_auth.allowed
    assert "CANDIDATE_CHANGED" in {reason.code for reason in old_auth.reasons}
    new_request = make_auth_request(candidate_id=report_c2.candidate_id)
    new_grant = make_grant(candidate_id=report_c2.candidate_id)
    new_auth = Authorize(new_request, new_grant, state_c2)
    assert new_auth.allowed

    # 缺冻结/缺证仍拒绝（冻结与证据门不因换候选放宽）。
    unfrozen = Authorize(
        new_request, new_grant, replace(state_c2, frozen_candidate_id=None)
    )
    assert not unfrozen.allowed
    assert "FREEZE_MISSING" in {reason.code for reason in unfrozen.reasons}
    unverified = Authorize(
        new_request, new_grant, replace(state_c2, verification_valid=False)
    )
    assert not unverified.allowed
    assert "EVIDENCE_MISSING" in {reason.code for reason in unverified.reasons}


def test_release_flow_f_n6_r6_local_doubles(tmp_path):
    manifest = make_manifest()
    package = default_package()
    candidate = make_candidate(manifest, package)
    report = CheckCandidate(candidate, manifest, mode="package")
    assert report.status == "pass"
    auth = allowed_auth()

    # 未授权操作不执行。
    denied_decision = Authorize(make_auth_request(), None, make_state())
    denied_port = LocalRefPort(atomic=True)
    denied = Reconcile(denied_port, Journal(tmp_path / "denied.json")).run(
        "op-denied", denied_decision
    )
    assert denied.status == "denied"
    assert "AUTH_MISSING" in {reason.code for reason in denied.reasons}
    assert denied_port.calls == []

    # 原子模式失败无部分更新 -> not_applied；无重试许可不重试。
    fail_port = LocalRefPort(atomic=True, script=["reject"])
    fail_journal = Journal(tmp_path / "f-fail.json")
    failed = Reconcile(fail_port, fail_journal).run("op-fail", auth)
    assert failed.status == "not_applied"
    assert fail_port.refs[BRANCH_REF] == SHA_OLD
    assert fail_port.refs[TAG_REF] is None
    assert len(fail_port.calls) == 1
    blocked_retry = Reconcile(fail_port, Journal(tmp_path / "f-fail.json")).run(
        "op-fail", auth
    )
    assert blocked_retry.status == "not_applied"
    assert "RETRY_NOT_AUTHORIZED" in {reason.code for reason in blocked_retry.reasons}
    assert len(fail_port.calls) == 1
    retry_auth = allowed_auth(permit_retry=True)
    resumed = Reconcile(fail_port, Journal(tmp_path / "f-fail.json")).run(
        "op-fail", retry_auth
    )
    assert resumed.status == "complete" and resumed.mode == "atomic"
    assert fail_port.refs[BRANCH_REF] == SHA_NEW
    assert fail_port.refs[TAG_REF] == SHA_TAG
    assert len(fail_port.calls) == 2

    # 分支成功标签失败：partial，保留分支回执，断线后只补标签。
    partial_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    partial_journal_path = tmp_path / "f-partial.json"
    partial = Reconcile(partial_port, Journal(partial_journal_path)).run("op-partial", auth)
    assert partial.status == "partial" and partial.overall_complete is False
    branch_receipt = partial.raw_receipts[BRANCH_KEY]
    assert branch_receipt is not None and partial.raw_receipts[TAG_KEY] is None
    reloaded_port = LocalRefPort(refs=partial_port.refs, atomic=False)
    resumed_partial = Reconcile(reloaded_port, Journal(partial_journal_path)).run(
        "op-partial", auth
    )
    assert resumed_partial.status == "complete"
    assert resumed_partial.overall_complete is True
    assert resumed_partial.raw_receipts[BRANCH_KEY] == branch_receipt
    assert [call[0] for call in reloaded_port.calls] == ["tag"]

    # 回执中断：权威核实后完成，不重复执行。
    loss_port = LocalRefPort(atomic=True, script=["lost_after_apply"])
    loss_journal_path = tmp_path / "f-loss.json"
    lost = Reconcile(loss_port, Journal(loss_journal_path)).run("op-loss", auth)
    assert lost.status == "complete" and lost.verified_after_loss is True
    assert len(loss_port.calls) == 1
    replay = Reconcile(loss_port, Journal(loss_journal_path)).run("op-loss", auth)
    assert replay.replayed is True and len(loss_port.calls) == 1

    # 候选改变使旧授权失效，必须对 c2 重新验证并取新授权。
    c2 = make_candidate(manifest, package, commit="c" * 40)
    report_c2 = CheckCandidate(c2, manifest, mode="package")
    assert report_c2.status == "pass"
    state_c2 = make_state(
        candidate_id=report_c2.candidate_id,
        frozen_candidate_id=report_c2.candidate_id,
        verification_evidence="verify-c2",
    )
    stale_port = LocalRefPort(atomic=True)
    stale = Reconcile(stale_port, Journal(tmp_path / "stale.json")).run(
        "op-stale", auth, current_candidate_id=report_c2.candidate_id
    )
    assert stale.status == "denied"
    assert "CANDIDATE_CHANGED" in {reason.code for reason in stale.reasons}
    assert stale_port.calls == []
    c2_auth = Authorize(
        make_auth_request(candidate_id=report_c2.candidate_id),
        make_grant(candidate_id=report_c2.candidate_id),
        state_c2,
    )
    assert c2_auth.allowed
    fresh_port = LocalRefPort(atomic=True)
    fresh = Reconcile(fresh_port, Journal(tmp_path / "c2.json")).run(
        "op-c2", c2_auth, current_candidate_id=report_c2.candidate_id
    )
    assert fresh.status == "complete"
    assert [call[0] for call in fresh_port.calls] == ["atomic"]

    # R6 对照：已发布/部分成功/未发布事实分开，其他动作未完成整体仍未完成。
    other_port = LocalRefPort(
        atomic=True, other_steps={"package": "pending", "manifest": "complete"}
    )
    other = Reconcile(other_port, Journal(tmp_path / "r6-other.json")).run(
        "op-other", auth
    )
    assert other.overall_complete is False
    assert other.status == "incomplete"
    assert other.steps == {BRANCH_KEY: "target", TAG_KEY: "target"}
    assert other.other_steps["package"] == "pending"

    unknown_port = LocalRefPort(refs=partial_port.refs, atomic=False)
    unknown_port.observe_unavailable = True
    unknown = Reconcile(unknown_port, Journal(partial_journal_path)).run(
        "op-partial-check", auth
    )
    # 新 opId 观察不可用 -> unknown，不执行、不误报成功。
    assert unknown.status == "unknown" and unknown.overall_complete is False
    assert unknown_port.calls == []


def test_r6_release_facts_unpublished_partial_published_unknown(tmp_path):
    """R6 release side: keep real facts, do not fabricate success on unknown."""
    auth = allowed_auth()
    unpublished_port = LocalRefPort(atomic=True, script=["reject"])
    unpublished = Reconcile(
        unpublished_port, Journal(tmp_path / "r6-unpublished.json")
    ).run("r6-unpublished", auth)
    assert unpublished.status == "not_applied"
    assert unpublished.overall_complete is False
    assert unpublished_port.refs[BRANCH_REF] == SHA_OLD
    assert unpublished_port.refs[TAG_REF] is None

    partial_journal_path = tmp_path / "r6-partial.json"
    partial_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    partial = Reconcile(partial_port, Journal(partial_journal_path)).run(
        "r6-partial", auth
    )
    assert partial.status == "partial" and partial.overall_complete is False
    assert partial.raw_receipts[BRANCH_KEY] is not None
    assert partial_port.refs[BRANCH_REF] == SHA_NEW
    assert partial_port.refs[TAG_REF] is None

    # 查询不可用：未知发布结果阻断，不误报成功、不覆盖/盲重试。
    unknown_port = LocalRefPort(refs=partial_port.refs, atomic=False)
    unknown_port.observe_unavailable = True
    unknown = Reconcile(unknown_port, Journal(partial_journal_path)).run(
        "r6-partial", auth
    )
    assert unknown.status == "unknown" and unknown.overall_complete is False
    assert unknown_port.calls == []
    assert unknown_port.refs[BRANCH_REF] == SHA_NEW
    assert unknown_port.refs[TAG_REF] is None

    # 恢复观察后只补缺步，已发布事实与分支原回执保留。
    resume_port = LocalRefPort(refs=partial_port.refs, atomic=False)
    published = Reconcile(resume_port, Journal(partial_journal_path)).run(
        "r6-partial", auth
    )
    assert published.status == "complete" and published.overall_complete is True
    assert published.raw_receipts[BRANCH_KEY] == partial.raw_receipts[BRANCH_KEY]
    assert [call[0] for call in resume_port.calls] == ["tag"]
    assert resume_port.refs[BRANCH_REF] == SHA_NEW
    assert resume_port.refs[TAG_REF] == SHA_TAG

    # 引用已达但其他发布动作未完成：整体仍未完成，阶段关闭不改变事实。
    closed_port = LocalRefPort(
        atomic=True, other_steps={"package": "missing", "manifest": "complete"}
    )
    closed = Reconcile(closed_port, Journal(tmp_path / "r6-closed.json")).run(
        "r6-closed", auth
    )
    assert closed.status == "incomplete"
    assert closed.overall_complete is False
    assert closed.other_steps == {"package": "missing", "manifest": "complete"}


# -- Measure ---------------------------------------------------------------
def test_measure_grouped_missing_blank():
    run = make_run()
    report = Measure(run, Cohort())
    assert len(report.groups) == 2
    group_a = report.group(host="claude-code")
    group_b = report.group(host="codex")
    assert group_a is not None and group_b is not None
    assert group_a.sessions == 2 and group_b.sessions == 1
    assert group_a.metrics["prep"].median == 15.0
    assert group_a.metrics["prep"].complete is True
    assert group_a.metrics["rework_rounds"].median == 2.0
    assert group_a.metrics["wall_clock"].median == 100.0
    assert group_a.metrics["wall_clock"].missing == 1
    assert group_a.metrics["first_error_stage"].distribution == {"implement": 1}
    assert group_a.metrics["first_error_stage"].missing == 1
    assert group_a.metrics["interrupt_types"].distribution == {
        "permission": 2,
        "network": 1,
    }
    assert group_a.sampling.sampled == 7
    assert group_a.sampling.required == 10
    assert group_a.sampling.coverage == pytest.approx(0.7)
    assert group_a.sampling.missing_samples == 0
    assert group_a.false_reject.legal_attempts == 30
    assert group_a.false_reject.false_rejects == 3
    assert group_a.false_reject.false_reject_rate == pytest.approx(0.1)
    assert group_a.false_reject.illegal_allowed == 1
    assert group_a.false_reject.missing == {}
    assert "prep" not in group_a.unmeasured

    # 缺数留空：全缺组各项为 None，不填 0，不剔除样本。
    assert group_b.metrics["prep"].median is None
    assert group_b.metrics["prep"].missing == 1
    assert group_b.metrics["prep"].total == 1
    assert group_b.metrics["rework_rounds"].median is None
    assert group_b.metrics["first_error_stage"].distribution == {}
    assert group_b.metrics["first_error_stage"].median is None
    assert set(ALL_METRICS) <= set(group_b.unmeasured)
    assert "sampling_coverage" in group_b.unmeasured
    assert group_b.sampling.sampled is None
    assert group_b.sampling.required is None
    assert group_b.sampling.coverage is None
    assert group_b.sampling.missing_samples == 1
    assert group_b.false_reject.legal_attempts is None
    assert group_b.false_reject.false_rejects is None
    assert group_b.false_reject.false_reject_rate is None
    assert group_b.false_reject.illegal_allowed is None
    assert group_b.false_reject.missing == {
        "legal_attempts": 1,
        "false_rejects": 1,
        "illegal_allowed": 1,
    }

    # 过滤与维度子集。
    filtered = Measure(run, Cohort(filters={"host": "claude-code"}))
    assert [group.key["host"] for group in filtered.groups] == ["claude-code"]
    codex_only = Measure(run, Cohort(filters={"host": "codex"}))
    assert len(codex_only.groups) == 1
    by_increment = Measure(run, Cohort(dimensions=("increment",)))
    assert len(by_increment.groups) == 1
    assert by_increment.groups[0].sessions == 3
    assert by_increment.groups[0].metrics["prep"].median == 15.0
    assert by_increment.groups[0].sampling.coverage is None
    assert by_increment.groups[0].sampling.missing_samples == 1

    # 历史基线：可比较求差，缺项/缺数标 not_comparable，不零填。
    compared = Measure(
        run,
        Cohort(
            baseline={
                "prep": 10.0,
                "rework_rounds": None,
                "sampling_coverage": 0.5,
                "false_reject_rate": 0.2,
                "first_error_stage": None,
            }
        ),
    )
    group_a_cmp = compared.group(host="claude-code")
    assert group_a_cmp is not None
    assert group_a_cmp.comparisons["prep"]["status"] == "compared"
    assert group_a_cmp.comparisons["prep"]["delta"] == pytest.approx(5.0)
    assert group_a_cmp.comparisons["rework_rounds"]["status"] == "not_comparable"
    assert group_a_cmp.comparisons["sampling_coverage"]["delta"] == pytest.approx(0.2)
    assert group_a_cmp.comparisons["false_reject_rate"]["delta"] == pytest.approx(-0.1)
    assert group_a_cmp.comparisons["first_error_stage"]["status"] == "not_comparable"
    assert group_a_cmp.comparisons["wall_clock"]["status"] == "not_comparable"
    group_b_cmp = compared.group(host="codex")
    assert group_b_cmp is not None
    assert group_b_cmp.comparisons["prep"]["status"] == "not_comparable"
    assert group_b_cmp.comparisons["prep"]["delta"] is None
    assert Measure(run, Cohort()).groups[0].comparisons == {}

    with pytest.raises(ValueError):
        Measure(run, Cohort(dimensions=("unknown",)))
    with pytest.raises(ValueError):
        Measure(run, Cohort(filters={"unknown": "x"}))


# -- contract kinds/modes/evidence/empty -----------------------------------
def test_contract_project_kinds_modes_and_evidence():
    for project_kind in ("meta-flow", "production"):
        # 新建空库用空树：首次合法新增在两类项目和两种模式均允许。
        manifest, _, _ = make_contract_manifest(
            project_kind=project_kind, baseline_kwargs={"empty": True}
        )
        tree = make_candidate_tree(
            {"requirements/REQ-001.md": REQ_CONTENT}, project_kind=project_kind
        )
        for mode in ("local", "archive"):
            report = CheckContract(project_kind, mode, tree, manifest)
            assert report.status == "allowed", (project_kind, mode)
            assert report.baseline["empty"] is True
            assert report.baseline["tree_id"] == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
            dict_report = report.to_dict()
            assert dict_report["project_kind"] == project_kind
            assert dict_report["mode"] == mode
            assert dict_report["summary"]["allowed"] >= 1

        # 允许自己项目路径与 project_id，不误判跨项目。
        manifest, _, _ = make_contract_manifest(project_kind=project_kind)
        project, _repo = (("proj-a", "proj-a-contract") if project_kind == "production" else ("meta-flow", "meta-flow-contract"))
        own_files = {
            "old/test.diff": DIFF_CONTENT,
            "requirements/REQ-001.md": REQ_CONTENT,
            "docs/own.md": f"project_id: {project}\n见 projects/{project}/docs/index.md\n",
        }
        own_report = CheckContract(
            project_kind,
            "local",
            make_candidate_tree(own_files, project_kind=project_kind),
            manifest,
        )
        assert own_report.status == "allowed"
        assert own_report.confidential == ()

        # 其他项目路径仍阻断。
        other_files = {
            "old/test.diff": DIFF_CONTENT,
            "requirements/REQ-001.md": REQ_CONTENT,
            "docs/other.md": "见 projects/other-project/docs/index.md\n",
        }
        other_report = CheckContract(
            project_kind,
            "local",
            make_candidate_tree(other_files, project_kind=project_kind),
            manifest,
        )
        assert other_report.status == "blocked"
        assert any(item.rule == "R-CONF-CROSS-PROJECT" for item in other_report.confidential)

    manifest, _, _ = make_contract_manifest()
    files = _files()
    files["requirements/REQ-001.md"] = REQ_EDIT
    tree = make_candidate_tree(files)
    assert CheckContract("meta-contract", "local", tree, manifest).status == "allowed"
    assert CheckContract("production-contract", "local", tree, manifest).status == "baseline_recheck"

    invalid_kind = CheckContract("unknown-kind", "local", tree, manifest)
    assert invalid_kind.status == "blocked"
    assert any(item.rule == "R-PROJECT-KIND" for item in invalid_kind.findings)
    invalid_mode = CheckContract("meta-flow", "s3", tree, manifest)
    assert invalid_mode.status == "blocked"
    assert any(item.rule == "R-MODE" for item in invalid_mode.findings)
    invalid_stage = CheckContract("meta-flow", "local", tree, manifest, stage="draft")
    assert invalid_stage.status == "blocked"
    assert any(item.rule == "R-STAGE" for item in invalid_stage.findings)

    invalid_path_tree = make_candidate_tree({**_files(), "../escape.md": "# x\n"})
    invalid_path_report = CheckContract("meta-flow", "local", invalid_path_tree, manifest)
    assert invalid_path_report.status == "blocked"
    assert any(item.rule == "R-PATH-INVALID" for item in invalid_path_report.findings)

    # 投影缺来源/版本/审阅/保留或恢复理由/项目错配 -> 逐项阻断。
    bad_projections = (
        AllowedProjection("requirements/", "project", "requirement", "", "1", True, retention_reason="x"),
        AllowedProjection("requirements/", "project", "requirement", "REQ", "", True, retention_reason="x"),
        AllowedProjection("requirements/", "project", "requirement", "REQ", "1", False, retention_reason="x"),
        AllowedProjection("requirements/", "project", "requirement", "REQ", "1", True),
        AllowedProjection(
            "requirements/", "project", "requirement", "REQ", "1", True,
            retention_reason="x", project="other-project",
        ),
    )
    for projection in bad_projections:
        bad_manifest = replace(manifest, projections=(projection,))
        bad_report = CheckContract("meta-flow", "local", tree, bad_manifest)
        assert bad_report.status == "blocked"
        assert any(item.rule == "R-PROJECTION-INVALID" for item in bad_report.findings)

    # 纯远程归档失败不影响本地可核实门；必要归档证据无本地副本时阻断。
    archive_gap_manifest = replace(manifest, archive_available=False)
    archive_gap_report = CheckContract("meta-flow", "archive", tree, archive_gap_manifest)
    assert archive_gap_report.status == "allowed"
    assert archive_gap_report.archive_gap is not None
    required_archive_manifest = replace(
        manifest,
        archive_available=False,
        evidence_refs=(
            EvidenceRef(
                "e-required-archive",
                "sha256:9",
                location="archive",
                available=False,
                local_copy=False,
                required_for_gate=True,
                affected_gate="发布门",
                recovery="恢复归档读取或由用户提供匹配原件后重核",
            ),
        ),
    )
    required_archive_report = CheckContract(
        "meta-flow", "archive", tree, required_archive_manifest
    )
    assert required_archive_report.status == "blocked"
    assert any(
        item.rule == "R-EVIDENCE-MISSING" and "e-required-archive" in item.path
        for item in required_archive_report.findings
    )
    note_gap_manifest = replace(
        manifest,
        evidence_refs=(
            EvidenceRef(
                "e-note-local",
                "sha256:10",
                location="local",
                available=False,
                required_for_gate=False,
                affected_gate="归档",
                recovery="稍后补齐",
            ),
        ),
    )
    note_gap_report = CheckContract("meta-flow", "local", tree, note_gap_manifest)
    assert note_gap_report.status == "allowed"
    assert any(gap["id"] == "e-note-local" for gap in note_gap_report.evidence_gaps)
    restore_manifest = replace(
        manifest,
        evidence_refs=(
            EvidenceRef(
                "e-restore-required",
                "sha256:11",
                location="archive",
                available=False,
                local_copy=False,
                same_digest_restore=True,
                required_for_gate=True,
                affected_gate="发布门",
                recovery="先换已核副本或同摘要恢复；否则新建证据并独立复验",
            ),
        ),
    )
    restore_report = CheckContract("meta-flow", "local", tree, restore_manifest)
    assert restore_report.status == "blocked"
    blocker = next(
        item
        for item in restore_report.evidence_blockers
        if item["id"] == "e-restore-required"
    )
    assert blocker["digest"] == "sha256:11"
    assert blocker["restore_available"] is True
    assert "同摘要恢复" in blocker["recovery"]
