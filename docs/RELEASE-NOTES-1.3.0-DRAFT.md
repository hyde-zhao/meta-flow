
> 历史草稿：已被正式发布说明取代。1.3.0 正式内容见仓库根 `RELEASE-NOTES.md`；
> 本文件仅保留 P3 阶段过程记录，不再作为发布依据。

## 1.3.0（V1/R3 首发：角色职责与流程可用性治理）

- 版本：1.3.0（V1/R3）
- 日期：2026-12-02
- 状态：**P3 发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、安装升级 smoke、tag、push 与安装面发布由 maintainer 在用户授权后
  执行；RELEASE-1.3.0 manifest 与真实 contract 同步同由 maintainer 完成。
- 范围：REQ-0029（R3 角色职责与流程可用性治理）；SP-01 ROLE、SP-02 GUARD、
  SP-03 STATE、SP-04 RELEASE、SP-05 PROCESS 共 26 个工作项（32 个有效 MFP
  记录合并；5 SP 承接）。1.3.0 只做“能用”；安全硬化（branch guard/外部动作绕过等）
  延后 R4，REQ-0014/0022（DSH Web/非 CLI 确认渠道）保留长远目标。

### Added

- SP-01 ROLE：项目身份（project_id/project_kind）贯穿安装、任务与角色锚点；
  task kind→owner 默认映射（design→designer，implement/fix/document/verify→worker）；
  review 独立性（不同 owner/session，同 session/owner 拒绝 start）；外部动作授权；
  designer grant。
- SP-02 GUARD：路径归一化、shell 首词/前缀命令/操作符/变量与嵌套 shell 解析；
  `mf context expand`/READ-LOG 审计；review.scope 只读限制；install 绑定
  fail-closed（缺失 workspace_root 时 `--project-dir` 回退）。
- SP-03 STATE：提交快照内容判定；submit/blocked 流程；review 提交与
  current/rework（review NEEDS_REWORK 自动/一键重开）。
- SP-05 PROCESS：MFP 粒度/合并规则；`mf improve`/`mf skill`/manager prompt 对齐。

### Changed

- SP-04 RELEASE（安装与升级）：
  - `mf dev install` 在源码版本号不变但代码有变更时强制真实生效并自检，
    不一致时非零退出（REL-R01）。
  - workspace 模式 `install.yaml.contract_dir` 与 `workspace.yaml` 一致；
    `mf upgrade` 不覆盖 `CLAUDE.md` 的 `@<contract>/workspace/CLAUDE.md` 导入
    （REL-R02）。
  - `mf install claude --agent maintainer --project-dir <root>` 支持无
    `.meta-flow`/未接入项目的 bootstrap；identity 为 pending 时由
    `mf workspace init/attach` 或 `mf upgrade` 回填（REL-R03）。
  - `mf upgrade`/`mf workspace attach` 回填
    `project_id/project_kind/workspace_root/contract_dir`，不一致拒绝（REL-R04）。
  - 发布门禁要求真实 workspace/contract 同步证据：升级、.new/custom_skipped
    决策、`mf doctor`、`mf skill validate`、他机 dry-run 幂等；仅 /tmp fixture
    证据被拒绝或记录用户风险接受（REL-R05）。
  - `mf doctor`/`mf upgrade --dry-run` 对 install 与全局 manifest 版本不一致
    输出明确 warning/非零判定（REL-R06）。
  - release 任务强制发布步骤表（step/executor/next_owner/evidence/gate）与
    next_owner（REL-R07）。
  - 会话内外部动作授权：AskUserQuestion 确认后记录 action/reason/approved_by/
    session 等并写 ledger，guard 校验后放行；TTY
    `mf maintainer authorize-external` 保留后备；无确认 fail-closed（REL-R08）。
  - 生产 maintainer 对生产项目（contract/工具/源码/发布）最高权限，对
    meta-flow 项目隔离；可 push 自己项目 MFP archive 分片，不得 push 源码/
    其他项目（REL-R09/R10）。
  - READ-LOG 默认本地/忽略，普通读取不 dirty 工作树；
    `mf context expand`/archive/deny/授权仍审计，`git switch/merge` 不被阻塞
    （REL-R11）。

### Fixed

- W1 回归：11 项 1.0.2/1.0.1 已 resolved MFP 全部通过；BUG-0021/0022 closed。
- SP-02：BUG-0023/0024/0025 closed；SP-03：BUG-0027 closed。
- 全量回归与 SP 指定测试通过情况见 Evidence；ruff 与版本一致性检查通过。

### Residual risks（发布门由用户确认）

- BUG-0026（major，F4）：`uv run mf role grant/authorize` 等 launcher/角色管理
  残余，归 R4 安全阶段；1.3.0 发布前由用户显式接受残余风险。
- BUG-0019/0020：branch guard/外部动作绕过硬化延后 R4，继续接受残余风险。
- F5：`release_freeze` 不校验历史 release task（兼容行为，manager 已接受）。
- F7：dev install 在源码版本不可读时跳过自检（低风险，manager 已接受）。
- F8：本机 `uv.lock` 镜像源差异由 W5 maintainer 恢复/确认，不得提交。
- F9：workspace 发布证据仅存在性判定（安全硬化，发布门由用户接受或转 R4）。
- T014 独立验证 PASS_WITH_RISK 的 R1–R4 风险由用户发布门确认（详见 VR-0004）。
- REQ-0014/0022（DSH Web/非 CLI 确认渠道）保留长远目标。

### Upgrade notes

- 从 1.2.x 升级：先 `mf dev install --yes`（同版本源码迭代也强制生效），再对
  项目根/contract/子项目执行 `mf upgrade --dry-run` 预检，处理 .new/
  custom_skipped 后执行实际 upgrade；`mf doctor`/`mf skill validate` 应通过。
- install/upgrade 版本不一致时按提示升级；旧 install.yaml/workspace 绑定由
  upgrade 回填；非 workspace 项目仍使用内联 manager 模板。
- 生产项目安装 maintainer 使用
  `mf install claude --agent maintainer --project-dir <root>`，安装位置
  `<root>/.meta-flow/maintainer`，不会写入项目根 manager CLAUDE/settings。

### Evidence

- L1/L2：5 SP verified（VR-0001/VR-0002/VR-0003/VR-0004；SP-05 由 manager
  文档验收）；W1 回归 11 项通过；发布门禁真实 contract 同步与 smoke 由
  W5/maintainer 在用户授权后补齐。
- 任务卡 verify：`uv run pytest -q tests/test_release.py tests/test_install.py
  tests/test_workspace.py tests/test_external_auth.py tests/test_global_boundary.py
  tests/test_production_isolation.py`；`mf release check --version 1.3.0`
  （A3/A4 的 dev install/freeze/tag/push 由 manager/maintainer 执行）。
