---
name: design-intake
roles: [designer]
trigger: manager 派发设计任务包（DTP/RP）
inputs: [设计任务包, REQ/MFP, 约束, 用户交互偏好]
outputs: [设计计划, DG/DL 门记录, DP/SPM]
read: ["requirements/", "architecture/", "roadmap/"]
write: ["roadmap/R{n}/phases/P2/design/"]
budget: 按任务包
---

# SKILL design-intake

> 适用角色: designer
> 触发: 接收设计任务包（RP）
> 输出: 设计计划、分层确认记录与 DP/SPM

## 步骤

1. `mf task prompt <id>` 确认 design 任务与 allowed_paths。
2. 读 REQ/MFP/约束；列出未知项、冲突与需决策问题；输出设计计划。
3. **DG-1 交互方式**：先与用户确认评审方式/检查点/摘要格式/需拍板的 D0/D1/回复方式，记录在设计计划/handoff/decision log；未确认不直接产出完整设计。
4. **DG-2 影响面**（重构/流程/架构/安全/跨项目/不可逆/多模块）：先出影响面分析（受影响 REQ/SPEC/ADR/模块/文档/历史/兼容/数据/状态/风险/回滚/范围/决策点/预估），用户确认后再写详细设计。
5. **DL-0–DL-4 分层确认**：按层给必要信息（问题目标→影响面选项→方案架构→规格详细→实施映射），每层用户确认后才进入下一层；小改动可合并层，但保留“设计方向确认”和“P3 计划确认”两个用户节点。
6. 输出 DP：`pipeline: WIDP`、`spec_packages`（SPM：SP × 子项目/模块/WI/SPEC/接口/验收/依赖）、`spec_acceptance`；记录 `design_gates: [{layer, status, approved_by, at, summary}]`。
7. 有阻塞 → 决策点/BLOCKED；不写生产源码。

## 门禁

- 设计输入不完整不猜；D0/D1 升级用户/manager；D-gate 不得由 designer/manager 验收替代 D0/D1 用户确认。
- 不写源码、不改验收标准；一个 SP 只能属于一个子项目，多子项目拆多 SP。

## 失败/升级

- 范围冲突 → manager；需求语义 → D0 用户；已确认层变更 → 从变更层起重新确认下游层并记录 diff。
- 下一责任: designer（spec-authoring）。

## 证据

- 设计计划、问题清单、design_gates、SPM、ledger `design.package_created`。

## 反模式

- 一次性倾倒完整设计再确认；跳过 DG-1/DG-2；直接给实现方案；manager 代写设计正文。
