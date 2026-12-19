"""成本 / 延迟 / 调用次数阈值进评估门的专项测试。

课程「四、在线自主进化」要求「设置质量、成本、延迟及安全阈值」，
「二、系统最低要求」要求「限制调用次数、耗时及预算」。
这里验证：指标由代码计数、超阈值即拒绝且原因可读、κ 口径不变、
引擎把阈值留痕写进 history / last_cycle / status，且不污染真实留档。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.evolution import gate  # noqa: E402
from app.evolution import policy as pol  # noqa: E402
from app.evolution.engine import EvolutionEngine  # noqa: E402

REAL_GOLDEN = ROOT / "evals" / "grading_golden_set.json"
REAL_HOLDOUT = ROOT / "evals" / "grading_holdout.json"
CALIBRATION = ROOT / "evals" / "grading_calibration.json"


def _short_q(answer):
    return {"type": "short", "stem": "用自己的话说说", "options": [], "answer": answer, "quote": answer}


def _candidate():
    return pol.apply_action(pol.default_policy(), {"type": "add_synonym", "pair": ["启动", "开始"]})


class ThresholdGateTests(unittest.TestCase):
    def setUp(self):
        self.base = pol.default_policy()
        self.items = gate.load_golden(REAL_GOLDEN)
        self.holdout = gate.load_holdout(REAL_HOLDOUT)

    def _run(self, **kw):
        return gate.evaluate_candidate(_candidate(), self.base, self.items,
                                      target_case={"question": _short_q("开始运行"),
                                                   "student_answer": "启动运行"},
                                      holdout_items=self.holdout, **kw)

    def test_limits_are_single_source(self):
        limits = gate.threshold_limits()
        self.assertEqual(limits["max_calls"], gate.MAX_CALLS)
        self.assertEqual(limits["max_latency_ms"], gate.MAX_LATENCY_MS)
        self.assertEqual(limits["max_cost_units"], gate.MAX_COST_UNITS)
        self.assertEqual(limits["min_kappa"], gate.MIN_KAPPA)

    def test_clean_candidate_metrics_are_code_counted(self):
        res = self._run()
        self.assertTrue(res["accepted"], res["reasons"])
        t = res["thresholds"]
        self.assertTrue(t["pass"])
        self.assertEqual(t["violations"], [])
        self.assertEqual(t["metrics"]["calls"], 151)  # Golden 60×2 + 留出 15×2 + 投诉题重判 1
        self.assertGreater(t["metrics"]["latency_ms"], 0)
        self.assertEqual(t["metrics"]["model_calls"], 0)
        self.assertEqual(t["metrics"]["cost_units"], 0.0)

    def test_override_only_accepts_known_metrics(self):
        res = self._run(metrics_override={"bogus": 999, "calls": 151})
        self.assertEqual(res["thresholds"]["metrics"]["calls"], 151)
        self.assertNotIn("bogus", res["thresholds"]["metrics"])

    def test_call_limit_blocks_candidate(self):
        res = self._run(metrics_override={"calls": gate.MAX_CALLS + 1})
        self.assertFalse(res["accepted"])
        self.assertFalse(res["thresholds"]["pass"])
        self.assertTrue(any("调用次数超限" in r for r in res["reasons"]))
        self.assertIn("调用次数超限", res["thresholds"]["violations"][0])

    def test_latency_limit_blocks_candidate(self):
        res = self._run(metrics_override={"latency_ms": gate.MAX_LATENCY_MS + 1})
        self.assertFalse(res["accepted"])
        self.assertTrue(any("延迟超限" in r for r in res["reasons"]))
        self.assertFalse(res["thresholds"]["pass"])

    def test_cost_limit_blocks_candidate(self):
        res = self._run(metrics_override={"cost_units": 1.0})
        self.assertFalse(res["accepted"])
        self.assertTrue(any("成本超限" in r for r in res["reasons"]))
        self.assertFalse(res["thresholds"]["pass"])

    def test_kappa_ruler_unchanged(self):
        """加阈值不换尺子：holdout κ 仍与 calibrate_grading.py 一致。"""
        ev = gate.evaluate_policy(self.base, self.holdout)
        cal = json.loads(CALIBRATION.read_text(encoding="utf-8"))
        self.assertAlmostEqual(ev["kappa"], cal["holdout"]["kappa"], places=4)
        self.assertEqual(ev["kappa"], 0.8611)
        res = self._run()
        self.assertEqual(res["holdout"]["kappa"], 0.8611)
        self.assertTrue(res["holdout"]["pass"])

    def test_safety_threshold_blocks_candidate(self):
        """课程四「质量、成本、延迟及安全阈值」：安全是独立的一条硬上限。"""
        limits = gate.threshold_limits()
        self.assertEqual(limits["max_hard_violations"], gate.MAX_HARD_VIOLATIONS)
        res = self._run(metrics_override={"hard_violations": gate.MAX_HARD_VIOLATIONS + 1})
        self.assertFalse(res["accepted"])
        self.assertFalse(res["thresholds"]["pass"])
        self.assertTrue(any("安全阈值超限" in r for r in res["reasons"]))
        self.assertEqual(res["thresholds"]["metrics"]["hard_violations"], 1)

    def test_safety_threshold_is_linked_to_auditor_review(self):
        """安全输入取自 L2.5 auditor 的真实 review，不靠手填数字。"""
        from app import auditor
        bad = auditor.review({"kind": "questions", "source": SAMPLE,
                              "items": [{"quote": "这句原文里根本没有，是伪造的引文。"}],
                              "output": "交付摘要", "origin": "offline"})
        self.assertEqual(bad["verdict"], "fail")
        self.assertGreater(bad["hard_count"], 0)
        res = self._run(audit_review=bad)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["thresholds"]["metrics"]["hard_violations"], bad["hard_count"])
        self.assertTrue(any("安全阈值超限" in r for r in res["reasons"]))
        # 审核通过时不额外拒绝，κ 口径不变
        good = auditor.review({"kind": "questions", "source": "开始运行",
                               "items": [{"type": "short", "stem": "s", "options": [],
                                          "answer": "开始运行", "quote": "开始运行",
                                          "explanation": "见原文"}],
                               "output": "交付摘要", "origin": "offline"})
        self.assertEqual(good["hard_count"], 0)
        ok = self._run(audit_review=good)
        self.assertTrue(ok["accepted"], ok["reasons"])
        self.assertEqual(ok["holdout"]["kappa"], 0.8611)


SAMPLE = "开始运行"


class ThresholdEngineTests(unittest.TestCase):
    def _engine(self, tmp: Path) -> EvolutionEngine:
        items = [
            {"id": "S-1", "type": "short", "stem": "s", "options": [], "answer": "开始运行",
             "student_answer": "启动运行", "gold": {"verdict": "correct"}},
            {"id": "S-2", "type": "cloze", "stem": "s", "options": [], "answer": "print",
             "student_answer": "print", "gold": {"verdict": "correct"}},
        ]
        golden = tmp / "golden.json"
        golden.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
        holdout = tmp / "holdout.json"
        holdout.write_text(json.dumps({"items": items[:1]}, ensure_ascii=False), encoding="utf-8")
        return EvolutionEngine(base_dir=tmp / "evo", golden_path=golden, holdout_path=holdout)

    def test_history_and_status_record_thresholds(self):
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
            self.assertIsNotNone(rows[0]["thresholds"])
            self.assertTrue(rows[0]["thresholds"]["pass"])
            self.assertEqual(rows[0]["gate"]["thresholds"]["limits"], gate.threshold_limits())
            st = eng.status()
            self.assertEqual(st["thresholds"], gate.threshold_limits())
            self.assertEqual(st["last_cycle"]["thresholds"]["limits"], gate.threshold_limits())
            self.assertEqual(len(st["last_cycle"]["thresholds"]["metrics"]), 1)

    def test_real_evolution_dir_is_untouched(self):
        """用临时目录跑，不改真实 data/evolution 的两轮留档。"""
        real = ROOT / "data" / "evolution" / "history.jsonl"
        before = real.read_bytes() if real.is_file() else None
        with tempfile.TemporaryDirectory() as d:
            eng = self._engine(Path(d))
            eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                               payload={"dispute": True, "question": _short_q("开始运行"),
                                        "student_answer": "启动运行"})
            eng.run_cycle()
        after = real.read_bytes() if real.is_file() else None
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
