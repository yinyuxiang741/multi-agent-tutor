"""多级学习智能体回归测试：离线规则 + 模型降级 + 全流程 + HTTP 冒烟。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import offline_nlp as off  # noqa: E402
from app.contracts import AgentError, quote_in_source, validate_kp, validate_question  # noqa: E402
from app.llm import LLMClient, LLMUnavailable  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402

SAMPLE = """在 Python 中，函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
return 负责把计算结果交回给调用函数的地方，并立刻结束当前函数的执行。
如果函数里没有执行 return 语句，这个函数会返回 None。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。
字典用键值对保存数据，通过键可以快速找到对应的值。
循环用于重复执行一段代码，for 循环适合遍历列表和字典。
条件语句根据判断结果选择执行哪一段代码，if 后面跟判断条件。"""


class FakeLLM:
    """可控的假模型：按预设返回或抛错，用来测降级与拒收。"""

    def __init__(self, replies=None, fail=False):
        self.replies = list(replies or [])
        self.fail = fail
        self.online = True
        self.mode = "http"

    def chat_json(self, system, user):
        if self.fail:
            raise LLMUnavailable("模拟模型不可用")
        if not self.replies:
            raise LLMUnavailable("没有更多预设回复")
        return self.replies.pop(0)

    def health(self):
        return {"mode": self.mode, "online": self.online}


class OfflineExtractTest(unittest.TestCase):
    def test_kps_grounded_and_named(self):
        kps = off.extract_kps(SAMPLE)
        self.assertGreaterEqual(len(kps), 6)
        titles = [k["title"] for k in kps]
        self.assertIn("print", titles)
        self.assertIn("return", titles)
        self.assertIn("变量", titles)
        for kp in kps:
            self.assertTrue(quote_in_source(kp["quote"], SAMPLE), kp["title"])
            validate_kp(kp, SAMPLE)

    def test_fake_quote_rejected(self):
        bad = {"title": "x", "statement": "编的", "quote": "这句话原文里根本没有", "difficulty": 1}
        with self.assertRaises(AgentError) as cm:
            validate_kp(bad, SAMPLE)
        self.assertEqual(cm.exception.code, "UNGROUNDED_KP")

    def test_questions_cover_cloze_and_targeted(self):
        kps = off.extract_kps(SAMPLE)
        titles = [k["title"] for k in kps]
        for i, kp in enumerate(kps):
            qs = off.make_questions(kp, i, titles)
            types = [q["type"] for q in qs]
            self.assertIn("cloze", types)
            self.assertEqual(len(qs), 2)
            for q in qs:
                q = validate_question(q)
                if q["type"] == "cloze":
                    self.assertIn("____", q["stem"])
                    self.assertIn(q["answer"], kp["quote"])
                if q["type"] == "choice":
                    self.assertIn(q["answer"], q["options"])
                    self.assertGreaterEqual(len(q["options"]), 2)

    def test_empty_or_noise_text(self):
        self.assertEqual(off.extract_kps("短"), [])
        self.assertEqual(off.extract_kps("1234567890"), [])


class GradingTest(unittest.TestCase):
    def setUp(self):
        self.kp = off.extract_kps(SAMPLE)[1]  # print
        self.qs = off.make_questions(self.kp, 0, ["print", "return"])

    def test_cloze_grade(self):
        q = next(x for x in self.qs if x["type"] == "cloze")
        self.assertEqual(off.grade_answer(q, "print")["verdict"], "correct")
        self.assertEqual(off.grade_answer(q, " print ")["verdict"], "correct")
        self.assertEqual(off.grade_answer(q, "return")["verdict"], "wrong")
        self.assertEqual(off.grade_answer(q, "")["error_type"], "未作答")

    def test_short_partial_and_wrong(self):
        q = next(x for x in self.qs if x["type"] == "short")
        self.assertEqual(off.grade_answer(q, self.kp["statement"])["verdict"], "correct")
        self.assertEqual(off.grade_answer(q, "随便写点东西")["verdict"], "wrong")

    def test_judge_and_choice(self):
        judge = off.make_questions(self.kp, 2, ["print", "return"])[1]
        self.assertEqual(judge["type"], "judge")
        self.assertEqual(off.grade_answer(judge, judge["answer"])["verdict"], "correct")
        wrong = "错" if judge["answer"] == "对" else "对"
        self.assertEqual(off.grade_answer(judge, wrong)["verdict"], "wrong")
        choice = off.make_questions(self.kp, 1, ["print", "return"])[1]
        self.assertEqual(choice["type"], "choice")
        self.assertEqual(off.grade_answer(choice, choice["answer"])["verdict"], "correct")
        self.assertEqual(off.grade_answer(choice, "A")["verdict"] in ("correct", "wrong"), True)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MultiLevelAgent(Path(self.tmp.name) / "t.db", LLMClient("offline"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_ingest_creates_kps_and_questions(self):
        res = self.agent.ingest(SAMPLE, "测试资料")
        self.assertGreaterEqual(len(res["knowledge_points"]), 6)
        self.assertEqual(len(res["questions"]), len(res["knowledge_points"]) * 2)
        self.assertTrue(res["run"]["degraded"])
        self.assertEqual(res["run"]["mode"], "offline")
        self.assertEqual({s["agent"] for s in res["run"]["steps"]}, {"material_agent", "question_agent"})
        # 对外题目不带答案
        for q in res["questions"]:
            self.assertNotIn("answer", q)

    def test_answer_updates_mastery_and_plan(self):
        res = self.agent.ingest(SAMPLE, "测试资料")
        mid = res["material"]["id"]
        kp_id = res["knowledge_points"][0]["id"]
        cloze = next(q for q in res["questions"] if q["kp_id"] == kp_id and q["type"] == "cloze")
        wrong = self.agent.submit_answer(cloze["id"], "肯定不对的答案")
        self.assertEqual(wrong["grade"]["verdict"], "wrong")
        self.assertEqual(wrong["mastery"]["attempts"], 1)
        self.assertEqual(wrong["mastery"]["mastery"], 0.0)
        # 正确答案来自知识点标题
        title = res["knowledge_points"][0]["title"]
        right = self.agent.submit_answer(cloze["id"], title)
        self.assertEqual(right["grade"]["verdict"], "correct")
        self.assertEqual(right["mastery"]["mastery"], 0.5)
        self.assertEqual(right["mastery"]["attempts"], 2)
        plan = self.agent.plan(mid)["steps"]
        self.assertEqual(plan[0]["kp_id"], kp_id)  # 正确率最低的排最前

    def test_explain_and_runs(self):
        res = self.agent.ingest(SAMPLE, "测试资料")
        mid = res["material"]["id"]
        kp = res["knowledge_points"][0]
        ex = self.agent.explain(kp["id"])
        self.assertIn(kp["statement"], ex["explanation"])
        self.assertTrue(ex["degraded"])
        runs = self.agent.get_runs()
        self.assertGreaterEqual(len(runs), 2)
        detail = self.agent.detail(mid)
        self.assertEqual(len(detail["knowledge_points"]), len(res["knowledge_points"]))
        self.assertTrue(detail["plan"])

    def test_regenerate_keeps_answered_questions(self):
        res = self.agent.ingest(SAMPLE, "测试资料")
        mid = res["material"]["id"]
        q0 = res["questions"][0]
        self.agent.submit_answer(q0["id"], "x")
        out = self.agent.generate_questions(mid)
        self.assertGreater(out["added"], 0)
        ids = {q["id"] for q in self.agent.detail(mid)["questions"]}
        self.assertIn(q0["id"], ids)

    def test_empty_text_rejected(self):
        with self.assertRaises(AgentError):
            self.agent.ingest("   ", "空")


class FallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_llm_down_falls_back(self):
        agent = MultiLevelAgent(Path(self.tmp.name) / "a.db", FakeLLM(fail=True))
        res = agent.ingest(SAMPLE, "资料")
        self.assertTrue(res["run"]["degraded"])
        self.assertEqual(res["run"]["mode"], "offline")
        self.assertGreaterEqual(len(res["knowledge_points"]), 6)

    def test_llm_hallucinated_quote_rejected(self):
        bad = {"summary": "x", "knowledge_points": [
            {"title": "假点", "statement": "原文没有", "quote": "完全编造的依据", "difficulty": 1, "prerequisites": []}]}
        agent = MultiLevelAgent(Path(self.tmp.name) / "b.db", FakeLLM(replies=[bad]))
        res = agent.ingest(SAMPLE, "资料", auto_questions=False)
        self.assertTrue(res["run"]["degraded"])
        self.assertNotIn("假点", [k["title"] for k in res["knowledge_points"]])
        self.assertTrue(all(quote_in_source(k["quote"], SAMPLE) for k in res["knowledge_points"]))

    def test_llm_valid_output_used(self):
        kp_llm = {"title": "print", "statement": "print 把内容显示到屏幕上。",
                  "quote": "print 负责把内容显示到屏幕上，它不会改变变量的值。", "difficulty": 1, "prerequisites": []}
        mat_reply = {"summary": "讲 print 与 return", "knowledge_points": [kp_llm]}
        q_reply = {"questions": [
            {"kp_title": "print", "type": "cloze", "stem": "print 负责把内容显示到____上。", "options": [],
             "answer": "屏幕", "explanation": "原文说显示到屏幕上", "difficulty": 1},
            {"kp_title": "print", "type": "judge", "stem": "判断正误：print 会改变变量的值。", "options": [],
             "answer": "错", "explanation": "原文说不会改变", "difficulty": 1},
        ]}
        agent = MultiLevelAgent(Path(self.tmp.name) / "c.db", FakeLLM(replies=[mat_reply, q_reply]))
        res = agent.ingest(SAMPLE, "资料")
        self.assertEqual(res["run"]["mode"], "llm")
        self.assertEqual([k["title"] for k in res["knowledge_points"]], ["print"])
        self.assertEqual(len(res["questions"]), 2)
        self.assertTrue(all(q["origin"] == "llm" for q in res["questions"]))

    def test_llm_bad_question_falls_back_per_kp(self):
        mat_reply = {"summary": "x", "knowledge_points": [
            {"title": "print", "statement": "print 负责把内容显示到屏幕上。",
             "quote": "print 负责把内容显示到屏幕上，它不会改变变量的值。", "difficulty": 1, "prerequisites": []}]}
        q_reply = {"questions": [{"kp_title": "print", "type": "cloze", "stem": "没有空位", "options": [],
                                  "answer": "屏幕", "explanation": "", "difficulty": 1}]}
        agent = MultiLevelAgent(Path(self.tmp.name) / "d.db", FakeLLM(replies=[mat_reply, q_reply]))
        res = agent.ingest(SAMPLE, "资料")
        self.assertTrue(res["run"]["degraded"])
        self.assertEqual(len(res["questions"]), 2)
        self.assertTrue(all(q["origin"] == "offline" for q in res["questions"]))


class ServerTest(unittest.TestCase):
    def test_http_smoke(self):
        from fastapi.testclient import TestClient
        from app import server
        with tempfile.TemporaryDirectory() as d:
            server.agent = MultiLevelAgent(Path(d) / "s.db", LLMClient("offline"))
            c = TestClient(server.app)
            self.assertEqual(c.get("/api/health").status_code, 200)
            self.assertEqual(c.get("/").status_code, 200)
            r = c.post("/api/materials", json={"title": "HTTP", "text": SAMPLE})
            self.assertEqual(r.status_code, 200, r.text)
            mid = r.json()["material"]["id"]
            q = r.json()["questions"][0]
            a = c.post(f"/api/questions/{q['id']}/answer", json={"answer": "x"})
            self.assertEqual(a.status_code, 200)
            self.assertIn(a.json()["grade"]["verdict"], ("correct", "partial", "wrong"))
            self.assertEqual(c.get(f"/api/materials/{mid}").status_code, 200)
            self.assertEqual(c.get(f"/api/materials/{mid}/plan").status_code, 200)
            self.assertEqual(c.get("/api/materials/nope").status_code, 404)
            self.assertEqual(c.post("/api/materials", json={"title": "x", "text": "  "}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
