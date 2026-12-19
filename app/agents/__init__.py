"""L2 子智能体注册表。

融合后一共 11 个子智能体：
  教学链（来自多级学习智能体）：loader / material / question / grader / planner / tutor
  学习闭环（从知序学习台并入，原生同库）：review（错题复习）/ study（学习计时）/
                                        task（待办）/ note（记录）/ today（今日建议）

新增一个子智能体：
  1) 在 agents/ 下新建 xxx_agent.py，实现 `run(...)`；
  2) 在下方 `_BUILTIN` 里加一行（或直接调 `register_agent("xxx", module)`）。
L1 总控通过 `get_agent("xxx")` 取用，不需要改 import 列表。
"""
from . import (grader_agent, loader_agent, material_agent, note_agent, planner_agent,
               question_agent, review_agent, study_agent, task_agent, today_agent, tutor_agent)

AGENTS: dict[str, object] = {}


def register_agent(name: str, module) -> None:
    """单点注册一个子智能体（重名覆盖，方便测试/替换实现）。"""
    AGENTS[name] = module


def get_agent(name: str):
    """按名字取子智能体；没注册就明确报错，列出已注册的名字。"""
    try:
        return AGENTS[name]
    except KeyError:
        raise KeyError(f"未注册的子智能体：{name}（已注册：{', '.join(sorted(AGENTS))}）") from None


_BUILTIN = (
    ("loader", loader_agent),
    ("material", material_agent),
    ("question", question_agent),
    ("grader", grader_agent),
    ("planner", planner_agent),
    ("tutor", tutor_agent),
    ("review", review_agent),
    ("study", study_agent),
    ("task", task_agent),
    ("note", note_agent),
    ("today", today_agent),
)
for _name, _mod in _BUILTIN:
    register_agent(_name, _mod)

# ---- 工具权限声明（课程「多级架构与管理机制」要求）：每个子智能体能碰什么，逐条写死 ----
# 口径：read/write 列的是库表或能力名；network/subprocess/llm 为布尔开关。
# 这是**声明**，由总控与审核层读取做守卫；真实调用仍走各自 run()，没有偷偷扩权。
_DEFAULT_DENY = {"read": [], "write": [], "network": False, "subprocess": False, "llm": False}

PERMISSIONS: dict[str, dict] = {
    "loader": {"read": ["upload_bytes"], "write": [], "network": False,
               "subprocess": True, "llm": False, "note": "只在受限沙箱子进程里解析，不写库、不联网"},
    "material": {"read": ["source_text"], "write": ["knowledge_points", "materials"],
                 "network": False, "subprocess": False, "llm": True,
                 "note": "拆解知识点；引文必须逐字在原文"},
    "question": {"read": ["knowledge_points"], "write": ["questions"],
                 "network": False, "subprocess": False, "llm": True,
                 "note": "出题；过 validate_question 才入库"},
    "grader": {"read": ["questions", "knowledge_points"], "write": ["attempts"],
               "network": False, "subprocess": False, "llm": False,
               "note": "客观题只认规则，不调模型"},
    "planner": {"read": ["mastery", "knowledge_points"], "write": [],
                "network": False, "subprocess": False, "llm": False,
                "note": "只出计划，不改数据"},
    "tutor": {"read": ["knowledge_points"], "write": [],
              "network": False, "subprocess": False, "llm": True,
              "note": "讲解带原文依据"},
    "review": {"read": ["mistakes", "questions"], "write": ["mistakes"],
               "network": False, "subprocess": False, "llm": False,
               "note": "错题间隔与连对晋升由代码算"},
    "study": {"read": ["study_sessions"], "write": ["study_sessions"],
              "network": False, "subprocess": False, "llm": False,
              "note": "时长只认计时器，单次封顶 1800s"},
    "task": {"read": ["tasks"], "write": ["tasks"],
             "network": False, "subprocess": False, "llm": False,
             "note": "待办清单（与任务状态机 taskflow 互不干扰）"},
    "note": {"read": ["notes"], "write": ["notes"],
             "network": False, "subprocess": False, "llm": False,
             "note": "学习随记"},
    "today": {"read": ["mistakes", "tasks", "study_sessions", "mastery"], "write": [],
              "network": False, "subprocess": False, "llm": False,
              "note": "只读聚合，出今日建议"},
}


def permissions_for(name: str) -> dict:
    """取某个子智能体的权限声明；未注册的一律默认全拒。"""
    return dict(PERMISSIONS.get(name, _DEFAULT_DENY))


__all__ = ["AGENTS", "PERMISSIONS", "register_agent", "get_agent", "permissions_for"]
