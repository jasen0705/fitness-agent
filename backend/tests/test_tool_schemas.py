"""参数目录压缩的业务契约：不误删title参数、默认对象或校验条件。"""
from copy import deepcopy

from fitness_agent.agent_tools import CATALOG, tool_specs
from fitness_agent.tool_schemas import compact_schema


def test_schema_annotations_are_removed_without_touching_business_title_or_data():
    """以具体嵌套模式验证引用、字段、默认数据、分支和边界，不做字符串全局替换。"""
    schema = {"title": "展示名", "type": "object", "required": ["title", "payload"], "additionalProperties": False,
        "properties": {"title": {"title": "业务标题", "type": "string", "minLength": 1, "description": "保留业务说明"},
            "payload": {"title": "数据", "type": "object", "default": {"title": "默认业务值"},
                        "additionalProperties": {"title": "数值", "type": "number", "minimum": 1}}},
        "$defs": {"title": {"title": "定义展示名", "enum": ["title", "其他"]}},
        "anyOf": [{"title": "空", "type": "null"}, {"$ref": "#/$defs/title"}]}
    before = deepcopy(schema)
    value = compact_schema(schema)
    assert schema == before
    assert "title" not in value and "title" in value["properties"] and "title" in value["$defs"]
    assert value["properties"]["title"] == {"type": "string", "minLength": 1, "description": "保留业务说明"}
    assert value["properties"]["payload"]["default"] == {"title": "默认业务值"}
    assert value["properties"]["payload"]["additionalProperties"] == {"type": "number", "minimum": 1}
    assert value["required"] == ["title", "payload"] and value["additionalProperties"] is False
    assert value["anyOf"] == [{"type": "null"}, {"$ref": "#/$defs/title"}]


def test_real_nutrition_tool_keeps_required_plan_title_and_original_class_schema():
    """真实完整工具仍能要求方案title，Pydantic用于API校验的原始模式不被改写。"""
    original = CATALOG["propose_nutrition_plan"][0].model_json_schema()
    actual = tool_specs(["propose_nutrition_plan"])[0]["function"]["parameters"]
    plan = actual["$defs"]["NutritionPlan"]
    assert "title" in plan["properties"] and "title" in plan["required"]
    assert plan["properties"]["title"]["minLength"] == original["$defs"]["NutritionPlan"]["properties"]["title"]["minLength"]
    assert CATALOG["propose_nutrition_plan"][0].model_json_schema() == original
