"""评估门：候选策略只有在 Golden Set 与保留测试上“只升不降”才允许晋升。

接受条件（全部满足）：
  1. 投诉题（target_case）修好了：用候选策略重判，verdict 变成 correct；
  2. Golden Set 零回退：原来判对的题，候选策略下仍然判对；
  3. Golden Set 正确数不低于基线，且加权 κ ≥ 0.75；
  4. 没有目标题时，必须至少多对 1 题（没有提升就不改）；
  5. 传入 holdout_items 时，留出集零回退、正确数不降、κ ≥ 0.75；
  6. 成本 / 延迟 / 调用次数阈值：一次候选评测的代码计数不超上限；
  7. 安全阈值：与 L2.5 auditor 的 review 结果联动，硬违规数不得超过上限。

**独立评测边界**：holdout_items 只在本评估门里被读取，反思模块（reflect.py）与
候选生成（policy.apply_action）都拿不到它——课程「不向改进模块开放的保留测试」。

**成本口径**：批改走 app/offline_nlp.py 的纯规则函数，模型调用次数恒为 0，故
cost_units = model_calls × 单价 = 0；不虚构单价。三项指标全部由代码计数/计时，
不交给模型回忆；阈值是设定的上限（来自实测留痕 + 余量），不是评测结果。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .. import offline_nlp as off
from .policy import validate_policy

LEVEL = {"wrong": 0, "partial": 1, "correct": 2}
MIN_KAPPA = 0.75
# 质量、成本、延迟及安全阈值（课程四）：上限来自一次候选评测的实测计数 + 余量
# 本机实测：一次候选评测 150 次批改调用、约 2.8ms（Golden 60 + 留出 15，各评两次）
MAX_CALLS = 200          # 150 + 50 余量：候选不得让评测规模膨胀
MAX_LATENCY_MS = 1000    # SLA 上限，含慢速 CI 余量；实测约 2.8ms
MAX_COST_UNITS = 0.0     # 规则批改零模型调用，不许引入付费调用
MAX_HARD_VIOLATIONS = 0  # 安全阈值：候选评测期间 auditor 硬违规数上限
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HOLDOUT = ROOT / "evals" / "grading_holdout.json"


def threshold_limits() -> dict:
    """评估门的四项硬上限，供状态接口与文档读取，避免两处各写一份。"""
    return {"max_calls": MAX_CALLS, "max_latency_ms": MAX_LATENCY_MS,
            "max_cost_units": MAX_COST_UNITS, "min_kappa": MIN_KAPPA,
            "max_hard_violations": MAX_HARD_VIOLATIONS}


def load_golden(path: str | Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else data
    return list(items or [])


def load_holdout(path: str | Path = DEFAULT_HOLDOUT) -> list[dict]:
    """保留测试：与 Golden Set 同构，只读，不参与反思与候选生成。"""
    return load_golden(path)


def _question_of(item: dict) -> dict:
    return {"type": item["type"], "stem": item.get("stem", ""), "options": item.get("options", []),
            "answer": item["answer"], "quote": item.get("quote", "")}


def verdict_of(question: dict, student_answer: str, policy: dict | None = None) -> str:
    return off.grade_answer(question, student_answer, policy=policy)["verdict"]


def weighted_kappa(gold: list[int], got: list[int], k: int = 3) -> float | None:
    n = len(gold)
    if n == 0:
        return None
    C = [[0] * k for _ in range(k)]
    for a, b in zip(gold, got):
        C[a][b] += 1
    v = [[abs(i - j) / (k - 1) for j in range(k)] for i in range(k)]
    hi = [sum(C[i]) for i in range(k)]
    hj = [sum(C[i][j] for i in range(k)) for j in range(k)]
    obs = sum(v[i][j] * C[i][j] for i in range(k) for j in range(k))
    exp = sum(v[i][j] * hi[i] * hj[j] / n for i in range(k) for j in range(k))
    if exp == 0:
        return None
    return round(1 - obs / exp, 4)


def evaluate_policy(policy: dict, items: list[dict], counter: list | None = None) -> dict:
    policy = validate_policy(policy)
    gold_y, got_y, errors, correct_ids, wrong_ids = [], [], [], [], []
    for it in items:
        q = _question_of(it)
        if counter is not None:
            counter[0] += 1
        got = verdict_of(q, it.get("student_answer", ""), policy)
        gold = it["gold"]["verdict"]
        gold_y.append(LEVEL.get(gold, 0))
        got_y.append(LEVEL.get(got, 0))
        if got == gold:
            correct_ids.append(it["id"])
        else:
            wrong_ids.append(it["id"])
            errors.append({"id": it["id"], "gold": gold, "got": got})
    n = len(items)
    correct = len(correct_ids)
    return {
        "n": n,
        "correct": correct,
        "accuracy": round(correct / n, 4) if n else None,
        "kappa": weighted_kappa(gold_y, got_y),
        "correct_ids": correct_ids,
        "wrong_ids": wrong_ids,
        "errors": errors,
    }


def evaluate_candidate(candidate: dict, baseline: dict, items: list[dict],
                       target_case: dict | None = None, min_kappa: float = MIN_KAPPA,
                       holdout_items: list[dict] | None = None,
                       metrics_override: dict | None = None,
                       audit_review: dict | None = None) -> dict:
    """audit_review 为 L2.5 auditor 的 review 结果（含 hard_count），提供安全阈值输入。"""
    t0 = time.perf_counter()
    counter = [0]
    candidate = validate_policy(candidate)
    base = evaluate_policy(baseline, items, counter)
    cand = evaluate_policy(candidate, items, counter)
    base_ok = set(base["correct_ids"])
    cand_ok = set(cand["correct_ids"])
    regressions = sorted(base_ok - cand_ok)
    gains = sorted(cand_ok - base_ok)

    target = None
    if target_case:
        counter[0] += 1
        got = verdict_of(target_case["question"], target_case.get("student_answer", ""), candidate)
        target = {"want": "correct", "got": got, "ok": got == "correct"}

    reasons = []
    if regressions:
        reasons.append(f"Golden Set 回退 {len(regressions)} 题：{', '.join(regressions[:5])}")
    if cand["correct"] < base["correct"]:
        reasons.append(f"正确数下降：{base['correct']} → {cand['correct']}")
    if cand["kappa"] is not None and cand["kappa"] < min_kappa:
        reasons.append(f"κ 低于门禁：{cand['kappa']} < {min_kappa}")
    if target is not None and not target["ok"]:
        reasons.append(f"投诉题没修好：重判为 {target['got']}")
    if target is None and not gains:
        reasons.append("没有带来任何提升")

    # 独立保留测试：只读评估，永不回流到反思/候选生成
    holdout = None
    if holdout_items:
        hb = evaluate_policy(baseline, holdout_items, counter)
        hc = evaluate_policy(candidate, holdout_items, counter)
        h_reg = sorted(set(hb["correct_ids"]) - set(hc["correct_ids"]))
        h_gain = sorted(set(hc["correct_ids"]) - set(hb["correct_ids"]))
        h_reasons: list[str] = []
        if h_reg:
            h_reasons.append(f"留出集回退 {len(h_reg)} 题：{', '.join(h_reg[:5])}")
        if hc["correct"] < hb["correct"]:
            h_reasons.append(f"留出集正确数下降：{hb['correct']} → {hc['correct']}")
        if hc["kappa"] is not None and hc["kappa"] < min_kappa:
            h_reasons.append(f"留出集 κ 低于门禁：{hc['kappa']} < {min_kappa}")
        reasons.extend(h_reasons)
        holdout = {
            "n": hc["n"],
            "baseline": {k: hb[k] for k in ("n", "correct", "accuracy", "kappa")},
            "candidate": {k: hc[k] for k in ("n", "correct", "accuracy", "kappa")},
            "kappa": hc["kappa"],
            "min_kappa": min_kappa,
            "regressions": h_reg,
            "gains": h_gain,
            "pass": not h_reasons,
            "note": "κ 为 None（边际集中在单一类别）时只判零回退与正确数，不冒充通过 κ 门槛",
        }

    # 成本 / 延迟 / 调用次数：代码计数与计时，阈值超标即拒绝（课程四「设置质量、成本、延迟及安全阈值」）
    hard_count = int((audit_review or {}).get("hard_count", 0) or 0)
    metrics = {"calls": counter[0],
               "latency_ms": round((time.perf_counter() - t0) * 1000, 3),
               "model_calls": 0, "cost_units": 0.0,
               "hard_violations": hard_count}
    if metrics_override:
        metrics.update({k: v for k, v in metrics_override.items() if k in metrics})
    limits = threshold_limits()
    violations = []
    if metrics["calls"] > limits["max_calls"]:
        violations.append(f"调用次数超限：{metrics['calls']} > {limits['max_calls']}")
    if metrics["latency_ms"] > limits["max_latency_ms"]:
        violations.append(f"延迟超限：{metrics['latency_ms']}ms > {limits['max_latency_ms']}ms")
    if metrics["cost_units"] > limits["max_cost_units"]:
        violations.append(f"成本超限：{metrics['cost_units']} > {limits['max_cost_units']}")
    if metrics["hard_violations"] > limits["max_hard_violations"]:
        violations.append(f"安全阈值超限：审核层硬违规 {metrics['hard_violations']} 项 > "
                          f"{limits['max_hard_violations']}")
    reasons.extend(violations)
    thresholds = {"limits": limits, "metrics": metrics, "violations": violations,
                  "pass": not violations,
                  "note": "规则批改不调模型，cost_units 恒为 0；hard_violations 取自 auditor.review 的 "
                          "hard_count；metrics_override 仅供测试注入"}

    return {
        "accepted": not reasons,
        "reasons": reasons,
        "baseline": {k: base[k] for k in ("n", "correct", "accuracy", "kappa")},
        "candidate": {k: cand[k] for k in ("n", "correct", "accuracy", "kappa")},
        "gains": gains,
        "regressions": regressions,
        "target": target,
        "holdout": holdout,
        "thresholds": thresholds,
    }
