---
id: DP-<R>-<序号>
title: <标题>
type: design-package
status: draft              # draft|accepted|rejected
owner: designer
roadmap: R2
phase: P2                 # DP 注册位置；P4 设计可选时使用 DP-lite
task: <设计任务 ID>
pipeline: WIDP
requirements: [REQ-...]    # 工具字段；每条 REQ 至少一个 SPEC
mfps: [MFP-...]
related_changes: [CHG-...]
specs: [SPEC-...]
subprojects: [<子项目>]
spec_packages: []          # SPM；字段见 §0.1
spec_acceptance: {mode: manual, accepted_by: null, accepted_at: null, note: null}
manager_verdict: null      # PASS|PASS_WITH_RISK|NEEDS_REWORK|BLOCKED
---

# DP-<R>-<序号> <标题>

> 设计包（P2 过程文档）：信息流/子项目/模块/接口/规格映射由 designer 产出，manager 验收。
> WIDP：WI → RP → DTP → DP/SPM → SP → IT；一个 SP 只能属于一个子项目。

## 0. 规格包映射（SPM）与规格验收

### 0.1 spec_packages（machine truth）

```yaml
spec_packages:
  - id: SP-01                 # ^SP-[0-9]{2,}$；R 内唯一
    subproject: <子项目>      # 单值；一个 SP 只能属于一个子项目；多子项目必须拆多个 SP
    modules: [<M1>]           # 非空；第一个为主责模块，其余为参与模块
    work_items: [REQ-0001]    # 必须在本 DP requirements/mfps 声明
    specs: [SPEC-<域>-001]    # 非空
    interfaces: []            # 可选
    acceptance: [A1]          # 非空
    dependencies: []          # 可选
    status: draft             # draft|accepted|dispatched|implemented|verified|released
    tasks: []                 # IT/verify 任务 id
    verify: none              # none|independent；跨模块/跨子项目时 independent
spec_acceptance:
  mode: manual                # R2 过渡：manager 人工验收；R3+ 工具强制
  accepted_by: null
  accepted_at: null
  note: null
```

检查：SPM 无孤儿（WI→SPEC→SP→IT→VR→RELEASE）；未 accepted SP 不得派发 IT；
矩阵视图见 `templates/SPEC-MODULE-MATRIX.md`。

## 1. 设计输入与问题清单

- 输入：REQ/MFP/约束/现有架构/接口。
- 开放问题与决策点（D0/D1 升级；D2 记录结论）：

| ID | 问题 | 级别 | 选项/建议 | 结论 | 影响 |
|---|---|---|---|---|---|
| Q1 | | D2 | | | |

## 2. 信息流

说明 REQ/MFP/BUG 的接收、状态、产出与关闭证据；引用 `INFO-FLOWS.md`。

## 3. 子项目/职责/交互/接口

| 子项目 | 职责 | 上游/下游 | 交互/接口 | 契约/错误码 |
|---|---|---|---|---|
| | | | | |

## 4. 模块/功能/接口

| 模块 | 功能 | 接口/事件 | 数据契约 | 备注 |
|---|---|---|---|---|
| | | | | |

## 5. 映射表（REQ/MFP → SPEC → 子项目/模块）

| 来源（REQ/MFP/CHG） | SPEC | 子项目/模块 | SP | 验证任务 | 状态 |
|---|---|---|---|---|---|
| REQ-0001 | SPEC-<域>-001 | <sub>/<module> | SP-01 | | |

检查：每条 REQ 至少一个 SPEC；无孤儿 SPEC/模块；跨子项目规格有独立验证。

## 6. 跨子项目验证计划

| 验证项 | 涉及子项目 | 接口/E2E | 证据 | 结果 |
|---|---|---|---|---|
| | | | | |

## 7. 预研计划（如需要）

| 问题 | 方法 | 时间盒 | 退出条件 | 结论 |
|---|---|---|---|---|
| | | | | |

## 8. 风险与决策

| 风险 | 影响 | 缓解 | 决策 |
|---|---|---|---|
| | | | |

## 9. 设计验收（manager）

- [ ] DP 含信息流、子项目/职责/交互/接口、模块/功能/接口
- [ ] `spec_packages`（SPM）结构通过校验；一个 SP 一个子项目；无孤儿
- [ ] 映射表完整：WI→SPEC→SP→子项目/模块
- [ ] 跨子项目/跨模块验证计划可执行
- [ ] 预研计划（如需要）明确
- [ ] 结论 PASS / PASS_WITH_RISK / NEEDS_REWORK（PASS_WITH_RISK 写接受人）

## 10. 追踪

- 继承文档：`architecture/`、`architecture/MODULES.md`
- 规格：`specs/`
- 工作包/任务：
- 阶段：P2（P4/P5 设计可选时使用 DP-lite 并记录理由）
