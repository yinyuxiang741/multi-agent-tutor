"""保留测试（holdout）接入评估门的专项测试。

课程「四、在线自主进化」要求：使用固定评测和不向改进模块开放的保留测试。
这里验证：只在 gate 里读 holdout、门槛生效、文件只读、κ 口径与校准脚本一致。
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.evolution import gate, reflect  # noqa: E402
from app.evolution import policy as pol  # noqa: E402
from app.evolution.engine import EvolutionEngine  # noqa: E402

REAL_GOLDEN = ROOT / "evals" / "grading_golden_set.json"
REAL_HOLDOUT = ROOT / "evals" / "grading_holdout.json"
CALIBRATION = ROOT / "evals" / "grading_calibration.json"


def _short_q(answer):
    return {"type": "short", "stem": "用自己的话说说", "options": [], "answer": answer, "quote": answer}


def _synthetic_items():
    return [
        {"id": "S-1", "type": "short", "stem": "s", "options": [], "answer": "开始运行",
         "student_answer": "开始运行", "gold": {"verdict": "correct"}},
        {"id": "S-2", "type": "cloze", "stem": "s", "options": [], "answer": "print",
         "student_answer": "print", "gold": {"verdict": "correct"}},
        {"id": "S-3", "type": "short", "stem": "s", "options": [], "answer": "开始运行",
         "student_answer": "启动运行", "gold": {"verdict": "correct"}},
        {"id": "S-4", "type": "judge", "stem": "s", "options": [], "answer": "对",
         "student_answer": "对", "gold": {"verdict": "correct"}},
        {"id": "S-5", "type": "short", "stem": "s", "options": [], "answer": "重复执行代码",
         "student_answer": "重复执行", "gold": {"verdict": "correct"}},
    ]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class HoldoutGateTests(unittest.TestCase):
    def setUp(self):
        self.base = pol.default_policy()
        self.items = gate.load_golden(REAL_GOLDEN)
        self.holdout = gate.load_holdout(REAL_HOLDOUT)

    def test_kappa_matches_calibration_script(self):
        """评估门与 calibrate_grading.py 用同一把尺子，不能出现两套 κ。"""
        ev = gate.evaluate_policy(self.base, self.holdout)
        cal = json.loads(CALIBRATION.read_text(encoding="utf-8"))
        self.assertEqual(ev["n"], cal["holdout"]["n"])
        self.assertAlmostEqual(ev["kappa"], cal["holdout"]["kappa"], places=4)
        self.assertEqual(ev["correct"], 13)

    def test_no_holdout_keeps_legacy_behavior(self):
        cand = pol.apply_action(self.base, {"type": "add_synonym", "pair": ["启动", "开始"]})
        res = gate.evaluate_candidate(cand, self.base, self.items,
                                      target_case={"question": _short_q("开始运行"), "student_answer": "启动运行"})
        self.assertIsNone(res["holdout"])
        self.assertTrue(res["accepted"], res["reasons"])

    def test_clean_candidate_passes_holdout_gate(self):
        cand = pol.apply_action(self.base, {"type": "add_synonym", "pair": ["启动", "开始"]})
        res = gate.evaluate_candidate(cand, self.base, self.items,
                                      target_case={"question": _short_q("开始运行"), "student_answer": "启动运行"},
                                      holdout_items=self.holdout)
        self.assertTrue(res["accepted"], res["reasons"])
        self.assertIsNotNone(res["holdout"])
        self.assertTrue(res["holdout"]["pass"])
        self.assertEqual(res["holdout"]["n"], 15)
        self.assertEqual(res["holdout"]["regressions"], [])
        self.assertFalse([r for r in res["reasons"] if r.startswith("留出集")])

    def test_holdout_regression_blocks_candidate(self):
        """候选在保留测试上回退，即使 Golden Set 通过也必须拒绝。"""
        cand = pol.validate_policy({"grader": {"synonyms_extra": [], "partial_min_ratio": 0.65}})
        res = gate.evaluate_candidate(cand, self.base, self.items,
                                      holdout_items=_synthetic_items())
        self.assertFalse(res["accepted"])
        self.assertFalse(res["holdout"]["pass"])
        self.assertIn("S-5", res["holdout"]["regressions"])
        self.assertTrue(any(r.startswith("留出集回退") for r in res["reasons"]))

    def test_holdout_kappa_threshold_blocks_candidate(self):
        """κ 门槛分支：把门禁调高到 0.9 时，κ=0.8611 的候选被拒并写明原因。"""
        cand = pol.apply_action(self.base, {"type": "add_synonym", "pair": ["启动", "开始"]})
        res = gate.evaluate_candidate(cand, self.base, self.items,
                                      target_case={"question": _short_q("开始运行"), "student_answer": "启动运行"},
                                      holdout_items=self.holdout, min_kappa=0.9)
        self.assertFalse(res["accepted"])
        self.assertTrue(any("留出集 κ 低于门禁" in r for r in res["reasons"]))
        self.assertFalse(res["holdout"]["pass"])

    def test_holdout_file_is_read_only(self):
        before = _sha(REAL_HOLDOUT)
        cand = pol.apply_action(self.base, {"type": "add_synonym", "pair": ["启动", "开始"]})
        for _ in range(3):
            gate.evaluate_candidate(cand, self.base, self.items, holdout_items=self.holdout)
        self.assertEqual(_sha(REAL_HOLDOUT), before)

    def test_load_holdout_uses_default_path(self):
        self.assertEqual(len(gate.load_holdout()), 15)
        self.assertEqual(gate.load_holdout()[0]["id"], "H-01")


class HoldoutEngineTests(unittest.TestCase):
    def _engine(self, tmp: Path) -> EvolutionEngine:
        golden = tmp / "golden.json"
        golden.write_text(json.dumps({"items": _synthetic_items()}, ensure_ascii=False), encoding="utf-8")
        holdout = tmp / "holdout.json"
        holdout.write_text(json.dumps({"items": [
            {"id": "H-1", "type": "short", "stem": "s", "options": [], "answer": "开始运行",
             "student_answer": "启动运行", "gold": {"verdict": "correct"}},
            {"id": "H-2", "type": "cloze", "stem": "s", "options": [], "answer": "print",
             "student_answer": "print", "gold": {"verdict": "correct"}},
        ]}, ensure_ascii=False), encoding="utf-8")
        return EvolutionEngine(base_dir=tmp / "evo", golden_path=golden, holdout_path=holdout)

    def test_reflect_never_reads_holdout_only_gate_does(self):
        """课程边界：改进模块（反思/候选生成）拿不到保留测试。"""
        with tempfile.TemporaryDirectory() as d:
            eng = self._engine(Path(d))
            eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                               payload={"dispute": True, "question": _short_q("开始运行"),
                                        "student_answer": "启动运行"})
            with mock.patch("app.evolution.gate.load_holdout", side_effect=AssertionError("反思不该读 holdout")):
                out = eng.reflect()
            self.assertEqual(out["touched"], 1)
            self.assertEqual(len(eng._holdout_items()), 2)

    def test_reflect_works_without_holdout_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            eng.holdout = tmp / "not_exists.json"
            eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                               payload={"dispute": True, "question": _short_q("开始运行"),
                                        "student_answer": "启动运行"})
            self.assertEqual(eng._holdout_items(), [])
            self.assertEqual(eng.reflect()["touched"], 1)

    def test_history_and_status_record_holdout(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                               payload={"dispute": True, "question": _short_q("开始运行"),
                                        "student_answer": "启动运行"})
            out = eng.run_cycle()
            self.assertEqual(out["version"], 2)
            rows = [json.loads(x) for x in (tmp / "evo" / "history.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "promoted")
            self.assertIsNotNone(rows[0]["holdout"])
            self.assertEqual(rows[0]["holdout"]["n"], 2)
            self.assertEqual(rows[0]["gate"]["holdout"]["n"], 2)
            st = eng.status()
            self.assertEqual(st["holdout"]["n"], 2)
            self.assertTrue(st["holdout"]["pass"])
            self.assertEqual(st["last_cycle"]["holdout"]["n"], 2)


if __name__ == "__main__":
    unittest.main()
