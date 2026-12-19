"""统一门户网关：把 8000 的「学习台」挂到 /learn/ 下，和 8765 的「测评工坊」共用一个入口。

- `/`           统一门户（总览 + 两个工作区入口 + 优胜劣汰裁决表）
- `/tutor`      原 8765 平台（资料与练习 / 学科技能 / 学科助手 / 专家团 / 自我迭代）
- `/learn/...`  反向代理到 127.0.0.1:8000（学习台：今天 / 待办 / 问 AI / 看教材 / 错题 …），
                代理时把页面里的绝对路径 `/static/`、`/api/` 改写成 `/learn/...`，
                所以两个老前端都不需要改代码。
- `/api/unified/overview`  两个平台合并后的「今日总览」
- `/api/unified/learn/start`  学习台没开时，由门户把它拉起来

学习台地址可用环境变量 `MULTIAGENT_LEARN_URL` 覆盖，目录用 `MULTIAGENT_LEARN_DIR` 覆盖。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from . import dean
from .contracts import AgentError

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
WORKSPACE = ROOT.parent.parent
LEARN_DIR = Path(os.environ.get("MULTIAGENT_LEARN_DIR") or (WORKSPACE / "learning-agent-system"))
LEARN_URL = (os.environ.get("MULTIAGENT_LEARN_URL") or "http://127.0.0.1:8000").rstrip("/")

_TUTOR_ORIGIN = 8765
_LEARN_ORIGIN = 8000

# ---------------------------------------------------------------------------
# 优胜劣汰裁决表：门户里每个能力只给「胜者」的入口。
# kind: keep = 独有保留 / win = 重叠中胜出 / merge = 合并后收窄定位 / new = 本次新建
# ---------------------------------------------------------------------------
DECISIONS = [
    {"capability": "资料上传与解析（PDF/Word/PPT/图片/文本 + 乱码 PDF 自动 OCR + 100 万字）",
     "winner": "测评工坊", "winner_origin": _TUTOR_ORIGIN, "loser": "学习台", "loser_origin": _LEARN_ORIGIN,
     "kind": "win", "note": "学习台的附件上传只保留给「问 AI」当对话上下文，不再作为资料入库入口"},
    {"capability": "知识点拆解（逐字引文 + 先修关系 + 40 点上限 + 垃圾点过滤）",
     "winner": "测评工坊", "winner_origin": _TUTOR_ORIGIN, "loser": "学习台", "loser_origin": _LEARN_ORIGIN,
     "kind": "win", "note": "学习台锁定的 115 条教材目录只服务「课程进度」，不算重复"},
    {"capability": "出题与批改（挖空/选择/判断/简答 + 规则批改 + Golden Set 校准 + 留出集）",
     "winner": "测评工坊", "winner_origin": _TUTOR_ORIGIN, "loser": "学习台", "loser_origin": _LEARN_ORIGIN,
     "kind": "win", "note": "学习台没有出题能力，只有错题归档"},
    {"capability": "错题归档与复习（错题本 + 间隔重复 + 掌握度）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "测评工坊", "loser_origin": _TUTOR_ORIGIN,
     "kind": "win", "note": "测评工坊只负责把「这题判错了」送进自我迭代，不做错题本"},
    {"capability": "学习规划（容量估算 + 优先级排期 + 批准后建单）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "测评工坊", "loser_origin": _TUTOR_ORIGIN,
     "kind": "win", "note": "测评工坊的 plan 只作为资料内的「先学 → 再学」顺序，不单独当规划入口"},
    {"capability": "答疑讲解（多技能对话 + 上下文压缩 + 记忆 + 状态层）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "测评工坊", "loser_origin": _TUTOR_ORIGIN,
     "kind": "merge", "note": "测评工坊的「学科助手」收窄为资料内快问：离线可用、带逐字出处、秒回，做题时兜底"},
    {"capability": "学科技能生成（资料 / 教材 → 学科学科 SKILL.md）",
     "winner": "测评工坊", "winner_origin": _TUTOR_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "两边只有它一家有"},
    {"capability": "自我迭代与质量门（奖励 → 反思 → 评估门 → 晋升/回滚 + 审计探针 + CI）",
     "winner": "测评工坊", "winner_origin": _TUTOR_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "学习台的状态层评分是回答质量门，不升级策略，不是重复能力"},
    {"capability": "课程进度与学习计时（计时器 30s 交 + 14 天客户端时间 + 离线队列）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "测评工坊不记学习时长"},
    {"capability": "待办与任务状态机（澄清 → 执行 → 核验 → 完成 + 批准闸门）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "四个状态不可跳过，进核验必须有执行记录"},
    {"capability": "记录与记忆（自动只写流水；长期须批准 + 审计）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "测评工坊没有跨会话记忆"},
    {"capability": "看教材（书目录 / 书页映射 / 翻页阅读）",
     "winner": "学习台", "winner_origin": _LEARN_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "keep", "note": "书页 = PDF 页 − 13，8765 不重复做阅读器"},
    {"capability": "统一入口与总览（单端口 8765、单页门户、一站看两边状态）",
     "winner": "本次新建", "winner_origin": _TUTOR_ORIGIN, "loser": "—", "loser_origin": 0,
     "kind": "new", "note": "8765 仍是主进程；8000 原样运行，经 /learn/ 挂进来，不改它 133 项测试"},
]

# 代理时改写的路径前缀：老前端里写死的绝对路径 → 加上 /learn
_TEXT_TYPES = ("text/html", "text/css", "javascript", "text/plain", "application/json")
_HOP = {"content-length", "content-encoding", "transfer-encoding", "connection", "keep-alive",
        "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade", "host"}


def _alive(timeout: float = 1.0) -> bool:
    try:
        r = httpx.get(f"{LEARN_URL}/api/health", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def _rewrite(text: str, ctype: str) -> str:
    """把 8000 页面里写死的绝对路径改成 /learn 前缀。只动带引号或 url( 开头的，外链不受影响。"""
    if "html" in ctype:
        text = text.replace('href="/metrics"', 'href="/learn/metrics"')
        text = text.replace('"/static/', '"/learn/static/').replace("'/static/", "'/learn/static/")
    if "html" in ctype or "javascript" in ctype:
        for q in ("'", '"', "`"):
            text = text.replace(f"{q}/api/", f"{q}/learn/api/")
    if "html" in ctype or "css" in ctype:
        text = text.replace('"/static/', '"/learn/static/').replace("'/static/", "'/learn/static/")
        text = text.replace("url(/static/", "url(/learn/static/")
    return text


_start_lock = threading.Lock()


def start_learn(timeout: float = 20.0) -> dict:
    """学习台没开时由门户把它拉起来（独立进程，不阻塞网关）。"""
    with _start_lock:
        if _alive():
            return {"online": True, "started": False, "message": "学习台已经在运行"}
        script = LEARN_DIR / "app.py"
        if not script.exists():
            raise AgentError("LEARN_MISSING", f"找不到学习台程序：{script}", 500)
        (LEARN_DIR / "data").mkdir(parents=True, exist_ok=True)
        log = open(LEARN_DIR / "data" / "server.log", "ab")
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen([sys.executable, str(script)], cwd=str(LEARN_DIR),
                             stdout=log, stderr=subprocess.STDOUT, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise AgentError("LEARN_START_FAILED", f"学习台起不来：{type(exc).__name__}: {exc}", 500)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _alive(0.6):
                return {"online": True, "started": True, "message": "学习台已启动"}
            time.sleep(0.5)
        return {"online": False, "started": True,
                "message": "已尝试启动学习台，但 20 秒内没就绪；看 learning-agent-system/data/server.log"}


def install(app: FastAPI, agent, evo) -> None:
    """把统一门户的路由挂到 8765 主应用上。"""

    @app.get("/")
    def portal():
        return FileResponse(STATIC / "portal.html", headers={"Cache-Control": "no-cache"})

    @app.get("/learn")
    def learn_root():
        return RedirectResponse("/learn/", status_code=307)

    @app.api_route("/learn/{path:path}",
                   methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
    async def learn_proxy(path: str, request: Request):
        url = f"{LEARN_URL}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        body = await request.body()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=2.0),
                                         follow_redirects=False) as client:
                resp = await client.request(request.method, url, headers=headers, content=body)
        except httpx.HTTPError as exc:
            raise AgentError("LEARN_OFFLINE",
                             f"学习台（{_LEARN_ORIGIN}）没开，连不上它：{type(exc).__name__}。"
                             "在门户页点「启动学习台」，或双击 启动学习Agent.bat。", 502)
        ctype = resp.headers.get("content-type", "")
        content = resp.content
        if any(t in ctype.lower() for t in _TEXT_TYPES):
            try:
                text = content.decode(resp.encoding or "utf-8", errors="replace")
            except LookupError:
                text = content.decode("utf-8", errors="replace")
            content = _rewrite(text, ctype.lower()).encode("utf-8")
        out_headers = {}
        for k, v in resp.headers.multi_items():
            kl = k.lower()
            if kl in _HOP:
                continue
            if kl == "location" and v.startswith("/") and not v.startswith("/learn"):
                v = "/learn" + v
            out_headers[k] = v
        return Response(content=content, status_code=resp.status_code, headers=out_headers)

    @app.get("/api/unified/overview")
    async def unified_overview():
        """两个平台合并后的今日总览：学习台离线也只返回 online=false，不报错。"""
        ov = dean.overview(agent.store, evo.status())
        st = evo.status()
        learn: dict = {"online": False, "error": ""}
        async with httpx.AsyncClient(base_url=LEARN_URL, timeout=httpx.Timeout(3.0, connect=1.0)) as client:

            async def get(path: str):
                try:
                    r = await client.get(path)
                    return r.json() if r.status_code == 200 else None
                except Exception:  # noqa: BLE001
                    return None

            tasks, today, study, mistakes = await _gather(
                get("/api/tasks"), get("/api/auto/today"), get("/api/study/stats"), get("/api/mistakes/stats"))
            online = _alive(0.8) or any(x is not None for x in (tasks, today, study, mistakes))
        if online:
            tlist = tasks if isinstance(tasks, list) else []
            open_tasks = [t for t in tlist if t.get("state") not in ("完成", "取消")]
            sg = (today or {}).get("suggestion") or {}
            learn = {
                "online": True,
                "error": "",
                "tasks": {"total": len(tlist), "open": len(open_tasks)},
                "study": {
                    "percent": (study or {}).get("percent", 0),
                    "done": (study or {}).get("done", 0),
                    "total": (study or {}).get("total", 0),
                    "seconds_today": (study or {}).get("seconds_today", 0),
                },
                "mistakes": {"total": (mistakes or {}).get("total", 0),
                             "pending": (mistakes or {}).get("pending", 0)},
                "today": {
                    "seconds": ((today or {}).get("stats") or {}).get("seconds_today", 0),
                    "done": ((today or {}).get("stats") or {}).get("done", 0),
                    "streak": ((today or {}).get("stats") or {}).get("streak", 0),
                },
                "suggestion": {
                    "name": sg.get("name", ""), "chapter": sg.get("chapter", ""),
                    "est_min": sg.get("est_min", 0), "why": sg.get("why", ""),
                    "all_done": bool(sg.get("all_done", False)),
                },
            }
        else:
            learn["error"] = f"学习台（{_LEARN_ORIGIN}）没开，点「启动学习台」或双击 启动学习Agent.bat"
        cal = ov.get("calibration") or {}
        return {
            "time": datetime.now().isoformat(timespec="seconds"),
            "tutor": {
                "online": True,
                "stats": ov.get("stats") or {},
                "calibration": {"kappa": cal.get("kappa"), "pass": cal.get("pass"), "n": cal.get("n")},
                "evolution": {"version": st.get("version", 1), "episodes": st.get("episodes", 0),
                              "lessons_open": (st.get("lessons") or {}).get("open", 0)},
            },
            "learn": learn,
            "decisions": DECISIONS,
        }

    @app.post("/api/unified/learn/start")
    def unified_learn_start():
        return start_learn()


async def _gather(*coros):
    import asyncio
    return await asyncio.gather(*coros)
