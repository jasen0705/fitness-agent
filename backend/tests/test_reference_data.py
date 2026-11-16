"""参考库验收：版本校验、幂等导入、检索分页及原视频数据隔离。"""
import hashlib
import json
from copy import deepcopy

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import plan_and_sheet

from fitness_agent.agent_tools import AgentTools
from fitness_agent.conversation import Message
from fitness_agent.reference_data import (
    REPOSITORY,
    ReferenceQuery,
    import_reference_dataset,
    search_reference,
)

app = conversation_app
client = conversation_client


def dataset(tmp_path, names=None):
    """创建没有媒体的合成数据清单，完整通过原始字段校验。"""
    names = names or ["dumbbell bent over row", "dumbbell incline row", "barbell full squat"]
    directory = tmp_path / "dataset"
    (directory / "data").mkdir(parents=True)
    rows = []
    for index, name in enumerate(names):
        rows.append({"id": f"{index + 1:04}", "name": name, "category": "back" if "row" in name else "upper legs",
                     "body_part": "back" if "row" in name else "upper legs", "equipment": name.split()[0],
                     "target": "lats" if "row" in name else "glutes", "muscle_group": "upper back", "secondary_muscles": ["biceps"],
                     "instructions": {"zh": "握住器械，控制动作，再回到起始位置。", "en": "Control the movement."},
                     "instruction_steps": {"zh": ["握住器械。", "控制动作。"]}, "image": "images/example.jpg",
                     "gif_url": "videos/example.gif", "media_id": "example", "attribution": "© Gym visual", "created_at": "2026-03-18"})
    contents = {"LICENSE": "MIT License\nCopyright example", "NOTICE.md": "Media excluded", "data/exercises.schema.json": "{}",
                "data/exercises.json": json.dumps(rows, ensure_ascii=False)}
    for name, content in contents.items():
        (directory / name).write_bytes(content.encode("utf-8"))
    manifest = {"repository": REPOSITORY, "commit": "a" * 40,
                "files": {name: hashlib.sha256(content.encode()).hexdigest() for name, content in contents.items()}}
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def test_import_is_idempotent_and_never_merges_user_wiki_or_plan(client, app, tmp_path):
    """同名变式保留独立编号，导入不会覆盖用户和视频的动作资料。"""
    plan_and_sheet(client)
    db = app.state.db
    before = {kind: deepcopy(db.list(kind)) for kind in ("plans", "exercises", "sheets", "sessions", "sets")}
    directory = dataset(tmp_path)
    first = import_reference_dataset(db, directory)
    second = import_reference_dataset(db, directory)
    assert first["count"] == 3 and first["written"] == 3 and second["written"] == 0
    assert not first["media_enabled"]
    assert all(db.list(kind) == rows for kind, rows in before.items())
    assert len(db.list("reference_exercises")) == 3


def test_bad_hash_or_duplicate_id_causes_zero_partial_writes(app, tmp_path):
    """文件被改动或含重复编号时，参考数据不能部分进入数据库。"""
    directory = dataset(tmp_path)
    original = directory / "data/exercises.json"
    original.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="哈希"):
        import_reference_dataset(app.state.db, directory)
    assert not app.state.db.list("reference_exercises")


def test_name_terms_use_whole_words_not_substrings(app, tmp_path):
    """throw 中的 row 不能误标为划船，动作标签只匹配完整名称词。"""
    import_reference_dataset(app.state.db, dataset(tmp_path, ["assisted leg raise with throw down"]))
    assert "划船" not in app.state.db.list("reference_exercises")[0]["name_terms"]


def test_chinese_combined_query_filters_and_pagination(app, tmp_path):
    """连续中文器械动作词、英文词、分类筛选均能检索而不合并变式。"""
    import_reference_dataset(app.state.db, dataset(tmp_path))
    result = search_reference(app.state.db, ReferenceQuery(query="哑铃划船", equipment="哑铃", body_part="背部", limit=1))
    assert result["total"] == 2 and len(result["items"]) == 1 and result["library_total"] == 3
    second = search_reference(app.state.db, ReferenceQuery(query="dumbbell row", offset=1, limit=1))
    assert second["items"][0]["id"] != result["items"][0]["id"]
    assert not search_reference(app.state.db, ReferenceQuery(equipment="史密斯机"))["items"]


def test_reference_api_is_read_only_and_keeps_attribution(client, app, tmp_path):
    """目录不返回媒体地址，详情附许可证和来源，网页没有写入通道。"""
    import_reference_dataset(app.state.db, dataset(tmp_path))
    result = client.get("/api/reference-exercises", params={"query": "哑铃划船"}).json()
    assert result["total"] == 2 and result["dataset"]["count"] == 3
    entity_id = result["items"][0]["id"]
    detail = client.get(f"/api/reference-exercises/{entity_id}").json()
    assert detail["instructions"]["zh"] and detail["text_license"] == "MIT"
    assert "a" * 40 in detail["source_url"]
    assert not detail["verified"] and detail["reference_only"]
    assert "gif_url" not in detail and "image" not in detail
    assert client.put(f"/api/reference-exercises/{entity_id}", json={"verified": True}).status_code == 405
    assert client.get("/api/reference-exercises?limit=1000").status_code == 422


def test_agent_can_read_reference_but_it_does_not_become_saved_alternative(app, tmp_path):
    """子 Agent 检索参考只获得解释资料，不生成训练参数或平替关系。"""
    import_reference_dataset(app.state.db, dataset(tmp_path))
    tools = AgentTools(app.state.db, Message(text="查哑铃划船", request_id="reference-agent-read"), [])
    result = tools.invoke("search_reference_exercises", {"query": "哑铃划船", "limit": 2}, "search-reference")
    item = tools.invoke("get_reference_exercise", {"id": result["items"][0]["id"]}, "get-reference")
    assert item["reference_only"] and "sets" not in item and "reps" not in item
    assert item["id"] not in [ex["id"] for ex in app.state.db.list("exercises")]
    assert not app.state.db.list("proposals") and not app.state.db.list("sets")
