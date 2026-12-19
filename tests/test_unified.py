"""统一门户测试：路径改写 / /learn 反代 / 总览聚合 / 页面入口。"""
import socket
import threading
import time
import unittest

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _mock_upstream() -> FastAPI:
    m = FastAPI()

    @m.get("/")
    def idx():
        return HTMLResponse(
            '<link rel="stylesheet" href="/static/app.css?v=1">'
            '<a href="/metrics">看板</a>'
            '<script>const api=(p)=>fetch(p); api(\'/api/tasks\'); api(`/api/tasks/${1}/events`);'
            "const u='https://open.bigmodel.cn/api/paas/v4';</script>")

    @m.get("/api/health")
    def health():
        return {"ok": True}

    @m.get("/api/tasks")
    def tasks():
        return [{"id": 1, "state": "完成"}, {"id": 2, "state": "执行"}, {"id": 3, "state": "取消"}]

    @m.get("/api/auto/today")
    def today():
        return {"suggestion": {"name": "1.1 集合", "chapter": "第一章", "est_min": 20, "why": "打地基"},
                "stats": {"seconds_today": 1800, "done": 1, "streak": 3}}

    @m.get("/api/study/stats")
    def study():
        return {"total": 115, "done": 0, "learning": 0, "percent": 0, "seconds_today": 1800}

    @m.get("/api/mistakes/stats")
    def mistakes():
        return {"total": 4, "pending": 2}

    @m.get("/old")
    def old():
        return RedirectResponse("/api/tasks", status_code=302)

    @m.api_route("/api/echo", methods=["GET", "POST", "PUT"])
    async def echo(request: Request):
        return {"method": request.method, "q": dict(request.query_params),
                "body": (await request.body()).decode("utf-8", "replace")}

    @m.get("/static/app.css")
    def css():
        return HTMLResponse("body{color:red}", media_type="text/css")

    return m


class RewriteTest(unittest.TestCase):
    def test_html_rewrites_paths_but_not_external_urls(self):
        from app import unified
        out = unified._rewrite(
            '<link href="/static/app.css">'
            '<a href="/metrics">m</a>'
            "<script>api('/api/tasks'); api(`/api/x/${1}`);"
            "const u='https://open.bigmodel.cn/api/paas/v4';</script>",
            "text/html")
        self.assertIn('href="/learn/static/app.css"', out)
        self.assertIn('href="/learn/metrics"', out)
        self.assertIn("'/learn/api/tasks'", out)
        self.assertIn("`/learn/api/x/", out)
        self.assertIn("https://open.bigmodel.cn/api/paas/v4", out)

    def test_relative_and_plain_text_untouched(self):
        from app import unified
        s = "我们讨论 /api/ 这个前缀"
        self.assertEqual(unified._rewrite(s, "text/html"), s)

    def test_decisions_cover_both_platforms(self):
        from app import unified
        winners = {d["winner"] for d in unified.DECISIONS}
        self.assertIn("测评工坊", winners)
        self.assertIn("学习台", winners)
        for d in unified.DECISIONS:
            self.assertIn(d["kind"], ("win", "keep", "merge", "new"))
            self.assertTrue(d["note"])


class GatewayHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.srv = uvicorn.Server(uvicorn.Config(_mock_upstream(), host="127.0.0.1",
                                                port=cls.port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.srv.run, daemon=True)
        cls.thread.start()
        for _ in range(60):
            if cls.srv.started:
                break
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.srv.should_exit = True
        cls.thread.join(timeout=3)

    def setUp(self):
        from fastapi.testclient import TestClient
        from app import server, unified
        self.unified = unified
        self._old_url = unified.LEARN_URL
        unified.LEARN_URL = f"http://127.0.0.1:{self.port}"
        self.c = TestClient(server.app)

    def tearDown(self):
        self.unified.LEARN_URL = self._old_url

    def test_portal_and_tutor_pages(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("统一入口", r.text)
        self.assertIn("优胜劣汰", r.text)
        t = self.c.get("/tutor")
        self.assertEqual(t.status_code, 200)
        self.assertIn("学科技能", t.text)

    def test_learn_root_redirects(self):
        r = self.c.get("/learn", follow_redirects=False)
        self.assertIn(r.status_code, (302, 307))
        self.assertEqual(r.headers["location"], "/learn/")

    def test_proxy_rewrites_html_and_forwards_requests(self):
        r = self.c.get("/learn/")
        self.assertEqual(r.status_code, 200)
        self.assertIn('href="/learn/static/app.css', r.text)
        self.assertIn('href="/learn/metrics"', r.text)
        self.assertIn("'/learn/api/tasks'", r.text)
        self.assertIn("https://open.bigmodel.cn/api/paas/v4", r.text)

        css = self.c.get("/learn/static/app.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("color:red", css.text)

        e = self.c.post("/learn/api/echo?x=1&y=2", content="你好".encode("utf-8"))
        self.assertEqual(e.status_code, 200)
        self.assertEqual(e.json(), {"method": "POST", "q": {"x": "1", "y": "2"}, "body": "你好"})

        g = self.c.get("/learn/old", follow_redirects=False)
        self.assertEqual(g.status_code, 302)
        self.assertEqual(g.headers["location"], "/learn/api/tasks")

    def test_overview_aggregates_both(self):
        r = self.c.get("/api/unified/overview")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertTrue(d["learn"]["online"])
        self.assertEqual(d["learn"]["tasks"], {"total": 3, "open": 1})
        self.assertEqual(d["learn"]["study"]["total"], 115)
        self.assertEqual(d["learn"]["study"]["percent"], 0)
        self.assertEqual(d["learn"]["mistakes"], {"total": 4, "pending": 2})
        self.assertEqual(d["learn"]["today"]["streak"], 3)
        self.assertEqual(d["learn"]["suggestion"]["name"], "1.1 集合")
        self.assertTrue(d["tutor"]["online"])
        self.assertIn("stats", d["tutor"])
        self.assertIn("version", d["tutor"]["evolution"])
        self.assertTrue(d["decisions"])

    def test_overview_degrades_when_learn_offline(self):
        self.unified.LEARN_URL = "http://127.0.0.1:1"
        r = self.c.get("/api/unified/overview")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertFalse(d["learn"]["online"])
        self.assertTrue(d["learn"]["error"])
        self.assertTrue(d["tutor"]["online"])

    def test_proxy_offline_returns_502_envelope(self):
        self.unified.LEARN_URL = "http://127.0.0.1:1"
        r = self.c.get("/learn/")
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.json()["error_code"], "LEARN_OFFLINE")

    def test_start_learn_is_noop_when_already_running(self):
        r = self.c.post("/api/unified/learn/start")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertTrue(d["online"])
        self.assertFalse(d["started"])


if __name__ == "__main__":
    unittest.main()
