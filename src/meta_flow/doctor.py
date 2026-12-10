"""流程门禁：批次/阶段交接与派发失败处置检查（MFP-0121）。

本模块只做只读检查，不写契约/交付文件；错误以可读字符串返回，由
``mf doctor process`` 汇总输出并以非零退出码提示。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

# 批次/阶段交接必须包含的「下一会话开场」小节与收口提醒标记。
NEXT_SESSION_HEADING = "下一会话开场"
CLEAR_MARKERS = ("/clear", "新会话")
ROADMAP_PATTERN = re.compile(r"R\d+")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _current_roadmap(contract: Path) -> str:
    """读取当前路标；失败时返回空串（调用方可显式传入 roadmap）。"""
    try:
        from .state import read_current

        return str(read_current(contract).get("roadmap") or "")
    except Exception:  # noqa: BLE001 - 只读门禁不允许因状态缺失而崩溃
        return ""


def _iter_handoff_files(contract: Path):
    """枚举批次/阶段交接文件；任务 bundle 的 handoff.md 不在此范围。"""
    seen: set[Path] = set()
    for dirname in ("handoff", "handoffs"):
        base = contract / dirname
        if not base.is_dir():
            continue
        for path in sorted(base.glob("HANDOFF-*.md")):
            if path.is_file() and path not in seen:
                seen.add(path)
                yield path
    roadmap_base = contract / "roadmap"
    if roadmap_base.is_dir():
        for path in sorted(roadmap_base.glob("R*/**/HANDOFF-*.md")):
            if path.is_file() and path not in seen:
                seen.add(path)
                yield path


def _roadmap_tokens(path: Path, text: str, contract: Path) -> list[str]:
    """从相对路径或 front matter ``roadmap:`` 提取路标 id。"""
    try:
        relative = path.relative_to(contract).as_posix()
    except ValueError:
        relative = path.as_posix()
    tokens = ROADMAP_PATTERN.findall(relative)
    if not tokens:
        match = re.search(r"^roadmap:\s*(R\d+)", text, re.MULTILINE)
        if match:
            tokens = [match.group(1)]
    return tokens


def handoff_boundary_issues(
    contract: Path, *, roadmap: str | None = None
) -> list[str]:
    """检查当前路标的批次/阶段交接是否含下一会话开场与收口提醒。

    - 只检查 ``HANDOFF-*.md``（``handoff/``、``handoffs/`` 或
      ``roadmap/R*/**/`` 下），不检查任务 bundle 的 ``handoff.md``。
    - 已知当前路标时，只检查路径/front matter 命中该路标的文件；
      无路标标记的历史文件按 legacy 跳过，避免对旧交接误报。
    - 缺「下一会话开场」或收口缺 ``/clear``/新会话提醒时返回 issue。
    """
    contract = Path(contract)
    current = roadmap if roadmap is not None else _current_roadmap(contract)
    issues: list[str] = []
    for path in _iter_handoff_files(contract):
        text = _read_text(path)
        if not text.strip():
            continue
        tokens = _roadmap_tokens(path, text, contract)
        if current and current not in tokens:
            # 当前路标已知：跳过其他路标或无路标标记的历史交接。
            continue
        relative = path.relative_to(contract).as_posix()
        if NEXT_SESSION_HEADING not in text:
            issues.append(
                f"批次/阶段交接缺「{NEXT_SESSION_HEADING}」: {relative}"
                "（需 mf role --json、读 handoff、mf task prompt）"
            )
        if not any(marker in text for marker in CLEAR_MARKERS):
            issues.append(
                f"批次收口缺 /clear 或新会话提醒: {relative}"
            )
    return issues


def maintainer_template_report(path: str | Path) -> dict[str, list[str]]:
    """检查 maintainer 安装镜像的模板版本/必需段落/digest。

    R3-P4-T054（DP-R3-P4-1.3.3 §B.1/§B.5）：只读检查，不写文件。
    - ``errors``：project_kind 非法、模板与 kind 不匹配、agent 缺失、必需段落
      缺失、digest 不一致、CLAUDE 受管块缺失（fail-closed 依据）。
    - ``warnings``：身份 pending（bootstrap 占位）、模板版本落后（需 mf upgrade）。
    非 maintainer 安装返回空。
    """
    from . import global_store, templates
    from .install import InstallError, load_install_manifest

    project = Path(path).expanduser().resolve()
    report: dict[str, list[str]] = {"errors": [], "warnings": []}
    try:
        manifest = load_install_manifest(project)
    except InstallError:
        report["errors"].append(
            f"缺少安装记录: {project / '.meta-flow/install.yaml'}"
        )
        return report
    if manifest.get("role") != "maintainer":
        return report

    kind = str(manifest.get("project_kind") or "").strip()
    if kind not in templates.MAINTAINER_TEMPLATE_BY_KIND:
        report["errors"].append(f"maintainer project_kind 非法: {kind!r}")
        return report
    expected_template = templates.MAINTAINER_TEMPLATE_BY_KIND[kind]
    if manifest.get("template") != expected_template:
        report["errors"].append(
            "maintainer 模板与 project_kind 不匹配: "
            f"{manifest.get('template')!r} != {expected_template!r}"
        )
    expected_status = "pending" if kind == "pending" else "complete"
    if manifest.get("identity_status") != expected_status:
        report["errors"].append(
            "maintainer identity_status 不匹配: "
            f"{manifest.get('identity_status')!r} != {expected_status!r}"
        )
    if kind == "pending":
        report["warnings"].append(
            "maintainer 身份 pending：完成 mf workspace init/attach 或 mf upgrade 回填"
        )

    agent_rel = Path(".claude/agents/maintainer.md")
    agent_path = project / agent_rel
    if not agent_path.is_file():
        report["errors"].append(f"maintainer agent 缺失: {agent_rel}")
    else:
        content = agent_path.read_text(encoding="utf-8")
        report["errors"].extend(templates.maintainer_template_issues(kind, content))
        digest = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        if manifest.get("prompt_digest") != digest:
            report["errors"].append(
                "maintainer 提示词 digest 与安装记录不一致（提示词被修改或模板漂移）"
            )

    claude_path = project / "CLAUDE.md"
    if not claude_path.is_file():
        report["errors"].append("maintainer CLAUDE.md 缺失")
    else:
        text = claude_path.read_text(encoding="utf-8")
        if "meta-flow:maintainer:start" not in text or "meta-flow:maintainer:end" not in text:
            report["errors"].append("maintainer CLAUDE.md 缺少受管块")

    try:
        global_version = global_store.load_manifest().get("template_version")
    except global_store.GlobalStoreError:
        global_version = None
    recorded = manifest.get("template_version")
    if global_version and recorded != global_version:
        report["warnings"].append(
            f"maintainer 模板版本 {recorded} 与全局 {global_version} 不一致；"
            "运行 mf upgrade 刷新"
        )
    return report


def maintainer_template_issues(path: str | Path) -> list[str]:
    """返回 maintainer 安装镜像的模板错误列表（doctor/测试用；空 = 通过）。"""
    return maintainer_template_report(path)["errors"]

