"""ArtifactStore：证据写入、读取、恢复与定位（SPEC-R5-BLOB / SP-02）。

公开命令：
- ``stage(project, candidate, digest, size, media, policy, ...)``
- ``attach(uploadId, objectVersion, expectedRev)``
- ``fetch(evidenceId, range?, purpose)``
- ``repair(evidenceId, suppliedObject)``
- ``relocate(evidenceId, expectedLocationRev, target, operationId)``

辅助：逻辑引用解析 ``resolve``/``preflight``、契约元数据导入导出
``import_metadata``/``contract_metadata``、状态与操作查证 ``evidence_state``/
``operation_status``。边界与失败语义见各方法文档与 SPEC-R5-BLOB。
"""

from __future__ import annotations

from .fetch_repair import _FetchRepairMixin
from .relocate import _RelocateMixin
from .runtime import _BaseService
from .stage_attach import _StageAttachMixin


class ArtifactStore(_BaseService, _StageAttachMixin, _FetchRepairMixin, _RelocateMixin):
    """绑定单个本机项目的 ArtifactStore。

    - ``store_root`` 默认 ``~/.meta-flow``，项目目录为
      ``<store_root>/projects/<projectId>/``（配置、本地索引、默认 artifacts）。
    - 配置缺失时默认只使用本地 artifacts 目录，不影响本地启动。
    - 不写契约、不自动同步、不自动删除用户原件、不跨项目搜索。
    """


__all__ = ["ArtifactStore"]
