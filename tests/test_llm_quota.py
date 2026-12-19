"""全局日调用配额（课程二「限制调用次数、耗时及预算」）专项测试。

硬要求：超限必须返回真实 429，不得被子智能体的降级分支静默吞掉。
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app import server
from app.agents import material_agent
from app.agents.base import Trace
from app.llm import DAILY_CALL_LIMIT, LLMClient, LLMQuotaExceeded, LLMUnavailable
from app.orchestrator import MultiLevelAgent
from app.store import Store

SAMPLE = "函数是组织好的、可以重复使用的一段代码。print 负责把内容显示到屏幕上，它不会改变变量的值。"


class _Resp:
    def __init__(self, text='{"ok": true}'):
        self._text = text

    def read(self):
        return json.dumps({"choices": [{"message": {"content": self._text}}]}).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class QuotaUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "q.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_usage_defaults_and_is_code_counted(self):
        llm = LLMClient(mode="http", ledger=self.store, daily_limit=3)
        u = llm.usage()
        self.assertEqual(u["limit"], 3)
        self.assertEqual(u["used"], 0)
        self.assertEqual(u["remaining"], 3)
        self.assertEqual(u["ledger"], "Store")
        self.assertEqual(u["timeout_s"], 25)
        self.store.record_model_call(u["day"])
        self.store.record_model_call(u["day"])
        self.assertEqual(llm.usage()["used"], 2)
        self.assertEqual(llm.usage()["remaining"], 1)

    def test_every_real_call_is_recorded_and_cap_blocks_request(self):
        llm = LLMClient(mode="http", ledger=self.store, daily_limit=2)
        with mock.patch("app.llm.urllib.request.urlopen", return_value=_Resp()) as u:
            for _ in range(2):
                self.assertEqual(llm.chat_json("sys", "user"), {"ok": True})
            self.assertEqual(u.call_count, 2)
            with self.assertRaises(LLMQuotaExceeded) as ctx:
                llm.chat_json("sys", "user")
            self.assertEqual(ctx.exception.error_code, "DAILY_CALL_LIMIT")
            self.assertEqual(ctx.exception.used, 2)
            self.assertEqual(u.call_count, 2)  # 超限不再发起网络请求
        self.assertEqual(self.store.count_model_calls(time.strftime("%Y-%m-%d")), 2)

    def test_quota_is_per_local_day(self):
        llm = LLMClient(mode="http", ledger=self.store, daily_limit=1)
        self.store.record_model_call("2000-01-01")  # 历史日不应占今天额度
        with mock.patch("app.llm.urllib.request.urlopen", return_value=_Resp()):
            self.assertEqual(llm.chat_json("s", "u"), {"ok": True})
            with self.assertRaises(LLMQuotaExceeded):
                llm.chat_json("s", "u")

    def test_offline_mode_does_not_consume_quota(self):
        llm = LLMClient(mode="offline", ledger=self.store, daily_limit=1)
        with self.assertRaises(LLMUnavailable):
            llm.chat_json("s", "u")
        self.assertEqual(llm.usage()["used"], 0)

    def test_env_override_of_daily_limit(self):
        with mock.patch.dict("os.environ", {"MULTIAGENT_DAILY_CALL_LIMIT": "7"}):
            llm = LLMClient(mode="http", ledger=self.store)
        self.assertEqual(llm.daily_limit, 7)
        self.assertEqual(DAILY_CALL_LIMIT, 300)

    def test_quota_bubbles_instead_of_being_degraded(self):
        """子智能体只捕获 LLMUnavailable/AgentError/ValueError；配额异常必须冒泡。"""
        llm = LLMClient(mode="http", ledger=self.store, daily_limit=0)
        with self.assertRaises(LLMQuotaExceeded):
            material_agent.run(SAMPLE, llm, trace=Trace())

    def test_orchestrator_injects_sqlite_ledger(self):
        a = MultiLevelAgent(Path(self.tmp.name) / "o.db", LLMClient("offline"))
        self.assertIs(a.llm.ledger, a.store)
        self.assertEqual(a.llm.usage()["ledger"], "Store")


class QuotaHttpTests(unittest.TestCase):
    def setUp(self):
        self._agent = server.agent
        self.tmp = tempfile.TemporaryDirectory()
        llm = LLMClient(mode="http", daily_limit=0)
        server.agent = MultiLevelAgent(Path(self.tmp.name) / "s.db", llm)

    def tearDown(self):
        server.agent = self._agent
        self.tmp.cleanup()

    def test_over_quota_returns_real_429(self):
        from fastapi.testclient import TestClient
        c = TestClient(server.app)
        r = c.post("/api/materials", json={"title": "配额", "text": SAMPLE})
        self.assertEqual(r.status_code, 429, r.text)
        self.assertEqual(r.json()["error_code"], "DAILY_CALL_LIMIT")
        self.assertIn("今日模型调用已达上限", r.json()["detail"])

    def test_quota_endpoint_is_observable(self):
        from fastapi.testclient import TestClient
        c = TestClient(server.app)
        r = c.get("/api/llm/quota")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual((d["used"], d["limit"], d["remaining"]), (0, 0, 0))
        self.assertEqual(d["ledger"], "Store")


if __name__ == "__main__":
    unittest.main()
