# RELEASE-1.2.0 发布清单与步骤表（T008 准备）

- 版本：1.2.0（V1/R2，首发 `x.y.0`）
- 路标/阶段：R2 / P3（active）
- release task：R2-P3-T008（`release_version: 1.2.0`）
- 用户授权：2026-11-29 用户授权发布 1.2.0；授权范围含 maintainer 后续
  commit/tag/push。授权记录见 T008 handoff/dev-record。
- 发布分层（SPEC-R2-VERSION §S3.4/S8.7）：`x.y.0` 首发/安装面/工具链由
  **maintainer** 发布；本任务 worker 只做**准备阶段**，不执行
  commit/tag/push/publish，不执行正式 freeze。
- 返工第二轮（扩卡后）：根 `RELEASE-NOTES.md`、`USER-MANUAL.md`、`README.md`
  已并入 1.2.0，`uv.lock` editable 版本已同步；单源/全量回归通过。

## 1. 发布步骤表

| # | step | executor | next_owner | evidence | gate |
|---|---|---|---|---|---|
| 1 | 版本单源统一为 1.2.0（pyproject/源码/delivery.yaml） | worker(T008) | manager | 本任务 dev-record §版本；`python -m meta_flow.cli --version` = 1.2.0 | 任务 allowed_paths |
| 2 | 发布说明/用户手册/README 并入根文件 + 发布清单 | worker(T008) | manager | 根 `RELEASE-NOTES.md`（`## 1.2.0`）、`USER-MANUAL.md`、`README.md`、本清单 | 扩卡后 allowed_paths 已覆盖；单源通过 |
| 3 | 本地 L1 smoke（安装/升级/doctor/全量测试） | worker(T008) | manager | 本清单 §3；contract evidence `T008-SMOKE.md` | 临时目录，不生产写 |
| 4 | `mf release check --version 1.2.0`（候选 manifest） | manager | manager | 命令与输出记入 evidence；worker 执行 rc=3（release 命令只允许 manager） | 角色门；候选 manifest 需先有 frozen 清单 |
| 5 | T008 验收 + P3 退出，记录 `x.y.0` 发布授权 | manager | user（授权）/maintainer | `PHASE`/ledger `last_phase_gate.release_authorization=1.2.0` | 用户发布门（P3 退出 `--approved-by`） |
| 6 | 正式 freeze：`mf release freeze --version 1.2.0 --task R2-P3-T008` | maintainer | maintainer | contract `release/RELEASE-1.2.0.yaml`（schema 2，branch/commit/release_task） | P3 exited + 用户授权 + 版本单源/notes 已通过 |
| 7 | 安装/升级 smoke（基于发布 commit） | maintainer | maintainer | 安装/升级/doctor 日志；`mf --version` = 1.2.0 | 发布 commit；`mf release check` 通过 |
| 8 | commit/tag `v1.2.0`/push（仅当前分支 main） | maintainer | manager | `git log`/`git tag`/push 输出 | 用户授权（2026-11-29）；不 force push |
| 9 | 发布终审：`mf release check --version 1.2.0 --require-tag` | manager | manager | check 输出 ok=true；ledger | 发布门；fail 则回补 |
| 10 | release task 结束（发布≠关闭） | manager | P6/manager | T008 acceptance；RELEASE manifest | 发布证据完整；P6 关闭另办 |

> 每步交接前 `next_owner` 必填；本表随发布进度由 manager/maintainer 更新。

## 2. 版本单源（当前状态）

| 来源 | 路径 | 值 |
|---|---|---|
| pyproject | `pyproject.toml` | 1.2.0 |
| 源码常量 | `src/meta_flow/__init__.py` | 1.2.0 |
| delivery | `delivery.yaml` | 1.2.0（roadmap=R2） |
| release notes | `RELEASE-NOTES.md` | 1.2.0（含 `## 1.2.0`） |
| lock | `uv.lock` | 1.2.0（editable 项目版本已同步） |

- `mf release check` 要求上表前四项一致；`release_notes` 未并入 1.2.0 小节前
  check 不会通过（见 evidence `T008-VERSION-SINGLE-SOURCE.md`）。
- `uv.lock` 只影响依赖锁的 editable 项目版本，不影响 `mf release check`；
  `uv.lock` 已同步 editable 版本并通过 `uv lock --check --offline`；maintainer
  如需刷新依赖版本，可在发布 commit 前联网重跑 `uv lock` 并提交。

## 3. 本地 L1 smoke（worker，临时目录）

环境：本地源码 `meta-flow` 1.2.0（`META_FLOW_HOME=/tmp/mf-t008-smoke/global`）。

| 检查 | 命令（摘要） | 结果 |
|---|---|---|
| 版本 | `python -m meta_flow.cli --version` | `mf 1.2.0` |
| 全新安装 | `mf install claude --project-dir /tmp/.../root --init-contract` | OK（manager/reviewer agents，contract 初始化） |
| worker 安装 | `mf install worker --project-dir /tmp/.../sub --workspace-root ... --contract-dir ... --delivery demo` | OK |
| 升级 | `mf upgrade --project-dir /tmp/.../root --force` | OK（updated agents） |
| doctor | `mf doctor --path /tmp/.../root` | `mf doctor: OK` |
| 升级后版本 | `install.yaml` | `tool_version: 1.2.0` |
| 发布测试 | `pytest tests/test_release.py -q` | 43 passed（含 `test_repository_version_single_source`） |
| R2 回归 | `pytest test_phase/test_e2e_r2_p1p6/test_legacy_readonly_regression/test_widp/test_roadmap_close/test_templates_r2_lifecycle -q` | 54 passed |
| 全量 | `pytest -q` | 484 passed, 1 xfailed |
| lock 一致性 | `uv lock --check --offline` | OK（editable meta-flow = 1.2.0） |
| doctor（交付库） | `mf doctor` | OK（另有两个历史任务 security 矩阵 warning，非本任务） |

> 未对生产项目执行安装/升级；所有 smoke 在 `/tmp/mf-t008-smoke` 下完成。

## 4. 工具/角色限制（记录）

1. `mf release check` / `mf release freeze` 仅允许 manager（CLI 角色门；
   worker 执行 rc=3：`release 命令只允许 manager`）。因此：
   - 候选/正式 manifest 与 `mf release check` 必须由 manager/maintainer 执行；
   - worker 不绕过角色门直接调用库函数。
2. P3 active 仅允许预发布 `x.y.0-alpha/beta/rc.N`；正式 `1.2.0` 必须在 P3
   退出后冻结（SPEC §S3.2/S3.3）。本次**未**创建候选 manifest，因为
   `mf release freeze` 会校验交付库单源版本与冻结版本一致；候选 rc 版本会
   要求把交付仓库版本改成 `1.2.0-rc.N`，与最终 `1.2.0` 单源冲突。建议直接
   走 P3 退出 → 正式 `1.2.0` freeze。
3. 第一轮 allowed_paths 不含根 `RELEASE-NOTES.md`、`USER-MANUAL.md`、
   `README.md`、`uv.lock`，曾以 BLOCKED 上交；manager 已扩卡（本轮），
   根文档与 lock 已完成 1.2.0 收口。剩余角色门仅 `mf release check/freeze`。

## 5. 用户授权与禁止项

- 用户授权（2026-11-29）：发布 1.2.0；maintainer 可执行后续 commit/tag/push。
- 本任务不做：commit、tag、push、publish、正式 freeze、生产安装、修改
  contract 需求/路标/验收标准、修改其他任务。
