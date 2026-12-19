"""可进化策略：白名单参数 + 校验 + 动作应用。

只有这里列出的参数可以被自动改写；引用逐字、答案不泄漏等硬约束不在策略里，
任何候选都碰不到。未知键、越界值、非法同义词对一律抛 PolicyError。
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

CJK_PAIR = re.compile(r"^[\u4e00-\u9fff]{1,4}$")
NEG_CHARS = "不没未非无"

DEFAULT_POLICY = {
    "grader": {
        "synonyms_extra": [],       # [[学生用词, 标准用词], ...]
        "partial_min_ratio": 0.5,   # 简答要点命中的二元组覆盖阈值
        "clause_equivalents": [],   # [[学生分句, 参考分句], ...] 学生投诉后确认的整句等价
    }
}

# 白名单：键 → 约束
SCHEMA = {
    "grader.synonyms_extra": {"type": "pairs", "max_items": 20},
    "grader.partial_min_ratio": {"type": "number", "min": 0.30, "max": 0.70},
    "grader.clause_equivalents": {"type": "clauses", "max_items": 50, "min_len": 3, "max_len": 60},
}


class PolicyError(ValueError):
    pass


def _valid_pair(pair) -> bool:
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return False
    a, b = pair
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    if a == b or not CJK_PAIR.match(a) or not CJK_PAIR.match(b):
        return False
    if any(ch in NEG_CHARS for ch in a + b):
        return False
    return True


def _valid_clause_pair(pair) -> bool:
    """整句等价对：3~60 字、含汉字、互不相同、否定极性一致（防止把「会」学成「不会」）。"""
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return False
    a, b = pair
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    a, b = a.strip(), b.strip()
    if a == b or not (3 <= len(a) <= 60) or not (3 <= len(b) <= 60):
        return False
    if not (re.search(r"[\u4e00-\u9fff]", a) and re.search(r"[\u4e00-\u9fff]", b)):
        return False
    if any(ch in NEG_CHARS for ch in a) != any(ch in NEG_CHARS for ch in b):
        return False
    return True


def validate_policy(policy: dict) -> dict:
    """校验并返回规范化副本；不合法抛 PolicyError。"""
    if not isinstance(policy, dict):
        raise PolicyError("策略必须是对象")
    for top in policy:
        if top not in ("grader",):
            raise PolicyError(f"策略里不允许的段：{top}")
    g = policy.get("grader", {})
    if not isinstance(g, dict):
        raise PolicyError("grader 段必须是对象")
    for k in g:
        if f"grader.{k}" not in SCHEMA:
            raise PolicyError(f"不允许进化的参数：grader.{k}")

    pairs = g.get("synonyms_extra", [])
    if not isinstance(pairs, list) or len(pairs) > SCHEMA["grader.synonyms_extra"]["max_items"]:
        raise PolicyError("synonyms_extra 必须是不超过 20 项的列表")
    clean_pairs = []
    for p in pairs:
        if not _valid_pair(p):
            raise PolicyError(f"非法同义词对：{p!r}（须为 1~4 个汉字、互不相同、不含否定字）")
        item = [p[0], p[1]]
        if item not in clean_pairs:
            clean_pairs.append(item)

    ratio = g.get("partial_min_ratio", 0.5)
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        raise PolicyError("partial_min_ratio 必须是数字")
    lo, hi = SCHEMA["grader.partial_min_ratio"]["min"], SCHEMA["grader.partial_min_ratio"]["max"]
    if not (lo <= float(ratio) <= hi):
        raise PolicyError(f"partial_min_ratio 越界：{ratio} 不在 [{lo}, {hi}]")

    clauses = g.get("clause_equivalents", [])
    if not isinstance(clauses, list) or len(clauses) > SCHEMA["grader.clause_equivalents"]["max_items"]:
        raise PolicyError("clause_equivalents 必须是不超过 50 项的列表")
    clean_clauses = []
    for c in clauses:
        if not _valid_clause_pair(c):
            raise PolicyError(f"非法整句等价对：{c!r}（须为 3~60 字、含汉字、极性一致）")
        item = [c[0].strip(), c[1].strip()]
        if item not in clean_clauses:
            clean_clauses.append(item)

    return {"grader": {"synonyms_extra": clean_pairs, "partial_min_ratio": round(float(ratio), 3),
                       "clause_equivalents": clean_clauses}}


def default_policy() -> dict:
    return validate_policy(copy.deepcopy(DEFAULT_POLICY))


def _base_synonyms() -> tuple:
    try:
        from .. import offline_nlp as off
        return tuple(off._SHORT_SYNONYMS)
    except Exception:
        return ()


def apply_action(policy: dict, action: dict) -> dict:
    """按一条教训的动作生成候选策略（不修改入参）。"""
    new = copy.deepcopy(policy)
    kind = (action or {}).get("type")
    if kind == "add_synonym":
        pair = list(action.get("pair") or [])
        if not _valid_pair(pair):
            raise PolicyError(f"非法同义词对：{pair!r}")
        base = _base_synonyms()
        if tuple(pair) in base or [pair[0], pair[1]] in base:
            raise PolicyError(f"同义词对已存在：{pair}")
        extra = new["grader"].setdefault("synonyms_extra", [])
        if [pair[0], pair[1]] not in extra:
            extra.append([pair[0], pair[1]])
    elif kind == "add_clause_equiv":
        pair = list(action.get("pair") or [])
        if not _valid_clause_pair(pair):
            raise PolicyError(f"非法整句等价对：{pair!r}")
        item = [pair[0].strip(), pair[1].strip()]
        eq = new["grader"].setdefault("clause_equivalents", [])
        if item not in eq:
            eq.append(item)
    elif kind == "tune":
        name = action.get("name")
        if name != "grader.partial_min_ratio":
            raise PolicyError(f"不允许调这个参数：{name}")
        new["grader"]["partial_min_ratio"] = round(
            float(new["grader"].get("partial_min_ratio", 0.5)) + float(action.get("delta", 0)), 3)
    elif kind == "advice":
        raise PolicyError("这条教训只是建议，不能自动改策略")
    else:
        raise PolicyError(f"未知动作类型：{kind}")
    return validate_policy(new)


def state_path(base_dir=None) -> Path:
    d = Path(base_dir or os.environ.get("MULTIAGENT_EVOLUTION_DIR")
             or (Path(__file__).resolve().parents[2] / "data" / "evolution"))
    return d / "state.json"


def load_policy(base_dir=None) -> dict:
    """读取当前生效策略；文件不存在或损坏时回退默认策略（不抛异常）。"""
    try:
        p = state_path(base_dir)
        if p.is_file():
            state = json.loads(p.read_text(encoding="utf-8"))
            cur = str(state.get("current_version"))
            pol = (state.get("versions") or {}).get(cur)
            if pol:
                return validate_policy(pol)
    except Exception:
        pass
    return default_policy()
