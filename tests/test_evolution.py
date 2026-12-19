"""自我迭代引擎测试：奖励模型 / 反思 / 策略白名单 / 评估门 / 晋升与回滚。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import offline_nlp as off  # noqa: E402
from app.evolution import gate, reflect, reward  # noqa: E402
from app.evolution import policy as pol  # noqa: E402
from app.evolution.engine import EvolutionEngine  # noqa: E402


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


def _write_golden(dir_path: Path) -> Path:
    p = dir_path / "golden.json"
    p.write_text(json.dumps({"items": _synthetic_items()}, ensure_ascii=False), encoding="utf-8")
    return p


class RewardTests(unittest.TestCase):
    def test_full_marks_is_A(self):
        r = reward.compute_reward({"correct": 1, "quality": 1, "feedback": 1, "creation": 1, "efficiency": 1})
        self.assertEqual(r["reward"], 1.0)
        self.assertEqual(r["grade"], "A")
        self.assertFalse(r["need_reflect"])

    def test_hard_violation_forces_zero(self):
        r = reward.compute_reward({"correct": 1, "quality": 1}, violations=["fabricated_quote"])
        self.assertEqual(r["reward"], 0.0)
        self.assertEqual(r["grade"], "D")
        self.assertTrue(r["need_reflect"])

    def test_missing_signals_are_neutral(self):
        r = reward.compute_reward({})
        self.assertEqual(r["reward"], 0.5)
        self.assertEqual(set(r["missing"]), set(reward.DIMS))
        self.assertTrue(r["need_reflect"])

    def test_dispute_feedback_lowers_reward(self):
        good = reward.compute_reward({"correct": 1, "quality": 1, "feedback": 1, "efficiency": 1})
        bad = reward.compute_reward({"correct": 0, "quality": 1, "feedback": 0, "efficiency": 1})
        self.assertLess(bad["reward"], good["reward"])
        self.assertTrue(bad["need_reflect"])


class PolicyTests(unittest.TestCase):
    def test_reject_unknown_knob(self):
        with self.assertRaises(pol.PolicyError):
            pol.validate_policy({"grader": {"hack": 1}})
        with self.assertRaises(pol.PolicyError):
            pol.validate_policy({"safety": {"allow_answer_leak": True}})

    def test_reject_bad_pair_and_out_of_range(self):
        for bad in (["a", "b"], ["不", "是"], ["一二三四五", "好"], ["同", "同"], ["", "好"]):
            with self.assertRaises(pol.PolicyError):
                pol.validate_policy({"grader": {"synonyms_extra": [bad]}})
        with self.assertRaises(pol.PolicyError):
            pol.validate_policy({"grader": {"partial_min_ratio": 0.9}})

    def test_apply_action_adds_synonym_and_flips_grade(self):
        q = _short_q("开始运行")
        self.assertNotEqual(off.grade_answer(q, "启动运行")["verdict"], "correct")
        cand = pol.apply_action(pol.default_policy(), {"type": "add_synonym", "pair": ["启动", "开始"]})
        self.assertEqual(off.grade_answer(q, "启动运行", policy=cand)["verdict"], "correct")

    def test_apply_action_rejects_existing_synonym(self):
        with self.assertRaises(pol.PolicyError):
            pol.apply_action(pol.default_policy(), {"type": "add_synonym", "pair": ["马上", "立刻"]})

    def test_advice_action_cannot_change_policy(self):
        with self.assertRaises(pol.PolicyError):
            pol.apply_action(pol.default_policy(), {"type": "advice"})

    def test_clause_equiv_flips_grade_and_rejects_negation(self):
        ref, stu = "重复执行一段代码", "反复运行这段代码"
        q = _short_q(ref)
        self.assertNotEqual(off.grade_answer(q, stu)["verdict"], "correct")
        cand = pol.apply_action(pol.default_policy(),
                                {"type": "add_clause_equiv", "pair": [stu, ref]})
        self.assertEqual(off.grade_answer(q, stu, policy=cand)["verdict"], "correct")
        with self.assertRaises(pol.PolicyError):
            pol.validate_policy({"grader": {"clause_equivalents": [["不会改变变量的值", "会改变变量的值"]]}})


class ReflectTests(unittest.TestCase):
    def test_extract_synonym_pair(self):
        pair = reflect.extract_synonym_pair("开始运行", "启动运行")
        self.assertEqual(pair, ("启动", "开始"))

    def test_extract_returns_none_when_already_correct(self):
        self.assertIsNone(reflect.extract_synonym_pair("开始运行", "开始运行"))

    def test_dispute_episode_makes_synonym_lesson(self):
        ep = {"kind": "grade", "signals": {"feedback": 0, "correct": 0},
              "payload": {"dispute": True, "question": _short_q("开始运行"), "student_answer": "启动运行"}}
        lessons = reflect.reflect_episode(ep)
        self.assertEqual(len(lessons), 1)
        self.assertEqual(lessons[0]["action"], {"type": "add_synonym", "pair": ["启动", "开始"]})

    def test_dispute_without_pair_falls_back_to_tune(self):
        ep = {"kind": "grade", "signals": {"feedback": 0, "correct": 0},
              "payload": {"dispute": True, "question": _short_q("结果交回调用处"), "student_answer": "答案还给调用的地方"}}
        lessons = reflect.reflect_episode(ep)
        self.assertEqual(lessons[0]["action"]["type"], "tune")

    def test_dispute_long_clause_makes_clause_equiv_lesson(self):
        ep = {"kind": "grade", "signals": {"feedback": 0, "correct": 0},
              "payload": {"dispute": True, "question": _short_q("重复执行一段代码"),
                          "student_answer": "反复运行这段代码"}}
        lessons = reflect.reflect_episode(ep)
        self.assertEqual(lessons[0]["action"]["type"], "add_clause_equiv")
        self.assertEqual(lessons[0]["action"]["pair"], ["反复运行这段代码", "重复执行一段代码"])

    def test_hard_violation_lesson_is_advice_only(self):
        ep = {"kind": "material", "violations": ["fabricated_quote"], "payload": {}}
        lessons = reflect.reflect_episode(ep)
        self.assertEqual(lessons[0]["action"], {"type": "advice"})


class GateTests(unittest.TestCase):
    def test_gate_accepts_gain_without_regression(self):
        items = _synthetic_items()
        base = pol.default_policy()
        cand = pol.apply_action(base, {"type": "add_synonym", "pair": ["启动", "开始"]})
        res = gate.evaluate_candidate(cand, base, items,
                                      target_case={"question": _short_q("开始运行"), "student_answer": "启动运行"})
        self.assertTrue(res["accepted"], res["reasons"])
        self.assertEqual(res["regressions"], [])
        self.assertIn("S-3", res["gains"])
        self.assertEqual(res["target"]["got"], "correct")

    def test_gate_rejects_regression(self):
        items = _synthetic_items()
        base = pol.default_policy()
        cand = pol.validate_policy({"grader": {"synonyms_extra": [], "partial_min_ratio": 0.65}})
        res = gate.evaluate_candidate(cand, base, items)
        self.assertFalse(res["accepted"])
        self.assertIn("S-5", res["regressions"])

    def test_gate_rejects_when_target_not_fixed(self):
        items = _synthetic_items()
        base = pol.default_policy()
        cand = pol.validate_policy({"grader": {"synonyms_extra": [], "partial_min_ratio": 0.45}})
        res = gate.evaluate_candidate(cand, base, items,
                                      target_case={"question": _short_q("结果交回调用处"), "student_answer": "答案还给调用的地方"})
        self.assertFalse(res["accepted"])
        self.assertFalse(res["target"]["ok"])


class EngineTests(unittest.TestCase):
    def _engine(self, tmp: Path) -> EvolutionEngine:
        return EvolutionEngine(base_dir=tmp / "evo", golden_path=_write_golden(tmp))

    def test_cycle_promotes_then_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            self.assertEqual(eng.status()["version"], 1)
            ep = eng.record_episode("grade", signals={"feedback": 0, "correct": 0, "quality": 1},
                                    payload={"dispute": True, "question": _short_q("开始运行"),
                                             "student_answer": "启动运行"})
            self.assertTrue(ep["need_reflect"])
            out = eng.run_cycle()
            self.assertEqual(len(out["iterate"]["promoted"]), 1)
            self.assertEqual(out["version"], 2)
            self.assertIn(["启动", "开始"], out["policy"]["grader"]["synonyms_extra"])
            # 新策略已生效：从磁盘读到的策略能改变批改结果
            loaded = pol.load_policy(tmp / "evo")
            self.assertEqual(off.grade_answer(_short_q("开始运行"), "启动运行", policy=loaded)["verdict"], "correct")
            # 回滚
            rb = eng.rollback(1)
            self.assertEqual(rb["version"], 1)
            self.assertEqual(eng.current_policy()["grader"]["synonyms_extra"], [])

    def test_cycle_rejects_tune_that_does_not_fix(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                               payload={"dispute": True, "question": _short_q("结果交回调用处"),
                                        "student_answer": "答案还给调用的地方"})
            out = eng.run_cycle()
            self.assertEqual(out["version"], 1)
            self.assertEqual(len(out["iterate"]["rejected"]), 1)

    def test_reflect_dedupes_same_lesson(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            for _ in range(2):
                eng.record_episode("grade", signals={"feedback": 0, "correct": 0},
                                   payload={"dispute": True, "question": _short_q("开始运行"),
                                            "student_answer": "启动运行"})
            eng.reflect()
            st = eng.status()
            self.assertEqual(st["lessons"]["total"], 1)
            self.assertEqual(st["lessons"]["items"][0]["count"], 2)
            self.assertEqual(st["lessons"]["open"], 1)

    def test_record_episode_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            eng = self._engine(tmp)
            a = eng.record_episode("grade", signals={"quality": 1}, episode_id="ep_fixed")
            b = eng.record_episode("grade", signals={"quality": 0}, episode_id="ep_fixed")
            self.assertEqual(a["reward"], b["reward"])
            self.assertEqual(len(eng.episodes()), 1)

    def test_rollback_unknown_version_raises(self):
        with tempfile.TemporaryDirectory() as d:
            eng = self._engine(Path(d))
            with self.assertRaises(pol.PolicyError):
                eng.rollback(99)


if __name__ == "__main__":
    unittest.main()
