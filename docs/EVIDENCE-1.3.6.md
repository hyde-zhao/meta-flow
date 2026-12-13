# EVIDENCE 1.3.6 — 证据分层、入库过滤与受控读取（0143/0142/0133）

**状态**：源码文档（R3-P4-T103），随 1.3.6 候选交付；不代表已发布或已通过发布门。
**范围**：任务 evidence 与 packet must_read、standalone verify evidence 基座、fix 任务
读取前置 verify 任务 evidence；不新增 shell 门卫或任意 shell 语义承诺。

## 1. 证据分层（0143）

- **摘要层**：`mf task submit` 在任务卡写入 `evidence_summary`
  （files/bytes/raw_files/raw_bytes/tree_digest/thresholds），并写入 ledger
  `task.submit.evidence_tree_digest`；便于不打开 payload 复核。
- **索引层**：packet 与 review-packet 只列证据路径、大小与单文件 sha256；
  `_evidence_tree_digest` 对“相对路径 + 单文件 sha256”生成 16 位摘要，
  与逐文件 digest 对应，可复核。
- **payload 层**：原始日志/运行产物留在任务 bundle `evidence/`（process paths 授权），
  不内联 packet、不复制进 dev-record/handoff 正文；review-packet 只给摘要与索引。
- **存量证据**：不删除、不改写；accepted/cancelled 历史任务按存量保留，阈值检查跳过。

## 2. 入库阈值（docs/doctor）

阈值常量在 `src/meta_flow/doctor.py`，与本文保持同步：

| 检查 | 阈值 | 行为 |
|---|---|---|
| 单任务证据文件数 | 40 | submit warning；`mf doctor process` 非零退出 |
| 单任务 payload 总量 | 1 MiB | 同上 |
| 单文件原始日志/运行产物 | 256 KiB | 同上 |
| 运行产物目录（`__pycache__`/`.pytest_cache` 等） | 出现即报 | 同上 |

- 内部快照 `diff.patch`、`worktree-start*.json`、`ownership.json`、`heartbeat.json`、
  `blocked.json`、`watch-report.json`、`stuck-report.md` 不计入 payload 体积。
- `mf doctor --path` 以 warning 提示活动任务阈值；`mf doctor process` 以 issue +
  非零退出码报出。
- 超阈值处置：原始日志/运行产物归档到 contract 外；任务 bundle 保留摘要、退出码、
  关键行与 sha256，并在 dev-record/handoff 索引。
- **ruff**：不使用 `exclude` 兜底运行产物/证据目录；生成目录由 ruff 默认 exclude
  处理，`uv run ruff check` 覆盖源码与测试。

## 3. standalone verify evidence 基座（0142）

- `kind=verify` 任务（含无 pipeline 的 standalone verify）`evidence_base: bundle`：
  evidence 只写任务 bundle `evidence/`（process paths 授权）。
- guard 对 verify 任务的交付库 `evidence/` 写入**无条件拒绝**，不依赖
  `allowed_paths` 形态：绝对路径、`**`、`eviden?e/**`、`evidence*/**` 等通配
  同样不可授权（F2）；bundle `evidence/` 仍由 process paths 授权。
- `deliverables`/`acceptance.target` 中的 `evidence/` 路径同样按 bundle 基座；
  出现 `..` 逃逸时 create/validate/start fail-closed（acceptance 口径已纳入）。
- 非 evidence 路径（如 `tests/**`、`src/**`）仍按 `allowed_paths_base`（交付库）解释。

## 4. fix 任务受控读取前置 verify evidence（0133）

- fix 任务 `start`/`rework`（含非 pipeline 的 `mf task rework`）时，从
  `depends_on` 中 `kind=verify` 的任务 bundle `evidence/` 收集 payload 文件
  （最多 15 个、512 KiB），写入 `task.inputs.depends_on_verify_evidence`，并记录
  `prerequisite_verify_evidence`（task/path/bytes/digest）。
- packet 的 `must_read` 与 `## Prerequisite verify evidence` 列出这些精确路径；
  `Read`/`mf context expand` 只按任务 inputs 放行。
- guard 只放行 must_read/inputs 的精确路径；**未列入的其他 verify evidence、
  其他任务、其他版本仍拒绝**；写仍拒绝。超出预算的部分记 `omitted`，按需受控 expand。

## 5. 验证与负向矩阵

- 定向：`uv run --frozen pytest -q tests/test_task.py tests/test_guard.py
  tests/test_cli.py tests/test_doctor.py tests/test_verify.py`。
- 工具：`mf doctor process`、`mf docs check`、`mf task validate`、`uv run ruff check`。
- 负向矩阵：
  - N1 证据超阈值（raw 单文件/文件数/总量/运行产物目录）→ doctor process 报错；
  - N2 standalone verify evidence 写交付库 → guard 拒绝（字面/绝对/通配形态均拒绝），
    bundle evidence 放行；
  - N3 fix 任务读取无关 verify evidence → guard 拒绝，must_read 精确路径放行；
  - N4 证据 digest 缺失/不一致 → 索引标 `sha256:unavailable` 或 tree digest 变化；
    **不主动校验不一致**：1.3.6 安全模式不防篡改/第三方（CHG-0034），digest 仅用于
    复核与变更发现；manager 已接受该口径与残余（接受人 manager，记录见 dev-record §7）；
  - N5 用 ruff exclude 兜底运行产物 → 配置检查拒绝。
- L1 自验不替代独立评审与 manager 验收；不删除存量证据，V1 抽查关键 acceptance。
