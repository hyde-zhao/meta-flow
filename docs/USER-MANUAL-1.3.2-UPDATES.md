# USER-MANUAL 1.3.2 更新摘要

> 对应 1.3.2 全部范围（MFP-0111/0113/0114/0115/0118/0119/0121/0122/0123/0125/
> 0126/0127、BUG-0045），已合并进根 `USER-MANUAL.md` §0.2 与 §2.3；详细升级
> 步骤与错误示例见 `docs/UPGRADE-1.3.2.md`。本文件保留为追溯。

## 发布/升级链

- `mf release preflight --version <v> [--source-dir <交付库>]`：发布/升级固定
  清单（maintainer 角色、外部授权、全局模板与工具版本、根/contract/
  maintainer/子项目安装与 `mf upgrade --dry-run` 幂等、doctor/skill validate、
  版本单源、push guard 探针）；失败 fail-closed，只对失败项打印修复命令。
- `mf release preflight --reset --version <v> --reason <原因>`：删除失败/
  无法解析记录并写 ledger `release.preflight.reset`；不改变发布清单/tag。
- preflight 记录边界：24h 有效、含 manifest digest，是“状态新鲜度/防误操作
  门”，不是防篡改安全边界（同 OS 用户信任；签名/密钥锚留 R4）。
- 授权后的 annotated tag `v<version>` push 可用；`--all`/`--mirror`/`--tags`/
  动态 ref/多 refspec 仍拒绝；push 解析忽略 `2>&1`、`| tail`、`> file` 等
  重定向/管道片段。

## production 交付库发布检查

- `delivery.yaml` 新增可选 `version_sources`：`pyproject`/`source` 为相对
  交付库根目录的路径，或显式 `false` 关闭该项校验；key 缺失等于默认路径
  （不是关闭）。
- production 布局示例：`source: script/ptm_team/__init__.py`；
  `pyproject: false` 可关闭包版本校验（需在发布说明记录理由）。
- 绝对路径、`..` 越界、非字符串（除 `false`）会被拒绝，并按配置错误提示
  修正 `delivery.yaml` 或设为 `false`。
- 未传 `--source-dir` 时按 `--source-dir` > release task 的
  `project_dir`/`delivery` > workspace 注册表（唯一候选或 cwd）> 旧名称
  同级目录解析；多个候选 fail-closed 并列出候选，提示显式传 `--source-dir`。
- `mf release freeze`/`check`/`preflight` 共用同一版本源配置与目录解析；
  tag 内读取同一配置路径，关闭项同步 SKIP。
- 清单中的其它审批/例外字段不在 1.3.2/MFP-0119 范围（独立项）。

## preflight 残余与边界（MFP-0126）

- `mf release preflight` 现在也会检查 `<workspace>/.meta-flow/maintainer`
  独立安装（存在 `install.yaml` 时），陈旧 maintainer 镜像不再静默通过。
- 非 JSON 输出只对失败项打印修复命令，“修复顺序”固定为：`mf dev install`
  → `mf bootstrap` → `mf upgrade`（根/contract/maintainer/子项目）→
  doctor/skill validate → 角色/授权 → preflight。
- 常规预检需要冻结清单。若提前预检留下失败记录，核实原因后用
  `--reset` 带理由恢复，再预演并冻结。清单生成后取得发布授权，运行
  `mf release preflight`，通过后再运行 `mf release check`。
- 记录边界：preflight 记录是发布状态新鲜度门，**不是防篡改安全边界**；
  信任边界为同一 OS 用户。CLI 默认 `require_preflight=True`；API 默认
  `False` 属内部语义（调用方承担门禁责任）。签名/密钥锚留 R4，不在
  1.3.2 实现。

## 安装/升级（MFP-0111/0115/0125，BUG-0045）

- `mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局 `agents/*.md` 与
  `templates/CLAUDE.*.md` 到当前工具版本；未定制旧版覆盖前写 `.bak`，自定义
  内容不覆盖并写 `.new`/报告；一次性迁移检测不只看 manifest 版本。
- 历史 `templates/agents/*.md` 在升级时备份为 `.bak` 后清理；安装镜像优先
  `agents/*.md`。
- `mf upgrade` 升级 install.yaml 声明的全部 agents（含 reviewer）；回填
  workspace `project_kind`；maintainer 独立目录使用 `MAINTAINER_CLAUDE`。
- `mf doctor --global`/`mf doctor` 比较全局受管模板与工具版本，漂移不再
  静默 OK。

## 后台派发与共享 checkout（MFP-0121/0122）

- worker 项目安装合并 `.claude/settings.json` 的
  `worktree.bgIsolation=none`：已有值不覆盖（`action: kept`）、非法 JSON/
  非对象 fail-closed、卸载条件移除；仅 worker 角色写入。
- 后台 worker 在共享 checkout 执行：并行任务写域必须不重叠（`mf task graph`
  冲突检查），仍受任务租约与 `allowed_paths` 约束；MFP-0011 快照互污染属
  残余风险（P5）。
- 派发失败按 fail-closed 处置树：保留 blocked 证据、修复环境后用全新 worker
  会话；禁止 `mf task reject` + `--resume`/`--fork-session` 或 manager 会话
  代执行；派发卡记录 spawn 前后 `mf role --json` 锚点。
- 批次/阶段收口必须提醒 `/clear` 或新会话，交接含「下一会话开场」；
  `mf doctor process` 可检查缺项。

## 记录/排期/实施三态（MFP-0127）

- BUG 可选 `triage`（pending/scheduled/deferred/rejected/implementing）：
  `mf bug add` → pending；`mf bug triage --decision fix|defer|reject` 排期/
  延期/拒绝；`mf bug fix --task` 要求 scheduled/implementing。
- `mf task create --fixes` 对 pending/deferred/rejected fail-closed（先
  triage）；旧 BUG 推导 `(derived)` 并在首次关联时补写，不批量写回。
- `mf status` 的 `next_action=triage_bug` 提示“待排期”，不诱导建任务；
  `mf bug list --triage`、`mf bug show`、`mf bug audit` 可见 triage。
- manager 记录流程使用 `bug-intake` 技能；记录 ≠ 排期 ≠ 实施。

## 任务创建（MFP-0123）

- `mf task create --from` 完整保留 `allowed_paths`/`deliverables`/`inputs`；
  fix/implement 任务空路径或未覆盖 verify/acceptance 文件时 create/validate
  报错、start 拒绝；inputs 不可读时警告/拒绝。
