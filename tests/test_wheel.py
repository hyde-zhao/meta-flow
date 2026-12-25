"""在源码目录外安装并运行实际 wheel，检测标准/schema 资源漏包或回退。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from meta_flow import templates


def _build_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ, HOME=str(tmp_path), META_FLOW_HOME=str(tmp_path / "global"))
    env["UV_OFFLINE"] = "1"
    env["UV_NO_PROGRESS"] = "1"
    env["UV_PYTHON_DOWNLOADS"] = "never"
    cache = env.get("UV_CACHE_DIR")
    if not cache or not Path(cache).is_dir():
        default = Path.home() / ".cache" / "uv"
        if default.is_dir():
            env["UV_CACHE_DIR"] = str(default)
    return env


def test_wheel_bootstrap_without_source(tmp_path):
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "build"
    build.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(root / name, build)
    shutil.copytree(root / "src" / "meta_flow", build / "src" / "meta_flow")
    standards_source = root / "templates" / "standards"
    schemas_source = root / "templates" / "schemas"
    shutil.copytree(standards_source, build / "templates" / "standards")
    shutil.copytree(schemas_source, build / "templates" / "schemas")
    env = _build_env(tmp_path)
    subprocess.run(
        ["uv", "build", "--offline", "--wheel"], check=True, cwd=build, env=env
    )
    (wheel,) = (build / "dist").glob("*.whl")
    target = tmp_path / "site-packages"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--target",
            str(target),
            str(wheel),
        ],
        check=True,
        cwd=tmp_path,
        env=env,
    )

    # 分发清单：实际 wheel 与安装结果必须包含与源码一致的 standards/schema。
    expected_standards = {p.name: p.read_bytes() for p in standards_source.glob("*.md")}
    expected_schemas = {p.name: p.read_bytes() for p in schemas_source.glob("*.json")}
    assert expected_schemas
    with zipfile.ZipFile(wheel) as zf:
        wheel_names = set(zf.namelist())
        for name, data in expected_standards.items():
            member = f"meta_flow/_standards/{name}"
            assert member in wheel_names, member
            assert zf.read(member) == data, member
        for name, data in expected_schemas.items():
            member = f"meta_flow/_schemas/{name}"
            assert member in wheel_names, member
            assert zf.read(member) == data, member

    installed = target / "meta_flow"
    assert {
        p.name: p.read_bytes() for p in (installed / "_standards").glob("*.md")
    } == expected_standards
    assert {
        p.name: p.read_bytes() for p in (installed / "_schemas").glob("*.json")
    } == expected_schemas

    # -I 隔离 PYTHONPATH，显式确认加载的是新 wheel，且没有仓库源模板可回退。
    probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            f"""
import importlib.metadata
import json
import sys
from pathlib import Path

site = Path.cwd() / "site-packages"
sys.path.insert(0, str(site))
from meta_flow import global_store, templates
from meta_flow import __version__

site_meta = site / "meta_flow"
assert Path(templates.__file__).parent == site_meta
assert Path(global_store.__file__).parent == site_meta
assert not (Path.cwd() / "templates").exists()
dist = importlib.metadata.distribution("meta-flow")
assert dist.version == __version__
assert [
    (ep.name, ep.value, ep.group)
    for ep in dist.entry_points
    if ep.group == "console_scripts" and ep.name == "mf"
] == [("mf", "meta_flow.cli:main", "console_scripts")]
schemas = global_store.schema_files()
assert "review-verdict.json" in schemas
verdict = json.loads(schemas["review-verdict.json"])
assert "PASS" in verdict["properties"]["verdict"]["enum"]
standards = templates.standards_files()
assert set({sorted(expected_standards)!r}) <= set(standards), sorted(standards)
global_store.bootstrap(force=True)
""",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env=env,
    )
    assert probe.returncode == 0, probe.stderr
    actual_standards = tmp_path / "global" / "templates" / "standards"
    assert {p.name: p.read_bytes() for p in actual_standards.glob("*.md")} == {
        name: text.encode() for name, text in templates.STANDARDS.items()
    }
    for path in standards_source.glob("*.md"):
        assert (actual_standards / path.name).read_bytes() == path.read_bytes()
    actual_schemas = tmp_path / "global" / "schemas"
    assert {
        p.name: p.read_bytes() for p in actual_schemas.glob("*.json")
    } == expected_schemas
