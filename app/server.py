"""HTTP 层：融合平台的接口 + 一张单页工作台（今天 / 资料与练习 / 知识点对话 / 错题复习 / 待办 / 助手 / 技能 / 专家团 / 任务与审核 / 自我迭代）。

启动：python run_cli.py serve --port 8765
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auditor, dean, fusion, kp_chat, sandbox, taskflow
from .agents import get_agent
from .contracts import AgentError
from .evolution.engine import EvolutionEngine
from .evolution.policy import PolicyError
from .llm import LLMQuotaExceeded
from .orchestrator import MultiLevelAgent

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

app = FastAPI(title="知序 · 融合学习平台", version="2.0.0")
agent = MultiLevelAgent()
evo = EvolutionEngine()


@app.exception_handler(AgentError)
async def _agent_error(_: Request, exc: AgentError):
    return JSONResponse(status_code=exc.status,
                        content={"detail": exc.message, "error_code": exc.code})


@app.exception_handler(LLMQuotaExceeded)
async def _quota_error(_: Request, exc: LLMQuotaExceeded):
    """日调用配额用尽：真实 429，不降级、不静默转成 200。"""
    return JSONResponse(status_code=429,
                        content={"detail": str(exc), "error_code": exc.error_code,
                                 "day": exc.day, "used": exc.used, "limit": exc.limit})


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


class StudyTickIn(BaseModel):
    seconds: float = Field(default=30, ge=1, le=1800)


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    due: str | None = Field(default=None, max_length=10)
    note: str = Field(default="", max_length=300)


class TaskPatchIn(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    state: str | None = Field(default=None, max_length=12)
    due: str | None = Field(default=None, max_length=10)
    note: str | None = Field(default=None, max_length=300)


class NoteIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class KpAskIn(BaseModel):
    question: str = Field(default="", max_length=600)


class FlowIn(BaseModel):
    title: str = Field(default="", max_length=120)
    text: str = Field(min_length=1, max_length=20000)
    kind: str = Field(default="questions", max_length=20)
    timeout_s: float = Field(default=60, ge=5, le=3600)


class FlowActIn(BaseModel):
    action: str = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=300)


class FlowApproveIn(BaseModel):
    decision: str = Field(default="approve", max_length=10)
    note: str = Field(default="", max_length=300)


class FlowOutputIn(BaseModel):
    output: str = Field(default="", max_length=5000)


def _flow() -> taskflow.TaskFlow:
    """每次取当前 agent 的 store 构造（测试替换 agent 后不会指向旧库）。"""
    return taskflow.TaskFlow(agent.store)


# 读上传文件：先按上限+1 读，超出直接拒收，避免把超大文件整个吞进内存
async def _read_upload(file: UploadFile) -> bytes:
    from .docparse import MAX_BYTES
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise AgentError("FILE_TOO_LARGE", f"文件太大，单文件上限 {MAX_BYTES // 1024 // 1024}MB", 413)
    return data


@app.get("/")
@app.get("/tutor")
def index():
    """融合后的唯一页面：今天 / 资料与练习 / 知识点对话 / 错题复习 / 待办 / 学科助手 / 学科技能 / 专家团 / 任务与审核 / 自我迭代。"""
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    return agent.health()


@app.get("/api/llm/quota")
def llm_quota():
    """全局调用配额可观察：日 / 已用 / 上限 / 剩余 / 单次耗时上限。"""
    return agent.llm.usage()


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


# ---------- 融合层：今天 / 错题复习 / 学习计时 / 待办 / 记录 ----------

@app.get("/api/fused/today")
def fused_today():
    """今日总览：先学哪一节 + 待复习 + 待办 + 今日时长 + 进度。"""
    return fusion.today(agent.store, evo.status())


@app.get("/api/fused/agents")
def fused_agents():
    """融合后的 11 个子智能体清单（标明来源：多级学习智能体 / 知序学习台并入）。"""
    return fusion.catalog()


@app.get("/api/fused/study/stats")
def study_stats():
    return get_agent("study").stats(agent.store)


@app.post("/api/fused/study/tick")
def study_tick(body: StudyTickIn):
    """计时器报一段学习时长（秒），记到当天账上。"""
    return get_agent("study").tick(agent.store, body.seconds)


@app.get("/api/fused/mistakes")
def mistakes_list(due: int = 0):
    return get_agent("review").run(agent.store, due_only=bool(due))


@app.post("/api/fused/mistakes/{mid}/master")
def mistake_master(mid: str):
    if not get_agent("review").mark_mastered(agent.store, mid):
        raise AgentError("NOT_FOUND", "找不到这条错题", 404)
    return {"ok": True, "stats": agent.store.mistake_stats()}


@app.delete("/api/fused/mistakes/{mid}")
def mistake_delete(mid: str):
    if not get_agent("review").remove(agent.store, mid):
        raise AgentError("NOT_FOUND", "找不到这条错题", 404)
    return {"ok": True, "stats": agent.store.mistake_stats()}


@app.get("/api/fused/tasks")
def tasks_list():
    return get_agent("task").run(agent.store)


@app.post("/api/fused/tasks")
def task_add(body: TaskIn):
    return get_agent("task").add(agent.store, body.title, body.due, body.note)


@app.patch("/api/fused/tasks/{tid}")
def task_update(tid: str, body: TaskPatchIn):
    return get_agent("task").update(agent.store, tid, title=body.title, state=body.state,
                                    due=body.due, note=body.note)


@app.delete("/api/fused/tasks/{tid}")
def task_delete(tid: str):
    get_agent("task").remove(agent.store, tid)
    return {"ok": True}


@app.get("/api/fused/notes")
def notes_list(limit: int = 30):
    return get_agent("note").run(agent.store, limit=limit)


@app.post("/api/fused/notes")
def note_add(body: NoteIn):
    return get_agent("note").add(agent.store, body.content)


@app.delete("/api/fused/notes/{nid}")
def note_delete(nid: str):
    get_agent("note").remove(agent.store, nid)
    return {"ok": True}


# ---------- 融合层补回：知识点专属对话（每节一条自己的会话 + 放大/恢复） ----------

@app.get("/api/fused/kps")
def kps_index():
    """知识点清单（按资料分组）+ 每节对话轮数 + 模型是否在线。"""
    return kp_chat.kp_index(agent.store, agent.llm)


@app.get("/api/fused/kps/{kid}/chat")
def kp_chat_history(kid: str):
    """某一节的对话记录（刷新/重启后还在）。"""
    return kp_chat.kp_history(agent.store, kid)


@app.post("/api/fused/kps/{kid}/ask")
def kp_chat_ask(kid: str, body: KpAskIn):
    """就这一节问一句：带历史上下文，模型不在线时用原文规则兜底。"""
    return kp_chat.kp_ask(agent.store, agent.llm, kid, body.question)


@app.delete("/api/fused/kps/{kid}/chat")
def kp_chat_clear(kid: str):
    return kp_chat.kp_clear(agent.store, kid)


# ---------- 沙箱与隔离：解析在受限子进程里跑，这里看限额、作业留痕、清理重建 ----------

@app.get("/api/sandbox/status")
def sandbox_status():
    """沙箱状态：限额、隔离手段、作业统计与最近作业。"""
    return sandbox.status(agent.store)


@app.get("/api/sandbox/jobs")
def sandbox_jobs(limit: int = 30):
    """最近的沙箱作业记录（编号 / 类型 / 状态 / 错误码 / 耗时 / 退出码 / 限额）。"""
    return {"jobs": agent.store.list_sandbox_jobs(max(1, min(limit, 100)))}


@app.post("/api/sandbox/reset")
def sandbox_reset():
    """清理重建：清空沙箱根目录（只动作业目录，不动数据库/资料）。"""
    res = sandbox.SANDBOX.reset()
    return {"ok": True, **res}


# ---------- 任务状态机：受理→规划→执行→审核→（返工≤2）→交付→关闭，带审批闸门 ----------

@app.get("/api/taskflow/overview")
def flow_overview():
    """状态机总览：统计、任务、最近事件、迁移规则、审核层权限声明。"""
    return _flow().overview()


@app.post("/api/taskflow/tasks")
def flow_create(body: FlowIn):
    """学生提交任务，状态 received（受理），写第一条事件。"""
    return _flow().create(body.title, body.text, body.kind, body.timeout_s)


@app.get("/api/taskflow/tasks/{tid}")
def flow_detail(tid: str):
    f = _flow()
    return {"task": f.get(tid), "events": f.events(tid, 80)}


@app.get("/api/taskflow/tasks/{tid}/events")
def flow_events(tid: str):
    return {"events": _flow().events(tid, 80)}


@app.post("/api/taskflow/tasks/{tid}/run")
def flow_run(tid: str):
    """完整闭环：执行（真拆知识点+出题）→ 审核层逐字核对 → 返工/通过 → 交付。"""
    return _flow().run(tid)


@app.post("/api/taskflow/tasks/{tid}/act")
def flow_act(tid: str, body: FlowActIn):
    """单个状态迁移动作。submit/pass 的执行证据与审核结论只能由服务端算，不许客户端伪造。"""
    if body.action in ("submit", "pass"):
        raise AgentError("SERVER_SIDE_ONLY",
                         "送审与放行必须由服务端跑完执行/审核后内部完成，请用 /run 或直接调用动作外的接口", 400)
    return _flow().act(tid, body.action, actor="student", note=body.note)


@app.post("/api/taskflow/tasks/{tid}/approve")
def flow_approve(tid: str, body: FlowApproveIn):
    """审批闸门：写 approvals + 一条同状态事件；否决转人工接管。"""
    return _flow().approve(tid, body.decision, note=body.note)


@app.put("/api/taskflow/tasks/{tid}/output")
def flow_output(tid: str, body: FlowOutputIn):
    """改交付内容 → 指纹变化，原批准失效，需重新批准。"""
    return _flow().set_output(tid, body.output)


@app.delete("/api/taskflow/tasks/{tid}")
def flow_delete(tid: str):
    """删除只收「取消」，其它状态 409。"""
    return _flow().delete(tid)


@app.get("/api/taskflow/auditor")
def flow_auditor():
    """审核层规则与权限声明（纯规则、零模型调用）。"""
    return {"checks": auditor.CHECK_LEVEL, "max_rework": auditor.MAX_REWORK,
            "permissions": auditor.permissions()}


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
