"""子智能体 ③：批改 —— 判对错、找错因、给下一步提示。

客观题（挖空/选择/判断）以规则判分为准，模型只负责把反馈说得更像人话；
简答题允许模型判分（模型不可用时按要点覆盖率算）。任何模型输出都要过 validate_grade。
"""
from __future__ import annotations

from .. import offline_nlp as off
from ..contracts import AgentError, validate_grade
from ..evolution.policy import load_policy
from ..llm import LLMUnavailable
from .base import Trace, timer

NAME = "grader_agent"

SYSTEM = """你是「批改子智能体」，面对的是正在学习的学生。任务：批改一道题并给出反馈。
只输出一个 JSON 对象：
{"verdict":"correct|partial|wrong","score":0到1的小数,"error_type":"概念混淆|要点缺失|细节混淆|未作答|null","feedback":"两三句小学生也能懂的反馈，先说对不对，再说为什么，引用原文","next_hint":"下一步具体做什么（回看哪句原文/再试哪道题）"}
要求：feedback 不超过 120 字，不要用“显然”“众所周知”这类词；客观题的对错已由规则判定，必须服从给定的 verdict。"""


def run(question: dict, student_answer: str, llm, trace: Trace | None = None) -> dict:
    # 读当前生效的进化策略（同义词对 / 部分对阈值）；没有策略文件时就是默认规则
    try:
        policy = load_policy()
    except Exception:
        policy = None
    rule = off.grade_answer(question, student_answer, policy=policy)
    objective = question["type"] in {"cloze", "choice", "judge"}

    if llm.online:
        prompt = (
            f"题型：{question['type']}\n题干：{question['stem']}\n"
            f"参考答案：{question['answer']}\n原文依据：{question.get('quote', '')}\n"
            f"学生作答：{student_answer!r}\n规则判定：verdict={rule['verdict']} score={rule['score']}\n"
            "请按系统要求输出 JSON。"
        )
        try:
            with timer() as t:
                data = llm.chat_json(SYSTEM, prompt)
            g = validate_grade(data)
            if objective:
                # 客观题：对错与分数只认规则，模型只能改措辞
                g["verdict"], g["score"] = rule["verdict"], rule["score"]
                if not g["feedback"]:
                    g["feedback"] = rule["feedback"]
            if trace:
                trace.add(NAME, "批改（模型）", note=f"{g['verdict']} / {g['score']}",
                          ms=t.ms, origin="llm")
            return {**g, "origin": "llm", "degraded": False, "note": ""}
        except (LLMUnavailable, AgentError, ValueError) as exc:
            if trace:
                trace.add(NAME, "批改（离线规则）", degraded=True,
                          note=f"模型不可用（{str(exc)[:60]}），规则批改", origin="offline")
            return {**rule, "origin": "offline", "degraded": True,
                    "note": f"模型不可用（{str(exc)[:80]}），已用规则批改"}

    if trace:
        trace.add(NAME, "批改（离线规则）", degraded=True, note="离线规则批改", origin="offline")
    return {**rule, "origin": "offline", "degraded": True, "note": "离线规则批改"}
