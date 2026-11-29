# Changelog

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
