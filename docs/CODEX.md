# 用 Codex 运行 Meta Flow

适用于已经完成 Meta Flow 角色安装的工作区。Codex 与 Claude Code 共用
`.meta-flow/install.yaml`、任务卡、租约和验收流程。安装器只生成 Codex 入口，
不会安装 Codex CLI、修改用户级配置、自动信任命令或改写 Claude 设置。

## 启动本项目

在工作区根目录的终端中执行以下命令。源码仓的虚拟环境包含本次改动，
旧版全局 `mf` 可能没有 `codex-pretool`。

```bash
source meta-flow/.venv/bin/activate
mf hook codex-pretool --help
codex
```

| 角色 | 从本工作区根启动 | 用途 |
|---|---|---|
| manager | `codex` | 计划、派发、验收 |
| designer | `codex -C meta-contract` | 规格与接口设计 |
| worker | `codex -C meta-flow` | 执行一张任务卡或独立评审 |
| maintainer | `codex -C .meta-flow/maintainer` | 工具与模板维护 |

1. 在目标目录检查 `AGENTS.md` 和 `.codex/hooks.json`。确认当前项目可信，再通过
   `/hooks` 审查并信任两条命令，重新启动会话。未经信任的钩子可能被跳过。
2. 请 Codex 在会话内执行 `mf role --json`。核对 `role`、`project_id`、
   `anchor.source=session-start`、`anchor.contract_dir` 以及
   `anchor.session_id` 与 `session_id` 一致。若仍显示旧的 `user-tty` 锚点或空 ID，
   检查 PATH、目录、钩子信任和写权限，再启动新会话。不要手工伪造会话标识。
3. 在工作区写入沙箱下，子项目会话可能需要额外授权写入工作区的
   `.meta-flow/session-roles/`、契约库的 `state/` 和对应任务目录。
   根据任务范围为必要路径授权。钩子不扩大沙箱权限。
4. manager 用 `mf status` 与 `mf task prompt <id>` 核对当前任务。
   worker 从 `mf task show <id> --packet` 开始，依次执行 `start`、
   `heartbeat`、实现与自测、记录证据并 `submit`。评审另开独立会话并使用不同 owner。

[Codex 指令发现规则](https://developers.openai.com/codex/guides/agents-md/)
决定入口文件的加载顺序。同目录的 `AGENTS.override.md` 可能覆盖入口。
可用本机支持的 `codex debug prompt-input` 在目标目录检查实际加载的指令，
避免把完整提示词写入任务证据。

## 安装、刷新与卸载

在已有工作区根由 manager 或 maintainer 运行。新工作区先按 README 完成
`mf bootstrap`、`mf install claude`、`mf workspace init/attach` 和角色安装。
这些步骤会生成旧版兼容配置，执行过程无需启动 Claude 客户端。

```bash
mf install codex --workspace --dry-run
mf install codex --workspace
mf install codex --project-dir ./frontend
mf uninstall codex --workspace --dry-run
mf uninstall codex --workspace
```

单目录模式默认为当前目录。`--workspace` 处理根目录、已安装的契约库和独立
maintainer 目录，以及已注册的子项目。工作区外的角色目录需单独指定。
新增子项目或升级后重新运行安装即可。先卸载 Codex，再删除基础角色安装记录。

安装维护 `AGENTS.md` 中的 `meta-flow:codex` 区块，并合并两组 hook。
卸载只删除该区块和与模板完全相同的 hook 组。自定义内容放在区块外。
手工改过的 hook 需检查是否重复。项目入口可以被 Git 跟踪，提交前核对团队约定。

## 支持范围

- `SessionStart` 用宿主事件中的会话 ID 生成角色锚点。CLI 按显式参数、
  `CLAUDE_CODE_SESSION_ID`、`CODEX_THREAD_ID`、`CODEX_SESSION_ID` 的顺序取值。
  避免在另一个宿主的会话内嵌套启动。
- `PreToolUse` 将 Bash 交给现有命令守卫，把 `apply_patch` 的增加、删除、修改及
  移动两端逐个交给写路径守卫。任一路径被拒绝即拒绝整批。未覆盖 MCP、自定义工具
  或未加载钩子的客户端。此机制用于减少误操作，不能替代操作系统权限。
- `mf task review dispatch <review-id> --host codex --owner <owner> --session-id <id>`
  只记录派发请求。实际评审需在新会话启动。根据
  [Codex Hooks 文档](https://developers.openai.com/codex/hooks/)，子代理事件可沿用父会话 ID，
  因此不能据此证明评审独立。
- Codex 执行的任务通过租约、状态与心跳监视。不会查询 Claude 进程或读取其日志，
  不支持用 `--stop-on-stuck` 终止 Codex 进程。旧任务缺少宿主信息时沿用旧监视逻辑。
