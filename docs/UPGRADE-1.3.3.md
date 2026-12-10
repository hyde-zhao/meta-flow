# UPGRADE 1.3.3 — watch 终态、生产 maintainer 与任务链

**状态**：随 1.3.3 交付；对应 REQ-0032（watch 终态、生产 maintainer 与任务链）
与任务 R3-P4-T050–T056（W1–W2）、T060（W3 验证）、T065–T070（BUG-0031/
0032/0033 修复与复验）、T062（本发布准备）。本文说明 1.3.3 的行为变化、
升级步骤、未交付项与回滚；发布动作（freeze/preflight/smoke/tag/push）仍需按
发布清单与用户显式授权由 maintainer 执行。发布版精炼指南见
`release/UPGRADE-1.3.3.md`。

## 1. 升级步骤

1. `mf dev install --yes`：刷新全局工具；同版本号源码迭代必须带
   `UV_NO_CACHE=1`/`--reinstall` 并由安装后自检确认 `mf --version` 为 1.3.3。
2. `mf bootstrap --force`（如需强制刷新全局模板）或 `mf bootstrap`：分发当前
   agents/CLAUDE/skills/standards 模板；覆盖前写 `.bak`，自定义内容写 `.new`。
3. 对项目根、contract、`<workspace>/.meta-flow/maintainer`（存在安装记录时）
   与每个注册子项目执行 `mf upgrade --dry-run`，检查
   `plan.claude.managed_role`、`plan.workspace`、`plan.global.*` 与
   `plan.mutations`；随后实际执行 `mf upgrade`（必要时 `--force` 刷新安装镜像）。
4. `mf doctor --global`、`mf doctor --path <根/子项目>`、`mf skill validate`。
5. 连续两次 `mf upgrade --dry-run`，`plan.mutations` 应为 0（幂等）。
6. 发布时在用户终端切换角色并授权：
   `mf role --as maintainer --reason "发布"`；
   `mf maintainer authorize-external --action release|"git push"|"git tag" --reason "发布"`
   （短时有效，过期重授权）。
7. `mf release freeze --version 1.3.3 --task <release-task>` →
   `mf release preflight --version 1.3.3 --source-dir <交付库>`；通过后创建/
   推送 annotated tag `v1.3.3` → `mf release check --version 1.3.3
   --require-tag`。顺序不得颠倒：preflight 依赖 freeze 生成的发布清单。

1.3.3 无数据迁移；无 `pipeline` 的旧任务保持 `single` 只读兼容。

## 2. watch 终态语义（A：REQ-0032 A1–A3）

### 2.1 classification 与终态

`mf task watch` 输出 `classification`：

| classification | 含义 | terminal | 退出码 |
|---|---|---|---|
| `terminal` | 到达终态集合 | true | 0（submitted/accepted）或 2（blocked/rejected/cancelled） |
| `timeout` | 超时仍非终态（detail=waiting/no_heartbeat 等） | false | 3（无心跳/legacy 为 6） |
| `status_changed` | 观察期状态变化但未终态（ready→in_progress、rework→in_progress） | false | 3 |
| `stuck` | 超过 `--stale` 无心跳/会话无进展且任务仍 active | false | 4 |
| `stale-heartbeat` | heartbeat.session_id 与 lease.session_id 不一致/缺失，任务仍 active | false | 3 |
| `done-without-submit` | agent 会话 done/stopped，但任务未终态/未 submit | false | 5 |

- **终态集合**默认 `submitted,blocked,accepted,rejected,cancelled`；可用
  `--terminal-states` 覆盖。
- **非终态不再 exit 0**（旧版 in_progress 超时 exit 0 的行为取消）。
- `--until-terminal`：等待任务进入终态集合；非终态变化继续等待；超时/stuck/
  done-without-submit/无心跳分别以 3/4/5/6 退出。
- `--until-stage <Sx>`（链任务）：等待指定阶段终态；阶段 submitted 但链未终态
  时继续等待 accept/链终态。
- `done/stopped` 会话状态**不代替**任务 `submitted` 终态；报告前用
  `mf task show`/`mf task list` 确认任务状态。

### 2.2 rework 后 heartbeat/lease 一致性

- `mf task rework` 生成新 lease 并重置/标记 heartbeat（记录 reset 信息）。
- watch 以 `lease.session_id` 为权威：heartbeat 会话不一致或缺失时判
  `stale-heartbeat` 继续监视，**不误报** `done-without-submit`、不写
  stuck-report；旧会话 heartbeat + 新 lease 同样按 stale-heartbeat 处理。
- 阶段切换（pipeline）重置阶段 heartbeat/lease，规则相同。

### 2.3 退出码兼容

| 场景 | 1.3.2 及之前 | 1.3.3 |
|---|---|---|
| submitted/accepted | 0 | 0 |
| blocked/rejected/cancelled | 2 | 2 |
| rework | 2 | 3（status_changed） |
| ready/in_progress/timeout | 3（部分版本 in_progress 可 exit 0） | 3（永不 0） |
| stuck | 4 | 4 |
| done-without-submit | 5 | 5 |
| 无心跳/legacy | 6 | 6 |

`--legacy-exit-codes` 仅把 `rework` 映射回 2 一版，**不恢复**非终态 exit 0。
依赖旧退出码/“60s watch 返回 working 即完成”的脚本必须调整；manager 派发卡
新增 `terminal_states`/`watch_until`/`watch_incomplete_action`/`watch_command`/
`watch_log`/`watch_pid`，派发后不得以短时 `working` 结束回合。

## 3. 任务链（pipeline）与默认评审策略（C：REQ-0032 A8/A9）

### 3.1 模型

- **链**：一个交付承诺/验收/用户可见单位，仍是一个任务 ID；任务 `acceptance`
  是唯一验收来源。
- **阶段**：链内执行单元，拥有自己的 kind/executor_role/session/lease/
  allowed_paths/gate/evidence/verdict；阶段不是独立任务，不单独验收。
- `TASK.yaml` 可选 `pipeline`；无 `pipeline` 的旧任务等价 `single`，行为不变。

### 3.2 模板与命令

| 模板 | 阶段 | 用途 |
|---|---|---|
| `single` | — | 普通 implement/document/fix/verify（默认） |
| `implement-review` | implement → review（独立 worker） | 必要独立评审的实现 |
| `fix-verify` | fix → verify（非修复者） | critical/major/external BUG |
| `design-review` | design → review（manager，禁止自审） | 显式设计评审 |
| `release` | prepare → review → publish → smoke → final-review | 每版本发布（CHG-0011） |

```bash
mf task create --pipeline release --release-version 1.3.3 ...
mf task show <id> --stages
mf task show <id> --packet --stage S2
mf task start/submit/accept/rework/release/withdraw <id>
```

- 阶段按顺序推进，不得跳过；阶段 `allowed_paths` 不得超出任务
  `allowed_paths`；review/verify 阶段只读（只写 review.md/review-handoff.md）。
- review/verify 阶段强制不同 owner/session；`/clear` 不改变 session_id；
  设计评审阶段由 manager 执行，与设计阶段同会话/同 owner 时拒绝 start。
- NEEDS_REWORK 回到最近实现阶段 round+1；第 3 次停止自动循环并升级
  manager/user。

### 3.3 默认不再机械建 review

- `mf task create` 默认 `single`：不自动创建独立 review 卡；`review.mode`
  仍记录策略（low=manager；medium/high=independent；critical=user）。
- 只有显式 `--review-mode independent|user`、`--pipeline ...` 或一版兼容开关
  `--legacy-separate-review` 才创建独立 review 卡。
- 旧 review 任务（kind=review，无 pipeline）start/submit/accept 不变；无
  review 基线时跳过“本轮 review.md 更新”校验。
- 旧 release 任务（`release_version` + `release_steps`，无 pipeline）只读
  兼容；新发布任务推荐 `pipeline: release`。
- 产物字段 `review.separate`/`review.legacy_separate_review` 与 ledger
  `task.create` 记录，便于审计与回滚。

### 3.4 多轮评审校验

review/verify 阶段或独立 review 任务 `start` 记录 review 文件基线（mtime +
digest）；`submit` 要求本轮 `review.md`/`review-handoff.md` 已更新（mtime
晚于基线或 digest 变化），拒绝“沿用上一轮评审”；旧任务无基线时跳过。

## 4. 生产 maintainer 渲染与职责（B：REQ-0032 A4/A6）

- `mf install claude --agent maintainer --project-dir <root>` 与 `mf upgrade`
  按 `project_kind` 选择模板：

| project_kind | 模板 | `identity_status` |
|---|---|---|
| `meta-flow` | `maintainer` | complete |
| `production` | `maintainer-production` | complete |
| `pending` | `maintainer-pending` | pending（回填后重渲染） |

- 安装位置固定 `<root>/.meta-flow/maintainer`（`install_scope=
  maintainer-standalone`），不覆盖项目根 manager 的 CLAUDE.md/settings。
- 生产模板职责：维护**本项目** meta-flow 流程/工具（安装镜像、`mf upgrade`、
  `mf doctor`）；管理 `~/.meta-flow/improvements/inbox|drafts/<project_id>/`；
  **不读写本机 meta-flow 源码/workspace/contract**；不写全局
  `~/.meta-flow` 模板/agents/manifest/source/patch；不代替 manager 做需求/
  验收/发布决策；角色切换不改变 project_kind/install_scope。
- `mf upgrade` 重渲染并回写 `template`/`identity_status`/`prompt_digest`/
  `template_version`，连续 dry-run 幂等；`mf doctor` 检查 project_kind/模板名/
  身份/必需段落/digest/CLAUDE 受管块（旧版本/pending 为 warning）。
- `mf role --json` 输出 `identity_status`。
- **注意（1.3.3 未交付）**：生产模板关于 `mf improve push` 的指引在本版本
  不可用；见 §5。

## 5. 1.3.3 未交付项与临时路径（不得宣称完成）

1. **REQ-0032 A5 受控 MFP 推送未完成（T057 B-push 跳过，post-release）**：
   `mf improve push` 命令、远端 `improvements/inbox/<project_id>/` 分片路径
   白名单、外部授权 `mfp.push` 与 push ledger 均未交付。当前生产项目 MFP
   推送仍走：本地 `~/.meta-flow/improvements/inbox/<project_id>/` →
   meta-flow maintainer `mf dev improve import/archive` 导入/归档。
   生产 maintainer 模板中的 `mf improve push` 指引在 1.3.3 不可用；发布说明与
   验收不得把 A5 记为完成。
2. **MFP-quant-lab-0013 A8/A10/A11 未完成（T059 B-ledger defer 1.3.4）**：
   跨项目 MFP 移动登记/消费标记/archive index 派生/对账工具未实施；1.3.3
   不改变既有 MFP 流转行为，设计见 DP-R3-P4-1.3.3 §B.4，1.3.4 承接。
3. **release 链 dogfood**：1.3.3 发布任务当前按 legacy 单任务
   （`release_steps`）准备；如 manager 切换 `pipeline: release` 链，按链阶段
   记录；回退 legacy 的风险由 manager 在发布记录中确认（REQ-0032 A6）。

## 6. 1.3.3 缺陷修复（BUG-0031/0032/0033）

- **BUG-0031（major）**：1.3.3 全量回归 2 failed——watch `stage-passed`
  断言与 DISPATCH-CARD notify-only 文案不一致；已同步测试断言与模板字段
  （`terminal_states`/`watch_until`/`watch_incomplete_action`），非修复者
  独立复验通过（status=verified）。
- **BUG-0032（major）**：生产 maintainer guard 直写其他项目 contract 未被
  拒绝（T054 负向矩阵 N4 PARTIAL，XFAIL）；已补 guard 跨项目直写隔离并让
  `mf role --json` 输出 `identity_status`；负向用例转为正向断言拒绝，非修复者
  独立复验通过（status=verified）。
- **BUG-0033（critical）**：1.3.3 全量回归 25 failed——跨任务测试/模板未同步
  + `mf task rework` 路径 TypeError；已同步测试/模板并修复 rework 接口，
  非修复者独立复验通过（status=verified；全量 895 passed / 0 failed）。
- 上述为 verification 流 BUG，关闭按同子项目非修复者复验流程完成；发布说明
  只声称“已修复并独立复验（verified）”。

## 7. 回滚

- **watch**：核心修复（非终态 exit 0）不回退；旧脚本用
  `--legacy-exit-codes` 仅兼容 `rework` 一版。需要更长兼容时在调用方适配。
- **pipeline**：`pipeline` 为可选项；回滚到旧行为可移除新任务模板、恢复旧
  review 自动建卡流程（`--legacy-separate-review` 一版）或移除相关开关；
  已建链任务不自动迁移，按原阶段继续或 manager 裁决。
- **生产 maintainer**：模板按文件拆分，恢复旧 `agents/maintainer*.md` 与
  `CLAUDE.maintainer*.md` 后 `mf bootstrap --force` + `mf upgrade`；安装记录
  的 `template`/`prompt_digest` 由升级回写，不迁移历史安装数据。
- **发布链**：release 链失败可回退 legacy 单 release 任务（CHG-0011），
  由 manager 记录风险。
- 回滚只影响本地/项目安装面；不回退远端已推送的 commit/tag（远端操作由
  maintainer 在用户授权下单独处理，不得 force push）。
- 回滚后重跑 `mf doctor --global`、`mf doctor --path`、`mf skill validate`，
  并连续两次 `mf upgrade --dry-run` 确认 `plan.mutations=0`。

## 8. 已知风险与边界

1. **watch 退出码变化影响旧脚本**：`rework` 2→3、非终态永不 0；仅
   `--legacy-exit-codes` 一版兼容 rework。派发/监控自动化需在升级时同步调整。
2. **默认不自动建 review 的行为变更**：可能影响既有高风险任务习惯；
   `--legacy-separate-review` 仅一版，后续移除前应改用显式
   `--pipeline`/`--review-mode`。高风险任务仍不得降级为 manager 自审。
3. **release 链 dogfood 风险**：新 pipeline 工具在发布时不稳定则回退 legacy
   单任务；A6 要求 dogfood 证据或 manager 记录的 legacy 回退风险。
4. **未交付项**：A5 `mf improve push`（post-release）与 0013 A8/A10/A11
   （1.3.4）不得在发布/验收中记为完成；生产 maintainer 模板中相关指引
   暂不可用。
5. **安全硬化不变**：branch guard/外部动作绕过（BUG-0026、BUG-0019/0020）与
   REQ-0014/0022 保留到 R4；1.3.3 不降低也不新增相关承诺。
6. **未完成的发布动作**：本文与 1.3.3 发布说明均不构成已发布声明；freeze、
   preflight、真实 1.3.2→1.3.3 升级 smoke、annotated tag、push 与终审由
   maintainer/manager 按发布步骤表在用户授权后执行。
