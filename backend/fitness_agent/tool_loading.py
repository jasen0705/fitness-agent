"""按需加载原生工具参数：能力目录不含业务数据，角色权限始终由Harness校验。"""
from typing import Annotated

from pydantic import Field, field_validator

from .agent_tools import CATALOG, tool_specs
from .models import StrictModel


class LoadTools(StrictModel):
    """每次替换本角色当前工具集合，最多八项，不能扩大既有权限。"""
    names: list[Annotated[str, Field(min_length=1, max_length=80, strict=True)]] = Field(min_length=1, max_length=8)

    @field_validator('names')
    @classmethod
    def canonical_names(cls, values):
        """顺序和空白不能绕过重复调用保护，同名项只加载一次。"""
        return sorted({value.strip() for value in values})


def visible_specs(allowed, mode='full', loaded=()):
    """首次保留导航，后续缩短未加载项；已加载工具始终提供完整参数和约束。"""
    if mode == 'full':
        return tool_specs(allowed)
    active = set(loaded) & set(allowed)
    directory = '\n'.join(f"{name}: {CATALOG[name][1].split('。', 1)[0][:70 if not active or name == 'get_training_state' else 24]}"
        for name in sorted(set(allowed) - active))
    parameters = LoadTools.model_json_schema()
    parameters['properties']['names']['items']['enum'] = sorted(allowed)
    loader = {'type': 'function', 'function': {'name': 'load_tools', 'description':
        '按本次任务加载所需工具的完整参数，不执行业务。names取下方目录的精确名称，最多8项；每次替换当前集合，需其他工具可再次加载。'
        '加载不增加角色权限，不代表已查事实或已完成候选。目录只是导航，具体约束以加载后完整说明为准。'
        '历史轮次的加载不适用于当前请求。\n'+directory, 'parameters': parameters}}
    return [loader, *tool_specs(active)]


def validated_tools(names, allowed):
    """整批校验成功后才替换集合，不部分启用、执行或默默忽略越权名称。"""
    request = LoadTools.model_validate({'names': names})
    if set(request.names) - set(allowed):
        raise ValueError('所选工具不存在或超出本角色权限，请使用当前能力目录；饮食目标由饮食角色处理')
    return request.names
