# UPGRADE 1.3.5 — MFP 生命周期、state 投影、归档 VR 与评审读取链

**状态**：随 1.3.5 交付；对应 REQ-0030/0031/0032 与用户 2026-12-10 范围决策
（U1–U9，Tier A+B）。本文以 `docs/UPGRADE-1.3.3.md` 为基线，说明 1.3.5 的行为
变化、升级步骤、未交付项、已知观察与回滚；发布动作（freeze/preflight/
安装升级 smoke/annotated tag/push）仍需按发布清单与用户显式授权由 maintainer
执行。发布版精炼指南见 `release/UPGRADE-1.3.5.md`。

1.3.4 已跳过（用户 2026-12-10 决定）；升级路径为 1.3.3 → 1.3.5，1.3.5 无数据
迁移，旧数据按只读兼容处理。

## 1. 升级步骤

1. `mf dev install --yes`：刷新全局工具；同版本号源码迭代必须带
   `UV_NO_CACHE=1`/`--reinstall`，并由安装后自检确认 `mf --version` 为 1.3.5。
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
7. `mf release freeze --version 1.3.5 --task R3-P4-T091`（legacy 单 release
   任务，CHG-0035；T085 S1/S2 交付物复用）→
   `mf release preflight --version 1.3.5 --source-dir <交付库>`；通过后创建/
   推送 annotated tag `v1.3.5` → `mf release check --version 1.3.5
   --require-tag`。顺序不得颠倒：preflight 依赖 freeze 生成的发布清单
   `release/RELEASE-1.3.5.yaml`。
8. 发布 smoke 引用真实 workspace 路径、命令、退出码与 preflight 记录路径/
   digest；1.3.3→1.3.5 真实升级与幂等为必做项，覆盖 workspace 注册的 8 个安装点
   （meta-flow 自身与 quant-lab-r2）。

## 2. MFP 生命周期（MFP-0053/0064/0030/0014/0013-B2）

### 2.1 ID 命名空间与路径

- meta-flow 项目：`MFP-<seq>`；生产项目：`MFP-<project_id>-<seq>`（`project_id`
  原样保留，允许连字符；`MFP-<seq>` 在 create/validate/import 拒绝）。
- 生产 `mf improve new` 写全局
  `~/.meta-flow/improvements/drafts/<project_id>/`；`submit` 写
  `~/.meta-flow/improvements/inbox/<project_id>/<MFP-ID>.yaml`；生产 contract
  不再接收新 MFP 正文（ROLE-R20 保持）；生产项目 `--local` 拒绝并提示全局 drafts。
- **身份解析（BUG-0036，blocker，已修复）**：生产 `project_id` 一律按注册身份
  （install.yaml / `.meta-flow/workspace.yaml` / workspace registry）解析，
  **不由 contract 目录名推导**；例如 `quant-contract` 不再被误判为 `quant`。
  namespace、drafts/inbox、find、cleanup 目标与错误提示同源。T087 修复、
  T088 V1b 非修复者复验（verified，含 quant-lab-r2 UAT）。
- 旧 drafts/inbox 路径只读兼容，不回写历史；依赖旧路径的脚本需按 1.3.5 调整。

### 2.2 导入冲突与重编号

- 同 ID 同 digest：no-op；同 ID 不同来源/内容：默认拒绝（rc≠0）；
  显式 `--renumber`（`mf improve import --from <src> --renumber --reason <原因>`、
  `mf dev improve import <ref> --renumber --reason <原因>`）才重编号，写
  `original_id`/`source_project`/`renumbered_at`，绝不覆盖已有包。
- 合法项目限定 ID（含连字符）原样保留；跨项目同号按项目限定 ID 并存。
- 写目标前统一校验（同 digest no-op、冲突拒绝、`--renumber` 映射）；失败不写
  目标，不产生半成品。

### 2.3 消费/去重、移动登记与清理

- 去重键 `(project_id, mfp_id)`；MFP 可选 `lifecycle` 块；import/archive 共享
  消费标记，重复执行幂等；archive index 由 `lifecycle_status` + `resolution`
  派生（必要时 `mf dev improve index --rebuild`），不再固定 `archived`。
- append-only ledger `mfp.moved`：mover_role/source_project/mfp_id/action/
  target_project/target_dir/status/at/dedupe_key（submit/import/archive/update/
  sync/renumber/cleanup）。
- 原生清理/对账（默认 dry-run，不手工 `rm`/绕过 guard）：
  - `mf improve cleanup --project-dir <production-contract>`：报告错位/错号的
    生产 MFP；`--move-to-drafts` 移动非空包（重命名并写 original_id）；
    `--discard-empty` 仅删除 skeleton；`--apply` 需 `--authorized-by` +
    `--reason` 并写 ledger，失败保留原文件。
  - `mf dev improve reconcile [--source <源码目录>]`：报告重复/冲突/缺失消费
    标记/index 漂移；`--apply` 需 maintainer + 授权 + ledger，补消费标记、移动
    重复项、重建 index，保留备份与回滚依据，不删除非空内容。

## 3. state 投影与 rejected 返工（quant-lab-0029）

- `rework_tasks`/`next_action` 只包含 `status=rework` 且关联 review 当前为
  NEEDS_REWORK 的任务；**rejected 不进入**（历史残留放 `stale_rework_tasks`
  提示，不进入 next_action）。
- `mf state show` 增加投影一致性检查：与 TASK/ledger 不一致时输出
  `投影不一致` + 期望/实际/修复建议；必要时 `mf state rebuild`（从 TASK/ledger
  重建，幂等）。
- worker 对 `rejected` 任务执行 `mf task rework` 会 fail-closed；manager 显式
  裁决：`mf task rework <id> --manager-decision --reason <原因>`（校验 review
  仍 NEEDS_REWORK、整改项在范围内，写 ledger `task.rework.override`，不改写
  历史 review）。旧任务（无 review/无 pipeline）保持只读兼容。

## 4. 归档 VR legacy 与 doctor（0021-C/0081）

- `mf verify record` 分配新 VR ID 时扫描活动 `verification/` 与
  `archive/*/verification/`，归档后不再复用已归档 ID。
- doctor phase 与 `state.VALID_PHASES` 同源（P1–P6）；P6 active/closed 不再
  误报；P7/p6/随机值仍 FAIL。
- doctor 对活动 `verification/` 仍按当前 schema 严格校验；对
  `archive/*/verification/VR-*.yaml` 的 legacy `layer`（如 `integration`）只给
  warning，不加入 errors、不改变退出码，默认不改写历史数据。
- 显式迁移（可选）：

  ```bash
  mf verify migrate-archive VR-0001 --dry-run --mapping integration=design
  mf verify migrate-archive VR-0001 --apply --mapping integration=design --reason "<原因>"
  ```

  迁移前备份原文件，写 ledger `verify.archive.migrated`；无 `--apply` 不改写；
  未知 layer 无映射时报告/BLOCKED。新记录必须使用当前 schema。

## 5. 评审/验证读取链与 guard（0129/0131/0128/0045 + 本地 0005/0006/0007）

- **review 任务**：start 时继承被评审任务的 `inputs`（must_read）与
  `review.scope` 到只读 `review.inputs`；`mf task show <review-id>
  --review-packet` 只列路径/大小/digest 索引；`mf context expand` 在范围内可用
  并写 READ-LOG，超预算用 `--start/--end/--max-bytes` 分段。
- **verify 任务**：从被验证目标推导 `verify_scope`（只读）；受控执行通道
  `mf task check <id> -- <验收命令>`（只接受 acceptance/verify 或 pytest/ruff/
  uv run 验证命令，无 shell 透传，写 evidence/READ-LOG/ledger）。
- **guard 读/写分类（CHG-0034 最小门卫）**：写目标只来自重定向与已知写命令的
  目标参数；已知读参数/只读命令放行；allowed_paths 内 >64KB 文件的
  `mf context expand` 与验收命令放行；未知命令/参数/解释器 heredoc/
  `python -c`/sed/awk 等无法证明形态一律 fail-closed 并给提示（不静默放行）。
  该门卫只防 meta-flow 自家子 agent 误操作/角色混淆，**不防第三方攻击、不追求
  shell 语义完备性**；详见 `docs/GUARD-READ-WRITE-1.3.5.md`。
- **R17**：`cd`/`pushd` 目标目录纳入读授权；切换后裸文件名、`bash -c` 内层
  裸名与 `cp/mv` 源/`dd if=` 裸源按当前 base 校验；无参数 `cd`/`cd -`/动态变量/
  未知选项/`popd` 无法证明目标时 fail-closed。
- **R16 残余（wontfix，1.3.5）**：`+` 前缀 shell 选项（如 `bash +x
  ../outside.sh`、`bash +x -c '…'`）未被识别为选项，`+x` 被当作脚本 token；
  相对已安装 1.3.3 为新增越权读/写/执行通道。用户 2026-12-10 显式接受
  （接受人 user + manager），目标 R4/1.3.6，由 `BUG-0034` 跟踪；V1 复验不作为
  F4 失败项。
- **BUG-0035（open，major，既有观察）**：launcher chdir
  （`env -C/--chdir`、`sudo -D/--chdir`）当前不更新读 base，裸文件名校验缺口
  （R17 同类但未覆盖）；相对已安装 1.3.3 为既有读通道、非 1.3.5 新增；1.3.5
  未修复（无 fix_task），作为已知观察留待后续 triage/修复。
- **独立性**：任务级 review 要求 `implemented_by`/`implemented_session_id`，
  同 session 拒绝；bug verify/close 先比 `fix_session` 再比唯一 viewer identity，
  同名不同 session 允许并写 ledger，同 session 拒绝。

## 6. maintainer 安装（MFP-0133）

- **方案 A：已接入项目根追加**：`mf install claude --agent maintainer`。安装
  manager/maintainer/reviewer 三个 agent，项目根默认 agent 仍为 manager；CLI
  会明确说明并提示 standalone。适用：根仍由 manager 管理，只需 maintainer
  提示词/脚本可用。
- **方案 B：standalone（推荐用于 maintainer 会话）**：

  ```bash
  mf install claude --agent maintainer \
    --project-dir <root>/.meta-flow/maintainer \
    --workspace-root <root> \
    --contract-dir <root>/<项目名>-contract \
    --force
  ```

  在 `<root>/.meta-flow/maintainer` 启动会话；`mf role --json` 预期
  `role=maintainer`、`install_scope=maintainer-standalone`、
  `identity_status=complete`（未回填身份为 pending）。
- 未接入项目执行 `mf install claude --agent maintainer --project-dir <root>`
  保持自动落位 `<root>/.meta-flow/maintainer`；`mf workspace init/attach` 后
  `mf upgrade` 回填 `project_id`/`project_kind`。**不要**在项目根用 maintainer
  受管块替换 manager 的 CLAUDE.md/settings。

## 7. 1.3.5 缺陷修复与验证口径

- **BUG-0036（blocker，已修复/verified）**：生产 `project_id` 按 contract 目录
  名推导（quant-contract→quant）与注册身份 quant-lab 不符，导致 MFP 写入错误
  命名空间、存量 MFP 被跨项目拒绝、cleanup 迁移目标错误；改为按注册身份解析。
  T087 修复、T088 V1b 非修复者复验（含 quant-lab-r2 真实 UAT：new/submit/find/
  cleanup）。
- **V1 → V1b**：1.3.5 独立验证 V1（R3-P4-T078）首轮 NEEDS_REWORK（BUG-0036）；
  T087 修复后 T088 V1b 复验 PASS，作为发布门输入。本文不声称 L3/用户验收已完成，
  UAT 最终门由发布门确认。
- **测试/静态检查**：1.3.5 S1 全量 `uv run --frozen pytest -q` 与
  `uv run ruff check` 通过；证据见 R3-P4-T085 任务 bundle `evidence/`。

## 8. 1.3.5 未交付项与已知问题（不得宣称完成）

1. **T057 B-push / MFP-quant-lab-0023 延后**：受控 MFP 推送 `mf improve push`
   与 quant B-push 不在 1.3.5；生产项目 MFP 推送仍走本地
   `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer
   `mf dev improve import/archive` 导入/归档；发布/验收不得把该项记为完成。
2. **归档 VR legacy warning**：历史归档 `layer` 只 warning、不 FAIL、不自动
   改写；如需统一 schema 用 `mf verify migrate-archive` 显式迁移。
3. **R16 `+` 前缀 shell 选项残余**：用户已接受（user + manager），目标
   R4/1.3.6，`BUG-0034` 跟踪；发布说明持续披露。
4. **BUG-0035（open，major，既有观察）**：launcher chdir 不更新读 base，
   相对 1.3.3 为既有读通道，1.3.5 未修复；不构成本次发布门失败项。
5. **release 链 dogfood**：1.3.5 发布任务按 `pipeline: release`
   （S1 prepare → S2 review → S3 publish → S4 smoke → S5 final-review）执行；
   任一步失败按发布任务记录停止/返工，不得跳过阶段。
6. 1.3.2/1.3.3 已接受风险不变（preflight 记录非防篡改（签名/密钥锚留 R4）、
   MFP-0011 并行快照（P5）、宿主 `worktree.bgIsolation` 语义、1.3.1 W4
   PASS_WITH_RISK、BUG-0026/0019/0020 等继续按 R4 处理）。

## 9. 回滚

- MFP 生命周期：1.3.5 为增量/可选字段/命令；回退代码即可恢复旧路径行为。
  旧 drafts/inbox 只读兼容，不回写历史；cleanup 默认 dry-run，误操作前可用
  `--dry-run` 复核，非空内容不删除。
- state/rejected 返工：投影不一致时 `mf state rebuild`；manager 显式恢复通道
  保留；不改写历史 review/ledger。
- 归档 VR：默认不改写归档数据；`migrate-archive` 有备份与 ledger，可按备份
  回滚；活动 VR 仍严格校验。
- guard：分类放宽只影响可证明形态；未知形态 fail-closed；R16 残余不因回滚
  改变（已接受风险）；回滚后重跑 guard 负向回归。
- maintainer 安装：恢复旧模板后 `mf bootstrap --force` + `mf upgrade`；
  standalone 目录可 `mf uninstall claude --project-dir <root>/.meta-flow/maintainer`。
- 发布回滚：重装 1.3.3 + `.bak` 恢复；不回退远端已推送的 commit/tag，不得
  force push；回滚后重跑 `mf doctor --global`、`mf doctor --path`、
  `mf skill validate`，并连续两次 `mf upgrade --dry-run` 确认
  `plan.mutations=0`。

## 10. 已知风险与边界

1. **生产 MFP 路径/ID 变化**：依赖旧路径/旧 ID 的脚本需按 1.3.5 调整；旧数据
   只读兼容。
2. **导入默认拒绝**：同 ID 不同来源/内容默认失败；错误信息给 `--renumber`，
   同 digest no-op，不覆盖。
3. **rejected rework 语义变化**：worker 只 fail-closed；manager 显式通道保留；
   回归 S1–S7。
4. **归档 VR 宽松仅限 archive**：活动 VR 仍严格；迁移必须显式 `--apply`。
5. **guard 分类放宽形成新绕过的风险**：安全卡 + 负向矩阵 + 独立评审；未知形态
   fail-closed；V1/V1b 复验；R16 残余与 BUG-0035 观察已披露。
6. **读取链扩大泄露**：只读、目标 must_read/review_scope/verify_scope、
   READ-LOG、预算；越界拒绝。
7. **发布动作未完成**：本文与 1.3.5 发布说明均不构成已发布声明；freeze、
   preflight、真实 1.3.3→1.3.5 安装升级 smoke、annotated tag、push 与终审由
   maintainer/manager 按发布步骤表在用户授权后执行。
