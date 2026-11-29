---
name: req-intake
roles: [manager]
trigger: 用户提出需求/口头描述/文档输入（P1/P4；P5 仅 bug）
inputs: [用户描述, 相关 MFP/BUG, 项目约束, 当前阶段/版本/分支]
outputs: [REQ 草案（source/priority/scope/acceptance）]
read: [requirements/, 当前 PLAN, ROADMAP]
write: [requirements/REQ-*.md, requirements/REQUIREMENTS.yaml]
budget: 按 manager 预算
---

# SKILL req-intake

> 适用角色: manager
> 触发: 用户提出需求
> 输出: REQ 草案（状态 proposed）

## 步骤

1. 先确认阶段与版本：P1 收本 R 需求；P4 只接小需求/MFP（backend 兼容）；P5 只修 bug，新需求/MFP 转下一 R，不进入当前 R。
2. 复述问题与用户结果，确认不是实现细节；记录 roadmap/version/branch 上下文。
3. `mf req add --title ... --acceptance ...` 记录来源、优先级、范围/非目标、验收（正常/异常/边界）；P5 时 `mf req add` 会被拒绝，记录延期目标 R{n+1}。
4. 关联 MFP/BUG/历史 REQ；标注未知项与小 WI 合并建议（同子项目/模块可合并 1 SP）。
5. 交 `req-triage` 评估；不直接承诺开发。

## 门禁

- 缺可验证验收 → 不进入 accepted（`mf req validate`）。
- 每条 REQ 至少一个 SPEC 或明确“直接开发”理由；不兼容变更进下一 R/新 V，不进 `x.y.z`。

## 失败/升级

- 需求语义不清 → D0 用户确认。
- 跨项目/架构影响 → D1 用户确认。
- 下一责任: manager（triage）。

## 证据

- REQ 文档、`mf req trace`、ledger `req.add`。

## 反模式

- 把实现方案当需求；不记录来源；口头承诺开发；在 P5 偷加需求。
