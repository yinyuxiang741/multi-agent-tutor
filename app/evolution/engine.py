"""自我迭代引擎：记录奖励 → 反思出教训 → 生成候选策略 → 过评估门 → 晋升/回滚。

落盘（默认 data/evolution/，可用 MULTIAGENT_EVOLUTION_DIR 覆盖）：
  state.json     当前策略版本、全部历史版本、教训台账、已反思的 episode id
  episodes.jsonl 每次交互的奖励记录（只追加）
  history.jsonl  每次候选的评估结果与晋升/拒绝/回滚记录（只追加）

设计约束：
  - 只有白名单参数能被自动改写；硬约束（引文逐字、答案不泄漏）不在策略里；
  - 没有提升就不改；有回退就拒绝；每次最多试 3 个候选；
  - 每个版本都留快照，可一键回滚到任意旧版本。
"""
from __future__ import annotations

import copy
import json
import os
import time
import uuid
from pathlib import Path

from . import gate as gate_mod
from . import reflect as reflect_mod
from . import reward as reward_mod
from .policy import (DEFAULT_POLICY, PolicyError, apply_action, default_policy,
                     validate_policy)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DIR = ROOT / "data" / "evolution"
DEFAULT_GOLDEN = ROOT / "evals" / "grading_golden_set.json"
DEFAULT_HOLDOUT = ROOT / "evals" / "grading_holdout.json"
MAX_CANDIDATES = 3
MAX_ATTEMPTS = 2


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _append_jsonl(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class EvolutionEngine:
    def __init__(self, base_dir: str | Path | None = None, golden_path: str | Path | None = None,
                 holdout_path: str | Path | None = None):
        d = base_dir or os.environ.get("MULTIAGENT_EVOLUTION_DIR") or DEFAULT_DIR
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.golden = Path(golden_path or DEFAULT_GOLDEN)
        # 保留测试只由评估门读取；reflect/apply_action 全程不接触 self.holdout
        self.holdout = Path(holdout_path or os.environ.get("MULTIAGENT_EVOLUTION_HOLDOUT")
                            or DEFAULT_HOLDOUT)
        self._state_file = self.dir / "state.json"
        self._episodes_file = self.dir / "episodes.jsonl"
        self._history_file = self.dir / "history.jsonl"
        self.state = self._load_state()
        self._episode_ids = {e.get("id") for e in _read_jsonl(self._episodes_file)}

    # ---------- 状态读写 ----------
    def _load_state(self) -> dict:
        if self._state_file.is_file():
            try:
                st = json.loads(self._state_file.read_text(encoding="utf-8"))
                if st.get("versions") and str(st.get("current_version")) in st["versions"]:
                    st.setdefault("reflected", [])
                    st.setdefault("lessons", {})
                    st.setdefault("last_cycle", None)
                    return st
            except Exception:
                pass
        return {"current_version": 1, "versions": {"1": default_policy()}, "reflected": [],
                "lessons": {}, "last_cycle": None, "created_at": _now()}

    def _save(self) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._state_file)

    def current_policy(self) -> dict:
        return copy.deepcopy(self.state["versions"][str(self.state["current_version"])])

    # ---------- 1. 记录奖励 ----------
    def record_episode(self, kind: str, signals: dict | None = None, payload: dict | None = None,
                       violations: list | None = None, degraded: bool = False,
                       episode_id: str | None = None) -> dict:
        eid = episode_id or f"ep_{uuid.uuid4().hex[:12]}"
        if eid in self._episode_ids:
            for e in reversed(_read_jsonl(self._episodes_file)):
                if e.get("id") == eid:
                    return e
        r = reward_mod.compute_reward(signals, violations)
        ep = {"id": eid, "ts": _now(), "kind": kind, "signals": dict(signals or {}),
              "violations": list(violations or []), "degraded": bool(degraded),
              "payload": payload or {}, **r}
        _append_jsonl(self._episodes_file, ep)
        self._episode_ids.add(eid)
        return ep

    def episodes(self, limit: int | None = None) -> list[dict]:
        eps = _read_jsonl(self._episodes_file)
        return eps[-limit:] if limit else eps

    # ---------- 2. 反思 ----------
    def reflect(self) -> dict:
        reflected = set(self.state.get("reflected") or [])
        scanned, touched = 0, 0
        for ep in self.episodes():
            if ep["id"] in reflected or not ep.get("need_reflect"):
                continue
            scanned += 1
            for les in reflect_mod.reflect_episode(ep):
                key = les["key"]
                cur = self.state["lessons"].get(key)
                if cur:
                    cur["count"] = int(cur.get("count", 0)) + 1
                    cur["last_seen"] = ep["ts"]
                    cur["status"] = "open" if cur.get("status") in ("addressed", "rejected", "blocked") else cur.get("status", "open")
                    cur["attempts"] = 0 if cur.get("status") == "open" else cur.get("attempts", 0)
                    if les.get("target_case"):
                        cur["target_case"] = les["target_case"]
                    cur["suggestion"], cur["cause"], cur["action"] = les["suggestion"], les["cause"], les["action"]
                else:
                    self.state["lessons"][key] = {
                        **les, "count": 1, "status": "open", "attempts": 0,
                        "first_seen": ep["ts"], "last_seen": ep["ts"], "last_reject": [],
                        "episode_ids": [ep["id"]],
                    }
                touched += 1
            reflected.add(ep["id"])
        self.state["reflected"] = sorted(reflected)
        self._save()
        open_n = sum(1 for v in self.state["lessons"].values() if v.get("status") == "open")
        return {"scanned": scanned, "touched": touched, "open": open_n,
                "total_lessons": len(self.state["lessons"])}

    # ---------- 3. 迭代：候选 → 评估门 → 晋升/拒绝 ----------
    def _items(self) -> list[dict]:
        if not self.golden.is_file():
            return []
        return gate_mod.load_golden(self.golden)

    def _holdout_items(self) -> list[dict]:
        if not self.holdout.is_file():
            return []
        return gate_mod.load_holdout(self.holdout)

    def iterate(self, max_candidates: int = MAX_CANDIDATES,
                audit_review: dict | None = None) -> dict:
        items = self._items()
        if not items:
            return {"tested": 0, "promoted": [], "rejected": [], "note": "没有 Golden Set，跳过迭代"}
        open_lessons = [v for v in self.state["lessons"].values()
                        if v.get("status") == "open"
                        and (v.get("action") or {}).get("type") in ("add_synonym", "add_clause_equiv", "tune")]
        open_lessons.sort(key=lambda x: (-int(x.get("count", 0)), x.get("last_seen") or ""))
        promoted, rejected, metrics_seen = [], [], []
        for les in open_lessons[:max_candidates]:
            base = self.current_policy()
            try:
                cand = apply_action(base, les["action"])
            except PolicyError as exc:
                les["status"] = "blocked"
                les["last_reject"] = [str(exc)]
                rejected.append({"key": les["key"], "reason": str(exc)})
                continue
            res = gate_mod.evaluate_candidate(cand, base, items, target_case=les.get("target_case"),
                                              holdout_items=self._holdout_items(),
                                              audit_review=audit_review)
            row = {"ts": _now(), "lesson": les["key"], "action": les["action"], "candidate": cand,
                   "gate": res, "holdout": res.get("holdout"),
                   "thresholds": res.get("thresholds"),
                   "status": "promoted" if res["accepted"] else "rejected"}
            if res["accepted"]:
                new_v = max(int(v) for v in self.state["versions"]) + 1
                self.state["versions"][str(new_v)] = cand
                self.state["current_version"] = new_v
                les["status"] = "addressed"
                les["addressed_version"] = new_v
                les["last_reject"] = []
                row["version"] = new_v
                promoted.append({"key": les["key"], "version": new_v, "gate": res["candidate"],
                                 "gains": res["gains"], "target": res["target"]})
            else:
                les["attempts"] = int(les.get("attempts", 0)) + 1
                les["last_reject"] = res["reasons"]
                if les["attempts"] >= MAX_ATTEMPTS:
                    les["status"] = "rejected"
                rejected.append({"key": les["key"], "reasons": res["reasons"]})
            metrics_seen.append(res.get("thresholds", {}).get("metrics"))
            _append_jsonl(self._history_file, row)
        hi = self._holdout_items()
        hcur = gate_mod.evaluate_policy(self.current_policy(), hi) if hi else None
        self.state["last_cycle"] = {"ts": _now(), "tested": len(promoted) + len(rejected),
                                    "promoted": [p["key"] for p in promoted],
                                    "rejected": [r["key"] for r in rejected],
                                    "version": self.state["current_version"],
                                    "holdout": ({"n": hcur["n"], "kappa": hcur["kappa"],
                                                 "correct": hcur["correct"],
                                                 "min_kappa": gate_mod.MIN_KAPPA} if hcur else None),
                                    "thresholds": {"limits": gate_mod.threshold_limits(),
                                                   "metrics": [m for m in metrics_seen if m]}}
        self._save()
        return {"tested": len(promoted) + len(rejected), "promoted": promoted, "rejected": rejected}

    def run_cycle(self, audit_review: dict | None = None) -> dict:
        r = self.reflect()
        it = self.iterate(audit_review=audit_review)
        return {"reflect": r, "iterate": it, "version": self.state["current_version"],
                "policy": self.current_policy()}

    # ---------- 4. 回滚 ----------
    def rollback(self, version: int) -> dict:
        v = str(int(version))
        if v not in self.state["versions"]:
            raise PolicyError(f"没有这个版本：{version}")
        old = self.state["current_version"]
        self.state["current_version"] = int(v)
        _append_jsonl(self._history_file, {"ts": _now(), "status": "rollback", "from": old, "to": int(v)})
        self._save()
        return {"version": self.state["current_version"], "from": old, "policy": self.current_policy()}

    # ---------- 5. 状态 ----------
    def status(self) -> dict:
        eps = self.episodes()
        by_kind: dict[str, list[float]] = {}
        grades = {"A": 0, "B": 0, "C": 0, "D": 0}
        for e in eps:
            by_kind.setdefault(e.get("kind", "?"), []).append(float(e.get("reward", 0)))
            grades[e.get("grade", "D")] = grades.get(e.get("grade", "D"), 0) + 1
        lessons = sorted(self.state["lessons"].values(), key=lambda x: (-int(x.get("count", 0)), x["key"]))
        hi = self._holdout_items()
        hcur = gate_mod.evaluate_policy(self.current_policy(), hi) if hi else None
        hbase = gate_mod.evaluate_policy(default_policy(), hi) if hi else None
        holdout = None
        if hcur and hbase:
            # 与 gate.py 的 holdout.pass 同口径：κ 不可判定时不冒充通过 κ 门槛，只判零回退
            h_reg = set(hbase["correct_ids"]) - set(hcur["correct_ids"])
            kappa_ok = hcur["kappa"] is None or hcur["kappa"] >= gate_mod.MIN_KAPPA
            holdout = {"path": str(self.holdout), "n": hcur["n"],
                       "kappa": hcur["kappa"], "min_kappa": gate_mod.MIN_KAPPA,
                       "kappa_available": hcur["kappa"] is not None,
                       "correct": hcur["correct"], "baseline_correct": hbase["correct"],
                       "regressions": sorted(h_reg),
                       "pass": bool(kappa_ok and hcur["correct"] >= hbase["correct"] and not h_reg),
                       "note": "只读独立评测；不参与反思与候选生成；κ 为 None（边际集中）时只判零回退与正确数"}
        return {
            "version": self.state["current_version"],
            "versions": sorted(int(v) for v in self.state["versions"]),
            "policy": self.current_policy(),
            "episodes": len(eps),
            "avg_reward": round(sum(float(e.get("reward", 0)) for e in eps) / len(eps), 3) if eps else None,
            "reward_by_kind": {k: round(sum(v) / len(v), 3) for k, v in by_kind.items()},
            "grades": grades,
            "lessons": {"total": len(lessons), "open": sum(1 for l in lessons if l.get("status") == "open"),
                        "items": [{k: l.get(k) for k in ("key", "symptom", "suggestion", "action", "count",
                                                         "status", "attempts", "last_reject")} for l in lessons[:10]]},
            "last_cycle": self.state.get("last_cycle"),
            "holdout": holdout,
            "thresholds": gate_mod.threshold_limits(),
            "history": _read_jsonl(self._history_file)[-5:],
        }
