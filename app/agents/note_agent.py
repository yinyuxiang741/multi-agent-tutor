"""子智能体 ⑨：记录 —— 学习随记（一句话也行），按时间倒序。"""
from __future__ import annotations

from ..contracts import AgentError
from .base import Trace, timer

NAME = "note_agent"


def add(store, content: str, trace: Trace | None = None) -> dict:
    with timer() as t:
        text = (content or "").strip()
        if not text:
            raise AgentError("BAD_REQUEST", "记录内容不能为空", 400)
        nid = store.add_note(text[:2000])
        item = next((x for x in store.list_notes(50) if x["id"] == nid), {"id": nid, "content": text})
    if trace:
        trace.add(NAME, "记一条", note=len(text), ms=t.ms, origin="rule")
    return item


def remove(store, nid: str) -> bool:
    if not store.delete_note(nid):
        raise AgentError("NOT_FOUND", "找不到这条记录", 404)
    return True


def run(store, limit: int = 30, trace: Trace | None = None) -> dict:
    return {"items": store.list_notes(max(1, min(limit, 100)))}
