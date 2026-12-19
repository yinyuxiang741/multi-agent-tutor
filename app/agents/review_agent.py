"""子智能体 ⑥：错题复习 —— 答错的题自动收进错题本，按间隔安排复习。

规则（不调模型、可复现）：
  - 答错或只答对一部分 → 收进错题本 / 原题错次 +1，阶段归零，当天就能重练；
  - 之后答对一次 → 阶段 +1：第 1 阶段隔 1 天、第 2 阶段隔 3 天再复习；
  - 连续答对 3 次 → 标记「已掌握」，不再出现在到期列表。
"""
from __future__ import annotations

import time

from .base import Trace, timer

NAME = "review_agent"
INTERVALS = (1, 3)  # 第 1 / 2 阶段答对后隔几天再复习
MASTER_STAGE = 3    # 到达该阶段算掌握
DAY = 86400.0


def note_answer(store, q: dict, answer: str, grade: dict, trace: Trace | None = None) -> dict:
    """每次作答后调用：错了记账（当天到期，可立刻重练），对了推进复习进度。"""
    with timer() as t:
        verdict = grade.get("verdict")
        m = store.get_mistake_by_question(q["id"])
        now = time.time()
        action = "ignore"
        if verdict != "correct":
            if not m:
                kp = store.get_kp(q["kp_id"]) or {}
                mat = store.get_material(q["material_id"]) or {}
                store.insert_mistake(
                    q["id"], q["kp_id"], q["material_id"], kp.get("title", ""), q["stem"],
                    mat.get("title", ""), answer or "", grade.get("feedback") or "",
                    grade.get("error_type"), now)
                action = "added"
            else:
                store.update_mistake(
                    m["id"], student_answer=answer or "", feedback=grade.get("feedback") or "",
                    error_type=grade.get("error_type"), wrong_count=int(m["wrong_count"]) + 1,
                    stage=0, mastered=0, last_wrong_at=now, due_at=now)
                action = "reset"
            m = store.get_mistake_by_question(q["id"])
        elif m:
            stage = int(m["stage"]) + 1
            if stage >= MASTER_STAGE:
                store.update_mistake(m["id"], stage=stage, mastered=1,
                                     review_count=int(m["review_count"]) + 1, due_at=now)
                action = "mastered"
            else:
                store.update_mistake(m["id"], stage=stage, review_count=int(m["review_count"]) + 1,
                                     due_at=now + INTERVALS[min(stage, len(INTERVALS)) - 1] * DAY)
                action = "advanced"
            m = store.get_mistake_by_question(q["id"])
    if trace:
        trace.add(NAME, "错题记账", note=action, ms=t.ms, origin="rule")
    return {"action": action, "mistake": m}


def list_public(store, due_only: bool = False) -> list[dict]:
    """给页面的错题列表：带公开题目字段（不含答案），题目已删的自动跳过。"""
    out = []
    now = time.time()
    for m in store.list_mistakes(due_only=due_only):
        q = store.get_question(m["question_id"])
        if not q:
            continue
        out.append({
            "id": m["id"], "question_id": m["question_id"], "kp_id": m["kp_id"],
            "kp_title": m["kp_title"], "material_title": m["material_title"],
            "wrong_count": m["wrong_count"], "stage": m["stage"], "review_count": m["review_count"],
            "error_type": m["error_type"], "feedback": m["feedback"],
            "last_wrong_at": m["last_wrong_at"], "due_at": m["due_at"],
            "is_due": m["due_at"] <= now,
            "question": {"id": q["id"], "type": q["type"], "stem": q["stem"],
                         "options": q["options"], "kp_id": q["kp_id"], "difficulty": q["difficulty"]},
        })
    return out


def mark_mastered(store, mid: str) -> bool:
    m = store.get_mistake(mid)
    if not m:
        return False
    store.update_mistake(mid, mastered=1, stage=MASTER_STAGE)
    return True


def remove(store, mid: str) -> bool:
    return store.delete_mistake(mid)


def stats(store) -> dict:
    return store.mistake_stats()


def run(store, due_only: bool = False, trace: Trace | None = None) -> dict:
    with timer() as t:
        items = list_public(store, due_only=due_only)
        s = stats(store)
    if trace:
        trace.add(NAME, "列错题", note=f"{len(items)} 条", ms=t.ms, origin="rule")
    return {"items": items, "stats": s}
