# Changelog

## 1.5.2（待发布）

- 新增 `mf recovery`。R5 旧库与新版不兼容时，可先列出未完成事项，经独立签名批准后封存旧库、切换到空库，再核对新任务是否覆盖原待办。
- 修复旧版 R5 本机恢复时误拒绝有效续办凭据的问题。使用原始快照和导入任务重放验证 GoalView 的视图序号，保留主库序号与记录数检查。
- 修复 BUG-0048。独立 Reviewer 可通过文件守卫和 `mf context expand` 只读核对本轮提交与指定输入，无需领取实施租约。契约库中的 Designer 技能仅允许读取复核阶段逐项列明的标准技能文档。

## 1.5.1 — 2026-12-27

- 修复 R5 任务派发、双宿主角色绑定和日常操作误拦截，改进本机恢复诊断。
- 收紧外部动作与会话授权范围。升级注意事项见[发布说明](RELEASE-NOTES.md)。

## 1.3.8 — 2026-12-23

- Manager 在对话或报告中用一页说明长期目标、本轮成果、差距、下一步与责任人、待用户决定的事项。
- Designer 按客户场景比较三档验证投入，说明误用、恢复、保留与省略的检查及结束条件。
- 修复 BUG-0041，补齐两个角色和六项技能的内嵌模板。见[发布说明](RELEASE-NOTES.md)和[升级指南](docs/UPGRADE-1.3.8.md)。

## 1.3.7 — 2026-12-23

- 校验工作区和契约库绑定，拒绝与当前绑定冲突的旧会话锚点。
- 校正任务状态展示，阻止派发已被替代的任务，新增 `mf task supersede`。
- 将标准文件打入 wheel，升级时保留定制标准，并提供 `.new` 供合并。
- 增加 Codex 安装入口，调整守卫检查和 YAML 读取。详见[发布说明](RELEASE-NOTES.md)。

## 1.3.6 — 2026-12-13

R3 P4 维护发布（1.3.6 变更包：安全提示词/证据治理/模板治理/发布链；
R3-P4-T099–T114）。完整内容见 [RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- 安全提示词与标准（T099）：agents 安全摘要分级、`security-review` 技能、
  DISPATCH/TASK/VERIFICATION 模板安全/证据字段、`templates/standards`
  （SECURITY/AGENT-SKILL-CONTRACT/IMPROVEMENTS/SECURITY-CARD v3/
  NEGATIVE-MATRIX）。
- 证据治理（T103，0143/0142/0133）：submit `evidence_summary`、standalone
  verify evidence bundle 基座、fix 任务前置 verify evidence 受控读取、
  `mf doctor process` 阈值。
- MFP 分层与 inbox 治理（T104，0009/0147）：契约/传递/实施三字段层；
  `mf dev improve migrate-shards`/`reconcile`；源码 inbox 扁平布局。
- 全局模板治理（T107/T114，0145/MFP-0151）：模板版本头；`mf upgrade
  --dry-run` 受管文件三态与 `diff_summary`/`sidecars`；`doctor --global`
  模板版本报告；`bootstrap` 源模板文件优先于内嵌常量。
- 发布链（T101）：release pipeline S3 freeze 窗口、聚合门放宽与审计、
  发布单卡、release scope 一次授权覆盖 freeze/tag/push/install-smoke/upgrade。

### Changed

- 任务状态机与派发/评审链（T100；0134+0069+0135+0136+0137+0130）。
- 并行快照最小隔离与 status manager-pending（T105；0011+0044）。
- archive move 受控授权（T106；0036）；跨 PC 路径可移植（T108；0146）。
- 1.3.6 变更包编号 0145/0146/0149/0150/0152/0153 的说明与残余见
  RELEASE-NOTES known issues；T107 以 T114 闭环。

### Fixed

- BUG-0035/MFP-0052（T102）：guard launcher chdir（`env -C/--chdir`、
  `sudo -D/--chdir`）更新读 base；外部动作 deny-with-hint；BUG-0035 closed
  verification。
- BUG-0037（T113）：workspace scope submit 快照误判全部文件越界；改为只校验
  活动窗口内实际变更并豁免只读项目；external 终关待用户确认
  （`pending_user_close`）。
- 全量回归唯一基线漂移：`templates/RELEASE.md` 与 contract 模板不一致
  （缺全局模板校验清单行），已同步（R3-P4-T112 S1）。

### 未交付 / 已知问题（不声称完成）

- BUG-0034 残余（R16 `+` 前缀 shell 选项，wontfix）沿用披露，接受人
  user+manager，目标后续版本。
- MFP-0124 按 R3 计划排期；MFP-0146 随 T108 实施，残余由发布门复核。
- 1.3.2/1.3.3/1.3.5 已接受风险不变（preflight 记录非防篡改、MFP-0011
  并行快照、宿主 `worktree.bgIsolation` 语义等）。

## 1.3.5 — 2026-12-11

R3 P4 维护发布（REQ-0030/0031/0032；跳过 1.3.4，用户 2026-12-10 决定；
Tier A+B）。完整内容见 [RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- MFP 生命周期（0030/0053/0064/0014/0013-B2）：生产 `MFP-<project_id>-<seq>`
  ID 与 `~/.meta-flow/improvements/drafts|inbox/<project_id>/` 路径；导入冲突
  默认拒绝 + `--renumber`（original_id/source_project，不覆盖）；消费/去重
  `(project_id, mfp_id)`；`mf improve cleanup` 与 `mf dev improve reconcile`
  （默认 dry-run，`--apply` 需授权 + ledger）；ledger `mfp.moved`；archive
  index 由 lifecycle 派生。
- state 投影（quant 0029）：rejected 不进入 `rework_tasks`/`next_action`；
  `stale_rework_tasks`；`mf state show` 投影一致性检查；`mf state rebuild`。
- 归档 VR/doctor（0021-C/0081）：VR ID 扫描 archive；doctor P1–P6；归档
  legacy layer warning；`mf verify migrate-archive`（dry-run/apply，备份 +
  ledger）。
- 评审/验证读取链与 guard（0129/0131/0128/0045 + 本地 0005/0006/0007）：
  review 继承目标 must_read 只读范围与 READ-LOG；`--review-packet` 索引；
  verify `verify_scope` 与 `mf task check <id> -- <验收命令>`；guard 读/写
  实参分类与 expand/验收命令放行；bug viewer 按 fix_session/唯一 identity。
- maintainer-standalone（0133）：已接入项目根只追加 maintainer agent（根默认
  agent 仍 manager）并提示 standalone 命令；未接入项目保持自动落位；文档见
  `docs/USER-MANUAL-1.3.5-UPDATES.md`。
- F1 生产 `project_id` 按注册身份解析（install.yaml / workspace registry），
  不再由 contract 目录名推导（BUG-0036，blocker；T087 修复、T088 V1b 非修复者
  复验 verified，含 quant-lab-r2 UAT）。

### Changed

- rejected 任务：worker `mf task rework` fail-closed；manager
  `mf task rework <id> --manager-decision --reason <原因>` 显式恢复。
- 生产 MFP new/submit 路径与 ID 命名空间变化；旧 drafts/inbox 只读兼容。
- 归档 VR legacy 仅 archive 宽松、活动仍严格、默认不改写。
- guard 按 CHG-0034 最小门卫口径（不防第三方/不完备）；R17 `cd`/`pushd` 目标
  与切换后裸文件名/裸源纳入读授权校验；R16 `+` 前缀 shell 选项为已接受残余
  （wontfix → R4/1.3.6，接受人 user+manager，BUG-0034）。

### 未交付 / 已知问题（不声称完成）

- T057 B-push 与 MFP-quant-lab-0023（quant B-push）延后；`mf improve push`
  仍不可用，推送走全局 inbox + meta-flow maintainer 归档。
- 归档 VR legacy warning（按设计；可用 migrate-archive 显式迁移）。
- R16 `+` 前缀 shell 选项残余：相对 1.3.3 的新增越权读/写/执行通道，用户
  2026-12-10 接受（user+manager），目标 R4/1.3.6，BUG-0034 跟踪。
- BUG-0035（open，major，既有观察）：guard launcher chdir（`env -C/--chdir`、
  `sudo -D/--chdir`）不更新读 base，裸文件名校验缺口（R17 同类未覆盖）；
  相对 1.3.3 为既有读通道，1.3.5 未修复（无 fix_task）。
- UAT/验证口径：V1 首轮 NEEDS_REWORK（BUG-0036）已由 T087/T088 修复并以
  V1b PASS（含 quant-lab-r2 UAT）；UAT 最终门由发布门确认。

## 1.3.3 — 2026-12-10

R3 P4 维护发布（REQ-0032：watch 终态、生产 maintainer 与任务链；用户 D1-3/D1-4
将 pipeline 并入本版本）。完整内容见 [RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- `mf task watch` 终态分类（terminal/timeout/status_changed/stuck/
  stale-heartbeat/done-without-submit）、非终态不再 exit 0、
  `--until-terminal`/`--terminal-states`/`--until-stage`；rework 后
  heartbeat/lease 一致（lease 为权威，旧 heartbeat 判 stale-heartbeat）。
- 任务链 pipeline 一等对象 + 阶段执行单元：schema/状态机/阶段 lease/
  allowed_paths/ledger/CLI/guard/packet；`mf task show --stages`、
  `--packet --stage`、`mf task list` chain 标注、`mf task summary`/`graph`
  链视图。
- `mf task create --pipeline {single,implement-review,fix-verify,design-review,
  release}`；默认不再机械创建 review 任务，`--legacy-separate-review` 一版
  兼容；多轮评审要求本轮 `review.md`/`review-handoff.md` 已更新。
- 生产 maintainer 按 `project_kind`（meta-flow/production/pending）渲染
  模板与职责；`mf upgrade` 重渲染、`doctor` 检查模板/身份/必需段落；
  `mf role --json` 输出 `identity_status`。
- `templates/DISPATCH-CARD.md` 与 manager 提示词补 `terminal_states`/
  `watch_until`/`watch_incomplete_action`/`watch_command`/`watch_log`/
  `watch_pid`。

### Changed

- watch 退出码：0 终态 submitted/accepted；2 blocked/rejected/cancelled；
  3 非终态/超时/status_changed/stale-heartbeat；4 stuck；5
  done-without-submit；6 无心跳/legacy；`rework` 2→3，
  `--legacy-exit-codes` 仅兼容 rework。
- 旧任务（无 pipeline）/旧 review 任务/旧 `release_steps` 只读兼容；
  `single` 为默认。

### Fixed

- BUG-0031（major）：全量回归 2 failed，watch stage 断言与 DISPATCH-CARD
  文案同步；独立复验通过。
- BUG-0032（major）：生产 maintainer guard 跨项目直写未被拒绝；补 guard
  隔离 + `mf role --json identity_status`；独立复验通过。
- BUG-0033（critical）：全量回归 25 failed（测试/模板未同步 + rework 路径
  TypeError）；修复后全量 895 passed/0 failed；独立复验通过。

### 未交付（不声称完成）

- REQ-0032 A5 受控 MFP 推送 `mf improve push`：T057 B-push 跳过
  （post-release），推送仍走全局 inbox + meta-flow maintainer 归档。
- MFP-quant-lab-0013 A8/A10/A11（移动登记/消费标记/对账）：T059 B-ledger
  defer 1.3.4。

### Residual risks

- watch 退出码/默认评审行为变化影响旧脚本/习惯（legacy 开关仅一版）；
  release 链 dogfood 或 legacy 回退由 manager 在发布门记录；1.3.2 及更早已
  接受风险不变（preflight 非防篡改、MFP-0011、BUG-0026/0019/0020 等）。

## 1.3.2 — 2026-12-07

R3 P4 维护发布（REQ-0031：1.3.2 方案 M：发布/升级链、派发批次与记录模式治理）。
完整内容见 [RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- `mf release preflight`：发布/升级固定清单（角色/授权/模板/版本/doctor/
  push guard 探针，fail-closed，24h 记录）；`--reset` 审计化清除失败记录并写
  ledger（MFP-0118/0126）。
- production 交付库 `delivery.yaml.version_sources`：`pyproject`/`source`
  相对路径或 `false`，源码目录按 `--source-dir` → release task → workspace
  注册表 → 旧名称回退解析（MFP-0119）。
- 后台 worker 安装 `worktree.bgIsolation=none` 项目级合并（fail-closed、
  不覆盖既有值、条件卸载）；派发卡共享 checkout 约束（MFP-0122）。
- BUG `triage` 三态（pending/scheduled/deferred/rejected/implementing）、
  `mf bug triage`、`--fixes` fail-closed、`next_action=triage_bug`、
  manager `bug-intake` 技能（MFP-0127）。
- 派发失败 fail-closed 处置树、派发卡角色锚点校验、交接「下一会话开场」与
  `/clear` 收口提醒、`mf doctor process` 门禁（MFP-0121）。
- `mf task create --from` 完整持久化 `allowed_paths`/`deliverables`/`inputs`，
  空路径/不可读 inputs 在 create/validate/start 拒绝或警告（MFP-0123）。

### Changed

- `workspace_upgrade` 覆盖 `<root>/.meta-flow/maintainer`；preflight 只对失败项
  打印 fix 并按固定修复顺序；补测过期/版本/digest/tag SKIP 路径（MFP-0126）。
- 安装镜像优先 `agents/*.md`，历史 `templates/agents/*.md` 备份 `.bak` 后清理
  （MFP-0125）。

### Fixed

- `mf upgrade` 升级 install.yaml 声明的全部 agents（含 reviewer）、回填
  workspace `project_kind`、maintainer 目录使用 `MAINTAINER_CLAUDE`（MFP-0111）。
- `mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局 agents/CLAUDE 模板，
  未定制旧版写 `.bak`、自定义写 `.new`；一次性迁移检测不依赖 manifest 版本
  （MFP-0115、BUG-0045）。
- 授权后的 annotated `v<version>` tag push 可用；push 解析忽略 shell 重定向/
  管道片段（MFP-0113/0114）。

### Residual risks

- preflight 记录非防篡改（同 OS 用户；签名/密钥锚留 R4，manager 接受）；
  MFP-0011 并行快照互污染仍按 P5（1.3.2 以写域不重叠缓解）；宿主
  `worktree.bgIsolation` 语义需升级复核；1.3.0/1.3.1 已接受风险不变。

## 1.3.1 — 2026-12-02

R3 P4 维护发布（REQ-0030：R3 上下文与文档冗余治理；SP-06 W1–W3）。完整内容见
[RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- `mf task heartbeat` / `mf task watch`：任务心跳（`heartbeat.json`，state
  working/waiting/long_tool/blocked/error/done，默认 working）与有界轮询
  （默认 notify-only；`--stop-on-stuck` 只停止 heartbeat.session_id 匹配的
  background agent）；`watch-report.json`/`stuck-report.md`；退出码 0/2/3/4/5/6。
- 后台派发卡模板 `templates/DISPATCH-CARD.md`；manager/worker/reviewer 会话边界与
  阶段点交接提示词/技能同步。
- P4/P5 单子项目轻量任务 spec_lite 派发（MFP-0068）：`spec_package: null` +
  `spec_lite`；`mf task create --spec-lite`；`mf design list/show/accept` 对
  P4/P5 DP-lite 兜底。
- 任务包 >64KB 大文件入口索引（行号/字节偏移）；`mf context expand`
  `--start/--end/--max-bytes` 分段与 READ-LOG。

### Changed

- task packet / review-packet 瘦身与证据组织 warning（不阻断提交/验证）。
- 读取策略：`.impl-wt` fail-closed；review_scope 继承目标任务 allowed_paths；
  review-packet 超预算输出 `## Truncation notice`。
- 角色提示词“工具输出与命令速查”；输出压缩规范与 W4 baseline/after 统计口径。
- 新增 1.3.1 专题文档（READ-POLICY/TOOL-OUTPUT/HEARTBEAT-WATCH/MAINTENANCE）；
  README/USER-MANUAL/CHANGELOG 与发布说明同步。

### Fixed

- F3：`docs/RELEASE-NOTES-1.3.0-DRAFT.md` 更正为 26 个工作项（32 个有效 MFP 记录
  合并），并标注历史草稿。
- F6：heartbeat `state=error` 归入 watch `blocked`（退出码 2）已文档化，与实现一致。

### Residual risks

- W4 独立验证 PASS_WITH_RISK；F1/F2 由发布门确认/接受；1.3.0 已接受风险
  （BUG-0026/0019/0020、F5/F7/F9、T014 R1–R4）不变。

## 1.3.0 — 2026-12-02

R3 首发：角色职责与流程可用性治理（REQ-0029；SP-01..SP-05）。完整内容见
[RELEASE-NOTES](RELEASE-NOTES.md)。

### Added

- 项目身份（project_id/project_kind）贯穿安装/任务/角色锚点；task kind→owner；
  review 独立性（不同 owner/session）；外部动作授权；designer grant。
- SP-02 GUARD / SP-03 STATE / SP-05 PROCESS 的路径解析、提交快照、submit/blocked
  与 review rework 规则。

### Changed

- install/upgrade 绑定回填与真实 contract 同步门禁；发布步骤表与 next_owner；
  会话内外部授权；生产 maintainer 隔离与 MFP 同步；READ-LOG 去 dirty。

### Fixed

- BUG-0021/0022/0023/0024/0025/0027 closed；W1 回归 11 项通过。

## 1.2.3 — 2026-11-29

### Added

- WIDP 交付件模板落盘：`RP.md`、`DTP.md`、`DESIGN-PACKAGE.md`（WIDP/SPM/
  `spec_acceptance`）、`SPEC-MODULE-MATRIX.md`、`TASK.yaml`（`spec_package`/
  `spec_ids`/`spec_lite`）、`WORK-PACKAGE.md`、`VERIFICATION-RECORD.yaml`、
  `RELEASE.md`（发布步骤表/next_owner）。
- 设计类技能：`design-intake`/`spec-authoring` 增补；新增
  `spec-package-authoring`、`spec-mapping`。
- 全局 skills 发现：`mf skill list/validate` 覆盖
  `~/.meta-flow/templates/skills/`（最低优先级，项目同名覆盖全局）。
- `mf upgrade --dry-run`：输出创建/更新/跳过/冲突计划，不写任何文件。

### Changed

- `mf bootstrap` / `mf upgrade` 对 standards/artifacts/skills 采用增量分发：
  缺失补齐、未修改旧版备份后更新、自定义不覆盖（`.new` + 报告）、只读报告、
  幂等；安装状态存 `<工作区根>/.meta-flow/template-state.yaml`（本机忽略）。
- DP 模板 front matter 规范化为工具字段 `requirements/mfps/specs/subprojects`，
  与 `mf design create`/`widp.validate_spec_packages` 对齐。
- skills 发现顺序：子项目 `skills/`、`templates/skills/` → contract `skills/` →
  全局（最低优先级）。
- 模板分发版本标记更新为 `2026-11-29.1`（standards 19 份、artifacts 25 份、
  skills 19 个，INDEX 除外）。

### Fixed（已发布热修复汇总）

- 1.2.1 / MFP-0067：`mf phase enter <P>` 可在 `active-empty` 阶段转非空；
  `mf roadmap plan --activate` 新路标 P1 默认可建任务；空阶段残留 PLAN/任务
  fail-closed 告警。
- 1.2.2 / BUG-0009 扩展：manager 自持 `review/verify/document/decision` 卡可
  `task start/submit/reject/withdraw`（实现/设计任务仍 worker/designer-only）；
  自动 review 卡 ownership 与 `reviewer_role` 一致；新增 `kind: decision`。

## 1.2.2 — 2026-11-29

### Fixed

- BUG-0009 扩展：manager 自持 `review/verify/document/decision` 任务可
  `task start/submit`（实现/设计任务仍 worker-only，manager 不自验收实现）；
  manager 仅验收独立 worker 评审，worker/designer 不得冒充 manager。
- BUG-0009 扩展：ready 状态的自持卡可 `task reject/withdraw` 取消（review 卡置
  cancelled 并解除目标评审门），修复“ready 不能 accept/reject”死锁。
- BUG-0009 扩展：自动生成 review 卡 ownership 与 `reviewer_role` 一致
  （design→manager，其余→独立 worker）；新增 `kind: decision`（默认 manager）。
- `mf task validate` 校验 review 卡执行者与目标 reviewer_role；`mf task prompt`
  输出 manager 自持任务/取消卡指引；state rebuild 与 ledger 对账通过。

## 1.2.1 — 2026-11-29

### Fixed

- MFP-0067：`mf phase enter <P>` 在当前 `active-empty` 阶段不再幂等 no-op，
  而是追加 `phase.enter<empty=false>` 事件并转非空（`--reason` 写入 ledger 与
  `phase_history`），解锁“先声明空阶段、后发现增量”的合法开工路径；已
  `exited/passed/skipped` 阶段仍不可重入，`--force` 不绕过。
- MFP-0067：`mf roadmap plan <R> --activate` 重置 `phase_empty=false`、清理
  `last_phase_gate` 并重建当前路标 `phase_history`；新路标 P1 默认可建任务。
- MFP-0067：空阶段残留 PLAN/任务时 `mf phase show`/`mf doctor` 给出 fail-closed
  告警（不删除、不判脏数据）；`mf phase exit --empty` 对 PLAN 追加 warning。
- 阶段历史事件带 roadmap 标识，P6 关闭检查与 `phase show` 按当前路标隔离。

## 0.1.1 — 2026-11-23

### Added

- Claude Code `PreToolUse` hook (`mf hook pretool`) with role-aware Read/Write/Edit path guards.
- Hook installation in project `.claude/settings.json`, removed on uninstall.
- Hot/cold context tiers in `CONTEXT-POLICY.yaml`.
- Hot context size reporting and manager read budget enforcement.
- Requirement list/trace defaults scoped to the current roadmap, with `--all` and `--limit`.
- Bug/verification list defaults scoped to the current roadmap, with `--all`.
- Knowledge hot summary (`KNOWLEDGE.md`) and cold lessons (`LESSONS.md`); task packets only inject hot knowledge.
- Tail-based `mf log` and `mf context log` reads.
- `state.truncate` audit events and truncation metadata.
- Archived requirement snapshots on roadmap close.

### Fixed

- Phase exit/enter and P5 user-gate enforcement.
- Release freeze and roadmap close require the P5 exit gate.
- CLI role guard for manager/worker/maintainer commands.
- `allowed_paths`/`forbidden` enforcement using git diff and worktree snapshots.
- Dependency, wave-conflict, and lease checks on task start.
- Review verdict integrity and critical-task user acceptance.
- State rebuild from ROADMAP/tasks/handoff when `current.json` is missing.
- Version close now moves verification, bugs, and release manifests into archive.
- Requirement tracing includes archived tasks, verification, and bugs.
- `verify record --result PASS` moves bugs to `verifying` instead of closing them.
- Aligned `CONTEXT-POLICY.yaml` with the `<project>-contract/` layout.
