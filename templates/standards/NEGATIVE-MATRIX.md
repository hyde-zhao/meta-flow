# NEGATIVE-MATRIX — 安全负向矩阵

每条安全/角色/guard 任务必须覆盖“入口 × 变形 × shell × 环境”矩阵；没有用例的格
子写降级原因与风险接受人，不得留空。第 1 轮覆盖冻结类别，第 2 轮起 delta-only
只复验变更类，最多 3 轮。

| 入口 | 变形 | shell | 环境 | 期望 | 证据 |
|---|---|---|---|---|---|
| mf CLI | 直接命令 | 顶层 | 正常会话 | deny/allow | |
| 命令首词/前缀 | alias/launcher/未知前缀 | `sh -c` / `bash -c` | 会话锚点 | deny | |
| 参数伪装 | 选项值/引号/拆分拼接 | 嵌套 shell | 显式 env | deny | |
| 操作符/替换 | `|`、`&&`、`;`、`$()`、重定向 | `bash -c` | 多会话 | deny | |
| 跨项目/跨子项目 | 其他交付库路径 | 顶层 | 其他 project_id | deny | |
| 模块入口 | `python -m`、importlib/getattr | 顶层 | 无 session_id | deny | |
| 脚本/别名 | subprocess 列表/字符串、alias | 嵌套 shell | 显式 env | deny | |
| 文件/工具层 | 直接 Write/Edit、`cp/mv/tee` | — | 提交后/无 lease | deny | |
| 只读检索 | grep/cat、`mf context expand` | 顶层 | — | allow | |
| 版本控制 | commit/tag 消息含词元 | 顶层 | — | allow | |
| session/owner | 同 session 评审、伪造 viewer | — | 改名/无 session | deny | |

## 执行要求

- 每个“入口”至少一条正例（真实调用被拒）与一条负例（正常维护命令不误拦）。
- 类封闭：类别清单在安全卡冻结；同轮新增类别需新 BUG/MFP/CHG。
- delta-only：第 2 轮起只复验上一轮变更类别；不得全量重跑或逐轮扩类。
- 连续两轮出现同类绕过：暂停返工，回到设计/威胁模型，记录 BLOCKED 与决策。
