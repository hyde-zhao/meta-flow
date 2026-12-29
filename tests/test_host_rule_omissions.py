"""BUG-0049: identical omissions on both hosts must fail the obligation audit."""

import pytest

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULES,
    audit_candidate_rules,
    render,
)

HOSTS = ("codex", "claude-code")
RULE_IDS = {
    "designer": ("G", "D1", "D2", "D3", "D4"),
    "maintainer": ("G", "MT1", "MT2", "MT3", "MT4"),
}
OPTIONS = "列最低可用、推荐、增强的代价、迁移、停写和恢复。"
HANDOFF = "交项目负责人来源、影响、差异、恢复点和实际结果。"
SCOPE = "禁止跨项目、写工具源码或全局。"


@pytest.fixture(params=["meta-flow", "production"])
def project_kind(request):
    return request.param


def _render_rules(role, project_kind):
    candidates = {}
    for host in HOSTS:
        rendered = render(CURRENT_RULE_VERSION, role, host, project_kind)
        assert rendered.ok, rendered.deny
        assert rendered.rule_ids == RULE_IDS[role]
        rules = {key: ROLE_RULES[role][key] for key in rendered.rule_ids}
        assert all(body in rendered.entry for body in rules.values())
        candidates[host] = rules
    return candidates


@pytest.mark.parametrize(
    "role,rule,original,omitted,remaining,distraction,criterion",
    [
        pytest.param(
            "designer",
            "D2",
            OPTIONS,
            "代价",
            "列最低可用、推荐、增强的迁移、停写和恢复。",
            ("G", "说明建议和代价"),
            "D2-options-and-recovery",
            id="options-cost",
        ),
        pytest.param(
            "designer",
            "D2",
            OPTIONS,
            "恢复",
            "列最低可用、推荐、增强的代价、迁移、停写。",
            ("D2", "必要失败和恢复路径"),
            "D2-options-and-recovery",
            id="options-recovery",
        ),
        pytest.param(
            "maintainer",
            "MT4",
            HANDOFF,
            "影响",
            "交项目负责人来源、差异、恢复点和实际结果。",
            ("G", "影响选择的未决问题"),
            "MT4-report-and-upstream",
            id="handoff-impact",
        ),
        pytest.param(
            "designer",
            "D2",
            OPTIONS,
            "停写",
            "列最低可用、推荐、增强的代价、迁移和恢复。",
            None,
            "D2-options-and-recovery",
            id="control-stop-writing",
        ),
        pytest.param(
            "maintainer",
            "MT2",
            SCOPE,
            "禁止跨项目",
            "禁止写工具源码或全局。",
            None,
            "MT2-production-scope",
            id="control-cross-project",
        ),
    ],
)
def test_shared_omission(
    project_kind, role, rule, original, omitted, remaining, distraction, criterion
):
    candidates = _render_rules(role, project_kind)
    for rules in candidates.values():
        assert rules[rule].count(original) == 1
        assert omitted in original and omitted not in remaining
        rules[rule] = rules[rule].replace(original, remaining)
        assert original not in rules[rule] and remaining in rules[rule]
        if distraction:
            other_rule, phrase = distraction
            assert omitted in phrase and phrase in rules[other_rule]
    assert candidates["codex"] == candidates["claude-code"]

    audit = audit_candidate_rules(role, candidates, project_kind=project_kind)
    assert audit["blocked"]
    for host in HOSTS:
        assert audit["manifest"][host]["rule_set_complete"]
    assert sorted(
        (f["host"], f["code"], f["rule_id"], f["criterion"]) for f in audit["findings"]
    ) == sorted((host, "OBLIGATION_MISSING", rule, criterion) for host in HOSTS)


@pytest.mark.parametrize("role", ["designer", "maintainer"])
def test_complete_rules_pass(project_kind, role):
    candidates = _render_rules(role, project_kind)
    audit = audit_candidate_rules(role, candidates, project_kind=project_kind)
    assert not audit["blocked"]
    assert audit["findings"] == []
