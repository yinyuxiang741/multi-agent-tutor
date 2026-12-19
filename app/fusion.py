"""融合层（去门户化）：把原「知序学习台」里值得留的能力，原生并进这个进程、这个库。

以前的做法是加一个门户页 + 反向代理，把 8000 的页面嵌进来——那是"外包"，两个系统还是两套。
现在 8765 自己就是唯一的平台：
  - 错题复习 / 学习计时 / 待办 / 记录 / 今日建议 都是注册在 AGENTS 里的子智能体
    （review / study / task / note / today），直接读写 data/agent.db，同进程、同库；
  - 8000 那套（知序）的暖白纸感 + 左侧导航 + 「今天」式首页被吸收进本页设计；
  - 8000 进程不再被依赖，可以停掉（代码与数据原样保留作备份）。
"""
from __future__ import annotations

import time

from .agents import get_agent, permissions_for

# 融合后的子智能体清单：给「专家团」页展示（哪些是原班人马、哪些是并入的）
FUSED_AGENTS = [
    {"id": "loader", "name": "资料解析", "origin": "多级学习智能体", "group": "资料摄取",
     "duty": "PDF / Word / PPTX / Excel / 图片 / 文本 → 文字；乱码 PDF 自动 OCR"},
    {"id": "material", "name": "知识拆解", "origin": "多级学习智能体", "group": "知识结构",
     "duty": "拆知识点 + 逐字引文 + 先学 → 再学关系"},
    {"id": "question", "name": "出题", "origin": "多级学习智能体", "group": "出题测评",
     "duty": "挖空 / 选择 / 判断 / 简答；干扰项不泄题"},
    {"id": "grader", "name": "批改", "origin": "多级学习智能体", "group": "出题测评",
     "duty": "规则批改 + 错因 + 下一步提示，受自我迭代策略约束"},
    {"id": "review", "name": "错题复习", "origin": "知序学习台（并入）", "group": "学习闭环",
     "duty": "答错自动进错题本；当天可重练，之后 1 天 → 3 天，连对 3 次算掌握"},
    {"id": "planner", "name": "学习规划", "origin": "多级学习智能体", "group": "学习规划与辅导",
     "duty": "按掌握度排先学什么、后学什么"},
    {"id": "tutor", "name": "讲解", "origin": "多级学习智能体", "group": "学习规划与辅导",
     "duty": "把单个知识点讲成大白话，带原文依据"},
    {"id": "today", "name": "今日建议", "origin": "知序学习台（并入）", "group": "学习规划与辅导",
     "duty": "综合规划、错题、待办，给出「今天先学这一节」"},
    {"id": "study", "name": "学习计时", "origin": "知序学习台（并入）", "group": "学习闭环",
     "duty": "只认计时器报上来的秒数；统计今日分钟数与连续天数"},
    {"id": "task", "name": "待办", "origin": "知序学习台（并入）", "group": "学习闭环",
     "duty": "学习任务清单：待办 / 进行中 / 已完成 / 已取消"},
    {"id": "note", "name": "记录", "origin": "知序学习台（并入）", "group": "学习闭环",
     "duty": "学习随记，按时间倒序"},
]


def catalog() -> dict:
    """融合后的子智能体清单（给「专家团」页），每项附带工具权限声明。"""
    agents = [{**a, "permissions": permissions_for(a["id"])} for a in FUSED_AGENTS]
    return {"total": len(agents), "agents": agents}


def today(store, evo: dict | None = None) -> dict:
    """今日总览：先学哪一节、待复习多少、待办多少、今天学了多久。"""
    rec = get_agent("today").recommend(store)
    alts, seen = [], {rec["kp_title"]} if rec else set()
    for c in get_agent("today").candidates(store, limit=12):
        if c["kp_title"] in seen:
            continue
        seen.add(c["kp_title"])
        alts.append(c)
        if len(alts) >= 3:
            break
    ms = store.mistake_stats()
    st = get_agent("study").stats(store)
    tasks_all = store.list_tasks()
    open_tasks = [t for t in tasks_all if t["state"] in ("todo", "doing")]
    today_str = time.strftime("%Y-%m-%d")
    today_due = sum(1 for t in open_tasks if t.get("due") and t["due"] <= today_str)

    mats = store.list_materials()
    kps_total = kps_done = mastered = 0
    for m in mats:
        mastery = store.mastery(m["id"])
        kps_total += len(store.get_kps(m["id"]))
        for v in mastery.values():
            if v["attempts"]:
                kps_done += 1
                if v["mastery"] is not None and v["mastery"] >= 0.7:
                    mastered += 1
    attempts = store.get_attempts()
    n_att = len(attempts)
    credit = sum(1.0 if a["verdict"] == "correct" else 0.5 if a["verdict"] == "partial" else 0.0
                 for a in attempts)
    acc = round(credit / n_att, 3) if n_att else None
    n_q = sum(int(m.get("question_count") or 0) for m in mats)

    if rec:
        suggestion = f"今天先学「{rec['kp_title']}」（{rec['material_title']}）"
    elif not mats:
        suggestion = "还没有资料：先去「资料与练习」上传一份教材"
    else:
        suggestion = "资料已拆好：去「资料与练习」做几道题"

    return {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "recommend": rec,
        "alternatives": alts,
        "review": ms,
        "study": st,
        "tasks": {"open": len(open_tasks), "today_due": today_due, "items": open_tasks[:4]},
        "stats": {
            "materials": len(mats), "kps_total": kps_total, "kps_done": kps_done,
            "kps_mastered": mastered, "questions": n_q, "attempts": n_att, "accuracy": acc,
            "progress": round(kps_done / kps_total, 3) if kps_total else 0.0,
        },
        "notes": store.list_notes(4),
        "suggestion": suggestion,
        "user": "学生本人",
    }
