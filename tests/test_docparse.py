"""文档解析子智能体测试：PDF / Word / PPTX / Excel / 图片OCR / 文本 / HTML / CSV + 上传接口。"""
from __future__ import annotations

import importlib.util
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import docparse  # noqa: E402
from app.contracts import AgentError  # noqa: E402
from app.llm import LLMClient  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402

SAMPLE_LINES = [
    "在 Python 中，函数是组织好的、可以重复使用的一段代码。",
    "print 负责把内容显示到屏幕上，它不会改变变量的值。",
    "return 负责把计算结果交回给调用函数的地方，并立刻结束当前函数的执行。",
    "如果函数里没有执行 return 语句，这个函数会返回 None。",
    "变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。",
    "列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。",
    "字典用键值对保存数据，通过键可以快速找到对应的值。",
    "循环用于重复执行一段代码，for 循环适合遍历列表和字典。",
    "条件语句根据判断结果选择执行哪一段代码，if 后面跟判断条件。",
]
SAMPLE = "\n".join(SAMPLE_LINES)


def make_docx() -> bytes:
    from docx import Document
    doc = Document()
    doc.add_heading("Python 基础：函数与返回值", level=1)
    for ln in SAMPLE_LINES:
        doc.add_paragraph(ln)
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "关键字"
    t.cell(0, 1).text = "作用"
    t.cell(1, 0).text = "print"
    t.cell(1, 1).text = "把内容显示到屏幕上"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "Python 函数"
    s1.placeholders[1].text = "函数是组织好的、可以重复使用的一段代码。\nreturn 负责把计算结果交回给调用函数的地方。"
    s2 = prs.slides.add_slide(prs.slide_layouts[5])
    s2.shapes.title.text = "变量与列表"
    tb = s2.shapes.add_textbox(Inches(1), Inches(2), Inches(6), Inches(1))
    tb.text_frame.text = "变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def make_xlsx() -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "概念表"
    ws.append(["术语", "含义"])
    ws.append(["print", "负责把内容显示到屏幕上"])
    ws.append(["return", "负责把计算结果交回给调用函数的地方"])
    ws2 = wb.create_sheet("易混点")
    ws2.append(["列表", "可以按顺序存放多个元素的数据结构，用方括号表示"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_pdf(text: str = "Function is a reusable block of code. Return sends the result back.") -> bytes:
    """手搓一个最小可用的单页 PDF（Helvetica ASCII 文本）。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


CJK_FONT = next((p for p in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc") if Path(p).exists()), None)


def make_png(text: str = "函数是可以重复使用的代码块") -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (640, 130), "white")
    d = ImageDraw.Draw(img)
    font = ImageFont.truetype(CJK_FONT, 34) if CJK_FONT else ImageFont.load_default()
    d.text((24, 36), text, fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class DocParseTest(unittest.TestCase):
    def test_docx_paragraphs_and_table(self):
        r = docparse.parse_file("讲义.docx", make_docx())
        self.assertEqual(r["kind"], "docx")
        self.assertEqual(r["label"], "Word")
        self.assertIn("函数是组织好的", r["text"])
        self.assertIn("print | 把内容显示到屏幕上", r["text"])
        self.assertGreaterEqual(r["meta"]["paragraphs"], 9)
        self.assertEqual(r["meta"]["table_rows"], 2)
        self.assertIn("Word", r["summary"])

    def test_pptx_slides_and_notes(self):
        r = docparse.parse_file("课件.pptx", make_pptx())
        self.assertEqual(r["kind"], "pptx")
        self.assertEqual(r["meta"]["slides"], 2)
        self.assertIn("【第 1 页】", r["text"])
        self.assertIn("return 负责把计算结果交回", r["text"])
        self.assertIn("变量是给数据起的名字", r["text"])

    def test_xlsx_sheets_and_rows(self):
        r = docparse.parse_file("概念.xlsx", make_xlsx())
        self.assertEqual(r["kind"], "xlsx")
        self.assertEqual(r["meta"]["sheets"], 2)
        self.assertIn("【工作表：概念表】", r["text"])
        self.assertIn("print | 负责把内容显示到屏幕上", r["text"])
        self.assertIn("【工作表：易混点】", r["text"])

    def test_pdf_text(self):
        r = docparse.parse_file("paper.pdf", make_pdf())
        self.assertEqual(r["kind"], "pdf")
        self.assertEqual(r["meta"]["pages"], 1)
        self.assertIn("reusable block of code", r["text"])
        self.assertIn("1 页", r["summary"])

    def test_csv_and_tsv(self):
        r = docparse.parse_file("表.csv", "术语,含义\nprint,显示到屏幕\nreturn,交回结果\n".encode("utf-8-sig"))
        self.assertEqual(r["kind"], "csv")
        self.assertIn("print | 显示到屏幕", r["text"])
        self.assertEqual(r["meta"]["rows"], 3)
        r2 = docparse.parse_file("表.tsv", "术语\t含义\nprint\t显示\n".encode("gbk"))
        self.assertIn("print | 显示", r2["text"])

    def test_html_strips_tags_and_scripts(self):
        raw = "<html><head><style>p{color:red}</style><script>alert('x')</script></head><body><h1>函数</h1><p>函数是<strong>可复用</strong>的代码。</p></body></html>"
        r = docparse.parse_file("page.html", raw.encode("utf-8"))
        self.assertEqual(r["kind"], "html")
        self.assertIn("函数是可复用的代码。", r["text"])
        self.assertNotIn("alert", r["text"])
        self.assertNotIn("color:red", r["text"])

    def test_text_and_markdown(self):
        r = docparse.parse_file("笔记.md", "# 标题\n\n函数是代码块。\n".encode("utf-8"))
        self.assertEqual(r["kind"], "text")
        self.assertIn("函数是代码块。", r["text"])
        self.assertEqual(r["meta"]["lines"], 2)

    @unittest.skipUnless(CJK_FONT and importlib.util.find_spec("rapidocr_onnxruntime") is not None,
                         "本机没有中文字体或未装 OCR 可选依赖，跳过 OCR 真识别测试")
    def test_image_ocr(self):
        r = docparse.parse_file("截图.png", make_png())
        self.assertEqual(r["kind"], "image")
        self.assertTrue(r["ocr_used"])
        self.assertIn("函数", r["text"])
        self.assertIn("OCR", r["summary"])

    def test_unsupported_empty_and_corrupt(self):
        with self.assertRaises(AgentError) as cm:
            docparse.parse_file("a.exe", b"MZ")
        self.assertEqual(cm.exception.code, "UNSUPPORTED_FILE")
        with self.assertRaises(AgentError) as cm:
            docparse.parse_file("a.pdf", b"")
        self.assertEqual(cm.exception.code, "EMPTY_FILE")
        with self.assertRaises(AgentError) as cm:
            docparse.parse_file("坏.pdf", b"this is not a pdf at all")
        self.assertIn(cm.exception.code, ("PARSE_FAILED", "NO_TEXT"))
        with self.assertRaises(AgentError) as cm:
            docparse.parse_file("空.docx", make_docx_empty())
        self.assertEqual(cm.exception.code, "NO_TEXT")

    def test_too_large(self):
        with mock.patch.object(docparse, "MAX_BYTES", 10):
            with self.assertRaises(AgentError) as cm:
                docparse.parse_file("a.txt", b"x" * 11)
            self.assertEqual(cm.exception.code, "FILE_TOO_LARGE")

    def test_ocr_unavailable_is_explicit(self):
        old_engine, old_err = docparse._ocr_engine, docparse._ocr_err
        docparse._ocr_engine, docparse._ocr_err = None, "测试禁用"
        try:
            with self.assertRaises(AgentError) as cm:
                docparse.parse_file("a.png", b"\x89PNG" + b"0" * 5000)
            self.assertEqual(cm.exception.code, "OCR_UNAVAILABLE")
        finally:
            docparse._ocr_engine, docparse._ocr_err = old_engine, old_err

    def test_ocr_injected_into_docx_image(self):
        """带内嵌图片的 docx：图片文字经 OCR 进入正文（用假 OCR 引擎避免依赖模型）。"""
        from docx import Document
        doc = Document()
        doc.add_paragraph("这是一段很短的正文。")
        # 造一张 1x1 不够大，用随机 PNG 体积 >= 4096 字节
        import os
        doc.add_picture(io.BytesIO(make_big_png()))
        buf = io.BytesIO(); doc.save(buf)
        with mock.patch.object(docparse, "ocr_image", return_value="图里的公式：E=mc^2"):
            r = docparse.parse_file("图文.docx", buf.getvalue())
        self.assertIn("图里的公式：E=mc^2", r["text"])
        self.assertTrue(r["ocr_used"])
        self.assertIn("1 张文档内图片", " ".join(r["notes"]))


def make_docx_empty() -> bytes:
    from docx import Document
    doc = Document()
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_big_png() -> bytes:
    """生成一张随机噪声 PNG，保证字节数 > 4096（绕开小图标过滤）。"""
    import random
    from PIL import Image
    rnd = random.Random(7)
    img = Image.new("RGB", (64, 64))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(64 * 64)])
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class LoaderAgentFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = MultiLevelAgent(Path(self.tmp.name) / "t.db", LLMClient("offline"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_ingest_file_docx_full_flow(self):
        res = self.agent.ingest_file("Python讲义.docx", make_docx())
        mat = res["material"]
        self.assertEqual(mat["source"]["kind"], "docx")
        self.assertEqual(mat["source"]["filename"], "Python讲义.docx")
        self.assertEqual(mat["title"], "Python讲义")  # 没填标题时用文件名
        self.assertGreaterEqual(len(res["knowledge_points"]), 6)
        self.assertGreaterEqual(len(res["questions"]), 12)
        self.assertEqual(res["run"]["kind"], "ingest_file")
        self.assertEqual(res["run"]["steps"][0]["agent"], "loader_agent")
        self.assertEqual(res["run"]["steps"][0]["kind"], "docx")
        # 资料库列表也带来源
        listed = self.agent.list_materials()
        self.assertEqual(listed[0]["source"]["label"], "Word")
        detail = self.agent.detail(mat["id"])
        self.assertEqual(detail["material"]["source"]["filename"], "Python讲义.docx")

    def test_ingest_file_title_override_and_no_questions(self):
        res = self.agent.ingest_file("x.pptx", make_pptx(), title="自定义标题", auto_questions=False)
        self.assertEqual(res["material"]["title"], "自定义标题")
        self.assertEqual(res["questions"], [])
        self.assertEqual(res["material"]["source"]["label"], "PPTX")

    def test_parse_file_preview_does_not_write(self):
        p = self.agent.parse_file("x.xlsx", make_xlsx())
        self.assertEqual(p["kind"], "xlsx")
        self.assertIn("print", p["text"])
        self.assertEqual(p["steps"][0]["agent"], "loader_agent")
        self.assertEqual(self.agent.list_materials(), [])

    def test_parse_failure_bubbles_without_creating_material(self):
        with self.assertRaises(AgentError):
            self.agent.ingest_file("x.pdf", b"broken")
        self.assertEqual(self.agent.list_materials(), [])

    def test_store_migrates_old_materials_table(self):
        db = Path(self.tmp.name) / "old.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE materials(id TEXT PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL, summary TEXT, mode TEXT, created_at REAL NOT NULL)")
        con.execute("INSERT INTO materials VALUES('m1','旧资料','正文','摘要','offline',1.0)")
        con.commit(); con.close()
        from app.store import Store
        st = Store(db)
        m = st.get_material("m1")
        self.assertEqual(m["title"], "旧资料")
        self.assertIsNone(m["source"])
        con2 = sqlite3.connect(db)
        try:
            cols = {r[1] for r in con2.execute("PRAGMA table_info(materials)")}
        finally:
            con2.close()
        self.assertIn("source", cols)

    def test_ingest_with_previewed_source_keeps_origin(self):
        """先 parse 预览、用户改字、再提交：来源信息随请求带回来，资料仍标为文件来源。"""
        p = self.agent.parse_file("讲义.docx", make_docx())
        src = {k: p[k] for k in ("filename", "kind", "label", "summary", "chars", "ocr_used", "notes", "meta")}
        src["evil"] = "x" * 9999  # 白名单外字段应被丢掉
        res = self.agent.ingest(p["text"] + "\n补充一句：异常用于处理错误。", "我的标题", source=src)
        m = res["material"]
        self.assertEqual(m["source"]["label"], "Word")
        self.assertEqual(m["source"]["filename"], "讲义.docx")
        self.assertNotIn("evil", m["source"])
        self.assertEqual(res["run"]["kind"], "ingest_file")
        self.assertEqual(res["run"]["steps"][0]["agent"], "material_agent")  # 这次没走 loader，因为文本已解析

    def test_http_ingest_accepts_source(self):
        from fastapi.testclient import TestClient
        from app import server
        old = server.agent
        server.agent = self.agent
        try:
            c = TestClient(server.app)
            r = c.post("/api/materials", json={
                "title": "带来源", "text": SAMPLE,
                "source": {"filename": "a.pdf", "kind": "pdf", "label": "PDF", "summary": "PDF · 1 页", "chars": 99}})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["material"]["source"]["label"], "PDF")
            self.assertEqual(r.json()["run"]["kind"], "ingest_file")
        finally:
            server.agent = old

    def test_http_upload_and_parse(self):
        from fastapi.testclient import TestClient
        from app import server
        old = server.agent
        server.agent = self.agent
        try:
            c = TestClient(server.app)
            raw = make_docx()
            r = c.post("/api/files/parse", files={"file": ("讲义.docx", raw, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["label"], "Word")
            self.assertIn("函数是组织好的", body["text"])
            self.assertEqual(self.agent.list_materials(), [])

            r2 = c.post("/api/materials/upload", files={"file": ("讲义.docx", raw, "application/octet-stream")},
                        data={"title": "上传标题", "auto_questions": "true"})
            self.assertEqual(r2.status_code, 200, r2.text)
            b2 = r2.json()
            self.assertEqual(b2["material"]["title"], "上传标题")
            self.assertEqual(b2["material"]["source"]["label"], "Word")
            self.assertGreaterEqual(len(b2["knowledge_points"]), 6)

            r3 = c.post("/api/files/parse", files={"file": ("病毒.exe", b"MZ", "application/octet-stream")})
            self.assertEqual(r3.status_code, 400)
            self.assertEqual(r3.json()["error_code"], "UNSUPPORTED_FILE")
        finally:
            server.agent = old


if __name__ == "__main__":
    unittest.main()
