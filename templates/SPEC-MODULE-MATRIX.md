# SPEC-MODULE-MATRIX — 规格包-模块矩阵（SP/SPM）

> machine truth：DP front matter `spec_packages`（SPM）；本矩阵是其人类可读视图，二者必须一致。
> 每个 SP 一行；一个 SP 只能属于一个子项目；一个模块可承载多个 SP；一个模块可参与多个 SP。

| sp_id | subproject | modules（主责/参与） | work_items | specs | interfaces | acceptance | dependencies | status | tasks（IT/verify） | 验证任务 |
|---|---|---|---|---|---|---|---|---|---|---|
| SP-01 | auth | auth（主责）/web、gateway | REQ-0001 | SPEC-AUTH-001 | POST /login；session cookie 契约 | A1、A2 | — | accepted | T010（IT）、T011（verify） | T011 |
| SP-02 | billing | billing（主责）/auth、web | REQ-0002 | SPEC-BILL-001 | 订单/权限事件契约 | A1 | SP-01 | draft | — | 待定 |
| SP-03 | web | web（主责） | REQ-0002 | SPEC-REPORT-001 | 只读 API；错误码契约 | A1 | SP-02 | draft | — | — |

## 字段说明

| 字段 | 说明 |
|---|---|
| `sp_id` | 形如 `SP-01`（`^SP-[0-9]{2,}$`），同一 R 内唯一 |
| `subproject` | 单值；一个 SP 只能属于一个子项目；多子项目必须拆多 SP |
| `modules` | 非空；第一个为主责模块，其余为参与模块；跨模块接口/数据契约写清 |
| `work_items` | 非空；必须是 DP `requirements`+`mfps` 中声明过的 WI |
| `specs` | 非空；每个 SPEC 至少映射一个模块 |
| `interfaces` | 可选；模块间/子项目间接口、事件、错误码契约 |
| `acceptance` | 非空；引用 RP/SPEC 验收项（A1…） |
| `dependencies` | 可选；SP/WI/外部依赖 |
| `status` | `draft｜accepted｜rejected｜dispatched｜implemented｜verified｜released` |
| `tasks` | IT/verify 任务 id；1 SP = 1 IT 默认（release 任务除外） |
| 验证任务 | 跨模块/跨子项目规格的独立验证任务；单模块可由 IT 自验 |

## 检查

1. 每个 SPEC 有主责模块与验证任务；每个 IT 的 `spec_package`/`spec_lite`、`module`、`spec_ids` 能在矩阵中找到。
2. 矩阵行与 DP `spec_packages` 一一对应；无重复 SP、无孤儿 SPEC、无未映射模块。
3. 未 accepted（及下游 status）的 SP 不得派发 IT；P2 退出冻结 SPM；P2 后新增/变更 SP 走 CHG 重新基线。
4. 跨模块规格（模块数 > 1 且存在模块间接口/数据契约）必须有独立 `kind: verify` 任务；
   跨子项目规格由 designer 验证。
5. 矩阵缺失、与 SPM 不一致或验收项为空时，不得进入 P3/P4 派发。
