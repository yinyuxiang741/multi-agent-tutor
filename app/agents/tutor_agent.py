"""子智能体 ⑤：讲解 —— 把单个知识点讲成学生能懂的话，必须带原文依据。"""
from __future__ import annotations

from .. import offline_nlp as off
from ..llm import LLMUnavailable
from .base import Trace, timer

NAME = "tutor_agent"

SYSTEM = """你是「讲解子智能体」。任务：把一个知识点讲给基础一般的学生听。
只输出一个 JSON 对象：{"explanation":"200字以内的讲解，分 2-3 小段：先用大白话说什么意思，再给一个例子或类比，最后说最容易错的地方"}
要求：必须依据给定的原文句子，不能编造原文没有的事实；语言像学长讲题，不用术语堆砌。"""


def run(kp: dict, others: list[dict], llm, trace: Trace | None = None) -> dict:
    offline = off.explain_kp(kp, others)
    if llm.online:
        prompt = (
            f"知识点：{kp['title']}\n陈述：{kp['statement']}\n原文：{kp['quote']}\n"
            f"同资料里的其它知识点：{'、'.join(o['title'] for o in others if o['id'] != kp['id'])[:200]}"
        )
        try:
            with timer() as t:
                data = llm.chat_json(SYSTEM, prompt)
            text = str((data or {}).get("explanation") or "").strip() if isinstance(data, dict) else ""
            if not text:
                raise ValueError("模型没有返回 explanation")
            if trace:
                trace.add(NAME, "讲解（模型）", note="", ms=t.ms, origin="llm")
            return {"explanation": text[:800], "origin": "llm", "degraded": False, "note": ""}
        except (LLMUnavailable, ValueError) as exc:
            if trace:
                trace.add(NAME, "讲解（离线模板）", degraded=True,
                          note=f"模型不可用（{str(exc)[:60]}），模板讲解", origin="offline")
            return {"explanation": offline, "origin": "offline", "degraded": True,
                    "note": f"模型不可用（{str(exc)[:80]}），已用模板讲解"}

    if trace:
        trace.add(NAME, "讲解（离线模板）", degraded=True, note="离线模板讲解", origin="offline")
    return {"explanation": offline, "origin": "offline", "degraded": True, "note": "离线模板讲解"}
