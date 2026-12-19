"""离线规则引擎：没有可用大模型时的确定性兜底。

它不是“假装的大模型”——所有知识点都从原文句子抽取、引文逐字可查，
题目/批改/规划全部由规则算出，输出里会明确标 degraded=True。
"""
from __future__ import annotations

import hashlib
import re

from .contracts import norm_ws

DEF_RE = re.compile(r"^(?P<term>[^，。；：:、]{2,24}?)(?:是指|指的是|称为|叫做|简称|是|指)(?P<body>.{6,})$")
COLON_RE = re.compile(r"^(?P<term>[^，。；：:、]{2,20}?)[：:](?P<body>.{6,})$")
FUNC_RE = re.compile(r"^(?P<term>[^，。；：:、]{2,24}?)(?:负责|用于|用来|表示|可以|根据|通过|把|将|用)(?P<body>.{6,})$")
LEAD_RE = re.compile(r"^(?:在[^，。]{1,18}?[中里时]|对于[^，。]{1,18}|如果|当|若)[，,]?")
CAUSAL = ("因为", "所以", "因此", "如果", "只要", "只有", "但是", "然而", "从而")

STOP_TERMS = {"例如", "比如", "首先", "其次", "最后", "总之", "因此", "所以", "但是", "而且", "我们", "它们", "这个", "那个", "其中", "另外"}


def _clean_candidate(seg: str) -> str:
    seg = re.sub(r"^#{1,6}\s*", "", seg.strip())
    seg = re.sub(r"^[-*•]\s*", "", seg)
    seg = re.sub(r"^\d+[.、)）]\s*", "", seg)
    return seg.strip()


def split_sentences(text: str) -> list[str]:
    """按行/句切分，只保留在原文里逐字能找到的句子。"""
    out, seen = [], set()
    for raw in text.split("\n"):
        p = _clean_candidate(raw)
        if not p:
            continue
        for seg in re.split(r"(?<=[。！？；!?;])", p):
            seg = seg.strip()
            if len(seg) < 8:
                continue
            cand = seg if seg in text else seg.rstrip("。！？；!?;")
            if len(cand) < 8 or cand in seen:
                continue
            if cand in text:
                seen.add(cand)
                out.append(cand)
    return out


def _match_term(sent: str):
    variants = [sent]
    stripped = LEAD_RE.sub("", sent, count=1).strip()
    if stripped and stripped != sent:
        variants.append(stripped)
    for text in variants:
        for rx in (DEF_RE, COLON_RE, FUNC_RE):
            m = rx.match(text)
            if not m:
                continue
            term = m.group("term").strip("“”\"'《》【】（）() ")
            body = m.group("body").strip()
            if len(term) < 2 or term in STOP_TERMS or len(body) < 4:
                continue
            if re.fullmatch(r"[\d.\s%]+", term):
                continue
            return term
    return None


def _difficulty(statement: str) -> int:
    d = 1
    if len(statement) > 36 or any(w in statement for w in CAUSAL):
        d = 2
    if len(statement) > 80:
        d = 3
    return d


def extract_kps(text: str, max_kps: int = 10) -> list[dict]:
    """从资料里抽知识点：优先“X 是/指/负责…”的定义句，其余句子兜底。"""
    sents = split_sentences(text)
    scored = []
    for i, s in enumerate(sents):
        term = _match_term(s)
        score = 0
        if term:
            score += 10
        if any(w in s for w in ("是指", "指的是", "称为", "叫做", "定义", "负责", "表示", "等于")):
            score += 4
        if 10 <= len(s) <= 120:
            score += 2
        if len(s) > 200:
            score -= 3
        if not re.search(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}", s):
            continue
        if s.endswith(("？", "?", "！", "!")):
            score -= 1
        scored.append((score, i, s, term))
    scored.sort(key=lambda x: (-x[0], x[1]))

    picked, seen_title = [], set()
    for score, i, s, term in scored:
        if len(picked) >= max_kps:
            break
        if term:
            title = term
        else:
            m = re.search(r"[A-Za-z_][A-Za-z0-9_]{1,}", s)
            title = m.group(0) if m else re.split(r"[，。；：]", s)[0][:10]
        title = title.strip("“”\"' ")
        if len(title) < 2 or title in seen_title:
            continue
        if any(title in t or t in title for t in seen_title):
            continue
        seen_title.add(title)
        picked.append({"idx": i, "title": title, "statement": s, "quote": s, "difficulty": _difficulty(s)})
    picked.sort(key=lambda x: x["idx"])

    kps = []
    for n, p in enumerate(picked, 1):
        prereq = [q["title"] for q in picked[: n - 1] if q["title"] in p["statement"] and q["title"] != p["title"]]
        kps.append({
            "title": p["title"], "statement": p["statement"], "quote": p["quote"],
            "difficulty": p["difficulty"], "prerequisites": prereq[:3],
        })
    return kps


def _rng_order(items: list, seed: str) -> list:
    def key(x):
        return hashlib.md5((seed + str(x)).encode("utf-8")).hexdigest()
    return sorted(items, key=key)


def _negate(statement: str) -> str | None:
    for a, b in (("是指", "不是指"), ("指的是", "不是指"), ("负责", "不负责"), ("可以", "不可以"), ("能够", "不能够"), ("是", "不是")):
        if a in statement:
            return statement.replace(a, b, 1)
    return None


def make_questions(kp: dict, index: int, all_titles: list[str]) -> list[dict]:
    """给一个知识点出 1 道挖空题 + 1 道定向题（简答/选择/判断轮换）。"""
    title, statement, quote = kp["title"], kp["statement"], kp["quote"]
    out = []

    # 1) 挖空题：把知识点关键词挖掉
    if title in statement:
        stem = statement.replace(title, "____", 1)
    else:
        stem = statement.replace(title[:2], "____", 1) if title[:2] in statement else statement + "（____）"
    out.append({
        "type": "cloze", "stem": stem, "options": [], "answer": title,
        "explanation": f"原文：{quote}", "difficulty": kp.get("difficulty", 2),
    })

    # 2) 定向题
    kind = ("short", "choice", "judge")[index % 3]
    if kind == "short":
        out.append({
            "type": "short",
            "stem": f"请用自己的话说说「{title}」是什么意思（可以回看资料里的原句）。",
            "options": [], "answer": statement,
            "explanation": f"参考答案：{statement}",
            "difficulty": kp.get("difficulty", 2),
        })
    elif kind == "choice":
        others = [t for t in all_titles if t != title][:2]
        distractors = []
        for t in others:
            if title + " " in statement:
                distractors.append(statement.replace(title + " ", t, 1))
            elif title in statement:
                distractors.append(statement.replace(title, t, 1))
            else:
                distractors.append(f"{t}：{statement}")
        distractors.append(f"资料里没有提到「{title}」")
        options = _rng_order([statement] + distractors, title + "choice")
        out.append({
            "type": "choice",
            "stem": f"关于「{title}」，下列哪一项最符合资料原意？",
            "options": options, "answer": statement,
            "explanation": f"原文：{quote}",
            "difficulty": kp.get("difficulty", 2),
        })
    else:
        neg = _negate(statement) if index % 2 == 1 else None
        if neg:
            out.append({
                "type": "judge", "stem": f"判断正误：{neg}", "options": [], "answer": "错",
                "explanation": f"这句话把原文说反了。原文：{quote}",
                "difficulty": kp.get("difficulty", 2),
            })
        else:
            out.append({
                "type": "judge", "stem": f"判断正误：{statement}", "options": [], "answer": "对",
                "explanation": f"与原文一致：{quote}",
                "difficulty": kp.get("difficulty", 2),
            })
    return out


# ---------- 批改 ----------

_PUNCT = re.compile(r"[\s，。！？；：、,.!?;:\"'“”‘’（）()【】\[\]《》<>·…—\-_/]+")


def _norm(s: str) -> str:
    # 先做全角→半角，再 lower（否则全角大写先变成全角小写，不在转换表里）
    s = (s or "").translate(_FULLWIDTH).lower()
    return _PUNCT.sub("", s)


JUDGE_TRUE = {"对", "正确", "是", "true", "t", "√", "对的", "正确的", "没错", "是的"}
JUDGE_FALSE = {"错", "错误", "否", "false", "f", "×", "不对", "错的", "错误的", "不正确", "不正确的"}


# 常见同义改写归一（只用于离线简答批改，不做语义理解；不改写原句本身）
_SHORT_SYNONYMS = (
    ("马上", "立刻"), ("立即", "立刻"), ("立马", "立刻"),
    ("显示在", "显示到"), ("展示", "显示"), ("呈现", "显示"),
    ("交还给", "交回给"), ("返回给", "交回给"), ("送回", "交回"),
    ("停止", "结束"), ("修改", "改变"), ("改动", "改变"),
)
_NEG_CHARS = "不没未非无"
_CLAUSE_SPLIT = re.compile(
    r"[，。；：,.;:!?！？\n]+|并且|同时|而且|(?<![合兼吞])并(?![列行非发购存重联排入])"
)
_FULLWIDTH = str.maketrans("０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ",
                           "0123456789abcdefghijklmnopqrstuvwxyz")


def _norm_short(s: str) -> str:
    s = (s or "").lower().translate(_FULLWIDTH)
    for a, b in _SHORT_SYNONYMS:
        s = s.replace(a, b)
    return _PUNCT.sub("", s)


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _split_clauses(text: str) -> list[str]:
    out: list[str] = []
    for seg in _CLAUSE_SPLIT.split(text or ""):
        c = _norm_short(seg)
        if len(c) >= 3 and c not in out:
            out.append(c)
    return out


def _has_neg(s: str) -> bool:
    return any(ch in s for ch in _NEG_CHARS)


def short_answer_coverage(reference: str, student: str) -> tuple[float, int, int, list[str]]:
    """简答分句覆盖度：返回 (覆盖比例, 命中分句数, 总分句数, 未命中分句列表)。

    把参考答案和学生答案都按标点/并列连词拆成要点分句；对每个参考分句找
    覆盖度最高的学生分句，二元组重合度 ≥ 0.5 且否定极性一致（两边都有/都没有
    否定词）记为命中。命中数 == 总分句数判对，命中 ≥1 判部分对。
    """
    ref_clauses = _split_clauses(reference)
    stu_clauses = _split_clauses(student)
    if not ref_clauses:
        stu = _norm_short(student)
        ok = bool(stu) and stu in _norm_short(reference)
        return (1.0 if ok else 0.0), (1 if ok else 0), 1, ([] if ok else [_norm_short(reference)])
    if not stu_clauses:
        return 0.0, 0, len(ref_clauses), list(ref_clauses)
    stu_bgs = [_bigrams(s) for s in stu_clauses]
    hit, missed = 0, []
    for c in ref_clauses:
        cb = _bigrams(c)
        # 参与匹配的学生分句：与参考分句至少共享 2 个二元组且覆盖 ≥25%（避免别的分句的「不」误伤）
        contrib = [i for i, sb in enumerate(stu_bgs)
                   if len(cb & sb) >= 2 and len(cb & sb) / len(cb) >= 0.25]
        union = set().union(*(stu_bgs[i] for i in contrib)) if contrib else set()
        cov = len(cb & union) / len(cb) if cb else 0.0
        # 极性检查：参考分句有/无否定词，参与匹配的学生分句也必须一致
        # （防「会改变」顶替「不会改变」、防「不会显示」顶替「负责显示」）
        same_polarity = _has_neg(c) == any(_has_neg(stu_clauses[i]) for i in contrib)
        if cov >= 0.5 and same_polarity:
            hit += 1
        else:
            missed.append(c)
    return hit / len(ref_clauses), hit, len(ref_clauses), missed


def _negated_answer(raw_norm: str, ans_norm: str) -> bool:
    """答案在作答里只以否定形式出现（如「不是 print」）→ True（按答错处理）。"""
    idx = raw_norm.find(ans_norm)
    seen = False
    while idx >= 0:
        seen = True
        prefix = raw_norm[max(0, idx - 4):idx]
        if not any(prefix.endswith(x) for x in ("不是", "并非", "非", "not", "no", "没有", "不")):
            return False
        idx = raw_norm.find(ans_norm, idx + 1)
    return seen


def keywords_of(answer: str) -> list[str]:
    parts = [p for p in re.split(r"[，。！？；：、,.!?;:\s（）()]+", answer) if p]
    kws = []
    for p in parts:
        p = p.strip()
        if len(p) >= 2 and p not in STOP_TERMS:
            kws.append(p)
        # 长句再切成 2-4 字词块，便于部分命中
        if len(p) > 6:
            for i in range(0, len(p) - 1, 3):
                seg = p[i:i + 3]
                if len(seg) >= 2:
                    kws.append(seg)
    uniq = []
    for k in kws:
        if k not in uniq:
            uniq.append(k)
    return uniq[:12]


def grade_answer(question: dict, student_answer: str) -> dict:
    """规则批改：挖空/选择/判断精确比对，简答按要点覆盖率给分。"""
    raw = (student_answer or "").strip()
    qtype = question["type"]
    answer = question["answer"]
    if not raw:
        return {"verdict": "wrong", "score": 0.0, "error_type": "未作答",
                "feedback": "还没有作答。先回看原文找线索，再写一个答案试试。",
                "next_hint": f"提示：回看这句原文——{question.get('quote', '')[:60]}"}

    if qtype == "cloze":
        raw_n, ans_n = _norm(raw), _norm(answer)
        if ans_n.isascii() and ans_n.isalnum():
            # 英文/数字答案按词边界匹配：防 "def" 命中 "define"、"100" 命中 "1000"
            hit = re.search(rf"(?<![a-z0-9_]){re.escape(ans_n)}(?![a-z0-9_])", raw_n) is not None
        else:
            hit = ans_n in raw_n
        ok = hit and not _negated_answer(raw_n, ans_n)
        if ok:
            return {"verdict": "correct", "score": 1.0, "error_type": None,
                    "feedback": f"答对了！{question.get('explanation', '')}",
                    "next_hint": "这个空已经掌握，换下一题试试。"}
        return {"verdict": "wrong", "score": 0.0, "error_type": "概念混淆",
                "feedback": f"还不对，正确答案是「{answer}」。{question.get('explanation', '')}",
                "next_hint": f"回看原文这句：{question.get('quote', '')[:70]}，再填一次。"}

    if qtype == "judge":
        v = _norm(raw)
        want = "对" if _norm(answer) in {"对", "正确"} else "错"
        got = "对" if v in JUDGE_TRUE else ("错" if v in JUDGE_FALSE else None)
        if got is None:
            # 容忍「这句话是错的」「我觉得是对的」这类完整句作答
            if ("错" in v and "不错" not in v) or "不对" in v or "不正确" in v or "false" in v:
                got = "错"
            elif ("对" in v and "不对" not in v) or "正确" in v or "true" in v:
                got = "对"
        if got == want:
            return {"verdict": "correct", "score": 1.0, "error_type": None,
                    "feedback": f"判断正确！{question.get('explanation', '')}",
                    "next_hint": "很好，去挑战下一个知识点。"}
        return {"verdict": "wrong", "score": 0.0, "error_type": "细节混淆",
                "feedback": f"判断错了，这道题应该是「{want}」。{question.get('explanation', '')}",
                "next_hint": "把原句再读一遍，注意其中的关键词有没有被改掉。"}

    if qtype == "choice":
        opts = question.get("options", [])
        idx = None
        # 允许「选A」「答案是 A」「全角Ａ」「a.」等常见写法
        m = re.fullmatch(r"(?:答案是|答案为|我选|应该选|应选|选|答案|选项)?([a-d])(?:选项)?", _norm(raw))
        if m:
            idx = "abcd".index(m.group(1))
        if idx is not None and 0 <= idx < len(opts):
            chosen = opts[idx]
        else:
            chosen = next((o for o in opts if _norm(o) == _norm(raw)), raw)
        if _norm(chosen) == _norm(answer):
            return {"verdict": "correct", "score": 1.0, "error_type": None,
                    "feedback": f"选对了！{question.get('explanation', '')}",
                    "next_hint": "掌握得不错，继续下一题。"}
        return {"verdict": "wrong", "score": 0.0, "error_type": "概念混淆",
                "feedback": f"选错了，正确选项是「{answer}」。{question.get('explanation', '')}",
                "next_hint": "回看原文原句，再对比一下你选的那项哪里不对。"}

    # short：按分句覆盖度（命中全部分句=对；命中至少一个=部分对；否则错）
    ratio, hit, total, missed = short_answer_coverage(answer, raw)
    if hit == total:
        return {"verdict": "correct", "score": 1.0, "error_type": None,
                "feedback": f"意思答对了！{question.get('explanation', '')}",
                "next_hint": "可以试试更难的那道题。"}
    if hit >= 1:
        missing_txt = "、".join(c[:20] for c in missed[:3])
        return {"verdict": "partial", "score": round(ratio, 2), "error_type": "要点缺失",
                "feedback": f"答对了一部分，还缺这些要点：{missing_txt}。{question.get('explanation', '')}",
                "next_hint": f"回看原文：{question.get('quote', '')[:70]}"}
    return {"verdict": "wrong", "score": 0.0, "error_type": "概念混淆",
            "feedback": f"和原文意思差得比较多。参考答案：{answer}",
            "next_hint": f"先读原文这句：{question.get('quote', '')[:70]}，然后用自己的话再说一遍。"}


# ---------- 规划 / 讲解 ----------

def plan_steps(kps: list[dict], mastery: dict) -> list[dict]:
    """按掌握度排序：没做过的先做，做错的优先复习，掌握好的放最后。"""
    def key(kp):
        m = mastery.get(kp["id"], {})
        attempts = m.get("attempts", 0)
        rate = m.get("mastery", None)
        if attempts == 0:
            return (1, kp["difficulty"], kp["idx"])
        return (0 if rate is not None and rate < 0.7 else 2, rate if rate is not None else 0, kp["difficulty"])

    steps = []
    for n, kp in enumerate(sorted(kps, key=key), 1):
        m = mastery.get(kp["id"], {})
        attempts = m.get("attempts", 0)
        rate = m.get("mastery")
        if attempts == 0:
            reason = "还没练过，先做一题摸底"
            action = "做这个知识点的挖空题和定向题"
        elif rate is not None and rate < 0.7:
            reason = f"正确率 {int(round(rate * 100))}%，需要回炉"
            action = "重读原文引句，再做一遍错题"
        else:
            reason = f"正确率 {int(round((rate or 0) * 100))}%，已经比较稳"
            action = "快速复习，或挑战更高难度的知识点"
        steps.append({
            "order": n, "kp_id": kp["id"], "title": kp["title"],
            "mastery": rate, "attempts": attempts, "priority": reason, "action": action,
        })
    return steps


def explain_kp(kp: dict, others: list[dict]) -> str:
    """离线讲解：把原文依据 + 一句话重点 + 易混提醒拼起来。"""
    lines = [
        f"【这个点讲什么】{kp['statement']}",
        f"【原文依据】{kp['quote']}",
    ]
    related = [o["title"] for o in others if o["id"] != kp["id"] and (o["title"] in kp["statement"] or kp["title"] in o["statement"])]
    if related:
        lines.append(f"【容易混在一起的点】{'、'.join(related[:3])}——它们出现在同一句话里，注意各自负责什么。")
    if kp.get("prerequisites"):
        lines.append(f"【先学会这些更好懂】{'、'.join(kp['prerequisites'])}")
    lines.append("【怎么记】把原句遮住关键词，自己填一次；能填对，就是真记住了。")
    return "\n".join(lines)
