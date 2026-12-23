# Meta Flow 存储与改进建议

**当前保留 Git、YAML、Markdown 和 NDJSON。** 短期优先解决重复解析、并发写入和证据收集问题。可重建的本地 SQLite 索引和远程对象存储分别解决不同问题，按实际压力独立引入。

## 工作区实测

2026-12-23 在本项目 `meta-contract` 工作树测量，未读取历史归档。文件体积按字节汇总，MiB 以 1024² 字节计算。工作树包含本地未提交记录。

| 观察范围 | 结果 | 对决策的影响 |
|---|---:|---|
| 按 mf 路径匹配的任务卡 | 115 张，约 709 KiB | 元数据很小，主要耗时在反复解析 |
| roadmap 目录 | 2,071 个文件，30.65 MiB | 仍适合本地检出 |
| 其中 evidence 目录 | 1,259 个文件，25.61 MiB | 约占 84%，优先优化收集策略 |
| 证据中的补丁 | 85 个，共 12.20 MiB，最大约 708 KiB | 保留可审阅差异，评估重复快照 |
| 证据中的 pytest-tmp | 164 个文件，约 341 KiB | 含两份模板 TASK.yaml，递归统计会误报任务数 |
| state/ledger.ndjson | 3,090 行，约 835 KiB | 继续使用顺序追加和尾部读取 |
| Git 压缩包 | 10.50 MiB | 目前缺少因克隆体积引入远程对象存储的依据 |

在同一台机器上，直接调用 `task.list_tasks` 三次，原始耗时 2.36、1.53、1.48 秒。
独立对照读取相同的 115 份 YAML，SafeLoader 用时 1.39–1.53 秒，CSafeLoader 用时 0.15–0.19 秒，解析对象相等。
本次让任务、守卫与状态的常用读取路径优先使用 CSafeLoader，无 LibYAML 时回退到 SafeLoader。
修改后三次 `list_tasks` 耗时 0.20、0.20、0.21 秒。以上是本机函数测量，不包含 CLI 启动时间，也不代表长期 P95。

从工作区根复测，避免在基准中触发任务状态更新。

```bash
meta-flow/.venv/bin/python - <<'PY'
from pathlib import Path
from time import perf_counter
from meta_flow.task import list_tasks
root = Path("meta-contract")
for _ in range(3):
    start = perf_counter()
    rows = list_tasks(root)
    print(len(rows), perf_counter() - start)
for pattern in ["*/phases/*/tasks/T*/TASK.yaml", "**/*", "**/evidence/**/*", "**/evidence/**/*.patch"]:
    sizes = [p.stat().st_size for p in (root / "roadmap").glob(pattern) if p.is_file()]
    print(pattern, len(sizes), sum(sizes))
PY
```

## 改进顺序

1. **状态正确性**。改造前的工作区 README、manager 说明和 `state/current.json` 分别描述 R0、R3 P1 和 R3 P4，旧 TTY 记录还指向另一契约目录。工作区 README 已改为引导查询 `mf status`，建议在 doctor 中核对角色锚点、工作区注册和契约根。把 `task._save` 的直接覆写改成同目录临时文件加原子替换。对领取、返工和提交，在锁内重新核对版本和租约，防止两个进程同时领取。增加并发领取与中断恢复测试。原子替换单文件仍无法保证多文件事务，需要明确任务卡、ledger 与派生状态的恢复顺序。
2. **读路径和可维护性**。`task.list_tasks`、`state._source_digest`、`guard._active_tasks` 和 `guard._reporting_tasks` 重复扫描任务卡。下一步在单次只读操作内复用任务集合，写后失效。记录列表、状态和多文件补丁检查的 P50/P95。把任务状态机、宿主监视、证据归集和 CLI 参数拆开，平台差异留在适配层。
3. **证据治理**。按声明的文件清单收集，排除测试临时目录、缓存和依赖树。入库前检查密钥、个人信息、重复摘要和大文件。优先保留短摘要、验收结果、必要差异和可定位的证据清单。保留现有证据，清理历史需单独评估。
4. **宿主一致性**。用相同的示例任务覆盖 Claude 与 Codex 的领取、越界拒绝、心跳、返工及独立评审。把钩子未信任、环境变量冲突、旧版 mf 和角色入口缺失加入诊断。

## 何时引入 SQLite 或 S3

下列数值是建议的试点触发条件，按团队体验调整。

| 触发信号 | 试点 | 验收和回退 |
|---|---|---|
| 消除重复扫描后，常用列表或状态查询 P95 仍超过 1 秒，或跨项目查询成为常态 | 每个工作树在本地 `.meta-flow/` 建 SQLite 只读查询索引，索引任务 ID、阶段、状态、交付库、依赖、源路径与摘要 | 增删改、切分支、合并和损坏后与原文件全扫一致。可删库重建。租约、授权、验收继续校验源文件 |
| 单份证据经常超过 10 MiB、每月新增数百 MiB，或出现跨机器分发、保留期和访问审计需求 | 先提供本地文件与 S3 兼容的两种证据后端，只迁移新增的大型日志、视频、二进制包 | 先上传并校验，再提交含对象键、摘要、大小、类型和保留期的清单。下载后复核，失败时保留本地副本并标明未同步，禁止缺证据通过验收 |
| 多台机器需要实时抢占同一任务或强一致审批 | 评估服务端 API、事务数据库及审计事件，单独设计幂等与并发控制 | 用并发冲突、断连重试和恢复演练验证，避免把共享文件当作分布式锁 |

SQLite 的 WAL 要求相关进程位于同一主机，同时仅支持一个写入者，详见 [SQLite WAL 文档](https://sqlite.org/wal.html)。
不要将活动数据库提交到 Git、放到共享网络文件系统或用 S3 同步。
若部署 S3，用项目隔离的私有前缀、最小权限、加密、短期凭据与生命周期规则。清单不得包含长期密钥或签名 URL。
按[对象完整性校验文档](https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity.html)校验上传和下载，定期巡检缺失引用与孤儿对象，保留离线导出能力。
