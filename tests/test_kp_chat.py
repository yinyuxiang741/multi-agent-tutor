"""知识点专属对话测试：每节一条会话 / 历史落库 / 模型带上下文 / 离线兜底 / 清空 / HTTP 入口。"""
import tempfile
import unittest
from pathlib import Path

from app import kp_chat
from app.contracts import AgentError
from app.llm import LLMClient, LLMUnavailable
from app.orchestrator import MultiLevelAgent

SAMPLE = """函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
注意 return 会把计算结果交回调用处，并立刻结束当前函数的执行。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构。
字典用键值对保存数据，通过键可以快速找到对应的值。
"""


class FakeLLM:
    """假模型：记下收到的 messages，返回固定回答；fail=True 时模拟模型挂了。"""
    def __init__(self, reply="模型回答：先看原文那句。", fail=False):
        self.mode = "auto"
        self.reply = reply
        self.fail = fail
        self.calls = []

    def probe(self):
        return not self.fail

    def chat_messages(self, messages, temperature=0.3):
        self.calls.append(messages)
        if self.fail:
            raise LLMUnavailable("connection refused")
        return self.reply


class KpChatBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MultiLevelAgent(Path(self.tmp.name) / "t.db", LLMClient("offline"))
        self.mid = self.agent.ingest(SAMPLE, "Python 基础", True)["material"]["id"]
        self.kps = self.agent.store.get_kps(self.mid)
        self.kp1, self.kp2 = self.kps[0], self.kps[1]

    def tearDown(self):
        self.tmp.cleanup()


class KpChatCoreTest(KpChatBase):
    def test_offline_answer_is_grounded_and_saved_per_kp(self):
        r = kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "这个词是什么意思？")
        self.assertEqual(r["origin"], "rule")
        self.assertTrue(r["degraded"])
        self.assertEqual(r["turn_count"], 1)
        self.assertIn(self.kp1["quote"], r["output"])       # 离线也只引用原文
        self.assertIn(self.kp1["statement"], r["output"])
        self.assertNotIn("资料里没找到", r["output"])        # 泛问「是什么意思」不算问偏

        h1 = kp_chat.kp_history(self.agent.store, self.kp1["id"])
        self.assertEqual([t["role"] for t in h1["turns"]], ["user", "assistant"])
        self.assertEqual(h1["turns"][0]["content"], "这个词是什么意思？")
        self.assertEqual(h1["turn_count"], 1)
        # 每个知识点一条自己的会话：别的节不受影响
        self.assertEqual(kp_chat.kp_history(self.agent.store, self.kp2["id"])["turns"], [])

    def test_offline_admits_when_material_does_not_cover_question(self):
        r = kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "今天晚饭吃什么比较好")
        self.assertEqual(r["origin"], "rule")
        self.assertIn("资料里没找到", r["output"])

    def test_model_gets_facts_and_history(self):
        llm = FakeLLM()
        r1 = kp_chat.kp_ask(self.agent.store, llm, self.kp1["id"], "return 是做什么的？")
        self.assertEqual((r1["origin"], r1["degraded"]), ("model", False))
        self.assertEqual(r1["output"], "模型回答：先看原文那句。")
        first = llm.calls[0]
        self.assertEqual(first[0]["role"], "system")
        self.assertIn("知识点专属陪练", first[0]["content"])
        self.assertIn(self.kp1["quote"], first[0]["content"])   # 事实由系统注入，不让模型回忆
        self.assertEqual(first[-1], {"role": "user", "content": "return 是做什么的？"})

        r2 = kp_chat.kp_ask(self.agent.store, llm, self.kp1["id"], "那它和 print 有什么区别？")
        self.assertEqual(r2["turn_count"], 2)
        second = llm.calls[1]
        roles = [m["role"] for m in second]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])  # 上一轮带进上下文
        self.assertEqual(second[2]["content"], r1["output"])
        self.assertIn(self.kp1["quote"], second[0]["content"])

    def test_model_failure_falls_back_to_rule(self):
        llm = FakeLLM(fail=True)
        r = kp_chat.kp_ask(self.agent.store, llm, self.kp1["id"], "解释一下")
        self.assertEqual((r["origin"], r["degraded"]), ("rule", True))
        self.assertIn("connection refused", r["note"])
        self.assertEqual(r["turn_count"], 1)                    # 降级回答照样落库

    def test_model_http_mode_failure_raises_503(self):
        llm = FakeLLM(fail=True)
        llm.mode = "http"
        with self.assertRaises(AgentError) as cm:
            kp_chat.kp_ask(self.agent.store, llm, self.kp1["id"], "解释一下")
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(kp_chat.kp_history(self.agent.store, self.kp1["id"])["turns"], [])  # 失败不落库

    def test_empty_question_and_unknown_kp(self):
        with self.assertRaises(AgentError) as cm:
            kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "   ")
        self.assertEqual((cm.exception.code, cm.exception.status), ("BAD_REQUEST", 400))
        with self.assertRaises(AgentError) as cm:
            kp_chat.kp_ask(self.agent.store, self.agent.llm, "kp_nope", "hi")
        self.assertEqual((cm.exception.code, cm.exception.status), ("NOT_FOUND", 404))

    def test_clear_keeps_knowledge_point(self):
        kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "第一问")
        kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "第二问")
        r = kp_chat.kp_clear(self.agent.store, self.kp1["id"])
        self.assertEqual(r["deleted"], 4)
        self.assertEqual(kp_chat.kp_history(self.agent.store, self.kp1["id"])["turns"], [])
        self.assertIsNotNone(self.agent.store.get_kp(self.kp1["id"]))

    def test_index_groups_by_material_with_counts(self):
        kp_chat.kp_ask(self.agent.store, self.agent.llm, self.kp1["id"], "问一句")
        d = kp_chat.kp_index(self.agent.store, FakeLLM())
        self.assertEqual(d["total"], len(self.kps))
        self.assertEqual(d["with_chat"], 1)
        self.assertTrue(d["model_online"])
        self.assertEqual(len(d["materials"]), 1)
        first = d["materials"][0]["kps"][0]
        for key in ("id", "idx", "title", "statement", "quote", "turns"):
            self.assertIn(key, first)
        self.assertEqual(first["turns"], 1)
        self.assertFalse(kp_chat.kp_index(self.agent.store, LLMClient("offline"))["model_online"])


class KpChatHttpTest(KpChatBase):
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

    def test_kp_chat_endpoints_roundtrip(self):
        d = self.c.get("/api/fused/kps")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(d.json()["total"], len(self.kps))

        ask = self.c.post(f"/api/fused/kps/{self.kp1['id']}/ask", json={"question": "这个点怎么理解？"})
        self.assertEqual(ask.status_code, 200, ask.text)
        self.assertEqual(ask.json()["origin"], "rule")           # 测试环境是 offline
        self.assertEqual(ask.json()["turn_count"], 1)

        chat = self.c.get(f"/api/fused/kps/{self.kp1['id']}/chat")
        self.assertEqual([t["role"] for t in chat.json()["turns"]], ["user", "assistant"])

        empty = self.c.post(f"/api/fused/kps/{self.kp1['id']}/ask", json={"question": "  "})
        self.assertEqual(empty.status_code, 400, empty.text)
        self.assertIn("detail", empty.json())

        gone = self.c.post("/api/fused/kps/kp_nope/ask", json={"question": "hi"})
        self.assertEqual(gone.status_code, 404)

        clr = self.c.delete(f"/api/fused/kps/{self.kp1['id']}/chat")
        self.assertEqual(clr.status_code, 200, clr.text)
        self.assertEqual(self.c.get(f"/api/fused/kps/{self.kp1['id']}/chat").json()["turns"], [])

    def test_page_has_restored_kp_workbench_and_zoom(self):
        html = self.c.get("/").text
        for word in ("知识点对话", "每节一条自己的对话", "kp-zoom", "放大", "恢复", "kp-chat-list"):
            self.assertIn(word, html)


if __name__ == "__main__":
    unittest.main()
