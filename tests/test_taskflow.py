"""任务状态机 / 审核层 / 审批闸门测试（课程第 2 项）。

覆盖：审核层三类判定、状态流转与守卫、返工上限、审批指纹、人工接管与主动停止、
删除只收取消、真实业务闭环（审核—返工—再审核）、工具权限声明、HTTP 往返。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import auditor, taskflow  # noqa: E402
from app.agents import AGENTS, PERMISSIONS, permissions_for  # noqa: E402
from app.contracts import AgentError  # noqa: E402
from app.llm import LLMClient  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402
from app.store import Store  # noqa: E402

SAMPLE = """函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
return 负责把计算结果交回给调用函数的地方，并立刻结束当前函数的执行。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。"""


def _artifact(source=SAMPLE):
    return {"kind": "questions", "source": source,
            "items": [{"type": "short", "stem": "函数是什么？", "options": [],
                       "answer": "可重复使用的一段代码", "explanation": "依据原文：函数是组织好的、可以重复使用的一段代码。",
                       "quote": "函数是组织好的、可以重复使用的一段代码。"}],
            "output": "共 1 个知识点、1 道题，带逐字原文依据。", "origin": "offline"}


class FlowBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        self.flow = taskflow.TaskFlow(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def new(self, text=SAMPLE, title="函数小测"):
        return self.flow.create(title, text)

    def run_to_delivered(self, text=SAMPLE):
        t = self.new(text)
        return self.flow.run(t["id"])


class AuditorTest(unittest.TestCase):
    """审核层：纯规则、零模型调用，三类判定可检验。"""

    def test_clean_artifact_passes(self):
        r = auditor.review(_artifact())
        self.assertEqual(r["verdict"], "pass")
        self.assertTrue(all(r["checks"].values()))
        self.assertFalse(r["model_used"])
        self.assertEqual(r["origin"], "rule")

    def test_fabricated_quote_fails_hard(self):
        a = _artifact()
        a["items"][0]["quote"] = "这句是凭空编出来的依据，原文里根本没有。"
        r = auditor.review(a)
        self.assertEqual(r["verdict"], "fail")
        self.assertFalse(r["checks"]["quote_grounded"])
        self.assertGreaterEqual(r["hard_count"], 1)
        self.assertIn("quote_grounded", [i["code"] for i in r["issues"]])

    def test_invalid_answer_fails_hard(self):
        a = _artifact()
        a["items"][0]["type"] = "not_a_type"
        r = auditor.review(a)
        self.assertEqual(r["verdict"], "fail")
        self.assertFalse(r["checks"]["answer_valid"])

    def test_missing_explanation_is_rework_not_fail(self):
        a = _artifact()
        a["items"][0].pop("explanation")
        r = auditor.review(a)
        self.assertEqual(r["verdict"], "rework")
        self.assertEqual(r["hard_count"], 0)
        self.assertGreaterEqual(r["soft_count"], 1)
        self.assertFalse(r["checks"]["explanation_present"])

    def test_internal_marker_is_hard_blocked(self):
        a = _artifact()
        a["output"] += " <<错题>> SANDBOX_TIMEOUT"
        r = auditor.review(a)
        self.assertEqual(r["verdict"], "fail")
        self.assertFalse(r["checks"]["no_internal_marker"])

    def test_empty_artifact_and_check_levels(self):
        r = auditor.review(None)
        self.assertEqual(r["verdict"], "fail")
        self.assertFalse(r["checks"]["artifact_present"])
        self.assertIn("quote_grounded", auditor.CHECK_LEVEL)
        self.assertEqual(auditor.CHECK_LEVEL["quote_grounded"], "hard")
        self.assertEqual(auditor.permissions()["llm"], False)


class GuardTest(FlowBase):
    """状态迁移守卫：不靠模型回忆，一律代码算。"""

    def test_create_starts_at_received_with_event(self):
        t = self.new()
        self.assertEqual(t["status"], "received")
        ev = self.flow.events(t["id"])
        self.assertEqual(ev[-1]["action"], "create")
        self.assertIsNone(ev[-1]["from_status"])

    def test_illegal_transition_409(self):
        t = self.new()
        with self.assertRaises(AgentError) as c:
            self.flow.act(t["id"], "submit")
        self.assertEqual(c.exception.status, 409)
        self.assertEqual(c.exception.code, "ILLEGAL_TRANSITION")

    def test_submit_requires_execution_evidence(self):
        t = self.new()
        self.flow.act(t["id"], "plan")
        self.flow.act(t["id"], "execute")
        with self.assertRaises(AgentError) as c:
            self.flow.act(t["id"], "submit", evidence={"items": 0})
        self.assertEqual(c.exception.code, "NO_EXECUTION_EVIDENCE")
        self.assertEqual(self.flow.get(t["id"])["status"], "executing")

    def test_pass_requires_review_verdict(self):
        t = self.new()
        self.flow.act(t["id"], "plan")
        self.flow.act(t["id"], "execute")
        self.flow.act(t["id"], "submit", evidence={"items": 1})
        with self.assertRaises(AgentError) as c:
            self.flow.act(t["id"], "pass", review={"verdict": "rework"})
        self.assertEqual(c.exception.code, "REVIEW_NOT_PASSED")

    def test_rework_cap_is_two_then_takeover(self):
        t = self.new()
        self.flow.act(t["id"], "plan")
        self.flow.act(t["id"], "execute")
        for i in range(2):
            self.flow.act(t["id"], "submit", evidence={"items": 1})
            self.assertEqual(self.flow.act(t["id"], "rework")["retry"], i + 1)
        self.flow.act(t["id"], "submit", evidence={"items": 1})
        with self.assertRaises(AgentError) as c:
            self.flow.act(t["id"], "rework")
        self.assertEqual(c.exception.code, "RETRY_EXHAUSTED")
        x = self.flow.act(t["id"], "takeover", actor="student", note="学生接管")
        self.assertEqual(x["status"], "exception")
        self.assertTrue(x["human_takeover"])

    def test_close_requires_approval_and_matching_hash(self):
        r = self.run_to_delivered()
        tid = r["task"]["id"]
        self.assertEqual(r["task"]["status"], "delivered")
        with self.assertRaises(AgentError) as c:
            self.flow.act(tid, "close")
        self.assertEqual(c.exception.code, "APPROVAL_REQUIRED")
        self.assertEqual(c.exception.status, 403)
        self.flow.approve(tid)
        self.assertEqual(self.flow.act(tid, "close")["status"], "closed")

    def test_changed_content_invalidates_approval(self):
        r = self.run_to_delivered()
        tid = r["task"]["id"]
        self.flow.approve(tid)
        self.flow.set_output(tid, "交付内容被改过了")
        with self.assertRaises(AgentError) as c:
            self.flow.act(tid, "close")
        self.assertEqual(c.exception.code, "CONTENT_CHANGED_REAPPROVE")
        self.assertEqual(c.exception.status, 409)
        # 重新批准（针对新指纹）后可关闭
        self.flow.approve(tid)
        self.assertEqual(self.flow.act(tid, "close")["status"], "closed")

    def test_delete_only_accepts_cancelled(self):
        t = self.new()
        with self.assertRaises(AgentError) as c:
            self.flow.delete(t["id"])
        self.assertEqual(c.exception.code, "DELETE_ONLY_CANCELLED")
        self.flow.act(t["id"], "cancel")
        self.assertTrue(self.flow.delete(t["id"])["ok"])

    def test_retry_cap_and_exception_close(self):
        t = self.new()
        self.flow.act(t["id"], "plan")
        self.flow.act(t["id"], "execute")
        self.flow.act(t["id"], "timeout", note="超过 60 秒")
        self.assertEqual(self.flow.get(t["id"])["status"], "exception")
        self.assertEqual(self.flow.act(t["id"], "retry")["retry"], 1)
        self.flow.act(t["id"], "fail")
        self.flow.act(t["id"], "retry")
        self.flow.act(t["id"], "fail")
        with self.assertRaises(AgentError) as c:
            self.flow.act(t["id"], "retry")
        self.assertEqual(c.exception.code, "RETRY_EXHAUSTED")
        self.assertEqual(self.flow.act(t["id"], "close", actor="student", note="放弃")["status"], "closed")

    def test_abort_marks_human_takeover(self):
        t = self.new()
        x = self.flow.act(t["id"], "abort", actor="student", note="主动停止")
        self.assertTrue(x["human_takeover"])
        self.assertEqual(x["status"], "exception")


class ClosedLoopTest(FlowBase):
    """真实业务闭环：执行真拆知识点+出题，审核层逐字核对。"""

    def test_run_reaches_delivered_with_full_event_chain(self):
        r = self.run_to_delivered()
        self.assertEqual(r["review"]["verdict"], "pass")
        self.assertGreater(r["review"]["checked_items"], 0)
        actions = [e["action"] for e in reversed(r["events"])]
        for a in ("create", "plan", "execute", "submit", "pass"):
            self.assertIn(a, actions)
        self.assertEqual(self.flow.get(r["task"]["id"])["status"], "delivered")
        self.assertTrue(self.flow.get(r["task"]["id"])["content_hash"])
        self.assertTrue(self.flow.get(r["task"]["id"])["evidence"]["items"] > 0)

    def test_review_rework_review_loop(self):
        """审核 — 返工 — 再审核：第一次给软问题，第二次通过，事件里要有 rework。"""
        t = self.new()
        real = auditor.review
        calls = {"n": 0}

        def fake(artifact):
            calls["n"] += 1
            r = real(artifact)
            if calls["n"] == 1:
                r = dict(r, verdict="rework", hard_count=0, soft_count=1,
                         issues=[{"code": "explanation_present", "level": "soft",
                                  "message": "缺解析，请补齐", "fix": "补解析", "where": ""}],
                         summary="需返工：1 项可修复问题")
                r["checks"] = dict(r["checks"], explanation_present=False)
            return r

        auditor.review = fake
        try:
            r = self.flow.run(t["id"])
        finally:
            auditor.review = real
        self.assertEqual(calls["n"], 2)
        self.assertEqual(r["review"]["verdict"], "pass")
        actions = [e["action"] for e in reversed(r["events"])]
        self.assertIn("rework", actions)
        self.assertEqual(actions.count("submit"), 2)
        self.assertEqual(self.flow.get(t["id"])["retry"], 1)

    def test_hard_violation_ends_in_takeover(self):
        """审核层判硬违规 → 拒绝交付 → 主动停止并转人工，不自己硬闯闸门。"""
        t = self.new()
        real = auditor.review
        auditor.review = lambda a: {"verdict": "fail", "checks": {}, "issues": [],
                                   "hard_count": 1, "soft_count": 0, "checked_items": 0,
                                   "summary": "拒绝交付：1 项硬违规", "origin": "rule", "model_used": False}
        try:
            r = self.flow.run(t["id"])
        finally:
            auditor.review = real
        self.assertEqual(r["task"]["status"], "exception")
        self.assertTrue(r["task"]["human_takeover"])
        actions = [e["action"] for e in reversed(r["events"])]
        self.assertIn("reject", actions)
        self.assertIn("takeover", actions)

    def test_overview_has_policy_and_auditor_permissions(self):
        self.run_to_delivered()
        d = self.flow.overview()
        self.assertEqual(d["policy"]["max_retry"], 2)
        self.assertIn("transitions", d["policy"])
        self.assertFalse(d["auditor"]["llm"])
        self.assertGreater(d["stats"]["events_total"], 0)


class PermissionTest(unittest.TestCase):
    """工具权限声明：11 个子智能体逐条声明，未注册默认全拒。"""

    def test_all_agents_declared(self):
        self.assertEqual(set(PERMISSIONS), set(AGENTS))
        for name, p in PERMISSIONS.items():
            self.assertIn("read", p, name)
            self.assertIn("write", p, name)
            self.assertFalse(p["network"], name)
        self.assertFalse(PERMISSIONS["grader"]["llm"])  # 客观题只认规则

    def test_unknown_agent_defaults_to_deny(self):
        p = permissions_for("not_registered")
        self.assertEqual(p["read"], [])
        self.assertFalse(p["subprocess"])

    def test_loader_alone_may_spawn_restricted_subprocess(self):
        self.assertTrue(PERMISSIONS["loader"]["subprocess"])
        for n, p in PERMISSIONS.items():
            if n != "loader":
                self.assertFalse(p["subprocess"], n)


class FlowHttpTest(FlowBase):
    """HTTP 往返：与页面用的是同一组端点。"""

    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from app import server
        self.server = server
        self._old_agent = server.agent
        server.agent = MultiLevelAgent(Path(self.tmp.name) / "http.db", LLMClient("offline"))
        self.c = TestClient(server.app)

    def tearDown(self):
        self.server.agent = self._old_agent
        super().tearDown()

    def test_overview_create_run_approve_close(self):
        d = self.c.get("/api/taskflow/overview")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertIn("policy", d.json())
        r = self.c.post("/api/taskflow/tasks", json={"title": "HTTP 闭环", "text": SAMPLE})
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["id"]
        r = self.c.post(f"/api/taskflow/tasks/{tid}/run")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["status"], "delivered")
        self.assertEqual(self.c.get(f"/api/taskflow/tasks/{tid}").json()["events"][0]["action"], "pass")
        self.assertEqual(self.c.post(f"/api/taskflow/tasks/{tid}/approve",
                                     json={"decision": "approve"}).status_code, 200)
        self.assertEqual(self.c.post(f"/api/taskflow/tasks/{tid}/act",
                                     json={"action": "close"}).json()["status"], "closed")
        self.assertEqual(self.c.get("/api/taskflow/overview").json()["stats"]["approvals_total"], 1)

    def test_submit_and_pass_cannot_be_forged_by_client(self):
        r = self.c.post("/api/taskflow/tasks", json={"title": "x", "text": SAMPLE})
        tid = r.json()["id"]
        self.c.post(f"/api/taskflow/tasks/{tid}/act", json={"action": "plan"})
        self.c.post(f"/api/taskflow/tasks/{tid}/act", json={"action": "execute"})
        r = self.c.post(f"/api/taskflow/tasks/{tid}/act", json={"action": "submit"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error_code"], "SERVER_SIDE_ONLY")

    def test_delete_guard_and_auditor_endpoint(self):
        r = self.c.post("/api/taskflow/tasks", json={"title": "x", "text": SAMPLE})
        tid = r.json()["id"]
        r = self.c.delete(f"/api/taskflow/tasks/{tid}")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error_code"], "DELETE_ONLY_CANCELLED")
        self.assertEqual(self.c.get("/api/taskflow/auditor").json()["max_rework"], 2)
        self.assertEqual(self.c.get("/api/fused/agents").json()["total"], 11)
        self.assertIn("permissions", self.c.get("/api/fused/agents").json()["agents"][0])

    def test_page_has_tenth_view(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        for word in ("任务与审核", "data-view=\"flow\"", "btnFlowRun", "flowEvents"):
            self.assertIn(word, r.text)


if __name__ == "__main__":
    unittest.main()
