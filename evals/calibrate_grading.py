#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批改 Golden Set 信度校准（pingfen-yyx 阶段 5/5.5 口径）。

指标：加权线性 Cohen's κ（verdict 三档 0/1/2）、Gwet AC1、一致率、天花板统计、门禁。
主口径：规则批改器（app.offline_nlp.grade_answer） vs 金标（evals/grading_golden_set.json）。
对照口径：第二评分器（evals/second_grader.py，独立实现） vs 金标；以及批改器 vs 第二评分器。

用法：
  python evals/calibrate_grading.py            # 打印报告，写 evals/grading_calibration.json
  python evals/calibrate_grading.py --json     # 只输出 JSON（CI 用）
  python evals/calibrate_grading.py --no-write # 不写结果文件
退出码：0 = 门禁通过（N≥30 且主口径加权 κ≥0.75）；1 = 未通过
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

EVALS = Path(__file__).resolve().parent
ROOT = EVALS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(EVALS))

from app import offline_nlp as off  # noqa: E402
import second_grader  # noqa: E402

LEVELS = 3
MIN_SAMPLES = 30
LEVEL = {"wrong": 0, "partial": 1, "correct": 2}
GOLDEN_PATH = EVALS / "grading_golden_set.json"
RESULT_PATH = EVALS / "grading_calibration.json"


# ---------- 指标（与 pingfen-yyx/scripts/calibrate_template.py 同口径） ----------

def weighted_kappa_linear(y_gold, y_judge, k=LEVELS):
    """线性加权 Cohen's κ；样本为空或边际集中在单一类别时返回 None（不得当 1.0）。"""
    n = len(y_gold)
    if n == 0:
        return None
    C = [[0] * k for _ in range(k)]
    for a, b in zip(y_gold, y_judge):
        C[a][b] += 1
    v = [[abs(i - j) / (k - 1) for j in range(k)] for i in range(k)]
    hist_i = [sum(C[i]) for i in range(k)]
    hist_j = [sum(C[i][j] for i in range(k)) for j in range(k)]
    obs = sum(v[i][j] * C[i][j] for i in range(k) for j in range(k))
    exp = sum(v[i][j] * hist_i[i] * hist_j[j] / n for i in range(k) for j in range(k))
    if exp == 0:
        return None
    return 1 - obs / exp


def gwet_ac1(y_gold, y_judge, k=LEVELS):
    n = len(y_gold)
    if n == 0:
        return None
    C = [[0] * k for _ in range(k)]
    for a, b in zip(y_gold, y_judge):
        C[a][b] += 1
    row = [sum(C[i][j] for j in range(k)) for i in range(k)]
    col = [sum(C[i][j] for i in range(k)) for j in range(k)]
    pi = [(row[i] + col[i]) / (2 * n) for i in range(k)]
    # Gwet AC1 的机会一致率：pe = (1/(k-1)) * Σ π_q(1-π_q)
    pe = sum(p * (1 - p) for p in pi) / (k - 1)
    if pe >= 1.0:
        return None
    p_agree = sum(C[i][i] for i in range(k)) / n
    return (p_agree - pe) / (1 - pe)


def landis_koch(k):
    if k is None:
        return "N/A"
    if k < 0:
        return "Poor (<0.00)"
    if k < 0.20:
        return "Slight (0.00-0.20)"
    if k < 0.40:
        return "Fair (0.21-0.40)"
    if k < 0.61:
        return "Moderate (0.41-0.60)"
    if k < 0.81:
        return "Substantial (0.61-0.80)"
    return "Almost perfect (0.81-1.00)"


def gate_text(k, n):
    if k is None:
        return "🛑 无法判定（退化或无数据），不得过门禁"
    if n < MIN_SAMPLES:
        return f"🛑 不得过（样例 <{MIN_SAMPLES} 份，仅作流程演示）"
    if k >= 0.75:
        return "✅ 可上线门禁（≥0.75）"
    if k >= 0.61:
        return "⚠️ 仅监控不门禁（0.61-0.74），需优化锚点/批改器"
    if k >= 0.40:
        return "🔧 返工（0.41-0.60）：补锚点/改批改规则"
    return "🛑 阻止部署（<0.40）"


def _fmt(v):
    return "未定义" if v is None else f"{v:.4f}"


# ---------- 评分人 ----------

def run_grader_a(item: dict) -> dict:
    """被测规则批改器（产品代码）。"""
    q = {
        "type": item["type"], "stem": item.get("stem", ""), "options": item.get("options", []),
        "answer": item["answer"], "quote": item.get("quote", ""), "explanation": "",
    }
    return off.grade_answer(q, item.get("student_answer", ""))


def run_grader_b(item: dict) -> dict:
    """第二评分器（独立实现，对照用）。"""
    return second_grader.grade(item)


def pairwise(y1, y2):
    return {
        "kappa": weighted_kappa_linear(y1, y2),
        "ac1": gwet_ac1(y1, y2),
        "agreement": sum(1 for a, b in zip(y1, y2) if a == b) / len(y1) if y1 else None,
    }


def evaluate_items(items):
    """对一组 items 跑两个评分器并算指标。"""
    gold, a, b, rows = [], [], [], []
    for it in items:
        g = LEVEL[it["gold"]["verdict"]]
        ra = run_grader_a(it)
        rb = run_grader_b(it)
        gold.append(g)
        a.append(LEVEL[ra["verdict"]])
        b.append(LEVEL[rb["verdict"]])
        rows.append({"id": it["id"], "type": it["type"], "gold": g, "a": a[-1], "b": b[-1],
                     "a_verdict": ra["verdict"], "b_verdict": rb["verdict"],
                     "a_error_type": ra.get("error_type"), "gold_error_type": it["gold"].get("error_type"),
                     "student_answer": it.get("student_answer", ""), "why": it.get("why", "")})
    n = len(items)
    primary, secondary, cross = pairwise(gold, a), pairwise(gold, b), pairwise(a, b)
    full = sum(1 for x in gold if x == LEVELS - 1)
    by_type = {}
    for t in ("cloze", "choice", "judge", "short"):
        sub = [r for r in rows if r["type"] == t]
        if sub:
            by_type[t] = {
                "n": len(sub),
                "agreement": round(sum(1 for r in sub if r["gold"] == r["a"]) / len(sub), 4),
                "mismatch_ids": [r["id"] for r in sub if r["gold"] != r["a"]],
            }
    et_rows = [r for r in rows if r["gold_error_type"] is not None]
    return {
        "n": n, "primary": primary, "secondary": secondary, "cross": cross,
        "ceiling": {"n": n, "full_marks": full, "full_ratio": round(full / n, 4) if n else None,
                    "non_full_ids": [r["id"] for r in rows if r["gold"] != LEVELS - 1],
                    "high_ceiling_warning": (full / n) > 0.85 if n else False},
        "by_type": by_type,
        "error_type_accuracy": (sum(1 for r in et_rows if r["a_error_type"] == r["gold_error_type"]) / len(et_rows)
                                if et_rows else None),
        "error_type_n": len(et_rows),
        "disagreements": [
            {"sample": r["id"], "type": r["type"], "gold": r["gold"], "judge": r["a"],
             "delta": r["a"] - r["gold"], "student_answer": r["student_answer"], "why": r["why"]}
            for r in rows if r["gold"] != r["a"]
        ],
    }


def main():
    ap = argparse.ArgumentParser(description="批改 Golden Set 信度校准")
    ap.add_argument("--golden_set", default=str(GOLDEN_PATH))
    ap.add_argument("--holdout", default=str(EVALS / "grading_holdout.json"), help="留出集路径（不存在则跳过）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--no-write", action="store_true", help="不写 grading_calibration.json")
    args = ap.parse_args()

    data = json.loads(Path(args.golden_set).read_text(encoding="utf-8"))
    items = data.get("items") or []
    n = len(items)
    if not items:
        raise SystemExit("golden set 没有 items")

    ev = evaluate_items(items)
    primary, secondary, cross = ev["primary"], ev["secondary"], ev["cross"]
    k = primary["kappa"]
    passed = bool(n >= MIN_SAMPLES and k is not None and k >= 0.75)
    gate = gate_text(k, n)

    holdout = None
    hp = Path(args.holdout)
    if hp.exists():
        hdata = json.loads(hp.read_text(encoding="utf-8"))
        hitems = hdata.get("items") or []
        if hitems:
            hev = evaluate_items(hitems)
            hk = hev["primary"]["kappa"]
            holdout = {
                "version": hdata.get("version", "?"),
                "n": hev["n"],
                "kappa": hk,
                "ac1": hev["primary"]["ac1"],
                "agreement": hev["primary"]["agreement"],
                "pass": bool(hev["n"] >= 10 and hk is not None and hk >= 0.75),
                "disagreements": hev["disagreements"],
                "by_type": hev["by_type"],
            }

    result = {
        "version": data.get("version", "?"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "n": n,
        "levels": LEVELS,
        "scale": data.get("scale", ["wrong", "partial", "correct"]),
        "dimensions": data.get("dimensions", ["verdict"]),
        "primary": "grader_vs_gold",
        "kappa": {"grader_vs_gold": primary["kappa"], "second_vs_gold": secondary["kappa"],
                  "grader_vs_second": cross["kappa"]},
        "ac1": {"grader_vs_gold": primary["ac1"], "second_vs_gold": secondary["ac1"],
                "grader_vs_second": cross["ac1"]},
        "agreement": {"grader_vs_gold": primary["agreement"], "second_vs_gold": secondary["agreement"],
                      "grader_vs_second": cross["agreement"]},
        "mean": primary["kappa"],
        "worst_dim": "verdict",
        "worst_kappa": k,
        "gate": gate,
        "pass": passed,
        "ceiling": ev["ceiling"],
        "by_type": ev["by_type"],
        "error_type_accuracy": ev["error_type_accuracy"],
        "disagreements": ev["disagreements"],
    }
    if holdout:
        result["holdout"] = holdout

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"=== 批改 Golden Set 信度校准（{result['version']}）===")
        print(f"样例 N={n}，档位 k={LEVELS}（wrong=0 / partial=1 / correct=2），主维度=verdict\n")
        print(f"[主口径] 规则批改器 vs 金标：κ={_fmt(primary['kappa'])} | {landis_koch(primary['kappa'])} | "
              f"{gate} | AC1={_fmt(primary['ac1'])} | 一致率={_fmt(primary['agreement'])}")
        print(f"[对照]   第二评分器 vs 金标：κ={_fmt(secondary['kappa'])} | AC1={_fmt(secondary['ac1'])} | "
              f"一致率={_fmt(secondary['agreement'])}")
        print(f"[交叉]   批改器 vs 第二评分器：κ={_fmt(cross['kappa'])} | 一致率={_fmt(cross['agreement'])}")
        print(f"\n最低维=verdict（κ={_fmt(k)}）→ {gate}")
        ceil = ev["ceiling"]
        print(f"天花板：金标全对占比 {ceil['full_ratio'] * 100:.1f}%（{ceil['full_marks']}/{n}），"
              f"非满分 {len(ceil['non_full_ids'])} 条")
        if ceil["high_ceiling_warning"]:
            print("⚠️ 全对占比 >85%：κ 仅作诊断，不得宣称高信度")
        print("\n按题型（主口径）：")
        for t, v in ev["by_type"].items():
            print(f"  {t:<6} n={v['n']:<3} 一致率={v['agreement']:.2f}  分歧={','.join(v['mismatch_ids']) or '无'}")
        print(f"错因准确率（参考，不门禁）：{_fmt(ev['error_type_accuracy'])}（{ev['error_type_n']} 条有金标错因）")
        if ev["disagreements"]:
            print(f"\n样本级分歧 {len(ev['disagreements'])} 处：")
            for d in ev["disagreements"]:
                print(f"  - {d['sample']} [{d['type']}] gold={d['gold']} judge={d['judge']} "
                      f"作答={d['student_answer']!r}（{d['why']}）")
        else:
            print("\n样本级分歧：0 处")
        if holdout:
            print(f"\n[留出集 holdout] N={holdout['n']}：κ={_fmt(holdout['kappa'])} | AC1={_fmt(holdout['ac1'])} | "
                  f"一致率={_fmt(holdout['agreement'])} | {'✅ 通过（≥0.75）' if holdout['pass'] else '⚠️ 未过（<0.75）'}")
            for d in holdout["disagreements"]:
                print(f"  - {d['sample']} [{d['type']}] gold={d['gold']} judge={d['judge']} "
                      f"作答={d['student_answer']!r}（{d['why']}）")

    if not args.no_write and not args.json:
        RESULT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {RESULT_PATH}")

    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
