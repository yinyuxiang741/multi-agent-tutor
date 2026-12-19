"""子智能体 ②：出题 —— 给每个知识点出 1 道挖空题 + 1 道定向题。

定向题在 简答 / 选择 / 判断 三种题型里轮换。
校验：挖空题空位必须在题干里、答案必须能在该知识点的原文引句里找到；
选择题答案必须在选项里。模型出题不合格的那一条，用离线规则补上并标注降级。
"""
from __future__ import annotations

from .. import offline_nlp as off
from ..contracts import AgentError, validate_question
from ..llm import LLMUnavailable
from .base import Trace, timer

NAME = "question_agent"

SYSTEM = """你是「出题子智能体」。任务：给每个知识点各出 2 道题：1 道挖空题 + 1 道定向题。
要求：
1. 只输出一个 JSON 对象：{"questions":[{"kp_title":"对应知识点名","type":"cloze|choice|short|judge","stem":"题干","options":[],"answer":"答案","explanation":"解析（引用原文）","difficulty":1-3}]}
2. 挖空题 type=cloze：把原句里的关键术语替换成 ____，answer 就是这个术语，且它必须出现在该知识点的 quote 里。
3. 定向题 type 在 choice / short / judge 中任选：
   - choice：给 3-4 个选项，options 是字符串数组，answer 必须是其中一个选项原文；
   - short：简答题，answer 写参考答案（取自知识点 statement）；
   - judge：判断正误，answer 只能是「对」或「错」。
4. 每个 kp_title 都要被覆盖；题干不要抄整段话，不要出现“如上题”之类依赖上下文的说法。
5. explanation 要写清为什么，并引用原文句子。"""


def _offline_for(kp: dict, index: int, all_titles: list[str]) -> list[dict]:
    out = []
    for q in off.make_questions(kp, index, all_titles):
        q = validate_question(q)
        q["quote"] = kp["quote"]
        out.append(q)
    return out


def _check_grounded(q: dict, kp: dict) -> dict:
    """挖空题答案必须落在原文引句里；否则判为编题。"""
    if q["type"] == "cloze" and q["answer"] not in kp["quote"] and q["answer"] not in kp["statement"]:
        raise AgentError("INVALID_QUESTION", f"挖空题答案「{q['answer']}」不在原文里")
    return q


def run(kps: list[dict], llm, trace: Trace | None = None) -> dict:
    """返回 {"questions":[{kp_id,type,stem,options,answer,explanation,quote,difficulty,origin}], degraded, note}"""
    titles = [k["title"] for k in kps]
    by_title = {k["title"]: k for k in kps}
    used_llm, degraded, notes = False, False, []

    llm_questions: dict[str, list[dict]] = {}
    if llm.online:
        payload = "\n".join(f"- {k['title']}：{k['statement']}（原文：{k['quote']}）" for k in kps)
        prompt = f"知识点列表如下，请严格按系统要求输出 JSON：\n{payload[:12000]}"
        try:
            with timer() as t:
                data = llm.chat_json(SYSTEM, prompt)
            raw = data.get("questions") if isinstance(data, dict) else data
            if not isinstance(raw, list):
                raise AgentError("INVALID_QUESTION", "模型没有返回 questions 列表")
            for item in raw:
                if not isinstance(item, dict):
                    continue
                kp = by_title.get(str(item.get("kp_title") or "").strip())
                if not kp:
                    continue
                try:
                    q = _check_grounded(validate_question(item), kp)
                    q["kp_id"] = kp["id"]
                    q["quote"] = kp["quote"]
                    q["origin"] = "llm"
                    llm_questions.setdefault(kp["id"], []).append(q)
                except AgentError as exc:
                    notes.append(f"{kp['title']}: {exc.message}")
            used_llm = bool(llm_questions)
            if trace and used_llm:
                trace.add(NAME, "出题（模型）", note=f"模型出题 {sum(len(v) for v in llm_questions.values())} 道",
                          ms=t.ms, origin="llm")
        except (LLMUnavailable, AgentError, ValueError) as exc:
            degraded = True
            notes.append(f"模型出题不可用（{str(exc)[:80]}），全部改用离线规则")

    questions: list[dict] = []
    for i, kp in enumerate(kps):
        got = llm_questions.get(kp["id"], [])
        has_cloze = any(q["type"] == "cloze" for q in got)
        has_target = any(q["type"] != "cloze" for q in got)
        if used_llm and has_cloze and has_target:
            questions.extend(got[:2])
            continue
        # 模型没覆盖到（或一个都没用上）→ 离线规则补齐该知识点
        offline = _offline_for(kp, i, titles)
        if used_llm:
            degraded = True
            notes.append(f"{kp['title']}: 模型未覆盖完整，离线补齐")
            picked = [q for q in got if q["type"] == "cloze"][:1] or [q for q in got if q["type"] != "cloze"][:1]
            picked += [q for q in offline if not any(p["type"] == q["type"] for p in picked)][: 2 - len(picked)]
            for q in picked:
                q.setdefault("kp_id", kp["id"])
                q.setdefault("origin", "offline")
            questions.extend(picked[:2])
        else:
            questions.extend([{**q, "kp_id": kp["id"], "origin": "offline"} for q in offline])

    if not used_llm:
        degraded = True
        if trace:
            trace.add(NAME, "出题（离线规则）", degraded=True,
                      note="；".join(notes)[:120] or "离线规则出题", origin="offline")
    elif trace and degraded:
        trace.add(NAME, "离线补齐部分题目", degraded=True, note="；".join(notes)[:120], origin="offline")

    return {"questions": questions, "degraded": degraded, "note": "；".join(notes)[:200]}
