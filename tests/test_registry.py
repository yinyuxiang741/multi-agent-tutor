"""单点注册测试：新增文件格式只改注册表、新增子智能体只注册一行。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import docparse  # noqa: E402
from app.agents import AGENTS, get_agent, register_agent  # noqa: E402
from app.contracts import AgentError  # noqa: E402


class ParserRegistryTest(unittest.TestCase):
    def test_every_supported_suffix_has_a_parser(self):
        kinds = {kind for kind, _label in docparse.SUPPORTED.values()}
        self.assertTrue(kinds.issubset(set(docparse.PARSERS)), kinds - set(docparse.PARSERS))

    def test_every_parser_accepts_data_and_suffix(self):
        import inspect

        for kind, parser in docparse.PARSERS.items():
            params = [p for p in inspect.signature(parser).parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            self.assertGreaterEqual(len(params), 2, kind)

    def test_register_parser_is_single_point(self):
        """注册一种新格式后，parse_file 无需改动即可解析并生成摘要。"""
        def _parse_fake(data: bytes, suffix: str = "") -> dict:
            return {"text": f"fake:{suffix}", "meta": {"rows": 3}, "notes": [], "ocr_used": False}

        docparse.register_parser("fake", [".fake", "fake2"], "假格式", _parse_fake,
                                 summarizer=lambda m: [f"{m['rows']} 行"])
        try:
            self.assertEqual(docparse.SUPPORTED[".fake"], ("fake", "假格式"))
            self.assertEqual(docparse.SUPPORTED[".fake2"], ("fake", "假格式"))
            res = docparse.parse_file("a.fake", b"x")
            self.assertEqual(res["kind"], "fake")
            self.assertEqual(res["text"], "fake:.fake")
            self.assertEqual(res["summary"], "假格式 · 3 行 · 10 字")
            with self.assertRaises(ValueError):
                docparse.register_parser("fake", [".x"], "重复", _parse_fake)
        finally:
            docparse.PARSERS.pop("fake", None)
            docparse.SUMMARIZERS.pop("fake", None)
            docparse.SUPPORTED.pop(".fake", None)
            docparse.SUPPORTED.pop(".fake2", None)

    def test_unregistered_kind_reports_unsupported(self):
        with self.assertRaises(AgentError) as cm:
            docparse.parse_file("a.exe", b"x")
        self.assertEqual(cm.exception.code, "UNSUPPORTED_FILE")


class AgentRegistryTest(unittest.TestCase):
    def test_builtin_agents_registered(self):
        # 6 个教学链子智能体（多级学习智能体）+ 5 个融合并入的学习闭环子智能体（原知序学习台）
        expected = {"loader", "material", "question", "grader", "planner", "tutor",
                    "review", "study", "task", "note", "today"}
        self.assertEqual(set(AGENTS), expected)
        for name in AGENTS:
            self.assertTrue(callable(get_agent(name).run), name)

    def test_orchestrator_uses_registry(self):
        src = (ROOT / "app" / "orchestrator.py").read_text(encoding="utf-8")
        self.assertIn("from .agents import get_agent", src)
        self.assertNotIn("from .agents import grader_agent", src)

    def test_register_agent_single_point(self):
        class Dummy:
            @staticmethod
            def run(x):
                return x * 2

        register_agent("dummy", Dummy)
        try:
            self.assertEqual(get_agent("dummy").run(21), 42)
        finally:
            AGENTS.pop("dummy", None)

    def test_unknown_agent_raises_keyerror(self):
        with self.assertRaises(KeyError) as cm:
            get_agent("no-such-agent")
        self.assertIn("未注册的子智能体", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
