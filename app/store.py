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
