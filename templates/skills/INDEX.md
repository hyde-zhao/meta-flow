# 技能索引（Skills INDEX）

> 提示词只定义身份/权限/工作区；活动步骤见 skill。`mf skill list` 读取
> 子项目 `skills/`、`templates/skills/`、`contract/skills/` 与全局
> `~/.meta-flow/templates/skills/`（最低优先级，项目同名覆盖全局）；`mf skill validate` 校验结构。
> 规则：每个 skill ≤1 页；不改权限；输出写文件/ledger；结束明确 next_owner。

| skill | 角色 | 触发 | 主要输出 |
|---|---|---|---|
| req-intake | manager | 用户提出需求（P1/P4；P5 仅 bug，转下一 R） | REQ 草案 |
| req-triage | manager | 评估 REQ（P4 小需求准入；P5 拒绝新需求） | accepted/rejected/deferred + 下一步 |
| mfp-triage | manager | 评估 MFP（P4 准入；P5 非 bug 转下一 R） | 评估结论/设计或实现 |
| mfp-new | manager/worker | 新建 MFP 前去重/合并检查（ROLE-R21） | 新建/扩展/合并决策 |
| design-intake | designer | 接收设计任务包（DTP/RP） | required outputs 覆盖表、DG/DL 计划、DP/SPM |
| spec-authoring | designer | 编写 SPEC 并拆规格包（SP） | SPEC、SPM、SP |
| spec-package-authoring | designer | DP/SPEC 就绪后拆 SP | spec_packages、SP 状态、验收请求 |
| spec-mapping | designer | DP/SPM 创建/变更/评审 | 映射表、SPEC-MODULE-MATRIX、孤儿报告 |
| work-package-plan | manager | 设计验收/PG 计划确认后规划 | SP→IT、任务链模板（默认 single）、工作包/决策/验证、后台派发卡、派发失败处置树 |
| work-package-execution | worker | 执行 IT（P3/P4/P5；pipeline 按阶段） | 实现/证据/交接 |
| self-verification | worker/designer | 提交前自验 L1 | L1 证据 |
| verification | worker/designer | 独立验证 | 验证结论 |
| security-review | manager/worker | 安全卡任务评审/验收（security.applies）与安全类设计复核 | 四值结论 + findings + 残余接受 |
| bug-intake | manager | 记录 BUG/MFP、用户要求仅记录/待排期（MFP-0127） | 记录态结论、triage 下一步、回退路径 |
| verification-bug | worker | 同子项目验证缺陷 | BUG 记录/viewer 关闭 |
| bug-fix | worker | external BUG 修复（P5 仅 bug） | 修复/证据 |
| cross-project-verification | designer | 跨项目接口/E2E | 验证记录 |
| release | manager/maintainer | P3 首发 x.y.0、P4/P5 x.y.z | 发布证据/next_owner |
| mfp-archive | maintainer | 归档 MFP | archive/index.json |
| mfp-sync | maintainer | 同步 resolution | 生产项目 state.json |
| decision-point | manager/worker/designer | 阻塞拍板/PG/DL 门 | 决策点/门禁记录 |
| handoff | 全部 | 提交/交接/会话边界（阶段点、/clear 或新会话） | dev-record/handoff、下一会话开场 |

## R2+ 阶段与交付管线

- 阶段固定 P1–P6：P1 需求/计划 → P2 设计 → P3 实现+验证+首发 `x.y.0` → P4 小需求/MFP → P5 仅 bug → P6 关闭。
- 空阶段用 `--empty` 显式声明，不建任务/PLAN/REPORT；P6 不可为空。先声明空阶段后发现已批准增量时，在当前 `active-empty` 阶段运行 `mf phase enter <P> --reason <原因>` 转非空（追加 `phase.enter<empty=false>`）；已 exited 阶段不可重入，非空不能改回空。
- WIDP：WI → RP → DTP → DP/SPM → SP → IT；默认 1 SP = 1 IT，任务数 = SP 数 + release 任务（+ 独立设计任务）。
- 门禁：PG（计划确认，用户）、DL-0–DL-4（分层设计，用户）、SP 验收（manager）、发布授权（用户）、P6 关闭门（用户）。
- 发布≠关闭：P3/P4/P5 发布版本；P6 关闭/归档/main 交接。

## 会话边界与后台派发（1.3.1）

- 阶段点/批次结束先写交接（含未决/决策与 next_owner），随后 `/clear` 或开新会话；新会话开场先 `mf role --json`、读交接并 `mf task prompt <id>`。批次/阶段交接必须含「下一会话开场」小节与 `/clear`/新会话收口提醒；`mf doctor process` 检查当前路标 `HANDOFF-*.md` 缺项。
- 派发失败按 fail-closed 处置树（`work-package-plan` 技能）：环境/工具阻塞保留 blocked 证据，修复后用全新 worker 会话；spawn 前后 `mf role --json`，锚点不是 worker 立即停止且不得写入。
- 禁止 `mf task reject` + `--resume`/`--fork-session` 续跑或 manager 会话代执行实现；误写按“停止→取证→仅回退越界→重新派发”处理。
- 一个会话只处理一个任务；提交/阻塞后结束会话；`/clear` 不构成独立评审会话。
- 后台派发卡字段（task/role/cwd/agent/owner/session_id/worktree_isolation/spawn_state/log/next_owner/fallback/check_command/heartbeat/watch）见 manager 提示词、`templates/DISPATCH-CARD.md` 与 `docs/HEARTBEAT-WATCH-1.3.1.md`；共享 checkout 约束见 `docs/BACKGROUND-WORKER-1.3.2.md`。
- `submitted` 是唯一完成信号；done/stopped 未提交 → BLOCKED/fallback；`mf task watch` 默认 notify-only，`--stop-on-stuck` 可选。

## 工具输出压缩（1.3.1，PROC-R09/A8）

- pytest 默认 `-q` + 摘要/失败尾部；全量日志写任务 evidence，只索引退出码/关键行/路径。
- `git status`/`git diff` 用 `--short`/`--stat`/`--name-only`；`grep` 限定路径并 `-n`；Bash 只回传退出码、关键行与证据路径。
- 常用 mf 命令见角色提示词速查与 `docs/TOOL-OUTPUT-1.3.1.md`，不反复 `--help`。

## 安全与成本（1.3.6）

- 安全卡任务（`security.applies: true`）走 `skill:security-review`：用户画像、拒绝语义、
  BLOCKED 处置、残余接受、类封闭与 delta-only；安全门不因画像或成本偏好放宽。
- 成本：按 effort/VU 与 `packet_budget` 控制任务包与证据；验证按
  directed → compatibility → full 分层，token/耗时统计仅在需要度量的任务启用。

## 分层

- 角色提示词（agents）：身份/权限/工作区/活动索引。
- skill（本目录）：步骤/输入输出/门禁/失败/证据/反模式。
- standards：项目级规则；CLI/guard：强制边界。
