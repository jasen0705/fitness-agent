"""评测来源清单覆盖运行代码、角色规范与打包数据，不读取私人资料。"""
import hashlib
import importlib.util
import sys

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings


@pytest.fixture
def cli(monkeypatch):
    """加载正式评测入口，保持 inspect 获取脚本类源码的行为一致。"""
    spec = importlib.util.spec_from_file_location("evaluation_sources_cli", PROJECT_ROOT / "scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_formal_configuration_covers_nutrition_guidance_and_runtime(cli):
    """营养续改不再依靠临时脚本补哈希；角色规范和工具控制也在正式报告中。"""
    config = cli.experiment_config(Settings(_env_file=None), False, False)
    assert config['techniques']['response_contract']=='public_scalar_field_whitelist'
    for name in ("backend/fitness_agent/nutrition_planning.py", "backend/fitness_agent/agent_harness.py",
                 "backend/fitness_agent/handoff_context.py", "backend/fitness_agent/tool_loading.py",
                 "skills/agent/nutrition.md", "skills/agent/training.md", "skills/agent/core.md",
                 "backend/fitness_agent/data/food-aliases-zh-v1.json", "backend/pyproject.toml"):
        assert name in config["source_sha256"], name
        assert config["source_sha256"][name] == hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest()


def test_source_manifest_tracks_new_changed_and_removed_files_without_private_data(cli, monkeypatch, tmp_path):
    """目录内新增功能自动进入清单，内容变化和移除可辨；缓存、资料、密钥与文档不进入。"""
    included = ("backend/fitness_agent/nutrition_planning.py", "skills/agent/nutrition.md",
                "backend/fitness_agent/data/catalog.json", "backend/pyproject.toml", "scripts/evaluate_agent.py")
    excluded = (".env", ".cache/app.sqlite3", "data/personal.json", "docs/notes.md",
                "skills/agent/__pycache__/generated.pyc")
    for name in included + excluded:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("原始内容", encoding="utf-8")
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    before = cli.source_fingerprints()
    assert list(before) == sorted(included)
    for name in included:
        (tmp_path / name).write_text("新内容", encoding="utf-8")
        after = cli.source_fingerprints()
        assert {key for key in before if before[key] != after[key]} == {name}
        (tmp_path / name).write_text("原始内容", encoding="utf-8")
    new = tmp_path / "backend/fitness_agent/new_feature.py"
    new.write_text("新功能", encoding="utf-8")
    assert set(cli.source_fingerprints()) == set(before) | {"backend/fitness_agent/new_feature.py"}
    new.unlink()
    assert cli.source_fingerprints() == before
    (tmp_path / "skills/agent/nutrition.md").unlink()
    assert set(cli.source_fingerprints()) == set(before) - {"skills/agent/nutrition.md"}
