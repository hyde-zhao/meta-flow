# MF 1.5.1 本地权限整改与复验

2026-12-26，工具项目 Maintainer 依据 REQ-0040 和 P4 交接文档执行。源码基线为 `5e9a40374f6a496bdcdbdf3b8bdbc52f1e53a550`，原有未跟踪的 `.agents/` 保留。全局入口 `~/.local/bin/mf` 为 1.5.0。启动目录为工作区下的 `.meta-flow/maintainer`，本次 Codex 线程与 `session-start` 记录一致，项目 ID 和类型均为 meta-flow，范围为 maintainer-standalone。

## 变更与权限边界

| 问题 | 修复 | 保留的检查和原因 |
|---|---|---|
| 普通会话缺失额外派发记录 | `runtime_r5.py` 删除 Manager 查询特例。宿主未提供具名主体且未另行派发时以锚点角色为默认 owner，沿用独立会话 ID | 错项目、目录、线程、显式 owner 不一致仍拒绝。已有具名派发失效或冲突不能降级。首次迁入准备、激活会改变登记，仍需具名主体。租约、阶段归属、独立评审、过期与幂等检查保持原样 |
| 读取需求被整组拒绝 | `cli.py` 允许 Designer 和 Worker 读取同一契约库的 show、list、单条非归档 trace | 全量 trace 写 TRACE.md，归档受读权限限制，变更职责不变 |
| 独立维护目录被当成子项目 | `workspace.py` 用独立安装目录作为角色根，工作区另存。`improve.py` 校验固定位置、角色、范围、工作区和项目身份后解析契约库 | 不给其他未注册目录放行，生产项目仍按项目分区 |
| dev status 默认源码不存在 | `global_store.py` 优先显式路径，再查工具维护绑定下已登记且含工具源码的 Git 库。多项时列出候选和 --source | 仅改变状态查询，不改变安装、拉取目标 |
| Hooks 误判 | `guard.py` 将独立行 cat 的带引号 heredoc 正文视为数据，支持带引号输出路径。动态 cd 令仓库位置未知，实际 push 时才检查 | 重定向写目标、后续命令、生产项目路径和外部授权仍检查。帮助、管道、缺陷正文复用原有解析 |
| 旧版升级冲突 | `inventory/compare.py` 仅在全局无版本 Skill 与随包模板摘要相同时用运行版本比较 | 定制和项目副本仍检查摘要。修复老版 self-verification 与新宿主 Skill 同名引起的冲突 |
| 工具版本与说明 | `pyproject.toml`、`src/meta_flow/__init__.py`、`uv.lock` 同步工具版本，`docs/LOCAL-RECOVERY-R5.md` 区分日常会话和具名迁入 | 职责和模板未变，规则版本仍为 1.5.0。Claude 角色文件保留发现所需的 name 和 description，不加工具授权 |

## 复验与现场边界

- 回归位于 `tests/test_cli_task_r5_designer.py`、`test_install_maintainer.py`、`test_inventory_compare.py`、`test_release.py`、`test_role_identity.py`、`test_work_packages.py`。修复前重现 missing_assignment、维护目录拒绝和多行正文误判。源码版在真实维护目录运行 improve list、dev status 均退出 0。
- 隔离 R5 项目由 P1 开始，提交并验收设计包，凭 P3 退出门禁进入非空 P4。Manager 建卡并预检，Designer 预检、领取、提交成功。独立 ID 模拟双宿主。复测覆盖显式 owner、无宿主、首次迁入、不同线程、错误归属和失效签名。
- 安装验证使用两份离线 wheel、独立虚拟环境和 HOME。对四目录先备份、预演，再从 1.5.0 升至 1.5.1，另行验证新装。四个 AGENTS 用户区和三个 reviewer 文件保留。Claude settings 默认角色与安装角色一致。两种安装 × 两个宿主 × 四个独立线程，逐项执行 Hook、role、任务列表、状态、摘要、提交记录和 REQ-0040，另测维护目录 improve list。模拟宿主事件和进程环境，尚未在真实客户端内验收自动加载。
- W01–W09 在隔离工作区对普通源码、守卫、运行时、认证、安装器、模板、含命令示例的测试和改进包分别核对补丁与 Bash 决策并写入副本。缺陷正文示例放行。W10–W12 覆盖跨项目、模拟外部操作、重复提交、并发和过期租约。没有实际推送、发布或部署。
- 全量测试使用源码路径、独立 HOME、umask 0022 和四个文件分组。默认 0002 会令签名测试夹具可被组写入。执行期间对后续修改和失败项做定向复测。详见下方记录。

### 测试结果

| 层次 | 结果和证据文件 |
|---|---|
| 四组 pytest 首轮 | 2026 项，2019 通过、4 失败、2 跳过、1 预期失败。分组清单 files0–3、日志 suite0–3。运行期间继续修改，未在最终树重跑整套 |
| 修正后复测 | 四项失败均已通过。旧 wheel 的全局 Skill 摘要问题见 oldwheel（8 项）。Claude 角色元数据与发布预检见 agent2、fixed。规则版本被夹具置为 0.0.0 时应报告 Skill 绑定错误。Skill 目录优先级改为核对受管、项目和补充技能的相对顺序，见 skills（11 项） |
| 补测 | 指定 META_FLOW_CONTRACT_DIR 为实际 meta-contract 后两个模板检查通过。新增全局原件与定制冲突用例，最终收集 2027 项。closing 的 9 项复验、target 的 55 项和 branch 的 54 项均通过，存在重叠，不累加 |
| 保留项 | test_designer_role.py 的 test_r2_real_session_id_direct_api_should_not_escalate 为原套件 xfail，直接调用 API 的威胁模型超出本次范围 |
| 隔离 wheel | verified 下 1.5.0 与 1.5.1 离线构建，四目录升级与新装返回 0。run、四份 plan、wheel.sha256、matrix.log（116 条退出 0）、writes、对应 rc 留存。Ruff、git diff --check 和反向补丁检查通过 |

## 实际阶段与 Manager 复验

1. 真实工作区 `state/current.json` 为 R5 P3/exited，缺少 `last_phase_gate`，本地 ledger 未找到 R5 P3 的 phase.exit。发布状态与 next_action 不能代替批准。先核对原机备份中的项目、路标、P3 → P4、批准人、时间和首发授权。由 Manager 经授权恢复匹配的原始回执并对账。无原件时交负责人重新走批准和退出流程。此次未写真实阶段、登记、业务库或拟用任务号。
2. 不同 owner 在独立临时项目复验。使用隔离 1.5.1 入口核对版本。在 Codex 和 Claude Code 分别从工作区、契约库、交付库和维护目录启动新会话，核对默认角色、`mf role --json` 的 session-start、项目、目录及线程。每次启动使用新 ID。
3. 在含测试需求的副本执行 `mf r5 task list`、`mf r5 state info`、`mf r5 view summary`、`mf r5 task records`、`mf req show REQ-0040`。Manager 复测默认与匹配的显式 owner。维护目录补测 `mf improve list` 和 `mf dev status`。核对无任务时返回空列表。
4. 在源码根以隔离环境重跑 `pytest -q tests/test_cli_task_r5_designer.py tests/test_install_maintainer.py tests/test_inventory_compare.py tests/test_task_flow_submit.py`。在独立副本核对 P4 流程、重复提交唯一回执和未授权外部动作拒绝。实际阶段恢复、验收、发布和关闭均另行决定。

## 回退

同工作区的 `.meta-flow/maintainer/evidence/1.5.1-20261226/` 保存源码差异、运行日志、安装计划和复验脚本。源码库先运行 `git apply --reverse --check ../.meta-flow/maintainer/evidence/1.5.1-20261226/source.patch`，确认仅涉及本次改动后用同一路径执行 `git apply --reverse`。如有交叉编辑，按文件与基线三方核对，保留其他改动。本文单独保留。隔离演练的恢复副本在 `/tmp/mf151.4BaU/verified/recovery`，仅供该临时项目逐文件核对。全局安装和真实业务数据无需回滚。
