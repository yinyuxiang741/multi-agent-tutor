"""文档解析：把 PDF / Word / PPTX / Excel / 图片 / 文本 文件变成干净的文字。

原则：
- 能抽文本就抽文本（pypdf / python-docx / python-pptx / openpyxl）；
- 扫描件、图片、文档内嵌图片走 OCR（rapidocr_onnxruntime，本地离线模型）；
- 抽不出来就明确报错（带错误码），绝不返回空资料骗下游。
"""
from __future__ import annotations

import csv
import html
import io
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

from .contracts import AgentError

MAX_BYTES = 25 * 1024 * 1024  # 单文件上限 25MB

# 扩展名 -> (kind, 中文标签)
SUPPORTED: dict[str, tuple[str, str]] = {
    ".pdf": ("pdf", "PDF"),
    ".docx": ("docx", "Word"),
    ".pptx": ("pptx", "PPTX"),
    ".xlsx": ("xlsx", "Excel"),
    ".xlsm": ("xlsx", "Excel"),
    ".csv": ("csv", "CSV"),
    ".tsv": ("csv", "CSV"),
    ".txt": ("text", "文本"),
    ".md": ("text", "Markdown"),
    ".html": ("html", "网页"),
    ".htm": ("html", "网页"),
    ".png": ("image", "图片"),
    ".jpg": ("image", "图片"),
    ".jpeg": ("image", "图片"),
    ".webp": ("image", "图片"),
    ".bmp": ("image", "图片"),
    ".tif": ("image", "图片"),
    ".tiff": ("image", "图片"),
}

# 文档内嵌图片最多 OCR 张数（避免一份图册拖几分钟）
OCR_BUDGET = 8
OCR_MIN_SCORE = 0.35
# 文字层乱码/扫描的 PDF 单次最多 OCR 多少页（环境变量 MULTIAGENT_OCR_PAGES 可调）
OCR_PAGE_LIMIT = 15
OCR_RENDER_DPI = 130

_ocr_engine = None
_ocr_err = ""
_ocr_lock = threading.Lock()


# ---------------------------------------------------------------- OCR
def _get_ocr():
    """懒加载 OCR 引擎（首次约 0.6 秒）；加载失败记下原因，不反复重试。"""
    global _ocr_engine, _ocr_err
    if _ocr_engine is not None or _ocr_err:
        return _ocr_engine
    with _ocr_lock:
        if _ocr_engine is None and not _ocr_err:
            try:
                from rapidocr_onnxruntime import RapidOCR  # 延迟导入：没装也不影响文本类资料
                _ocr_engine = RapidOCR()
            except Exception as exc:  # pragma: no cover - 取决于环境
                _ocr_err = f"{type(exc).__name__}: {str(exc)[:160]}"
    return _ocr_engine


def ocr_image(data: bytes) -> str:
    """识别一张图片里的文字；引擎不可用时抛 OCR_UNAVAILABLE。"""
    engine = _get_ocr()
    if engine is None:
        raise AgentError("OCR_UNAVAILABLE", f"图片文字识别（OCR）引擎不可用：{_ocr_err or '未安装 rapidocr_onnxruntime'}", 503)
    try:
        result, _ = engine(data)
    except Exception as exc:
        raise AgentError("PARSE_FAILED", f"图片识别失败：{type(exc).__name__}: {str(exc)[:120]}") from exc
    if not result:
        return ""
    lines = []
    for item in result:
        if len(item) >= 3 and str(item[1]).strip():
            try:
                score = float(item[2])
            except (TypeError, ValueError):
                score = 1.0
            if score >= OCR_MIN_SCORE:
                lines.append(str(item[1]).strip())
    return "\n".join(lines)


# ---------------------------------------------------------------- PDF 段落还原
_TERMINAL_CHARS = "。！？；：．.!?;:"
_HEAD_START = re.compile(
    r"^(?:第[一二三四五六七八九十百零\d]+[章节讲篇]|§\s*\d|\d+(?:\.\d+)+\s|[一二三四五六七八九十]+、|"
    r"（[一二三四五六七八九十]+）|\([一二三四五六七八九十]+\)|[图表例]\s*\d|解\s*[：:（(]|证明|注意[：:]|【)"
)
_PAGE_NO_LINE = re.compile(r"^[-—\s]*\d{1,3}[-—\s]*$")


def reflow_lines(text: str) -> str:
    """把 PDF/OCR 按版面切出来的碎行拼回整句。

    OCR 和 PDF 文本层都是「一行一行」的：一句话常被折成两行（如「教 / 材共四册」）。
    不拼回去的话，知识点会碎成「材共四册」「位同学都」这种半截词。
    规则：上一行没有句末标点、且不是标题/短行 → 和下一行拼起来；页码行直接丢掉。
    """
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    out: list[str] = []
    buf = ""
    for ln in lines:
        if _PAGE_NO_LINE.match(ln):
            continue
        if not buf:
            buf = ln
            continue
        prev = buf[-1]
        prev_is_heading = bool(_HEAD_START.match(buf))
        if prev not in _TERMINAL_CHARS and not prev_is_heading and not _HEAD_START.match(ln):
            if re.search(r"[A-Za-z0-9]$", buf) and re.match(r"[A-Za-z0-9]", ln):
                buf += " " + ln
            else:
                buf += ln
        else:
            out.append(buf)
            buf = ln
    if buf:
        out.append(buf)
    return "\n".join(out)


# ---------------------------------------------------------------- PDF 乱码识别
_GARBAGE_TOKEN = re.compile(r"/[A-Za-z0-9]{1,4}\b")


def looks_garbled(text: str) -> bool:
    """判断抽出的文字是不是乱码。

    PDF 里的中文字体没有 ToUnicode 映射时（常见于老式排版软件导出的 PDF），
    pypdf 会抽出「/A8 /BZ /AG…」或一串控制字符——看着有几千字，其实一个字都读不了。
    判定：中文占比够高 → 正常；中文很少时，出现大量 /XX 记号、控制字符或私用区字符 → 乱码。
    """
    s = re.sub(r"\s+", "", text or "")
    if len(s) < 20:
        return False
    cjk = len(re.findall(r"[\u4e00-\u9fff]", s))
    if cjk / len(s) >= 0.10:
        return False
    bad_tokens = len(_GARBAGE_TOKEN.findall(text or ""))
    ctrl = len(re.findall(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text or ""))
    odd = len(re.findall(r"[\ue000-\uf8ff\ufffd]", text or ""))
    return bad_tokens >= 5 or ctrl >= 3 or odd >= 3


def _ocr_page_limit() -> int:
    try:
        return max(0, int(os.environ.get("MULTIAGENT_OCR_PAGES", str(OCR_PAGE_LIMIT))))
    except ValueError:
        return OCR_PAGE_LIMIT


def _render_pdf_pages(data: bytes, indexes: list[int], dpi: int = OCR_RENDER_DPI) -> dict[int, bytes]:
    """用 PyMuPDF 把指定页渲染成 PNG；没装 PyMuPDF 就返回空字典（调用方走退路）。"""
    try:
        import pymupdf
    except Exception:
        try:
            import fitz as pymupdf  # 旧包名
        except Exception:
            return {}
    out: dict[int, bytes] = {}
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return {}
    try:
        for i in indexes:
            if 0 <= i < doc.page_count:
                try:
                    out[i] = doc[i].get_pixmap(dpi=dpi).tobytes("png")
                except Exception:
                    continue
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return out


def _ocr_pages_parallel(pngs: dict[int, bytes], workers: int = 4) -> dict[int, str]:
    """并行 OCR 多页（ONNX 推理时释放 GIL，多线程可提速约一倍）。"""
    if not pngs:
        return {}

    def one(item):
        i, raw = item
        try:
            return i, ocr_image(raw)
        except AgentError:
            return i, ""

    items = list(pngs.items())
    if len(items) == 1:
        return dict([one(items[0])])
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return dict(ex.map(one, items))


# ---------------------------------------------------------------- 公共小工具
def kind_of(filename: str) -> tuple[str, str] | None:
    return SUPPORTED.get(Path(filename or "").suffix.lower())


def supported_list() -> str:
    return "PDF、Word(.docx)、PPTX、Excel(.xlsx)、图片(png/jpg/webp/bmp/tif)、CSV、TXT、Markdown、HTML"


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _clean(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        else:
            blank += 1
            if blank <= 1 and out:
                out.append("")
    return "\n".join(out).strip()


def _ocr_zip_images(data: bytes, prefix: str, budget: int = OCR_BUDGET) -> tuple[list[str], int, int]:
    """OCR 一个 OOXML 包里 prefix 下的图片。返回 (文字列表, 已识别张数, 跳过张数)。"""
    texts: list[str] = []
    used = skipped = 0
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return texts, used, skipped
    with zf:
        names = sorted(n for n in zf.namelist()
                       if n.startswith(prefix) and n.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")))
        for n in names:
            raw = zf.read(n)
            if len(raw) < 4096:  # 图标/装饰小图跳过
                continue
            if used >= budget:
                skipped += 1
                continue
            try:
                t = ocr_image(raw)
            except AgentError:
                skipped += 1
                continue
            used += 1
            if t.strip():
                texts.append(t.strip())
    return texts, used, skipped


# ---------------------------------------------------------------- 各格式解析
def _parse_pdf(data: bytes, suffix: str = "") -> dict:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise AgentError("PARSE_FAILED", f"PDF 打开失败（文件可能损坏或加密）：{type(exc).__name__}: {str(exc)[:100]}") from exc
    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception as exc:
            raise AgentError("PARSE_FAILED", "PDF 已加密，请先解除密码再上传") from exc

    pages = list(reader.pages)
    page_texts: list[str] = []
    garbled_pages = 0
    for page in pages:
        try:
            t = (page.extract_text() or "").strip()
        except Exception:
            t = ""
        if t and looks_garbled(t):
            garbled_pages += 1
            page_texts.append("")  # 乱码当没抽到，交给 OCR
        else:
            page_texts.append(t)

    # 需要 OCR 的页：文字层乱码，或者文字太少（扫描页）
    need = [i for i, t in enumerate(page_texts) if len(re.sub(r"\s+", "", t)) < 20]
    limit = _ocr_page_limit()
    todo = need[:limit]
    skipped_pages = max(0, len(need) - len(todo))
    ocr_pages = 0
    ocr_used = 0
    skipped_imgs = 0

    if todo:
        pngs = _render_pdf_pages(data, todo)
        results = _ocr_pages_parallel(pngs) if pngs else {}
        for i, txt in results.items():
            if txt.strip():
                ocr_pages += 1
                ocr_used += 1
                page_texts[i] = (page_texts[i] + "\n" + txt.strip()).strip() if page_texts[i] else txt.strip()
        # 没装 PyMuPDF（或渲染失败）时退路：OCR 页面里内嵌的图片
        for i in todo:
            if i in pngs:
                continue
            page_texts_i: list[str] = []
            try:
                images = list(pages[i].images)
            except Exception:
                images = []
            for img in images[:3]:
                if ocr_used >= OCR_BUDGET:
                    skipped_imgs += 1
                    continue
                try:
                    raw = img.data
                except Exception:
                    continue
                if not raw or len(raw) < 4096:
                    continue
                try:
                    ot = ocr_image(raw)
                except AgentError:
                    continue
                ocr_used += 1
                if ot.strip():
                    page_texts_i.append(ot.strip())
            if page_texts_i:
                ocr_pages += 1
                page_texts[i] = "\n".join([page_texts[i]] + page_texts_i).strip() if page_texts[i] else "\n".join(page_texts_i)

    text = _clean("\n\n".join(reflow_lines(t) for t in page_texts if t))
    meta = {"pages": len(pages), "ocr_pages": ocr_pages, "ocr_images": ocr_used,
            "skipped_images": skipped_imgs, "garbled_pages": garbled_pages, "skipped_pages": skipped_pages}
    notes = []
    if garbled_pages:
        msg = f"检测到 {garbled_pages} 页文字层是乱码（PDF 字体编码无法还原），已改用 OCR 识别"
        if ocr_pages:
            msg += f"（识别了 {ocr_pages} 页）"
        if skipped_pages:
            msg += f"；受单次页数上限限制，还有 {skipped_pages} 页没识别（可把环境变量 MULTIAGENT_OCR_PAGES 调大后重新上传）"
        notes.append(msg)
    elif ocr_pages:
        notes.append(f"{ocr_pages} 页文本很少，已用 OCR 识别页面图片")
    if skipped_imgs:
        notes.append(f"另有 {skipped_imgs} 张图片超过 OCR 张数上限被跳过")
    return {"text": text, "meta": meta, "notes": notes, "ocr_used": ocr_used > 0}


def _parse_docx(data: bytes, suffix: str = "") -> dict:
    from docx import Document

    try:
        doc = Document(io.BytesIO(data))
    except Exception as exc:
        raise AgentError("PARSE_FAILED", f"Word 打开失败（仅支持 .docx，老式 .doc 请另存为 .docx）：{type(exc).__name__}") from exc

    parts: list[str] = []
    for p in doc.paragraphs:
        s = p.text.strip()
        if s:
            parts.append(s)
    table_rows = 0
    for table in doc.tables:
        for row in table.rows:
            cells: list[str] = []
            for c in row.cells:
                v = re.sub(r"\s+", " ", c.text).strip()
                if not cells or cells[-1] != v:  # 合并单元格会重复出现同一内容
                    cells.append(v)
            if any(cells):
                parts.append(" | ".join(cells))
                table_rows += 1
    text = _clean("\n".join(parts))

    imgs_text, ocr_used, skipped = _ocr_zip_images(data, "word/media/", OCR_BUDGET if len(text) < 1500 else 3)
    if imgs_text:
        text = _clean(text + "\n\n" + "\n\n".join(imgs_text))
    meta = {"paragraphs": len([p for p in doc.paragraphs if p.text.strip()]), "table_rows": table_rows,
            "ocr_images": ocr_used, "skipped_images": skipped}
    notes = []
    if ocr_used:
        notes.append(f"识别了 {ocr_used} 张文档内图片的文字")
    if skipped:
        notes.append(f"另有 {skipped} 张图片未识别")
    return {"text": text, "meta": meta, "notes": notes, "ocr_used": ocr_used > 0}


def _parse_pptx(data: bytes, suffix: str = "") -> dict:
    from pptx import Presentation

    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:
        raise AgentError("PARSE_FAILED", f"PPTX 打开失败：{type(exc).__name__}") from exc

    slides_out: list[str] = []
    slide_count = 0
    ocr_used = 0
    skipped = 0
    for idx, slide in enumerate(prs.slides, 1):
        slide_count += 1
        lines: list[str] = []
        pics: list[bytes] = []
        for shape in slide.shapes:
            try:
                if shape.has_text_frame:
                    s = shape.text_frame.text.strip()
                    if s:
                        lines.append(s)
                elif getattr(shape, "has_table", False) and shape.has_table:
                    for row in shape.table.rows:
                        cells = [re.sub(r"\s+", " ", c.text).strip() for c in row.cells]
                        if any(cells):
                            lines.append(" | ".join(cells))
                elif getattr(shape, "shape_type", None) is not None and hasattr(shape, "image"):
                    blob = shape.image.blob
                    if blob and len(blob) >= 4096:
                        pics.append(blob)
            except Exception:
                continue
        if not lines:  # 这页没文字，靠图片 OCR
            for blob in pics[:3]:
                if ocr_used >= OCR_BUDGET:
                    skipped += 1
                    continue
                try:
                    ot = ocr_image(blob)
                except AgentError:
                    skipped += 1
                    continue
                ocr_used += 1
                if ot.strip():
                    lines.append(ot.strip())
        try:
            if slide.has_notes_slide:
                notes_txt = slide.notes_slide.notes_text_frame.text.strip()
                if notes_txt:
                    lines.append(f"（备注）{notes_txt}")
        except Exception:
            pass
        if lines:
            slides_out.append(f"【第 {idx} 页】\n" + "\n".join(lines))

    text = _clean("\n\n".join(slides_out))
    meta = {"slides": slide_count, "ocr_images": ocr_used, "skipped_images": skipped}
    notes = []
    if ocr_used:
        notes.append(f"识别了 {ocr_used} 张幻灯片图片的文字")
    if skipped:
        notes.append(f"另有 {skipped} 张图片未识别")
    return {"text": text, "meta": meta, "notes": notes, "ocr_used": ocr_used > 0}


def _parse_xlsx(data: bytes, suffix: str = "") -> dict:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise AgentError("PARSE_FAILED", f"Excel 打开失败（仅支持 .xlsx/.xlsm）：{type(exc).__name__}") from exc

    chunks: list[str] = []
    sheet_names: list[str] = []
    row_total = 0
    try:
        for ws in wb.worksheets:
            sheet_names.append(ws.title)
            lines = [f"【工作表：{ws.title}】"]
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v).strip() for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    lines.append(" | ".join(cells))
                    row_total += 1
            if len(lines) > 1:
                chunks.append("\n".join(lines))
    finally:
        wb.close()

    text = _clean("\n\n".join(chunks))
    imgs_text, ocr_used, skipped = _ocr_zip_images(data, "xl/media/", OCR_BUDGET if len(text) < 800 else 2)
    if imgs_text:
        text = _clean(text + "\n\n" + "\n\n".join(imgs_text))
    meta = {"sheets": len(sheet_names), "sheet_names": sheet_names, "rows": row_total,
            "ocr_images": ocr_used, "skipped_images": skipped}
    notes = []
    if ocr_used:
        notes.append(f"识别了 {ocr_used} 张表格内图片的文字")
    if skipped:
        notes.append(f"另有 {skipped} 张图片未识别")
    return {"text": text, "meta": meta, "notes": notes, "ocr_used": ocr_used > 0}


def _parse_csv(data: bytes, suffix: str = "") -> dict:
    raw = _decode(data)
    if suffix == ".tsv":
        reader = csv.reader(io.StringIO(raw), delimiter="\t")
        delim = "\t"
    else:
        try:
            delim = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
        reader = csv.reader(io.StringIO(raw), delimiter=delim)
    lines: list[str] = []
    for row in reader:
        cells = [c.strip() for c in row]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            lines.append(" | ".join(cells))
    text = _clean("\n".join(lines))
    return {"text": text, "meta": {"rows": len(lines), "delimiter": delim},
            "notes": [], "ocr_used": False}


class _HTMLText(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table", "blockquote"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _parse_html(data: bytes, suffix: str = "") -> dict:
    raw = _decode(data)
    p = _HTMLText()
    try:
        p.feed(raw)
    except Exception:
        pass
    text = _clean(html.unescape("".join(p.parts)))
    return {"text": text, "meta": {"html_chars": len(raw)}, "notes": [], "ocr_used": False}


def _parse_text(data: bytes, suffix: str = "") -> dict:
    text = _clean(_decode(data))
    meta = {"lines": len([x for x in text.split("\n") if x.strip()])}
    if suffix == ".md":
        meta["markdown"] = True
    return {"text": text, "meta": meta, "notes": [], "ocr_used": False}


def _parse_image(data: bytes, suffix: str = "") -> dict:
    text = _clean(ocr_image(data))
    meta = {"ocr_lines": len([x for x in text.split("\n") if x.strip()]), "ocr": True}
    return {"text": text, "meta": meta, "notes": ["图片内容由 OCR 识别，可能有少量错字，可在文本框里改"], "ocr_used": True}


# ---------------------------------------------------------------- 格式注册表
# 新增一种文件格式只需两步（parse_file 不用改）：
#   1) 写一个 `_parse_xxx(data, suffix) -> {"text", "meta", "notes", "ocr_used"}`；
#   2) 调一次 `register_parser(kind, suffixes, label, parser, summarizer)`。
# SUPPORTED / PARSERS / SUMMARIZERS 三张表由它统一维护。
def _sum_pdf(meta: dict) -> list[str]:
    bits = [f"{meta['pages']} 页"]
    if meta.get("ocr_pages"):
        bits.append(f"OCR {meta['ocr_pages']} 页")
    return bits


def _sum_docx(meta: dict) -> list[str]:
    bits = [f"{meta['paragraphs']} 段"]
    if meta.get("table_rows"):
        bits.append(f"{meta['table_rows']} 行表格")
    return bits


def _sum_pptx(meta: dict) -> list[str]:
    return [f"{meta['slides']} 页幻灯片"]


def _sum_xlsx(meta: dict) -> list[str]:
    return [f"{meta['sheets']} 个工作表"]


def _sum_csv(meta: dict) -> list[str]:
    return [f"{meta['rows']} 行"]


def _sum_image(meta: dict) -> list[str]:
    return [f"OCR {meta['ocr_lines']} 行"]


# kind -> 解析函数 (data, suffix) -> {"text", "meta", "notes", "ocr_used"}
PARSERS = {  # type: dict[str, Callable[[bytes, str], dict]]
    "pdf": _parse_pdf,
    "docx": _parse_docx,
    "pptx": _parse_pptx,
    "xlsx": _parse_xlsx,
    "csv": _parse_csv,
    "html": _parse_html,
    "text": _parse_text,
    "image": _parse_image,
}

# kind -> 摘要函数 meta -> [片段]；没登记的格式摘要里只显示标签和字数
SUMMARIZERS: dict[str, Callable[[dict], list[str]]] = {
    "pdf": _sum_pdf,
    "docx": _sum_docx,
    "pptx": _sum_pptx,
    "xlsx": _sum_xlsx,
    "csv": _sum_csv,
    "image": _sum_image,
}


def register_parser(kind: str, suffixes: list[str] | tuple[str, ...], label: str,
                    parser: Callable[[bytes, str], dict],
                    summarizer: Callable[[dict], list[str]] | None = None) -> None:
    """单点注册一种新格式：扩展名进 SUPPORTED，解析函数进 PARSERS，摘要进 SUMMARIZERS。"""
    if kind in PARSERS:
        raise ValueError(f"格式 {kind!r} 已注册")
    for s in suffixes:
        ext = s.lower() if s.startswith(".") else "." + s.lower()
        SUPPORTED[ext] = (kind, label)
    PARSERS[kind] = parser
    SUMMARIZERS[kind] = summarizer or (lambda _meta: [])


# ---------------------------------------------------------------- 对外入口
def parse_file(filename: str, data: bytes, *, allow_ocr: bool = True) -> dict:
    """解析一个文件 → {kind, label, text, meta, notes, ocr_used, summary, chars}。"""
    name = Path(filename or "未命名").name
    suffix = Path(name).suffix.lower()
    info = SUPPORTED.get(suffix)
    if not info:
        raise AgentError("UNSUPPORTED_FILE", f"不支持的文件类型「{suffix or '无扩展名'}」，支持：{supported_list()}", 400)
    if not data:
        raise AgentError("EMPTY_FILE", "文件是空的（0 字节）", 400)
    if len(data) > MAX_BYTES:
        raise AgentError("FILE_TOO_LARGE", f"文件太大（{len(data) / 1024 / 1024:.1f}MB），单文件上限 {MAX_BYTES // 1024 // 1024}MB", 413)

    kind, label = info
    if not allow_ocr and kind in ("image",):
        raise AgentError("OCR_UNAVAILABLE", "当前解析未开启 OCR", 503)

    parser = PARSERS.get(kind)
    if parser is None:  # pragma: no cover - 只会在 SUPPORTED 与 PARSERS 不同步时发生
        raise AgentError("UNSUPPORTED_FILE", f"不支持的文件类型：{suffix}", 400)
    res = parser(data, suffix)

    text = res["text"]
    if not text.strip():
        hint = "（可能是扫描件且 OCR 没识别出文字，或文件里只有图片）" if kind in ("pdf", "image") else ""
        raise AgentError("NO_TEXT", f"这个{label}文件里没抽出任何文字{hint}，请换一份可复制文字的版本", 422)

    meta = res["meta"]
    summary_bits = [label] + SUMMARIZERS.get(kind, lambda _meta: [])(meta)
    if res.get("ocr_used") and kind != "image":
        summary_bits.append(f"OCR 识别 {meta.get('ocr_images', 0)} 图")
    summary_bits.append(f"{len(text)} 字")

    return {
        "filename": name,
        "kind": kind,
        "label": label,
        "text": text,
        "meta": meta,
        "notes": res.get("notes", []),
        "ocr_used": bool(res.get("ocr_used")),
        "chars": len(text),
        "summary": " · ".join(summary_bits),
    }
