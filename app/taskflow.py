"""L1 治理层：任务状态机 + 审批闸门 + 审核—返工闭环。

状态流转（课程要求的 SOP）：
  受理 received → 规划 planning → 执行 executing → 审核 reviewing
    → 通过 pass / 返工 rework（≤ MAX_RETRY 次）/ 拒绝 reject
    → 交付 delivered →（学生批准且内容未变）关闭 closed
  异常 exception（超时 / 失败 / 主动停止 / 人工接管）与取消 cancelled 是旁支终态前的状态：
    exception 可 retry 回 executing，也可 close 放弃；cancelled 只能删除。

守卫（都不靠模型回忆，一律代码算）：
  - 进审核需执行证据（evidence 里有知识点数与题数）；
  - 回执行最多 MAX_RETRY=2 次；
  - 完成需已批准记录，且批准时的 content_hash 与当前交付内容一致；
  - 审批是动作闸门：批准写 approvals + 一条同状态事件；
  - 删除只收「取消」，其它状态 409。
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from . import auditor, offline_nlp as off
from .contracts import AgentError, clean_text, quote_in_source, validate_kp, validate_question

MAX_RETRY = 2
TERMINAL = ("closed", "cancelled")

STATES = ("received", "planning", "executing", "reviewing", "delivered",
          "exception", "closed", "cancelled")

# action -> 允许的来源状态 + 目标状态
TRANSITIONS: dict[str, dict] = {
    "plan":     {"from": ("received",), "to": "planning"},
    "execute":  {"from": ("planning",), "to": "executing"},
    "submit":   {"from": ("executing",), "to": "reviewing"},
    "pass":     {"from": ("reviewing",), "to": "delivered"},
    "rework":   {"from": ("reviewing",), "to": "executing"},
    "reject":   {"from": ("reviewing",), "to": "exception"},
    "fail":     {"from": ("executing",), "to": "exception"},
    "timeout":  {"from": ("executing",), "to": "exception"},
    "retry":    {"from": ("exception",), "to": "executing"},
    "takeover": {"from": ("received", "planning", "executing", "reviewing", "delivered", "exception"),
                 "to": "exception"},
    "abort":    {"from": ("received", "planning", "executing", "reviewing", "delivered", "exception"),
                 "to": "exception"},
    "close":    {"from": ("delivered", "exception"), "to": "closed"},
    "cancel":   {"from": ("received", "planning", "executing", "reviewing", "delivered", "exception"),
                 "to": "cancelled"},
}


def content_hash(title: str, output: str, items: list[dict]) -> str:
    """交付内容的指纹：批准后再改内容，指纹就对不上，必须重新批准。"""
    raw = json.dumps({"title": title, "output": output, "items": items},
                     ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _slim(detail: dict) -> dict:
    """事件日志里只留判定摘要，不把整份产物塞进去。"""
    out = {}
    for k, v in (detail or {}).items():
        if isinstance(v, dict):
            out[k] = {kk: vv for kk, vv in v.items()
                      if kk in ("verdict", "summary", "hard_count", "soft_count", "checked_items",
                                "kps", "items", "origin", "code", "model_used")}
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        else:
            out[k] = str(v)[:120]
    return out


class TaskFlow:
    def __init__(self, store):
        self.store = store

    # ---------- 基本读写 ----------
    def get(self, tid: str) -> dict:
        t = self.store.tf_get(tid)
        if not t:
            raise AgentError("TASK_NOT_FOUND", f"没有这个任务：{tid}", 404)
        return t

    def create(self, title: str, text: str, kind: str = "questions",
               timeout_s: float = 60) -> dict:
        title = (title or "").strip()[:120] or "未命名任务"
        text = clean_text(text)
        tid = "tf_" + uuid.uuid4().hex[:10]
        t = self.store.tf_create(tid, title, kind,
                                 {"text": text, "title": title, "kind": kind},
                                 timeout_s=max(5.0, float(timeout_s)))
        self.store.tf_event(tid, None, "received", "create", "student",
                            "学生提交了一份学习资料，任务受理",
                            {"chars": len(text)})
        return t

    def events(self, tid: str | None = None, limit: int = 80) -> list[dict]:
        return self.store.tf_events(tid, limit)

    # ---------- 状态迁移 ----------
    def act(self, tid: str, action: str, *, actor: str = "system",
            note: str = "", **detail) -> dict:
        t = self.get(tid)
        spec = TRANSITIONS.get(action)
        if not spec:
            raise AgentError("UNKNOWN_ACTION", f"不认识的动作「{action}」", 400)
        if t["status"] not in spec["from"]:
            raise AgentError("ILLEGAL_TRANSITION",
                             f"任务当前是「{t['status']}」，不能执行「{action}」（允许：{'/'.join(spec['from'])}）", 409)
        self._guard(t, action, **detail)

        fields = {"status": spec["to"]}
        if action in ("rework", "retry"):
            fields["retry"] = t["retry"] + 1
        if action in ("takeover", "abort"):
            fields["human_takeover"] = True
        self.store.tf_update(tid, **fields)
        self.store.tf_event(tid, t["status"], spec["to"], action, actor,
                            note or f"{t['status']} → {spec['to']}", _slim(detail))
        return self.store.tf_get(tid)

    def _guard(self, t: dict, action: str, **detail) -> None:
        if action == "submit":
            ev = detail.get("evidence") or {}
            if not isinstance(ev, dict) or int(ev.get("items") or 0) <= 0:
                raise AgentError("NO_EXECUTION_EVIDENCE",
                                 "进审核前必须有执行证据（至少产出 1 道题），不能空手送审", 409)
        if action == "pass":
            r = detail.get("review") or {}
            if not isinstance(r, dict) or r.get("verdict") != "pass":
                raise AgentError("REVIEW_NOT_PASSED", "审核层没有给出「通过」，不能进交付", 409)
        if action in ("rework", "retry"):
            if t["retry"] >= MAX_RETRY:
                raise AgentError("RETRY_EXHAUSTED",
                                 f"返工/重试已达上限 {MAX_RETRY} 次，请人工接管或停止", 409)
        if action == "close" and t["status"] == "delivered":
            ap = self.store.tf_latest_approval(t["id"])
            if not ap or ap["decision"] != "approve":
                raise AgentError("APPROVAL_REQUIRED", "关闭前必须经学生批准", 403)
            if ap["content_hash"] != t["content_hash"]:
                raise AgentError("CONTENT_CHANGED_REAPPROVE",
                                 "批准之后交付内容被改过，指纹对不上，请重新批准", 409)

    def delete(self, tid: str) -> dict:
        """删除只收「取消」：其它状态一律 409（防误删在途任务）。"""
        t = self.get(tid)
        if t["status"] != "cancelled":
            raise AgentError("DELETE_ONLY_CANCELLED",
                             f"只能删除已取消的任务，当前是「{t['status']}」", 409)
        self.store.tf_delete(tid)
        return {"ok": True, "id": tid}

    # ---------- 审批闸门 ----------
    def approve(self, tid: str, decision: str = "approve", *,
                actor: str = "student", note: str = "") -> dict:
        t = self.get(tid)
        if decision not in ("approve", "reject"):
            raise AgentError("INVALID_DECISION", "审批只能是 approve 或 reject", 400)
        if t["status"] not in ("delivered", "reviewing"):
            raise AgentError("ILLEGAL_TRANSITION",
                             f"任务当前是「{t['status']}」，不在可批准阶段", 409)
        aid = "ap_" + uuid.uuid4().hex[:10]
        self.store.tf_approval(aid, tid, t["content_hash"], decision, actor, note)
        self.store.tf_update(tid, approval_id=aid)
        self.store.tf_event(tid, t["status"], t["status"], "approve", actor,
                            note or f"学生{'批准' if decision == 'approve' else '否决'}（指纹 {t['content_hash'][:12]}）",
                            {"decision": decision, "content_hash": t["content_hash"][:16],
                             "approval_id": aid})
        if decision == "reject":
            return self.act(tid, "takeover", actor=actor, note="学生否决，转人工接管")
        return {"ok": True, "approval_id": aid, "task": self.get(tid)}

    def set_output(self, tid: str, output: str) -> dict:
        """改交付内容（模拟返工后的改动）→ 指纹变化，已有批准随之失效。"""
        t = self.get(tid)
        output = str(output or "").strip()[:5000]
        items = (t.get("payload") or {}).get("items") or []
        h = content_hash(t["title"], output, items)
        self.store.tf_update(tid, output=output, content_hash=h)
        self.store.tf_event(tid, t["status"], t["status"], "edit", "student",
                            "交付内容被改动，指纹已更新", {"content_hash": h[:16]})
        return self.get(tid)

    # ---------- 真实业务执行（旁路，不写资料库） ----------
    def _execute(self, t: dict, fixes: list[dict]) -> dict:
        """执行阶段：真的拆知识点 + 出题（离线规则，纯计算），交出可审核的产物。"""
        payload = t.get("payload") or {}
        source = payload.get("text") or ""
        kps = [validate_kp(x, source) for x in off.extract_kps(source, max_kps=10)]
        titles = [k["title"] for k in kps]
        items: list[dict] = []
        for i, k in enumerate(kps):
            for q in off.make_questions(k, i, titles):
                q = validate_question(q)
                q["quote"] = k["quote"]
                items.append(q)

        codes = {f.get("code") for f in (fixes or [])}
        # 返工不是重跑一遍碰运气：按审核层点名的问题逐条修
        if "explanation_present" in codes:
            for q in items:
                if not str(q.get("explanation") or "").strip():
                    q["explanation"] = "依据原文：" + q["quote"][:80]
        if "quote_grounded" in codes:
            for q in items:
                if not quote_in_source(q.get("quote") or "", source):
                    q["quote"] = kps[0]["quote"] if kps else ""
        origin = "offline"  # 如实标注：这一层用的是离线规则
        output = (f"《{t['title']}》拆解出 {len(kps)} 个知识点，生成 {len(items)} 道题；"
                  f"每个知识点带逐字原文依据，题目覆盖挖空与定向题。")
        return {"kind": "questions", "source": source, "items": items,
                "output": output, "origin": origin, "degraded": False,
                "kps": len(kps), "items_count": len(items)}

    def run(self, tid: str) -> dict:
        """完整闭环：执行 → 审核 →（返工 ≤2 次）→ 交付。每一步都写事件日志。"""
        t = self.get(tid)
        if t["status"] in TERMINAL or t["status"] == "exception":
            raise AgentError("ILLEGAL_TRANSITION",
                             f"任务当前是「{t['status']}」，不能重跑闭环", 409)
        if t["status"] == "received":
            self.act(tid, "plan", note="拆解为：解析资料 → 拆知识点 → 出题 → 审核 → 交付")
            self.act(tid, "execute", note="开始执行拆解与出题")
        elif t["status"] == "planning":
            self.act(tid, "execute", note="开始执行拆解与出题")
        elif t["status"] == "reviewing":
            self.act(tid, "rework", note="从审核态重跑执行", review={"verdict": "rework"})

        rounds, fixes, last_review = 0, [], None
        while rounds <= MAX_RETRY + 1:
            t = self.get(tid)
            artifact = self._execute(t, fixes)
            h = content_hash(t["title"], artifact["output"], artifact["items"])
            self.store.tf_update(tid, output=artifact["output"], content_hash=h,
                                 evidence={"kps": artifact["kps"], "items": artifact["items_count"],
                                           "origin": artifact["origin"]})
            self.act(tid, "submit", evidence={"kps": artifact["kps"],
                                              "items": artifact["items_count"],
                                              "origin": artifact["origin"]},
                     note=f"执行阶段交出 {artifact['kps']} 个知识点 / {artifact['items_count']} 道题")
            review = auditor.review(artifact)
            last_review = review
            if review["verdict"] == "pass":
                self.act(tid, "pass", review=review,
                         note=f"审核通过：{review['checked_items']} 道题逐字核对无误")
                break
            t = self.get(tid)
            if t["retry"] >= MAX_RETRY or review["verdict"] == "fail":
                self.act(tid, "reject", review=review,
                         note=("返工已达上限，转人工接管" if review["verdict"] != "fail"
                               else "审核层判定硬违规，拒绝交付"))
                self.act(tid, "takeover", actor="student", note="主动停止自动流程，交由学生处理")
                break
            self.act(tid, "rework", review=review,
                     note="；".join(i["message"] for i in review["issues"][:3]))
            fixes = review["issues"]
            rounds += 1
        return {"task": self.get(tid), "review": last_review, "rounds": rounds + 1,
                "events": self.events(tid, 30)}

    def overview(self, limit: int = 50) -> dict:
        return {"stats": self.store.tf_stats(), "tasks": self.store.tf_list(limit),
                "recent_events": self.store.tf_events(None, 20),
                "policy": {"max_retry": MAX_RETRY, "states": list(STATES),
                           "transitions": {k: {"from": list(v["from"]), "to": v["to"]}
                                           for k, v in TRANSITIONS.items()},
                           "approval_gate": "完成需已批准记录且 content_hash 一致",
                           "delete_rule": "只能删除已取消的任务"},
                "auditor": auditor.permissions(),
                "now": time.time()}
