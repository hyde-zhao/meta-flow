"""Versioned distribution manifests, baselines and proven upgrade paths.

Only the versions listed in ``UPGRADE_PATHS`` have proven conversion steps.
There is deliberately no dependency on 1.4.0 between 1.3.7/1.3.8 and 1.5.0.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any

from meta_flow.host_adapter.artifacts import (
    INSTALL_SKILLS,
    codex_hooks_document,
    install_candidate_digest,
    render_install_artifact,
    settings_document,
    skill_document,
)

from .digest import digest_bytes, object_digest
from .models import (
    BINDING,
    MANAGED,
    SHARED,
    TARGET_VERSION,
    FileSpec,
)

ROLES = ("manager", "designer", "worker", "maintainer")
HOSTS = ("claude-code", "codex", "both")
PROJECT_KINDS = ("meta-flow", "production")

UPGRADE_PATHS: dict[str, tuple[str, ...]] = {
    "fresh": (TARGET_VERSION,),
    "1.3.7": ("1.3.7", "1.3.8", TARGET_VERSION),
    "1.3.8": ("1.3.8", TARGET_VERSION),
    "1.5.0": ("1.5.0", TARGET_VERSION),
    "1.5.1": ("1.5.1", TARGET_VERSION),
    TARGET_VERSION: (TARGET_VERSION,),
}

MIGRATION_ONLY_VERSIONS = {"1.2.0", "1.2.9", "1.3.0", "1.3.1"}

SHARED_FILES: dict[str, tuple[tuple[str, str], ...]] = {
    "core-skill": (("skills/core/SKILL.md", "skill"),),
    "common-rules": (("templates/common-rules.md", "template"),),
}

SKILLS = INSTALL_SKILLS


def _version_header(version: str, role: str) -> str:
    return (
        f"# Meta Flow {role} 角色规则\n\n"
        f"> rule-version: {version}\n"
        f"> role: {role}\n\n"
        "## 职责\n\n"
        f"- 规则版本 {version}：按角色边界执行，不越权、不扩散。\n"
        "- 记录决策、证据和下一责任人。\n"
    )


def _sectioned_document(title: str, version: str, body: str) -> bytes:
    del version
    text = (
        f"# {title}\n\n"
        "<!-- mf:managed:start id=body -->\n"
        f"{body.rstrip()}\n"
        "<!-- mf:managed:end id=body -->\n"
        "<!-- mf:user:start id=custom -->\n"
        "## 用户自定义区域\n"
        "\n"
        "（升级保留此区域内容）\n"
        "<!-- mf:user:end id=custom -->\n"
    )
    return text.encode("utf-8")


def _entry_doc(version: str, role: str) -> bytes:
    body = (
        f"<!-- rule-version: {version} -->\n"
        f"入口规则版本 {version}。\n"
        f"当前角色：{role}。\n"
        "具体职责见同角色统一规则正文。\n"
    )
    return _sectioned_document(f"Meta Flow 项目入口（{role}）", version, body)


def _role_rule(version: str, role: str, host: str) -> bytes:
    header = f"宿主：{host}。\n角色规则版本 {version}。\n"
    return _sectioned_document(f"Meta Flow 角色（{role}）", version,
                               header + _version_header(version, role))


def _codex_entry(version: str, role: str) -> bytes:
    if version == "1.3.7":
        old = (
            "# Legacy Codex entry\n"
            "version: 1.3.7\n"
            f"role: {role}\n"
        )
        return old.encode("utf-8")
    body = (
        f"<!-- rule-version: {version} -->\n"
        f"当前角色：{role}。\n"
        f"Codex 薄适配入口，版本 {version}。\n"
        "规则正文同源于统一角色规则。\n"
    )
    return _sectioned_document(f"Meta Flow Codex 入口（{role}）", version, body)


def _settings_json(version: str, role: str) -> bytes:
    # Legacy baselines keep the real selection-chain shape (agent + hooks)
    # without inventing permission grants; the 1.5.0 artifact supersedes it.
    return settings_document(role, version)


def policy_baselines(role: str, host: str, kind: str, project_id: str):
    """The tagged distribution predates the two local 1.5.0 policy revisions."""
    args = role, host, kind, project_id
    yield before_agent_policy(*args, dialog=False, released=True)
    for dialog in (False, True):
        yield before_agent_policy(*args, dialog=dialog)


def before_agent_policy(
    role: str, host: str, kind: str, project_id: str, *, dialog: bool, released: bool = False,
):
    """Rebuild exact 1.5.0 inputs. Never infer a baseline from local edits."""
    from ..host_adapter.rules import ROLE_BODIES

    version = "1.5.0"
    artifact = render_install_artifact(version, role, host, kind, project_id)
    suffix = "用 AskUserQuestion 或宿主等价工具询问，同意后由助手记录 dialog 授权再执行，拒绝或未答即停。"
    if role == "manager":
        suffix = "外部动作先" + suffix
    body = ROLE_BODIES[role]
    if not dialog:
        body = body.replace(suffix, "")
    source = hashlib.sha256(body.encode()).hexdigest()

    def previous(item):
        content = item.content
        if released and item.kind == "hooks":
            content = historical_hooks_json(version)
        if released and item.kind == "role_rule":
            content = content.split(b"\n---\n\n", 1)[1]
        if item.kind == "settings":
            content = content.replace(b"|^Agent$|^Task$", b"")
        if not dialog and item.kind in {"entry_doc", "role_rule", "anchor"}:
            content = content.replace(suffix.encode(), b"")
            content = content.replace(artifact.source_digest.encode(), source.encode())
        if not dialog and item.path.endswith("/release-candidate-check/SKILL.md"):
            content = content.replace(
                "用 AskUserQuestion 或宿主等价工具逐项询问推送、发布和部署。用户同意后由助手记录授权再执行，拒绝或未答即停。".encode(),
                "逐项核推送、发布和部署授权，仅记录可核实回执。".encode(),
            )
        return replace(item, content=content)

    shared = {f".claude/skills/{name}/SKILL.md" for name, *_ in INSTALL_SKILLS}
    files = [
        previous(item) for item in artifact.files
        if item.kind != "anchor" and (not released or item.kind != "skill" or item.path in shared)
    ]
    digest = install_candidate_digest(version, role, host, kind, project_id, source, files)
    old = render_install_artifact(version, role, host, kind, project_id, candidate_digest=digest)
    files.extend(previous(item) for item in old.files if item.kind == "anchor")
    return {item.path: item.content for item in files}


def preserve_entry_user_bytes(previous: bytes, current: bytes, target: bytes) -> bytes | None:
    """Handle a user body without a trailing newline. Verify both outer regions."""
    from ..install_r5 import USER_END, USER_START

    def split(data):
        start, end = USER_START.encode(), USER_END.encode()
        if data.count(start) != 1 or data.count(end) != 1 or data.index(end) < data.index(start):
            return None
        left = data.index(start) + len(start)
        right = data.index(end)
        return data[:left], data[left:right], data[right:]

    old, local, new = map(split, (previous, current, target))
    if not old or not local or not new or old[::2] != local[::2]:
        return None
    return new[0] + local[1] + new[2]


def historical_codex_baseline(
    role: str, host: str, project_kind: str, project_id: str,
) -> dict[str, bytes]:
    """Recover the pre-fix 1.5.0 host files and their exact anchor digests."""
    version = "1.5.0"
    artifact = render_install_artifact(version, role, host, project_kind, project_id)
    old_hooks = historical_hooks_json(version)
    files = [
        replace(item, content=old_hooks) if item.kind == "hooks"
        else replace(item, content=item.content.split(b"\n---\n\n", 1)[1])
        if item.kind == "role_rule" else item
        for item in artifact.files if item.kind != "anchor"
    ]
    digest = install_candidate_digest(
        version, role, host, project_kind, project_id, artifact.source_digest, files,
    )
    old = render_install_artifact(
        version, role, host, project_kind, project_id, candidate_digest=digest,
    )
    return {
        **{item.path: item.content for item in files if item.kind in {"hooks", "role_rule"}},
        **{item.path: item.content for item in old.files if item.kind == "anchor"},
    }


def historical_hooks_json(version: str) -> bytes:
    """Reproduce pre-fix bytes for baseline comparisons only."""
    payload = json.loads(codex_hooks_document(version))
    payload["version"] = version
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()


def _install_yaml(
    version: str, role: str, host: str, project_kind: str, project_id: str
) -> bytes:
    schema = {"1.3.7": 1, "1.3.8": 2, "1.5.0": 3}.get(version, 0)
    lines = [
        f"version: {version}",
        f"project_id: {project_id}",
        f"project_kind: {project_kind}",
        f"project_type: {project_kind}",
        f"role: {role}",
        f"host: {host}",
        "install_scope: subproject",
        f"schema: {schema}",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _skill_doc(name: str, description: str, version: str) -> bytes:
    return skill_document(name, description, version)


def _anchor_json(version: str, role: str, host: str, project_id: str) -> bytes:
    payload = {
        "role": role,
        "host": host,
        "project_id": project_id,
        "version": version,
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


@dataclass
class ManifestRegistry:
    """Built-in versioned distributions and their proven conversion paths."""

    version: str = TARGET_VERSION

    def resolve_target(self, target_digest: str) -> str | None:
        if target_digest == self.target_digest(self.version):
            return self.version
        return None

    def upgrade_path(self, from_version: str | None) -> tuple[str, ...] | None:
        key = "fresh" if from_version is None else from_version
        return UPGRADE_PATHS.get(key)

    def known_baseline(self, version: str | None) -> bool:
        if version is None or version == "fresh":
            return True
        return version in UPGRADE_PATHS and version != "fresh" and version != self.version

    def _artifact_manifest(
        self,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        artifact = render_install_artifact(
            self.version,
            role,
            host,
            project_kind,
            project_id,
        )
        if not artifact.ok:
            denial = artifact.deny
            reason = denial.reason if denial is not None else artifact.status
            message = denial.message if denial is not None else "HostAdapter artifact denied"
            raise ValueError(f"HostAdapter install artifact denied: {reason}: {message}")
        return {
            item.path: FileSpec(
                item.path,
                item.kind,
                item.policy,
                item.content,
                item.mode,
                version=self.version,
            )
            for item in artifact.files
        }

    def target_manifest(
        self,
        version: str,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        if version in {"1.5.0", "1.5.1"}:
            return ManifestRegistry(version)._artifact_manifest(role, host, project_kind, project_id)
        if version == TARGET_VERSION:
            return self._artifact_manifest(role, host, project_kind, project_id)
        files: dict[str, FileSpec] = {}
        if host == "claude-code":
            hosts: tuple[str, ...] = ("claude-code",)
        elif host == "codex":
            hosts = ("codex",)
        else:
            hosts = ("claude-code", "codex")

        for current_host in hosts:
            if current_host == "claude-code":
                files["CLAUDE.md"] = FileSpec(
                    "CLAUDE.md", "entry_doc", MANAGED,
                    _entry_doc(version, role), 0o644, version=version,
                )
                files[f".claude/agents/{role}.md"] = FileSpec(
                    f".claude/agents/{role}.md", "role_rule", MANAGED,
                    _role_rule(version, role, "claude-code"), 0o644, version=version,
                )
                files[".claude/settings.json"] = FileSpec(
                    ".claude/settings.json", "settings", MANAGED,
                    _settings_json(version, role), 0o644, version=version,
                )
            elif current_host == "codex":
                files["AGENTS.md"] = FileSpec(
                    "AGENTS.md", "entry_doc", MANAGED,
                    _codex_entry(version, role), 0o644, version=version,
                )
                if not (version == "1.3.7"):
                    files[".codex/hooks.json"] = FileSpec(
                        ".codex/hooks.json", "hooks", MANAGED,
                        historical_hooks_json(version), 0o644, version=version,
                    )

        files[".meta-flow/install.yaml"] = FileSpec(
            ".meta-flow/install.yaml", "anchor", MANAGED,
            _install_yaml(version, role, host, project_kind, project_id),
            0o644, version=version,
        )
        files[f".meta-flow/anchors/{role}.json"] = FileSpec(
            f".meta-flow/anchors/{role}.json", "anchor", MANAGED,
            _anchor_json(version, role, host, project_id), 0o644, version=version,
        )
        for name, description, policy, kind in SKILLS:
            path = f".claude/skills/{name}/SKILL.md"
            files[path] = FileSpec(
                path, kind, policy, _skill_doc(name, description, version),
                0o644, version=version,
            )
        return files

    def baseline_manifest(
        self,
        version: str | None,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
    ) -> dict[str, FileSpec]:
        if version is None or version == "fresh":
            return {}
        return self.target_manifest(version, role, host, project_kind, project_id)

    def shared_manifest(self, version: str) -> dict[str, list[FileSpec]]:
        result: dict[str, list[FileSpec]] = {}
        for shared_id, entries in SHARED_FILES.items():
            specs: list[FileSpec] = []
            for rel_path, kind in entries:
                if kind == "skill":
                    content = _skill_doc(shared_id, "共享核心技能", version)
                else:
                    content = _sectioned_document(
                        "共享项目规则", version, f"共享规则版本 {version}。\n"
                    )
                specs.append(
                    FileSpec(
                        rel_path, kind, SHARED, content, 0o644,
                        shared_id=shared_id, version=version,
                    )
                )
            result[shared_id] = specs
        return result

    def shared_file_digests(self, version: str) -> dict[str, dict[str, str]]:
        return {
            shared_id: {spec.path: spec.digest for spec in specs}
            for shared_id, specs in self.shared_manifest(version).items()
        }

    def _distribution_identity(self, version: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"version": version, "roles": {}}
        for role in ROLES:
            role_payload: dict[str, Any] = {}
            for host in HOSTS:
                host_payload: dict[str, Any] = {}
                for project_kind in PROJECT_KINDS:
                    resolved_host = host
                    files = self.target_manifest(
                        version, role, resolved_host, project_kind, "project"
                    )
                    host_payload[project_kind] = {
                        path: spec.identity() for path, spec in sorted(files.items())
                    }
                role_payload[host] = host_payload
            payload["roles"][role] = role_payload
        payload["shared"] = {
            shared_id: [spec.identity() for spec in specs]
            for shared_id, specs in sorted(self.shared_manifest(version).items())
        }
        return payload

    def target_digest(self, version: str = TARGET_VERSION) -> str:
        return object_digest(self._distribution_identity(version))

    def step_digest(
        self,
        version: str | None,
        role: str,
        host: str,
        project_kind: str,
        project_id: str,
        path: str,
    ) -> str | None:
        if version is None or version == "fresh":
            return None
        manifest = self.baseline_manifest(version, role, host, project_kind, project_id)
        spec = manifest.get(path)
        return spec.digest if spec else None


def builtin_registry() -> ManifestRegistry:
    return ManifestRegistry()


def binding_policy_spec() -> str:
    return BINDING


def content_digest(text: str) -> str:
    return digest_bytes(text.encode("utf-8"))
