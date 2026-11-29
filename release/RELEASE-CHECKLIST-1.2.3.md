# RELEASE-1.2.3 发布清单与步骤表（T004 准备，T005 重开补 B1–B3）

- 版本：1.2.3（V1/R2，P4 增量）
- 路标/阶段：R2 / P4（active）
- release task：R2-P4-T005（T004 重开；`release_version: 1.2.3`）
- T005 补齐（T004 未覆盖的 allowed_paths）：`USER-MANUAL.md` 版本同步、
  `uv.lock` 1.2.3、`CHANGELOG.md` 1.2.3；B4/B5（upgrade smoke、release check）
  由 manager 执行并记录。
- 本任务范围：**发布准备（版本单源、说明合并、临时目录 smoke、release check
  记录）**；**不** freeze/tag/push/commit/publish，不创建 contract release
  manifest，不写 contract 需求/路标/验收/archive。
- 发布执行：用户授权后由 maintainer 执行 MFP-quant-lab-0011 导入归档、release
  manifest、commit/tag/push；manager 终审。

## 1. 发布步骤表

| # | step | executor | next_owner | evidence | gate |
|---|---|---|---|---|---|
| 1 | 版本单源 1.2.3（pyproject/源码/delivery.yaml/RELEASE-NOTES） | worker(T004) | manager | 本任务 evidence `VERSION-SINGLE-SOURCE.md`；`test_repository_version_single_source` | 任务 allowed_paths |
| 2 | 根 `RELEASE-NOTES.md` 合并 DRAFT/手册摘要 | worker(T004) | manager | `## 1.2.3` 小节；`docs/RELEASE-NOTES-1.2.3-DRAFT.md`、`docs/USER-MANUAL-1.2.3-UPDATES.md` 标记已合并 | allowed_paths `docs/**` |
| 3 | 临时目录 smoke（bootstrap/skills/upgrade 语义/doctor） | worker(T004) | manager | evidence `SMOKE-*.md`；`tests/test_widp_templates_distribution.py` 9 passed | 临时 META_FLOW_HOME，不生产写 |
| 4 | `mf release check --version 1.2.3` | manager | manager | worker 执行 rc=3（release 命令只允许 manager）；manager 执行：pyproject/source/delivery/release_notes OK，仅缺 contract manifest 与 tag | 角色门；freeze 前预期缺 manifest/tag |
| 5 | 根 `USER-MANUAL.md` 版本同步（1.2.3） | worker(T005) | manager | 3 处当前版本/安装校验更新为 1.2.3 | T005 allowed_paths |
| 6 | `uv.lock` editable 版本同步（1.2.2→1.2.3） | worker(T005) | maintainer | `uv lock --offline`：meta-flow 1.2.3；离线缓存致 registry/依赖版本变化见 T005 evidence | T005 allowed_paths；不手改 lock |
| 6b | `CHANGELOG.md` 补 `## 1.2.3` | worker(T005) | manager | 与 `RELEASE-NOTES.md#1.2.3` 一致（WIDP 模板/分发 + 1.2.1/1.2.2 热修复） | T005 allowed_paths |
| 7 | MFP-quant-lab-0011 导入归档 + release manifest | maintainer | manager | 全局 inbox/improvements；contract `release/RELEASE-1.2.3.yaml` | 用户授权 |
| 8 | 正式 freeze：`mf release freeze --version 1.2.3 --task R2-P4-T005` | maintainer | maintainer | contract release manifest（schema 2） | 任务 submitted/accepted；版本单源 |
| 9 | 安装/升级 smoke（发布 commit） | maintainer | maintainer | 安装/升级/doctor 日志；`mf --version` = 1.2.3 | 发布 commit |
| 10 | commit/tag `v1.2.3`/push（仅当前分支 main） | maintainer | manager | git log/tag/push 输出 | 用户授权；不 force push |
| 11 | 发布终审：`mf release check --version 1.2.3 --require-tag` | manager | manager | check ok=true；ledger | 发布门 |
| 12 | release task 结束（发布≠关闭） | manager | P6/manager | T005 acceptance；RELEASE manifest | 发布证据完整 |

> 每步交接前 `next_owner` 必填；发布≠关闭，P6 关闭另办。

## 2. 版本单源（当前状态）

| 来源 | 路径 | 值 |
|---|---|---|
| pyproject | `pyproject.toml` | 1.2.3 |
| 源码常量 | `src/meta_flow/__init__.py` | 1.2.3 |
| delivery | `delivery.yaml` | 1.2.3（roadmap=R2） |
| release notes | `RELEASE-NOTES.md` | 1.2.3（含 `## 1.2.3`） |
| lock | `uv.lock` | 1.2.3（`uv lock --offline`；离线缓存下 registry 归一 pypi.org、pyyaml 6.0.3、ruff 0.17.5） |
| user manual | `USER-MANUAL.md` | 1.2.3 |
| changelog | `CHANGELOG.md` | 1.2.3（含 `## 1.2.3`） |

- `mf release check` 要求前四项一致；lock/手册/CHANGELOG 不参与 check，已由 T005 同步。
- lock 的依赖版本/registry 变化是离线缓存的工具生成结果，未手改；发布前由 maintainer
  确认接受或联网重锁（见 T005 evidence `uv-lock-offline.log`）。
- 模板分发版本 `TEMPLATE_VERSION` 更新为 `2026-11-29.1`。

## 3. 临时目录 smoke（worker，隔离环境）

环境：源码 `meta-flow` 1.2.3（`META_FLOW_HOME=/tmp/mf-t004-smoke/global`）；
fixture 仅在 `dist/smoke-1.2.3/`（本机忽略）与 `/tmp/mf-t004-smoke/`。

| 检查 | 命令（摘要） | 结果 |
|---|---|---|
| 版本 | 源码运行 `mf --version` | `mf 1.2.3` |
| bootstrap | `mf bootstrap`（临时 home） | OK；manifest tool/template 1.2.3/2026-11-29.1 |
| skills 分发 | `ls ~/.meta-flow/templates/skills` | 19 个技能 + INDEX；含 4 个设计技能 |
| 模板分发 | standards/artifacts | 19 / 25 |
| 幂等 | bootstrap 两次比对树哈希 | 内容哈希一致（manifest 时间戳除外） |
| skill list/validate | `mf skill list` / `mf skill validate` | 19 项；19 项 OK |
| upgrade 语义 | `pytest tests/test_widp_templates_distribution.py` | 9 passed（dry-run 零写、custom/.new、readonly、幂等负向矩阵） |
| upgrade CLI | `mf upgrade --dry-run` / 真实 upgrade | worker 角色门 rc=3（“worker 不能安装/卸载/升级项目”）；manager 已执行：dry-run rc=0 零写、真实 upgrade rc=0 内容 mutation=0 |
| doctor | `mf doctor` | `mf doctor: OK`（2 条历史任务 security warning） |

> 未对生产项目执行安装/升级；所有 smoke 在临时目录完成。

## 4. 角色限制（记录）

1. `mf release check/freeze/list/show` 与 `mf install/upgrade` 仅允许
   manager（worker rc=3）。T004 由 worker 执行时只能记录角色门，不能绕过；
   release check 与 CLI upgrade 冒烟由 manager 执行或授权 maintainer。
2. `USER-MANUAL.md`、`uv.lock`、`CHANGELOG.md` 不在 T004 `allowed_paths`；
   已由 T005（T004 重开）在其 `allowed_paths` 内同步。
3. 临时 fixture `dist/smoke-1.2.3/` 与 `/tmp/mf-t004-smoke/` 不入库、不发布。

## 5. 禁止项（本任务）

- 不 freeze、不 tag、不 push、不 commit、不 publish。
- 不创建 contract release manifest / 需求 / 路标 / 验收 / archive 文件。
- 不修改其他任务或兄弟子项目；不执行生产安装。
