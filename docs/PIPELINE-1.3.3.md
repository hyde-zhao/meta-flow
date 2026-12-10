# 任务链模板与默认评审策略（1.3.3，R3-P4-T056）

> 范围：`mf task create` 的默认行为、`--pipeline` 模板、`--review-mode` /
> `--legacy-separate-review` 一版兼容、链视图与多轮评审校验。
> 依据：DP-R3-P4-1.3.3 §C.5–C.8、REQ-0032 A8/A9、T051 R2/R4。

## 默认行为

- `mf task create` 默认 `single`：一个任务一个 session，不机械自动建 review 任务。
- `review.mode` 仍记录策略（low=manager；medium/high=independent；critical=user），
  但只有显式 `--review-mode independent|user`（或一版兼容开关
  `--legacy-separate-review`）才创建独立 review 卡。
- pipeline 任务由链内 review/verify 阶段承载评审，不另建 review 卡。
- 高风险任务仍不得降级为 manager 自审；需要独立评审时显式创建或用
  `--pipeline implement-review`。

## 模板矩阵

| 模板 | 阶段 | kind | 默认 owner/executor | gate（执行门，不是新 acceptance） | 证据 |
|---|---|---|---|---|---|
| `single` | — | — | 任务 owner/executor | 任务 acceptance | 任务 bundle |
| `implement-review` | S1 | implement | worker | 实现与自验 L1；dev-record/handoff/证据齐全 | dev-record.md、handoff.md、evidence/diff.patch |
| | S2 | review | worker（只读） | PASS/PASS_WITH_RISK；本轮 review 文件已更新 | review.md、review-handoff.md |
| `fix-verify` | S1 | fix | worker | 根因/修复/回归证据齐全 | dev-record.md、handoff.md、evidence/diff.patch |
| | S2 | verify | worker（只读） | 独立验证结论；验证者非实现者 | review.md、review-handoff.md |
| `design-review` | S1 | design | designer | 设计包/SPEC/映射产出完整 | dev-record.md、handoff.md、specs/ |
| | S2 | review | manager（只读） | manager 设计评审；必须与设计阶段不同会话/owner（禁止自审） | review.md、review-handoff.md |
| `release` | S1 | prepare | worker | release 步骤表/版本/说明准备完成 | dev-record.md、handoff.md |
| | S2 | review | manager（只读） | 发布评审 + 用户授权记录 | review.md、review-handoff.md |
| | S3 | publish | maintainer | freeze/smoke/tag/push；只推当前分支 | RELEASE manifest、smoke log |
| | S4 | smoke | worker | 安装/升级 smoke 通过 | evidence/smoke.log |
| | S5 | final-review | manager（只读） | manager 终审；发布≠关闭（P6） | review.md、review-handoff.md |

规则：

- 阶段 = session/lease/allowed_paths/证据单位；阶段按顺序推进，不得跳过。
- 阶段 `allowed_paths` 不得超出任务 `allowed_paths`；review/verify 阶段只读，
  只写流程文件（review.md/review-handoff.md）。
- 阶段 gate 只是执行门；任务 `acceptance` 唯一（INV-3），不得由 gate 冒充验收。
- NEEDS_REWORK 回到最近实现阶段 round+1；第 3 次停止自动循环并升级 manager/user。

## 多轮评审（T051 R2）

- `mf task start`（review/verify 阶段或独立 review 任务）记录评审文件基线
  （mtime + digest）。
- `mf task submit` 要求 `review.md` / `review-handoff.md` 在本轮更新：mtime 晚于
  基线或内容 digest 变化；否则拒绝“沿用上一轮评审”。
- 旧 review 任务（无基线，1.3.2 及之前的卡）跳过校验，保持只读兼容。
- design-review 的 S2 由 manager 评审，但 manager 与 S1 设计阶段同会话/同 owner
  时拒绝 start（禁止自审；`/clear` 不改变 session_id）。

## 链视图

- `mf task show <id> --stages`：模板、当前阶段、阶段 kind/status/round/executor、
  gate 与证据、rounds。
- `mf task show <id> --packet --stage <Sx>`：阶段包（阶段 allowed_paths/review_scope）。
- `mf task list`：每行附 `chain=<template>:<current_stage>`。
- `mf task summary`：`任务链:` 行列出活跃 pipeline 任务与阶段状态。
- `mf task graph`：节点附 `pipeline: <template> current=<Sx> stages=...`。

## 一版兼容与回滚

| 场景 | 行为 |
|---|---|
| 旧脚本依赖自动独立评审 | 加 `--legacy-separate-review`，恢复“按默认 review mode 自动建 review 卡”的旧行为（一版） |
| 旧脚本显式 `--review-mode independent` | 仍创建独立 review 卡（显式请求） |
| 旧 review 任务（kind=review，无 pipeline） | start/submit/accept 不变；无 review 基线时跳过本轮更新校验 |
| 旧 release 任务（release_version + release_steps，无 pipeline） | 创建/校验/展示不变（只读兼容） |
| 需要回滚默认行为 | 发布后若出现不可用，manager 可在后续版本移除 `--legacy-separate-review` 前改用 `--pipeline implement-review`；本版不提供全局开关 |

产物字段：任务卡 `review.separate`（是否创建独立 review 卡）与
`review.legacy_separate_review`（是否使用兼容开关），ledger `task.create` 同步记录，
便于审计与回滚决策。

## 迁移

- 既有 single 任务无需迁移；新增任务默认不建 review。
- 需要在链内评审的任务：`mf task create --pipeline implement-review|fix-verify|
  design-review|release`；已创建任务不自动转换（避免中途改写验收范围）。
- 新验收标准/范围变化仍走 CHG/新卡，不在链内追加。
- 测试与模板治理：`tests/test_templates_governance.py` 校验本文件、agents 提示词、
  skills 与 `templates/` 内嵌副本一致（防双份漂移）。
