"""对话执行控制：统一调用边界，并在重复工具循环时保留结果、停止扩展。"""
import json

from .agent_tools import CATALOG, PROGRAM_TOOLS, READ_ONLY_TOOLS
from .agents import SPECIALISTS
from .personal_training import TOOLS as PERSONAL_TRAINING_TOOLS
from .system_actions import SYSTEM_TOOLS


class HarnessBlocked(ValueError):
    """执行保护的公开原因；运行器仍需为被拦截的工具补齐响应。"""


class AgentHarness:
    """统一执行计数和恢复轨迹；Agent 可通过系统业务工具直接完成写入。"""

    max_tools = 32
    max_delegations = 4
    child_rounds = 4
    repeat_limit = 2
    context_chars = 80000
    shared_evidence_chars = context_chars // 2

    def __init__(self, runner):
        """使用同一请求的共享状态，主 Agent 与子 Agent 不各自重置额度。"""
        self.runner = runner

    @staticmethod
    def allowed_tools(agent):
        """角色目录用于专长选择；所有角色都拥有系统业务执行入口，不再等待本人点击。"""
        tools = frozenset(CATALOG)-PROGRAM_TOOLS-PERSONAL_TRAINING_TOOLS-{"get_nutrition_state", "get_nutrition_plan_proposal", "propose_nutrition_plan", "get_training_calendar", "get_training_schedule", "get_training_schedule_proposal", "propose_training_schedule", "get_training_nutrition_move", "propose_training_nutrition_move", "prepare_training_nutrition_move"} if agent == "coordinator" else SPECIALISTS[agent].tools - {'record_training_attachment'}
        return tools | SYSTEM_TOOLS

    @classmethod
    def frame_tools(cls, frame):
        """当前子任务只缩小角色权限；未知范围或错角色按关闭处理。"""
        allowed = cls.allowed_tools(frame["agent"])
        operation = frame.get("operation", "general")
        if operation == "general":
            return allowed - PROGRAM_TOOLS
        if operation == 'personal_training' and frame['agent'] == 'training':
            return (allowed & PERSONAL_TRAINING_TOOLS) | SYSTEM_TOOLS
        if operation == "training_program" and frame["agent"] == "training":
            return (allowed & (PROGRAM_TOOLS | {"get_training_state", "get_training_sheet", "get_next_training", "propose_next_training", "get_body_constraints"})) | SYSTEM_TOOLS
        if operation != "training_nutrition_move" or frame["agent"] != "nutrition":
            raise HarnessBlocked("未知或不属于本角色的任务范围")
        return (allowed & {"prepare_training_nutrition_move", "get_training_state", "get_training_sheet"}) | SYSTEM_TOOLS

    def prepare_model(self, frame):
        """预留模型调用并保存稳定编号；触发保护后仅允许无工具收尾。"""
        runner = self.runner
        if runner.calls >= runner.execution_limit or frame["round"] >= frame["rounds"]:
            message = '本次处理达到调用上限，尚未完成。已返回的工具结果保留，未完成操作不视为成功。'
            frame.update(done=True, answer=message, error=message)
            return
        reason = frame.get("harness_stop")
        if not reason and len(json.dumps(frame["messages"], ensure_ascii=False)) > self.context_chars:
            reason = "本次上下文已达到长度上限"
        if not reason and (frame["round"] == frame["rounds"] - 1 or runner.calls == runner.execution_limit - 1):
            reason = "工具调用额度已到上限"
        frame["final"] = bool(reason)
        if reason:
            frame["messages"].append({"role": "user", "content": reason + "；请依据已有结果回答并说明尚未解决的缺口，不要再调用工具。"})
        runner.calls += 1
        frame.update(round=frame["round"] + 1, prepared=True,
                     request_key=runner.body.request_id + f":{frame['agent']}:{runner.calls}")

    def check_tool(self, frame, name, arguments):
        """执行前检查权限和额度；连续两次同角色同工具同参数后阻断第三次及该帧后续工具。"""
        runner = self.runner
        if frame.get("harness_stop"):
            raise HarnessBlocked(frame["harness_stop"])
        if frame["final"]:
            raise HarnessBlocked("本次工具已关闭，请依据已有结果回答")
        delegate = name == "delegate" and frame["agent"] == "coordinator"
        if name == "get_training_schedule_proposal" and frame["agent"] != "nutrition" and isinstance(arguments, dict):
            proposal = runner.db.get("training_schedule_proposals", arguments.get("id"))
            if proposal and proposal.get("swap_nutrition"):
                raise HarnessBlocked("联合饮食候选需要委派nutrition读取")
        if name == "get_longitudinal_context":
            if not isinstance(arguments, dict) or not isinstance(arguments.get("domains", []), list):
                raise HarnessBlocked("工具参数格式无效")
            if "nutrition" in arguments.get("domains", []) and frame["agent"] != "nutrition":
                raise HarnessBlocked("饮食长期摘要需要委派nutrition子Agent；其他领域可单独查询")
        loader = name == 'load_tools' and frame.get('tool_mode', 'full') == 'progressive'
        if runner.current_state.get('attachment', {}).get('record_result') and not delegate and not loader and name not in READ_ONLY_TOOLS | SYSTEM_TOOLS and name != 'record_training_attachment':
            raise HarnessBlocked('本轮记录已处理，训练后反馈只读取资料，不另建或修改训练方案')
        if not delegate and not loader and name not in self.frame_tools(frame):
            raise HarnessBlocked("该 Agent 没有此工具权限；系统业务操作可使用system_action")
        if frame.get('tool_mode', 'full') == 'progressive' and name not in frame.get('callable_tools', []):
            raise HarnessBlocked('该工具未在当前模型请求中提供，请先用load_tools加载参数；未执行任何业务')
        if delegate and (runner.calls >= runner.execution_limit - 2 or runner.delegate_count >= self.max_delegations):
            raise HarnessBlocked("协作预算不足或委派已达上限，请整合已有结果")
        if not delegate and runner.tool_count >= self.max_tools:
            raise HarnessBlocked("本次工具次数已达上限，请整理现有信息")
        if not isinstance(arguments, dict):
            raise HarnessBlocked("工具参数必须是 JSON 对象")
        repeated = 0
        for previous in reversed(runner.trace):
            if "args" not in previous:
                continue
            if (previous["agent"], previous["tool"], previous["args"]) != (frame["agent"], name, arguments):
                break
            repeated += 1
            if repeated >= self.repeat_limit:
                frame["harness_stop"] = "检测到连续相同的工具调用，已停止本角色继续调用工具；已有结果和待确认卡保留"
                raise HarnessBlocked(frame["harness_stop"])
