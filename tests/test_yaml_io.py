import pytest
import yaml

from meta_flow import yaml_io


@pytest.mark.parametrize("loader", [yaml.SafeLoader, yaml_io._SAFE_LOADER])
def test_read_yaml_safe_and_compatible(tmp_path, monkeypatch, loader):
    monkeypatch.setattr(yaml_io, "_SAFE_LOADER", loader)
    path = tmp_path / "TASK.yaml"
    path.write_text("id: T001\nstart: 2026-11-01\nsteps: [确认, 测试]\n")
    assert yaml_io.read_yaml(path) == yaml.safe_load(path.read_text())
    path.write_text("!!python/tuple [1, 2]")
    with pytest.raises(yaml.YAMLError):
        yaml_io.read_yaml(path)
