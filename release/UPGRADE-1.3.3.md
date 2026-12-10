# UPGRADE 1.3.3 — 发布版升级指南（1.3.2 → 1.3.3）

> 本文件随发布交付，是 `docs/UPGRADE-1.3.3.md` 的发布版摘要；完整语义、
> 错误示例与失败恢复步骤以 `docs/UPGRADE-1.3.3.md` 为准。
> 状态：1.3.3 发布候选；freeze、preflight、真实 1.3.2→1.3.3 升级 smoke、
> annotated tag 与 push 由 maintainer 在用户显式授权后执行，本文不构成已发布
> 声明。

## 1. 升级步骤

1. `mf dev install --yes`：刷新全局工具；确认 `mf --version` 输出 1.3.3。
2. `mf bootstrap`（必要时 `--force`）：分发当前全局模板；受管旧模板写 `.bak`，
   自定义内容写 `.new`。
3. 对项目根、contract、`<workspace>/.meta-flow/maintainer`（存在安装记录时）与
   每个注册子项目执行 `mf upgrade --dry-run`，检查
   `plan.claude.managed_role`（maintainer 目录）、`plan.workspace`（身份回填）
   与 `plan.mutations`；随后实际执行 `mf upgrade`（必要时 `--force`）。
4. `mf doctor --global`、`mf doctor --path <根/子项目>`、`mf skill validate`。
5. 连续两次 `mf upgrade --dry-run`，`plan.mutations` 应为 0（幂等）。
6. 角色切换与外部授权（用户终端）：
   `mf role --as maintainer --reason "发布"`；
   `mf maintainer authorize-external --action release|"git push"|"git tag" --reason "发布"`。
7. `mf release freeze --version 1.3.3 --task <release-task>` →
   `mf release preflight --version 1.3.3 --source-dir <交付库>`；通过后创建/
   推送 annotated tag `v1.3.3` → `mf release check --version 1.3.3
   --require-tag`。顺序不得颠倒：preflight 依赖 freeze 生成的发布清单。
8. 发布 smoke 引用真实 workspace 路径、命令、退出码与 preflight 记录路径/
   digest；1.3.2→1.3.3 真实升级 + 幂等为必做项。

1.3.3 无数据迁移；无 `pipeline` 的旧任务保持 `single` 只读兼容。

## 2. watch 终态语义变化（重点）

- `mf task watch` 输出
  `classification=terminal|timeout|status_changed|stuck|stale-heartbeat|done-without-submit`；
  **非终态不再 exit 0**。
- 退出码：0 terminal（submitted/accepted）；2 blocked/rejected/cancelled；
  3 非终态/超时/status_changed/stale-heartbeat；4 stuck；5
  done-without-submit；6 无心跳/legacy；`rework` 由 2 改为 3。
- `--until-terminal`/`--until-stage`/`--terminal-states` 等到真正终态；
  `--legacy-exit-codes` 仅把 `rework` 映射回 2 一版，不恢复非终态 exit 0。
- `mf task rework` 重置 heartbeat；watch 以 `lease.session_id` 为权威，
  旧会话 heartbeat 判 `stale-heartbeat` 继续监视，不误报完成。
- 依赖旧退出码的脚本需在升级时调整；`done/stopped` 会话状态不代替
  `submitted` 终态。

## 3. 任务链与默认评审策略

- `mf task create --pipeline {single,implement-review,fix-verify,
  design-review,release}` 建链；阶段是 session/lease/allowed_paths/证据单位，
  任务 acceptance 唯一。
- **默认不再机械建 review 任务**：`single` 由 worker 自验 + manager 验收；
  需要独立评审时显式 `--pipeline`/`--review-mode independent|user`；
  `--legacy-separate-review` 一版兼容。
- 旧任务/旧 review 任务/旧 `release_steps` 只读兼容；review/verify 阶段与
  独立 review 卡 `submit` 要求本轮 `review.md`/`review-handoff.md` 已更新。
- `mf task show --stages`、`--packet --stage <Sx>`、`mf task list` 的
  `chain=`、`mf task summary`/`graph` 显示链进度。

## 4. 生产 maintainer 渲染

- `mf install claude --agent maintainer` / `mf upgrade` 按 `project_kind`
  渲染 `meta-flow`/`production`/`pending` 模板；安装位置仍为
  `<root>/.meta-flow/maintainer`，不覆盖项目根 manager。
- 生产模板职责：维护本项目 meta-flow 流程/工具、管理
  `~/.meta-flow/improvements/inbox|drafts/<project_id>/`、不读写本机
  meta-flow 源码/全局管理文件、不代替 manager 决策。
- `mf upgrade` 重渲染并回写 `template`/`identity_status`/`prompt_digest`；
  `mf doctor` 检查模板/身份/必需段落；`mf role --json` 输出
  `identity_status`。

## 5. 1.3.3 未交付项（不得宣称完成）

- **REQ-0032 A5 未完成**：`mf improve push` 受控 MFP 推送（T057 B-push）
  跳过，post-release；生产项目 MFP 推送仍走全局 inbox + meta-flow maintainer
  导入/归档；生产 maintainer 模板中的 `mf improve push` 指引在 1.3.3 不可用。
- **MFP-quant-lab-0013 A8/A10/A11 未完成**：移动登记/消费标记/对账（T059
  B-ledger）defer 1.3.4。
- **release 链 dogfood**：1.3.3 发布任务当前按 legacy 单任务准备；切换
  `pipeline: release` 或回退 legacy 的风险由 manager 在发布记录确认。

## 6. 记录/边界与回滚

- preflight 记录边界与 1.3.2 相同：发布状态新鲜度/防误操作门，**不是防篡改
  安全边界**（同一 OS 用户；签名/密钥锚留 R4）；失败记录用
  `mf release preflight --reset --version 1.3.3 --reason ...` 审计化清除。
- 回滚：watch 核心修复不回退，旧脚本用 `--legacy-exit-codes` 一版兼容；
  pipeline 为可选项，失败可回退 legacy 单 release 任务；生产 maintainer
  恢复旧模板后 `mf bootstrap --force` + `mf upgrade`；不回退远端 commit/tag，
  不得 force push。回滚后重跑 doctor/skill validate 与两次 upgrade dry-run。
- 已修复 BUG-0031/0032/0033（verified，非修复者独立复验）；verification BUG
  关闭按同子项目非修复者流程完成，本文不声称已关闭。
