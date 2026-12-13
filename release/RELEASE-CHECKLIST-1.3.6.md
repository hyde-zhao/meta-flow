# RELEASE-1.3.6 发布清单与步骤表（R3-P4-T112 S1 准备）

- 版本：1.3.6（V1/R3 P4 维护发布）
- 路标/阶段：R3 / P4（active）；发布≠关闭，归档/关闭归 P6
- release task：R3-P4-T112（`release_version: 1.3.6`，`pipeline: release`）
- 本任务范围：**发布准备（版本单源、CHANGELOG/RELEASE-NOTES/UPGRADE/
  USER-MANUAL/README、发布清单、known issues 披露、全局模板校验命令与
  evidence 模板）**；**不** commit/tag/push/freeze/preflight/安装 smoke，
  不创建 contract release manifest，不改 contract。
- 发布执行：用户授权后由 maintainer 在 S3 执行 freeze/preflight/安装升级
  smoke/tag/push；S2 独立评审与用户发布门由 manager 执行；S5 manager 终审。

## 1. release pipeline 阶段表（S1–S5）

| 阶段 | kind | executor | next_owner | 交付物 | gate |
|---|---|---|---|---|---|
| S1 | prepare | worker | manager | 本清单、版本单源、RELEASE-NOTES/CHANGELOG/UPGRADE/USER-MANUAL/README | 版本一致 1.3.6；发布说明覆盖 1.3.6 范围；known issues 如实披露 |
| S2 | review | manager | maintainer | 独立评审记录（review.md/review-handoff.md）；用户发布授权 | 评审 PASS/PASS_WITH_RISK；用户显式授权；全局模板校验命令与 evidence 已定义 |
| S3 | publish | maintainer | manager | `release/RELEASE-1.3.6.yaml`（contract）、smoke log、`mf doctor`、preflight 记录 | 先 `mf release freeze` 生成 manifest → `mf release preflight`；真实 1.3.5→1.3.6 升级 smoke；顺序不得颠倒 |
| S4 | smoke | worker | manager | `evidence/smoke.log`（安装/升级/全局模板校验） | 安装/升级 smoke 通过 |
| S5 | final-review | manager | manager | review.md/review-handoff.md、发布证据、ROADMAP latest_release | manager 终审；发布≠关闭；known issues 已披露 |

- **dogfood pipeline**：本任务以 `pipeline: release` 执行；S3 publish
  `in_progress` + S2 `PASS` 为 freeze 合法窗口（T101/0140）；聚合门只严格
  发布相关卡（T101/0141）。
- **失败回退 legacy（同卡）**：若 pipeline 阶段门导致发布阻塞且无法在范围内
  解除，manager 在任务卡记录后置 `pipeline.disabled=true`（同卡回退 legacy），
  按 legacy `accepted|submitted` 窗口继续发布；回退必须可审计（任务
  dev-record/handoff + ledger），不新建发布卡、不跳 S2 评审。
- 每步交接前 `next_owner` 必填；`mf task prompt` 显示下一责任。

## 2. 版本单源（S1 状态）

| 来源 | 路径 | 值 |
|---|---|---|
| pyproject | `pyproject.toml` | 1.3.6 |
| 源码常量 | `src/meta_flow/__init__.py` | 1.3.6 |
| delivery | `delivery.yaml` | 1.3.6（roadmap=R3） |
| release notes | `RELEASE-NOTES.md` | 含 `## 1.3.6` |
| lock | `uv.lock` | 1.3.6（meta-flow editable） |
| user manual | `USER-MANUAL.md` | 1.3.6 |
| changelog | `CHANGELOG.md` | 含 `## 1.3.6` |
| upgrade | `docs/UPGRADE-1.3.6.md` | 1.3.6 升级/回滚/发布校验 |
| 模板 | `templates/RELEASE.md` | 与 contract 模板逐字一致（含全局模板校验清单行） |

- `mf release check --version 1.3.6` 要求 pyproject/源码/delivery/RELEASE-NOTES
  一致；lock/手册/CHANGELOG 由本任务同步，不参与 check。

## 3. 全局模板校验（A2，S3/S4 执行）

S1 只定义命令与 evidence 模板；实际执行与结果在 S3（发布安装面）与 S4
（smoke）记录，S1 不执行安装面发布。

### 3.1 源码/全局安装

```bash
UV_NO_CACHE=1 uv tool install --force .   # 或 mf dev install --yes（自检 mf --version）
mf --version                              # 必须为 1.3.6
mf dev install --yes                      # 同版本源码迭代：强制重装并自检
mf bootstrap --force                      # 分发 agents/CLAUDE/skills/standards
```

### 3.2 designer 提示词与设计说明两层影响检查

1. **全局提示词层**：`~/.meta-flow/agents/designer.md` 与包内
   `agents/designer.md` 逐字一致（重点：设计说明与项目层级两层影响段）；
   `mf doctor --global --json` 的 `template_versions` 无滞后
   （`template_version_stale` 为空）。
2. **包内/源模板层**：`templates/standards/*.md`（BUGS/CONTEXT）版本头为
   1.3.6，且 `mf bootstrap` 分发的同名文件与源文件逐字一致（T114/MFP-0151：
   同名源文件覆盖内嵌常量）；无源模板目录（wheel）退回内嵌常量。
3. **skills/standards**：`mf skill validate` 通过；`~/.meta-flow/templates`
   下 skills/standards 与源码一致。

```bash
diff ~/.meta-flow/agents/designer.md agents/designer.md
mf doctor --global --json
mf skill validate
diff ~/.meta-flow/templates/standards/BUGS.md templates/standards/BUGS.md
diff ~/.meta-flow/templates/standards/CONTEXT.md templates/standards/CONTEXT.md
```

### 3.3 生产项目 upgrade 验证

对项目根、contract、`<workspace>/.meta-flow/maintainer` 与每个注册子项目：

```bash
mf upgrade --dry-run    # 确认 plan.mutations 与 plan.managed_files 三态
mf upgrade              # 必要时 --force；customized 非 --force fail-closed
mf upgrade --dry-run    # 连续两次 mutations 应为 0（幂等）
mf doctor --path <根/子项目>
```

抽查生产项目 `.claude/agents/` 与 `CLAUDE.md` 受管块内容与模板一致；
`customized` 既有定制按 `.bak`/`.new` 人工合并，不静默覆盖。

### 3.4 evidence 模板（S3/S4 记录）

```text
## 全局模板校验（1.3.6）
- 环境：META_FLOW_HOME=<path>；安装方式=<uv tool install/dev install>
- mf --version：1.3.6（rc=0）
- mf dev install --yes：rc=<0>；自检=<通过/失败>
- mf bootstrap --force：rc=<0>；designer.md diff=<一致/差异>
- mf doctor --global --json：template_versions=<摘要>；stale=<空/列表>
- mf skill validate：rc=<0>；N 项通过
- standards 源文件 vs 全局：BUGS.md=<一致>；CONTEXT.md=<一致>
- 生产项目 mf upgrade --dry-run/upgrade：mutations=<n>；二次 dry-run=0；doctor=<OK>
- 角色提示词抽查（.claude/agents/*.md、CLAUDE.md 受管块）：<一致/差异>
- 结论：<通过/残余与接受人>
```

证据落任务 bundle `evidence/`（例如 `evidence/template-check-s3.log`、
`evidence/template-check-s4.log`），dev-record/handoff 索引路径、退出码与
关键行；不把原始日志复制进契约或 handoff 正文。

## 4. 用户授权记录（A5）

- 用户指令（2026-12-12）：**1.3.6 完成发布准备后提交（commit）并推送到
  GitHub**。
- 该指令作为 1.3.6 发布/提交/push 的用户授权记录；tag/push 仍由 maintainer
  在 S3 按用户门禁执行，**不 force push**，只推当前分支（main），tag 为
  annotated `v1.3.6`。
- S2 评审时记录授权原文与范围；S3/S5 在 evidence 中引用本记录。
- 不因本记录跳过 `mf release preflight`、`mf release check --require-tag`、
  安装升级 smoke 与 manager 终审。

## 5. 禁止项（S1 本任务）

- 不 commit、不 tag、不 push、不 freeze、不 preflight、不发布。
- 不创建 contract release manifest / 需求 / 路标 / 验收 / archive 文件。
- 不修改其他任务源码；不执行生产安装/升级（留 S3/S4）。
