"""子智能体公共工具：统一的步骤记录结构。"""
from __future__ import annotations

import time


class Trace:
    """一次运行的分步账本：谁干的、干了多久、有没有降级。"""

    def __init__(self):
        self.steps: list[dict] = []

    def add(self, agent: str, action: str, *, status: str = "ok", degraded: bool = False,
            note: str = "", ms: float = 0.0, **extra) -> dict:
        step = {"agent": agent, "action": action, "status": status, "degraded": degraded,
                "note": note, "ms": round(ms, 1), **extra}
        self.steps.append(step)
        return step

    @property
    def degraded(self) -> bool:
        return any(s["degraded"] for s in self.steps)


class timer:
    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.ms = (time.perf_counter() - self.t0) * 1000
        return False
