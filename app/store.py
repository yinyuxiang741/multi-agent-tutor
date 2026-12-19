"""SQLite 存储：资料 / 知识点 / 题目 / 作答 / 运行追踪。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS materials(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL,
  summary TEXT, mode TEXT, created_at REAL NOT NULL,
  source TEXT);
CREATE TABLE IF NOT EXISTS knowledge_points(
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, idx INTEGER NOT NULL,
  title TEXT NOT NULL, statement TEXT NOT NULL, quote TEXT NOT NULL,
  difficulty INTEGER NOT NULL DEFAULT 2, prerequisites TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS questions(
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, kp_id TEXT NOT NULL,
  type TEXT NOT NULL, stem TEXT NOT NULL, options TEXT NOT NULL DEFAULT '[]',
  answer TEXT NOT NULL, explanation TEXT NOT NULL DEFAULT '', quote TEXT NOT NULL DEFAULT '',
  difficulty INTEGER NOT NULL DEFAULT 2, origin TEXT NOT NULL DEFAULT 'offline',
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(
  id TEXT PRIMARY KEY, question_id TEXT NOT NULL, kp_id TEXT NOT NULL,
  answer TEXT NOT NULL, verdict TEXT NOT NULL, score REAL NOT NULL,
  error_type TEXT, feedback TEXT, next_hint TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, material_id TEXT,
  mode TEXT NOT NULL, degraded INTEGER NOT NULL DEFAULT 0,
  steps TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_kp_material ON knowledge_points(material_id);
CREATE INDEX IF NOT EXISTS idx_q_material ON questions(material_id);
CREATE INDEX IF NOT EXISTS idx_attempt_kp ON attempts(kp_id);

-- 融合层（从学习台并入的原生能力）：错题本 / 学习计时 / 待办 / 记录
CREATE TABLE IF NOT EXISTS mistakes(
  id TEXT PRIMARY KEY, question_id TEXT NOT NULL UNIQUE, kp_id TEXT NOT NULL,
  material_id TEXT NOT NULL, kp_title TEXT NOT NULL DEFAULT '', stem TEXT NOT NULL DEFAULT '',
  material_title TEXT NOT NULL DEFAULT '',
  student_answer TEXT NOT NULL DEFAULT '', feedback TEXT, error_type TEXT,
  wrong_count INTEGER NOT NULL DEFAULT 1, stage INTEGER NOT NULL DEFAULT 0,
  review_count INTEGER NOT NULL DEFAULT 0, mastered INTEGER NOT NULL DEFAULT 0,
  last_wrong_at REAL NOT NULL, due_at REAL NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_mistake_due ON mistakes(mastered, due_at);

CREATE TABLE IF NOT EXISTS study_sessions(
  id TEXT PRIMARY KEY, day TEXT NOT NULL, minutes REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'timer', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_study_day ON study_sessions(day);

CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'todo',
  due TEXT, note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_task_state ON tasks(state);

CREATE TABLE IF NOT EXISTS notes(
  id TEXT PRIMARY KEY, content TEXT NOT NULL, kp_id TEXT, material_id TEXT,
  created_at REAL NOT NULL);

-- 融合层补回：知识点专属对话（每节一条独立会话，刷新/重启后还在）
CREATE TABLE IF NOT EXISTS kp_chat(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kp_id TEXT NOT NULL, role TEXT NOT NULL,
  content TEXT NOT NULL, mode TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_kpchat_kp ON kp_chat(kp_id);

-- 沙箱作业留痕：每次受限子进程作业一条（编号/状态/错误码/耗时/限额）
CREATE TABLE IF NOT EXISTS sandbox_jobs(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, code TEXT,
  message TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL DEFAULT 0, duration_ms REAL NOT NULL DEFAULT 0,
  exit_code INTEGER, killed INTEGER NOT NULL DEFAULT 0, pid INTEGER,
  limits TEXT NOT NULL DEFAULT '{}', detail TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sbx_created ON sandbox_jobs(created_at);

-- 任务状态机与审批闸门：受理→规划→执行→审核→交付→关闭（异常/取消为旁支）
CREATE TABLE IF NOT EXISTS taskflow_tasks(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'questions',
  status TEXT NOT NULL DEFAULT 'received', payload TEXT NOT NULL DEFAULT '{}',
  output TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '{}', retry INTEGER NOT NULL DEFAULT 0,
  approval_id TEXT, human_takeover INTEGER NOT NULL DEFAULT 0,
  timeout_s REAL NOT NULL DEFAULT 60, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tf_status ON taskflow_tasks(status);

CREATE TABLE IF NOT EXISTS taskflow_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, from_status TEXT,
  to_status TEXT NOT NULL, action TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'system',
  note TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tfe_task ON taskflow_events(task_id, id);

CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, content_hash TEXT NOT NULL,
  decision TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'student',
  note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_appr_task ON approvals(task_id, created_at);

-- 全局调用配额（课程二「限制调用次数、耗时及预算」）：每次真实模型调用一条，按本地日计数
CREATE TABLE IF NOT EXISTS model_calls(
  id TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'chat',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_model_calls_day ON model_calls(day);
"""


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as con:
            con.executescript(SCHEMA)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(materials)")}
            if "source" not in cols:  # 旧库平滑升级：文件来源（文件名/类型/解析信息）
                con.execute("ALTER TABLE materials ADD COLUMN source TEXT")

    @contextmanager
    def _conn(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    # ---- materials ----
    @staticmethod
    def _mat(d: dict) -> dict:
        """把 source 的 JSON 字符串解成对象（老数据为 None）。"""
        raw = d.get("source")
        if isinstance(raw, str) and raw:
            try:
                d["source"] = json.loads(raw)
            except ValueError:
                d["source"] = None
        elif raw in ("", None):
            d["source"] = None
        return d

    def add_material(self, title: str, text: str, summary: str, mode: str,
                     source: dict | None = None) -> str:
        mid = _id("m")
        with self._conn() as con:
            con.execute("INSERT INTO materials(id,title,text,summary,mode,created_at,source) VALUES(?,?,?,?,?,?,?)",
                        (mid, title, text, summary, mode, time.time(),
                         json.dumps(source, ensure_ascii=False) if source else None))
        return mid

    def list_materials(self) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("""SELECT m.*,
                (SELECT COUNT(*) FROM knowledge_points k WHERE k.material_id=m.id) AS kp_count,
                (SELECT COUNT(*) FROM questions q WHERE q.material_id=m.id) AS question_count
                FROM materials m ORDER BY created_at DESC""").fetchall()
        return [self._mat(dict(r)) for r in rows]

    def get_material(self, mid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()
        return self._mat(dict(r)) if r else None

    # ---- knowledge points ----
    def add_kps(self, material_id: str, kps: list[dict]) -> list[dict]:
        saved = []
        with self._conn() as con:
            for i, kp in enumerate(kps):
                kid = _id("kp")
                con.execute("INSERT INTO knowledge_points(id,material_id,idx,title,statement,quote,difficulty,prerequisites) VALUES(?,?,?,?,?,?,?,?)",
                            (kid, material_id, i, kp["title"], kp["statement"], kp["quote"],
                             kp.get("difficulty", 2), json.dumps(kp.get("prerequisites", []), ensure_ascii=False)))
                saved.append({"id": kid, "material_id": material_id, "idx": i, **kp})
        return saved

    def get_kps(self, material_id: str) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM knowledge_points WHERE material_id=? ORDER BY idx", (material_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["prerequisites"] = json.loads(d["prerequisites"] or "[]")
            out.append(d)
        return out

    def get_kp(self, kid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM knowledge_points WHERE id=?", (kid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["prerequisites"] = json.loads(d["prerequisites"] or "[]")
        return d

    # ---- 知识点专属对话（每节一条独立会话） ----
    def kp_turns(self, kid: str, limit: int = 80) -> list[dict]:
        """某知识点的对话记录（按时间正序，取最近 limit 条）。"""
        with self._conn() as con:
            rows = con.execute("SELECT * FROM kp_chat WHERE kp_id=? ORDER BY id DESC LIMIT ?",
                               (kid, max(1, int(limit)))).fetchall()
        return [dict(r) for r in reversed(rows)]

    def kp_add_turn(self, kid: str, role: str, content: str, mode: str = "") -> None:
        with self._conn() as con:
            con.execute("INSERT INTO kp_chat(kp_id,role,content,mode,created_at) VALUES(?,?,?,?,?)",
                        (kid, role, content, mode or "", time.time()))

    def kp_clear(self, kid: str) -> int:
        with self._conn() as con:
            cur = con.execute("DELETE FROM kp_chat WHERE kp_id=?", (kid,))
            return cur.rowcount

    def kp_turn_counts(self) -> dict[str, int]:
        """每个知识点的对话轮数（只数学生提问）。"""
        with self._conn() as con:
            rows = con.execute("SELECT kp_id, COUNT(*) AS n FROM kp_chat WHERE role='user' GROUP BY kp_id").fetchall()
        return {r["kp_id"]: int(r["n"]) for r in rows}

    # ---- questions ----
    def add_questions(self, material_id: str, items: list[dict]) -> list[dict]:
        saved = []
        with self._conn() as con:
            for it in items:
                qid = _id("q")
                con.execute("""INSERT INTO questions(id,material_id,kp_id,type,stem,options,answer,explanation,quote,difficulty,origin,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (qid, material_id, it["kp_id"], it["type"], it["stem"],
                             json.dumps(it.get("options", []), ensure_ascii=False), it["answer"],
                             it.get("explanation", ""), it.get("quote", ""), it.get("difficulty", 2),
                             it.get("origin", "offline"), time.time()))
                saved.append({"id": qid, "material_id": material_id, **it})
        return saved

    def get_questions(self, material_id: str | None = None, kp_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM questions WHERE 1=1", []
        if material_id:
            sql += " AND material_id=?"; args.append(material_id)
        if kp_id:
            sql += " AND kp_id=?"; args.append(kp_id)
        sql += " ORDER BY created_at, rowid"
        with self._conn() as con:
            rows = con.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["options"] = json.loads(d["options"] or "[]")
            out.append(d)
        return out

    def delete_unanswered_questions(self, material_id: str) -> int:
        """重新出题前清掉还没做过的旧题（做过的保留，避免把学习记录冲掉）。"""
        with self._conn() as con:
            cur = con.execute("""DELETE FROM questions WHERE material_id=?
                AND id NOT IN (SELECT DISTINCT question_id FROM attempts)""", (material_id,))
            return cur.rowcount

    def update_material_mode(self, mid: str, mode: str) -> None:
        with self._conn() as con:
            con.execute("UPDATE materials SET mode=? WHERE id=?", (mode, mid))

    def get_question(self, qid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["options"] = json.loads(d["options"] or "[]")
        return d

    # ---- attempts ----
    def add_attempt(self, qid: str, kp_id: str, answer: str, grade: dict) -> str:
        aid = _id("a")
        with self._conn() as con:
            con.execute("""INSERT INTO attempts(id,question_id,kp_id,answer,verdict,score,error_type,feedback,next_hint,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (aid, qid, kp_id, answer, grade["verdict"], grade["score"], grade.get("error_type"),
                         grade.get("feedback"), grade.get("next_hint"), time.time()))
        return aid

    def get_attempts(self, kp_id: str | None = None) -> list[dict]:
        with self._conn() as con:
            if kp_id:
                rows = con.execute("SELECT * FROM attempts WHERE kp_id=? ORDER BY created_at DESC", (kp_id,)).fetchall()
            else:
                rows = con.execute("SELECT * FROM attempts ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def mastery(self, material_id: str) -> dict:
        """每个知识点的作答次数 / 正确率（partial 记 0.5）。"""
        kps = self.get_kps(material_id)
        with self._conn() as con:
            rows = con.execute("""SELECT a.kp_id AS kp_id, COUNT(*) AS attempts,
                       SUM(CASE a.verdict WHEN 'correct' THEN 1.0 WHEN 'partial' THEN 0.5 ELSE 0 END) AS credit
                       FROM attempts a JOIN questions q ON q.id=a.question_id
                       WHERE q.material_id=? GROUP BY a.kp_id""", (material_id,)).fetchall()
        stat = {r["kp_id"]: r for r in rows}
        out = {}
        for kp in kps:
            r = stat.get(kp["id"])
            if not r:
                out[kp["id"]] = {"attempts": 0, "correct": 0, "mastery": None}
            else:
                n = int(r["attempts"]); credit = float(r["credit"] or 0)
                out[kp["id"]] = {"attempts": n, "correct": round(credit, 1), "mastery": round(credit / n, 3)}
        return out

    # ---- mistakes（错题本） ----
    def get_mistake_by_question(self, question_id: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM mistakes WHERE question_id=?", (question_id,)).fetchone()
        return dict(r) if r else None

    def get_mistake(self, mid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM mistakes WHERE id=?", (mid,)).fetchone()
        return dict(r) if r else None

    def insert_mistake(self, question_id: str, kp_id: str, material_id: str, kp_title: str,
                       stem: str, material_title: str, student_answer: str, feedback: str,
                       error_type: str | None, due_at: float) -> str:
        mid, now = _id("mis"), time.time()
        with self._conn() as con:
            con.execute("""INSERT INTO mistakes(id,question_id,kp_id,material_id,kp_title,stem,material_title,
                student_answer,feedback,error_type,wrong_count,stage,review_count,mastered,last_wrong_at,due_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,1,0,0,0,?,?,?,?)""",
                        (mid, question_id, kp_id, material_id, kp_title, stem, material_title,
                         student_answer, feedback, error_type, now, due_at, now, now))
        return mid

    def update_mistake(self, mid: str, **fields) -> None:
        allowed = {"student_answer", "feedback", "error_type", "wrong_count", "stage", "review_count",
                   "mastered", "last_wrong_at", "due_at"}
        cols = [(k, v) for k, v in fields.items() if k in allowed]
        if not cols:
            return
        cols.append(("updated_at", time.time()))
        sql = "UPDATE mistakes SET " + ", ".join(f"{k}=?" for k, _ in cols) + " WHERE id=?"
        with self._conn() as con:
            con.execute(sql, [v for _, v in cols] + [mid])

    def list_mistakes(self, due_only: bool = False, include_mastered: bool = False) -> list[dict]:
        sql = "SELECT * FROM mistakes WHERE 1=1"
        args: list = []
        if due_only:
            sql += " AND mastered=0 AND due_at<=?"
            args.append(time.time())
        if not include_mastered:
            sql += " AND mastered=0"
        sql += " ORDER BY due_at, created_at DESC"
        with self._conn() as con:
            rows = con.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def mistake_stats(self) -> dict:
        now = time.time()
        with self._conn() as con:
            r = con.execute("""SELECT COUNT(*) AS total,
                SUM(CASE WHEN mastered=0 THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN mastered=0 AND due_at<=? THEN 1 ELSE 0 END) AS due,
                SUM(CASE WHEN mastered=1 THEN 1 ELSE 0 END) AS mastered
                FROM mistakes""", (now,)).fetchone()
        return {"total": int(r["total"] or 0), "pending": int(r["pending"] or 0),
                "due": int(r["due"] or 0), "mastered": int(r["mastered"] or 0)}

    def delete_mistake(self, mid: str) -> bool:
        with self._conn() as con:
            return con.execute("DELETE FROM mistakes WHERE id=?", (mid,)).rowcount > 0

    # ---- study_sessions（学习计时） ----
    def add_study(self, day: str, minutes: float, source: str = "timer") -> str:
        sid = _id("st")
        with self._conn() as con:
            con.execute("INSERT INTO study_sessions(id,day,minutes,source,created_at) VALUES(?,?,?,?,?)",
                        (sid, day, round(float(minutes), 2), source, time.time()))
        return sid

    def study_days(self) -> list[tuple[str, float]]:
        with self._conn() as con:
            rows = con.execute("SELECT day, SUM(minutes) AS minutes FROM study_sessions GROUP BY day ORDER BY day DESC").fetchall()
        return [(r["day"], float(r["minutes"] or 0)) for r in rows]

    # ---- tasks（待办） ----
    def add_task(self, title: str, due: str | None = None, note: str = "", state: str = "todo") -> str:
        tid, now = _id("t"), time.time()
        with self._conn() as con:
            con.execute("INSERT INTO tasks(id,title,state,due,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (tid, title, state, due, note, now, now))
        return tid

    def list_tasks(self) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("""SELECT * FROM tasks ORDER BY
                CASE state WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 WHEN 'done' THEN 2 ELSE 3 END,
                created_at DESC""").fetchall()
        return [dict(r) for r in rows]

    def get_task(self, tid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def update_task(self, tid: str, **fields) -> bool:
        allowed = {"title", "state", "due", "note"}
        cols = [(k, v) for k, v in fields.items() if k in allowed and v is not None]
        if not cols:
            return bool(self.get_task(tid))
        cols.append(("updated_at", time.time()))
        sql = "UPDATE tasks SET " + ", ".join(f"{k}=?" for k, _ in cols) + " WHERE id=?"
        with self._conn() as con:
            return con.execute(sql, [v for _, v in cols] + [tid]).rowcount > 0

    def delete_task(self, tid: str) -> bool:
        with self._conn() as con:
            return con.execute("DELETE FROM tasks WHERE id=?", (tid,)).rowcount > 0

    # ---- notes（记录） ----
    def add_note(self, content: str) -> str:
        nid = _id("n")
        with self._conn() as con:
            con.execute("INSERT INTO notes(id,content,created_at) VALUES(?,?,?)", (nid, content, time.time()))
        return nid

    def list_notes(self, limit: int = 30) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM notes ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def delete_note(self, nid: str) -> bool:
        with self._conn() as con:
            return con.execute("DELETE FROM notes WHERE id=?", (nid,)).rowcount > 0

    # ---- model_calls（全局日调用配额记账） ----
    def count_model_calls(self, day: str) -> int:
        """按本地日统计真实模型调用次数；配额判定用代码算，不交给模型回忆。"""
        with self._conn() as con:
            return int(con.execute("SELECT COUNT(*) FROM model_calls WHERE day=?", (day,)).fetchone()[0])

    def record_model_call(self, day: str, kind: str = "chat") -> str:
        """发起调用前记一条；失败调用也计数，防止降级路径无限重试。"""
        cid = _id("mc")
        with self._conn() as con:
            con.execute("INSERT INTO model_calls(id,day,kind,created_at) VALUES(?,?,?,?)",
                        (cid, day, kind, time.time()))
        return cid

    # ---- runs ----
    def add_run(self, kind: str, material_id: str | None, mode: str, degraded: bool, steps: list[dict]) -> str:
        rid = _id("r")
        with self._conn() as con:
            con.execute("INSERT INTO runs(id,kind,material_id,mode,degraded,steps,created_at) VALUES(?,?,?,?,?,?,?)",
                        (rid, kind, material_id, mode, 1 if degraded else 0, json.dumps(steps, ensure_ascii=False), time.time()))
        return rid

    def list_runs(self, limit: int = 30) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["steps"] = json.loads(d["steps"] or "[]")
            d["degraded"] = bool(d["degraded"])
            out.append(d)
        return out

    def get_run(self, rid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["steps"] = json.loads(d["steps"] or "[]")
        d["degraded"] = bool(d["degraded"])
        return d

    # ---- sandbox_jobs（沙箱作业留痕） ----
    def add_sandbox_job(self, job: dict) -> str:
        with self._conn() as con:
            con.execute(
                "INSERT INTO sandbox_jobs(id,kind,status,code,message,filename,size_bytes,duration_ms,"
                "exit_code,killed,pid,limits,detail,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job["id"], job.get("kind") or "parse", job.get("status") or "error", job.get("code"),
                 job.get("message") or "", job.get("filename") or "", int(job.get("size_bytes") or 0),
                 float(job.get("duration_ms") or 0), job.get("exit_code"), int(job.get("killed") or 0),
                 job.get("pid"), json.dumps(job.get("limits") or {}, ensure_ascii=False),
                 json.dumps(job.get("detail") or {}, ensure_ascii=False), float(job.get("created_at") or time.time())))
        return job["id"]

    def list_sandbox_jobs(self, limit: int = 30) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM sandbox_jobs ORDER BY created_at DESC LIMIT ?",
                               (int(limit),)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["limits"] = json.loads(d["limits"] or "{}")
            d["detail"] = json.loads(d["detail"] or "{}")
            d["killed"] = bool(d["killed"])
            out.append(d)
        return out

    def sandbox_stats(self) -> dict:
        with self._conn() as con:
            rows = con.execute("SELECT status, COUNT(*) AS c FROM sandbox_jobs GROUP BY status").fetchall()
            total = con.execute("SELECT COUNT(*) AS c FROM sandbox_jobs").fetchone()["c"]
        by_status = {r["status"]: int(r["c"]) for r in rows}
        return {"jobs_total": int(total or 0), "jobs_by_status": by_status,
                "jobs_blocked": sum(v for k, v in by_status.items() if k in ("blocked", "timeout", "resource", "killed"))}

    # ---- taskflow_tasks / taskflow_events / approvals（状态机与审批闸门） ----
    @staticmethod
    def _tf(d: dict) -> dict:
        for k in ("payload", "evidence"):
            try:
                d[k] = json.loads(d.get(k) or "{}")
            except ValueError:
                d[k] = {}
        d["human_takeover"] = bool(d["human_takeover"])
        return d

    def tf_create(self, tid: str, title: str, kind: str, payload: dict,
                  timeout_s: float = 60) -> dict:
        now = time.time()
        with self._conn() as con:
            con.execute("INSERT INTO taskflow_tasks(id,title,kind,status,payload,timeout_s,created_at,updated_at)"
                        " VALUES(?,?,?,'received',?,?,?,?)",
                        (tid, title, kind, json.dumps(payload, ensure_ascii=False), timeout_s, now, now))
        return self.tf_get(tid)

    def tf_get(self, tid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM taskflow_tasks WHERE id=?", (tid,)).fetchone()
        return self._tf(dict(r)) if r else None

    def tf_list(self, limit: int = 50) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM taskflow_tasks ORDER BY created_at DESC LIMIT ?",
                               (int(limit),)).fetchall()
        return [self._tf(dict(r)) for r in rows]

    def tf_update(self, tid: str, **fields) -> bool:
        allow = {"status", "payload", "output", "content_hash", "evidence", "retry",
                 "approval_id", "human_takeover", "timeout_s"}
        sets, vals = [], []
        for k, v in fields.items():
            if k not in allow:
                continue
            if k in ("payload", "evidence"):
                v = json.dumps(v, ensure_ascii=False)
            if k == "human_takeover":
                v = int(bool(v))
            sets.append(f"{k}=?")
            vals.append(v)
        if not sets:
            return False
        sets.append("updated_at=?")
        vals.extend([time.time(), tid])
        with self._conn() as con:
            cur = con.execute(f"UPDATE taskflow_tasks SET {','.join(sets)} WHERE id=?", vals)
        return cur.rowcount > 0

    def tf_event(self, task_id: str, from_status: str | None, to_status: str,
                 action: str, actor: str = "system", note: str = "", detail: dict | None = None):
        with self._conn() as con:
            con.execute("INSERT INTO taskflow_events(task_id,from_status,to_status,action,actor,note,detail,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (task_id, from_status, to_status, action, actor, note[:500],
                         json.dumps(detail or {}, ensure_ascii=False), time.time()))

    def tf_events(self, tid: str | None = None, limit: int = 80) -> list[dict]:
        with self._conn() as con:
            if tid:
                rows = con.execute("SELECT * FROM taskflow_events WHERE task_id=? ORDER BY id DESC LIMIT ?",
                                   (tid, int(limit))).fetchall()
            else:
                rows = con.execute("SELECT * FROM taskflow_events ORDER BY id DESC LIMIT ?",
                                   (int(limit),)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(d.get("detail") or "{}")
            except ValueError:
                d["detail"] = {}
            out.append(d)
        return out

    def tf_approval(self, aid: str, task_id: str, content_hash: str,
                    decision: str, actor: str = "student", note: str = "") -> str:
        with self._conn() as con:
            con.execute("INSERT INTO approvals(id,task_id,content_hash,decision,actor,note,created_at)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (aid, task_id, content_hash, decision, actor, note[:300], time.time()))
        return aid

    def tf_latest_approval(self, tid: str) -> dict | None:
        with self._conn() as con:
            r = con.execute("SELECT * FROM approvals WHERE task_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
                            (tid,)).fetchone()
        return dict(r) if r else None

    def tf_stats(self) -> dict:
        with self._conn() as con:
            rows = con.execute("SELECT status, COUNT(*) AS c FROM taskflow_tasks GROUP BY status").fetchall()
            ev = con.execute("SELECT action, COUNT(*) AS c FROM taskflow_events GROUP BY action").fetchall()
            ap = con.execute("SELECT COUNT(*) AS c FROM approvals").fetchone()["c"]
        by_status = {r["status"]: int(r["c"]) for r in rows}
        by_action = {r["action"]: int(r["c"]) for r in ev}
        return {"tasks_total": sum(by_status.values()), "by_status": by_status, "by_action": by_action,
                "events_total": sum(by_action.values()), "approvals_total": int(ap or 0),
                "reworks": by_action.get("rework", 0), "takeovers": by_action.get("takeover", 0)
                            + by_action.get("abort", 0)}

    def tf_delete(self, tid: str) -> bool:
        with self._conn() as con:
            cur = con.execute("DELETE FROM taskflow_tasks WHERE id=?", (tid,))
            con.execute("DELETE FROM taskflow_events WHERE task_id=?", (tid,))
            con.execute("DELETE FROM approvals WHERE task_id=?", (tid,))
        return cur.rowcount > 0
