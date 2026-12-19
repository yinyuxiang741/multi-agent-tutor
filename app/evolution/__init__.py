"""自我迭代引擎（奖励 → 反思 → 候选 → 评估门 → 晋升/回滚）。

模块分工：
  reward.py   奖励模型：把一次交互的信号折算成 0~1 的奖励分
  reflect.py  反思：低分/被投诉的交互 → 一条可执行的“教训”
  policy.py   可进化策略：白名单参数 + 校验 + 应用动作（硬约束不可改）
  gate.py     评估门：候选策略必须在 Golden Set 上零回退、且修好投诉题
  engine.py   编排：记录 episode、合并教训、跑一轮迭代、回滚
"""
from .engine import EvolutionEngine  # noqa: F401
