"""奖励模型：把一次交互的信号折算成 0~1 的奖励分。

五个维度（每个 0~1，没给的信号按中性 0.5 计并记入 missing）：
  correct   结果正确   0.35   批改/产出被金标或学生确认正确
  quality   质量门     0.25   引文逐字、无答案泄漏、结构合法
  feedback  学生反馈   0.20   学生点“有用”=1 / “没用/判错了”=0
  creation  创造采纳   0.10   新拆的知识点/新出的题被采纳的比例
  efficiency 效率      0.10   未降级、在预算内
硬违规（编造引文 / 答案泄漏 / 空产出）→ 奖励直接 0，且强制进入反思。
"""
from __future__ import annotations

WEIGHTS = {"correct": 0.35, "quality": 0.25, "feedback": 0.20, "creation": 0.10, "efficiency": 0.10}
DIMS = tuple(WEIGHTS)
NEUTRAL = 0.5
HARD_VIOLATIONS = {"fabricated_quote", "answer_leak", "empty_output"}
REFLECT_BELOW = 0.55


def compute_reward(signals: dict | None = None, violations: list | None = None) -> dict:
    signals = dict(signals or {})
    violations = [str(v) for v in (violations or []) if v]
    dims, missing = {}, []
    for d in DIMS:
        v = signals.get(d)
        if v is None:
            v, _ = NEUTRAL, missing.append(d)
        try:
            v = float(v)
        except (TypeError, ValueError):
            v, _ = NEUTRAL, missing.append(d)
        dims[d] = round(max(0.0, min(1.0, v)), 3)

    raw = sum(WEIGHTS[d] * dims[d] for d in DIMS)
    hard = [v for v in violations if v in HARD_VIOLATIONS]
    if hard:
        reward = 0.0
    elif violations:
        reward = raw * 0.5
    else:
        reward = raw
    reward = round(reward, 3)

    if reward >= 0.8:
        grade = "A"
    elif reward >= 0.6:
        grade = "B"
    elif reward >= 0.4:
        grade = "C"
    else:
        grade = "D"
    return {
        "reward": reward,
        "grade": grade,
        "dims": dims,
        "missing": missing,
        "violations": violations,
        "need_reflect": reward < REFLECT_BELOW or bool(violations),
    }
