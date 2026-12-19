"""子智能体 ⑧：待办 —— 学习任务清单（待办 / 进行中 / 已完成 / 已取消）。"""
from __future__ import annotations

import re

from ..contracts import AgentError
from .base import Trace, timer

NAME = "task_agent"
STATES = ("todo", "doing", "done", "cancelled")
DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_title(title: str) -> str:
    t = (title or "").strip()
    if not t:
        raise AgentError("BAD_REQUEST", "待办内容不能为空", 400)
    return t[:120]


def _clean_due(due) -> str | None:
    if due in (None, ""):
        return None
    if not DUE_RE.match(str(due)):
        raise AgentError("BAD_REQUEST", "截止日期格式应为 YYYY-MM-DD", 400)
    return str(due)


def add(store, title: str, due=None, note: str = "", trace: Trace | None = None) -> dict:
    with timer() as t:
        tid = store.add_task(_clean_title(title), _clean_due(due), (note or "")[:300])
    if trace:
        trace.add(NAME, "加一条待办", note=title[:30], ms=t.ms, origin="rule")
    return store.get_task(tid)


def update(store, tid: str, **fields) -> dict:
    if not store.get_task(tid):
        raise AgentError("NOT_FOUND", "找不到这条待办", 404)
    if "state" in fields and fields["state"] is not None:
        if fields["state"] not in STATES:
            raise AgentError("BAD_REQUEST", f"待办状态只能是 {' / '.join(STATES)}", 400)
    if "title" in fields and fields["title"] is not None:
        fields["title"] = _clean_title(fields["title"])
    if "due" in fields and fields["due"] != "":
        fields["due"] = _clean_due(fields["due"])
    store.update_task(tid, **fields)
    return store.get_task(tid)


def remove(store, tid: str) -> bool:
    if not store.delete_task(tid):
        raise AgentError("NOT_FOUND", "找不到这条待办", 404)
    return True


def run(store, trace: Trace | None = None) -> dict:
    items = store.list_tasks()
    return {"items": items, "open": sum(1 for x in items if x["state"] in ("todo", "doing"))}
