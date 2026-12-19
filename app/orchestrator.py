"""L1 总控（多级智能体编排器）。

层级关系：
  L1  orchestrator（本文件）       —— 拆任务、串流程、记账、决定降级
  L2  子智能体（agents/*）         —— 各自只干一件事：解析文件 / 拆解 / 出题 / 批改 / 规划 / 讲解
  L3  工具与契约（contracts/offline_nlp/docparse/llm/store）—— 引文逐字校验、规则兜底、OCR、SQLite

对外动作：parse_file / ingest_file / ingest / generate_questions / submit_answer / plan / explain / detail。
"""
from __future__ import annotations

from pathlib import Path

from .agents import get_agent
from .agents.base import Trace
from .contracts import AgentError, clean_text
from .llm import LLMClient
from .store import Store

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "agent.db"

# L2 子智能体统一从注册表取（app/agents/__init__.py），新增子智能体只需在那里注册一行
loader_agent = get_agent("loader")
material_agent = get_agent("material")
question_agent = get_agent("question")
grader_agent = get_agent("grader")
planner_agent = get_agent("planner")
tutor_agent = get_agent("tutor")
review_agent = get_agent("review")  # 融合层：答错自动进错题本、答对推进复习


class MultiLevelAgent:
    def __init__(self, db_path: str | Path | None = None, llm: LLMClient | None = None):
        self.store = Store(db_path or DEFAULT_DB)
        self.llm = llm or LLMClient()
        # 全局日调用配额统一落库记账（课程二「限制调用次数、耗时及预算」）
        if hasattr(self.llm, "set_ledger"):
            self.llm.set_ledger(self.store)

    # ---------- 内部工具 ----------
    @staticmethod
    def _mode_of(steps: list[dict]) -> str:
        return "llm" if any(s.get("origin") == "llm" for s in steps) else "offline"

    def _record(self, kind: str, material_id: str | None, trace: Trace) -> dict:
        mode = self._mode_of(trace.steps)
        rid = self.store.add_run(kind, material_id, mode, trace.degraded, trace.steps)
        return {"id": rid, "kind": kind, "mode": mode, "degraded": trace.degraded, "steps": trace.steps}

    def _public_questions(self, material_id: str) -> list[dict]:
        """给前端看的题：藏起答案与解析，只带最近一次作答结果。"""
        qs = self.store.get_questions(material_id=material_id)
        attempts = self.store.get_attempts()
        last = {}
        for a in attempts:
            last.setdefault(a["question_id"], a)
        out = []
        for q in qs:
            a = last.get(q["id"])
            out.append({
                "id": q["id"], "kp_id": q["kp_id"], "type": q["type"], "stem": q["stem"],
                "options": q["options"], "difficulty": q["difficulty"], "origin": q["origin"],
                "answered": bool(a), "last_verdict": a["verdict"] if a else None,
            })
        return out

    # ---------- 动作 0a：只解析文件（预览用，不写库） ----------
    def parse_file(self, filename: str, data: bytes) -> dict:
        trace = Trace()
        parsed = loader_agent.run(filename, data, trace=trace, store=self.store)
        return {
            "filename": parsed["filename"],
            "kind": parsed["kind"],
            "label": parsed["label"],
            "text": parsed["text"],
            "summary": parsed["summary"],
            "chars": parsed["chars"],
            "meta": parsed["meta"],
            "notes": parsed["notes"],
            "ocr_used": parsed["ocr_used"],
            "steps": trace.steps,
        }

    # ---------- 动作 0b + 1：文件 → 文字 → 知识点 → 题目 ----------
    def ingest_file(self, filename: str, data: bytes, title: str = "", auto_questions: bool = True) -> dict:
        trace = Trace()
        parsed = loader_agent.run(filename, data, trace=trace, store=self.store)
        title = (title or "").strip()[:80] or Path(parsed["filename"]).stem[:80] or "未命名资料"
        source = {
            "filename": parsed["filename"], "kind": parsed["kind"], "label": parsed["label"],
            "summary": parsed["summary"], "chars": parsed["chars"], "ocr_used": parsed["ocr_used"],
            "notes": parsed["notes"], "meta": parsed["meta"],
        }
        return self._ingest_text(clean_text(parsed["text"]), title, auto_questions, trace, source=source)

    # ---------- 动作 1：资料 → 知识点 → 题目 ----------
    def ingest(self, text: str, title: str = "", auto_questions: bool = True,
               source: dict | None = None) -> dict:
        text = clean_text(text)
        title = (title or "").strip()[:80] or "未命名资料"
        trace = Trace()
        return self._ingest_text(text, title, auto_questions, trace, source=self._clean_source(source))

    @staticmethod
    def _clean_source(source: dict | None) -> dict | None:
        """只收白名单字段并截断长度：前端解析预览后随文本回传的来源信息。"""
        if not isinstance(source, dict) or not source:
            return None
        out: dict = {}
        for k in ("filename", "kind", "label", "summary"):
            if source.get(k) is not None:
                out[k] = str(source[k])[:200]
        if "chars" in source:
            try:
                out["chars"] = int(source["chars"])
            except (TypeError, ValueError):
                out["chars"] = 0
        if "ocr_used" in source:
            out["ocr_used"] = bool(source["ocr_used"])
        if isinstance(source.get("notes"), list):
            out["notes"] = [str(x)[:200] for x in source["notes"]][:6]
        if isinstance(source.get("meta"), dict):
            out["meta"] = {str(a)[:40]: b for a, b in source["meta"].items()
                           if isinstance(b, (int, float, str, bool)) or (isinstance(b, list) and all(isinstance(x, str) for x in b))}
        if not out.get("label"):
            out["label"] = "文件"
        return out

    def _ingest_text(self, text: str, title: str, auto_questions: bool, trace: Trace,
                     source: dict | None = None) -> dict:
        mat = material_agent.run(text, self.llm, trace=trace)
        mid = self.store.add_material(title, text, mat["summary"], mat["origin"], source=source)
        kps = self.store.add_kps(mid, mat["kps"])

        if auto_questions:
            qres = question_agent.run(kps, self.llm, trace=trace)
            self.store.add_questions(mid, qres["questions"])
        self.store.update_material_mode(mid, self._mode_of(trace.steps))
        run = self._record("ingest_file" if source else "ingest", mid, trace)

        return {
            "material": self.store.get_material(mid),
            "knowledge_points": kps,
            "questions": self._public_questions(mid),
            "run": run,
        }

    # ---------- 动作 2：重新出题 ----------
    def generate_questions(self, material_id: str) -> dict:
        material = self.store.get_material(material_id)
        if not material:
            raise AgentError("NOT_FOUND", "找不到这份资料", 404)
        kps = self.store.get_kps(material_id)
        trace = Trace()
        removed = self.store.delete_unanswered_questions(material_id)
        qres = question_agent.run(kps, self.llm, trace=trace)
        self.store.add_questions(material_id, qres["questions"])
        run = self._record("generate_questions", material_id, trace)
        return {"removed": removed, "added": len(qres["questions"]),
                "questions": self._public_questions(material_id), "run": run}

    # ---------- 动作 3：作答 → 批改 → 更新掌握度 ----------
    def submit_answer(self, question_id: str, answer: str) -> dict:
        q = self.store.get_question(question_id)
        if not q:
            raise AgentError("NOT_FOUND", "找不到这道题", 404)
        trace = Trace()
        g = grader_agent.run(q, answer or "", self.llm, trace=trace)
        attempt_id = self.store.add_attempt(question_id, q["kp_id"], answer or "", g)
        mistake = review_agent.note_answer(self.store, q, answer or "", g, trace=trace)

        mastery = self.store.mastery(q["material_id"])
        kps = self.store.get_kps(q["material_id"])
        plan = planner_agent.run(kps, mastery, trace=trace)["steps"]
        next_step = next((s for s in plan if s["kp_id"] == q["kp_id"]), None)
        run = self._record("answer", q["material_id"], trace)
        return {
            "attempt_id": attempt_id, "question_id": question_id, "kp_id": q["kp_id"],
            "grade": {"verdict": g["verdict"], "score": g["score"], "error_type": g.get("error_type"),
                      "feedback": g["feedback"], "next_hint": g.get("next_hint"), "origin": g["origin"]},
            "mastery": mastery.get(q["kp_id"]), "next": next_step, "plan_top": plan[0] if plan else None,
            "mistake": mistake, "run": run,
        }

    # ---------- 动作 4：学习计划 ----------
    def plan(self, material_id: str, record: bool = True) -> dict:
        if not self.store.get_material(material_id):
            raise AgentError("NOT_FOUND", "找不到这份资料", 404)
        kps = self.store.get_kps(material_id)
        mastery = self.store.mastery(material_id)
        trace = Trace()
        res = planner_agent.run(kps, mastery, trace=trace if record else None)
        run = self._record("plan", material_id, trace) if record else None
        return {"steps": res["steps"], "run": run}

    # ---------- 动作 5：讲解单个知识点 ----------
    def explain(self, kp_id: str) -> dict:
        kp = self.store.get_kp(kp_id)
        if not kp:
            raise AgentError("NOT_FOUND", "找不到这个知识点", 404)
        others = self.store.get_kps(kp["material_id"])
        trace = Trace()
        res = tutor_agent.run(kp, others, self.llm, trace=trace)
        run = self._record("explain", kp["material_id"], trace)
        return {"kp_id": kp_id, "title": kp["title"], "explanation": res["explanation"],
                "origin": res["origin"], "degraded": res["degraded"], "run": run}

    # ---------- 动作 6：查看一份资料的完整视图 ----------
    def detail(self, material_id: str) -> dict:
        material = self.store.get_material(material_id)
        if not material:
            raise AgentError("NOT_FOUND", "找不到这份资料", 404)
        kps = self.store.get_kps(material_id)
        mastery = self.store.mastery(material_id)
        for kp in kps:
            kp["mastery"] = mastery.get(kp["id"], {"attempts": 0, "correct": 0, "mastery": None})
        questions = self._public_questions(material_id)
        by_kp: dict[str, list] = {}
        for q in questions:
            by_kp.setdefault(q["kp_id"], []).append(q)
        for kp in kps:
            kp["questions"] = by_kp.get(kp["id"], [])
        steps = planner_agent.run(kps, mastery)["steps"]
        runs = [r for r in self.store.list_runs(30) if r["material_id"] == material_id][:8]
        return {"material": material, "knowledge_points": kps, "questions": questions,
                "plan": steps, "runs": runs}

    # ---------- 其它 ----------
    def list_materials(self) -> list[dict]:
        return self.store.list_materials()

    def get_runs(self, limit: int = 30) -> list[dict]:
        return self.store.list_runs(limit)

    def get_run(self, run_id: str) -> dict | None:
        return self.store.get_run(run_id)

    def health(self) -> dict:
        return {"status": "ok", "llm": self.llm.health()}
