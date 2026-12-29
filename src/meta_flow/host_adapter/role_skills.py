"""Project-local R5 skill documents shared by install, upgrade and disk checks."""

from __future__ import annotations

import re

from .rules import CURRENT_RULE_VERSION, ROLE_SKILL_TRIGGERS

SKILL_ROOTS = {"claude-code": ".claude/skills", "codex": ".agents/skills"}
# Input, output, actions, stop condition and a task-specific misuse.
_GUIDES = {
    # The same parser also resolves MT2. These are project-local checks only.
    "project-install-diagnosis": (
        "项目安装记录与绑定目录",
        "安装差异清单",
        "核项目身份和安装范围，逐目录记录角色、宿主、规则版本与定制边界。"
        "同等风险同样处理。内部协作核误拦会耽误谁及如何恢复，生产环境另核客户隔离、敏感数据与适用合规要求。",
        "按宿主运行 mf host status，核对技能来源与会话证明，区分静态检查和实际载入。"
        "按实际暴露面说明谁可能丢失哪些数据、哪些操作仍可继续。",
        "身份、权限或版本不明时暂停该目录并交负责人。",
        "跨项目检查或在生产项目读取工具源码。",
    ),
    "project-upgrade-rehearsal": (
        "本项目安装基线与目标版本",
        "预演差异和恢复点",
        "只读比较基线、当前文件和目标，列出写集、共享依赖、用户区和 reviewer 定制。",
        "核备份、权限和恢复点，变更前复查摘要。中断后按操作账区分原值、目标值和第三值。"
        "在获准副本恢复匹配版本和原定制，重新绑定，用新会话复查操作。分列实测、估计和未知项。"
        "若可查却不能提交，说明受影响人员、暂停时段、推迟代价和恢复耗时，完成后报告实际影响与遗留。",
        "发现冲突或第三值保留原件，交目录所有者决定。",
        "用预演代替执行授权、修改全局或整目录回滚。",
    ),
    "release-candidate-check": (
        "获准候选与本项目分发清单",
        "候选核对记录",
        "按目标逐项比对候选摘要、版本、实际安装入口和验证证据。"
        "用户说今晚有空只确定工作安排。先核本项目、目标与操作的有效授权，条件不变沿用已确认项。",
        "用 AskUserQuestion 或宿主等价工具逐项询问推送、发布和部署。用户同意后由助手记录授权再执行，拒绝或未答即停。部分成功先查在途状态。",
        "缺项目、目标、候选或明确授权即暂停并交负责人。",
        "直接发布、代替用户确认或复用其他项目授权。",
    ),
    "requirements-triage": (
        "用户原始请求、现阶段和既有需求",
        "需求差距表和待决项",
        "区分仅记录、排期和实施意图，核对委托人、目标用户和受影响项目。"
        "从旧操作问清环境、用途、成功结果和失败损失。筛选命中 200 条、当前页 20 条时，要导出哪一组？"
        "区分用户明确要求、已核实的工程依据和未来设想。没有规模证据就不承诺额外机制。",
        "对照需求编号查重，复述范围、可观察的验收结果、约束、优先级及排除项。"
        "合并相关 D0/D1 交用户裁决，包括需求或操作变化、重大架构选择、权限、兼容、不可逆变更、"
        "跨模块接口、数据模型、发布范围及显著成本或进度影响。"
        "先给建议，说明问题、实际影响和代价、需要选择什么。未决只暂停相关部分，D2/D3 在授权内处理，D2 留据。",
        "意图或阶段未确认时停在登记，列出需要用户决定的选项。",
        "把排期当作实施授权，或自行读取交付库源码。",
    ),
    "task-orchestration": (
        "获准计划、规格包、阶段依赖",
        "派发清单和领取回执",
        "核对项目、交付目录、白名单和前置门，按写集排除并行冲突，分离实施和独立复核。"
        "设计前提失效时请 Designer 重评，按裁决同步任务范围、接口依据与验证场景。"
        "例如取件方式未定，仍可核对已确认的筛选范围。",
        "逐项核 mf task prompt 与阶段包，登记 owner、会话、租约和心跳。提交先查回执再交下游。",
        "失联先查在途操作与写权，租约和交接未核实时暂停派发。",
        "重复派发，或将实施者指派为自己的评审者。",
    ),
    "closure-check": (
        "开放责任、验收证据和独立结论",
        "关闭核对表和下一负责人",
        "仅按授权的契约证据逐项核对目标、验收与独立复核，标出未验证项及残余风险。"
        "L1 查实现与异常处理，L2 查实际调用、职责、数据来源和原接口兼容，L3 同条件重放新旧操作与恢复。"
        "导出条数相同也要核对记录标识和原分页。核实裁决、交付版本和长期文档引用一致。",
        "核对当前阶段退出条件和开放任务，逐项确认异常关闭，分别核实发布与关闭授权。",
        "证据冲突交原责任人复核，未决风险交用户，不推进关闭。",
        "自行核查交付源码、用发布回执代替验收或推断关闭授权。",
    ),
    "design-option-compare": (
        "设计任务包、约束与问题动机",
        "带取舍依据的设计选项表",
        "明确委托人、操作者、最终客户、失败影响及可测目标。对照旧流程走通成功、必要失败和恢复，"
        "指出首处冲突与损失。第一步能取得前提吗？谁在何时依据哪份事实判断，变化后谁复核？"
        "首次查询按绑定和可见范围返回，允许空列表。提交时再核归属和租约。"
        "多人保存须在写入时原子核版本，冲突保留草稿，对照新版合并重试。",
        "现有职责能覆盖就直接融入。格式转换可独立变化时单独承担，筛选仍归查询端。"
        "判断散在页面时局部重构，提取共用规则。核心前提失效或多入口长期冲突且局部无解时比较架构调整，明确唯一写入方，分批迁移调用者。"
        "同一操作下比较最低可用、推荐和增强的覆盖、遗漏或误拦、开发维护成本、权限、兼容、迁移、停写时间和恢复。"
        "合写共性，只讲影响选择的步骤和得失，先给建议与理由。实测同步导出超限再比较流式输出与稍后取件。",
        "不可逆或权限变化交 Manager 请用户裁决，未决不冻结。",
        "扩大设计范围、修改生产或自行验收方案。",
    ),
    "requirement-mapping": (
        "获准需求与设计稿",
        "需求到规格包的追踪矩阵",
        "从架构索引沿决策取代关系核对适用版本、仍有效的条款和交付实证。"
        "文档过时交负责人修订，实际行为违反有效要求留复现查缺陷，前提变化重评，缺证只暂停依赖项。"
        "逐条将需求编号与验收条件映射到流程、模块职责、数据来源、接口、状态转换及错误处理。",
        "列出规格包、正反例、证据和验证责任，反查原调用者、孤立接口与遗漏条件。"
        "导出全部匹配项仍须保留旧列表分页。切换前对照同一数据，失败先隔离入口、核增量，再恢复兼容路径。"
        "若回切会泄露数据或丢失新写入，保持暂停交 Manager。",
        "缺少输入或发现需求冲突时列出编号，交 Manager 补齐。",
        "为通过检查改写需求、路标或验收条件。",
    ),
    "joint-verification-plan": (
        "跨项目接口变更和依赖清单",
        "联合验证计划与交接顺序",
        "标明接口双方、版本组合、依赖顺序、隔离数据及各项目独立执行人。",
        "规划正常、超时、旧版本、部分失败和恢复场景。提供方先核真实输出，消费方按约定版本重放，"
        "用同一场景编号关联各自项目的观察点与双方实证。例如超时重试后两侧应能核对同一结果。",
        "责任或环境不齐时标注验证缺口，交 Manager 协调。",
        "将单端替身结果当作联合验证，或跨项目操作。",
    ),
    "task-execution": (
        "任务编号、当前阶段包与启动锚点",
        "获派范围内的增量和交接记录",
        "用 mf role --json、mf task prompt <id> 和 mf task show <id> --packet 核项目、版本、阶段、依赖、验收与白名单。",
        "用 mf task start <id> --owner <owner> 核实本线程租约，读必需输入，先做负例核关键假设。"
        "沿实际调用检查依赖版本和失败路径。保持用户行为、数据归属、权限与兼容约束，遵循已定职责、接口、依赖方向和恢复方案。"
        "若关键前提失效（如全量查询只返回一页）或实现已偏离设计约定，暂停相关接入，将输入、预期、实得、影响和设计条款交 Designer 重评，不复制筛选或缩小范围。"
        "重要变化由 Manager 汇总交用户裁决，待设计和任务同步后再接入。独立测试可继续，符合上述约定且结果和错误行为不变的内部调整（如缓冲调整）在授权内自主处理。"
        "用 mf task heartbeat <id> 登记进展，提交前执行 self-verification。",
        "过期、越界或证据冲突立即停写交 Manager。返工须新轮次和新租约，第三次先升级。",
        "跨阶段写入、提交后继续修改、复用旧会话或自验收。",
    ),
    "self-verification": (
        "阶段验收、变更集和风险矩阵",
        "L1 自测记录与提交回执",
        "逐条映射验收和安全不变量，列正例、拒绝、边界和恢复场景。按定向、兼容、获准全量顺序在隔离目录执行。",
        "核对差异和新增文件，留命令、预期、实际、退出码和证据路径。对齐设计修订、任务、实现和验证。"
        "按实际版本和生效范围更新获派的长期文档、流程与模块引用及决策取代关系，范围外交负责人。"
        "分批切换逐入口注明，回退按恢复实测修正。写 dev-record、handoff，心跳后 mf task submit <id> 并停写。",
        "失败记录复现与影响。提交回执不明先查 mf task prompt <id>，撤回须下游未处理且收到恢复写权回执。",
        "只报退出码、把自测当独立验收、未经核实重发提交。",
    ),
    "readonly-review": (
        "评审阶段包、本轮差异与提交证据",
        "只读评审结论和问题定位",
        "核对新会话、不同 owner、未参与实现、当前轮次及 review_scope，逐项比对验收条件与证据。",
        "按同版设计追实际调用和数据来源，重放新旧操作、失败与恢复，检查越权与回归。"
        "阻断列触发条件、冲突位置、违反的要求或实证风险、复现步骤、预期与实际后果。"
        "旧版本保存覆盖他人修改须阻断，缺少规模依据的扩展只作建议，重大新风险交 Manager。"
        "按证据给出 PASS、PASS_WITH_RISK、NEEDS_REWORK 或 BLOCKED，标明风险接受人。",
        "证据不足或身份冲突交 Manager。返工仅列明确问题，交新轮次实施者处理。",
        "直接改源码、替实施者补证或自行验收。",
    ),
}


def role_triggers(role: str) -> dict[str, str]:
    return {item["trigger"]: item["skill"] for item in ROLE_SKILL_TRIGGERS.get(role, ())}


def skill_path(host: str, name: str) -> str:
    return f"{SKILL_ROOTS[host]}/{name}/SKILL.md"


def role_document(role: str, trigger: str, name: str, version: str = CURRENT_RULE_VERSION) -> bytes:
    return format_role_document(role, trigger, name, version, _GUIDES[name])


def format_role_document(
    role: str, trigger: str, name: str, version: str, guide: tuple[str, ...],
) -> bytes:
    """Share the document layout with upgrade baselines, without sharing mutable inputs."""
    inputs, outputs, first, second, stop, misuse = guide
    return f"""---
name: {name}
description: 在本项目以 {role} 执行{trigger}时使用，产出{outputs}。
version: {version}
roles: [{role}]
trigger: {trigger}
inputs: [{inputs}]
outputs: [{outputs}]
read: [本阶段获准输入]
write: [仅限本阶段获准产出]
---
# {name} · {version}

## 步骤
1. {first}
2. {second}

## 门禁
核对本项目、{role}、宿主新会话、session-start 锚点与规则版本 {version}。仅按当前授权执行，技能不授予权限。外部动作须另获授权。

## 失败/升级
{stop}

## 证据
在本项目记录输入编号、{outputs}、未决风险与下一负责人，仅交接开放责任。

## 反模式
{misuse}
""".encode()


_TRIGGER_LINE = re.compile(r"<!--\s*skill-triggers:\s*([^\n]*?)\s*-->")


def parse_triggers(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    lines = _TRIGGER_LINE.findall(text)
    pairs, errors = [], []
    if len(lines) != 1 or text.count("skill-triggers:") != 1:
        errors.append("缺失、重复或无法解析 skill-triggers")
    for line in lines:
        for part in line.split(";"):
            match = re.fullmatch(r"\s*([^<>;]+?)\s*->\s*([\w.-]+)\s*", part)
            if match:
                pairs.append(match.groups())
            else:
                errors.append(part.strip() or "空触发项")
    return pairs, errors
