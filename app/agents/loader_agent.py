"""子智能体 ⓪：文档解析 —— 把上传的文件（PDF/Word/PPTX/Excel/图片/文本）读成纯文字。

它只做一件事：识别文件类型 → 抽取文字（扫描件/图片走 OCR）→ 返回干净文本与解析信息。
任何读不出来的情况都直接抛 AgentError（带错误码），不往下游送空资料。

解析在受限子进程沙箱里执行（app/sandbox.py）：服务主进程只负责收文件、起作业、收结果；
文件解析失败/超时/触发资源限额/试图越界，都由沙箱层拦截并按类型报错。
"""
from __future__ import annotations

from .. import sandbox
from ..contracts import AgentError
from .base import Trace, timer

NAME = "loader_agent"


def run(filename: str, data: bytes, trace: Trace | None = None, store=None) -> dict:
    with timer() as t:
        parsed, job = sandbox.SANDBOX.parse(filename, data, store=store)
    if trace:
        note = parsed["summary"]
        if parsed.get("notes"):
            note += "；" + "；".join(parsed["notes"])
        trace.add(NAME, f"解析{parsed['label']}文件「{parsed['filename']}」",
                  note=note, ms=t.ms, origin="rule",
                  kind=parsed["kind"], ocr=bool(parsed.get("ocr_used")),
                  sandbox=job["id"], sandbox_ms=job["duration_ms"], sandbox_status=job["status"])
    return parsed
