# SECURITY 1.3.6 — 安全/成本模式与“恰到好处”标准

**状态**：源码文档（R3-P4-T099），随 1.3.6 候选交付；不代表已发布或已通过发布门。
**范围**：角色提示词安全摘要、skills 安全/成本条款、模板（DISPATCH/TASK/VERIFICATION）、
全局 standards（SECURITY/SECURITY-CARD/NEGATIVE-MATRIX/AGENT-SKILL-CONTRACT）与
指令分发；**不新增 shell 门卫**，沿用 1.3.5 CHG-0034 最小读/写分类。

## 1. 目标与边界

- 1.3.6 目标是“恰到好处”：提示词/skills/模板讲清安全义务与拒绝语义，让角色可用；
  不在 meta-flow 之外复制重型门卫，也不把“无法证明安全”写成“已安全”。
- 门卫仍只防 meta-flow 自家子 agent 的误操作/角色混淆/越界写，不防第三方攻击、
  OS 隔离或同用户任意代码；shell 语义完备性不属于验收范围。
- 用户画像（contract `policies/USER-PROFILE.yaml`，`USER-PROFILE-1.3.6-v1`）只影响
  协作节奏、证据粒度与成本偏好，不降低任何安全/验证/发布门。

## 2. 安全摘要分级（agents）

| 角色 | 级别 | 摘要内容 |
|---|---|---|
| manager / designer | must | 画像、拒绝语义、BLOCKED 处置、残余接受/披露、不攻击 CLI |
| worker / reviewer | 精简 must | 安全卡/负向矩阵/证据、可操作拒绝、不借 shell 绕过 |
| maintainer / maintainer-production | should | 模板不夹带 meta-flow 专属策略、不新增 shell 承诺、残余披露 |

提示词摘要不得改写或放宽 contract 门；冲突时以 contract 为准并开 BUG/MFP。

## 3. 安全卡 v3 与负向矩阵

- `standards/SECURITY-CARD.md`（`card_version: 3`）新增用户画像、拒绝语义、类封闭/
  delta-only 与证据分层；v2 字段保留兼容，旧卡只读不迁移。
- `standards/NEGATIVE-MATRIX.md` 覆盖：命令首词/前缀、参数伪装、操作符/替换、跨项目、
  alias/importlib/getattr/拼接、cd/嵌套 shell/env/session_id、文件/工具层、只读检索、
  版本控制、session/owner。
- `review_budget`：`max_rounds: 3`、`delta_only_from_round: 2`、
  `class_closure_required: true`；第 3 次 NEEDS_REWORK 停止自动循环并升级 manager/user。

## 4. 拒绝语义与 BLOCKED

- 拒绝必须可操作：被拒对象 + 触发规则 + 允许的替代路径 + 证据；不得静默放行、
  只回“拒绝”、或把未知形态当作允许。
- 缺输入/验收/路径/依赖或无法证明安全 → BLOCKED + `needs: acceptance|bug|mfp|chg`，
  交 manager/user；不猜、不扩范围、不借 shell 绕过。

## 5. 残余、披露与成本

- 不可防范围与残余风险必须写范围、接受人、日期并披露；未接受不得宣称安全。
- 安全类任务的证据含正/负例表与攻击面矩阵（命令、期望、实际、退出码）；验证按
  directed → compatibility → full 分层。
- token/耗时统计只在需要度量的任务或用户要求时启用，不作为常态交付或验收项；
  超预算用 `mf context expand` 分段或拆任务。

## 6. 已知残余与不在本版本范围

- 1.3.5 残余（R16 `+` 前缀 shell 选项）不因 1.3.6 改变；BUG-0035/MFP-0052
  已由 T102 修复（launcher chdir 更新读 base、外部动作 deny-with-hint），
  发布说明/升级文档同步披露，不再作为 1.3.6 残余；
  发布说明/升级文档继续披露，按 BUG/后续版本 triage。
- 本版本不新增 shell 语义承诺、不做运行时全量模板对比、不证明 agent 一定阅读提示词；
  以模板治理测试、`mf skill validate`、独立评审与试点度量补足。
- 详细读写分类与负向矩阵见 `docs/GUARD-READ-WRITE-1.3.5.md`；1.3.6 对齐说明见
  `docs/GUARD-READ-WRITE-1.3.6.md`。
