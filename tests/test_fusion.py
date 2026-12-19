"""融合层测试：错题复习 / 学习计时 / 待办 / 记录 / 今日建议 / 融合子智能体清单 / HTTP 入口。"""
import tempfile
import time
import unittest
from pathlib import Path

from app import fusion
from app.agents import AGENTS, get_agent
from app.contracts import AgentError
from app.llm import LLMClient
from app.orchestrator import MultiLevelAgent

SAMPLE = """函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
注意 return 会把计算结果交回调用处，并立刻结束当前函数的执行。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构。
字典用键值对保存数据，通过键可以快速找到对应的值。
"""


class FusionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MultiLevelAgent(Path(self.tmp.name) / "t.db", LLMClient("offline"))
        res = self.agent.ingest(SAMPLE, "Python 基础", True)
        self.mid = res["material"]["id"]
        qs = self.agent.store.get_questions(self.mid)
        self.cloze = next(q for q in qs if q["type"] == "cloze")

    def tearDown(self):
        self.tmp.cleanup()


class ReviewAgentTest(FusionBase):
    def test_wrong_answer_enters_mistake_book_due_today(self):
        r = self.agent.submit_answer(self.cloze["id"], "完全不沾边的答案")
        self.assertEqual(r["mistake"]["action"], "added")
        s = self.agent.store.mistake_stats()
        self.assertEqual((s["total"], s["pending"], s["due"], s["mastered"]), (1, 1, 1, 0))
        items = get_agent("review").run(self.agent.store, due_only=True)["items"]
        self.assertEqual(len(items), 1)
        self.assertNotIn("answer", items[0]["question"])  # 公开题目字段不带答案
        self.assertEqual(items[0]["wrong_count"], 1)
        self.assertTrue(items[0]["is_due"])

    def test_three_correct_in_a_row_makes_mastered(self):
        qid, ans = self.cloze["id"], self.cloze["answer"]
        self.agent.submit_answer(qid, "错")
        a1 = self.agent.submit_answer(qid, ans)["mistake"]
        self.assertEqual(a1["action"], "advanced")
        self.assertEqual(a1["mistake"]["stage"], 1)
        self.assertGreater(a1["mistake"]["due_at"], time.time())
        a2 = self.agent.submit_answer(qid, ans)["mistake"]
        self.assertEqual((a2["action"], a2["mistake"]["stage"]), ("advanced", 2))
        a3 = self.agent.submit_answer(qid, ans)["mistake"]
        self.assertEqual(a3["action"], "mastered")
        self.assertEqual(a3["mistake"]["mastered"], 1)
        s = self.agent.store.mistake_stats()
        self.assertEqual((s["pending"], s["due"], s["mastered"]), (0, 0, 1))

    def test_wrong_again_resets_stage_and_due_now(self):
        qid, ans = self.cloze["id"], self.cloze["answer"]
        self.agent.submit_answer(qid, "错")
        self.agent.submit_answer(qid, ans)
        r = self.agent.submit_answer(qid, "又错了")["mistake"]
        self.assertEqual(r["action"], "reset")
        m = r["mistake"]
        self.assertEqual((m["stage"], m["wrong_count"], m["mastered"]), (0, 2, 0))
        self.assertLessEqual(m["due_at"], time.time() + 1)

    def test_mark_mastered_and_remove(self):
        self.agent.submit_answer(self.cloze["id"], "错")
        mid = self.agent.store.get_mistake_by_question(self.cloze["id"])["id"]
        self.assertTrue(get_agent("review").mark_mastered(self.agent.store, mid))
        self.assertEqual(self.agent.store.mistake_stats()["mastered"], 1)
        self.assertTrue(get_agent("review").remove(self.agent.store, mid))
        self.assertFalse(get_agent("review").remove(self.agent.store, mid))


class StudyAgentTest(FusionBase):
    def test_tick_accumulates_and_caps(self):
        st = get_agent("study").tick(self.agent.store, 90)
        self.assertEqual(st["today_minutes"], 1.5)
        st = get_agent("study").tick(self.agent.store, 99999)  # 单次封顶 30 分钟
        self.assertEqual(st["today_minutes"], 31.5)
        self.assertEqual(st["days"], 1)
        self.assertGreaterEqual(st["streak"], 1)

    def test_stats_on_empty_store(self):
        st = get_agent("study").stats(self.agent.store)
        self.assertEqual((st["today_minutes"], st["streak"], st["days"]), (0.0, 0, 0))


class TaskAgentTest(FusionBase):
    def test_crud_and_validation(self):
        task = get_agent("task").add(self.agent.store, "复习第三章", due="2026-12-31")
        self.assertEqual(task["state"], "todo")
        self.assertEqual(get_agent("task").run(self.agent.store)["open"], 1)
        done = get_agent("task").update(self.agent.store, task["id"], state="done")
        self.assertEqual(done["state"], "done")
        self.assertEqual(get_agent("task").run(self.agent.store)["open"], 0)
        with self.assertRaises(AgentError) as cm:
            get_agent("task").update(self.agent.store, task["id"], state="finished")
        self.assertEqual(cm.exception.code, "BAD_REQUEST")
        with self.assertRaises(AgentError) as cm2:
            get_agent("task").add(self.agent.store, "  ")
        self.assertEqual(cm2.exception.code, "BAD_REQUEST")
        with self.assertRaises(AgentError):
            get_agent("task").add(self.agent.store, "坏日期", due="12/31")
        get_agent("task").remove(self.agent.store, task["id"])
        with self.assertRaises(AgentError) as cm3:
            get_agent("task").remove(self.agent.store, task["id"])
        self.assertEqual(cm3.exception.code, "NOT_FOUND")


class NoteAgentTest(FusionBase):
    def test_add_list_remove(self):
        n = get_agent("note").add(self.agent.store, "今天记住了 return 会立刻结束函数")
        items = get_agent("note").run(self.agent.store)["items"]
        self.assertEqual(items[0]["id"], n["id"])
        with self.assertRaises(AgentError):
            get_agent("note").add(self.agent.store, "   ")
        get_agent("note").remove(self.agent.store, n["id"])
        with self.assertRaises(AgentError):
            get_agent("note").remove(self.agent.store, n["id"])


class TodayTest(FusionBase):
    def test_today_composes_recommendation_and_stats(self):
        d = fusion.today(self.agent.store)
        self.assertIsNotNone(d["recommend"])
        self.assertTrue(d["recommend"]["kp_title"])
        self.assertGreaterEqual(len(d["alternatives"]), 1)
        self.assertEqual(d["stats"]["materials"], 1)
        self.assertGreater(d["stats"]["kps_total"], 0)
        self.assertEqual(d["stats"]["kps_done"], 0)
        self.assertEqual(d["review"]["due"], 0)
        self.assertIn("今天先学", d["suggestion"])
        self.assertEqual(d["user"], "学生本人")

    def test_today_empty_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = MultiLevelAgent(Path(tmp) / "e.db", LLMClient("offline"))
            d = fusion.today(a.store)
            self.assertIsNone(d["recommend"])
            self.assertEqual(d["alternatives"], [])
            self.assertIn("还没有资料", d["suggestion"])

    def test_catalog_lists_fused_agents(self):
        c = fusion.catalog()
        self.assertEqual(c["total"], len(AGENTS))
        ids = {a["id"] for a in c["agents"]}
        self.assertEqual(ids, set(AGENTS))
        origins = {a["origin"] for a in c["agents"]}
        self.assertIn("知序学习台（并入）", origins)
        self.assertIn("多级学习智能体", origins)


class FusionHttpTest(FusionBase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app import server
        self.server = server
        self._old_agent = server.agent
        server.agent = self.agent
        self.c = TestClient(server.app)

    def tearDown(self):
        self.server.agent = self._old_agent
        super().tearDown()

    def test_page_is_single_fused_app(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        for word in ("知序", "错题复习", "学科技能", "专家团", "自我迭代", "学科助手"):
            self.assertIn(word, r.text)
        self.assertEqual(self.c.get("/tutor").status_code, 200)
        # 旧的门户 / 反代已下线（去其糟粕）
        self.assertEqual(self.c.get("/learn/").status_code, 404)

    def test_today_and_agents(self):
        r = self.c.get("/api/fused/today")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertIn("recommend", d)
        self.assertIn("alternatives", d)
        self.assertEqual(d["stats"]["materials"], 1)
        a = self.c.get("/api/fused/agents").json()
        self.assertEqual(a["total"], 11)

    def test_answer_wrong_creates_mistake_visible_in_review(self):
        r = self.c.post(f"/api/questions/{self.cloze['id']}/answer", json={"answer": "完全不对"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["mistake"]["action"], "added")
        m = self.c.get("/api/fused/mistakes?due=1").json()
        self.assertEqual(len(m["items"]), 1)
        self.assertNotIn("answer", m["items"][0]["question"])
        mid = m["items"][0]["id"]
        master = self.c.post(f"/api/fused/mistakes/{mid}/master")
        self.assertEqual(master.status_code, 200, master.text)
        self.assertEqual(master.json()["stats"]["mastered"], 1)
        self.assertEqual(self.c.delete(f"/api/fused/mistakes/{mid}").status_code, 200)
        self.assertEqual(self.c.delete(f"/api/fused/mistakes/{mid}").status_code, 404)

    def test_tasks_notes_study_endpoints(self):
        t = self.c.post("/api/fused/tasks", json={"title": "复习错题", "due": "2026-12-31"})
        self.assertEqual(t.status_code, 200, t.text)
        tid = t.json()["id"]
        self.assertEqual(self.c.get("/api/fused/tasks").json()["open"], 1)
        p = self.c.patch(f"/api/fused/tasks/{tid}", json={"state": "done"})
        self.assertEqual(p.json()["state"], "done")
        self.assertEqual(self.c.delete(f"/api/fused/tasks/{tid}").status_code, 200)

        n = self.c.post("/api/fused/notes", json={"content": "记住：先复习再学新的"})
        self.assertEqual(n.status_code, 200, n.text)
        nid = n.json()["id"]
        self.assertEqual(self.c.get("/api/fused/notes").json()["items"][0]["id"], nid)
        self.assertEqual(self.c.delete(f"/api/fused/notes/{nid}").status_code, 200)

        s = self.c.post("/api/fused/study/tick", json={"seconds": 60})
        self.assertEqual(s.status_code, 200, s.text)
        self.assertEqual(s.json()["today_minutes"], 1.0)
        self.assertEqual(self.c.get("/api/fused/study/stats").json()["today_minutes"], 1.0)


if __name__ == "__main__":
    unittest.main()
