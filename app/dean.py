"""院长层（平台统一层）：把「资料 → 学科技能 → 学科助手 → 专家团」串成一个平台。

设计原则：
- 纯规则、零模型依赖：模型挂了，整套平台照常可用（结果标「规则」）；
- 只有一个用户身份：学生本人（不引入教师/管理员）；
- 学科技能读写都走 SKILLS_DIR（默认 ~/.workbuddy/skills，可用 MULTIAGENT_SKILLS_DIR 覆盖）。
"""
from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path

from . import offline_nlp as off
from .contracts import AgentError

MODES = ("concept", "practice", "diagnose", "review")
MODE_LABEL = {"concept": "讲概念", "practice": "带做题", "diagnose": "查漏洞", "review": "考前串"}
TYPE_LABEL = {"cloze": "挖空", "choice": "选择", "judge": "判断", "short": "简答"}
CUE_RE = re.compile(r"(注意|易错|容易|混淆|区别|不同|关键|重点|必须|不能|不一定|其实|误区|漏|常错|不要)")
KIND_TITLE = "学习助手"


# ------------------------------------------------------------------ 技能文件读写
def skills_dir() -> Path:
    env = os.environ.get("MULTIAGENT_SKILLS_DIR")
    return Path(env) if env else (Path.home() / ".workbuddy" / "skills")


def _split_frontmatter(text: str) -> tuple[dict, str]:
    t = text.replace("\r\n", "\n")
    if not t.startswith("---"):
        return {}, t
    parts = t.split("---", 2)
    if len(parts) < 3:
        return {}, t
    meta: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, parts[2].lstrip("\n")


def _sections(body: str) -> list[dict]:
    out: list[dict] = []
    cur_h, buf = None, []
    for line in body.splitlines():
        if line.startswith("## "):
            if cur_h is not None:
                out.append({"heading": cur_h, "body": "\n".join(buf).strip()})
            cur_h, buf = line[3:].strip(), []
        elif cur_h is not None:
            buf.append(line)
    if cur_h is not None:
        out.append({"heading": cur_h, "body": "\n".join(buf).strip()})
    return out


def _kind(name: str, title: str, desc: str) -> str:
    if name == "jiaocai-yyx" or "生成器" in title:
        return "generator"
    if KIND_TITLE in title or "流程手册" in title or "流程手册" in desc:
        return "subject"
    return "other"


def _strip_md(s: str) -> str:
    return re.sub(r"(\*\*|__|`)", "", s or "").strip()


def _numbered_items(body: str) -> list[str]:
    out = []
    for ln in body.splitlines():
        m = re.match(r"^\s*\d+[.、]\s*(.+)$", ln)
        if m:
            out.append(_strip_md(m.group(1))[:160])
    return out


def _bullet_items(body: str) -> list[str]:
    out = []
    for ln in body.splitlines():
        s = ln.strip()
        if s.startswith("- "):
            out.append(_strip_md(s[2:])[:160])
    return out


def _digest(sections: list[dict]) -> dict:
    d = {"knowledge_map": [], "breakpoints": [], "pitfalls": [], "examples": []}
    for s in sections:
        h, b = s["heading"], s["body"]
        if "知识地图" in h and not d["knowledge_map"]:
            d["knowledge_map"] = _bullet_items(b)
        elif "断点" in h and not d["breakpoints"]:
            d["breakpoints"] = _numbered_items(b)
        elif "失分" in h and not d["pitfalls"]:
            d["pitfalls"] = _numbered_items(b)
        elif "例题" in h and not d["examples"]:
            d["examples"] = _bullet_items(b)
    return d


def list_skills() -> list[dict]:
    d = skills_dir()
    items: list[dict] = []
    if d.exists():
        for sub in sorted(d.iterdir()):
            f = sub / "SKILL.md"
            if not (sub.is_dir() and f.exists()):
                continue
            try:
                raw = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _split_frontmatter(raw)
            name = meta.get("name") or sub.name
            title = next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), name)
            desc = meta.get("description", "")
            kind = _kind(name, title, desc)
            if kind == "other":
                continue
            item = {
                "name": name, "title": title, "description": desc,
                "version": meta.get("version", ""), "kind": kind, "path": str(f),
            }
            if kind == "subject":
                dig = _digest(_sections(body))
                item["counts"] = {k: len(v) for k, v in dig.items()}
            items.append(item)
    items.sort(key=lambda x: (0 if x["kind"] == "subject" else 1, x["name"]))
    return items


def get_skill(name: str) -> dict:
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-\u4e00-\u9fff]{1,64}", name):
        raise AgentError("BAD_REQUEST", "技能名不合法", 400)
    f = skills_dir() / name / "SKILL.md"
    if not f.exists():
        raise AgentError("NOT_FOUND", f"找不到学科技能「{name}」", 404)
    raw = f.read_text(encoding="utf-8", errors="replace")
    meta, body = _split_frontmatter(raw)
    title = next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), name)
    secs = _sections(body)
    return {
        "name": name, "title": title, "description": meta.get("description", ""),
        "version": meta.get("version", ""), "kind": _kind(name, title, meta.get("description", "")),
        "path": str(f), "sections": secs, "digest": _digest(secs),
        "modes": [{"key": k, "label": MODE_LABEL[k]} for k in MODES],
    }


# ------------------------------------------------------------------ 技能生成（资料 → 学科技能）
def _slug(subject: str) -> str:
    s = (subject or "").strip()
    if not s:
        return "xueke"
    try:
        from pypinyin import lazy_pinyin  # type: ignore
        parts = lazy_pinyin(s)
        slug = "".join(p for p in parts if p.isascii() and p.isalpha()).lower()
    except Exception:
        slug = re.sub(r"[^a-z0-9]+", "", s.lower())
    slug = re.sub(r"[^a-z0-9]", "", slug)[:24]
    return slug or "xueke"


def _first_sentence(text: str, limit: int = 70) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    m = re.split(r"(?<=[。！？；])", t)
    s = (m[0] if m else t).strip("。 ")
    return s[:limit]


def _sentences(text: str, lo: int = 8, hi: int = 110) -> list[str]:
    out = []
    for p in re.split(r"(?<=[。！？；\n])", text or ""):
        s = p.strip()
        if lo <= len(s) <= hi:
            out.append(s)
    return out


def _skill_template(subject: str, material_title: str, knowledge_map: list[str], breakpoints: list[str],
                    pitfalls: list[str], examples: list[str], kp_titles: list[str]) -> str:
    today = date.today().isoformat()

    def _numbered(items: list[str]) -> str:
        if not items:
            return "（这份资料里暂时没归纳出来，等积累了更多内容再补。）"
        return "\n".join(f"{i}. {x}" for i, x in enumerate(items, 1))

    def _bullets(items: list[str]) -> str:
        if not items:
            return "- （暂无）"
        return "\n".join(f"- {x}" for x in items)

    desc = (f"{subject}一对一辅导流程手册。内含四模式分流（讲概念 / 带做题 / 查漏洞 / 考前串）、讲概念四步模板、"
            f"做题脚手架三级、批改三段定位法、错题归档格式，附{subject}知识地图、概念断点清单与失分点清单。"
            f"这是一份按需调用的参考资料，仅在用户显式以 @skill 方式调用时加载，不自动触发、不主动匹配任何对话关键词。")
    return f"""---
name: {{NAME}}
description: {desc}
version: 1.0
created: {today}
updated: {today}
---

# {{NAME}} · {subject}学习助手

## 运行约束（重要）

- 本技能不自动启动、不根据对话内容自动触发。
- 仅在用户显式写 `@skill {{NAME}}` 或明确要求加载本技能时运行。
- 加载后仍需用户给出具体任务（模式 / 章节 / 题目），不自行开讲。

## 一、定位

- 这是「怎么教」的流程手册，不是题库。
- 服务对象：学习《{material_title}》的学生本人（单用户，不设教师端）。
- 本版知识地图来自《{material_title}》拆出的 {len(kp_titles)} 个知识点；换教材或换章节以新资料为准。
- 核心信条：**能自己讲出来、自己做对的才叫会了，所以我永远不替你做到底。**

## 二、四模式分流（每次开场必做）

| 模式 | 典型说法 | 输出形态 | 节奏 |
|---|---|---|---|
| A 讲概念 | "XX 是什么""为什么这么定义" | 四步模板 | 短，一次一个概念 |
| B 带做题 | 有具体题目 | 脚手架，只给到卡住的那一级 | 单题 |
| C 查漏洞 | "我哪里不行""从哪补" | 3-5 题诊断组 → 定位断点 | 中，一次一节 |
| D 考前串 | "串一遍""过一遍知识点" | 知识骨架 + 高频错点 | 长，按模块 |

四条互斥，一次只做一条；用户要跳另一条时，先把当前这条收尾。

## 三、模式 A：讲概念四步（固定顺序，不跳步）

1. **一句话**——这个东西解决什么问题，不带术语，40 字以内。
2. **为什么非得有它**——给一个"没有它就说不清"的场景。
3. **最小例题**——最简单的一道，每步说明"这里为什么能这么写"。
4. **换条件变式**——只改一个条件，问用户"那结论会怎么变"。

**铁律**：第 4 步必须停下来等回答。自问自答等于把这步作废。

## 四、模式 B：带做题脚手架三级

- **L1 指方向**：只说这题考什么类型、用哪个知识点。
- **L2 给第一步**：给出起手式，后面留空。
- **L3 拆到具体某步**：写到倒数第二三步，最后一两步仍归用户。
- 用户连续卡两次才降一级；最多陪到 L3。

## 五、模式 B/C 共用：批改三段法

1. **定位**——错在哪一步，引用用户原话。
2. **错因归类**——五选一：概念不清 / 条件未用对 / 运算或表述错误 / 漏掉要点 / 审题看错。
3. **纠偏提示**——指出该回头检查什么，不给结果。

禁止：只写"答案错了，正确答案是 X"；只说"这里错了"没有定位；把整道题重写一遍当反馈。

## 六、错题归档格式（每条必填）

```
【知识点】
【原题】一行题面
【错在哪一步】具体到步骤
【错因】五类之一
【正解关键一步】一句话，不写完整过程
【日期】
```

同一知识点累计满 3 条，下次开场主动提醒先补它。

## 七、知识地图（来自《{material_title}》）

{_bullets(knowledge_map)}

## 八、概念断点清单

{_numbered(breakpoints)}

## 九、高频失分点

{_numbered(pitfalls)}

## 十、模式 C：诊断题组规则

- 一次 3-5 题，覆盖不同断点，难度递进；说明"错得越多越好定位"。
- 拿到答案先归因（哪几条错在同一类），再排"先补哪个、后补哪个"。

## 十一、典型例题索引

{_bullets(examples)}

## 十二、边界

- 不给整份作业答案，不替用户做到底。
- 不臆造教材里没有的章节、考纲、分值。
- 超纲内容先说明超出范围，再问是否展开。

## 十三、开场

加载后的第一句固定问：

> 你想怎么用——讲概念、带着做题、查漏洞，还是串知识点？给个章节或题目我就开始。
"""


def generate_skill(store, material_id: str, subject: str = "", overwrite: bool = False) -> dict:
    material = store.get_material(material_id)
    if not material:
        raise AgentError("NOT_FOUND", "找不到这份资料", 404)
    kps = store.get_kps(material_id)
    if len(kps) < 3:
        raise AgentError("TOO_THIN", f"这份资料只拆出 {len(kps)} 个知识点（至少 3 个才能生成技能），先换更完整的教材", 400)
    questions = store.get_questions(material_id)
    subj = (subject or "").strip()[:20]
    if not subj:
        subj = re.sub(r"[（(].*?[）)]", "", material["title"]).strip()[:20] or "学科"
    name = f"{_slug(subj)}-yyx"
    out_dir = skills_dir() / name
    out = out_dir / "SKILL.md"
    if out.exists() and not overwrite:
        raise AgentError("SKILL_EXISTS", f"已经有一个叫 {name} 的学科技能了；要覆盖请勾选「覆盖」", 409)

    kp_titles = [k["title"] for k in kps]
    kp_by_id = {k["id"]: k for k in kps}
    knowledge_map = [f"{k['title']}：{_first_sentence(k['statement'])}" for k in kps][:30]

    text = material.get("text") or ""
    cue = []
    for s in _sentences(text):
        # 表头/表行（「关键字 | 作用」）和过短的碎片不算概念断点
        if "|" in s or "\t" in s or len(s.strip()) < 10:
            continue
        if CUE_RE.search(s) and s not in cue:
            cue.append(s[:100])
        if len(cue) >= 8:
            break
    breakpoints = list(cue[:6])
    for title in kp_titles:
        if len(breakpoints) >= 8:
            break
        kp = next(k for k in kps if k["title"] == title)
        breakpoints.append(f"「{title}」：{_first_sentence(kp['statement'], 60)}——先用自己的话复述一遍，再对照原文。")

    pitfalls: list[str] = []
    types = {q["type"] for q in questions}
    if "cloze" in types:
        pitfalls.append("挖空题：只写关键词、不看否定词，最容易把意思写反。")
    if "choice" in types:
        pitfalls.append("选择题：没读完选项就选；两个选项说的是同一件事，只是换了措辞。")
    if "judge" in types:
        pitfalls.append("判断题：只看半句，忽略了题干里被换掉的那个词。")
    if "short" in types:
        pitfalls.append("简答题：只写关键词没连成完整的话，或漏掉要点分句。")
    for s in cue:
        if len(pitfalls) >= 8:
            break
        if s not in pitfalls and len(s) <= 70:
            pitfalls.append(s[:80])

    examples = []
    for q in questions[:8]:
        kp = kp_by_id.get(q["kp_id"], {})
        examples.append(f"[{TYPE_LABEL.get(q['type'], q['type'])}] {q['stem'][:60]}（对应：{kp.get('title', '—')}）")

    md = _skill_template(subj, material["title"], knowledge_map, breakpoints, pitfalls, examples, kp_titles)
    md = md.replace("{NAME}", name)
    # 保证描述里不出现技能名以外的触发词引导（只声明显式调用）
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    return {
        "name": name, "title": f"{subj}学习助手", "path": str(out),
        "counts": {"knowledge_map": len(knowledge_map), "breakpoints": len(breakpoints),
                   "pitfalls": len(pitfalls), "examples": len(examples)},
        "chars": len(md),
    }


# ------------------------------------------------------------------ 学科助手（规则版四模式）
def _all_kps(store) -> list[dict]:
    out: list[dict] = []
    for m in store.list_materials():
        mastery = store.mastery(m["id"])
        for kp in store.get_kps(m["id"]):
            k = dict(kp)
            k["material_title"] = m["title"]
            k["mastery"] = mastery.get(k["id"], {"attempts": 0, "correct": 0, "mastery": None})
            out.append(k)
    return out


def _overlap(query: str, text: str) -> float:
    q = off._bigrams(query or "")
    t = off._bigrams(text or "")
    if not q or not t:
        return 0.0
    return len(q & t) / len(q)


def _match_kp(kps: list[dict], query: str) -> dict | None:
    best, best_s = None, 0.0
    for kp in kps:
        s = max(_overlap(query, kp["title"]), _overlap(query, kp["title"] + kp["statement"]))
        if s > best_s:
            best, best_s = kp, s
    return best if best_s >= 0.2 else None


def _match_line(lines: list[str], text: str) -> str | None:
    best, best_s = None, 0.0
    for ln in lines:
        s = _overlap(text, ln)
        if s > best_s:
            best, best_s = ln, s
    return best if best_s >= 0.25 else None


def _public_question(q: dict, kp_title: str) -> dict:
    return {"id": q["id"], "type": q["type"], "type_label": TYPE_LABEL.get(q["type"], q["type"]),
            "stem": q["stem"], "options": q.get("options") or [], "kp_title": kp_title}


def assistant_reply(store, skill_name: str, mode: str, message: str = "") -> dict:
    skill = get_skill(skill_name)
    if mode not in MODES:
        raise AgentError("BAD_REQUEST", f"mode 只能是 {' / '.join(MODES)}", 400)
    msg = (message or "").strip()[:500]
    kps = _all_kps(store)
    dig = skill["digest"]
    base = {"skill": skill_name, "skill_title": skill["title"], "mode": mode, "mode_label": MODE_LABEL[mode],
            "origin": "rule"}

    if mode == "review":
        blocks = []
        if dig.get("knowledge_map"):
            blocks.append({"title": "知识地图（先看骨架）", "text": "\n".join(f"- {x}" for x in dig["knowledge_map"][:20])})
        if dig.get("breakpoints"):
            blocks.append({"title": "概念断点（最容易卡的地方）", "text": "\n".join(f"{i}. {x}" for i, x in enumerate(dig["breakpoints"], 1))})
        if dig.get("pitfalls"):
            blocks.append({"title": "高频失分点", "text": "\n".join(f"{i}. {x}" for i, x in enumerate(dig["pitfalls"], 1))})
        if not blocks:
            blocks.append({"title": "这份技能暂时没有可串的知识点", "text": "先在「资料与练习」里上传教材并拆出知识点，再到「学科技能」里生成或更新技能。"})
        blocks.append({"title": "怎么用", "text": "考前串一遍：遮住右边，看左边标题自己说定义；说不出来的点，回到「讲概念」模式单独问。"})
        return {**base, "blocks": blocks, "question": None}

    if mode == "concept":
        kp = _match_kp(kps, msg) if msg else None
        if kp:
            others = [k for k in kps if k["material_id"] == kp["material_id"]]
            blocks = [
                {"title": "一句话", "text": _first_sentence(kp["statement"], 80)},
                {"title": "原文依据", "text": kp["quote"]},
                {"title": "讲细一点", "text": off.explain_kp(kp, others)},
            ]
            bp = _match_line(dig.get("breakpoints") or [], kp["title"] + kp["statement"])
            if bp:
                blocks.append({"title": "最容易错", "text": bp})
            blocks.append({"title": "轮到你", "text": f"用你自己的话说说「{kp['title']}」是什么意思，再说说它最容易和什么混。"})
            return {**base, "blocks": blocks, "question": None}
        lines = dig.get("knowledge_map") or []
        hit = _match_line(lines, msg) if msg else None
        if hit:
            topic, _, body = hit.partition("：")
            blocks = [
                {"title": "一句话", "text": body or hit},
                {"title": "出处", "text": f"来自学科技能《{skill['title']}》的知识地图：{hit}"},
                {"title": "轮到你", "text": f"用你自己的话说说「{topic}」是什么。想要带原文依据的讲解，把对应教材传到「资料与练习」拆解后再来问。"},
            ]
            return {**base, "blocks": blocks, "question": None}
        hint = "\n".join(f"- {x}" for x in lines[:10])
        blocks = [{"title": "先选一个点", "text": (
            f"没在你的资料里找到和「{msg}」对得上的知识点。" if msg else "你还没说想学哪个点。")
            + ("\n可以换个说法，或者从下面这些里挑一个：\n" + hint if hint else "\n先去「资料与练习」上传一份教材并拆出知识点。")}]
        return {**base, "blocks": blocks, "question": None}

    if mode == "practice":
        qs = []
        kp_by_id = {k["id"]: k for k in kps}
        for m in store.list_materials():
            for q in store.get_questions(m["id"]):
                qs.append(q)
        if not qs:
            return {**base, "blocks": [{"title": "还没有题目", "text": "先在「资料与练习」里上传教材并出题。"}], "question": None}
        answered = {a["question_id"] for a in store.get_attempts()}
        target_kp = _match_kp(kps, msg) if msg else None

        def rank(q):
            kp = kp_by_id.get(q["kp_id"], {})
            s = 0.0
            if target_kp and q["kp_id"] == target_kp["id"]:
                s += 2.0
            elif msg:
                s += _overlap(msg, kp.get("title", "") + q["stem"])
            if q["id"] not in answered:
                s += 0.5
            return -s

        q = sorted(qs, key=rank)[0]
        kp = kp_by_id.get(q["kp_id"], {})
        blocks = [
            {"title": "先自己做", "text": f"这是「{kp.get('title', '—')}」的{TYPE_LABEL.get(q['type'], q['type'])}题，做完在下面提交，我马上批改。"},
            {"title": "卡住了看这里（L1 提示）", "text": f"先回想「{kp.get('title', '—')}」的关键句：{_first_sentence(kp.get('quote') or kp.get('statement') or '', 60)}……"},
        ]
        return {**base, "blocks": blocks, "question": _public_question(q, kp.get("title", "—"))}

    # diagnose
    if not kps:
        return {**base, "blocks": [{"title": "还没有资料", "text": "先在「资料与练习」里上传教材并拆出知识点，我才能给你查漏洞。"}], "question": None}
    rows = []
    for kp in kps:
        m = kp.get("mastery") or {}
        rows.append((m.get("mastery") is not None, m.get("mastery") if m.get("mastery") is not None else 0.0,
                     kp.get("difficulty", 2), kp))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    picked = rows[:5]
    lines = []
    for _, _, _, kp in picked:
        m = kp.get("mastery") or {}
        if m.get("attempts"):
            why = f"做过 {m['attempts']} 次，正确率 {round((m.get('mastery') or 0) * 100)}%，还不稳"
        else:
            why = "还没练过"
        lines.append(f"- {kp['title']}（《{kp['material_title']}》）：{why} → 先看原文：{_first_sentence(kp['quote'], 50)}")
    blocks = [{"title": "诊断：先补这几个点（按掌握度排）", "text": "\n".join(lines)}]
    if dig.get("breakpoints"):
        blocks.append({"title": "技能里标出的常见卡点", "text": "\n".join(f"{i}. {x}" for i, x in enumerate(dig["breakpoints"][:5], 1))})
    blocks.append({"title": "怎么用", "text": "挑第一个点，去「讲概念」问明白，再点「练一练」做两道题；做对两次再换下一个点。"})
    return {**base, "blocks": blocks, "question": None}


# ------------------------------------------------------------------ 专家团视图
GROUPS = [
    {"id": "ingest", "order": 1, "name": "资料摄取专家团", "duty": "把上传的教材/讲义/图片转成文字，标出来源与提示",
     "inputs": "PDF / Word / PPTX / Excel / 图片 / 文本", "outputs": "原文块 + 来源信息（格式、字数、是否 OCR）",
     "source": "多级学习智能体 · 解析子智能体（8 种格式 + 乱码 PDF 自动 OCR）", "core": True},
    {"id": "structure", "order": 2, "name": "知识结构专家", "duty": "把原文拆成知识点，补「先学 → 再学」关系",
     "inputs": "原文块", "outputs": "知识点卡（逐字引文 + 先修关系）",
     "source": "多级学习智能体 · 拆解子智能体", "core": True},
    {"id": "exam", "order": 3, "name": "出题与测评专家", "duty": "每个知识点出挖空题和定向题，批改并给错因",
     "inputs": "知识点卡", "outputs": "题库 + 批改结果 + 错因归类",
     "source": "多级学习智能体 · 出题/批改子智能体 + Golden Set 校准", "core": True},
    {"id": "coach", "order": 4, "name": "学习规划与辅导", "duty": "按掌握度排学习顺序，把单个点讲成大白话，生成学科技能",
     "inputs": "知识点卡 + 作答记录", "outputs": "学习计划 + 讲解 + 学科技能文件",
     "source": "多级学习智能体 · 规划/讲解子智能体 + 教材转学科技能生成器", "core": True},
    {"id": "research", "order": 5, "name": "调研专家", "duty": "课程/题库调研，只定「问什么」不定答案",
     "inputs": "学科名", "outputs": "考纲要点（待接入）",
     "source": "预留 · 未接入（不假装在线）", "core": False},
    {"id": "audit", "order": 6, "name": "质检与审计专家", "duty": "逐字核验、查答案泄漏、批改校准、迭代门禁",
     "inputs": "各专家产出", "outputs": "质检结论 + 批改校准 κ + 策略版本",
     "source": "审计探针 + 批改校准 + 自我迭代引擎", "core": True},
]


def _calibration() -> dict:
    f = Path(__file__).resolve().parent.parent / "evals" / "grading_calibration.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return {"kappa": (data.get("kappa") or {}).get("grader_vs_gold"), "pass": bool(data.get("pass")), "n": data.get("n")}
    except Exception:
        return {"kappa": None, "pass": None, "n": None}


def overview(store, evo: dict | None = None) -> dict:
    mats = store.list_materials()
    n_kp = sum(int(m.get("kp_count") or 0) for m in mats)
    n_q = sum(int(m.get("question_count") or 0) for m in mats)
    n_file = sum(1 for m in mats if m.get("source"))
    attempts = store.get_attempts()
    n_att = len(attempts)
    credit = sum(1.0 if a["verdict"] == "correct" else 0.5 if a["verdict"] == "partial" else 0.0 for a in attempts)
    acc = round(credit / n_att, 3) if n_att else None
    skills = list_skills()
    subj = [s for s in skills if s["kind"] == "subject"]
    cal = _calibration()
    evo = evo or {}
    runs = store.list_runs(5)
    ms = store.mistake_stats()
    open_tasks = sum(1 for t in store.list_tasks() if t["state"] in ("todo", "doing"))
    live = {
        "ingest": f"{len(mats)} 份资料（文件来源 {n_file} 份）",
        "structure": f"{n_kp} 个知识点",
        "exam": (f"{n_q} 道题 · 已作答 {n_att} 次" + (f" · 正确率 {round(acc * 100)}%" if acc is not None else "")
                 + f" · 错题本待复习 {ms['due']} 道"),
        "coach": (f"{len(subj)} 个学科技能（{'、'.join(s['name'] for s in subj) or '暂无'}）"
                  + f" · 待办 {open_tasks} 项"),
        "research": "预留 · 未接入",
        "audit": (f"策略 v{evo.get('version', '—')} · 奖励记录 {evo.get('episodes', 0)} 条"
                  + (f" · 批改 κ={cal['kappa']:.2f}" if cal.get("kappa") is not None else "")),
    }
    groups = [{**g, "live": live.get(g["id"], ""), "status": "在线" if g["core"] else "预留"} for g in GROUPS]
    return {
        "user": "学生本人",
        "stats": {"materials": len(mats), "knowledge_points": n_kp, "questions": n_q,
                  "attempts": n_att, "accuracy": acc, "skills": len(subj), "files": n_file},
        "pipeline": ["资料摄取", "知识结构", "出题测评", "学习规划", "质检审计"],
        "groups": groups,
        "calibration": cal,
        "recent_runs": runs,
    }
