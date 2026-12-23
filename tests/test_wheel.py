"""在源码目录外安装并运行实际 wheel，检测标准资源漏包或回退。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from meta_flow import templates


def test_wheel_bootstrap_without_source(tmp_path):
    root = Path(__file__).resolve().parents[1]
    build = tmp_path / "build"
    build.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(root / name, build)
    shutil.copytree(root / "src" / "meta_flow", build / "src" / "meta_flow")
    source = root / "templates" / "standards"
    shutil.copytree(source, build / "templates" / "standards")
    env = dict(os.environ, HOME=str(tmp_path), META_FLOW_HOME=str(tmp_path / "global"))
    subprocess.run(["uv", "build", "--wheel"], check=True, cwd=build, env=env)
    (wheel,) = (build / "dist").glob("*.whl")
    target = tmp_path / "site-packages"
    subprocess.run(
        ["uv", "pip", "install", "--no-deps", "--target", str(target), str(wheel)],
        check=True,
        cwd=tmp_path,
        env=env,
    )
    # -I 隔离 PYTHONPATH，显式确认加载的是新 wheel，且没有仓库源模板可回退。
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
from pathlib import Path
site = Path.cwd() / "site-packages"
sys.path.insert(0, str(site))
from meta_flow import templates
from meta_flow.global_store import bootstrap
assert Path(templates.__file__).parent == site / "meta_flow"
assert not (Path.cwd() / "templates").exists()
bootstrap(force=True)
""",
        ],
        check=True,
        cwd=tmp_path,
        env=env,
    )
    actual = tmp_path / "global" / "templates" / "standards"
    assert {p.name: p.read_bytes() for p in actual.glob("*.md")} == {
        name: text.encode() for name, text in templates.STANDARDS.items()
    }
    for path in source.glob("*.md"):
        assert (actual / path.name).read_bytes() == path.read_bytes()
