# 从 1.3.6 升级到 1.3.7

先备份全局模板目录（默认 `~/.meta-flow`，设置了 `META_FLOW_HOME` 时以该目录为准）、工作区安装记录与契约库中的定制内容。停止旧会话。在工作区外用原安装工具安装已核实的 1.3.7 wheel。以下示例适用于原先使用 uv tool 的环境，路径替换为实际下载位置。

```sh
uv tool install --force /path/to/meta_flow-1.3.7-py3-none-any.whl
mf --version
mf bootstrap
mf doctor --global --json
```

确认 `mf --version` 输出 1.3.7。普通升级使用 `mf bootstrap`，只在全新环境或已确认覆盖全局定制时使用 `mf bootstrap --force`。全局 agents、CLAUDE 模板的跨版本迁移可能写入备份并刷新，检查输出列出的 `.bak`。受管标准未修改时自动更新，已修改或缺乏安装摘要时保留原文，检查同目录的 `.new` 并人工合并。

## 核对工作区后再升级

从工作区根读取 `.meta-flow/workspace.yaml` 的 `contract_dir`。比较根目录和子项目 `.meta-flow/install.yaml` 中的 `workspace_root`、`contract_dir` 与实际绝对路径，根安装的相对路径按工作区根解析。核对契约库 `workspace/mf.workspace.yaml` 中的项目 ID。目录移动后如有旧绝对路径，先备份本机安装记录，由维护者依据已确认的工作区和契约库修正旧绑定，再从正确目录新建会话。禁止把工作区指向旧安装记录中的其他契约库。

```sh
mf role --json
mf upgrade --dry-run
mf upgrade
mf upgrade --dry-run
mf upgrade --dry-run
mf doctor --global --json
mf doctor
```

- 在工作区根用 manager 身份操作。宿主会话应看到当前会话 ID、`session-start` 和正确的契约库。过期的 `user-tty` 回退会被拒绝并提示，专属会话锚点冲突时应重开独立会话。出现绑定错误、冲突或计划外改动时先停止升级并核对。
- 执行升级前检查第一次预检。项目标准定制保留在原位，候选模板写入 `.new`。如安装镜像冲突，先备份并检查差异，确认后才使用 `mf upgrade --force`。避免对契约库运行会覆盖定制的强制同步。
- 无未解决冲突时，升级后连续两次预检均应显示 `mutations` 为 0。检查全局 doctor 的 `ok` 和 `template_version_stale`。原样随包但未声明版本头的模板会单独提示，旧版或自定义无头内容仍需核对。项目定制以工作区内容为准。
- 维护者可用 `pytest -q tests/test_wheel.py` 构建并隔离安装 wheel，逐字核对全部受管标准，包括 BUGS、CONTEXT、IMPROVEMENTS。该测试需要 uv 和构建后端，离线环境请预先缓存构建依赖。

## 状态复核与回滚

升级后用 `mf task list` 和 `mf task show <id>` 核对在办任务。若原任务有替代标记，停止派发并核对后继任务。不要用旧版工具绕过替代检查。Codex 与 Claude 混合宿主尚未完成联合验收。

需要回滚时，停止会话并保留升级后的差异。用原安装工具重装已核实的 1.3.6 包，从备份恢复全局模板和工作区安装记录。逐项核对并恢复受影响的项目定制，保留升级后新增的任务记录。重开会话后复查版本、角色、绑定和 `mf doctor` 结果。
