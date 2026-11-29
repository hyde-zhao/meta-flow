---
name: spec-mapping
roles: [designer]
trigger: DP/SPM 创建或变更、设计评审、P2 退出、追踪查询
inputs: [REQ/MFP/CHG, SPEC, DP spec_packages, IT, VR, RELEASE]
outputs: [映射表, SPEC-MODULE-MATRIX, 孤儿报告, 验证任务建议]
read: ["requirements/", "architecture/", "specs/", "roadmap/R{n}/phases/", "verification/"]
write: ["specs/", "roadmap/R{n}/phases/P2/design/", "roadmap/R{n}/phases/P4/design/"]
budget: 按任务包
---

# SKILL spec-mapping

> 适用角色: designer
> 触发: DP/SPM 创建/变更、设计评审、P2 退出或追踪查询
> 输出: WI→SPEC→SP→IT→VR→RELEASE 映射、SPEC-MODULE-MATRIX、孤儿报告

## 步骤

1. 从 DP `spec_packages` 生成/更新 `SPEC-MODULE-MATRIX`；列与 SP 字段一致：
   `sp_id/subproject/modules/work_items/specs/interfaces/acceptance/dependencies/status/tasks/验证任务`。
2. 建立全链映射：WI→SPEC→SP→子项目/模块→IT→VR→RELEASE；每条 WI 至少一个 SPEC，每个 SPEC 至少一个 SP。
3. 校验：每个 SP 单子项目；每个 IT 引用 accepted SP 或 P4/P5 `spec_lite`；每个 VR 追踪 SP/IT；
   RELEASE 引用版本/WI；无重复 SP。
4. 跨模块 SPEC 必须有独立 verify 任务；跨子项目 SPEC 由 designer 验证；标注共享接口/错误码契约。
5. 检测孤儿/未映射/重复；输出报告；问题回 `spec-authoring`/`spec-package-authoring` 或 manager；
   矩阵与 DP SPM 不一致时不得验收/派发。
6. 变更走 CHG；冻结后不静默改矩阵；矩阵缺失不得进入 P3/P4 派发。

## 门禁

- 无孤儿、无重复 SP；未 accepted 不派发；跨模块/跨子项目验证任务存在；矩阵与 DP SPM 一致。
- 映射表只读查询不改任务/验收状态；不代替 manager 验收。

## 失败/升级

- 映射冲突 → manager；需求/范围不清 → D1 用户；未知模块 → BLOCKED。
- 下一责任: designer（修正）或 manager（验收/决策）。

## 证据

- 映射表、SPEC-MODULE-MATRIX、孤儿报告、追踪查询输出、ledger。

## 反模式

- 只画图不校验；矩阵与 DP 各写一份；跨模块无 verify；冻结后直接改矩阵；用矩阵替代验收。
