---
name: spec-package-authoring
roles: [designer]
trigger: DP/SPEC 就绪后拆规格包（SP）
inputs: [DP, SPEC, WI, 模块/接口, 验收场景, 子项目]
outputs: [spec_packages, SP 状态, SP 验收请求, SPM 检查结果]
read: ["requirements/", "architecture/", "specs/", "roadmap/R{n}/phases/P2/"]
write: ["specs/", "roadmap/R{n}/phases/P2/design/", "roadmap/R{n}/phases/P4/design/"]
budget: 按任务包
---

# SKILL spec-package-authoring

> 适用角色: designer
> 触发: DP/SPEC 已就绪，需要拆出可独立实现/验证的规格包（SP）
> 输出: `spec_packages`（SPM）、SP 状态、manager 规格验收请求

## 步骤

1. 枚举 WI→SPEC→模块/接口；确认每条 WI 至少一个 SPEC，每个 SPEC 映射到模块。
2. 按子项目拆：一个 SP 只属于一个子项目；多子项目必须拆多 SP，不得一个 SP 跨子项目。
3. 同子项目内按模块/接口依赖聚合：同模块小 WI 合并 1 SP；接口/数据契约独立或验收不可合并时拆 SP；
   不按文件/命令机械拆。
4. 填写 SP：`id/subproject/modules/work_items/specs/interfaces/acceptance/dependencies/status/tasks/
   verify`；status 从 `draft` 开始，`tasks` 暂空；`work_items` 必须在 DP `requirements+mfps` 声明。
5. 自检：id `^SP-[0-9]{2,}$` 且 R 内唯一；fields 非空；无孤儿；跨模块 SPEC 有独立 verify；
   跨子项目有 designer 验证；无重复 SP。
6. 交 manager 规格验收；accepted 后才允许创建 IT；不自动派发、不代替 manager 验收。
7. 维护状态：`draft→accepted→dispatched→implemented→verified→released`；变更走 CHG，P2 冻结后重新基线。

## 门禁

- 未通过 SPM 等价校验（`widp.validate_spec_packages`）不得提交验收。
- 一 SP 一子项目；modules/work_items/specs/acceptance 非空；status 合法；未 accepted 不派发 IT。
- 1 SP = 1 IT 默认；release 任务不计；跨模块/跨子项目验证任务存在。

## 失败/升级

- 模块/接口不明 → BLOCKED/manager；需求冲突 → D1 用户；已 accepted SP 变更 → CHG。
- 下一责任: manager（SP 验收）或 designer（返工）。

## 证据

- DP `spec_packages`、SPEC-MODULE-MATRIX、SP 验收记录、ledger。

## 反模式

- 一个 SP 跨多个子项目；空 acceptance/specs；按文件拆 SP；先派发后验收；绕过 SPM 直接建 IT；
  自动派发而非等待 manager accepted。
