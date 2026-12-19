"""第二评分器（对照用，不参与产品批改）：独立实现，用于 Golden Set 双评一致性。

与 `app/offline_nlp.py` 的规则批改器不共享代码：
- 客观题：归一化后精确匹配（选项字母允许 选A/答案A/全角/小写；判断用同义词表）
- 简答：分句 + LCS（最长公共子序列）覆盖率；命中分句数 / 总分句数 ≥ 0.7 判对、≥ 0.35 判部分对

只用于 `evals/calibrate_grading.py` 的对照口径，不修改产品代码。
"""
from __future__ import annotations

import re

_CLAUSE_SPLIT = re.compile(
    r"[，。；：,.;:!?！？\n]+|并且|同时|而且|(?<![合兼吞])并(?![列行非发购存重联排入])"
)
_SYNONYMS = (
    ("马上", "立刻"), ("立即", "立刻"), ("立马", "立刻"),
    ("显示在", "显示到"), ("展示", "显示"), ("呈现", "显示"),
    ("交还给", "交回给"), ("返回给", "交回给"),
    ("不对", "错"), ("不正确", "错"),
)
_TRUE = {"对", "正确", "是", "true", "t", "√", "对的", "正确的", "没错", "是的"}
_FALSE = {"错", "错误", "否", "false", "f", "×", "不对", "错的", "错误的", "不正确", "不正确的"}


def _norm(s: str) -> str:
    """小写 + 全角转半角 + 同义词归一 + 去标点空白。"""
    s = (s or "").translate(str.maketrans("０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ",
                                          "0123456789abcdefghijklmnopqrstuvwxyz")).lower()
    for a, b in _SYNONYMS:
        s = s.replace(a, b)
    return re.sub(r"[\s，。！？；：、,.!?;:\"'“”‘’（）()【】\[\]《》<>·…—\-_/]+", "", s)


def _clauses(ref: str) -> list[str]:
    out = []
    for seg in _CLAUSE_SPLIT.split(ref or ""):
        c = _norm(seg)
        if len(c) >= 3 and c not in out:
            out.append(c)
    return out


def _lcs(a: str, b: str) -> int:
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if ca == cb else max(prev[j], cur[j - 1]))
        prev = cur
    return prev[-1]


def _clause_coverage(clause: str, student: str) -> float:
    if not clause:
        return 0.0
    return _lcs(clause, student) / len(clause)


def _grade_short(ref: str, student: str) -> tuple[str, float]:
    clauses = _clauses(ref)
    stu = _norm(student)
    if not clauses or not stu:
        return "wrong", 0.0
    covered = sum(1 for c in clauses if _clause_coverage(c, stu) >= 0.55)
    ratio = covered / len(clauses)
    if ratio >= 0.7:
        return "correct", ratio
    if ratio >= 0.35:
        return "partial", ratio
    return "wrong", ratio


def _grade_choice(item: dict, raw: str) -> tuple[str, float]:
    options = [str(o) for o in (item.get("options") or [])]
    answer = str(item.get("answer") or "")
    r = _norm(raw)
    m = re.fullmatch(r"(?:选|答案|选项|我选|应该选)?([a-d])(?:选项)?", r)
    if m:
        idx = "abcd".index(m.group(1))
        if idx >= len(options):
            return "wrong", 0.0
        return ("correct", 1.0) if _norm(options[idx]) == _norm(answer) else ("wrong", 0.0)
    return ("correct", 1.0) if r and r == _norm(answer) else ("wrong", 0.0)


def grade(item: dict) -> dict:
    """返回 {"verdict": "correct|partial|wrong", "score": 0..1}。"""
    qtype = item.get("type")
    raw = (item.get("student_answer") or "").strip()
    answer = str(item.get("answer") or "")
    if not raw:
        return {"verdict": "wrong", "score": 0.0}
    if qtype == "choice":
        v, s = _grade_choice(item, raw)
        return {"verdict": v, "score": s}
    if qtype == "judge":
        r = _norm(raw)
        want = "对" if _norm(answer) in _TRUE else "错"
        got = "对" if r in _TRUE else ("错" if r in _FALSE else None)
        return {"verdict": "correct" if got == want else "wrong", "score": 1.0 if got == want else 0.0}
    if qtype == "cloze":
        ok = _norm(answer) in _norm(raw)
        return {"verdict": "correct" if ok else "wrong", "score": 1.0 if ok else 0.0}
    if qtype == "short":
        v, s = _grade_short(answer, raw)
        return {"verdict": v, "score": round(s, 2)}
    return {"verdict": "wrong", "score": 0.0}
