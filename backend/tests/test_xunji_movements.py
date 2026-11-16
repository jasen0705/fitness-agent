"""训记动作目录验收：离线来源、精确候选和调用方隔离。"""
import json
from datetime import datetime
from pathlib import Path

from fitness_agent import xunji_movements
from fitness_agent.xunji_movements import movement_candidates, movement_names


def test_saved_catalog_has_complete_official_names_and_provenance():
    """已下载名单保留来源、取得时间及原始文档哈希，测试不请求网络。"""
    path = Path(xunji_movements.__file__).with_name("data") / "xunji_movements.json"
    asset = json.loads(path.read_text(encoding="utf-8"))
    names = movement_names()
    assert len(names) == len(set(names)) == 1187
    assert names[0] == "杠铃卧推" and names[-1] == "箭步跳-Tabata"
    assert asset["source_url"] == "https://raw.githubusercontent.com/Foveluy/Xunji-movements/main/README.md"
    assert datetime.fromisoformat(asset["retrieved_at"]).tzinfo is not None
    assert len(asset["source_sha256"]) == 64
    names.clear()
    assert len(movement_names()) == 1187


def test_candidates_use_all_explicit_fragments_and_never_guess():
    """候选遵守器械和变式限制，拼写错误及空名称不会被自动纠正。"""
    assert movement_candidates("卧推", variant="上斜", equipment="哑铃")[0] == "上斜哑铃卧推"
    assert movement_candidates("杠铃卧推")[0] == "杠铃卧推"
    assert len(movement_candidates("深蹲")) == 5
    assert movement_candidates("卧推", equipment="壶铃") == []
    assert movement_candidates("杠零卧推") == []
    assert movement_candidates("", equipment="哑铃") == []
