"""任务、派生状态与守卫共享的安全 YAML 读取入口。"""

from pathlib import Path
from typing import Any

import yaml

# PyYAML 的纯 Python 安装没有 LibYAML。两条路径均只使用安全构造器。
_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def read_yaml(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_SAFE_LOADER)
