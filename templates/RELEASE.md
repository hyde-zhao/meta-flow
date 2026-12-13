# RELEASE-<version>

> 类型：RELEASE；owner: manager/maintainer；roadmap: R<n>；phase: P<n>
> version: x.y.z；target: x.y.z；branch: main
> 发布≠关闭：关闭/归档/main 交接归 P6。

## 1. 范围与变更

| 变更 | 来源（REQ/MFP/CHG/SP/IT） |
|---|---|
| | |

## 2. 发布步骤表

| step | executor | next_owner | evidence | gate |
|---|---|---|---|---|
| 版本/说明 | worker | manager | pyproject/source/RELEASE-NOTES | release check |
| 评审 | manager | maintainer | 验收记录 | 用户发布授权 |
| freeze/smoke | maintainer | manager | RELEASE-<version>.yaml / smoke log | mf release check --require-tag |
| tag/push | maintainer | manager | tag v<version> / commit | 用户授权 |

每一步交接前 next_owner 必填；`mf task prompt` 显示下一责任。

## 3. 检查清单

- [ ] `pyproject.toml`/源码 `__version__`/`delivery.yaml`/`RELEASE-NOTES.md` 一致
- [ ] `mf release freeze --version <version>` / `mf release check --require-tag` 通过
- [ ] smoke/回归证据；`mf doctor` 0 error
- [ ] 全局模板校验：`mf bootstrap --force` 后 `~/.meta-flow/agents/*.md`、`templates/CLAUDE.*.md`、skills/standards 与源码一致（重点角色提示词）；生产项目 `mf upgrade` 后抽查 `.claude/agents/` 与 `CLAUDE.md` 受管块
- [ ] 用户发布授权（`--approved-by`）
- [ ] MFP/BUG resolution 记录（如适用）

## 4. 证据与下一责任

- evidence：release manifest、smoke、tag、用户授权记录
- next_owner：
