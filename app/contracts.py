"""多级学习智能体 · 数据契约与校验。

原则：模型（或离线规则）吐出来的结构一律先过这里，不合格就拒收并降级，
不让脏数据流进下游子智能体。
"""
from __future__ import annotations

import re

DIM_TYPES = ("cloze", "choice", "short", "judge")
VERDICTS = ("correct", "partial", "wrong")
DIFFICULTY = (1, 2, 3)
MAX_TEXT_CHARS = 1_000_000  # 单份资料文字上限（100 万字符）


class AgentError(Exception):
    """带错误码的业务异常，服务端统一转成 {detail, error_code}。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def quote_in_source(quote: str, source: str) -> bool:
    """引文必须是原文的逐字片段（允许空白差异），防止模型编造依据。"""
    q = (quote or "").strip()
    if len(norm_ws(q)) < 4:
        return False
    return q in source or norm_ws(q) in norm_ws(source)


def clean_text(text: str) -> str:
    if not isinstance(text, str):
        raise AgentError("INVALID_INPUT", "资料必须是文本")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise AgentError("INVALID_INPUT", "资料内容为空")
    if len(text) > MAX_TEXT_CHARS:
        raise AgentError("INVALID_INPUT",
                         f"资料过长（上限 {MAX_TEXT_CHARS:,} 字符），请分段上传")
    return text


def validate_kp(kp: dict, source: str) -> dict:
    """校验单个知识点；不合格抛 AgentError。返回规整后的对象。"""
    if not isinstance(kp, dict):
        raise AgentError("INVALID_KP", "知识点必须是对象")
    title = str(kp.get("title") or "").strip()
    statement = str(kp.get("statement") or "").strip()
    quote = str(kp.get("quote") or "").strip()
    if not title or not statement:
        raise AgentError("INVALID_KP", "知识点缺少标题或陈述")
    if not quote_in_source(quote, source):
        raise AgentError("UNGROUNDED_KP", f"知识点「{title}」的引文不在原文中")
    diff = kp.get("difficulty", 2)
    if diff not in DIFFICULTY:
        diff = 2
    prereq = kp.get("prerequisites") or []
    if not isinstance(prereq, list):
        prereq = []
    prereq = [str(x).strip() for x in prereq if str(x).strip()]
    return {
        "title": title[:60],
        "statement": statement[:500],
        "quote": quote[:1000],
        "difficulty": diff,
        "prerequisites": prereq,
    }


def validate_question(q: dict) -> dict:
    """校验一道题；不合格抛 AgentError。"""
    if not isinstance(q, dict):
        raise AgentError("INVALID_QUESTION", "题目必须是对象")
    qtype = q.get("type")
    if qtype not in DIM_TYPES:
        raise AgentError("INVALID_QUESTION", f"题型不支持：{qtype!r}")
    stem = str(q.get("stem") or "").strip()
    answer = str(q.get("answer") or "").strip()
    if not stem or not answer:
        raise AgentError("INVALID_QUESTION", "题目缺少题干或答案")
    options = q.get("options") or []
    if qtype == "choice":
        if not isinstance(options, list) or len(options) < 2:
            raise AgentError("INVALID_QUESTION", "选择题至少要有 2 个选项")
        options = [str(x).strip() for x in options if str(x).strip()]
        if answer not in options:
            raise AgentError("INVALID_QUESTION", "选择题答案不在选项里")
    else:
        options = []
    if qtype == "cloze" and "____" not in stem:
        raise AgentError("INVALID_QUESTION", "挖空题题干必须含空位 ____")
    return {
        "type": qtype,
        "stem": stem[:1000],
        "options": options,
        "answer": answer[:500],
        "explanation": str(q.get("explanation") or "").strip()[:800],
        "difficulty": q.get("difficulty") if q.get("difficulty") in DIFFICULTY else 2,
    }


def validate_grade(g: dict) -> dict:
    if not isinstance(g, dict) or g.get("verdict") not in VERDICTS:
        raise AgentError("INVALID_GRADE", "批改结论不合法")
    score = g.get("score")
    if not isinstance(score, (int, float)) or not 0 <= float(score) <= 1:
        raise AgentError("INVALID_GRADE", "批改分数不合法")
    return {
        "verdict": g["verdict"],
        "score": round(float(score), 2),
        "error_type": str(g.get("error_type") or "").strip()[:40] or None,
        "feedback": str(g.get("feedback") or "").strip()[:800],
        "next_hint": str(g.get("next_hint") or "").strip()[:400],
    }
