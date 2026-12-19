#!/usr/bin/env python3
"""multi-agent-tutor 框架质量审计探针（pingfen-yyx 模式 B · 固定尺子）。

用法：
  python evals/audit_probe.py
  FRAMEWORK_DIR="D:/.../multi-agent-tutor" python evals/audit_probe.py   # 也可显式指定

六维量表（权重和=1，与 2026-12-19 首次审计 7.25/10 完全一致）：
  架构对齐 0.20 / 评价可解释 0.25 / 运行稳定 0.15 / 可扩展 0.15 / 可审计 0.10 / 信度自证 0.15
trait 语义档：0=待发展 / 1=达标 / 2=优秀；加权分 = 档位 ÷ 2 × 10 × 权重，求和 0..10。
自洽门控：任一维 0 档 → FAIL；有 1 档 → WARN；全 2 → PASS。

版本说明（2026-12-19 存进项目时）：
- 维度、权重、锚点、其余五个探针判定逻辑与首次审计完全相同；
- 仅 reliability 探针细化：区分「无校准资产（0）」/「有资产但未跑或未过门禁（1）」/
  「真实跑通 κ≥0.75（2）」——首次审计时项目里没有任何校准资产，两种判定同为 0 档，不影响 7.25 基线。
- 2026-12-19 第二次细化（架构探针，随 Sandbox 落地）：「loader 经契约/规则层取数」原先只认
  `loader_agent.py` 含 `docparse`；解析移入受限子进程后，改为同时接受 `loader_agent.py` 含 `sandbox`
  且 `sandbox_worker.py` 含 `docparse`。旧代码仍走原判定，7.25 基线可复算；维度、权重、锚点、
  五个 bool 检查项的名称与语义不变。未改评分尺子以抬高分数，只让尺子认得新增的一层间接调用。

诚实标注：总分是探针判结构性特征的**自评**，不是第三方评测；信度标注按 pingfen-yyx 阶段 5.5 的 L0-L3。
"""
import json
import os

DIMENSIONS = [
    {"key": "architecture", "weight": 0.20, "name": "架构对齐",
     "anchors": ("单体堆砌，无分层无接口",
                 "有分层但职责重叠或存在反向依赖",
                 "L1总控/L2子智能体/L3契约与工具三层解耦，每个子智能体单一职责")},
    {"key": "evaluation", "weight": 0.25, "name": "评价可解释",
     "anchors": ("只给对错/分数",
                 "有分数与反馈，但缺错因、依据或下一步之一",
                 "规则判分+错因分类+原文引证+下一步提示，主观题列要点命中/缺失")},
    {"key": "stability", "weight": 0.15, "name": "运行稳定",
     "anchors": ("无防护无监控",
                 "能跑但无显式防护",
                 "降级+熔断+探活+输入校验+超限保护+错误码，降级不静默")},
    {"key": "extensibility", "weight": 0.15, "name": "可扩展",
     "anchors": ("扩展点跑不起来",
                 "接口/注册点在，但新增需改核心文件多处",
                 "新增格式/题型/子智能体零改动或单点注册即可运行")},
    {"key": "auditability", "weight": 0.10, "name": "可审计",
     "anchors": ("无运行日志",
                 "有分步运行 trace，但缺版本追溯",
                 "运行 trace 持久化可查+错误码+改动可追溯（git/CI）")},
    {"key": "reliability", "weight": 0.15, "name": "信度自证",
     "anchors": ("无校准（只有单测不算）",
                 "有校准资产未跑",
                 "真实跑通 κ≥0.75 或等价信度证明")},
]

AGENTS = ["loader_agent.py", "material_agent.py", "question_agent.py",
          "grader_agent.py", "planner_agent.py", "tutor_agent.py"]

# 默认被测目录 = 本文件所在 evals/ 的上一级（项目根）
D = os.environ.get("FRAMEWORK_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(rel):
    p = os.path.join(D, rel)
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        return f.read()


def _exists(rel):
    return os.path.exists(os.path.join(D, rel))


def probe_architecture(_d):
    orch = _read("app/orchestrator.py")
    checks = {
        "总控类 MultiLevelAgent": "class MultiLevelAgent" in orch,
        "6 个子智能体各自独立且有 run()": all(
            _exists(f"app/agents/{a}") and "def run(" in _read(f"app/agents/{a}") for a in AGENTS),
        "子智能体不反向依赖总控": all("orchestrator" not in _read(f"app/agents/{a}") for a in AGENTS),
        "统一 Trace 账本": "class Trace" in _read("app/agents/base.py"),
        "子智能体经契约/规则层取数": all(
            ("contracts" in _read(f"app/agents/{a}") or "offline_nlp" in _read(f"app/agents/{a}"))
            for a in AGENTS if a != "loader_agent.py")
            # 2026-12-19 第二次细化：解析移进受限子进程后，loader 经 sandbox 契约层取数，
            # 真正的 docparse 注册表调用发生在 sandbox_worker.py 里。对旧代码仍认 docparse，
            # 因此首次审计 7.25 基线可复算、维度/权重/锚点/其余判定一律不变。
            and ("docparse" in _read("app/agents/loader_agent.py")
                 or ("sandbox" in _read("app/agents/loader_agent.py")
                     and "docparse" in _read("app/sandbox_worker.py"))),
    }
    ok = sum(checks.values())
    detail = "；".join(f"{k}={'✓' if v else '✗'}" for k, v in checks.items())
    return (2 if ok == len(checks) else (1 if ok >= 3 else 0)), detail


def probe_evaluation(_d):
    grader = _read("app/agents/grader_agent.py")
    off = _read("app/offline_nlp.py")
    con = _read("app/contracts.py")
    checks = {
        "客观题只认规则": 'g["verdict"], g["score"] = rule["verdict"], rule["score"]' in grader,
        "错因分类": "error_type" in off and "error_type" in con,
        "要点缺失明细": ("还缺这些要点" in off) and ("missed" in off or "missing" in off),
        "下一步提示": "next_hint" in off and "next_hint" in con,
        "原文引证": "quote" in off and "validate_grade" in con,
    }
    ok = sum(checks.values())
    detail = "；".join(f"{k}={'✓' if v else '✗'}" for k, v in checks.items())
    return (2 if ok == len(checks) else (1 if ok >= 2 else 0)), detail


def probe_stability(_d):
    llm = _read("app/llm.py")
    dp = _read("app/docparse.py")
    agents_txt = "".join(_read(f"app/agents/{a}") for a in AGENTS if a != "planner_agent.py")
    con = _read("app/contracts.py")
    checks = {
        "模型失败 60s 熔断": "_down_until = time.time() + 60" in llm,
        "TCP 探活不谎报在线": "def probe(" in llm and "create_connection" in llm,
        "失败降级且标 degraded": agents_txt.count("degraded") >= 4 and "LLMUnavailable" in agents_txt,
        "输入/输出契约校验": "def validate_kp" in con and "def validate_question" in con and "def validate_grade" in con,
        "上传超限+OCR 预算+错误码": "MAX_BYTES = 25" in dp and "OCR_BUDGET" in dp and "UNSUPPORTED_FILE" in dp and "FILE_TOO_LARGE" in dp,
    }
    ok = sum(checks.values())
    detail = "；".join(f"{k}={'✓' if v else '✗'}" for k, v in checks.items())
    return (2 if ok == len(checks) else (1 if ok >= 3 else 0)), detail


def probe_extensibility(_d):
    dp = _read("app/docparse.py")
    has_supported = "SUPPORTED" in dp and "SUPPORTED.get" in dp and ".pdf" in dp and ".docx" in dp
    has_registry = any(t in dp for t in ("HANDLERS = {", "PARSERS = {", "REGISTRY = {"))
    agents_modular = all(_exists(f"app/agents/{a}") for a in AGENTS)
    detail = f"格式表 SUPPORTED={'✓' if has_supported else '✗'}；按类型处理器注册表={'✓' if has_registry else '✗（if/elif 链）'}；子智能体模块化={'✓' if agents_modular else '✗'}"
    if has_supported and has_registry and agents_modular:
        return 2, detail
    if has_supported and agents_modular:
        return 1, detail
    return 0, detail


def probe_auditability(_d):
    base = _read("app/agents/base.py")
    store = _read("app/store.py")
    server = _read("app/server.py")
    ui = _read("app/static/index.html")
    trace_ok = all(k in base for k in ('"agent"', '"action"', '"degraded"', '"ms"'))
    persisted = "def add_run" in store and "json.dumps(steps" in store
    api_ok = "/api/runs" in server and "/api/runs/{rid}" in server
    ui_ok = "运行追踪" in ui
    git_ok = _exists(".git") or os.path.exists(os.path.join(os.path.dirname(D), ".git"))
    ci_ok = _exists(".github/workflows")
    detail = (f"分步 trace={'✓' if trace_ok else '✗'}；落库 runs={'✓' if persisted else '✗'}；"
              f"查询 API={'✓' if api_ok else '✗'}；工作台面板={'✓' if ui_ok else '✗'}；"
              f"git={'✓' if git_ok else '✗'}；CI={'✓' if ci_ok else '✗'}")
    if trace_ok and persisted and api_ok and (git_ok or ci_ok):
        return 2, detail
    if trace_ok and persisted:
        return 1, detail
    return 0, detail


def probe_reliability(_d):
    golden = (_exists("evals/grading_golden_set.json") or _exists("golden_set.json")
              or _exists("evals/golden_set.json"))
    kappa_script = False
    for root, _dirs, files in os.walk(D):
        if any(seg in root for seg in ("__pycache__", "data", ".git")):
            continue
        for fn in files:
            if fn.endswith(".py"):
                txt = open(os.path.join(root, fn), encoding="utf-8", errors="ignore").read().lower()
                if "cohen" in txt or "kappa" in txt or "gwet" in txt:
                    kappa_script = True
    result, passed = None, False
    rpath = os.path.join(D, "evals", "grading_calibration.json")
    if os.path.exists(rpath):
        try:
            result = json.load(open(rpath, encoding="utf-8"))
            passed = bool(result.get("pass") and int(result.get("n", 0)) >= 30
                          and (result.get("worst_kappa") or 0) >= 0.75)
        except Exception:
            result = None
    if passed:
        h = result.get("holdout") or {}
        detail = (f"Golden Set N={result.get('n')}；κ={result.get('worst_kappa'):.4f}；门禁 通过"
                  + (f"；留出集 N={h.get('n')} κ={h.get('kappa'):.4f}" if h.get("kappa") is not None else ""))
        return 2, detail
    if golden or kappa_script:
        detail = ("有校准资产但未跑或未过门禁："
                  + (f"κ={result.get('worst_kappa')}" if result else "无 calibration 结果文件"))
        return 1, detail
    return 0, "Golden Set=✗；κ 校准脚本=✗；仅有单元测试（确定性行为测试≠信度校准）"


def main():
    print(f"被测目录: {os.path.abspath(D)}\n")
    print(f"{'维度':<14}{'权重':<7}{'档':<4}{'语义':<6}证据")
    print("-" * 100)
    rows, total = [], 0.0
    for dim in DIMENSIONS:
        level, ev = globals()[f"probe_{dim['key']}"](D)
        w = dim["weight"]
        weighted = level / 2 * 10 * w
        total += weighted
        sem = ("待发展", "达标", "优秀")[level]
        print(f"{dim['name']:<14}{w:<7.2f}{level:<4}{sem:<6}{ev}")
        rows.append((dim["key"], dim["name"], level, w, weighted))
    print("-" * 100)
    print(f"加权总分: {total:.2f}/10")
    zero = [n for _, n, l, _, _ in rows if l == 0]
    one = [n for _, n, l, _, _ in rows if l == 1]
    gate = "FAIL" if zero else ("WARN" if one else "PASS")
    print(f"自洽门控: {gate}  " + (f"0 档: {zero}；1 档: {one}" if zero or one else "六维全 2"))


if __name__ == "__main__":
    main()
