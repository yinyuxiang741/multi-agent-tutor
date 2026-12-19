"""L2.5 审核层（质检）：独立于 11 个执行子智能体的一层，纯规则、零模型调用。

为什么单独一层：执行子智能体负责「做出来」，审核层负责「判能不能交付」。
它不写资料库、不调模型、不起子进程，只读执行阶段交出来的产物（artifact），
逐条给出可检验的判定与问题明细；判定结果由任务状态机消费（通过 / 返工 / 拒绝）。

三类判定：
  pass   —— 全部检查项通过，可进交付；
  rework —— 可修复的软问题（如解析为空、要点缺失），退回执行，最多 MAX_REWORK 次；
  fail   —— 硬违规（引文不是原文逐字片段、题型/答案不合法、产物含内部标记），直接拒绝。
"""
from __future__ import annotations

import re

from .contracts import DIM_TYPES, quote_in_source, validate_question

MAX_REWORK = 2

# 内部标记不允许出现在交付文本里（出现说明把系统内部块当内容吐出来了）
_INTERNAL = re.compile(r"<<[^>]{1,40}>>|SANDBOX_[A-Z_]+|LLM_UNAVAILABLE|AGENT_ERROR")

# 检查项名称 → 是否硬违规（硬违规直接 fail，软违规可返工）
CHECK_LEVEL = {
    "artifact_present": "hard",
    "items_nonempty": "hard",
    "quote_grounded": "hard",     # 引文逐字在原文
    "answer_valid": "hard",       # 题型 / 题干 / 答案合规
    "no_internal_marker": "hard",
    "explanation_present": "soft",  # 解析/下一步提示缺失可返工补齐
    "output_length": "soft",
    "origin_declared": "soft",
}


def _issue(code: str, message: str, fix: str = "", where: str = "") -> dict:
    return {"code": code, "level": CHECK_LEVEL.get(code, "soft"),
            "message": message, "fix": fix, "where": where}


def _check_questions(items: list[dict], source: str) -> tuple[dict, list[dict]]:
    checks, issues = {}, []
    checks["items_nonempty"] = bool(items)
    if not items:
        issues.append(_issue("items_nonempty", "没有产出任何题目", "重跑拆解与出题，或换一段更完整的资料"))

    bad_quote, bad_answer, no_explain = [], [], []
    for i, q in enumerate(items):
        tag = f"第{i + 1}题"
        quote = str(q.get("quote") or "")
        if quote and not quote_in_source(quote, source):
            bad_quote.append(tag)
        try:
            validate_question(q)
        except Exception as exc:  # validate_question 抛 AgentError，收成明细不中断整轮审核
            bad_answer.append(f"{tag}（{str(exc)[:60]}）")
        if not str(q.get("explanation") or "").strip() and not str(q.get("next_hint") or "").strip():
            no_explain.append(tag)

    checks["quote_grounded"] = not bad_quote
    checks["answer_valid"] = not bad_answer
    checks["explanation_present"] = not no_explain
    if bad_quote:
        issues.append(_issue("quote_grounded", "引文不是原文里的逐字片段：" + "、".join(bad_quote[:6]),
                             "只引用资料里原样存在的句子，别改写或补字", "、".join(bad_quote[:6])))
    if bad_answer:
        issues.append(_issue("answer_valid", "题目结构或答案不合法：" + "、".join(bad_answer[:6]),
                             "按题型校验规则重出这些题"))
    if no_explain:
        issues.append(_issue("explanation_present", "缺少解析 / 下一步提示：" + "、".join(no_explain[:6]),
                             "给这些题补上引用原文的解析"))
    return checks, issues


def review(artifact: dict | None) -> dict:
    """审核一份执行产物，返回带检查项与问题明细的结论。

    artifact 形如：
      {"kind":"questions", "source":原文, "items":[题目...], "output":交付文本,
       "origin":"offline"|"rule", "degraded":bool}
    """
    a = artifact if isinstance(artifact, dict) else {}
    checks: dict[str, bool] = {}
    issues: list[dict] = []

    checks["artifact_present"] = bool(a)
    if not a:
        issues.append(_issue("artifact_present", "执行阶段没有交出产物", "重跑执行步骤"))

    output = str(a.get("output") or "")
    checks["output_length"] = 0 < len(output) <= 5000
    if not checks["output_length"]:
        issues.append(_issue("output_length", "交付文本为空或超过 5000 字", "生成一段不超长的交付摘要"))

    marker = _INTERNAL.search(output)
    checks["no_internal_marker"] = marker is None
    if marker:
        issues.append(_issue("no_internal_marker", f"交付文本里出现内部标记「{marker.group(0)[:40]}」",
                             "剥掉系统内部块再交付"))

    source = str(a.get("source") or "")
    items = a.get("items")
    items = items if isinstance(items, list) else []
    if a.get("kind") == "questions":
        c, iss = _check_questions(items, source)
        checks.update(c)
        issues.extend(iss)
        if a.get("kind") == "questions" and "quote_grounded" in c and not c["quote_grounded"] and not source:
            issues.append(_issue("quote_grounded", "没有原文可供逐字核对", "执行阶段必须一并交出 source"))

    origin = str(a.get("origin") or "")
    checks["origin_declared"] = origin in ("offline", "rule", "llm", "sandbox")
    if not checks["origin_declared"]:
        issues.append(_issue("origin_declared", "没有声明产物来源（offline/rule/llm/sandbox）",
                             "由执行阶段如实标注 origin，便于追溯"))

    hard = [i for i in issues if i["level"] == "hard"]
    soft = [i for i in issues if i["level"] == "soft"]
    verdict = "fail" if hard else ("rework" if soft else "pass")
    return {
        "verdict": verdict,
        "checks": checks,
        "issues": issues,
        "hard_count": len(hard),
        "soft_count": len(soft),
        "checked_items": len(items),
        "summary": ("审核通过：全部检查项合格" if verdict == "pass"
                    else f"需返工：{len(soft)} 项可修复问题" if verdict == "rework"
                    else f"拒绝交付：{len(hard)} 项硬违规"),
        "origin": "rule",
        "model_used": False,
    }


def permissions() -> dict:
    """审核层自己的权限声明（与子智能体权限表同一套口径）。"""
    return {"read": ["artifact", "source"], "write": [], "network": False,
            "subprocess": False, "llm": False, "note": "只读判定，不写库、不调模型"}
