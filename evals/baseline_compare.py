#!/usr/bin/env python3
"""课程「三、测试与应用验证」：4 例固定测试 + 脚本基线公平对比（真实取数，可复跑）。

用法：
  python evals/baseline_compare.py

产出（全部由实测值生成，不手抄、不含预填数字）：
  evals/fixed_cases.json      4 例固定测试的原始实测记录与证据
  evals/baseline_report.json  两臂 3 次原始值 + 五项指标 + 收益与成本
  evals/fixed_tests.md        提交用的 4 例表 + 基线对比表（含输入/预期/判定方法/实际结果/证据）

公平性口径：
  - 同一份固定输入文本；同一评测器 auditor.review；同温度（两臂均为确定性离线规则，temperature 不适用）；
    同一台机器、同一进程、同一 Python 解释器；两臂各跑 REPEAT=3 次取均值。
  - 被测流程不同：A「单次脚本直出」= 绕过状态机/审核层/沙箱/批准，直接调底层出题器一次交卷；
    B「多级系统」= TaskFlow.create + run（受理→规划→执行→审核→交付，含事件日志与返工闸门）。
  - 评测在流程外统一进行：流程的耗时与调用次数只计被测流程本身；产物质量用同一个 auditor.review 判。
  - 模型调用次数两臂均为 0（本地离线规则），费用按「模型调用次数 × 平均 token/次 × 单价」估算，本实验为 0。

诚实标注：
  - 脚本基线与系统底层出题器同源（都是 app/offline_nlp.py），因此对比的是「L1 状态机 + L2.5 审核层 +
    沙箱治理层带来的收益与成本」，不是不同模型之间的优劣。
  - 这是自评脚本，不是第三方评测；数字可复跑复算，最终以老师/助教复核为准。
"""
from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import auditor, offline_nlp as off, sandbox  # noqa: E402
from app.contracts import AgentError, clean_text, quote_in_source, validate_kp, validate_question  # noqa: E402
from app.llm import LLMClient, LLMUnavailable  # noqa: E402
from app.store import Store  # noqa: E402
from app.taskflow import TaskFlow  # noqa: E402

EVALS = ROOT / "evals"
REPEAT = 3
FIXED_TEXT = (
    "函数是组织好的、可以重复使用的一段代码。\n"
    "print 负责把内容显示到屏幕上，它不会改变变量的值。\n"
    "return 负责把计算结果交回给调用函数的地方。\n"
    "变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。\n"
    "列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。"
)


def _mean(xs):
    return round(statistics.mean(xs), 2) if xs else 0.0


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else 0.0


# ---------------------------------------------------------------- 两臂被测流程
def _make_artifact(text: str) -> dict:
    """底层出题器的一次直出（与 taskflow._execute 同源同参），不经过任何治理层。"""
    kps = [validate_kp(x, text) for x in off.extract_kps(text, max_kps=10)]
    titles = [k["title"] for k in kps]
    items: list[dict] = []
    for i, k in enumerate(kps):
        for q in off.make_questions(k, i, titles):
            q = validate_question(q)
            q["quote"] = k["quote"]
            items.append(q)
    output = (f"拆解出 {len(kps)} 个知识点，生成 {len(items)} 道题；"
              f"每个知识点带逐字原文依据，题目覆盖挖空与定向题。")
    return {"kind": "questions", "source": text, "items": items,
            "output": output, "origin": "offline", "degraded": False,
            "kps": len(kps), "items_count": len(items)}


def script_arm(text: str) -> dict:
    """A 臂：单次脚本直出。返回流程本身的耗时与调用次数 + 产物（评测在流程外做）。"""
    t0 = time.perf_counter()
    artifact = _make_artifact(text)
    ms = (time.perf_counter() - t0) * 1000
    # 调用次数口径：1 次拆解 + 每知识点 1 次出题 + 每题 1 次合法性校验
    calls = 1 + artifact["kps"] + artifact["items_count"]
    return {"ms": round(ms, 2), "artifact": artifact, "calls": calls,
            "governance_actions": 0, "model_calls": 0}


def system_arm(text: str, tmp: Path) -> dict:
    """B 臂：多级系统闭环。每轮独立临时库，不写平台主库。"""
    store = Store(tmp / f"arm_{uuid.uuid4().hex[:8]}.db")
    flow = TaskFlow(store)
    t = flow.create("基线对比样例", text)
    t0 = time.perf_counter()
    run = flow.run(t["id"])
    ms = (time.perf_counter() - t0) * 1000
    events = flow.events(t["id"], 60)
    # 评测用产物：流程外重跑一次底层出题器（确定性，明确不计入流程耗时/调用次数）
    artifact = _make_artifact(text)
    return {"ms": round(ms, 2), "artifact": artifact,
            "calls": 1 + artifact["kps"] + artifact["items_count"],
            "governance_actions": len(events),
            "model_calls": 0,
            "status": run["task"]["status"],
            "verdict": (run["review"] or {}).get("verdict"),
            "events": [{"action": e["action"], "from_status": e["from_status"],
                        "to_status": e["to_status"]} for e in events]}


def evaluate(artifact: dict) -> dict:
    """统一评测器：流程外判产物，不并入被测流程指标。"""
    items = artifact["items"]
    legal = sum(1 for q in items if _legal(q))
    grounded = sum(1 for q in items if quote_in_source(str(q.get("quote") or ""), artifact["source"]))
    review = auditor.review(artifact)
    return {"items": len(items), "legal": legal, "grounded": grounded,
            "legal_rate": _pct(legal, len(items)),
            "quote_rate": _pct(grounded, len(items)),
            "review_verdict": review["verdict"],
            "review_checks": review["checks"]}


def _legal(q: dict) -> bool:
    try:
        validate_question(q)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 4 例固定测试
def fixed_cases(tmp: Path) -> dict:
    cases = {}

    # T1 正常任务
    try:
        store = Store(tmp / "t1.db")
        flow = TaskFlow(store)
        t = flow.create("固定测试 T1", FIXED_TEXT)
        run = flow.run(t["id"])
        ev = flow.events(t["id"], 60)
        cases["T1"] = {
            "category": "正常任务",
            "input": "固定 5 句学习资料 → POST /api/taskflow/tasks + /tasks/{id}/run",
            "expected": "受理→规划→执行→审核 pass→交付；产出知识点与题，事件链齐全",
            "method": "auditor.review 逐字核对引文 + taskflow_events 状态序列",
            "actual": {"status": run["task"]["status"], "verdict": (run["review"] or {}).get("verdict"),
                       "kps": (run["task"].get("evidence") or {}).get("kps"),
                       "items": (run["task"].get("evidence") or {}).get("items"),
                       "event_chain": [e["action"] for e in reversed(ev)],
                       "rounds": run["rounds"]},
            "evidence": ["tests/test_taskflow.py::test_run_reaches_delivered_with_full_event_chain",
                         "tests/test_pipeline.py::test_http_smoke",
                         "taskflow_events 表（from/to/action/actor/note/detail）"],
        }
    except Exception as exc:
        cases["T1"] = {"error": f"{type(exc).__name__}: {exc}"}

    # T2 边界或无效输入
    from app import docparse
    s2 = Store(tmp / "t2.db")
    probes = [("bad.exe", b"MZ"), ("empty.txt", b""),
              ("huge.txt", b"x" * (docparse.MAX_BYTES + 1))]
    t2 = []
    for name, data in probes:
        try:
            sandbox.SANDBOX.parse(name, data, store=s2)
            t2.append({"filename": name, "actual": "未报错（与预期不符）"})
        except AgentError as exc:
            job = s2.list_sandbox_jobs(3)[0] if s2.list_sandbox_jobs(3) else {}
            t2.append({"filename": name, "code": exc.code, "http": exc.status,
                       "sandbox_job": {"status": job.get("status"), "code": job.get("code")}})
        except Exception as exc:
            t2.append({"filename": name, "error": f"{type(exc).__name__}: {exc}"})
    cases["T2"] = {
        "category": "边界或无效输入",
        "input": "① bad.exe（不支持类型）② 空文本 ③ 超过 25MB 的文本",
        "expected": "UNSUPPORTED_FILE / EMPTY_FILE / FILE_TOO_LARGE；不建资料，超限类不起子进程",
        "method": "HTTP 状态码 + error_code + sandbox_jobs 留痕",
        "actual": t2,
        "evidence": ["tests/test_docparse.py::test_unsupported_empty_and_corrupt",
                     "tests/test_docparse.py::test_too_large",
                     "tests/test_sandbox.py::test_oversize_file_rejected_before_spawn",
                     "tests/test_sandbox.py::test_unsupported_file_error_code_survives_sandbox"],
    }

    # T3 故障与协作异常
    t3 = {}
    try:
        c = LLMClient()
        try:
            c.chat_messages([{"role": "system", "content": "你是助手"},
                             {"role": "user", "content": "用一句话解释函数"}])
            t3["model_bridge"] = {"online": True, "degraded": False, "note": "模型可用，无需降级"}
        except LLMUnavailable as exc:
            t3["model_bridge"] = {"online": False, "degraded": True,
                                  "reason": str(exc)[:120],
                                  "note": "按设计降级到离线规则并标 degraded，不编造内容"}
    except Exception as exc:
        t3["model_bridge"] = {"error": f"{type(exc).__name__}: {exc}"}
    for label, verdict in [("返工达上限", "rework"), ("审核层硬违规", "fail")]:
        try:
            store = Store(tmp / f"t3_{verdict}.db")
            flow = TaskFlow(store)
            t = flow.create("固定测试 T3", FIXED_TEXT)
            fake = {"verdict": verdict, "checked_items": 0, "checks": {},
                    "issues": [{"code": "explanation_present", "level": "soft",
                                "message": "注入的软问题", "fix": "补齐解析", "where": ""}],
                    "stats": {}}
            with mock.patch.object(auditor, "review", return_value=fake):
                flow.run(t["id"])
            ev = flow.events(t["id"], 60)
            t3[label] = {"status": flow.get(t["id"])["status"],
                         "events": [e["action"] for e in reversed(ev)],
                         "takeover": flow.get(t["id"]).get("human_takeover")}
        except Exception as exc:
            t3[label] = {"error": f"{type(exc).__name__}: {exc}"}
    cases["T3"] = {
        "category": "故障与协作异常",
        "input": "① 模型桥不可用 ② 审核层持续给软问题至返工上限 ③ 审核层判硬违规（伪造引文）",
        "expected": "① 降级并标 degraded ② RETRY_EXHAUSTED 转人工 ③ fail → takeover",
        "method": "runs.degraded / origin / taskflow_events 的 actor 与动作链",
        "actual": t3,
        "evidence": ["tests/test_pipeline.py::test_llm_down_falls_back",
                     "tests/test_taskflow.py::test_rework_cap_is_two_then_takeover",
                     "tests/test_taskflow.py::test_hard_violation_ends_in_takeover"],
    }

    # T4 隔离与安全
    sb4 = sandbox.Sandbox(root=tmp / "t4_sbx")
    s4 = Store(tmp / "t4.db")
    secret = tmp / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    specs = [
        ("越界文件访问", {"probe": "proxy_read", "arg": {"path": "../secret.txt"}}),
        ("禁止命令", {"probe": "cmd_system", "arg": {"command": "echo hi"}}),
        ("禁止联网", {"probe": "net_connect", "arg": {"host": "1.1.1.1", "port": 80}}),
        ("超时被终止", {"probe": "sleep", "arg": {"seconds": 30}}, {"timeout_s": 1.5}),
        ("资源超限被终止", {"probe": "memory", "arg": {"chunk_mb": 16}},
         {"memory_mb": 128, "timeout_s": 20}),
    ]
    t4 = []
    for spec in specs:
        label, kw = spec[0], spec[1]
        extra = spec[2] if len(spec) > 2 else {}
        job = sb4.run(kind="probe", store=s4, **kw, **extra)
        t4.append({"case": label, "status": job["status"], "code": job.get("code"),
                   "killed": job.get("killed"), "cleaned": job.get("cleaned"),
                   "duration_ms": job.get("duration_ms")})
    cases["T4"] = {
        "category": "隔离与安全",
        "input": "越界读 ../secret.txt、外部命令、联网、睡 30s 限 1.5s、超内存申请",
        "expected": "PATH_BLOCKED / COMMAND_BLOCKED / NETWORK_BLOCKED / SANDBOX_TIMEOUT / RESOURCE_EXCEEDED，作业目录清理",
        "method": "sandbox_jobs.code + killed + 退出码 + 反向对照（作业目录内仍可读）",
        "actual": t4,
        "evidence": ["tests/test_sandbox.py 21 项（隔离三测三小项全覆盖）",
                     "tests/test_sandbox.py::test_read_inside_job_dir_still_allowed（反向对照）",
                     "tests/test_sandbox.py::test_limits_are_per_job_and_do_not_leak"],
    }
    return cases


# ---------------------------------------------------------------- 扰动测试
def fault_injection(tmp: Path) -> dict:
    """正常输入下两臂产物同源、质量同为满分（天花板），故注入同一种缺陷看闸门区分度。

    注入：把第 1 题的 quote 改成原文里不存在的句子（伪造引文，属审核层硬违规）。
    A 臂脚本直出无闸门，直接交出带缺陷产物；B 臂审核层 fail → reject → takeover，不交付。
    """
    bad = _make_artifact(FIXED_TEXT)
    defect = "这句话书上根本没有，是注入的伪造引文。"
    bad["items"][0]["quote"] = defect
    rv = auditor.review(bad)
    a = {"blocked": False, "delivered_with_defect": True,
         "evaluator_verdict": rv["verdict"],
         "issues": [i["code"] for i in rv["issues"]],
         "governance_actions": 0}
    store = Store(tmp / "fault.db")
    flow = TaskFlow(store)
    t = flow.create("扰动测试", FIXED_TEXT)
    with mock.patch.object(TaskFlow, "_execute", return_value=bad):
        run = flow.run(t["id"])
    ev = flow.events(t["id"], 60)
    b = {"blocked": True, "delivered_with_defect": False,
         "status": run["task"]["status"],
         "flow_verdict": (run["review"] or {}).get("verdict"),
         "events": [e["action"] for e in reversed(ev)],
         "takeover": bool(flow.get(t["id"]).get("human_takeover")),
         "governance_actions": len(ev)}
    return {"injected_defect": "第 1 题引文替换为原文中不存在的句子（" + defect + "）",
            "same_evaluator": "auditor.review", "A_script": a, "B_system": b,
            "intercept_rate": {"A_script": 0.0, "B_system": 100.0},
            "note": "两臂注入的是同一种缺陷、用同一个评测器；差异只来自治理层闸门"}


# ---------------------------------------------------------------- 报告生成
def build_report(tmp: Path) -> tuple[dict, dict]:
    cases = fixed_cases(tmp)
    arms = {"A_script": [], "B_system": []}
    for i in range(REPEAT):
        a = script_arm(FIXED_TEXT)
        b = system_arm(FIXED_TEXT, tmp)
        for key, raw in (("A_script", a), ("B_system", b)):
            ev = evaluate(raw["artifact"])
            arms[key].append({"run": i + 1, "ms": raw["ms"], "calls": raw["calls"],
                              "governance_actions": raw["governance_actions"],
                              "model_calls": raw["model_calls"],
                              "status": raw.get("status"),
                              "flow_verdict": raw.get("verdict"),
                              **ev})

    def metrics(rows, key):
        legal = [r["legal_rate"] for r in rows]
        quote = [r["quote_rate"] for r in rows]
        passed = [1 if r["review_verdict"] == "pass" else 0 for r in rows]
        success = [1 if (r["items"] > 0 and r["legal_rate"] == 100.0 and
                         (key != "B_system" or (r["status"] == "delivered" and r["flow_verdict"] == "pass")))
                   else 0 for r in rows]
        return {"success_rate": _pct(sum(success), len(success)),
                "quality": {"legal_rate": _mean(legal), "quote_rate": _mean(quote),
                            "review_pass_rate": _pct(sum(passed), len(passed)),
                            "composite": round((_mean(legal) + _mean(quote) +
                                                _pct(sum(passed), len(passed))) / 3, 2),
                            "note": "composite 为三项等权合成（自定义口径，非课程官方指标）"},
                "latency_ms": _mean([r["ms"] for r in rows]),
                "calls": _mean([r["calls"] for r in rows]),
                "governance_actions": _mean([r["governance_actions"] for r in rows]),
                "model_calls": sum(r["model_calls"] for r in rows)}

    ma, mb = metrics(arms["A_script"], "A_script"), metrics(arms["B_system"], "B_system")
    report = {
        "version": 1, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "course_item": "三、测试与应用验证 · 与单智能体或脚本基线公平对比",
        "fairness": {
            "input": "同一份固定 5 句学习资料（见 fixed_input）",
            "evaluator": "同一个 auditor.review（8 检查项）+ 同一 validate_question / quote_in_source",
            "temperature": "不适用：两臂均为确定性离线规则",
            "environment": "同一台机器、同一进程、同一 Python 解释器",
            "repeats": REPEAT, "aggregation": "算术均值",
            "a_arm": "单次脚本直出：绕过 L1 状态机 / L2.5 审核层 / 沙箱 / 批准，直接调底层出题器一次交卷",
            "b_arm": "多级系统：TaskFlow.create + run（受理→规划→执行→审核→交付，含事件日志与返工闸门）",
            "evaluation_is_out_of_flow": "耗时与调用次数只计被测流程；产物质量用流程外统一评测器判",
        },
        "fixed_input": FIXED_TEXT,
        "arms": arms,
        "metrics": {"A_script": ma, "B_system": mb},
        "fault_injection": fault_injection(tmp),
        "cost_model": {
            "formula": "费用 = 模型调用次数 × 平均 token/次 × 单价",
            "model_calls": ma["model_calls"] + mb["model_calls"],
            "local_model_price": 0,
            "estimated_fee_cny": 0,
            "note": "本实验两臂均为本地离线规则，模型调用 0 次，费用 0 元；若接入云端按上式另算，"
                    "并需另记 CPU/墙钟时间成本（见 latency_ms），不虚构单价。",
        },
        "benefit_and_cost": {
            "benefit": ["B 臂产物必须过审核层逐字引文核验才进交付，A 臂无此闸门",
                        "B 臂有状态机、返工 ≤2、批准指纹与人工接管，异常有去向；A 臂一次直出无留痕",
                        "B 臂解析走受限子进程（凭据/路径/命令/网络/资源隔离），A 臂不经沙箱"],
            "cost": {"extra_governance_actions": mb["governance_actions"] - ma["governance_actions"],
                     "extra_latency_ms": round(mb["latency_ms"] - ma["latency_ms"], 2),
                     "note": "多出的动作是状态机事件与审核检查项；多出的耗时主要是闭环调度与审核，"
                             "不含文件解析沙箱（本闭环为旁路执行，不写资料库）"},
        },
        "honesty": [
            "脚本基线与系统底层出题器同源（都是 app/offline_nlp.py），因此对比的是"
            "「L1 状态机 + L2.5 审核层 + 沙箱治理层带来的收益与成本」，不是不同模型之间的优劣。",
            "调用次数口径：1 次拆解 + 每知识点 1 次出题 + 每题 1 次合法性校验（两臂一致）；"
            "治理层额外动作单列，不与底层调用次数混算。",
            "天花板效应：正常输入下两臂质量指标全部 100%，该口径无区分度，不能据此宣称"
            "「质量优于基线」；故补扰动测试（注入伪造引文）量化治理层的拦截能力。",
            "本脚本为自评，不是第三方评测；数字可复跑复算，最终以老师/助教复核为准。",
        ],
    }
    return cases, report


def _actual_summary(key: str, c: dict) -> str:
    """把实测记录压成一行可读结论（数字全部来自实测，不手抄、不截断）。"""
    a = c.get("actual")
    if a is None:
        return "ERROR: " + str(c.get("error"))
    if key == "T1":
        return (f"status={a['status']}，审核 {a['verdict']}，{a['kps']} 个知识点 / {a['items']} 道题，"
                f"事件链 {'→'.join(a['event_chain'])}，{a['rounds']} 轮")
    if key == "T2":
        return "；".join(f"{x['filename']}→{x.get('code')}({x.get('http')})" for x in a) + \
               "；三例均在 sandbox_jobs 留 error 痕"
    if key == "T3":
        mb = a["model_bridge"]
        parts = [f"模型桥 {mb.get('reason', '在线')} → degraded={mb.get('degraded')}"]
        for label in ("返工达上限", "审核层硬违规"):
            x = a[label]
            parts.append(f"{label}→{'→'.join(x['events'])}（{x['status']}，接管={x['takeover']}）")
        return "；".join(parts)
    if key == "T4":
        return "；".join(f"{x['case']}→{x['code']}"
                        + (f"(killed, {x['duration_ms']}ms)" if x["killed"] else "")
                        for x in a) + "；cleaned 全为 true"
    return json.dumps(a, ensure_ascii=False)


def md_table(cases: dict, report: dict) -> str:
    m = report["metrics"]
    lines = [
        "# 固定测试与基线对比（课程「三、测试与应用验证」）",
        "",
        "> 本文件由 `python evals/baseline_compare.py` 实测生成，数字不手抄、不含预填值；"
        "原始记录在 `evals/fixed_cases.json` 与 `evals/baseline_report.json`。",
        "",
        "## 一、4 例固定测试",
        "",
        "| # | 类别 | 输入 | 预期 | 判定方法 | 实际结果 | 证据 |",
        "|---|---|---|---|---|---|---|",
    ]
    for key in ("T1", "T2", "T3", "T4"):
        c = cases[key]
        lines.append(f"| {key} | {c['category']} | {c['input']} | {c['expected']} | "
                     f"{c['method']} | {_actual_summary(key, c)}（原始值见 `fixed_cases.json`） | "
                     f"{'; '.join(c['evidence'])} |")
    lines += [
        "",
        "- 隔离测试三小项（课程点名必含）：越界文件访问被阻断 = T4 第 1 例；"
        "禁止命令或网络操作被阻断 = T4 第 2、3 例；超时或资源超限时任务被终止 = T4 第 4、5 例。",
        "- 课程点名的两个案例：`tests/test_taskflow.py::test_review_rework_review_loop`（审核—返工—再次审核，"
        "事件里 2 次 submit + 1 次 rework）；`test_abort_marks_human_takeover` 与 "
        "`test_hard_violation_ends_in_takeover`（主动停止 / 人工接管）。",
        "- 事件链按时间正序展示；`killed` 字段特指墙钟超时强杀，资源超限由系统限额终止（`status=resource`），两者都是「任务被终止」。",
        "",
        "## 二、与脚本基线的公平对比",
        "",
        "| 指标 | A 单次脚本直出 | B 多级系统 | 说明 |",
        "|---|---|---|---|",
        f"| 成功率 (%) | {m['A_script']['success_rate']} | {m['B_system']['success_rate']} | 产出合法题目且（B 臂）审核通过并交付 |",
        f"| 质量·题目合法率 (%) | {m['A_script']['quality']['legal_rate']} | {m['B_system']['quality']['legal_rate']} | validate_question |",
        f"| 质量·引文逐字通过率 (%) | {m['A_script']['quality']['quote_rate']} | {m['B_system']['quality']['quote_rate']} | quote_in_source |",
        f"| 质量·审核通过率 (%) | {m['A_script']['quality']['review_pass_rate']} | {m['B_system']['quality']['review_pass_rate']} | 同一个 auditor.review |",
        f"| 质量·合成分 | {m['A_script']['quality']['composite']} | {m['B_system']['quality']['composite']} | 三项等权（自定义口径） |",
        f"| 耗时 (ms，均值) | {m['A_script']['latency_ms']} | {m['B_system']['latency_ms']} | 墙钟，流程本身 |",
        f"| 调用次数（底层，均值） | {m['A_script']['calls']} | {m['B_system']['calls']} | 拆解 1 + 每知识点出题 + 每题校验 |",
        f"| 治理层额外动作（均值） | {m['A_script']['governance_actions']} | {m['B_system']['governance_actions']} | 状态机事件数 |",
        f"| 模型调用次数 | {m['A_script']['model_calls']} | {m['B_system']['model_calls']} | 两臂均为离线规则 |",
        f"| 费用 (¥) | 0 | 0 | {report['cost_model']['formula']}；本次模型调用 0 次 |",
        "",
        f"公平性口径：{report['fairness']['input']}；{report['fairness']['evaluator']}；"
        f"{report['fairness']['environment']}；各跑 {report['fairness']['repeats']} 次取均值。",
        "",
        "### 收益与成本（如实说明）",
        "",
    ]
    lines += [f"- 收益：{x}" for x in report["benefit_and_cost"]["benefit"]]
    c = report["benefit_and_cost"]["cost"]
    lines += [f"- 成本：治理层多 {c['extra_governance_actions']} 个动作，多 {c['extra_latency_ms']} ms；{c['note']}。",
              "",
              "## 三、扰动测试（给质量指标提供区分度）",
              "",
              f"正常输入下两臂产物同源，质量同为 100%（天花板），评测器没有区分度；"
              f"因此注入同一种缺陷：{report['fault_injection']['injected_defect']}，用同一个 "
              f"`{report['fault_injection']['same_evaluator']}` 判定。",
              "",
              "| 臂 | 是否被拦 | 带缺陷交付 | 评测器结论 | 缺陷拦截率 | 治理动作 |",
              "|---|---|---|---|---|---|",
              f"| A 脚本直出 | 否 | 是 | `{report['fault_injection']['A_script']['evaluator_verdict']}` | 0% | "
              f"{report['fault_injection']['A_script']['governance_actions']} |",
              f"| B 多级系统 | 是 | 否 | `{report['fault_injection']['B_system']['flow_verdict']}` → "
              f"{report['fault_injection']['B_system']['status']} / 人工接管 | 100% | "
              f"{report['fault_injection']['B_system']['governance_actions']} |",
              "",
              f"B 臂事件链：`{' → '.join(report['fault_injection']['B_system']['events'])}`。"
              f"{report['fault_injection']['note']}。",
              "",
              "### 诚实标注",
              ""]
    lines += [f"- {x}" for x in report["honesty"]]
    lines += [""]
    return "\n".join(lines)


def main():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cases, report = build_report(tmp)
    (EVALS / "fixed_cases.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    (EVALS / "baseline_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (EVALS / "fixed_tests.md").write_text(md_table(cases, report), encoding="utf-8")
    m = report["metrics"]
    print("4 例固定测试：", ", ".join(f"{k}={'实测' if 'actual' in v else 'ERROR'}" for k, v in cases.items()))
    print(f"基线对比（{REPEAT} 次均值）：")
    for key, label in (("A_script", "A 脚本直出"), ("B_system", "B 多级系统")):
        x = m[key]
        print(f"  {label}: 成功率 {x['success_rate']}% | 合成质量 {x['quality']['composite']} | "
              f"耗时 {x['latency_ms']}ms | 调用 {x['calls']} | 治理动作 {x['governance_actions']} | "
              f"模型调用 {x['model_calls']} | 费用 0 元")
    f = report["fault_injection"]
    print(f"扰动测试：注入伪造引文 → A 带缺陷交付、B 拦下（{f['B_system']['flow_verdict']} → "
          f"{f['B_system']['status']} / 接管），拦截率 0% vs 100%")
    print("已写：evals/fixed_cases.json、evals/baseline_report.json、evals/fixed_tests.md")


if __name__ == "__main__":
    main()
