# RELEASE SMOKE 证据模板（1.3.2 / MFP-0118）

> 发布任务 evidence 使用本模板；所有路径必须是**真实 workspace/交付库**路径，
> 不得仅用 /tmp fixture 替代（SPEC-R3-RELEASE REL-R05）。每项记录命令、
> 退出码与关键输出摘要；完整日志写入任务 evidence 目录。

## 1. 版本与来源

| 项 | 值 |
|---|---|
| 发布版本 | `<x.y.z>` |
| release task | `<R?-P?-T???>`（release_version 匹配） |
| 交付库路径 / commit | `<真实路径>` / `<sha>` |
| 分支 | `main`（或有记录的维护分支） |
| mf 工具版本 | `mf --version` → `<x.y.z>` |
| 全局 template_version | `<~/.meta-flow/manifest.yaml>` → `<值>` |

## 2. 全局与安装镜像（修复顺序 1–3）

| # | 步骤 | 命令 | 退出码 | 证据/摘要 |
|---|---|---|---|---|
| 1 | 全局工具刷新 | `mf dev install --yes` | | `mf --version` 与源码一致 |
| 2 | 全局模板强制刷新 | `mf bootstrap --force` | | `.bak` 备份路径；`mf doctor --global` OK |
| 3 | 项目根 upgrade | `mf upgrade --project-dir <根> --dry-run` / 实际 | | `plan.mutations=0` |
| 4 | contract upgrade | `mf upgrade --project-dir <contract>` | | `claude.managed_role=designer` |
| 5 | maintainer 独立安装 upgrade（存在时） | `mf upgrade --project-dir <根>/.meta-flow/maintainer` | | `claude.managed_role=maintainer`；`plan.mutations=0` |
| 6 | 子项目 upgrade（逐个） | `mf upgrade --project-dir <子项目>` | | `plan.mutations=0`；agents 含 reviewer |

## 3. 健康检查（修复顺序 4）

| 检查 | 命令 | 退出码 | 证据 |
|---|---|---|---|
| doctor 全局 | `mf doctor --global` | | 无漂移 warning |
| doctor 项目根 | `mf doctor --path <根>` | | `mf doctor: OK` |
| doctor 子项目 | `mf doctor --path <子项目>` | | `mf doctor: OK` |
| skill validate | `mf skill validate --project-dir <根>` | | 全部 OK |

## 4. 发布门禁（修复顺序 5–6）

| # | 步骤 | 命令 | 退出码 | 证据 |
|---|---|---|---|---|
| 1 | 角色/授权 | 用户终端 `mf role --as maintainer`；`mf maintainer authorize-external --action release\|"git push"\|"git tag"` | | 授权记录（短时有效） |
| 2 | freeze | `mf release freeze --version <v> --task <task>` | | `release/RELEASE-<v>.yaml`（frozen） |
| 3 | preflight | `mf release preflight --version <v> --source-dir <交付库>` | 0 | 记录 `.meta-flow/release-preflight/<v>.yaml`；`ok=true`、`manifest_digest=<sha256>`、`checked_at=<时间>` |
| 4 | annotated tag | `git tag -a v<v> -m "Release <v>"` | | `git cat-file -t refs/tags/v<v>` → `tag` |
| 5 | release check | `mf release check --version <v> --source-dir <交付库> --require-tag` | 0 | `ok=true`（含 release_preflight 检查项） |
| 6 | commit/tag/push | 授权后 `git push origin main` / `git push origin v<v>` | | push guard 输出；仅当前分支与 release tag |

## 5. 负向验证（固定清单）

| 场景 | 命令 | 期望 |
|---|---|---|
| 未授权 tag push | 移除授权后 `git push origin v<v>` | deny（要求外部授权） |
| 非法 push | `git push --all` / `git push --mirror` | deny（全量/镜像） |
| 轻量 tag | `git tag v<v>` 后 preflight | deny（必须 annotated） |
| 跳过 preflight | 未生成记录直接 `mf release check` | 非零退出（release_preflight 失败） |
| 错误角色 | manager/worker 执行 `mf release preflight` | 非零退出并提示 `mf role --as maintainer` |
| 失败记录恢复 | 失败记录存在时 `mf release preflight --reset --version <v> --reason "<原因>"` | 记录删除、ledger `release.preflight.reset`；manifest/tag 不变；重跑 preflight 后恢复 |

## 6. 签署

| 角色 | 结论 | 时间 |
|---|---|---|
| maintainer（执行） | | |
| manager（评审/终审） | | |
| 用户（发布授权） | | |

> 发布 ≠ 关闭；P6 关闭另办。preflight 失败时发布任务保持未就绪。
