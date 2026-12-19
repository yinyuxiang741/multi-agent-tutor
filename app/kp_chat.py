"""知识点专属陪练（补回知序学习台的知识点对话）：每个知识点一条自己的会话。

从 8000「知识点 · 每节一条自己的对话」原样搬回，并接到融合平台同一个库上：
  - 历史存在 kp_chat 表：刷新、重启之后还在，下次接着聊；
  - 有模型：把「知识点事实 + 最近几轮历史 + 这一问」交给模型，只围绕这一节讲；
  - 没模型：用原文与规则兜底（标 origin=rule，degraded=True），不假装在线、不编造。

对外函数：kp_index / kp_history / kp_ask / kp_clear。
"""
from __future__ import annotations

from . import offline_nlp as off
from .contracts import AgentError
from .llm import LLMUnavailable

HISTORY_TURNS = 6     # 带最近 6 轮（12 条）进上下文，避免越聊越长
MAX_QUESTION = 600
MAX_ANSWER = 4000

SYSTEM = """你是学生的「知识点专属陪练」。一个对话只围绕下面这一个知识点，不串到别的知识点。

硬规则：
1. 只依据【知识点事实】里的名称、核心概念、出处和原文片段讲解；资料里没写的不补写，直接说「资料里没写」。
2. 不编造页码、公式、结论、来源或链接；不确定就直说不确定。
3. 一次只讲清一件事：先正面回答学生的问题，再补一个例子或一句追问；不堆模板、不写空泛套话。
4. 不联网检索、不生成任何文件，只在对话内输出文字。
5. 说人话：句子短一点，术语当场用一句话解释。"""


def _overlap(query: str, text: str) -> float:
    q, t = off._bigrams(query or ""), off._bigrams(text or "")
    return len(q & t) / len(q) if q and t else 0.0


# 学生常说的泛问法：没点到具体词，但问的就是这一节本身，不算「资料里没写」
GENERIC_HINTS = ("是什么", "什么意思", "意思", "含义", "定义", "怎么理解", "如何理解", "讲一下", "讲讲",
                 "解释", "说说", "介绍一下", "不懂", "没懂", "看不懂", "为什么", "例子", "举例", "作用")


def _facts(kp: dict, mat: dict | None) -> str:
    pre = "、".join(kp.get("prerequisites") or []) or "无"
    return (
        "【知识点事实（系统从资料拆出，直接采用，不要重算也不要改写）】\n"
        f"- 名称：{kp['title']}\n"
        f"- 核心概念：{kp['statement']}\n"
        f"- 书上原文：{kp['quote']}\n"
        f"- 所属资料：《{(mat or {}).get('title', '未命名资料')}》第 {int(kp.get('idx', 0)) + 1} 节\n"
        f"- 难度：{kp.get('difficulty', 2)} / 3；先修：{pre}"
    )


def _offline_answer(store, kp: dict, mat: dict | None, question: str) -> str:
    """离线兜底：只用资料里的事实拼回答，不编造；问的偏了就说资料里没写。"""
    q = question.strip()
    others = store.get_kps(kp["material_id"])

    # 问的会不会是同资料里的另一节？是就明说，并指回那一节
    other, best = None, 0.0
    if q:
        for o in others:
            if o["id"] == kp["id"]:
                continue
            s = _overlap(q, o["title"] + o["statement"])
            if s > best:
                other, best = o, s
    if other and best >= 0.34 and best > _overlap(q, kp["title"] + kp["statement"]):
        return (f"你问的更像是另一节「{other['title']}」——\n"
                f"核心概念：{other['statement']}\n"
                f"书上原文：{other['quote']}\n"
                f"去那一节自己的卡片里接着问，会更贴题。")

    lines: list[str] = []
    covered = _overlap(q, kp["title"] + kp["statement"] + kp["quote"]) if q else 0.0
    generic = any(w in q for w in GENERIC_HINTS)
    if q and covered < 0.05 and not generic:
        lines.append(f"资料里没找到和「{q[:24]}」直接相关的句子。这一节讲的是：")
    lines.append(off.explain_kp(kp, others))
    if any(w in q for w in ("例子", "举例", "应用", "用在哪", "生活")):
        lines.append("【例子】资料里没有现成的例子——可以照着上面那句原文，自己举一个身边的场景，再对回原文看对不对。")
    elif any(w in q for w in ("为什么", "原理", "原因", "怎么来")):
        lines.append("【为什么】资料里只给了结论，没写原因；先把原文这句记牢，模型在线时再追问来龙去脉。")
    lines.append("（现在没有可用模型，这是按原文拼出来的规则回答；模型在线时会针对你的问题细讲。）")
    return "\n".join(lines)


def kp_index(store, llm=None) -> dict:
    """知识点清单（按资料分组），带每节的对话轮数。"""
    counts = store.kp_turn_counts()
    mats = []
    for m in store.list_materials():
        kps = store.get_kps(m["id"])
        if not kps:
            continue
        items = [{"id": k["id"], "idx": k["idx"], "title": k["title"], "statement": k["statement"],
                  "quote": k["quote"], "difficulty": k.get("difficulty", 2),
                  "prerequisites": k.get("prerequisites", []),
                  "turns": counts.get(k["id"], 0)} for k in kps]
        mats.append({"id": m["id"], "title": m["title"], "kps": items})
    return {"materials": mats, "total": sum(len(m["kps"]) for m in mats),
            "with_chat": sum(1 for m in mats for k in m["kps"] if k["turns"]),
            "model_online": bool(llm.probe()) if llm is not None else False}


def kp_history(store, kid: str) -> dict:
    """某一节的对话记录（没有就是空列表，前端显示「还没人说话」）。"""
    kp = store.get_kp(kid)
    if not kp:
        raise AgentError("NOT_FOUND", "找不到这个知识点", 404)
    mat = store.get_material(kp["material_id"]) or {}
    turns = store.kp_turns(kid)
    return {"kp": {**kp, "material_title": mat.get("title", "")}, "turns": turns,
            "turn_count": sum(1 for t in turns if t["role"] == "user")}


def kp_ask(store, llm, kid: str, question: str) -> dict:
    """就这一节问一句：带历史上下文，答完把这一轮写进库。"""
    kp = store.get_kp(kid)
    if not kp:
        raise AgentError("NOT_FOUND", "找不到这个知识点", 404)
    q = (question or "").strip()[:MAX_QUESTION]
    if not q:
        raise AgentError("BAD_REQUEST", "先写一句要问什么", 400)
    mat = store.get_material(kp["material_id"])
    history = store.kp_turns(kid)[-HISTORY_TURNS * 2:]
    messages = [{"role": "system", "content": SYSTEM + "\n\n" + _facts(kp, mat)}]
    for t in history:
        if t["role"] in ("user", "assistant"):
            messages.append({"role": t["role"], "content": t["content"]})
    messages.append({"role": "user", "content": q})

    origin, degraded, note = "model", False, ""
    try:
        if getattr(llm, "mode", "offline") == "offline":
            raise LLMUnavailable("offline 模式不调用模型")
        out = llm.chat_messages(messages, temperature=0.3)
    except LLMUnavailable as exc:
        if getattr(llm, "mode", "auto") == "http":
            raise AgentError("LLM_UNAVAILABLE", "模型暂时不可用，稍后再发一次（当前是强制模型模式）", 503)
        out = _offline_answer(store, kp, mat, q)
        origin, degraded, note = "rule", True, str(exc)[:120]
    out = (out or "").strip()
    if not out:
        out = _offline_answer(store, kp, mat, q)
        origin, degraded = "rule", True
        note = note or "模型返回为空"
    out = out[:MAX_ANSWER]

    store.kp_add_turn(kid, "user", q, origin)
    store.kp_add_turn(kid, "assistant", out, origin)
    turns = store.kp_turns(kid)
    return {"kp_id": kid, "title": kp["title"], "output": out, "origin": origin,
            "degraded": degraded, "note": note,
            "turn_count": sum(1 for t in turns if t["role"] == "user")}


def kp_clear(store, kid: str) -> dict:
    """清空这一节的对话（知识点本身不动）。"""
    if not store.get_kp(kid):
        raise AgentError("NOT_FOUND", "找不到这个知识点", 404)
    return {"ok": True, "deleted": store.kp_clear(kid)}
