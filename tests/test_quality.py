"""拆解与出题质量测试：乱码识别、断行还原、知识点数量与逻辑、题目可读性。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import docparse, offline_nlp as off  # noqa: E402
from app.contracts import quote_in_source, validate_kp, validate_question  # noqa: E402
from app.llm import LLMClient  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402

SAMPLE = """在 Python 中，函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
return 负责把计算结果交回给调用函数的地方，并立刻结束当前函数的执行。
如果函数里没有执行 return 语句，这个函数会返回 None。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。
字典用键值对保存数据，通过键可以快速找到对应的值。
循环用于重复执行一段代码，for 循环适合遍历列表和字典。
条件语句根据判断结果选择执行哪一段代码，if 后面跟判断条件。"""


class PdfTextRecoveryTest(unittest.TestCase):
    def test_slash_garbage_detected(self):
        garbage = "/A8 /BZ /AG /BO /AG Ꜳ /D4 /CX/BR /BAꜸ /CM /AQ /CJ /B0 /BF /BV /B7 /DB /CJ /B0 /AQ /B4 /A5"
        self.assertTrue(docparse.looks_garbled(garbage))

    def test_control_char_garbage_detected(self):
        garbage = "\x00\x02\n\x02\n\x03\n\x04\n" * 10 + "y=f x( )"
        self.assertTrue(docparse.looks_garbled(garbage))

    def test_normal_text_not_flagged(self):
        self.assertFalse(docparse.looks_garbled("单调增加函数的图形是沿x轴正向上升的，如图1.14所示。"))
        self.assertFalse(docparse.looks_garbled("The quick brown fox jumps over the lazy dog. Normal English text."))
        self.assertFalse(docparse.looks_garbled("变量是给数据起的名字。"))

    def test_reflow_merges_wrapped_lines(self):
        raw = "第一行没结束\n第二行接着写。\n13\n下一句开始\n继续写完。"
        self.assertEqual(docparse.reflow_lines(raw), "第一行没结束第二行接着写。\n下一句开始继续写完。")

    def test_reflow_keeps_headings(self):
        raw = "§2 函数\n单调增加函数的图形是沿x轴正向上升的。"
        self.assertEqual(docparse.reflow_lines(raw), "§2 函数\n单调增加函数的图形是沿x轴正向上升的。")

    def test_ocr_page_limit_env(self):
        import os
        old = os.environ.get("MULTIAGENT_OCR_PAGES")
        try:
            os.environ["MULTIAGENT_OCR_PAGES"] = "3"
            self.assertEqual(docparse._ocr_page_limit(), 3)
            os.environ["MULTIAGENT_OCR_PAGES"] = "bad"
            self.assertEqual(docparse._ocr_page_limit(), docparse.OCR_PAGE_LIMIT)
        finally:
            if old is None:
                os.environ.pop("MULTIAGENT_OCR_PAGES", None)
            else:
                os.environ["MULTIAGENT_OCR_PAGES"] = old


class ExtractQualityTest(unittest.TestCase):
    def test_more_kps_and_logic(self):
        kps = off.extract_kps(SAMPLE)
        titles = [k["title"] for k in kps]
        self.assertGreaterEqual(len(kps), 10)
        for t in ("函数", "print", "return", "变量", "赋值语句", "列表", "字典", "循环", "for 循环", "条件语句"):
            self.assertIn(t, titles)
        pre = {k["title"]: k["prerequisites"] for k in kps}
        self.assertIn("函数", pre["return"])
        self.assertIn("变量", pre["赋值语句"])
        self.assertIn("列表", pre["循环"])
        self.assertIn("循环", pre["for 循环"])
        for kp in kps:
            validate_kp(kp, SAMPLE)
            self.assertTrue(quote_in_source(kp["quote"], SAMPLE))

    def test_table_rows_and_header(self):
        text = "术语 | 含义\nprint | 负责把内容显示到屏幕上\n列表 | 可以按顺序存放多个元素\n关键字 | 作用\n"
        kps = off.extract_kps(text)
        titles = [k["title"] for k in kps]
        self.assertEqual(titles, ["print", "列表"])
        for kp in kps:
            self.assertNotIn("|", kp["title"])
            self.assertNotIn("|", kp["statement"])
        self.assertTrue(kps[0]["statement"].startswith("print 负责"))
        self.assertTrue(kps[1]["statement"].startswith("列表可以"))

    def test_heading_line_not_kp(self):
        text = "Python 基础：函数与返回值\n变量是给数据起的名字。"
        titles = [k["title"] for k in off.extract_kps(text)]
        self.assertEqual(titles, ["变量"])

    def test_named_pattern_term_after_chengwei(self):
        text = "含有有限个元素的集合称为有限集；不含任何元素的集合称为空集。"
        titles = [k["title"] for k in off.extract_kps(text)]
        self.assertEqual(titles, ["有限集", "空集"])

    def test_toc_and_formula_noise_skipped(self):
        text = ("3.3 Taylor公式的简单应用3.4函数单调性的判别法.\n"
                "/A8 /BZ /AG /BO /AG\n"
                "变量是给数据起的名字。")
        titles = [k["title"] for k in off.extract_kps(text)]
        self.assertEqual(titles, ["变量"])

    def test_can_extract_more_than_ten(self):
        terms = ["变量", "函数", "列表", "字典", "循环", "条件语句", "赋值语句", "整数集",
                 "自然数集", "有理数集", "实数集", "有限集", "空集", "无限集", "集合"]
        text = "\n".join(f"{t}是用来学习测试的概念。" for t in terms)
        kps = off.extract_kps(text)
        self.assertGreaterEqual(len(kps), 15)


class QuestionQualityTest(unittest.TestCase):
    def setUp(self):
        self.kps = off.extract_kps(SAMPLE)
        self.titles = [k["title"] for k in self.kps]
        self.by_title = {k["title"]: k for k in self.kps}

    def test_choice_is_concept_recognition_with_short_options(self):
        kp = self.by_title["变量"]
        qs = off.make_questions(kp, 1, self.titles)
        choice = next(q for q in qs if q["type"] == "choice")
        self.assertIn("哪个概念", choice["stem"])
        self.assertEqual(choice["answer"], "变量")
        self.assertIn("变量", choice["options"])
        self.assertEqual(len(choice["options"]), 4)
        for opt in choice["options"]:
            self.assertLessEqual(len(opt), 10)  # 选项是概念名，不是整句
        self.assertEqual(len(set(choice["options"])), len(choice["options"]))
        validate_question(choice)

    def test_choice_does_not_leak_answer_in_stem(self):
        for i, kp in enumerate(self.kps):
            qs = off.make_questions(kp, 1, self.titles)
            choice = next((q for q in qs if q["type"] == "choice"), None)
            if choice and "哪个概念" in choice["stem"]:
                stem = choice["stem"]
                self.assertNotIn(f"「{kp['title']}」", stem)

    def test_judge_false_by_swapping_term(self):
        kp = self.by_title["列表"]
        qs = off.make_questions(kp, 2, self.titles)
        judge = next(q for q in qs if q["type"] == "judge")
        self.assertEqual(judge["answer"], "错")
        self.assertIn("列表", judge["explanation"])
        validate_question(judge)

    def test_cloze_blanks_title_and_answer_in_quote(self):
        for i, kp in enumerate(self.kps):
            qs = off.make_questions(kp, i, self.titles)
            cloze = next(q for q in qs if q["type"] == "cloze")
            self.assertIn("____", cloze["stem"])
            self.assertIn(cloze["answer"], kp["quote"])
            self.assertNotIn(cloze["answer"], cloze["stem"])
            validate_question(cloze)

    def test_short_question_is_plain(self):
        qs = off.make_questions(self.by_title["变量"], 0, self.titles)
        short = next(q for q in qs if q["type"] == "short")
        self.assertEqual(short["stem"], "用自己的话说说：「变量」是什么？")
        self.assertEqual(short["answer"], self.by_title["变量"]["statement"])


class PipelineQualityTest(unittest.TestCase):
    def test_ingest_keeps_prerequisites(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = MultiLevelAgent(Path(tmp) / "t.db", LLMClient("offline"))
            res = agent.ingest(SAMPLE, "测试资料")
            kps = res["knowledge_points"]
            self.assertGreaterEqual(len(kps), 10)
            self.assertEqual(len(res["questions"]), len(kps) * 2)
            self.assertTrue(any(k["prerequisites"] for k in kps))
            detail = agent.detail(res["material"]["id"])
            self.assertTrue(any(k["prerequisites"] for k in detail["knowledge_points"]))


if __name__ == "__main__":
    unittest.main()
