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

__all__ = ["AGENTS", "register_agent", "get_agent"]
