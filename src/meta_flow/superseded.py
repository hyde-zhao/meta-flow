"""任务替代关系的只读投影。普通卡返回 None，有信号但无法核实的卡一律禁用。"""

from __future__ import annotations

import re
from pathlib import Path
from string import Formatter
from typing import Any

import yaml

from .yaml_io import read_yaml

TASK = r"R\d+-P\d+-T\d{3}"
REF = r"(?:CHG|BUG|MFP)-\d{4}"
REFERENCES = re.compile(rf"(?<![A-Za-z0-9_-]){REF}(?![A-Za-z0-9_-])")
Relation = dict[str, Any]


def _task_path(contract: Path, task_id: str) -> Path:
    if not re.fullmatch(TASK, task_id):
        raise ValueError(f"任务 ID 非法 {task_id}")
    road, phase, number = task_id.split("-")
    return contract / "roadmap" / road / "phases" / phase / "tasks" / number / "TASK.yaml"


def _local(contract: Path, path: Path) -> bool:
    """不跟随标记、任务或依据的符号链接，区分不存在与无法读取。"""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    if path.resolve() != contract.resolve() / path.relative_to(contract) or not path.is_file():
        raise ValueError(f"非本项目普通文件或路径越界 {path}")
    return True


def _records(contract: Path, ref: str) -> list[Path]:
    if ref.startswith("CHG-"):
        return [contract / "requirements" / "changes" / f"{ref}.md"]
    if ref.startswith("MFP-"):
        return [contract / "improvements" / f"{ref}.yaml"]
    return [
        contract / "bugs" / f"{ref}.yaml",
        *(contract / "roadmap").glob(f"R*/bugs/{ref}.yaml"),
    ]


_MAPPING = re.compile(
    rf"({TASK})\s*(?:(?:→|->|superseded[_ -]by[:：]?)\s*({TASK})"
    rf"|(?:由|被)\s*({TASK})\s*(?:取代|替代|接替))"
)


def _mappings(lines: list[str], source: str, *, marker: bool = False) -> set[str]:
    """新标记与决策共用独立行语法。不能从提案、引文或示例中摘取子串。"""
    targets = set()
    for line in lines:
        match = _MAPPING.fullmatch(line)
        if not match:
            raise ValueError("存在非独立映射或不明确的处置内容")
        if match[1] == source:
            targets.add(match[2] or match[3])
        elif marker:
            raise ValueError("标记中的原卡 ID 与目录不符")
    return targets


def _legacy_template(template: str) -> re.Pattern[str]:
    """旧文档只允许编号、日期和版本等变量，同名位置必须一致。"""
    fields = {
        "title": TASK,
        "road": r"R\d+",
        "phase": r"P\d+",
        "card": r"T\d{3}",
        "version": r"\d+\.\d+\.\d+",
        "date": r"\d{4}-\d{2}-\d{2}",
        "change": r"CHG-\d{4}",
        "mfp": r"MFP-\d{4}",
        "number": r"\d{4}",
        "count": r"\d+",
    }
    seen = set()
    parts = []
    for literal, name, _, _ in Formatter().parse(template.strip()):
        parts.append(re.escape(literal))
        if name in seen:
            parts.append(f"(?P={name})")
        elif name:
            parts.append(f"(?P<{name}>{fields[name.partition('_')[0]]})")
            seen.add(name)
    return re.compile("".join(parts))


_LEGACY_DOCUMENT = _legacy_template("""
# {title} SUPERSEDED（见 {change_old}）

- {card_doc}/{card_review}：{version_old} 旧 legacy 发布任务与 review 卡，未派发；由 **{road}-{phase}-{card_next}**
  （legacy 回退，{change_old}）取代。保留卡片与依赖关系，不再派发。
- 工具缺口：draft/blocked 卡无原生取消通道（MFP-{number}）；freeze 聚合门噪声
  （{mfp_freeze}）。

## {date} {version} 前置清理（{change}）

- {card_review}/{card_other} 已由 {card_tool} {number} 通道取消（ledger task.reject/review.cancelled）。
- {card_doc}（ready，document，executor=worker）无 manager 取消通道，保持 superseded 墓碑：
  **不得派发/开始/执行**；计划与发布门按 superseded 处理。
- 工具缺口：{mfp_cancel}（manager 无通道取消 worker-owned ready/draft document/release 任务）。
""")

_LEGACY_PIPELINE = _legacy_template("""
# {road}-{phase}-{card_pipeline} SUPERSEDED（{date_blocked}）

本任务（release pipeline 首次 dogfood）在 S3 publish 因工具集成缺口 BLOCKED：
`pipeline: release` 的 S3 期间任务必为 `in_progress`，而 `mf release freeze --task`
只接受 `accepted/submitted`（无 --force 绕过）。分析见
`stages/S3/s3-blocked-analysis.md`；工具缺口已登记 {mfp_publish}。

按 DP-{road}-{phase}-{version_plan} 预留回滚与 {change_review}，经 **{change_old}** 决策回退 legacy 单 release
任务：**{road}-{phase}-{card_next}**（release_version {version_old}）承载后续 freeze/preflight/tag/push/
安装 smoke 与终审。{card_pipeline} 的 S1（版本/文档）与 S2（发布评审 PASS_WITH_RISK）交付物
与证据由 {card_next} 复用；{card_pipeline} 保持 BLOCKED，不手工改派生状态。

- 决策：`requirements/changes/{change_old}.md`
- 工具缺口：`improvements/{mfp_publish}.yaml`（submitted）
- 后续任务：`roadmap/{road}/phases/{phase}/tasks/{card_next}/`

## {date} {version} 前置清理（{change}）

- manager 按 {mfp_recover} 恢复通道执行 `mf task release --force`（blocked→ready，CLI 合法
  转移）；因 worker-owned document 无取消通道，未能进一步收口。
- 语义不变：**superseded，不得派发/开始/发布**；ready 仅为中间态，不代表重回计划。
- 工具缺口：{mfp_cancel}（manager 无通道取消 worker-owned ready/draft document/release 任务）。
""")

_LEGACY_CLEANUP = _legacy_template("""
# {change} {version} 前置清理：{version_old} superseded 遗留管理卡处置

> status: approved
> approved_by: user（{date} 确认 {version} 前置核销：清理遗留管理卡 {card_doc}/{card_review}/{card_pipeline}/{card_other}）
> date: {date}

## 原因

1. 用户 {date} 确认 {version} 前置核销：关闭已验证 BUG、核销 {version_old} 已实施 MFP、
   **清理遗留管理卡 {card_doc}/{card_review}/{card_pipeline}/{card_other}**。
2. 四张卡均为 {version_old} 发布管理卡，已被 {change_old}/{card_next} legacy 单 release 取代：
   - {card_doc}（document，ready，executor=worker）：{version_old} legacy release 准备卡；
   - {card_review}（review，draft）：{card_doc} 的 review 卡；
   - {card_pipeline}（document，release pipeline S3）：pipeline dogfood 卡，S3 因工具缺口 BLOCKED；
   - {card_other}（review，draft）：{card_next} 的 review 卡（{change_review} 发布评审豁免）。
   bundle 内均已有 `SUPERSEDED.md`。

## 处置（{date}，manager）

| 卡 | 处置 | 结果 |
|---|---|---|
| {card_review} | {card_tool} {number} 通道（manager 取消 review 卡，源码 CLI） | **cancelled**（ledger task.reject/review.cancelled） |
| {card_other} | 同上 | **cancelled**（同上） |
| {card_pipeline} | `mf task release --force`（{mfp_recover} 恢复通道）后尝试 reject/withdraw | **ready**；无 manager 取消通道（executor=worker document/release），**保持 superseded 墓碑，不执行** |
| {card_doc} | 尝试 reject | 拒绝（executor=worker document）；**保持 ready/superseded 墓碑，不执行** |

## 与 {change_old} 的关系（显式记录）

- {change_old} 曾决定 {card_pipeline}“保持 BLOCKED/记录（superseded，不手工改派生状态）”。本次按 {version}
  前置清理尝试 {mfp_recover} 恢复通道：`mf task release --force` 将其 blocked→ready（CLI 合法
  状态转移，非手工改卡）；但因 worker-owned document 无取消通道，未能进一步收口。
- 结论：{card_pipeline} 语义仍为 **superseded、不得派发/执行/发布**；ready 状态仅是恢复通道的中间态，
  不代表重新进入计划。{card_doc} 同理。
- 不修改 TASK.yaml 状态字段、不手工伪造终态；工具缺口登记 **{mfp_cancel}**（manager 无通道
  取消 worker-owned ready/draft document/release 任务），{version} 内不实现（不在 {count} 张实施卡
  范围），{road_next}/后续版本评估。

## 影响

- 计划/派发：{card_doc}/{card_pipeline} 从 `mf task next/plan` 中人工排除；发布门/汇总时按 superseded 处理。
- 无需求/验收/发布范围变化；无源码改动。
- 证据：本 CHG、各卡 `SUPERSEDED.md`、{mfp_cancel}、ledger（{card_review}/{card_other} cancelled、{card_pipeline} release）。

## 补充（{date_addendum}，用户确认）

- {card_doc}/{card_pipeline} 墓碑**保留**，不手工改状态；待 {mfp_cancel}（manager 取消 worker-owned 卡通道）修复后处理。
- {version_next} 暂不开启；{phase} 保持 active，后续增量由用户另行决定。
""")


def _legacy_decision(text: str, ref: str, source: str) -> set[str]:
    """旧版只接受完整清理决策或独立的短清单，条目不可附加自由文本。"""
    prefix, short = source.rsplit("-", 1)
    text = text.strip()
    if text.startswith("#"):
        cleanup = _LEGACY_CLEANUP.fullmatch(text)
        if not cleanup or cleanup["change"] != ref:
            raise ValueError(f"{ref} 旧清理决策格式或处置不一致")
        cards = {cleanup[k] for k in ("card_doc", "card_review", "card_pipeline", "card_other")}
        if (
            cleanup["phase"] != prefix.split("-")[1]
            or len(cards) != 4
            or cleanup["card_next"] in cards
        ):
            raise ValueError(f"{ref} 旧清理卡号冲突")
        if short not in (cleanup["card_doc"], cleanup["card_pipeline"]):
            return set()
        return {f"{prefix}-{cleanup['card_next']}"}

    lines = text.splitlines()
    header = re.fullmatch(r"两卡已被 (?:CHG-\d{4}/)?(T\d{3}) legacy 单 release 取代[：:]", lines[0])
    if not header or len(lines) != 3:
        raise ValueError(f"{ref} 旧清单格式不符")
    cards = set()
    for line in lines[1:]:
        row = re.fullmatch(r"- (T\d{3})(?:（(?:document|pipeline S3)）)?", line.strip())
        if not row or row[1] in cards or row[1] == header[1]:
            raise ValueError(f"{ref} 旧清单条目不明确或冲突")
        cards.add(row[1])
    return {f"{prefix}-{header[1]}"} if short in cards else set()


class _EvidenceLoader(yaml.SafeLoader):
    """仅用于 BUG/MFP 依据，在构造字典前检查展开的键，防止静默覆盖。"""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError("替代依据的 YAML 键必须是字符串")
            if key in seen:
                raise ValueError(f"替代依据第 {key_node.start_mark.line + 1} 行重复 YAML 键 {key}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _confirms(contract: Path, ref: str, source: str, successor: str) -> bool:
    paths = [path for path in _records(contract, ref) if _local(contract, path)]
    if not paths:
        return False
    if len(paths) != 1:
        raise ValueError(f"{ref} 依据不唯一")
    path = paths[0]
    if path.suffix == ".yaml":
        record = yaml.load(path.read_text(encoding="utf-8"), Loader=_EvidenceLoader)
        if not isinstance(record, dict) or record.get("id") != ref:
            raise ValueError(f"{ref} 记录身份不符")
        if record.get("task") != source or not record.get("superseded_by"):
            return False
        if "status" in record and record["status"] not in (
            "approved",
            "accepted",
            "resolved",
            "fixed",
        ):
            raise ValueError(f"{ref} 处置状态未确认")
        targets = {str(record["superseded_by"])}
    else:
        text = path.read_text(encoding="utf-8")
        if "legacy 单 release 取代" in text:
            targets = _legacy_decision(text, ref, source)
        else:
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if lines[:1] == [f"# {ref}"]:
                lines.pop(0)
            if lines[:1] == ["> status: approved"]:
                lines.pop(0)
            targets = _mappings(lines, source)
    if targets and targets != {successor}:
        raise ValueError(f"{ref} 处置与标记冲突 {sorted(targets)}")
    return bool(targets)


def _legacy_marker(text: str, source: str) -> tuple[set[str], list[str]]:
    """只接受已核实的两类完整旧标记及短格式，任何额外正文均拒绝。"""
    text = text.strip()
    short = source.rsplit("-", 1)[1]
    for template, field in ((_LEGACY_DOCUMENT, "card_doc"), (_LEGACY_PIPELINE, "card_pipeline")):
        match = template.fullmatch(text)
        if match:
            if match[field] != short:
                raise ValueError("旧标记中的原卡 ID 与目录不符")
            return {f"{match['road']}-{match['phase']}-{match['card_next']}"}, [match["change"]]
    group = re.fullmatch(
        rf"# {TASK} SUPERSEDED\n- (T\d{{3}}(?:/T\d{{3}})*)：旧卡由 \*\*({TASK})\*\*\n"
        r"（回退）取代。\n## 前置清理（(CHG-\d{4})）\n工具缺口 MFP-\d{4}",
        text,
    )
    if group and short in group[1].split("/"):
        return {group[2]}, [group[3]]
    rollback = re.fullmatch(
        rf"回退任务：\*\*({TASK})\*\*（release_version \d+\.\d+\.\d+）承载后续 freeze。\n"
        r"- 后续任务：roadmap/(R\d+)/phases/(P\d+)/tasks/(T\d{3})/?\n"
        r"## 清理（(CHG-\d{4})）\n已恢复（blocked→ready）",
        text,
    )
    if rollback:
        return {rollback[1], f"{rollback[2]}-{rollback[3]}-{rollback[4]}"}, [rollback[5]]
    raise ValueError("旧标记含未核实正文或指向冲突，请核对清理记录")


def _parse(text: str, source: str, result: Relation) -> list[str]:
    title = re.search(rf"(?m)^#\s+({TASK})", text)
    if title and title[1] != source:
        result["diagnostic"] = f"标题 {title[1]} 与目录不符，按 {source} 核对决策"
    if not re.search(r"(?mi)^[ \t]*(?:superseded_by|basis)[ \t]*:", text):
        targets, refs = _legacy_marker(text, source)
    else:
        targets = set()
        bases = set()
        mappings = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            field = re.fullmatch(
                r"(source|task|task_id|superseded_by|basis)\s*:\s*(.*)", line, re.I
            )
            if not field:
                mappings.append(line)
            elif field[1].lower() == "basis":
                bases.add(field[2])
            elif field[1].lower() == "superseded_by":
                targets.add(field[2])
            elif field[2] != source:
                raise ValueError("标记中的原卡 ID 与目录不符")
        targets.update(_mappings(mappings, source, marker=True))
        if len(bases) != 1 or not re.fullmatch(REF, next(iter(bases))):
            raise ValueError("basis 依据无效或冲突")
        refs = list(bases)
    if len(targets) != 1 or not re.fullmatch(TASK, next(iter(targets))):
        raise ValueError(f"缺少唯一有效后继或声明冲突 {sorted(targets)}")
    result["superseded_by"] = targets.pop()
    return refs


def _direct(contract: Path, path: Path, data: dict[str, Any]) -> Relation | None:
    marker = path.with_name("SUPERSEDED.md")
    source = str(data.get("id") or "")
    result: Relation = {
        "id": source,
        "status": data.get("status"),
        "marker": str(marker.relative_to(contract)),
        "state": "unverified",
        "superseded_by": None,
        "basis": None,
        "diagnostic": "",
    }
    try:
        present = _local(contract, marker)
        if not present and not (data.get("superseded") or data.get("superseded_by")):
            return None
        if path != _task_path(contract, source) or not _local(contract, path):
            raise ValueError("TASK.id 与原卡目录不符")
        if not present:
            raise ValueError("有替代记录但缺少 SUPERSEDED.md")
        refs = _parse(marker.read_text(encoding="utf-8"), source, result)
        target = result["superseded_by"]
        if data.get("superseded", True) not in (True, target) or data.get("superseded_by") not in (
            None,
            target,
        ):
            raise ValueError("TASK.yaml 与替代声明冲突")
        if target == source:
            raise ValueError("后继不能是原卡")
        verified = [ref for ref in refs if _confirms(contract, ref, source, target)]
        if not verified:
            raise ValueError(f"没有核实原卡与后继的处置依据 {refs}")
        result.update(state="superseded", basis=verified[-1])
    except (ValueError, OSError, RuntimeError, yaml.YAMLError) as exc:
        result["diagnostic"] = str(exc)
    return result


def exclusion(contract: Path, path: Path, data: dict[str, Any]) -> Relation | None:
    """逐跳核对后继身份及标记，避免循环。返回值仅描述原卡，不改选后继。"""
    result = _direct(contract, path, data)
    if not result or result["state"] == "unverified":
        return result
    seen = {result["id"]}
    relation = result
    try:
        while relation:
            target = relation["superseded_by"]
            if target in seen:
                raise ValueError(f"替代关系循环 {target}")
            seen.add(target)
            other = _task_path(contract, target)
            if not _local(contract, other):
                raise ValueError(f"后继不存在 {target}")
            item = read_yaml(other)
            if not isinstance(item, dict) or item.get("id") != target:
                raise ValueError(f"后继身份不符 {target}")
            relation = _direct(contract, other, item)
            if relation and relation["state"] == "unverified":
                raise ValueError(f"后继 {target} 待核实 {relation['diagnostic']}")
    except (ValueError, OSError, RuntimeError, yaml.YAMLError) as exc:
        result.update(state="unverified", diagnostic=str(exc))
    return result


def explain(item: Relation) -> str:
    state = "已替代" if item["state"] == "superseded" else "替代待核实"
    return (
        f"{item['id']} ({item['status']}) {state}，禁止执行；"
        f"后继 {item['superseded_by'] or '-'}，依据 {item['basis'] or '-'}；"
        f"{item['marker']} {item['diagnostic']}"
    ).strip()
