"""Versioned distribution manifests, baselines and proven upgrade paths.

Only the versions listed in ``UPGRADE_PATHS`` have proven conversion steps.
There is deliberately no dependency on 1.4.0 between 1.3.7/1.3.8 and 1.5.0.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any

from meta_flow.host_adapter.artifacts import (
    INSTALL_SKILLS,
    InstallArtifact,
    InstallFile,
    anchor_document,
    codex_hooks_document,
    install_candidate_digest,
    install_yaml_document,
    managed_entry_text,
    render_install_artifact,
    settings_document,
    skill_document,
)
from meta_flow.host_adapter.role_skills import format_role_document, skill_path

from .digest import digest_bytes, object_digest
from .models import (
    BINDING,
    MANAGED,
    SHARED,
    TARGET_VERSION,
    FileSpec,
)

ROLES = ("manager", "designer", "worker", "maintainer")
HOSTS = ("claude-code", "codex", "both")
PROJECT_KINDS = ("meta-flow", "production")

UPGRADE_PATHS: dict[str, tuple[str, ...]] = {
    "fresh": (TARGET_VERSION,),
    "1.3.7": ("1.3.7", "1.3.8", TARGET_VERSION),
    "1.3.8": ("1.3.8", TARGET_VERSION),
    "1.5.0": ("1.5.0", TARGET_VERSION),
    "1.5.1": ("1.5.1", TARGET_VERSION),
    TARGET_VERSION: (TARGET_VERSION,),
}

MIGRATION_ONLY_VERSIONS = {"1.2.0", "1.2.9", "1.3.0", "1.3.1"}

SHARED_FILES: dict[str, tuple[tuple[str, str], ...]] = {
    "core-skill": (("skills/core/SKILL.md", "skill"),),
    "common-rules": (("templates/common-rules.md", "template"),),
}

SKILLS = INSTALL_SKILLS

# Frozen authoring inputs shared by the 1.5.0 and 1.5.1 registry entries
# (ba78e9b, before the 1.5.2 guidance change). Never read these from an
# installed project or derive them by removing phrases from current rules.
_OLD_COMMON = (
    "从绑定目录启动独立会话，核对项目、目录、角色、宿主会话和 session-start 锚点。"
    "只做当前授权动作。按下列触发条件读取匹配项目与版本的技能，"
    "缺规则、能力或身份冲突时暂停相关动作并交负责人。"
    "技能、角色名和旧会话不能授予权限。证据按项目留存，交接仅含开放责任，"
    "外部动作须另有明确授权。"
)

_OLD_RULES: dict[str, tuple[tuple[str, str], ...]] = {
    "manager": (
        (
            "M1",
            "确认项目、用户意图和当前阶段。验收时只查获准的契约与证据。"
            "禁止读写子项目源码，源码核查或修复交给对应子项目的获派 Worker。"
            "禁止同会话切换角色。仅记录就登记并停止，要求排期只排计划，"
            "明确实施且各门满足才派发。",
        ),
        (
            "M2",
            "目标与计划触发需求梳理，派发触发任务编排，收尾触发关闭核对。"
            "登记请求、实际领取、心跳与提交回执，失联先查权利和在途，禁止重复派发。",
        ),
        (
            "M3",
            "禁止自审。独立复核须由未参与产出的不同 owner 在新会话中执行，"
            "任一条件不满足即停止并转交。按 P1–P6 及获准的提前退出路径管理。"
            "待验证明列缺口，独立复核后按证据验收。只展示开放任务，"
            "异常关闭逐项取用户确认，路标可从当前阶段结束。",
        ),
        (
            "M4",
            "交付目标、差距、证据、待决和下一负责人。D2 留据，D0/D1 集中交用户，"
            "发布与关闭各自取授权。外部动作先用 AskUserQuestion 或宿主等价工具询问，"
            "同意后由助手记录 dialog 授权再执行，拒绝或未答即停。",
        ),
    ),
    "designer": (
        (
            "D1",
            "先核任务包和阶段范围，说明委托人、操作者、最终客户、问题动机与下游失败影响。"
            "仅写获派设计区和任务记录。",
        ),
        (
            "D2",
            "设计触发方案比较，规格触发需求映射，跨项目变化触发联合验证规划。"
            "列最低可用、推荐、增强的代价、迁移、停写和恢复。",
        ),
        (
            "D3",
            "逐项关联需求、模块、接口、规格包、证据和验证边界。"
            "缺输入报阻塞，不改生产、需求、路标或验收标准，不自审自验。",
        ),
        (
            "D4",
            "交 Manager 设计稿、风险和下一责任。不可逆、权限或兼容变化经 Manager 交用户，"
            "未决不冻结。",
        ),
    ),
    "worker": (
        (
            "W1",
            "仅领本项目本阶段任务，核权限、租约和必要只读输入，按白名单实现，"
            "保持心跳，自测留证。独立评审须不同 owner 和新会话，只读出具结论。",
        ),
        (
            "W2",
            "领取触发任务执行，提交前触发验证，评审触发只读复核。提交后停写，"
            "仅下游尚未处理时可申请撤回，收到恢复写权回执才继续。",
        ),
        (
            "W3",
            "评审返工按明确问题、新轮次和新租约整改。第三次返工先升级 Manager。"
            "越界、旧会话或证据冲突停写，禁止另扩范围。",
        ),
        (
            "W4",
            "交付变更摘要、自测、范围、遗留和提交回执给下一责任人。"
            "未核实提交先查结果，不自行验收或重发。",
        ),
    ),
    "maintainer": (
        (
            "MT1",
            "核实项目类型和维护绑定。身份未定仅初始化，重新绑定后才维护。"
            "工具项目按授权维护工具源码、公共模板及全局改进包。",
        ),
        (
            "MT2",
            "生产项目仅诊断和维护本项目安装、升级及改进分片，"
            "禁止跨项目、写工具源码或全局。盘点触发诊断，升级触发预演与恢复，"
            "候选触发分发核对。",
        ),
        (
            "MT3",
            "保护定制和 reviewer，冲突按目录暂停。推送、发布、部署各核项目、目标、候选"
            "和用户明确授权，缺项拒绝，部分成功先核回执。"
            "用 AskUserQuestion 或宿主等价工具询问，同意后由助手记录 dialog 授权再执行，拒绝或未答即停。",
        ),
        (
            "MT4",
            "交项目负责人来源、影响、差异、恢复点和实际结果。外部反馈先取授权，"
            "工具修复交工具项目，其他项目独立决定升级。",
        ),
    ),
}

_OLD_GUIDES = {
    # The same parser also resolves MT2. These are project-local checks only.
    "project-install-diagnosis": (
        "项目安装记录与绑定目录",
        "安装差异清单",
        "核项目身份和安装范围，逐目录记录角色、宿主、规则版本与定制边界。",
        "按宿主运行 mf host status，核对技能来源与会话证明，区分静态检查和实际载入。",
        "身份、权限或版本不明时暂停该目录并交负责人。",
        "跨项目检查或在生产项目读取工具源码。",
    ),
    "project-upgrade-rehearsal": (
        "本项目安装基线与目标版本",
        "预演差异和恢复点",
        "只读比较基线、当前文件和目标，列出写集、共享依赖、用户区和 reviewer 定制。",
        "核备份、权限和恢复点，变更前复查摘要。中断后按操作账区分原值、目标值和第三值。",
        "发现冲突或第三值保留原件，交目录所有者决定。",
        "用预演代替执行授权、修改全局或整目录回滚。",
    ),
    "release-candidate-check": (
        "获准候选与本项目分发清单",
        "候选核对记录",
        "按目标逐项比对候选摘要、版本、实际安装入口和验证证据。",
        "用 AskUserQuestion 或宿主等价工具逐项询问推送、发布和部署。用户同意后由助手记录授权再执行，拒绝或未答即停。部分成功先查在途状态。",
        "缺项目、目标、候选或明确授权即暂停并交负责人。",
        "直接发布、代替用户确认或复用其他项目授权。",
    ),
    "requirements-triage": (
        "用户原始请求、现阶段和既有需求",
        "需求差距表和待决项",
        "区分仅记录、排期和实施意图，核对委托人、目标用户和受影响项目。",
        "对照需求编号查重，列出可观察的验收结果、约束、优先级及排除项。将 D0/D1 集中交用户，D2 留据。",
        "意图或阶段未确认时停在登记，列出需要用户决定的选项。",
        "把排期当作实施授权，或自行读取交付库源码。",
    ),
    "task-orchestration": (
        "获准计划、规格包、阶段依赖",
        "派发清单和领取回执",
        "核对项目、交付目录、白名单和前置门，按写集排除并行冲突，分离实施和独立复核。",
        "逐项核 mf task prompt 与阶段包，登记 owner、会话、租约和心跳。提交先查回执再交下游。",
        "失联先查在途操作与写权，租约和交接未核实时暂停派发。",
        "重复派发，或将实施者指派为自己的评审者。",
    ),
    "closure-check": (
        "开放责任、验收证据和独立结论",
        "关闭核对表和下一负责人",
        "仅按授权的契约证据逐项核对目标、验收与独立复核，标出未验证项及残余风险。",
        "核对当前阶段退出条件和开放任务，逐项确认异常关闭，分别核实发布与关闭授权。",
        "证据冲突交原责任人复核，未决风险交用户，不推进关闭。",
        "自行核查交付源码、用发布回执代替验收或推断关闭授权。",
    ),
    "design-option-compare": (
        "设计任务包、约束与问题动机",
        "带取舍依据的设计选项表",
        "明确委托人、操作者、最终客户、失败影响及可测目标。",
        "用同一组指标比较最低可用、推荐和增强方案的成本、权限、兼容性、迁移停写时间和恢复路径。",
        "不可逆或权限变化交 Manager 请用户裁决，未决不冻结。",
        "扩大设计范围、修改生产或自行验收方案。",
    ),
    "requirement-mapping": (
        "获准需求与设计稿",
        "需求到规格包的追踪矩阵",
        "逐条提取需求编号与验收条件，映射到模块、接口、状态转换及错误处理。",
        "为每条映射列出规格包、正反例、所需证据和验证责任，反查孤立接口与遗漏条件。",
        "缺少输入或发现需求冲突时列出编号，交 Manager 补齐。",
        "为通过检查改写需求、路标或验收条件。",
    ),
    "joint-verification-plan": (
        "跨项目接口变更和依赖清单",
        "联合验证计划与交接顺序",
        "标明接口双方、版本组合、依赖顺序、隔离数据及各项目独立执行人。",
        "规划正常、超时、旧版本、部分失败和恢复场景，列明各侧观察点、关联编号与证据归属。",
        "责任或环境不齐时标注验证缺口，交 Manager 协调。",
        "将单端替身结果当作联合验证，或跨项目操作。",
    ),
    "task-execution": (
        "任务编号、当前阶段包与启动锚点",
        "获派范围内的增量和交接记录",
        "用 mf role --json、mf task prompt <id> 和 mf task show <id> --packet 核项目、版本、阶段、依赖、验收与白名单。",
        "用 mf task start <id> --owner <owner> 核实本线程租约，读必需输入，先做负例再实施。用 mf task heartbeat <id> 登记进展，提交前执行 self-verification。",
        "过期、越界或证据冲突立即停写交 Manager。返工须新轮次和新租约，第三次先升级。",
        "跨阶段写入、提交后继续修改、复用旧会话或自验收。",
    ),
    "self-verification": (
        "阶段验收、变更集和风险矩阵",
        "L1 自测记录与提交回执",
        "逐条映射验收和安全不变量，列正例、拒绝、边界和恢复场景。按定向、兼容、获准全量顺序在隔离目录执行。",
        "核对差异和新增文件，留命令、预期、实际、退出码和证据路径。写 dev-record、handoff，心跳后 mf task submit <id> 并停写。",
        "失败记录复现与影响。提交回执不明先查 mf task prompt <id>，撤回须下游未处理且收到恢复写权回执。",
        "只报退出码、把自测当独立验收、未经核实重发提交。",
    ),
    "readonly-review": (
        "评审阶段包、本轮差异与提交证据",
        "只读评审结论和问题定位",
        "核对新会话、不同 owner、未参与实现、当前轮次及 review_scope，逐项比对验收条件与证据。",
        "检查越权、失败路径和回归，记录位置、复现条件与影响。按证据给出 PASS、PASS_WITH_RISK、NEEDS_REWORK 或 BLOCKED，标明风险接受人。",
        "证据不足或身份冲突交 Manager。返工仅列明确问题，交新轮次实施者处理。",
        "直接改源码、替实施者补证或自行验收。",
    ),
}


def _version_header(version: str, role: str) -> str:
    return (
        f"# Meta Flow {role} 角色规则\n\n"
        f"> rule-version: {version}\n"
        f"> role: {role}\n\n"
        "## 职责\n\n"
        f"- 规则版本 {version}：按角色边界执行，不越权、不扩散。\n"
        "- 记录决策、证据和下一责任人。\n"
    )


def _sectioned_document(title: str, version: str, body: str) -> bytes:
    del version
    text = (
        f"# {title}\n\n"
        "<!-- mf:managed:start id=body -->\n"
        f"{body.rstrip()}\n"
        "<!-- mf:managed:end id=body -->\n"
        "<!-- mf:user:start id=custom -->\n"
        "## 用户自定义区域\n"
        "\n"
        "（升级保留此区域内容）\n"
        "<!-- mf:user:end id=custom -->\n"
    )
    return text.encode("utf-8")


def _entry_doc(version: str, role: str) -> bytes:
    body = (
        f"<!-- rule-version: {version} -->\n"
        f"入口规则版本 {version}。\n"
        f"当前角色：{role}。\n"
        "具体职责见同角色统一规则正文。\n"
    )
    return _sectioned_document(f"Meta Flow 项目入口（{role}）", version, body)


def _role_rule(version: str, role: str, host: str) -> bytes:
    header = f"宿主：{host}。\n角色规则版本 {version}。\n"
    return _sectioned_document(f"Meta Flow 角色（{role}）", version,
                               header + _version_header(version, role))


def _codex_entry(version: str, role: str) -> bytes:
    if version == "1.3.7":
        old = (
            "# Legacy Codex entry\n"
            "version: 1.3.7\n"
            f"role: {role}\n"
        )
        return old.encode("utf-8")
    body = (
        f"<!-- rule-version: {version} -->\n"
        f"当前角色：{role}。\n"
        f"Codex 薄适配入口，版本 {version}。\n"
        "规则正文同源于统一角色规则。\n"
    )
    return _sectioned_document(f"Meta Flow Codex 入口（{role}）", version, body)


def _settings_json(version: str, role: str) -> bytes:
    # Legacy baselines keep the real selection-chain shape (agent + hooks)
    # without inventing permission grants; the 1.5.0 artifact supersedes it.
    return settings_document(role, version)


def _historical_payload(artifact: InstallArtifact, *, dialog: bool = True) -> tuple[str, list[InstallFile]]:
    """Keep host framing and permissions, restore the published paragraphs and steps."""
    if not artifact.ok or artifact.rule_version not in {"1.5.0", "1.5.1"}:
        raise ValueError("Expected a validated 1.5.0 or 1.5.1 distribution")
    role = artifact.role
    body = "\n\n".join([_OLD_COMMON, *(text for _, text in _OLD_RULES[role])])
    if not dialog:
        suffix = "用 AskUserQuestion 或宿主等价工具询问，同意后由助手记录 dialog 授权再执行，拒绝或未答即停。"
        body = body.replace(("外部动作先" if role == "manager" else "") + suffix, "")
    source = hashlib.sha256(body.encode()).hexdigest()
    skills = {
        skill_path(host, trigger["skill"]): trigger
        for trigger in artifact.skill_triggers
        for host in ("claude-code", "codex")
    }
    files = []
    for item in artifact.files:
        if item.kind == "anchor":
            continue
        if item.kind in {"entry_doc", "role_rule"}:
            inner, _, complete = managed_entry_text(item.text)
            if not complete or not inner or "\n\n" not in inner:
                raise ValueError(f"Missing managed role entry: {item.path}")
            head, current = inner.split("\n\n", 1)
            marker = "body_digest=" + hashlib.sha256(current.encode()).hexdigest()
            if item.text.count(marker) != 1:
                raise ValueError(f"Inconsistent managed role digest: {item.path}")
            text = item.text.replace(inner, head + "\n\n" + body, 1)
            item = replace(item, content=text.replace(marker, "body_digest=" + source, 1).encode())
        elif item.path in skills:
            trigger = skills[item.path]
            name = trigger["skill"]
            content = format_role_document(
                role, trigger["trigger"], name, artifact.rule_version, _OLD_GUIDES[name],
            )
            item = replace(item, content=content)
        files.append(item)
    return source, files


def _historical_anchors(
    artifact: InstallArtifact, source: str, files: list[InstallFile],
) -> list[InstallFile]:
    """Recompute both receipts only after applying the selected historical policy."""
    version = artifact.rule_version
    digest = install_candidate_digest(
        version, artifact.role, artifact.host, artifact.project_kind, artifact.project_id, source, files,
    )
    fields = dict(
        version=version, role=artifact.role, host=artifact.host, project_id=artifact.project_id,
        rule_version=version, rule_source_digest=source, artifact_digest=digest,
    )
    contents = {
        ".meta-flow/install.yaml": install_yaml_document(project_kind=artifact.project_kind, **fields),
        f".meta-flow/anchors/{artifact.role}.json": anchor_document(**fields),
    }
    return [
        replace(item, content=contents[item.path]) for item in artifact.files if item.kind == "anchor"
    ]


def policy_baselines(role: str, host: str, kind: str, project_id: str):
    """The tagged distribution predates the two local 1.5.0 policy revisions."""
    args = role, host, kind, project_id
    yield before_agent_policy(*args, dialog=False, released=True)
    for dialog in (False, True):
        yield before_agent_policy(*args, dialog=dialog)


def before_agent_policy(
    role: str, host: str, kind: str, project_id: str, *, dialog: bool, released: bool = False,
):
    """Rebuild exact 1.5.0 inputs. Never infer a baseline from local edits."""
    version = "1.5.0"
    artifact = render_install_artifact(version, role, host, kind, project_id)
    source, payload = _historical_payload(artifact, dialog=dialog)

    def previous(item):
        content = item.content
        if released and item.kind == "hooks":
            content = historical_hooks_json(version)
        if released and item.kind == "role_rule":
            content = content.split(b"\n---\n\n", 1)[1]
        if item.kind == "settings":
            content = content.replace(b"|^Agent$|^Task$", b"")
        if not dialog and item.path.endswith("/release-candidate-check/SKILL.md"):
            content = content.replace(
                "用 AskUserQuestion 或宿主等价工具逐项询问推送、发布和部署。用户同意后由助手记录授权再执行，拒绝或未答即停。".encode(),
                "逐项核推送、发布和部署授权，仅记录可核实回执。".encode(),
            )
        return replace(item, content=content)

    shared = {f".claude/skills/{name}/SKILL.md" for name, *_ in INSTALL_SKILLS}
    files = [
        previous(item) for item in payload
        if not released or item.kind != "skill" or item.path in shared
    ]
    files.extend(_historical_anchors(artifact, source, files))
    return {item.path: item.content for item in files}


def preserve_entry_user_bytes(previous: bytes, current: bytes, target: bytes) -> bytes | None:
    """Handle a user body without a trailing newline. Verify both outer regions."""
    from ..install_r5 import USER_END, USER_START

    def split(data):
        start, end = USER_START.encode(), USER_END.encode()
        if data.count(start) != 1 or data.count(end) != 1 or data.index(end) < data.index(start):
            return None
        left = data.index(start) + len(start)
        right = data.index(end)
        return data[:left], data[left:right], data[right:]

    old, local, new = map(split, (previous, current, target))
    if not old or not local or not new or old[::2] != local[::2]:
        return None
    return new[0] + local[1] + new[2]


def historical_codex_baseline(
    role: str, host: str, project_kind: str, project_id: str,
) -> dict[str, bytes]:
    """Recover the pre-fix 1.5.0 host files and their exact anchor digests."""
    version = "1.5.0"
    artifact = render_install_artifact(version, role, host, project_kind, project_id)
    source, payload = _historical_payload(artifact)
    old_hooks = historical_hooks_json(version)
    files = [
        replace(item, content=old_hooks) if item.kind == "hooks"
        else replace(item, content=item.content.split(b"\n---\n\n", 1)[1])
        if item.kind == "role_rule" else item
        for item in payload
    ]
    return {
        **{item.path: item.content for item in files if item.kind in {"hooks", "role_rule"}},
        **{item.path: item.content for item in _historical_anchors(artifact, source, files)},
    }


def historical_hooks_json(version: str) -> bytes:
    """Reproduce pre-fix bytes for baseline comparisons only."""
    payload = json.loads(codex_hooks_document(version))
    payload["version"] = version
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()


def _install_yaml(
    version: str, role: str, host: str, project_kind: str, project_id: str
) -> bytes:
    schema = {"1.3.7": 1, "1.3.8": 2, "1.5.0": 3}.get(version, 0)
    lines = [
        f"version: {version}",
        f"project_id: {project_id}",
        f"project_kind: {project_kind}",
        f"project_type: {project_kind}",
        f"role: {role}",
        f"host: {host}",
        "install_scope: subproject",
        f"schema: {schema}",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _skill_doc(name: str, description: str, version: str) -> bytes:
    return skill_document(name, description, version)


def _anchor_json(version: str, role: str, host: str, project_id: str) -> bytes:
    payload = {
        "role": role,
        "host": host,
        "project_id": project_id,
        "version": version,
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


@dataclass
class ManifestRegistry:
    """Built-in versioned distributions and their proven conversion paths."""

    version: str = TARGET_VERSION

    def resolve_target(self, target_digest: str) -> str | None:
        if target_digest == self.target_digest(self.version):
            return self.version
        return None

    def upgrade_path(self, from_version: str | None) -> tuple[str, ...] | None:
        key = "fresh" if from_version is None else from_version
        return UPGRADE_PATHS.get(key)

    def known_baseline(self, version: str | None) -> bool:
        if version is None or version == "fresh":
            return True
        return version in UPGRADE_PATHS and version != "fresh" and version != self.version

    def _artifact_manifest(
        self,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        artifact = render_install_artifact(
            self.version,
            role,
            host,
            project_kind,
            project_id,
        )
        if not artifact.ok:
            denial = artifact.deny
            reason = denial.reason if denial is not None else artifact.status
            message = denial.message if denial is not None else "HostAdapter artifact denied"
            raise ValueError(f"HostAdapter install artifact denied: {reason}: {message}")
        files = artifact.files
        if self.version in {"1.5.0", "1.5.1"}:
            source, payload = _historical_payload(artifact)
            files = (*payload, *_historical_anchors(artifact, source, payload))
        return {
            item.path: FileSpec(
                item.path,
                item.kind,
                item.policy,
                item.content,
                item.mode,
                version=self.version,
            )
            for item in files
        }

    def target_manifest(
        self,
        version: str,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        if version in {"1.5.0", "1.5.1"}:
            return ManifestRegistry(version)._artifact_manifest(role, host, project_kind, project_id)
        if version == TARGET_VERSION:
            return self._artifact_manifest(role, host, project_kind, project_id)
        files: dict[str, FileSpec] = {}
        if host == "claude-code":
            hosts: tuple[str, ...] = ("claude-code",)
        elif host == "codex":
            hosts = ("codex",)
        else:
            hosts = ("claude-code", "codex")

        for current_host in hosts:
            if current_host == "claude-code":
                files["CLAUDE.md"] = FileSpec(
                    "CLAUDE.md", "entry_doc", MANAGED,
                    _entry_doc(version, role), 0o644, version=version,
                )
                files[f".claude/agents/{role}.md"] = FileSpec(
                    f".claude/agents/{role}.md", "role_rule", MANAGED,
                    _role_rule(version, role, "claude-code"), 0o644, version=version,
                )
                files[".claude/settings.json"] = FileSpec(
                    ".claude/settings.json", "settings", MANAGED,
                    _settings_json(version, role), 0o644, version=version,
                )
            elif current_host == "codex":
                files["AGENTS.md"] = FileSpec(
                    "AGENTS.md", "entry_doc", MANAGED,
                    _codex_entry(version, role), 0o644, version=version,
                )
                if not (version == "1.3.7"):
                    files[".codex/hooks.json"] = FileSpec(
                        ".codex/hooks.json", "hooks", MANAGED,
                        historical_hooks_json(version), 0o644, version=version,
                    )

        files[".meta-flow/install.yaml"] = FileSpec(
            ".meta-flow/install.yaml", "anchor", MANAGED,
            _install_yaml(version, role, host, project_kind, project_id),
            0o644, version=version,
        )
        files[f".meta-flow/anchors/{role}.json"] = FileSpec(
            f".meta-flow/anchors/{role}.json", "anchor", MANAGED,
            _anchor_json(version, role, host, project_id), 0o644, version=version,
        )
        for name, description, policy, kind in SKILLS:
            path = f".claude/skills/{name}/SKILL.md"
            files[path] = FileSpec(
                path, kind, policy, _skill_doc(name, description, version),
                0o644, version=version,
            )
        return files

    def baseline_manifest(
        self,
        version: str | None,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        if version is None or version == "fresh":
            return {}
        return self.target_manifest(version, role, host, project_kind, project_id)

    def shared_manifest(self, version: str) -> dict[str, list[FileSpec]]:
        result: dict[str, list[FileSpec]] = {}
        for shared_id, entries in SHARED_FILES.items():
            specs: list[FileSpec] = []
            for rel_path, kind in entries:
                if kind == "skill":
                    content = _skill_doc(shared_id, "共享核心技能", version)
                else:
                    content = _sectioned_document(
                        "共享项目规则", version, f"共享规则版本 {version}。\n"
                    )
                specs.append(
                    FileSpec(
                        rel_path, kind, SHARED, content, 0o644,
                        shared_id=shared_id, version=version,
                    )
                )
            result[shared_id] = specs
        return result

    def shared_file_digests(self, version: str) -> dict[str, dict[str, str]]:
        return {
            shared_id: {spec.path: spec.digest for spec in specs}
            for shared_id, specs in self.shared_manifest(version).items()
        }

    def _distribution_identity(self, version: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"version": version, "roles": {}}
        for role in ROLES:
            role_payload: dict[str, Any] = {}
            for host in HOSTS:
                host_payload: dict[str, Any] = {}
                for project_kind in PROJECT_KINDS:
                    resolved_host = host
                    files = self.target_manifest(
                        version, role, resolved_host, project_kind, "project"
                    )
                    host_payload[project_kind] = {
                        path: spec.identity() for path, spec in sorted(files.items())
                    }
                role_payload[host] = host_payload
            payload["roles"][role] = role_payload
        payload["shared"] = {
            shared_id: [spec.identity() for spec in specs]
            for shared_id, specs in sorted(self.shared_manifest(version).items())
        }
        return payload

    def target_digest(self, version: str = TARGET_VERSION) -> str:
        return object_digest(self._distribution_identity(version))

    def step_digest(
        self,
        version: str | None,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
        path: str,
    ) -> str | None:
        if version is None or version == "fresh":
            return None
        manifest = self.baseline_manifest(version, role, host, project_kind, project_id)
        spec = manifest.get(path)
        return spec.digest if spec else None


def builtin_registry() -> ManifestRegistry:
    return ManifestRegistry()


def binding_policy_spec() -> str:
    return BINDING


def content_digest(text: str) -> str:
    return digest_bytes(text.encode("utf-8"))
