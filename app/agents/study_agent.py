"""子智能体 ⑦：学习计时 —— 只认计时器报上来的秒数，记到当天账上，算连续天数。"""
from __future__ import annotations

import time

from .base import Trace, timer

NAME = "study_agent"
MAX_TICK_SECONDS = 1800  # 单次最多记 30 分钟，防误报


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _streak(days: list[tuple[str, float]]) -> int:
    have = {d for d, m in days if m > 0}
    if not have:
        return 0
    cur = time.localtime()
    # 今天没学但昨天学了，连续天数从昨天往前算（不立刻断）
    t0 = time.mktime((cur.tm_year, cur.tm_mon, cur.tm_mday, 12, 0, 0, 0, 0, -1))
    ds = time.strftime("%Y-%m-%d", time.localtime(t0))
    if ds not in have:
        t0 -= 86400
        ds = time.strftime("%Y-%m-%d", time.localtime(t0))
    n = 0
    while ds in have:
        n += 1
        t0 -= 86400
        ds = time.strftime("%Y-%m-%d", time.localtime(t0))
    return n


def tick(store, seconds: float, source: str = "timer", trace: Trace | None = None) -> dict:
    with timer() as t:
        sec = max(1.0, min(float(MAX_TICK_SECONDS), float(seconds or 0)))
        store.add_study(_today(), sec / 60.0, source=source)
        st = stats(store)
    if trace:
        trace.add(NAME, "记学习时长", note=f"{int(sec)} 秒", ms=t.ms, origin="rule")
    return st


def stats(store) -> dict:
    days = store.study_days()
    today = _today()
    today_min = sum(m for d, m in days if d == today)
    total = sum(m for _, m in days)
    return {
        "today_minutes": round(today_min, 1),
        "total_minutes": round(total, 1),
        "days": len([1 for _, m in days if m > 0]),
        "streak": _streak(days),
        "recent": [{"day": d, "minutes": round(m, 1)} for d, m in days[:7]],
    }


def run(store, trace: Trace | None = None) -> dict:
    return stats(store)
