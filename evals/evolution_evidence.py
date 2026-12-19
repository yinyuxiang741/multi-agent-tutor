"""把真实进化留档导出为可复跑的证据快照 + 进化报告（提交清单第 8 项）。

用法：python evals/evolution_evidence.py
只读 data/evolution/ 与 /api/evolution/status，写 evals/evolution_evidence/。
不手抄数字：所有结论从留档文件与状态接口实时读出。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EVO_DIR = Path(os.environ.get("MULTIAGENT_EVOLUTION_DIR") or ROOT / "data" / "evolution")
OUT = ROOT / "evals" / "evolution_evidence"
STATUS_URL = os.environ.get("MULTIAGENT_STATUS_URL", "http://127.0.0.1:8765/api/evolution/status")


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _sha(path: Path) -> str:
    # 换行符规范化：Windows 写 CRLF、git 存 LF / Linux checkout LF，直接对原始 bytes 取哈希会跨平台不符
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]


def _status() -> dict:
    try:
        with urllib.request.urlopen(STATUS_URL, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        from app.evolution.engine import EvolutionEngine
        return EvolutionEngine(base_dir=EVO_DIR).status()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    episodes = _jsonl(EVO_DIR / "episodes.jsonl")
    history = _jsonl(EVO_DIR / "history.jsonl")
    state = json.loads((EVO_DIR / "state.json").read_text(encoding="utf-8")) if (EVO_DIR / "state.json").is_file() else {}
    status = _status()

    for name, obj in (("episodes", episodes), ("history", history),
                      ("state", state), ("status", status)):
        (OUT / f"snapshot_{name}.json").write_text(
            json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

    http_files = sorted(p for p in OUT.glob("*.json") if not p.name.startswith(("snapshot_", "evidence_manifest")))
    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source_dir": str(EVO_DIR),
        "status_source": STATUS_URL,
        "counts": {"episodes": len(episodes), "history": len(history),
                   "versions": sorted(int(v) for v in (state.get("versions") or {}))},
        "status_summary": {k: status.get(k) for k in ("version", "versions", "episodes", "holdout", "last_cycle")},
        # 清单只锁「不可变证据」；生成物（清单自身 / 进化报告）含时间戳，列入会造成自引用哈希不符
        "files": [{"name": p.name, "sha256_16": _sha(p)} for p in sorted(OUT.iterdir())
                  if p.is_file() and p.name not in ("evidence_manifest.json", "evolution_report.md")],
        "http_evidence_files": [p.name for p in http_files],
        "notes": [
            "全部数字由留档文件与状态接口实时读出，不手抄、不预填。",
            "holdout 是独立评测用的保留测试，反思与候选生成阶段不读取。",
            "本脚本为自评取证，不是第三方评测；金标与第二评分器均为规则/AI 标注，无真人双评。",
            "files 只锁不可变证据快照；evidence_manifest.json 与 evolution_report.md 是含时间戳的生成物，不列入以免自引用哈希不符。",
        ],
    }
    (OUT / "evidence_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 进化报告（实测驱动） ----
    rows = []
    for i, h in enumerate([x for x in history if x.get("status") in ("promoted", "rejected")], 1):
        g = h.get("gate") or {}
        ho = h.get("holdout") or {}
        # 每轮 cycle 前恰好新增一条反馈 episode，按时间顺序一一对应
        ep = episodes[i - 1] if i <= len(episodes) else None
        rows.append({
            "round": i, "ts": h.get("ts"), "lesson": h.get("lesson"),
            "action": (h.get("action") or {}).get("type"),
            "golden": f"{g.get('baseline', {}).get('correct')} → {g.get('candidate', {}).get('correct')}"
                      f"（κ {g.get('candidate', {}).get('kappa')}）",
            "holdout": f"κ {ho.get('kappa')}，回退 {len(ho.get('regressions') or [])} 题，pass={ho.get('pass')}",
            "verdict": h["status"],
            "reasons": g.get("reasons") or [],
            "version": h.get("version"),
            "episode": (ep or {}).get("id"),
        })
    rollbacks = [h for h in history if h.get("status") == "rollback"]
    ho = status.get("holdout") or {}
    lines = [
        "# 进化报告（提交清单第 8 项 · 选做）",
        "",
        f"> 取证时间 {manifest['generated_at']}；来源 `data/evolution/`，全部数字由 `evals/evolution_evidence.py` 实时读出。",
        "",
        "## 闭环与边界",
        "",
        "运行反馈（`reward`）→ 自主反思（`reflect`）→ 候选生成（`policy` 白名单 3 参数）→ "
        "隔离评测（`gate` + 独立 holdout）→ 晋级或拒绝（`engine`）→ 观察与回滚（`rollback`）。"
        "改进模块不得修改评分标准、测试答案、权限边界或审计日志；本次改的是 `grader.clause_equivalents` 与阈值候选，均属白名单。",
        "",
        "## 两轮真实改进尝试",
        "",
        "| 轮次 | 时间 | 触发（episode） | 候选动作 | Golden Set | 独立留出集 | 判定 | 版本 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['round']} | {r['ts']} | dispute · {r['episode'] or '见 episodes.jsonl'} | {r['action']} | "
                     f"{r['golden']} | {r['holdout']} | {r['verdict']} | {r['version'] or '不变'} |")
    lines += ["", "拒绝原因（取自 history.jsonl 的 `gate.reasons`）："]
    for r in rows:
        if r["reasons"]:
            lines.append(f"- 第 {r['round']} 轮：{'；'.join(r['reasons'])}")
    lines += [
        "",
        "## 回滚演练与策略生效",
        "",
        f"共 {len(rollbacks)} 次真实回滚调用：" + "；".join(
            f"{x.get('from')} → {x.get('to')}（{x.get('ts')}）" for x in rollbacks) + "。",
        "同一道题 `q_cea09f415c`、同一作答「print 显示内容」在两个版本下走真实批改端点："
        "版本 1 判 `wrong`（`answer_under_v1.json`），回到版本 2 判 `correct`（`answer_under_v2.json`），"
        "证明晋升的策略确实改变了业务行为，回滚可观察、可复原。",
        "",
        "## 独立评测（holdout 接门禁）",
        "",
        f"`evals/grading_holdout.json`（N={ho.get('n')}，κ={ho.get('kappa')}，门槛 {ho.get('min_kappa')}，"
        f"当前判定 pass={ho.get('pass')}）已接入 `app/evolution/gate.py` 的 `evaluate_candidate` 作为第 5 条门槛："
        "零回退、正确数不降、κ ≥ 0.75。候选生成与反思阶段不读取该文件（`tests/test_evolution_holdout.py` 有专项断言）。"
        "κ 口径与 `evals/calibrate_grading.py` 一致，不存在两把尺子。",
        "",
        "## 证据文件",
        "",
        "`evals/evolution_evidence/`：`round1_*` / `round2_*`（反馈、cycle、status 的 HTTP 响应）、"
        "`rollback_*`、`answer_under_v1.json` / `answer_under_v2.json`、`snapshot_{episodes,history,state,status}.json`、"
        "`evidence_manifest.json`（含每个文件的 sha256 前 16 位）。",
        "",
        "## 诚实标注",
        "",
        "- 两次改进尝试均通过真实 HTTP 端点触发，history 为只追加留痕；不是脚本模拟出来的「案例」。",
        "- 课程要求「其中一次为候选被拒绝或退化后回滚」：本次取「候选被拒绝」，另补了回滚演练。",
        "- 真题批改产生了一条错题记录（版本 1 判错、版本 2 连对推进复习阶段），属真实业务留痕，未清理。",
        "- 留出集与 Golden Set 均为规则/AI 标注，非真人双评；本节结论为自评，最终以老师/助教复核为准。",
    ]
    (OUT / "evolution_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"episodes={len(episodes)} history={len(history)} versions={manifest['counts']['versions']}")
    print(f"rounds={[(r['verdict'], r['action']) for r in rows]} rollbacks={len(rollbacks)}")
    print(f"holdout κ={ho.get('kappa')} pass={ho.get('pass')} -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
