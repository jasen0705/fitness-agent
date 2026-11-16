"""通用训练导入的边界验收：真实组、可追溯来源、显式确认及来源行幂等。"""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fitness_agent.db import Database
from fitness_agent.external_records import external_performances, register_external_records


@pytest.fixture
def external_client(tmp_path):
    """隔离数据库测试路由，不加载真实 .data 或模型服务配置。"""
    db = Database(tmp_path / "records.sqlite")
    app = FastAPI()
    register_external_records(app, db)
    with TestClient(app) as client:
        yield client, db


def preview(client, content, source_name="训练记录.csv", **kwargs):
    """返回预览响应，方便断言边界错误时是否没有误写实际记录。"""
    return client.post("/api/external-records/preview", json={"source_name": source_name, "content": content, **kwargs})


def confirm(client, draft, **kwargs):
    """显式选择预览中的全部来源行，可附修改和默认单位确认。"""
    return client.post("/api/external-records/confirm", json={
        "preview_id": draft["preview_id"], "accepted_row_ids": [row["row_id"] for row in draft["rows"]], **kwargs})


def test_csv_quotes_multiline_source_units_and_no_plan_expansion(external_client):
    """带 BOM 的中文 CSV 保留原文和物理行，lb 换算透明，组数字段不能展开实际组。"""
    client, db = external_client
    content = '\ufeff日期,动作,重量,次数,单位,组数,备注\r\n2026-10-01,"卧推,器械",100,8,lb,3,"第一行\r\n第二行"\r\n2026-10-02,卧推,50,8,kg,5,完成\r\n'
    response = preview(client, content)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert len(draft["rows"]) == 2 and draft["source"]["native_format_verified"] is False
    first, second = draft["rows"]
    assert first["source_row"] == 2 and second["source_row"] == 4
    assert first["raw"]["备注"] == "第一行\r\n第二行" and '"第一行\r\n第二行"' in first["raw_text"]
    assert first["exercise"] == "卧推,器械" and first["weight"] == 100 and first["unit"] == "lb"
    assert first["weight_kg"] == pytest.approx(45.359237)
    assert "不展开" in " ".join(first["warnings"])
    assert db.list("external_sets") == []
    saved = confirm(client, draft)
    assert saved.status_code == 200, saved.text
    assert saved.json()["imported_sets"] == 2
    assert db.list("sets") == [] and db.list("sessions") == []
    assert db.list("external_sets")[1]["raw"] == first["raw"]


def test_errors_require_edit_and_default_units_require_confirmation(external_client):
    """不会猜今天或计划次数，未知重量不会变为零；编辑之后在同一来源行重新校验。"""
    client, db = external_client
    draft = preview(client, "日期,动作,重量,次数\n,划船,,8–12\n2026-02-30,划船,40,8\n").json()
    assert draft["summary"]["invalid_rows"] == 2
    assert all(row["date"] is None for row in draft["rows"])
    assert draft["rows"][0]["weight_kg"] is None
    assert confirm(client, draft, default_unit_confirmed=True).status_code == 422
    assert db.list("external_sets") == []
    edits = [{"row_id": draft["rows"][0]["row_id"], "date": "2026-10-01", "reps": 8},
             {"row_id": draft["rows"][1]["row_id"], "date": "2026-10-02"}]
    assert confirm(client, draft, edits=edits).status_code == 422
    assert db.list("external_sets") == []
    saved = confirm(client, draft, edits=edits, default_unit_confirmed=True)
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["summary"]["missing_weight_sets_count"] == 1
    assert result["summary"]["recorded_volume_kg_reps"] == 320
    assert result["records"][0]["raw"]["日期"] == "" and result["records"][0]["date"] == "2026-10-01"
    assert result["records"][0]["edits"]["reps"] == 8


def test_json_mapping_missing_weight_and_exact_exercise_names(external_client):
    """显式映射数组字段，比较只用同名同次数与已知重量，不合并动作别名或无重量记录。"""
    client, _ = external_client
    content = json.dumps([
        {"when": "2026/10/1", "movement": "划船", "load": 40, "count": 8, "units": "kg"},
        {"when": "2026年10月2日", "movement": "划船", "load": 44, "count": 8, "units": "kg"},
        {"when": "2026-10-03", "movement": "俯身划船", "load": 50, "count": 8, "units": "kg"},
        {"when": "2026-10-04", "movement": "划船", "load": None, "count": 8, "units": "kg"},
        {"when": "2026-10-04", "movement": "划船", "load": 60, "count": 4, "units": "kg"},
    ], ensure_ascii=False)
    draft = preview(client, content, source_name="记录.json", mapping={
        "date": "when", "exercise": "movement", "weight": "load", "reps": "count", "unit": "units"}).json()
    response = confirm(client, draft)
    assert response.status_code == 200, response.text
    summary = client.get("/api/external-records").json()["summary"]
    assert summary["recorded_sets_count"] == 5 and len(summary["recent_comparisons"]) == 1
    comparison = summary["recent_comparisons"][0]
    assert comparison["delta_kg"] == 4 and comparison["latest_date"] == "2026-10-02"
    assert comparison["previous_row_ids"] == [draft["rows"][0]["row_id"]]
    assert comparison["latest_row_ids"] == [draft["rows"][1]["row_id"]]
    assert "疲劳" in summary["notice"]


def test_reimport_is_atomic_idempotent_and_identical_sets_are_preserved(external_client):
    """同文件相同组次的两行均保留；重复并发确认不累加，不同来源文件仍是独立记录。"""
    client, db = external_client
    content = "date,exercise,weight_kg,reps\n2026-10-01,卧推,50,8\n2026-10-01,卧推,50,8\n"
    draft = preview(client, content).json()
    assert draft["rows"][1]["warnings"] and not draft["summary"]["needs_default_unit_confirmation"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: confirm(client, draft), range(2)))
    assert all(result.status_code == 200 for result in results)
    assert sorted(result.json()["imported_sets"] for result in results) == [0, 2]
    assert len(db.list("external_sets")) == 2
    again = preview(client, content).json()
    assert again["summary"]["already_imported_rows"] == 2
    other = preview(client, content, source_name="另一份记录.csv").json()
    assert confirm(client, other).json()["imported_sets"] == 2
    assert len(db.list("external_sets")) == 4


@pytest.mark.parametrize("content", [
    "[]", '{"records": []}', '[{"date":"2026-10-01","exercise":"卧推","weight":NaN,"reps":8}]',
    '[{"date":"2026-10-01","exercise":"卧推","weight":1e999,"reps":8}]',
    "date,exercise,reps\n2026-10-01,\"卧推,8\n", "date,exercise,reps,reps\n2026-10-01,卧推,8,8\n",
])
def test_bad_file_does_not_enter_history(external_client, content):
    """整体损坏格式及非标准 JSON 被拒绝，不产生实际组。"""
    client, db = external_client
    assert preview(client, content).status_code == 422
    assert db.list("external_sets") == []


def test_row_validation_and_selected_only_confirm(external_client):
    """布尔值、负重、非整数次数及列数错误逐行显示；用户可只确认合法行。"""
    client, db = external_client
    draft = preview(client, json.dumps([
        {"date": "2026-10-01", "exercise": "卧推", "weight": -5, "reps": True, "unit": "oz"},
        {"date": "2026-10-01", "exercise": "卧推", "weight": 50, "reps": 8.5, "unit": "kg"},
        {"date": "2026-10-01", "exercise": "卧推", "weight": 0, "reps": 8, "unit": "kg"},
    ])).json()
    assert draft["summary"]["invalid_rows"] == 2
    response = client.post("/api/external-records/confirm", json={
        "preview_id": draft["preview_id"], "accepted_row_ids": [draft["rows"][2]["row_id"]]})
    assert response.status_code == 200 and response.json()["records"][0]["weight_kg"] == 0
    assert len(db.list("external_sets")) == 1
    malformed = preview(client, "date,exercise,reps,unit\n2026-10-01,卧推,8,kg,extra\n").json()
    assert malformed["rows"][0]["errors"] == ["此行列数与表头不一致"]
    assert confirm(client, malformed).status_code == 422


def test_history_bridge_retains_provenance_and_does_not_infer_variant(external_client):
    """历史工具能查外部实际组且来源可回查，未知变式或器械不能偷偷匹配。"""
    client, db = external_client
    draft = preview(client, "date,exercise,weight_lb,reps,session\n2026-10-01,卧推,100,8,上肢\n2026-10-01,卧推,,10,上肢\n").json()
    assert confirm(client, draft).status_code == 200
    result = external_performances(db, query="卧推")
    assert len(result) == 1 and len(result[0]["sets"]) == 2
    assert result[0]["origin"] == "external" and result[0]["source_name"] == "训练记录.csv"
    assert result[0]["date"] == "2026-10-01" and result[0]["variant"] == result[0]["equipment"] == ""
    assert result[0]["sets"][0]["set_index"] == 1 and result[0]["sets"][1]["set_index"] == 2
    assert result[0]["sets"][0]["source_row"] == 2 and result[0]["sets"][1]["source_row"] == 3
    assert result[0]["sets"][0]["raw_text"].startswith("2026-10-01,卧推,100")
    assert result[0]["recorded_volume_kg_reps"] == pytest.approx(45.359237 * 8)
    assert result[0]["sets"][1]["weight_kg"] is None
    assert external_performances(db, variant="平板") == []
    assert external_performances(db, equipment="杠铃") == []


@pytest.mark.parametrize('bases', [
    [None, None], ['added_load', 'added_load'], ['machine_display', 'machine_display'],
    ['added_load', None], ['per_hand', 'per_side'],
])
def test_history_weight_notice_describes_only_the_stored_basis(external_client, bases):
    """未知与混合口径不套额外负重说明，已知额外零值保留；查询不改逐组原值或记录。"""
    client, db = external_client
    draft = preview(client, '日期,动作,重量,次数,单位\n2026-10-29,推举,0,8,kg\n2026-10-29,推举,17,7,kg\n').json()
    edits = [{'row_id': row['row_id'], 'weight_basis': basis}
             for row, basis in zip(draft['rows'], bases, strict=True)]
    assert confirm(client, draft, edits=edits).status_code == 200
    before = db.list('external_sets')
    group = external_performances(db)[0]
    assert group['weight_basis'] == (bases[0] if bases[0] == bases[1] else None)
    assert [row['weight_basis'] for row in group['sets']] == bases
    assert [(row['weight_kg'], row['reps']) for row in group['sets']] == [(0, 8), (17, 7)]
    assert group['recorded_volume_kg_reps'] == 119
    assert ('明确记录为额外负重' in group['weight_basis_notice']) == (bases == ['added_load', 'added_load'])
    if group['weight_basis'] != 'added_load':
        assert '额外负重不含' not in group['weight_basis_notice']
    assert db.list('external_sets') == before


def test_unicode_line_separator_is_not_a_csv_physical_line(external_client):
    """备注中的 Unicode 行分隔符不改变 CSV 物理行号和原文切片。"""
    client, _ = external_client
    content = '日期,动作,重量,次数,单位,备注\n2026-10-01,卧推,40,8,kg,"第一段\u2028第二段"\n2026-10-02,卧推,44,8,kg,完成\n'
    draft = preview(client, content).json()
    assert draft["rows"][1]["source_row"] == 3
    assert draft["rows"][0]["raw_text"] == content.split("\n")[1] + "\n"


def test_edit_cannot_coerce_boolean_into_reps(external_client):
    """修改接口也不能将 true 解释为用户实际完成一次。"""
    client, db = external_client
    draft = preview(client, "date,exercise,weight_kg,reps\n2026-10-01,卧推,50,8\n").json()
    response = confirm(client, draft, edits=[{"row_id": draft["rows"][0]["row_id"], "reps": True}])
    assert response.status_code == 422 and db.list("external_sets") == []


def test_ambiguous_headers_remain_available_for_explicit_mapping(external_client):
    """自动字段歧义仍返回可选表头；用户指定列之后重新预览即可导入。"""
    client, db = external_client
    content = "date,训练日期,exercise,weight,重量,reps,unit\n2026-10-01,2026-10-02,卧推,40,44,8,kg\n"
    response = preview(client, content)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert "训练日期" in draft["available_fields"] and "重量" in draft["available_fields"]
    assert len(draft["mapping_errors"]) == 2 and "date" not in draft["mapping"]
    assert "weight" not in draft["mapping"] and draft["summary"]["invalid_rows"] == 1
    assert confirm(client, draft).status_code == 422 and db.list("external_sets") == []
    chosen = preview(client, content, mapping={"date": "训练日期", "weight": "重量"}).json()
    assert chosen["mapping_errors"] == [] and chosen["rows"][0]["date"] == "2026-10-02"
    assert chosen["rows"][0]["weight_kg"] == 44
    assert confirm(client, chosen).status_code == 200
    assert preview(client, content, mapping={"date": "不存列"}).status_code == 422
    assert preview(client, content, mapping={"date": "date", "exercise": "date"}).status_code == 422
