# USER-MANUAL 1.2.3 更新摘要（DRAFT — 已合并）

> 对应 `docs/RELEASE-NOTES-1.2.3-DRAFT.md`；要点已由 R2-P4-T004 合并进根
> `RELEASE-NOTES.md`（`## 1.2.3`）。根 `USER-MANUAL.md` 的版本同步（1.2.2→1.2.3）
> 已由 R2-P4-T005（T004 重开）在 1.2.3 发布前完成。

## 安装与升级

- `mf upgrade --project-dir <p> --dry-run`：预检创建/更新/跳过/冲突，不写文件。
- standards/artifacts/skills 增量分发：缺失补齐；未修改旧版备份 `.bak` 后更新；
  自定义不覆盖（`.new` + 报告）；只读显式报告；重复执行幂等。
- 安装状态：`<工作区根>/.meta-flow/template-state.yaml`（本机忽略）。

## 模板

- WIDP：RP、DTP、DP（`pipeline: WIDP` + `spec_packages` + `spec_acceptance`）、
  SPEC-MODULE-MATRIX、TASK（`spec_package`/`spec_lite`）、WORK-PACKAGE、
  VERIFICATION-RECORD、RELEASE。
- DP front matter 使用 `requirements/mfps/specs/subprojects`（不用
  `related_reqs/related_specs`）。

## 技能

- 新增设计技能 `spec-package-authoring`、`spec-mapping`；`design-intake`、
  `spec-authoring` 覆盖 DTP required outputs 与 P4/P5 轻量路径。
- 发现顺序：子项目 skills/templates → contract skills → 全局（最低优先级）；
  项目同名技能覆盖全局。
