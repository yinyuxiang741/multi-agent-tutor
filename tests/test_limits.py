"""资料文字上限测试：100 万字符内可入库，超过报错并提示上限。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.contracts import MAX_TEXT_CHARS, AgentError, clean_text  # noqa: E402


class TextLimitTest(unittest.TestCase):
    def test_limit_is_one_million(self):
        self.assertEqual(MAX_TEXT_CHARS, 1_000_000)

    def test_300k_chars_accepted(self):
        text = "知识点说明。" * 50_000  # 30 万字符
        self.assertEqual(len(clean_text(text)), 300_000)

    def test_over_limit_rejected_with_number(self):
        with self.assertRaises(AgentError) as ctx:
            clean_text("字" * (MAX_TEXT_CHARS + 1))
        self.assertEqual(ctx.exception.code, "INVALID_INPUT")
        self.assertIn("1,000,000", ctx.exception.message)

    def test_exactly_at_limit_accepted(self):
        self.assertEqual(len(clean_text("字" * MAX_TEXT_CHARS)), MAX_TEXT_CHARS)


if __name__ == "__main__":
    unittest.main()
