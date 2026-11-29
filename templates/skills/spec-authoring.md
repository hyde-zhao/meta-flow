---
name: spec-authoring
roles: [designer]
trigger: 设计输出规格（SPEC）并拆规格包（SP）
inputs: [REQ/MFP, 模块/接口设计, 验收场景]
outputs: [SPEC、SPM（spec_packages）、SP]
read: ["architecture/", "requirements/", "roadmap/R{n}/phases/P2/"]
write: ["roadmap/R{n}/phases/P2/specs/", "roadmap/R{n}/phases/P2/design/"]
budget: 按任务包
---

# SKILL spec-authoring

> 适用角色: designer
> 触发: 为 REQ/MFP 编写 SPEC 并拆规格包
> 输出: SPEC + SPM/SP + 可测试场景

## 步骤

1. 从 REQ 验收场景推导可测试需求（Given-When-Then）；非目标写清。
2. SPEC 写 R{编号} 需求、接口/数据、验收判定；不写验证计划/测试命令。
3. 输出 DP front matter：`pipeline: WIDP` + `spec_packages`（SPM）；每个 SP 含 `id/subproject/modules/work_items/specs/interfaces/acceptance/dependencies/status`。
4. SP 规则：一个 SP 只能属于一个子项目；多子项目拆多 SP；同一子项目/模块的小 WI 合并 1 SP；SPM 无孤儿（WI→SP→IT→VR→RELEASE）。
5. `mf design create` 记录设计包；manager 验收 DP 与 SP（`status: accepted`）；R2 过渡可在 front matter 记 `spec_acceptance: {mode: manual, accepted_by, accepted_at}`，R3+ 工具强制。
6. P2 退出冻结 SPM；P2 后新增/变更 SP 走 CHG 重新基线。P4/P5 设计可选，但接口/数据/安全/guard/跨模块必须设计或记录 manager 例外。

## 门禁

- 每条 REQ 至少一个 SPEC；跨模块规格必须有独立 verify 任务；未 accepted SP 不得派发 IT。
- SPEC 位于 `roadmap/R{n}/phases/P2/specs/`；legacy `specs/` 只兼容读取。
- 规格冻结后实施不得静默修改；变更走 CHG。

## 失败/升级

- 需求冲突/接口不决 → D1 用户确认。
- 下一责任: manager（设计/SP 验收）或 worker（工作包）。

## 证据

- SPEC、DP、SPM/SP、映射表、ledger `design.accepted`。

## 反模式

- 在 architecture/ 长期目录写 SPEC；规格含实现细节；无验收判定；一个 SP 跨多个子项目。
