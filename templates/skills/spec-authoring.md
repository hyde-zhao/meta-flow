---
name: spec-authoring
roles: [designer]
trigger: 设计输出规格（SPEC）并拆规格包（SP）
inputs: [REQ/MFP, DTP required outputs, 模块/接口设计, 验收场景]
outputs: [SPEC, DP front matter, SPM（spec_packages）, SP, 验收场景]
read: ["architecture/", "requirements/", "specs/", "roadmap/R{n}/phases/P2/"]
write: ["specs/", "roadmap/R{n}/phases/P2/specs/", "roadmap/R{n}/phases/P2/design/", "roadmap/R{n}/phases/P4/design/"]
budget: 按任务包
---

# SKILL spec-authoring

> 适用角色: designer
> 触发: 为 REQ/MFP 编写 SPEC 并拆规格包
> 输出: SPEC + DP/SPM/SP + 可测试场景

## 步骤

1. 从 REQ/MFP 验收场景推导可测试需求（Given-When-Then）；非目标写清；不写验证计划/测试命令。
2. SPEC 结构：背景/范围、非目标、可测试需求、接口/数据契约、验收场景、E2E/追踪、非功能、依赖/开放问题、
   追踪（WI→SPEC→SP→IT→VR→RELEASE）。
3. 写 DP front matter（canonical）：`id/title/type/status/owner/roadmap/phase/task/pipeline: WIDP/
   requirements/mfps/related_changes/specs/subprojects/spec_packages/spec_acceptance/manager_verdict`；
   不使用 `related_reqs/related_specs`。
4. 写 `spec_packages`（SPM）：每个 SP 含 `id/subproject/modules/work_items/specs/interfaces/acceptance/
   dependencies/status/tasks/verify`；`work_items` 必须在 `requirements+mfps` 声明。
5. SP 规则：id `^SP-[0-9]{2,}$` 且 R 内唯一；一 SP 一子项目；多子项目拆多 SP；同子项目/模块小 WI
   合并 1 SP；未 accepted 不派发 IT；1 SP = 1 IT 默认（release 任务除外）。
6. 维护 `SPEC-MODULE-MATRIX`：行=SP，列与 SPM 字段一致；无孤儿/重复；跨模块 SPEC 有独立 verify。
7. 交 manager 验收：P2 注册 DP 用 `mf design accept --sp-status SP-xx=accepted`；P4 DP-lite 由 manager
   人工 accepted；R3+ 工具强制。
8. P2 退出冻结 SPM；P2 后新增/变更 SP 走 CHG 重新基线；P4/P5 设计可选，但接口/数据/安全/guard/
   跨模块必须设计或记录 manager 例外。

## 门禁

- 每条 REQ/WI 至少一个 SPEC；每个 SPEC 至少一个 SP；无孤儿；跨模块独立 verify；跨子项目 designer 验证。
- SPEC 目标位置：R 级 P2 `roadmap/R{n}/phases/P2/specs/`；P4/P5 可用 `specs/` 或阶段目录并记录理由。
- 未 accepted SP 不派发；规格冻结后不得静默修改；变更走 CHG。

## 失败/升级

- 需求冲突/接口不决 → D1 用户确认；SP 范围冲突 → manager；已 accepted SP 变更 → CHG。
- 下一责任: manager（设计/SP 验收）或 designer（spec-package-authoring/返工）。

## 证据

- SPEC、DP、SPM/SP、SPEC-MODULE-MATRIX、manager 验收记录、ledger `design.accepted`。

## 反模式

- 在 architecture/ 长期目录写 SPEC；规格含实现细节；无验收判定；一个 SP 跨多个子项目；
  用 `related_reqs` 代替工具字段；先派发后验收。
