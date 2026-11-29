# 1.2.0 发布说明（T008 准备稿；已并入根 `RELEASE-NOTES.md`）

> 状态：2026-11-29 已并入根 `RELEASE-NOTES.md` 的 `## 1.2.0` 小节；本文件保留
> 为 T008 准备/评审追溯，不再单独维护。根 `RELEASE-NOTES.md` 是发布说明唯一真相，
> `mf release check` 的 `release_notes` 检查读取根文件。

## 1.2.0（V1/R2 首发，P3 发布候选）

- 版本：1.2.0（V1/R2）
- 日期：2026-11-29
- 路标：R2（P3）；契约：meta-flow-contract R2/P3
- 状态：**P3 发布候选**。版本单源已统一为 1.2.0（`pyproject.toml`、
  `src/meta_flow/__init__.py`、`delivery.yaml`）。P3 退出记录用户发布授权后，
  由 maintainer 执行正式 `mf release freeze --version 1.2.0 --task R2-P3-T008`、
  安装/升级 smoke、commit/tag/push；P3 active 期间不正式 freeze。
- 范围：REQ-0028《统一 R 版本发布列车生命周期 P1–P6（取消 flow_profile）》；
  CHG-0012（发布列车/flow_profile 退场）、CHG-0013（WIDP/发布调整）；
  MFP-0065（工具改造）。
- P3 任务：R2-P3-T001–T010（SP-01..06 + SP-04 独立验证 + release）。

### Added

- **P1–P6 固定阶段**（T001）：`mf phase show/enter/exit/review` 支持 P1–P6；
  P6 关闭门可进入/退出；P1–P5 可显式 `--empty` 空阶段（不建任务/PLAN/REPORT）；
  P6 不可为空；阶段单向推进、不可跳阶。
- **发布校验与记录**（T002）：`mf release freeze` 按 `x.y.z = V.R.patch` 校验，
  R2/1.2.0 不要求 `--force`；`mf release list/show/check`；
  manifest schema 2（`kind` / `branch` / `commit` / `worktree_dirty` /
  `maintenance_branch` / `release_task` / `approved_by`）；正式发布必须
  `--task <release-task>` 且任务 `release_version` 匹配、状态 accepted/submitted。
- **P6 关闭门**（T003）：`mf roadmap close` / P6 退出检查任务、REQ、BUG、
  发布证据、可选合并证据、归档与 main 交接；关闭后不自动激活下一 R。
- **branch-aware**（T004/T009）：`mf status`、`mf task prompt/packet` 显示
  roadmap/version/branch；`mf task start/rework` 观察并记录
  `branch`/`base_commit`/`branch_history[]`；`mf release freeze` 记录 branch/commit；
  维护分支 `r{roadmap}-maint` 需用户 `mf roadmap branch --use ... --approved-by`；
  guard 对可证明解析的 `git push` 只允许当前分支（fail-closed 可证明范围）。
- **WIDP 工具**（T006/T010）：DP front matter `spec_packages`/SPM 解析与校验；
  TASK `spec_package` 必须引用 accepted SP；SP→IT 派发、SP 唯一子项目、
  SPM 无孤儿、P2 空→P3 空、P2 退出 SP accepted 校验（R3+ 工具强制，R2 人工
  accepted 过渡）；模板/契约模板嵌入 `spec_package`/`spec_packages`/
  `spec_acceptance` 字段。
- **规范/模板同步**（T007）：VERSION/PHASE/ROADMAP/REQUIREMENTS/TASK-CARD
  与角色/技能/工作包文档同步到 P1–P6 + WIDP；交付库模板与 skills 同步。

### Changed

- R2+ 不再使用 `flow_profile`/`phase_plan` 阶段门禁；`mf roadmap classify`
  对 R2+ 活动路标非 0 退出并提示使用固定 P1–P6；`roadmap_kind` 仅用于报告。
- 发布与关闭分离：P3 发布 `x.y.0`，P4/P5 发布 `x.y.z`，P6 只关闭不发布。
- P4/P5 每次 `x.y.z` 一个 release task + 单独用户发布授权；P5 只接受 BUG，
  新需求/feature MFP 转下一 R。
- 发布分层：`x.y.0` 首发/安装面/工具链由 maintainer 发布；P4/P5 常规
  `x.y.z` 可由 manager 直发（用户授权、`mf release check` 通过、不改功能源码）。

### Fixed

- `mf release freeze` 的版本校验由旧规则 `R{n}=MAJOR n` 修正为
  `x.y.z = V.R.patch`，修复 R2/1.2.0 被错误拒绝的问题（MFP-0065）。
- 发布清单/状态改为多版本 manifest 集合 + 最新 `state.release`；
  关闭门按本 R manifest 集合判定，不再要求 `state.release.version == version_target`。
- R0/R1 历史 `flow_profile`、VERSION/ROADMAP/release 记录保持只读兼容，
  回归通过（T007/T009）。

### 兼容与迁移

- R2+ 使用新模型；R0/R1 历史文件不迁移、不改写。
- 既有项目升级到 1.2.0 后，`mf upgrade` 按 contract 当前 roadmap/version
  同步 `delivery.yaml`；`mf doctor` / `mf workspace sync --check` 复核。
- 回滚：恢复旧工具即可；R2+ 数据不依赖一次性迁移。

### 已知问题

- **BUG-0019（major，open，external）**：branch guard 未覆盖
  `git rebase --exec/-x` 与 `git bisect run` 内嵌 push，可推非当前分支。
- **BUG-0020（major，open，external）**：branch guard 残余——global/system/include
  push 配置、`core.*` hook/ssh、改名 git/source 未覆盖。
- 上述为 T004/T009 记录的**可证明范围之外**的残余风险，风险接受人 manager/user；
  guard 的 fail-closed 仅覆盖可安全解析的命令入口（GUI/IDE、guard 外 shell、
  用户终端、PATH 劫持等不可防范围已在安全卡明示）。
- 历史文档问题以 `mf doctor docs` 输出为准（docs debt 在 P6 前处理）。

### 发布授权与下一步

- 用户已授权发布 1.2.0（2026-11-29）；授权范围含 maintainer 后续
  commit/tag/push。**用户授权不等于本次任务内执行外部动作**。
- 下一步：manager 评审/验收 T008 → P3 退出记录 `x.y.0` 发布授权 →
  maintainer 正式 freeze（`--task R2-P3-T008`）/安装升级 smoke/commit/tag/push →
  manager 终审（`mf release check --require-tag`）。
