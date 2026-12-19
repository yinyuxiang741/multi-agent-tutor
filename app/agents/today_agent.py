"""子智能体 ⑩：今日建议 —— 今天先学哪一节。

材料里所有知识点按「规划子智能体」的顺序排，挑出最该学的那一个：
没练过的排前面（按难度），练过但正确率低的进回炉区；跨多份资料时
优先选整体进度最低的那份，避免只盯着一份学。
"""
from __future__ import annotations

from .. import offline_nlp as off
from .base import Trace, timer

NAME = "today_agent"


def recommend(store) -> dict | None:
    mats = store.list_materials()
    if not mats:
        return None
    best: dict | None = None
    for m in mats:  # list_materials 按创建时间倒序
        kps = store.get_kps(m["id"])
        if not kps:
            continue
        mastery = store.mastery(m["id"])
        steps = off.plan_steps(kps, mastery)
        if not steps:
            continue
        s = steps[0]
        done = sum(1 for v in mastery.values() if v["attempts"])
        progress = done / len(kps)
        cand = {
            "material_id": m["id"], "material_title": m["title"],
            "kp_id": s["kp_id"], "kp_title": s["title"],
            "priority": s.get("priority", ""), "action": s.get("action", ""),
            "mastery": s.get("mastery"),
            "progress": round(progress, 3), "done": done, "total": len(kps),
            "est_min": 10 if s.get("mastery") is None else 6,
        }
        if best is None or cand["progress"] < best["progress"]:
            best = cand
    return best


def run(store, trace: Trace | None = None) -> dict:
    with timer() as t:
        rec = recommend(store)
    if trace:
        trace.add(NAME, "排今日建议", note=(rec or {}).get("kp_title", ""), ms=t.ms, origin="rule")
    return {"recommend": rec, "degraded": False}


def candidates(store, limit: int = 6) -> list[dict]:
    """备选清单：每份资料按规划顺序取前 2 个点（「换一节」用）。"""
    out: list[dict] = []
    for m in store.list_materials():
        kps = store.get_kps(m["id"])
        if not kps:
            continue
        mastery = store.mastery(m["id"])
        steps = off.plan_steps(kps, mastery)
        for s in steps[:2]:
            out.append({
                "material_id": m["id"], "material_title": m["title"],
                "kp_id": s["kp_id"], "kp_title": s["title"],
                "priority": s.get("priority", ""), "action": s.get("action", ""),
                "mastery": s.get("mastery"),
                "est_min": 10 if s.get("mastery") is None else 6,
            })
            if len(out) >= limit:
                return out
    return out
