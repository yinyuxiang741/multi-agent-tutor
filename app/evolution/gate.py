"""评估门：候选策略只有在 Golden Set 与保留测试上“只升不降”才允许晋升。

接受条件（全部满足）：
  1. 投诉题（target_case）修好了：用候选策略重判，verdict 变成 correct；
  2. Golden Set 零回退：原来判对的题，候选策略下仍然判对；
  3. Golden Set 正确数不低于基线，且加权 κ ≥ 0.75；
  4. 没有目标题时，必须至少多对 1 题（没有提升就不改）；
  5. 传入 holdout_items 时，留出集零回退、正确数不降、κ ≥ 0.75。

**独立评测边界**：holdout_items 只在本评估门里被读取，反思模块（reflect.py）与
候选生成（policy.apply_action）都拿不到它——课程「不向改进模块开放的保留测试」。
"""
from __future__ import annotations

import json
from pathlib import Path

from .. import offline_nlp as off
from .policy import validate_policy

LEVEL = {"wrong": 0, "partial": 1, "correct": 2}
MIN_KAPPA = 0.75
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HOLDOUT = ROOT / "evals" / "grading_holdout.json"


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


def evaluate_policy(policy: dict, items: list[dict]) -> dict:
    policy = validate_policy(policy)
    gold_y, got_y, errors, correct_ids, wrong_ids = [], [], [], [], []
    for it in items:
        q = _question_of(it)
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
                       holdout_items: list[dict] | None = None) -> dict:
    candidate = validate_policy(candidate)
    base = evaluate_policy(baseline, items)
    cand = evaluate_policy(candidate, items)
    base_ok = set(base["correct_ids"])
    cand_ok = set(cand["correct_ids"])
    regressions = sorted(base_ok - cand_ok)
    gains = sorted(cand_ok - base_ok)

    target = None
    if target_case:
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
        hb = evaluate_policy(baseline, holdout_items)
        hc = evaluate_policy(candidate, holdout_items)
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

    return {
        "accepted": not reasons,
        "reasons": reasons,
        "baseline": {k: base[k] for k in ("n", "correct", "accuracy", "kappa")},
        "candidate": {k: cand[k] for k in ("n", "correct", "accuracy", "kappa")},
        "gains": gains,
        "regressions": regressions,
        "target": target,
        "holdout": holdout,
    }
