"""子智能体 ④：学习规划 —— 按掌握度排出先学什么、后学什么。

纯规则、可复现：没练过的排前面（按难度），练过但正确率 < 70% 的进回炉区，
已经稳的放最后。每一步都给“为什么”和“下一步做什么”。
"""
from __future__ import annotations

from .. import offline_nlp as off
from .base import Trace, timer

NAME = "planner_agent"


def run(kps: list[dict], mastery: dict, trace: Trace | None = None) -> dict:
    with timer() as t:
        steps = off.plan_steps(kps, mastery)
    if trace:
        trace.add(NAME, "排学习顺序", note=f"{len(steps)} 个知识点", ms=t.ms, origin="rule")
    return {"steps": steps, "degraded": False, "note": ""}
