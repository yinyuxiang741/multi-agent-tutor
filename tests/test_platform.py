"""平台统一层（院长层）测试：技能读写 / 生成 / 学科助手四模式 / 专家团总览 / HTTP。"""
import os
import tempfile
import unittest
from pathlib import Path

from app import dean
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


class DeanTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("MULTIAGENT_SKILLS_DIR")
        os.environ["MULTIAGENT_SKILLS_DIR"] = str(Path(self.tmp.name) / "skills")
        self.agent = MultiLevelAgent(Path(self.tmp.name) / "t.db", LLMClient("offline"))
        res = self.agent.ingest(SAMPLE, "Python 基础", True)
        self.mid = res["material"]["id"]

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("MULTIAGENT_SKILLS_DIR", None)
        else:
            os.environ["MULTIAGENT_SKILLS_DIR"] = self._old_env
        self.tmp.cleanup()


class SkillFileTest(DeanTestBase):
    def test_generate_creates_skill_file(self):
        r = dean.generate_skill(self.agent.store, self.mid, "Python")
        self.assertEqual(r["name"], "python-yyx")
        p = Path(r["path"])
        self.assertTrue(p.exists())
        md = p.read_text(encoding="utf-8")
        self.assertTrue(md.startswith("---"))
        self.assertIn("name: python-yyx", md)
        self.assertIn("## 运行约束", md)
        self.assertIn("## 七、知识地图", md)
        self.assertIn("## 八、概念断点清单", md)
        self.assertIn("## 九、高频失分点", md)
        self.assertIn("不自动触发", md)
        # 描述里不得出现触发词引导
        desc = next(l for l in md.splitlines() if l.startswith("description:"))
        self.assertNotIn("当用户", desc)
        self.assertNotIn("触发词", desc)
        self.assertGreaterEqual(r["counts"]["knowledge_map"], 3)
        self.assertGreaterEqual(r["counts"]["breakpoints"], 3)

    def test_duplicate_skill_requires_overwrite(self):
        dean.generate_skill(self.agent.store, self.mid, "Python")
        with self.assertRaises(AgentError) as ctx:
            dean.generate_skill(self.agent.store, self.mid, "Python")
        self.assertEqual(ctx.exception.code, "SKILL_EXISTS")
        self.assertEqual(ctx.exception.status, 409)
        r2 = dean.generate_skill(self.agent.store, self.mid, "Python", overwrite=True)
        self.assertEqual(r2["name"], "python-yyx")

    def test_too_thin_material_rejected(self):
        res = self.agent.ingest("函数是组织好的、可以重复使用的一段代码。", "很短", False)
        self.assertLess(len(res["knowledge_points"]), 3)
        with self.assertRaises(AgentError) as ctx:
            dean.generate_skill(self.agent.store, res["material"]["id"], "化学")
        self.assertEqual(ctx.exception.code, "TOO_THIN")

    def test_list_and_get_skill(self):
        dean.generate_skill(self.agent.store, self.mid, "Python")
        items = dean.list_skills()
        names = [s["name"] for s in items]
        self.assertIn("python-yyx", names)
        item = next(s for s in items if s["name"] == "python-yyx")
        self.assertEqual(item["kind"], "subject")
        d = dean.get_skill("python-yyx")
        self.assertIn("knowledge_map", d["digest"])
        self.assertGreaterEqual(len(d["digest"]["breakpoints"]), 3)
        self.assertEqual([m["key"] for m in d["modes"]], ["concept", "practice", "diagnose", "review"])

    def test_get_skill_rejects_bad_name_and_missing(self):
        with self.assertRaises(AgentError) as ctx:
            dean.get_skill("../etc/passwd")
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        with self.assertRaises(AgentError) as ctx2:
            dean.get_skill("nope-yyx")
        self.assertEqual(ctx2.exception.code, "NOT_FOUND")


class AssistantTest(DeanTestBase):
    def setUp(self):
        super().setUp()
        dean.generate_skill(self.agent.store, self.mid, "Python")

    def test_concept_mode(self):
        r = dean.assistant_reply(self.agent.store, "python-yyx", "concept", "函数 是什么")
        self.assertEqual(r["mode"], "concept")
        titles = [b["title"] for b in r["blocks"]]
        self.assertEqual(titles[0], "一句话")
        self.assertTrue(all(b["text"] for b in r["blocks"]))
        self.assertIsNone(r["question"])

    def test_concept_mode_unknown_topic_lists_map(self):
        r = dean.assistant_reply(self.agent.store, "python-yyx", "concept", "量子力学")
        self.assertIn("先选一个点", r["blocks"][0]["title"])

    def test_practice_returns_public_question_without_answer(self):
        r = dean.assistant_reply(self.agent.store, "python-yyx", "practice", "函数")
        q = r["question"]
        self.assertIsNotNone(q)
        self.assertEqual(set(q.keys()), {"id", "type", "type_label", "stem", "options", "kp_title"})
        self.assertNotIn("answer", q)
        real = self.agent.store.get_question(q["id"])
        self.assertEqual(q["stem"], real["stem"])
        # 提交作答走原有批改接口
        ans = self.agent.submit_answer(q["id"], "函数是组织好的、可以重复使用的一段代码")
        self.assertIn(ans["grade"]["verdict"], ("correct", "partial", "wrong"))

    def test_diagnose_and_review(self):
        d = dean.assistant_reply(self.agent.store, "python-yyx", "diagnose", "")
        self.assertTrue(any("诊断" in b["title"] for b in d["blocks"]))
        r = dean.assistant_reply(self.agent.store, "python-yyx", "review", "")
        self.assertTrue(any("知识地图" in b["title"] for b in r["blocks"]))
        self.assertTrue(any("断点" in b["title"] for b in r["blocks"]))

    def test_concept_falls_back_to_skill_map(self):
        d = Path(os.environ["MULTIAGENT_SKILLS_DIR"]) / "geo-test-yyx"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            "---\nname: geo-test-yyx\ndescription: 地理一对一辅导流程手册\nversion: 1.0\n---\n"
            "# geo-test-yyx · 地理学习助手\n\n## 七、知识地图\n"
            "- 角度不整合：上下地层产状不一致，成角度相交，存在地层缺失。\n",
            encoding="utf-8")
        r = dean.assistant_reply(self.agent.store, "geo-test-yyx", "concept", "角度不整合")
        self.assertEqual(r["blocks"][0]["title"], "一句话")
        self.assertIn("产状不一致", r["blocks"][0]["text"])

    def test_bad_mode_and_missing_skill(self):
        with self.assertRaises(AgentError) as ctx:
            dean.assistant_reply(self.agent.store, "python-yyx", "xxx", "")
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        with self.assertRaises(AgentError) as ctx2:
            dean.assistant_reply(self.agent.store, "missing-yyx", "review", "")
        self.assertEqual(ctx2.exception.code, "NOT_FOUND")


class OverviewTest(DeanTestBase):
    def test_overview_structure(self):
        dean.generate_skill(self.agent.store, self.mid, "Python")
        ov = dean.overview(self.agent.store, {"version": 1, "episodes": 2})
        self.assertEqual(ov["user"], "学生本人")
        self.assertEqual(len(ov["groups"]), 6)
        self.assertEqual([g["order"] for g in ov["groups"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual(ov["stats"]["materials"], 1)
        self.assertGreaterEqual(ov["stats"]["skills"], 1)
        self.assertTrue(any(g["id"] == "audit" and "策略 v1" in g["live"] for g in ov["groups"]))
        self.assertTrue(any(g["id"] == "research" and g["status"] == "预留" for g in ov["groups"]))
        self.assertTrue(ov["pipeline"])


class PlatformHttpTest(DeanTestBase):
    def test_http_flow(self):
        from fastapi.testclient import TestClient
        from app import server

        old_agent = server.agent
        server.agent = self.agent
        try:
            c = TestClient(server.app)
            self.assertEqual(c.get("/").status_code, 200)
            self.assertIn("学科技能", c.get("/tutor").text)
            self.assertEqual(c.get("/api/platform/overview").status_code, 200)
            r = c.post("/api/skills/generate", json={"material_id": self.mid, "subject": "Python"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["name"], "python-yyx")
            self.assertEqual(c.get("/api/skills").status_code, 200)
            self.assertEqual(c.get("/api/skills/python-yyx").status_code, 200)
            self.assertEqual(c.get("/api/skills/nope").status_code, 404)
            self.assertEqual(c.post("/api/skills/generate", json={"material_id": self.mid, "subject": "Python"}).status_code, 409)
            a = c.post("/api/assistant/ask", json={"skill": "python-yyx", "mode": "practice", "message": "函数"})
            self.assertEqual(a.status_code, 200, a.text)
            self.assertIsNotNone(a.json()["question"])
            self.assertEqual(c.post("/api/assistant/ask", json={"skill": "python-yyx", "mode": "bad"}).status_code, 400)
        finally:
            server.agent = old_agent


if __name__ == "__main__":
    unittest.main()
