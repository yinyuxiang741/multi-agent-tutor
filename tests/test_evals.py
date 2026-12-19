"""评估资产与批改器回归测试：Golden Set 结构、校准门禁、批改边界、审计探针。"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "evals"))

from app import offline_nlp as off  # noqa: E402
import calibrate_grading as cal  # noqa: E402


def _load(name):
    return json.loads((ROOT / "evals" / name).read_text(encoding="utf-8"))


class GoldenSetTest(unittest.TestCase):
    def test_golden_set_structure(self):
        items = _load("grading_golden_set.json")["items"]
        self.assertGreaterEqual(len(items), 60)
        self.assertEqual(len({it["id"] for it in items}), len(items))
        self.assertEqual({it["type"] for it in items}, {"cloze", "choice", "judge", "short"})
        self.assertEqual({it["gold"]["verdict"] for it in items}, {"correct", "partial", "wrong"})
        self.assertGreaterEqual(sum(1 for it in items if it.get("kind") == "hard"), 12)
        for it in items:
            self.assertIn(it["gold"]["verdict"], cal.LEVEL)
            self.assertTrue(it.get("why"))
            self.assertIn("student_answer", it)
            if it["type"] == "short":
                self.assertGreaterEqual(len(it.get("key_points", [])), 2)

    def test_holdout_structure(self):
        items = _load("grading_holdout.json")["items"]
        self.assertGreaterEqual(len(items), 10)
        self.assertEqual(len({it["id"] for it in items}), len(items))

    def test_calibration_gate_passes(self):
        ev = cal.evaluate_items(_load("grading_golden_set.json")["items"])
        self.assertIsNotNone(ev["primary"]["kappa"])
        self.assertGreaterEqual(ev["primary"]["kappa"], 0.75)
        self.assertFalse(ev["ceiling"]["high_ceiling_warning"])

    def test_holdout_gate_passes(self):
        ev = cal.evaluate_items(_load("grading_holdout.json")["items"])
        self.assertIsNotNone(ev["primary"]["kappa"])
        self.assertGreaterEqual(ev["primary"]["kappa"], 0.75)


class GraderEdgeTest(unittest.TestCase):
    def _q(self, qtype, answer, options=None):
        return {"type": qtype, "stem": "题干", "options": options or [], "answer": answer, "quote": "原文"}

    def test_choice_input_formats(self):
        q = self._q("choice", "甲", ["甲", "乙", "丙"])
        for ans in ("A", "a", "选A", "答案是 A", "我选 A 选项", "Ａ"):
            self.assertEqual(off.grade_answer(q, ans)["verdict"], "correct", ans)
        for ans in ("B", "E", "", "A 或 B"):
            self.assertEqual(off.grade_answer(q, ans)["verdict"], "wrong", ans)

    def test_cloze_negation_and_word_boundary(self):
        q = self._q("cloze", "print")
        self.assertEqual(off.grade_answer(q, "不是 return，是 print")["verdict"], "correct")
        self.assertEqual(off.grade_answer(q, "return，不是 print")["verdict"], "wrong")
        q2 = self._q("cloze", "def")
        self.assertEqual(off.grade_answer(q2, "define")["verdict"], "wrong")
        self.assertEqual(off.grade_answer(q2, "def")["verdict"], "correct")

    def test_judge_sentence_and_synonyms(self):
        q = self._q("judge", "错")
        for ans in ("错", "×", "不对", "这句话是错的", "错误的"):
            self.assertEqual(off.grade_answer(q, ans)["verdict"], "correct", ans)
        for ans in ("对", "√", "可能吧", "对的"):
            self.assertEqual(off.grade_answer(q, ans)["verdict"], "wrong", ans)

    def test_short_negation_and_partial(self):
        q = self._q("short", "print 负责把内容显示到屏幕上，它不会改变变量的值。")
        self.assertEqual(off.grade_answer(q, "print 负责把内容显示到屏幕上，它会改变变量的值。")["verdict"], "partial")
        self.assertEqual(off.grade_answer(q, "print 不会把内容显示到屏幕上。")["verdict"], "wrong")
        self.assertEqual(off.grade_answer(q, "print 负责把内容显示到屏幕上。")["verdict"], "partial")
        self.assertEqual(off.grade_answer(q, "print 负责把内容显示到屏幕上，它不会改变变量的值。")["verdict"], "correct")


class AuditProbeTest(unittest.TestCase):
    def test_probe_runs(self):
        r = subprocess.run([sys.executable, str(ROOT / "evals" / "audit_probe.py")],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("加权总分", r.stdout)
        self.assertIn("信度自证", r.stdout)


if __name__ == "__main__":
    unittest.main()
