"""子智能体 ①：资料拆解 —— 把一段资料变成带原文依据的知识点列表。

硬约束：每个知识点的 quote 必须逐字出现在原文里（由 contracts.quote_in_source 校验），
模型编造依据会被当场拒收并降级到离线规则。
"""
from __future__ import annotations

from .. import offline_nlp as off
from ..contracts import AgentError, validate_kp
from ..llm import LLMUnavailable
from .base import Trace, timer

NAME = "material_agent"

SYSTEM = """你是「资料拆解子智能体」。任务：把学生给的资料拆成若干可单独学习、可出题的知识点。
要求：
1. 只输出一个 JSON 对象，不要任何解释文字。
2. 格式：{"summary":"一句话概括资料","knowledge_points":[{"title":"知识点名（2-20字）","statement":"这个知识点的完整结论/定义（取自原文，可轻微顺句）","quote":"原文中逐字连续的一段话，必须能在资料里原样找到","difficulty":1-3,"prerequisites":["前置知识点名"]}]}
3. 知识点 3-10 个，优先定义、规则、公式、因果、易混对比；不要把整段话原样当 title。
4. quote 必须从资料里原样复制，不能改写、不能补字；找不到依据就少写一个知识点。
5. difficulty：1=直接记，2=要理解，3=要综合或易错。"""


def _summary(text: str) -> str:
    for line in text.split("\n"):
        s = line.strip().strip("#-* ").strip()
        if len(s) >= 8:
            return (s[:60] + "…") if len(s) > 60 else s
    return text[:60]


def run(text: str, llm, max_kps: int = 40, trace: Trace | None = None) -> dict:
    degraded, note = False, ""
    if llm.online:
        prompt = f"资料原文如下（请严格按系统要求输出 JSON）：\n\n{text[:12000]}"
        try:
            with timer() as t:
                data = llm.chat_json(SYSTEM, prompt)
            raw = data.get("knowledge_points") if isinstance(data, dict) else data
            if not isinstance(raw, list) or not raw:
                raise AgentError("INVALID_KP", "模型没有返回知识点列表")
            kps = [validate_kp(x, text) for x in raw][:max_kps]
            summary = str(data.get("summary") or "").strip()[:120] or _summary(text)
            if trace:
                trace.add(NAME, "拆解知识点（模型）", note=f"{len(kps)} 个知识点", ms=t.ms, origin="llm")
            return {"kps": kps, "summary": summary, "origin": "llm", "degraded": False, "note": ""}
        except (LLMUnavailable, AgentError, ValueError) as exc:
            degraded, note = True, f"模型输出不可用（{str(exc)[:80]}），降级为离线规则拆解"

    with timer() as t:
        kps = off.extract_kps(text, max_kps=max_kps)
        kps = [validate_kp(x, text) for x in kps]
    if not kps:
        raise AgentError("NO_KP", "没能从资料里找到可拆解的知识点，请换一段更完整的资料（至少几句完整的话）")
    if trace:
        trace.add(NAME, "拆解知识点（离线规则）", degraded=True, note=note or "离线规则拆解",
                  ms=t.ms, origin="offline")
    return {"kps": kps, "summary": _summary(text), "origin": "offline", "degraded": degraded, "note": note}
