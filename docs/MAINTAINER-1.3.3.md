# MAINTAINER-1.3.3 — 生产 maintainer 按项目形态渲染

> 版本：1.3.3（R3/P4 W1-3）；任务：R3-P4-T054；设计：DP-R3-P4-1.3.3 §B.1/B.2。
> 相关需求：REQ-0032 A4/A6、SPEC-R3-ROLE ROLE-R05/R07/R10/R20。

## 1. 渲染矩阵

`mf install claude --agent maintainer --project-dir <root>` 与 `mf upgrade` 按项目身份
选择 maintainer 提示词：

| project_kind | agent 模板 | CLAUDE 模板 | 安装记录 `template` | `identity_status` |
|---|---|---|---|---|
| `meta-flow` | `agents/maintainer.md` | `CLAUDE.maintainer.md` | `maintainer` | `complete` |
| `production` | `agents/maintainer-production.md` | `CLAUDE.maintainer-production.md` | `maintainer-production` | `complete` |
| `pending` | `agents/maintainer-pending.md` | `CLAUDE.maintainer-pending.md` | `maintainer-pending` | `pending` |

- 生产模板把 `~/.meta-flow/improvements/inbox/<project_id>/`、`drafts/<project_id>/`
  和 `mf improve push` 中的 `<project_id>` 替换为实际项目 id；pending 保留占位。
- **1.3.3 未交付注记**：`mf improve push` 在 1.3.3 未交付（T057 B-push 跳过，
  post-release）；当前生产项目 MFP 推送仍走“提交到
  `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer
  导入/归档”的既有路径。模板中该指引仅为目标态，本版本执行时不可用。
- 安装位置固定为 `<root>/.meta-flow/maintainer`（`install_scope=maintainer-standalone`），
  不覆盖项目根 manager 的 CLAUDE.md/settings。
- 未接入项目（无 `project_id`/`project_kind`）时写 pending 占位并 warning；完成
  `mf workspace init/attach`（或 `mf upgrade` 回填）后重新渲染。

## 2. 生产 maintainer 职责/权限

生产模板（agent + CLAUDE）必须包含：

1. 维护**本项目** meta-flow 流程/工具（安装镜像、`mf upgrade`、`mf doctor`、升级记录），
   不代表 meta-flow 自身项目。
2. 管理 `~/.meta-flow/improvements/inbox/<project_id>/` 与 `drafts/<project_id>/`。
3. 经用户显式授权后，用 `mf improve push` 把本项目 MFP 推送到 GitHub main 的
   `improvements/inbox/<project_id>/` 分片；不自动 push。
   **注**：`mf improve push` 在 1.3.3 未交付（见 §1 注记）；当前推送仍走
   `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer
   导入/归档。
4. 不读写本机 meta-flow 源码/workspace/contract；不写全局 `~/.meta-flow`
   模板/agents/manifest/source/patch。
5. 不代替 manager 做需求/验收/发布决策；角色切换不改变 project_kind/install_scope。

`mf upgrade` 与安装流程在写文件前校验上述必需段落/越权职责；不合规时 fail-closed，
保留原安装镜像。

## 3. 升级与 doctor

- `mf upgrade`：重新选择模板、重渲染 CLAUDE 受管块与 `.claude/agents/maintainer.md`，
  回写 `template`/`identity_status`/`prompt_digest`/`template_version`；连续 dry-run 幂等。
- `doctor.maintainer_template_report(<dir>)` / `maintainer_template_issues(<dir>)`：
  检查 project_kind/模板名/identity_status/必需段落/digest/CLAUDE 受管块；旧
  `template_version` 与 pending 身份作为 warning，不阻断回填。
- `mf role --json`：`identity_status` 由 `roles.describe` 提供（CLI 透传见任务交接
  needs，需 cli.py 范围）。

## 4. 负向与边界

N1 生产模板越界、N2 覆盖项目根、N3 pending/非法 kind、N5 全局管理文件写
（`templates/`、`agents/`、`manifest.yaml`、`source/`、`patch/`）、N6 升级回归
均有自动化负向；N4（guard 直写其他项目 contract）在角色/锚点层覆盖，
guard 直写隔离需另开 BUG/CHG（`guard.py` 不在本任务范围）。完整矩阵见任务
`T054/evidence/negative-matrix.md`。

## 5. 回滚

模板按文件拆分，回滚只需恢复旧 `agents/maintainer*.md` 与 `CLAUDE.maintainer*.md`
并 `mf bootstrap --force` + `mf upgrade`；安装记录中的 `template`/`prompt_digest`
由升级自动回写，不迁移历史安装数据。
