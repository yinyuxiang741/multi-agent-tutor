"""HTTP 层：把 L1 总控的 6 个动作暴露成接口 + 一张单页工作台。

启动：python run_cli.py serve --port 8765
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import dean
from . import unified
from .contracts import AgentError
from .evolution.engine import EvolutionEngine
from .evolution.policy import PolicyError
from .orchestrator import MultiLevelAgent

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

app = FastAPI(title="多级学习智能体", version="1.0.0")
agent = MultiLevelAgent()
evo = EvolutionEngine()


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


class FeedbackIn(BaseModel):
    question_id: str = Field(min_length=1, max_length=64)
    student_answer: str = Field(default="", max_length=2000)
    verdict: str = Field(default="useful")  # useful | useless | dispute


class RollbackIn(BaseModel):
    version: int


class GenerateSkillIn(BaseModel):
    material_id: str = Field(min_length=1, max_length=64)
    subject: str = Field(default="", max_length=20)
    overwrite: bool = False


class AskIn(BaseModel):
    skill: str = Field(min_length=1, max_length=64)
    mode: str = Field(default="concept", max_length=20)
    message: str = Field(default="", max_length=500)


# 读上传文件：先按上限+1 读，超出直接拒收，避免把超大文件整个吞进内存
async def _read_upload(file: UploadFile) -> bytes:
    from .docparse import MAX_BYTES
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise AgentError("FILE_TOO_LARGE", f"文件太大，单文件上限 {MAX_BYTES // 1024 // 1024}MB", 413)
    return data


@app.get("/tutor")
def index():
    """原测评工坊页面（统一门户在 `/`，由 unified.install 注册）。"""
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


# ---------- 自我迭代：奖励反馈 → 反思 → 评估门 → 晋升/回滚 ----------

@app.get("/api/evolution/status")
def evolution_status():
    return evo.status()


@app.post("/api/evolution/feedback")
def evolution_feedback(body: FeedbackIn):
    """学生对一次批改/讲解的反馈：有用 / 没用 / 这题判错了。"""
    verdict = body.verdict if body.verdict in ("useful", "useless", "dispute") else None
    if not verdict:
        raise AgentError("BAD_REQUEST", "feedback 只能是 useful / useless / dispute", 400)
    q = agent.store.get_question(body.question_id)
    if not q:
        raise AgentError("NOT_FOUND", "找不到这道题", 404)
    signals = {"quality": 1.0, "efficiency": 1.0,
               "feedback": 1.0 if verdict == "useful" else 0.0}
    if verdict == "dispute":
        signals["correct"] = 0.0
    payload = {
        "question_id": q["id"],
        "question": {k: q.get(k) for k in ("type", "stem", "options", "answer", "quote")},
        "student_answer": body.student_answer,
        "dispute": verdict == "dispute",
    }
    ep = evo.record_episode("grade", signals=signals, payload=payload)
    return {"episode": {k: ep[k] for k in ("id", "kind", "reward", "grade", "need_reflect")}}


@app.post("/api/evolution/cycle")
def evolution_cycle():
    """跑一轮：反思未处理 episode → 生成候选 → 过评估门 → 晋升或拒绝。"""
    return evo.run_cycle()


@app.post("/api/evolution/rollback")
def evolution_rollback(body: RollbackIn):
    try:
        return evo.rollback(body.version)
    except PolicyError as exc:
        raise AgentError("BAD_REQUEST", str(exc), 400)


# ---------- 院长层：平台总览 / 学科技能 / 学科助手 ----------

@app.get("/api/platform/overview")
def platform_overview():
    """专家团视图：6 个专家团分工 + 实时计数 + 最近运行（学生本人是唯一用户）。"""
    return dean.overview(agent.store, evo.status())


@app.get("/api/skills")
def skills_list():
    return {"skills": dean.list_skills()}


@app.get("/api/skills/{name}")
def skill_detail(name: str):
    return dean.get_skill(name)


@app.post("/api/skills/generate")
def skill_generate(body: GenerateSkillIn):
    """从一份已拆解的资料生成「<学科>学习助手」技能文件。"""
    return dean.generate_skill(agent.store, body.material_id, body.subject, body.overwrite)


@app.post("/api/assistant/ask")
def assistant_ask(body: AskIn):
    """学科助手（规则版四模式）：讲概念 / 带做题 / 查漏洞 / 考前串。"""
    return dean.assistant_reply(agent.store, body.skill, body.mode, body.message)


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

# 统一门户：`/` 门户、`/tutor` 测评工坊、`/learn/` 学习台（8000 反代）、`/api/unified/*`
unified.install(app, agent, evo)
