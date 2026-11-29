# Changelog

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
