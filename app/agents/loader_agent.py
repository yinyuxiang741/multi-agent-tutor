"""子智能体 ⓪：文档解析 —— 把上传的文件（PDF/Word/PPTX/Excel/图片/文本）读成纯文字。

它只做一件事：识别文件类型 → 抽取文字（扫描件/图片走 OCR）→ 返回干净文本与解析信息。
任何读不出来的情况都直接抛 AgentError（带错误码），不往下游送空资料。
"""
from __future__ import annotations

from .. import docparse
from ..contracts import AgentError
from .base import Trace, timer

NAME = "loader_agent"


def run(filename: str, data: bytes, trace: Trace | None = None) -> dict:
    with timer() as t:
        parsed = docparse.parse_file(filename, data)
    if trace:
        note = parsed["summary"]
        if parsed.get("notes"):
            note += "；" + "；".join(parsed["notes"])
        trace.add(NAME, f"解析{parsed['label']}文件「{parsed['filename']}」",
                  note=note, ms=t.ms, origin="rule",
                  kind=parsed["kind"], ocr=bool(parsed.get("ocr_used")))
    return parsed
