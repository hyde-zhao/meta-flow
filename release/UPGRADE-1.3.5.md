# UPGRADE 1.3.5 — 发布版升级指南（1.3.3 → 1.3.5）

> 本文件随发布交付，是 `docs/UPGRADE-1.3.5.md` 的发布版摘要；完整语义、
> 错误示例与失败恢复步骤以 `docs/UPGRADE-1.3.5.md` 为准。
> 状态：1.3.5 发布候选（准备完成）；freeze、preflight、真实 1.3.3→1.3.5
> 升级 smoke、annotated tag 与 push 由 maintainer 在用户显式授权后执行，
> 本文不构成已发布声明。1.3.4 已跳过（用户 2026-12-10 决定）。

## 1. 升级步骤

1. `mf dev install --yes`：刷新全局工具；确认 `mf --version` 输出 1.3.5。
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
7. `mf release freeze --version 1.3.5 --task R3-P4-T091`（legacy 单 release
   任务，CHG-0035）→
   `mf release preflight --version 1.3.5 --source-dir <交付库>`；通过后创建/
   推送 annotated tag `v1.3.5` → `mf release check --version 1.3.5
   --require-tag`。顺序不得颠倒：preflight 依赖 freeze 生成的发布清单。
8. 发布 smoke 引用真实 workspace 路径、命令、退出码与 preflight 记录路径/
   digest；1.3.3→1.3.5 真实升级 + 幂等为必做项，覆盖 8 个安装点
   （meta-flow 自身与 quant-lab-r2）。

1.3.5 无数据迁移；旧 MFP drafts/inbox、归档 VR 与无 pipeline 旧任务保持只读兼容。

## 2. MFP 生命周期与身份解析（重点）

- 生产 ID 为 `MFP-<project_id>-<seq>`；`new` 写
  `~/.meta-flow/improvements/drafts/<project_id>/`，`submit` 写
  `inbox/<project_id>/<MFP-ID>.yaml`；生产 contract 不再接收新 MFP 正文；
  生产 `--local` 拒绝。旧 drafts/inbox 只读兼容。
- **BUG-0036 修复**：生产 `project_id` 按注册身份（install.yaml/workspace
  registry）解析，不由 contract 目录名推导（quant-contract→quant 不再发生）；
  namespace/drafts/inbox/find/cleanup 同源。T087 修复、T088 V1b 复验。
- 导入冲突：同 ID 同 digest no-op；不同来源/内容默认拒绝；`--renumber` 显式
  重编号并写 `original_id`/`source_project`，绝不覆盖。
- 去重键 `(project_id, mfp_id)`；`lifecycle` 可选块；import/archive 共享消费
  标记；archive index 按 lifecycle 派生（`mf dev improve index --rebuild`）；
  ledger `mfp.moved` 记录移动。
- `mf improve cleanup --project-dir <production-contract>` 与
  `mf dev improve reconcile` 默认 dry-run；`--apply` 需授权 + ledger，备份/
  可回滚，不删除非空内容。

## 3. state 投影与 rejected 返工

- rejected 不进入 `rework_tasks`/`next_action`（残留进 `stale_rework_tasks`）；
  `mf state show` 输出投影一致性检查；`mf state rebuild` 从 TASK/ledger 重建。
- worker 对 rejected `mf task rework` fail-closed；manager 用
  `mf task rework <id> --manager-decision --reason <原因>` 显式恢复（写 ledger
  `task.rework.override`，不改写历史 review）。

## 4. 归档 VR 与 doctor

- 新 VR ID 扫描活动 `verification/` + `archive/*/verification/`，归档后不复用。
- doctor phase 与 P1–P6 同源；P6 active/closed 不再误报。
- 归档 legacy `layer` 只 warning、不 FAIL、不改写；活动 VR 仍严格。
- 可选显式迁移：`mf verify migrate-archive VR-0001 --dry-run --mapping
  integration=design`；`--apply` 需 `--reason`，备份原文件 + ledger
  `verify.archive.migrated`。

## 5. 评审/验证读取链与 guard

- review 任务继承目标 must_read 只读范围（READ-LOG、预算内分段）；`--review-packet`
  只给索引；verify 任务用 `mf task check <id> -- <验收命令>` 受控执行（无 shell
  透传，写 evidence/READ-LOG/ledger）。
- guard 读/写分类（CHG-0034 最小门卫）：写目标只来自重定向/已知写命令目标
  参数；已知读参数与验收命令放行；未知形态 fail-closed；不防第三方、不追求
  shell 语义完备。
- R17：`cd`/`pushd` 目标目录纳入读授权，切换后裸文件名/裸源按当前 base 校验；
  无参数 `cd`/`cd -`/动态变量等无法证明时 fail-closed。
- R16 残余（用户接受，wontfix）：`+` 前缀 shell 选项（`bash +x
  ../outside.sh` 等）未识别为选项，相对 1.3.3 为新增越权通道；目标 R4/1.3.6，
  `BUG-0034` 跟踪；V1 复验不作为 F4 失败项。
- BUG-0035（open，major，既有观察）：launcher chdir（`env -C`/`sudo -D`）
  不更新读 base，裸文件名校验缺口；相对 1.3.3 为既有读通道，1.3.5 未修复。
- bug verify/close 先比 `fix_session` 再比唯一 viewer identity；同 session 拒绝。

## 6. maintainer 安装（MFP-0133）

- **A. 已接入项目根追加**：`mf install claude --agent maintainer`；安装
  manager/maintainer/reviewer，根默认 agent 仍 manager，CLI 提示 standalone。
- **B. standalone（推荐用于 maintainer 会话）**：

  ```bash
  mf install claude --agent maintainer \
    --project-dir <root>/.meta-flow/maintainer \
    --workspace-root <root> \
    --contract-dir <root>/<项目名>-contract \
    --force
  ```

  在 `<root>/.meta-flow/maintainer` 启动会话；`mf role --json` 预期
  `role=maintainer`、`install_scope=maintainer-standalone`。
- 未接入项目自动落位 `<root>/.meta-flow/maintainer`；`mf workspace init/attach`
  后 `mf upgrade` 回填身份。

## 7. 1.3.5 未交付项与已知问题（不得宣称完成）

- **T057 B-push / MFP-quant-lab-0023 延后**：`mf improve push` 与 quant B-push
  不在 1.3.5；生产 MFP 推送仍走全局 inbox + meta-flow maintainer 导入/归档。
- **归档 VR legacy warning**：按设计只 warning；可用 `mf verify migrate-archive`
  显式迁移。
- **R16 `+` 前缀 shell 选项残余**：用户接受（user + manager），R4/1.3.6，
  `BUG-0034` 跟踪。
- **BUG-0035（open，major，既有观察）**：launcher chdir 裸文件名校验缺口，
  相对 1.3.3 为既有读通道，1.3.5 未修复。
- **V1 → V1b**：V1 首轮 NEEDS_REWORK（BUG-0036）已由 T087/T088 修复并以 V1b
  复验 PASS（含 quant-lab-r2 UAT）；UAT 最终门由发布门确认，本文不声称 L3/
  用户验收已完成。
- 1.3.2/1.3.3 已接受风险不变（preflight 记录非防篡改、MFP-0011 并行快照、
  宿主 `worktree.bgIsolation` 语义、BUG-0026/0019/0020 等继续按 R4 处理）。

## 8. 记录/边界与回滚

- preflight 记录边界与 1.3.2/1.3.3 相同：发布状态新鲜度/防误操作门，**不是
  防篡改安全边界**（同一 OS 用户；签名/密钥锚留 R4）；失败记录用
  `mf release preflight --reset --version 1.3.5 --reason ...` 审计化清除。
- 回滚：MFP 生命周期/state/归档 VR 为增量/可选字段；回退代码或删除配置；
  `mf state rebuild` 可重建投影；cleanup 默认 dry-run，非空内容不删除；
  maintainer standalone 可 `mf uninstall claude --project-dir
  <root>/.meta-flow/maintainer`；发布回滚=重装 1.3.3 + `.bak` 恢复；不回退远端
  commit/tag，不得 force push。回滚后重跑 doctor/skill validate 与两次 upgrade
  dry-run（mutations=0）。
