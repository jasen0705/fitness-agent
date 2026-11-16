"""减少模型参数目录中的展示注解，不改变参数名、业务描述或JSON Schema约束。"""
from copy import deepcopy


def compact_schema(schema):
    """仅移除schema节点的title注解；名为title的属性、定义及默认数据仍完整保留。"""
    if not isinstance(schema, dict):
        return deepcopy(schema)
    result = {}
    maps = {"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"}
    nodes = {"items", "additionalProperties", "unevaluatedProperties", "contains", "not", "if", "then", "else", "propertyNames"}
    lists = {"allOf", "anyOf", "oneOf", "prefixItems"}
    for key, value in schema.items():
        if key == "title":
            continue
        if key in maps and isinstance(value, dict):
            result[key] = {name: compact_schema(child) for name, child in value.items()}
        elif key in nodes:
            result[key] = compact_schema(value)
        elif key in lists and isinstance(value, list):
            result[key] = [compact_schema(child) for child in value]
        else:
            result[key] = deepcopy(value)
    return result
