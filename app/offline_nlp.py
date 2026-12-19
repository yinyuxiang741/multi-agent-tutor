"""离线规则引擎：没有可用大模型时的确定性兜底。

它不是“假装的大模型”——所有知识点都从原文句子抽取、引文逐字可查，
题目/批改/规划全部由规则算出，输出里会明确标 degraded=True。
"""
from __future__ import annotations

import hashlib
import re

from .contracts import norm_ws

DEF_RE = re.compile(r"^(?P<term>[^，。；：:、\s][^，。；：:、]{1,23}?)(?:是指|指的是|是|指)(?P<body>.{4,})$")
COLON_RE = re.compile(r"^(?P<term>[^，。；：:、\s][^，。；：:、]{1,19}?)[：:](?P<body>.{4,})$")
FUNC_RE = re.compile(r"^(?P<term>[^，。；：:、\s][^，。；：:、]{1,23}?)(?:负责|用于|用来|表示|可以|根据|通过|把|将|用)(?P<body>.{4,})$")
SUBJ_RE = re.compile(r"^(?P<term>[\u4e00-\u9fffA-Za-z_][^，。；：:、]{1,13}?)(?:是指|指的是|可以|不能|会|能|用于|负责|用来|包括|包含|分为|表示|根据|通过|需要|必须|适合|依赖|调用|返回|具有|是|指)(?P<body>.{4,})$")
NAMED_RE = re.compile(r"^(?P<desc>.{4,60}?)(?:称为|叫做|简称|记作|称作|统称)(?P<term>[^，。；：:、．.；;\s]{2,12})")
LEAD_RE = re.compile(r"^(?:在[^，。]{1,18}?[中里时]|对于[^，。]{1,18}|如果|当|若)[，,]?")
CAUSAL = ("因为", "所以", "因此", "如果", "只要", "只有", "但是", "然而", "从而")

STOP_TERMS = {
    "例如", "比如", "譬如", "首先", "其次", "最后", "总之", "综上", "因此", "所以", "但是", "然而", "而且", "于是", "从而",
    "我们", "你们", "他们", "它们", "这个", "那个", "这些", "那些", "其中", "另外", "通常", "一般", "最常", "有的", "还有",
    "这时", "此时", "可见", "显然", "事实上", "实际上", "换言之", "也就是说", "既不", "既", "则是", "是将", "就",
    "作用", "含义", "说明", "定义", "解释", "备注", "示例", "例子", "概念", "内容", "描述", "名称", "术语", "关键字",
    "方法", "问题", "答案", "注意", "性质", "特点", "结构", "关系", "条件", "图形", "结论", "小结", "总结", "思考", "讨论", "作业", "习题", "练习",
    "定理", "公式", "推论", "命题", "引理", "证明", "解", "例",
}
_BAD_TERM_PARTS = (
    "没有", "如果", "因为", "所以", "但是", "而且", "并且", "或者", "就是", "还是", "不是", "可以", "需要", "应该", "必须",
    "执行", "进行", "使用", "采用", "通过", "根据", "我们", "你们", "他们", "它们", "这个", "那个", "这些", "那些", "其中", "一个", "一种",
    "都是", "也是", "都", "有的", "有些", "所有", "一切", "任何", "读作", "本系列",
    "介绍", "讨论", "给出", "研究", "掌握", "了解", "理解", "例如", "比如", "举例",
)
_BAD_TERM_CHARS = set("，。；：、？！,.;:?!()（）[]【】|/\\=<>≤≥±“”\"'《》〈〉")
_TABLE_HEADERS = {"作用", "含义", "说明", "定义", "解释", "备注", "示例", "例子", "概念", "内容", "描述", "名称", "术语", "关键字", "值", "类型"}
_TERM_TAIL_RE = re.compile(r"的(?:图形|定义|概念|性质|公式|定理|方法|作用|特点|意义|关系|条件|类型|结构|名称|表达式|法则|结论)$")
_GARBAGE_TOKEN = re.compile(r"/[A-Za-z0-9]{1,4}\b")


def _clean_candidate(seg: str) -> str:
    seg = re.sub(r"^#{1,6}\s*", "", seg.strip())
    seg = re.sub(r"^[-*•]\s*", "", seg)
    seg = re.sub(r"^\d+[.、)）]\s*", "", seg)
    return seg.strip()


def _is_noise(s: str) -> bool:
    """过滤公式/乱码/表格头/纯数字这类不能当知识点的句子。"""
    if len(s) < 8 or len(s) > 400:
        return True
    if s.startswith(("【工作表", "【第")):
        return True
    if len(_GARBAGE_TOKEN.findall(s)) >= 3:
        return True
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ue000-\uf8ff\ufffd]", s):
        return True
    if re.search(r"\d+\.\d+.*\d+\.\d+", s):
        return True  # 目录行：「3.3 Taylor公式…3.4函数单调性的判别法」
    cjk = len(re.findall(r"[\u4e00-\u9fff]", s))
    if cjk < 4 and not re.search(r"[A-Za-z_][A-Za-z0-9_]{3,}", s):
        return True
    return False


def split_sentences(text: str) -> list[str]:
    """按行/句切分，只保留在原文里逐字能找到的句子。"""
    out, seen = [], set()
    for raw in text.split("\n"):
        p = _clean_candidate(raw)
        if not p:
            continue
        if p.startswith(("【工作表", "【第")):
            continue
        if len(_GARBAGE_TOKEN.findall(p)) >= 3:
            continue
        for seg in re.split(r"(?<=[。！？；!?;．])", p):
            seg = seg.strip()
            if len(seg) < 8:
                continue
            cand = seg if seg in text else seg.rstrip("。！？；!?;．")
            if len(cand) < 8 or cand in seen:
                continue
            if cand in text:
                seen.add(cand)
                out.append(cand)
    return out


def _valid_term(raw: str) -> str | None:
    """把候选词收紧成「像概念名的词」：过滤公式、乱码、虚词开头、表头词等。"""
    t = (raw or "").strip("“”\"'《》【】（）() \u3000．.")
    t = re.sub(r"\s+", " ", t)
    if not (2 <= len(t) <= 20):
        return None
    if t in STOP_TERMS:
        return None
    if any(ch in _BAD_TERM_CHARS for ch in t):
        return None
    if any(p in t for p in _BAD_TERM_PARTS):
        return None
    if re.search(r"\d", t):
        return None  # x2、f1、100 这类数字/公式噪声
    if t[0] in "的了和与及或在对于把将被让使从到向如果当若但因所而且并它这那其该此我你他她既很更还也都就才只又再则即故之读为":
        return None
    if t[-1] in "的地得了着过吗呢吧啊":
        return None
    if t[-1] in "里中上下时后前内外" and len(t) >= 3:
        return None
    # 纯 ASCII：只收代码标识符（print / return / def）或「标识符 + 中文词」（return 语句 / for 循环）
    if re.fullmatch(r"[A-Za-z0-9_ .]+", t):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?: [\u4e00-\u9fff]{1,4})?", t):
            return None
        if len(t.replace(" ", "")) < 2:
            return None
        if t.isupper() and len(t) <= 5:
            return None  # ACB / AUB 这类多半是 OCR 认错的数学符号
        return t
    cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
    if cjk < 2:
        return None
    t = _TERM_TAIL_RE.sub("", t)
    if len(t) < 2 or t in STOP_TERMS:
        return None
    return t


def _table_row(s: str):
    """「A | B」表格行 → (A, B)；表头行返回 None。"""
    if " | " not in s:
        return None
    cols = [c.strip() for c in s.split(" | ")]
    if len(cols) < 2 or not cols[0]:
        return None
    head, rest = cols[0], "；".join(c for c in cols[1:] if c)
    if not rest or rest in _TABLE_HEADERS or head in _TABLE_HEADERS:
        return None
    return head, rest


def _match_term(sent: str):
    variants = [sent]
    stripped = LEAD_RE.sub("", sent, count=1).strip()
    if stripped and stripped != sent:
        variants.append(stripped)
    for text in variants:
        # 「X 称为 Y」这种句子，概念名在「称为」后面（如「含有有限个元素的集合称为有限集」→ 有限集）
        m = NAMED_RE.match(text)
        if m:
            term = _valid_term(m.group("term"))
            if term and len(m.group("desc").strip()) >= 4:
                return term, text[m.end():].strip() or text
        for rx in (DEF_RE, COLON_RE, FUNC_RE, SUBJ_RE):
            m = rx.match(text)
            if not m:
                continue
            term = _valid_term(m.group("term"))
            body = m.group("body").strip()
            if not term or len(body) < 4:
                continue
            if rx is COLON_RE and len(body) < 12 and not re.search(
                    r"是|指|负责|用于|用来|表示|可以|根据|通过|把|将|用|会|能|包括|分为|等于|称为|叫做|需要|必须|有|没有", body):
                continue  # 「Python 基础：函数与返回值」这种标题行，不当知识点
            return term, body
    return None, None


def _clauses(s: str) -> list[str]:
    out: list[str] = []
    for seg in re.split(r"[，,]", s):
        seg = seg.strip()
        if len(seg) >= 8 and seg not in out:
            out.append(seg)
    return out


def _difficulty(statement: str) -> int:
    d = 1
    if len(statement) > 36 or any(w in statement for w in CAUSAL):
        d = 2
    if len(statement) > 80:
        d = 3
    return d


def extract_kps(text: str, max_kps: int = 40) -> list[dict]:
    """从资料里抽知识点。

    来源优先级：定义/功能句（X 是/指/负责/用于…）> 表格行（X | 说明）> 长句里的分句。
    标题必须是像样的概念名（过滤公式、乱码、表头词）；quote 逐字取自原文；
    prerequisites 记录「这个点的句子里提到了哪些更早出现的知识点」，形成先后关系。
    """
    sents = split_sentences(text)
    cands: list[dict] = []

    def add(order, s_idx, title, statement, quote, score):
        if any(c["order"] == order for c in cands):
            return
        cands.append({"order": order, "idx": s_idx, "title": title, "statement": statement,
                      "quote": quote, "score": score})

    for i, s in enumerate(sents):
        if _is_noise(s):
            continue
        row = _table_row(s)
        if row:
            head, rest = row
            term = _valid_term(head)
            if term:
                sep = " " if (term.isascii() and not rest.startswith(" ")) else ""
                if rest.startswith(("负责", "用于", "用来", "可以", "能", "会", "是", "指", "包括", "分为",
                                    "表示", "根据", "通过", "把", "将", "需要", "必须", "适合", "依赖", "调用", "返回", "用")):
                    stmt = f"{term}{sep}{rest}"
                else:
                    stmt = f"{term}：{rest}"
                add((i, 0), i, term, stmt, s, 9)
            continue
        term, body = _match_term(s)
        if term:
            score = 10
            if any(w in s for w in ("是指", "指的是", "称为", "叫做", "定义", "负责", "表示", "等于", "包括", "分为")):
                score += 4
            if 10 <= len(s) <= 120:
                score += 2
            if len(s) > 200:
                score -= 3
            if s.endswith(("？", "?", "！", "!")):
                score -= 1
            add((i, 0), i, term, s, s, score)
        # 长句里的分句也试着抽：如「变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。」
        for j, clause in enumerate(_clauses(s), 1):
            cterm, cbody = _match_term(clause)
            if not cterm or (term and (cterm == term or cterm.startswith(term))):
                continue
            add((i, j), i, cterm, clause, clause, 7)

    if not cands:
        return []
    cands.sort(key=lambda x: (-x["score"], x["order"]))
    picked: list[dict] = []
    seen: set[str] = set()
    limit = max_kps or 40
    for c in cands:
        key = re.sub(r"\s+", "", c["title"]).lower()
        if key in seen:
            continue
        seen.add(key)
        picked.append(c)
        if len(picked) >= limit:
            break
    picked.sort(key=lambda x: x["order"])

    kps: list[dict] = []
    for n, p in enumerate(picked):
        prereq: list[str] = []
        for q in picked[:n]:
            qt = q["title"]
            if qt == p["title"] or qt in prereq:
                continue
            if qt in p["statement"] or qt in p["quote"] or qt in p["title"]:
                prereq.append(qt)
        kps.append({
            "title": p["title"], "statement": p["statement"], "quote": p["quote"],
            "difficulty": _difficulty(p["statement"]), "prerequisites": prereq[:4],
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


_DEF_CONNECTIVES = ("是指", "指的是", "称为", "叫做", "简称", "是", "指")


def _definition_body(statement: str, title: str) -> str | None:
    """取出一句话里对概念的说明文字，用于概念辨认题。

    两种常见句式：
    - 「概念名 + 是/指…」→ 返回后面的说明（变量是给数据起的名字 → 给数据起的名字）
    - 「…说明… + 称为/叫做 + 概念名」→ 返回前面的说明（含有有限个元素的集合称为有限集 → 含有有限个元素的集合）
    """
    s = statement.strip()
    if s.startswith(title):
        rest = s[len(title):].lstrip(" ：:，,")
        for conn in _DEF_CONNECTIVES:
            if rest.startswith(conn) and len(rest) > len(conn) + 3:
                rest = rest[len(conn):].lstrip(" ：:，,")
                break
        rest = rest.strip("。；;．. ")
        return rest if len(rest) >= 4 else None
    m = re.match(r"^(?P<desc>.{4,60}?)(?:称为|叫做|简称|记作|称作|统称)" + re.escape(title) + r"(?:[，。；;．.]|$)", s)
    if m:
        desc = m.group("desc").strip("，,；;：: ")
        return desc if len(desc) >= 4 else None
    return None


def _shorten(text: str, limit: int = 42) -> str:
    t = (text or "").strip("。；; ")
    if len(t) <= limit:
        return t
    cut = t[:limit]
    for sep in ("，", ",", "；", ";"):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            return cut[:idx] + "…"
    return cut + "…"


def _pick_others(title: str, statement: str, all_titles: list[str], n: int = 3) -> list[str]:
    """挑干扰项：排除和正确答案有包含关系、或已经出现在题干里的词，免得一题多解；
    优先挑短的中文概念名（2-8 字），读起来更像正经选项。"""
    cands = []
    for t in all_titles:
        if not t or t == title or t in cands:
            continue
        if t in title or title in t or t in statement:
            continue
        if re.search(r"[A-Za-z]", t):
            rank = 1
        elif 2 <= len(t) <= 8:
            rank = 0
        else:
            rank = 2
        cands.append((rank, t))
    cands.sort(key=lambda x: x[0])
    return [t for _, t in cands[:n]]


def make_questions(kp: dict, index: int, all_titles: list[str]) -> list[dict]:
    """给一个知识点出 1 道挖空题 + 1 道定向题（简答/选择/判断轮换）。"""
    title, statement, quote = kp["title"], kp["statement"], kp["quote"]
    diff = kp.get("difficulty", 2)
    others = _pick_others(title, statement, all_titles, 3)
    out = []

    # 1) 挖空题：把概念名从原句里挖掉
    answer = title
    if title in statement:
        src = statement
        if statement.count(title) > 1:
            # 原句里出现两次以上（如「变量是…存进左边的变量」）→ 只留第一小句，避免后面把答案露出来
            first = statement.find(title)
            cut = len(statement)
            for sep in ("，", ",", "；", ";"):
                j = statement.find(sep, first + len(title))
                if j != -1:
                    cut = min(cut, j)
            if cut < len(statement):
                src = statement[:cut]
        if src.count(title) == 1:
            stem = src.replace(title + " ", "____ ", 1) if (title + " ") in src else src.replace(title, "____", 1)
        else:
            stem = src.replace(title, "____")
    else:
        m = re.search(r"[A-Za-z_][A-Za-z0-9_]{1,}", statement)
        if m:
            stem = statement.replace(m.group(0), "____", 1)
            answer = m.group(0)
        else:
            stem = statement + "（____）"
    out.append({
        "type": "cloze", "stem": stem, "options": [], "answer": answer,
        "explanation": f"原文：{quote}", "difficulty": diff,
    })

    # 2) 定向题：按知识点序号轮换 简答 / 选择 / 判断
    kind = ("short", "choice", "judge")[index % 3]
    if kind == "short":
        out.append({
            "type": "short",
            "stem": f"用自己的话说说：「{title}」是什么？",
            "options": [], "answer": statement,
            "explanation": f"参考答案：{statement}",
            "difficulty": diff,
        })
    elif kind == "choice":
        body = _definition_body(statement, title)
        if body and title in body:
            # 说明里又出现了答案词（如「循环用于…，for 循环适合…」）→ 只取第一个分句，避免泄题
            body = re.split(r"[，,；;]", body)[0]
        if body and title not in body:
            # 概念辨认题：给一句说明，选对应概念（选项短、好读）
            stem = f"资料里说「{_shorten(body, 48)}」——这说的是下面哪个概念？"
            options = [title] + others
            if len(options) < 2:
                options = [title, "以上都不对"]
            options = _rng_order(options, title + "choice")
            answer = title
        else:
            # 兜底：给概念，选正确描述（选项截短，干扰项用换词或说反）
            correct = _shorten(statement, 48)
            distractors: list[str] = []
            for t in others[:2]:
                if title in statement:
                    cand = _shorten(statement.replace(title, t, 1), 48)
                elif t in statement:
                    cand = _shorten(statement.replace(t, title, 1), 48)
                else:
                    continue
                if cand != correct and cand not in distractors:
                    distractors.append(cand)
            neg = _negate(statement)
            if neg and len(distractors) < 2:
                cand = _shorten(neg, 48)
                if cand != correct and cand not in distractors:
                    distractors.append(cand)
            if not distractors:
                distractors = ["资料里没有提到这个说法"]
            options = _rng_order([correct] + distractors[:2], title + "choice")
            stem = f"关于「{title}」，下面哪一项和资料说的一致？"
            answer = correct
        out.append({
            "type": "choice", "stem": stem, "options": options, "answer": answer,
            "explanation": f"原文：{quote}", "difficulty": diff,
        })
    else:
        # 判断：每 3 个知识点里错、对交替；出错题时优先换概念，其次把句子说反
        want_false = (index // 3) % 2 == 0
        swapped, swapped_to = None, None
        if want_false and others and title in statement:
            swapped_to = others[index % len(others)]
            tail = " " if swapped_to.isascii() else ""
            swapped = statement.replace(title, swapped_to + tail, 1)
            swapped = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", swapped)
        neg = _negate(statement) if want_false and not swapped else None
        if swapped:
            out.append({
                "type": "judge", "stem": f"判断正误：{swapped}", "options": [], "answer": "错",
                "explanation": f"原文讲的是「{title}」，这里换成了「{swapped_to}」。原文：{quote}",
                "difficulty": diff,
            })
        elif neg:
            out.append({
                "type": "judge", "stem": f"判断正误：{neg}", "options": [], "answer": "错",
                "explanation": f"这句话把原文说反了。原文：{quote}",
                "difficulty": diff,
            })
        else:
            out.append({
                "type": "judge", "stem": f"判断正误：{statement}", "options": [], "answer": "对",
                "explanation": f"与原文一致：{quote}",
                "difficulty": diff,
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


def _norm_short(s: str, extra=()) -> str:
    s = (s or "").lower().translate(_FULLWIDTH)
    for a, b in _SHORT_SYNONYMS:
        s = s.replace(a, b)
    # 进化策略带来的额外同义词对（只增不改，白名单校验在 evolution/policy.py）
    for a, b in extra or ():
        s = s.replace(a, b)
    return _PUNCT.sub("", s)


def _policy_extra(policy) -> tuple:
    try:
        g = (policy or {}).get("grader") or {}
        out = []
        for p in g.get("synonyms_extra") or []:
            if isinstance(p, (list, tuple)) and len(p) == 2:
                out.append((str(p[0]), str(p[1])))
        return tuple(out)
    except Exception:
        return ()


def _policy_min_ratio(policy) -> float:
    try:
        v = float(((policy or {}).get("grader") or {}).get("partial_min_ratio", 0.5))
    except Exception:
        v = 0.5
    return max(0.3, min(0.7, v))


def _policy_clause_equiv(policy) -> set:
    """策略里学到的“整句等价”记忆：{(学生分句, 参考分句)}，均已归一化。"""
    try:
        g = (policy or {}).get("grader") or {}
        pairs = g.get("clause_equivalents") or []
        extra = _policy_extra(policy)
        out = set()
        for p in pairs:
            if isinstance(p, (list, tuple)) and len(p) == 2:
                out.add((_norm_short(str(p[0]), extra), _norm_short(str(p[1]), extra)))
        return out
    except Exception:
        return set()


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _split_clauses(text: str, extra=()) -> list[str]:
    out: list[str] = []
    for seg in _CLAUSE_SPLIT.split(text or ""):
        c = _norm_short(seg, extra)
        if len(c) >= 3 and c not in out:
            out.append(c)
    return out


def _has_neg(s: str) -> bool:
    return any(ch in s for ch in _NEG_CHARS)


def short_answer_coverage(reference: str, student: str, policy=None) -> tuple[float, int, int, list[str]]:
    """简答分句覆盖度：返回 (覆盖比例, 命中分句数, 总分句数, 未命中分句列表)。

    把参考答案和学生答案都按标点/并列连词拆成要点分句；对每个参考分句找
    覆盖度最高的学生分句，二元组重合度 ≥ 阈值（默认 0.5，可由策略调整）且否定极性一致
    （两边都有/都没有否定词）记为命中。命中数 == 总分句数判对，命中 ≥1 判部分对。
    """
    extra = _policy_extra(policy)
    min_ratio = _policy_min_ratio(policy)
    ref_clauses = _split_clauses(reference, extra)
    stu_clauses = _split_clauses(student, extra)
    if not ref_clauses:
        stu = _norm_short(student, extra)
        ok = bool(stu) and stu in _norm_short(reference, extra)
        return (1.0 if ok else 0.0), (1 if ok else 0), 1, ([] if ok else [_norm_short(reference, extra)])
    if not stu_clauses:
        return 0.0, 0, len(ref_clauses), list(ref_clauses)
    stu_bgs = [_bigrams(s) for s in stu_clauses]
    equiv = _policy_clause_equiv(policy)
    hit, missed = 0, []
    for c in ref_clauses:
        # 学到的整句等价记忆：学生分句与参考分句被确认意思相同，直接算命中
        if equiv and any((sc, c) in equiv for sc in stu_clauses):
            hit += 1
            continue
        cb = _bigrams(c)
        # 参与匹配的学生分句：与参考分句至少共享 2 个二元组且覆盖 ≥25%（避免别的分句的「不」误伤）
        contrib = [i for i, sb in enumerate(stu_bgs)
                   if len(cb & sb) >= 2 and len(cb & sb) / len(cb) >= 0.25]
        union = set().union(*(stu_bgs[i] for i in contrib)) if contrib else set()
        cov = len(cb & union) / len(cb) if cb else 0.0
        # 极性检查：参考分句有/无否定词，参与匹配的学生分句也必须一致
        # （防「会改变」顶替「不会改变」、防「不会显示」顶替「负责显示」）
        same_polarity = _has_neg(c) == any(_has_neg(stu_clauses[i]) for i in contrib)
        if cov >= min_ratio and same_polarity:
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


def grade_answer(question: dict, student_answer: str, policy: dict | None = None) -> dict:
    """规则批改：挖空/选择/判断精确比对，简答按要点覆盖率给分。

    policy 可选：{"grader": {"synonyms_extra": [[学生用词, 标准用词], ...], "partial_min_ratio": 0.5}}
    由进化引擎（app/evolution）晋升的策略传入；不传时用默认规则，行为与旧版一致。
    """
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
    ratio, hit, total, missed = short_answer_coverage(answer, raw, policy=policy)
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
