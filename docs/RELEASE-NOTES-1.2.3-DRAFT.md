# RELEASE NOTES 1.2.3（DRAFT — 已合并）

> 状态：**已合并至根 `RELEASE-NOTES.md` 的 `## 1.2.3` 小节**（R2-P4-T004），
> 本文件仅保留起草/评审痕迹，不再作为发布说明的权威来源。正式发布由
> maintainer 在用户授权后执行 freeze/tag/push；本目录不创建 contract release
> manifest。

## Added

- WIDP 交付件模板落盘：`RP.md`、`DTP.md`、`DESIGN-PACKAGE.md`（WIDP/SPM/
  `spec_acceptance`）、`SPEC-MODULE-MATRIX.md`、`TASK.yaml`（`spec_package`/
  `spec_ids`/`spec_lite`）、`WORK-PACKAGE.md`、`VERIFICATION-RECORD.yaml`、
  `RELEASE.md`（发布步骤表/next_owner）。
- 设计类技能：`design-intake`/`spec-authoring` 增补；新增
  `spec-package-authoring`、`spec-mapping`。
- 全局 skills 发现：`mf skill list/validate` 覆盖
  `~/.meta-flow/templates/skills/`（最低优先级，项目同名覆盖全局）。
- `mf upgrade --dry-run`：输出创建/更新/跳过/冲突计划，不写任何文件。

## Changed

- `mf bootstrap` / `mf upgrade` 对 standards/artifacts/skills 使用增量分发：
  缺失补齐、未修改旧版覆盖前备份更新、自定义不覆盖（`.new` + 报告）、只读报告、
  幂等；安装状态存工作区根 `.meta-flow/template-state.yaml`（本机忽略）。
- DP 模板 front matter 规范化为工具字段 `requirements/mfps/specs/subprojects`，
  与 `mf design create`/`widp.validate_spec_packages` 对齐。
- skills 发现顺序：子项目 `skills/`、`templates/skills/` → contract `skills/` →
  全局（最低优先级）。

## Upgrade notes

- 升级后运行 `mf upgrade --project-dir <项目根> --dry-run` 预检，再执行实际升级；
  contract 中用户自定义的 standards/templates/skills 不会被覆盖。
- 首次升级旧工作区时，无安装记录的自定义文件会按“自定义”处理（不覆盖并写
  `.new`）；确认后可合并。需要强制刷新安装镜像时使用 `--force`（仅镜像）。
- 全局 skills 在 `mf bootstrap/upgrade` 后出现于 `~/.meta-flow/templates/skills/`。

## Deferred（显式记录）

- `mf dtp` 命令与 DTP 深度 CLI 校验：后续 CHG/MFP（MFP-quant-lab-0011 A2/A5）。
- doctor/task validate 全量 RP/DTP 校验：后续 CHG。
- `mf improve new` 存量 ID 冲突：另开 BUG。
- P4/P5 SP 工具注册（`collect_spec_packages` 仅 P2 design）：MFP-0068。
- BUG-0019/0020（branch guard）：不阻塞本批，P4 退出前处置或用户批准延期。
- contract `templates/DESIGN-PACKAGE.md`：本批 source/嵌入/安装层已定稿；项目
  contract 副本由 manager 定稿流程更新（T003 不得写 contract）。

## Evidence（T003 L1）

- `pytest`：506 passed / 1 skipped（contract DP 待 manager 定稿）/ 1 xfailed。
- `ruff check src tests`：通过。
- `mf skill list` 非空、`mf skill validate` 全部 OK（含 4 个设计技能）。
- `mf upgrade --dry-run` 不写文件；分发负向矩阵见
  `tests/test_widp_templates_distribution.py`。
- `mf doctor`：OK（历史任务 security.negative_matrix 警告不属本批）。
