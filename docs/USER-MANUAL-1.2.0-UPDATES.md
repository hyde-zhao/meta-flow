# USER-MANUAL 1.2.0 更新稿（T008 准备稿；已并入根 `USER-MANUAL.md`）

> 状态：2026-11-29 已并入根 `USER-MANUAL.md`（1.2.0 摘要、P1–P6/发布分层/
> WIDP/branch-aware/1.1→1.2 迁移/故障排查）；本文件保留为 T008 追溯，不再单独维护。

## 0.3 1.2.0 变化摘要

1.2.0（V1/R2）是 R2 首发，主题是**R 版本发布列车 P1–P6 + 工作项交付管线（WIDP）**：

- 阶段固定为 P1–P6；R2+ 不再使用 `flow_profile`/`phase_plan` 阶段门禁。
- 发布与关闭分离：P3 首发 `x.y.0`；P4 小需求/MFP、P5 仅 bug，发布 `x.y.z`；
  P6 关闭/可选合并/main 交接。
- 版本公式 `x.y.z = V.R.patch`；R2/1.2.0 不再要求 `mf release freeze --force`。
- 工具/任务/发布显示当前 roadmap/version/branch；只允许推当前分支（可证明范围）。
- WIDP：WI→RP→DTP→DP/SPM→SP→IT；DP/TASK 模板新增 `spec_packages`/
  `spec_package`/`spec_acceptance` 字段。

## 阶段与命令（P1–P6）

```bash
mf phase show                 # P1–P6 状态、version_target、最新发布、branch
mf phase enter P4 --empty     # P1–P5 可空阶段；P6 不可空
mf phase exit --empty         # 空阶段退出不建 REPORT/HANDOFF
mf phase exit --approved-by user   # 非空阶段按门禁退出（P1/P3/P4/P5/P6 用户门）
```

- 阶段单向推进，不能跳阶/并行/回退；`mf phase enter` 要求上一阶段已退出。
- 空阶段必须显式 `--empty`；非空阶段不能用 `--empty`；工具不会自动创建 PLAN。
- P2 退出要求每条 REQ ≥1 SPEC；R2 使用人工 SP accepted 过渡（R3+ 工具强制）。
- P3 退出只记录 `x.y.0` 发布授权；**正式 freeze 在 P3 退出后、P4 进入前**。

## 发布（P3/P4/P5）

```bash
# P3 active：仅预发布（alpha/beta/rc.N）
mf release freeze --version 1.2.0-rc.1

# 正式首发：P3 exited 后由 maintainer 执行
mf release freeze --version 1.2.0 --task R2-P3-T008

# 发布一致性校验（manager/maintainer）
mf release check --version 1.2.0
mf release check --version 1.2.0 --require-tag

mf release list --roadmap R2
mf release show --version 1.2.0
```

- 每个版本一个 release task（`release_version` 字段）；正式 freeze 必须
  `--task` 且任务状态 accepted/submitted、`release_version` 匹配。
- 发布清单 schema 2 记录 `kind`、`branch`、`commit`、`worktree_dirty`、
  `maintenance_branch`、`release_task`；`published` 与 freeze 分离。
- 发布分层：`x.y.0`/安装面/工具链由 maintainer 发布；P4/P5 常规 `x.y.z`
  可由 manager 直发（用户授权、`mf release check` 通过、不改功能源码）。
- 发布≠关闭：归档、上一版本收尾、REPORT、close 归 P6。

## WIDP（设计/任务字段）

```yaml
# DP front matter（designer 维护，manager 规格验收）
spec_packages:
  - id: SP-01
    subproject: meta-flow
    modules: [M3]
    work_items: [REQ-0028]
    specs: [SPEC-R2-VERSION]
    acceptance: [A1]
    dependencies: []
    status: accepted
    tasks: [R2-P3-T001]

# IT/TASK.yaml
spec_package: SP-01      # R2+ IT 必须引用 accepted SP；release task 不需要
```

- manager 拆需求（WI→RP）、验收 SP、派发 IT；designer 拆规格；worker 只实施 IT。
- 未 accepted SP 不得派发 IT；一个 SP 只属于一个子项目；P2 空→P3 空。
- P4/P5 轻量 IT 可 `spec_package: null`，任务内写 spec-lite。

## branch-aware 与推送

```bash
mf status                 # roadmap/version/latest release/contract+子项目 branch
mf task prompt <id>       # 显示 roadmap/version/branch 与 next_owner
mf roadmap branch --use --approved-by <user>   # P5 维护分支（默认 r2-maint）
mf roadmap branch --clear
```

- `mf task start/rework` 观察并写入 `branch`/`base_commit`/`branch_history[]`。
- 默认 main；`git push` 仅允许当前分支；非当前分支/删除/`--all`/`--mirror`/
  动态 ref 拒绝（可证明解析范围）。
- 不可防范围：GUI/IDE、guard 外 shell、用户终端、PATH 劫持、改名 git/source、
  global/system/include 配置等（见 BUG-0019/BUG-0020）；风险接受人 manager/user。
- 合并不自动执行；P6 如使用维护分支需合并证据（`merge_commit`/`reviewed_by`）。

## 角色与评审

- 设计文档/规格评审=manager；实现/verify 评审=未参与实现的独立 worker。
- 实现者不得自验收；review 结论 PASS / PASS_WITH_RISK / NEEDS_REWORK / BLOCKED。
- NEEDS_REWORK 直接 `mf task rework <id>`；第 3 次停止自动循环升级 manager/user。
- 发布任务写步骤表（step/executor/next_owner/evidence/gate）；交接前
  `next_owner` 必填。

## 从 1.1.0 升级

1. `mf dev update` / `mf dev install --yes`（maintainer）。
2. 项目根 `mf upgrade --project-dir <root>`；子项目 `mf upgrade --project-dir <sub>`。
3. `mf doctor` / `mf workspace sync --check`。
4. R0/R1 历史 `flow_profile`/VERSION/ROADMAP/release 记录只读兼容，不迁移。
5. 回滚：安装上一版本源码标签；contract 按 git 历史回退。

## 故障排查（1.2.0 新增）

| 现象 | 处理 |
|---|---|
| `mf roadmap classify` 对 R2+ 非 0 退出 | 预期：flow_profile 已退场，使用固定 P1–P6 |
| `mf release freeze` 报“仅允许 alpha/预发布” | P3 active 不能正式 freeze；P3 退出后再 freeze |
| `mf release freeze` 报 `--task` 缺失 | R2+ 正式发布必须链接 release task |
| `mf release check` 报 release_notes | 根 `RELEASE-NOTES.md` 缺少 `## <version>` 小节 |
| 非 main 分支 freeze 被拒 | P5 用 `mf roadmap branch --use ... --approved-by` 记录维护分支 |
| worker 执行 `mf release *` rc=3 | release 命令只允许 manager/maintainer |
