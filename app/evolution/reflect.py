"""反思：把低分 / 被投诉的一次交互，翻译成一条结构化的“教训”。

教训 = {key, symptom, cause, suggestion, action, target_case?}
action 只有两类能自动进评估门：add_synonym / tune；其余标成 advice 只进清单，不改策略。
同义对提取是纯规则：对齐参考答案与学生答案里未命中的分句，取最长公共前后缀，
中间不同的那段若都是 1~4 个汉字就当成候选同义词对（例如「用于」↔「用来」）。
"""
from __future__ import annotations

from .. import offline_nlp as off

def _is_cjk_term(s: str) -> bool:
    return bool(s) and 1 <= len(s) <= 4 and all("\u4e00" <= ch <= "\u9fff" for ch in s)


def extract_synonym_pair(reference: str, student: str) -> tuple[str, str] | None:
    """从「参考答案 vs 学生答案」里提取一个候选同义词对 (学生用词, 标准用词)。

    只在默认规则下确实有未命中的分句时才提；找不到返回 None。
    """
    ratio, hit, total, missed = off.short_answer_coverage(reference, student)
    if not missed:
        return None
    ref_clauses = off._split_clauses(reference)
    stu_clauses = off._split_clauses(student)
    best, best_cov = None, 0.0
    for rc in missed:
        if rc not in ref_clauses:
            continue
        rb = off._bigrams(rc)
        for sc in stu_clauses:
            sb = off._bigrams(sc)
            if not rb:
                continue
            overlap = len(rb & sb) / len(rb)
            if overlap < 0.25 or overlap <= best_cov:
                continue
            p = 0
            while p < len(rc) and p < len(sc) and rc[p] == sc[p]:
                p += 1
            s = 0
            while s < len(rc) - p and s < len(sc) - p and rc[len(rc) - 1 - s] == sc[len(sc) - 1 - s]:
                s += 1
            a = rc[p:len(rc) - s]
            b = sc[p:len(sc) - s]
            if a == b or not _is_cjk_term(a) or not _is_cjk_term(b):
                continue
            if any(ch in off._NEG_CHARS for ch in a + b):
                continue
            best, best_cov = (b, a), overlap
    return best


def extract_clause_pair(reference: str, student: str) -> tuple[str, str] | None:
    """从「参考答案 vs 学生答案」里找一对“意思相同但写法不同”的整句分句 (学生分句, 参考分句)。

    只在默认规则下确实有未命中的分句、且两边否定极性一致时才提。
    """
    ratio, hit, total, missed = off.short_answer_coverage(reference, student)
    if not missed:
        return None
    ref_clauses = off._split_clauses(reference)
    stu_clauses = off._split_clauses(student)
    best, best_cov = None, 0.0
    for rc in missed:
        if rc not in ref_clauses:
            continue
        rb = off._bigrams(rc)
        for sc in stu_clauses:
            if sc == rc or len(sc) < 3 or len(rc) < 3:
                continue
            if off._has_neg(rc) != off._has_neg(sc):
                continue
            sb = off._bigrams(sc)
            overlap = len(rb & sb) / len(rb) if rb else 0.0
            if overlap < 0.25 or overlap <= best_cov:
                continue
            best, best_cov = (sc, rc), overlap
    return best


def _lesson(key: str, symptom: str, cause: str, suggestion: str, action: dict, target_case: dict | None = None) -> dict:
    return {"key": key, "symptom": symptom, "cause": cause, "suggestion": suggestion,
            "action": action, "target_case": target_case}


def reflect_episode(episode: dict) -> list[dict]:
    """一条 episode → 0~1 条教训（按优先级取第一条命中的）。"""
    kind = episode.get("kind") or ""
    sig = episode.get("signals") or {}
    payload = episode.get("payload") or {}
    violations = episode.get("violations") or []
    degraded = bool(episode.get("degraded"))

    # 1) 硬违规：引文没逐字出现（只记录，不可自动改策略）
    if "fabricated_quote" in violations:
        return [_lesson("guard:quote_verbatim", "引用未逐字出现",
                        "模型改写了原文引句", "引文必须逐字截取自原文，产出后做包含校验",
                        {"type": "advice"})]

    # 2) 学生投诉批改判错 → 可自动迭代的两类动作
    if kind == "grade" and payload.get("dispute"):
        q = payload.get("question") or {}
        sa = payload.get("student_answer") or ""
        ref = q.get("answer") or ""
        target = {"question": q, "student_answer": sa}
        if q.get("type") == "short":
            pair = extract_synonym_pair(ref, sa)
            if pair:
                return [_lesson(f"synonym:{pair[0]}->{pair[1]}", "同义改写漏判",
                                f"学生写的「{pair[0]}」和标准用词「{pair[1]}」意思一样，批改器没认出来",
                                f"把「{pair[0]} → {pair[1]}」加入同义词对",
                                {"type": "add_synonym", "pair": [pair[0], pair[1]]}, target)]
            clause = extract_clause_pair(ref, sa)
            if clause:
                return [_lesson(f"clause:{clause[0][:12]}", "整句说法不同被误判",
                                f"学生分句「{clause[0][:24]}」和参考分句「{clause[1][:24]}」意思一致，但字面重合度不够",
                                "把这对分句记入整句等价记忆（下次同样说法直接算命中）",
                                {"type": "add_clause_equiv", "pair": [clause[0], clause[1]]}, target)]
            return [_lesson("grader.partial_min_ratio", "简答要点判定过严",
                            "要点覆盖度阈值偏高，意思对但说法不同的答案被判错",
                            "下调简答要点命中的覆盖阈值（每次 0.05）",
                            {"type": "tune", "name": "grader.partial_min_ratio", "delta": -0.05}, target)]

    # 3) 学生点“没用” → 只给建议
    if sig.get("feedback") == 0:
        return [_lesson("advice:feedback_unhelpful", "反馈没帮上学生",
                        "讲解/批改反馈没落到原文依据和下一步动作上",
                        "反馈先给结论，再引原文，再给下一步具体动作（回看哪句/再试哪题）",
                        {"type": "advice"})]

    # 4) 降级运行
    if degraded or (sig.get("efficiency") is not None and float(sig.get("efficiency") or 0) < 0.5):
        return [_lesson("advice:degraded", "模型降级/效率偏低",
                        "模型不可用或超时，走了离线规则",
                        "检查模型网关与熔断；离线规则结果已标注 degraded，不冒充模型输出",
                        {"type": "advice"})]

    # 5) 新产出采纳率低
    if kind == "material" and sig.get("creation") is not None and float(sig.get("creation") or 0) < 0.4:
        return [_lesson("advice:low_adoption", "新题/新知识点采纳率低",
                        "拆出来的点或题没被学生用上",
                        "检查拆解是否切到定义句、干扰项约束是否过紧",
                        {"type": "advice"})]
    return []
