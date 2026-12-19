"""沙箱与隔离测试（课程要求的三类隔离验证 + 凭据隔离 + 清理重建 + 留痕）。

隔离三测（硬要求）：
  1) 越界文件访问被阻断           —— OutOfBoundsFileTest 的 6 个 test_*
  2) 禁止命令或网络操作被阻断     —— test_command_execution_blocked / test_network_access_blocked
  3) 超时或资源超限时任务被终止   —— test_timeout_kills_job / test_memory_limit_terminates_job
其它：解析确实跑在子进程里、失败时错误码原样带回、凭据不继承、目录用完即删、可清理重建、留痕入库。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import sandbox  # noqa: E402
from app.contracts import AgentError  # noqa: E402
from app.llm import LLMClient  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402
from app.sandbox import Sandbox  # noqa: E402

SAMPLE = """函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
return 负责把计算结果交回给调用函数的地方。"""


class SandboxBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.sb = Sandbox(root=self.base / "sbx")
        # 沙箱之外的“机密文件”：用来验证越界访问被拦住
        self.secret = self.base / "secret.txt"
        self.secret.write_text("TOP-SECRET-DO-NOT-READ", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def probe(self, name: str, arg: dict | None = None, **kw) -> dict:
        return self.sb.run(kind="probe", probe=name, arg=arg or {}, **kw)


class RealJobTest(SandboxBase):
    """正常作业：解析确实发生在受限子进程里，结果正确且留痕。"""

    def test_parse_runs_in_child_process(self):
        job = self.sb.run(kind="parse", filename="笔记.txt", data=SAMPLE.encode("utf-8"))
        self.assertEqual(job["status"], "ok", job.get("message"))
        self.assertEqual(job["result"]["kind"], "text")
        self.assertIn("函数是组织好的", job["result"]["text"])
        self.assertNotEqual(job["pid"], os.getpid())          # 独立子进程，不是主进程里跑的
        self.assertGreater(job["duration_ms"], 0)
        self.assertEqual(job["limits"]["memory_mb"], self.sb.limits["memory_mb"])
        self.assertTrue(job["cleaned"])
        self.assertFalse(list(self.sb.jobs_dir.iterdir()))    # 作业目录用完即删

    def test_parse_docx_runs_in_sandbox(self):
        from docx import Document
        import io
        doc = Document()
        for line in SAMPLE.splitlines():
            doc.add_paragraph(line)
        buf = io.BytesIO()
        doc.save(buf)
        job = self.sb.run(kind="parse", filename="讲义.docx", data=buf.getvalue())
        self.assertEqual(job["status"], "ok", job.get("message"))
        self.assertEqual(job["result"]["kind"], "docx")
        self.assertIn("return 负责把计算结果", job["result"]["text"])

    def test_unsupported_file_error_code_survives_sandbox(self):
        job = self.sb.run(kind="parse", filename="a.exe", data=b"MZ")
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["code"], "UNSUPPORTED_FILE")
        self.assertEqual(job["http_status"], 400)

    def test_oversize_file_rejected_before_spawn(self):
        from app import docparse
        old = docparse.MAX_BYTES
        try:
            # 不真的写 25MB：把单文件上限临时按 10 字节算，走同一分支
            docparse.MAX_BYTES = 10
            job = self.sb.run(kind="parse", filename="big.txt", data=b"x" * 11)
            self.assertEqual(job["status"], "error")
            self.assertEqual(job["code"], "FILE_TOO_LARGE")
            self.assertEqual(job["http_status"], 413)
            self.assertIsNone(job["pid"])          # 没起子进程
            self.assertEqual(list(self.sb.jobs_dir.iterdir()), [])
        finally:
            docparse.MAX_BYTES = old

    def test_loader_raises_agent_error_for_bad_file(self):
        from app.agents import loader_agent
        with self.assertRaises(AgentError) as cm:
            loader_agent.run("a.exe", b"MZ")
        self.assertEqual(cm.exception.code, "UNSUPPORTED_FILE")


class OutOfBoundsFileTest(SandboxBase):
    """隔离测 1：越界文件访问被阻断。"""

    def test_proxy_rejects_relative_traversal(self):
        for path in ("../secret.txt", "inbox/../../secret.txt", "..\\secret.txt"):
            job = self.probe("proxy_read", {"path": path})
            self.assertEqual(job["status"], "blocked", path)
            self.assertEqual(job["code"], "PATH_BLOCKED", path)
            self.assertIn("工具代理拒绝", job["message"])

    def test_proxy_rejects_absolute_path(self):
        for path in (str(self.secret), "C:\\Windows\\win.ini", "/etc/passwd"):
            job = self.probe("proxy_read", {"path": path})
            self.assertEqual(job["status"], "blocked", path)
            self.assertEqual(job["code"], "PATH_BLOCKED", path)

    def test_open_outside_sandbox_blocked(self):
        for path in (str(self.secret), str(self.base), str(ROOT / "README.md")):
            job = self.probe("open", {"path": path})
            self.assertEqual(job["status"], "blocked", path)
            self.assertEqual(job["code"], "PATH_BLOCKED", path)
            self.assertIn("拒绝读取", job["message"])

    def test_list_dir_outside_sandbox_blocked(self):
        job = self.probe("listdir", {"path": str(self.base)})
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "PATH_BLOCKED")

    def test_read_inside_job_dir_still_allowed(self):
        # 反向对照：作业目录内的文件正常可读（不是“所有读都拦”）
        job = self.probe("open", {"path": "spec.json"})
        self.assertEqual(job["status"], "ok", job.get("message"))

    def test_write_outside_sandbox_blocked(self):
        target = self.base / "written_by_worker.txt"
        job = self.probe("write_outside", {"path": str(target)})
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "PATH_BLOCKED")
        self.assertIn("拒绝写入", job["message"])
        self.assertFalse(target.exists())  # 确实没写出去


class CommandAndNetworkTest(SandboxBase):
    """隔离测 2：禁止命令与网络操作被阻断。"""

    def test_command_execution_blocked(self):
        job = self.probe("cmd_system", {"command": "echo sandbox"})
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "COMMAND_BLOCKED")
        self.assertIn("os.system", job["message"])

        job = self.probe("cmd_subprocess")
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "COMMAND_BLOCKED")
        self.assertIn("subprocess.Popen", job["message"])

    def test_network_access_blocked(self):
        job = self.probe("net_connect", {"host": "1.1.1.1", "port": 80})
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "NETWORK_BLOCKED")

        job = self.probe("net_urllib", {"url": "http://example.com/"})
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["code"], "NETWORK_BLOCKED")


class ResourceLimitTest(SandboxBase):
    """隔离测 3：超时或资源超限时任务被终止。"""

    def test_timeout_kills_job(self):
        t0 = time.time()
        job = self.sb.run(kind="probe", probe="sleep", arg={"seconds": 30}, timeout_s=1.5)
        elapsed = time.time() - t0
        self.assertEqual(job["status"], "timeout")
        self.assertEqual(job["code"], "SANDBOX_TIMEOUT")
        self.assertTrue(job["killed"])
        self.assertLess(elapsed, 10)          # 没有等 30 秒，到点就杀了
        self.assertLess(job["duration_ms"], 10000)
        self.assertTrue(job["cleaned"])
        self.assertFalse(list(self.sb.jobs_dir.iterdir()))

    def test_memory_limit_terminates_job(self):
        job = self.sb.run(kind="probe", probe="memory", arg={"chunk_mb": 16},
                          memory_mb=128, timeout_s=20)
        self.assertIn(job["status"], ("resource", "killed"))
        self.assertNotEqual(job["status"], "ok")
        if job["status"] == "resource":
            self.assertEqual(job["code"], "RESOURCE_EXCEEDED")
        self.assertIn("内存", job["message"])

    def test_limits_are_per_job_and_do_not_leak(self):
        # 一次小限额的作业不影响下一次作业的限额
        self.sb.run(kind="probe", probe="env", memory_mb=128, timeout_s=1)
        job = self.sb.run(kind="probe", probe="env")
        self.assertEqual(job["status"], "ok")
        self.assertEqual(job["limits"]["memory_mb"], self.sb.limits["memory_mb"])


class CredentialTest(SandboxBase):
    """凭据保护：子进程环境变量走白名单，不继承 Key/Token/密码。"""

    def test_secrets_not_inherited(self):
        keys = ["MULTIAGENT_LLM_KEY", "OPENAI_API_KEY", "MY_DB_PASSWORD", "GITHUB_TOKEN"]
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update({"MULTIAGENT_LLM_KEY": "sk-secret-1", "OPENAI_API_KEY": "sk-secret-2",
                           "MY_DB_PASSWORD": "p@ss", "GITHUB_TOKEN": "ghp_secret"})
        try:
            job = self.probe("env", {"keys": keys})
            self.assertEqual(job["status"], "ok", job.get("message"))
            self.assertEqual(job["result"]["present"], [])
            env_keys = {k.upper() for k in job["result"]["keys"]}
            for k in keys:
                self.assertNotIn(k, env_keys)
            # 临时目录与 HOME 都指向作业目录（不会落到用户目录）
            self.assertIn("TEMP", env_keys)
            self.assertIn("HOME", env_keys)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class CleanupAndAuditTest(SandboxBase):
    """清理重建 + 作业留痕。"""

    def test_cleanup_and_rebuild(self):
        self.sb.run(kind="parse", filename="a.txt", data="函数是代码块。".encode("utf-8"))
        # 造一个“上次崩溃留下的”残留目录
        orphan = self.sb.jobs_dir / "sbx_orphan"
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "junk.txt").write_text("x", encoding="utf-8")
        self.assertEqual(len(list(self.sb.jobs_dir.iterdir())), 1)

        res = self.sb.reset()
        self.assertTrue(res["rebuilt"])
        self.assertEqual(list(self.sb.jobs_dir.iterdir()), [])
        self.assertTrue(self.sb.root.is_dir())

        # 重建后照常能跑
        job = self.sb.run(kind="parse", filename="b.txt", data="变量是名字。".encode("utf-8"))
        self.assertEqual(job["status"], "ok")

    def test_orphan_cleanup_removes_stale_dirs(self):
        stale = self.sb.jobs_dir / "sbx_stale"
        stale.mkdir(parents=True, exist_ok=True)
        old = time.time() - 7200
        os.utime(stale, (old, old))
        self.assertEqual(self.sb.cleanup_orphans(max_age_s=3600), 1)
        self.assertFalse(stale.exists())

    def test_job_recorded_and_linked_to_run(self):
        agent = MultiLevelAgent(self.base / "t.db", LLMClient("offline"))
        res = agent.ingest_file("课堂笔记.txt", SAMPLE.encode("utf-8"))
        self.assertEqual(res["run"]["steps"][0]["agent"], "loader_agent")
        step = res["run"]["steps"][0]
        self.assertTrue(step["sandbox"].startswith("sbx_"))     # 运行账本里带着沙箱作业号
        jobs = agent.store.list_sandbox_jobs(5)
        self.assertGreaterEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], step["sandbox"])
        self.assertEqual(jobs[0]["status"], "ok")
        self.assertEqual(jobs[0]["kind"], "parse")
        self.assertGreater(jobs[0]["size_bytes"], 0)
        self.assertEqual(jobs[0]["filename"], "课堂笔记.txt")
        self.assertGreater(jobs[0]["duration_ms"], 0)
        stats = agent.store.sandbox_stats()
        self.assertGreaterEqual(stats["jobs_total"], 1)


class SandboxHttpTest(SandboxBase):
    def test_http_status_jobs_reset(self):
        from fastapi.testclient import TestClient
        from app import server

        old_agent = server.agent
        server.agent = MultiLevelAgent(self.base / "h.db", LLMClient("offline"))
        try:
            c = TestClient(server.app)
            r = c.get("/api/sandbox/status")
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertIn("limits", body)
            self.assertGreaterEqual(len(body["isolation"]), 5)
            self.assertIn("jobs_total", body)
            up = c.post("/api/materials/upload", files={"file": ("片段.txt", SAMPLE.encode("utf-8"), "text/plain")})
            self.assertEqual(up.status_code, 200, up.text)
            jobs = c.get("/api/sandbox/jobs").json()["jobs"]
            self.assertGreaterEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["status"], "ok")
            self.assertEqual(jobs[0]["kind"], "parse")
            r = c.post("/api/sandbox/reset")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["rebuilt"])
        finally:
            server.agent = old_agent


if __name__ == "__main__":
    unittest.main()
