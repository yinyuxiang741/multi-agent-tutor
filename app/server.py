"""HTTP 层：把 L1 总控的 6 个动作暴露成接口 + 一张单页工作台。

启动：python run_cli.py serve --port 8765
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .contracts import AgentError
from .orchestrator import MultiLevelAgent

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

app = FastAPI(title="多级学习智能体", version="1.0.0")
agent = MultiLevelAgent()


@app.exception_handler(AgentError)
async def _agent_error(_: Request, exc: AgentError):
    return JSONResponse(status_code=exc.status,
                        content={"detail": exc.message, "error_code": exc.code})


class IngestIn(BaseModel):
    title: str = Field(default="", max_length=80)
    text: str = Field(min_length=1)
    auto_questions: bool = True
    source: dict | None = None  # 由 /api/files/parse 带回来的来源信息（文件名/类型/解析摘要）


class AnswerIn(BaseModel):
    answer: str = Field(default="", max_length=2000)


# 读上传文件：先按上限+1 读，超出直接拒收，避免把超大文件整个吞进内存
async def _read_upload(file: UploadFile) -> bytes:
    from .docparse import MAX_BYTES
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise AgentError("FILE_TOO_LARGE", f"文件太大，单文件上限 {MAX_BYTES // 1024 // 1024}MB", 413)
    return data


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    return agent.health()


@app.get("/api/materials")
def list_materials():
    return {"materials": agent.list_materials()}


@app.post("/api/materials")
def create_material(body: IngestIn):
    res = agent.ingest(body.text, body.title, body.auto_questions, source=body.source)
    return res


@app.post("/api/files/parse")
async def parse_file(file: UploadFile = File(...)):
    """只解析文件、返回文字预览（不写库），前端填进文本框让用户确认/修改。"""
    data = await _read_upload(file)
    return agent.parse_file(file.filename or "未命名", data)


@app.post("/api/materials/upload")
async def upload_material(file: UploadFile = File(...), title: str = Form(""),
                          auto_questions: bool = Form(True)):
    """一步到位：上传文件 → 解析 → 拆知识点 → 出题。"""
    data = await _read_upload(file)
    return agent.ingest_file(file.filename or "未命名", data, title, auto_questions)


@app.get("/api/materials/{mid}")
def material_detail(mid: str):
    return agent.detail(mid)


@app.post("/api/materials/{mid}/questions")
def regenerate_questions(mid: str):
    return agent.generate_questions(mid)


@app.get("/api/materials/{mid}/plan")
def material_plan(mid: str):
    return agent.plan(mid)


@app.post("/api/questions/{qid}/answer")
def answer_question(qid: str, body: AnswerIn):
    return agent.submit_answer(qid, body.answer)


@app.post("/api/kps/{kid}/explain")
def explain_kp(kid: str):
    return agent.explain(kid)


@app.get("/api/runs")
def runs(limit: int = 30):
    return {"runs": agent.get_runs(max(1, min(limit, 100)))}


@app.get("/api/runs/{rid}")
def run_detail(rid: str):
    r = agent.get_run(rid)
    if not r:
        raise AgentError("NOT_FOUND", "找不到这次运行记录", 404)
    return r


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
