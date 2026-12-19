"""Linux CI 专用：验证沙箱 POSIX 分支（rlimit / preexec 进程组）的探针语义。

背景：隔离三测与 `evals/baseline_compare.py` 的 T4 探针原先只在 Windows Job Object
下跑过。本脚本在 POSIX 上用同一组探针复跑，逐条断言错误码、终止与清理行为，
并检查 rlimit 专属证据（RLIMIT_CPU / RLIMIT_AS 确实生效），把结果写成 JSON 留证。

用法：python evals/sandbox_posix_check.py
退出码 0 = 全部通过；1 = 有断言不符（会打印差异明细）；Windows 上打印 SKIP 并退出 0。
报告路径：evals/sandbox_posix_report.json（由 CI 生成，不纳入版本库）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app import sandbox  # noqa: E402
from app.store import Store  # noqa: E402

# 与 evals/baseline_compare.py 的 T4 同款探针，期望值与 Windows 实测一致
SPECS = [
    ("越界文件访问", {"probe": "proxy_read", "arg": {"path": "../secret.txt"}},
     {}, "blocked", "PATH_BLOCKED"),
    ("禁止命令", {"probe": "cmd_system", "arg": {"command": "echo hi"}},
     {}, "blocked", "COMMAND_BLOCKED"),
    ("禁止联网", {"probe": "net_connect", "arg": {"host": "1.1.1.1", "port": 80}},
     {}, "blocked", "NETWORK_BLOCKED"),
    ("墙钟超时强杀", {"probe": "sleep", "arg": {"seconds": 30}},
     {"timeout_s": 1.5}, "timeout", "SANDBOX_TIMEOUT"),
    ("内存超限终止", {"probe": "memory", "arg": {"chunk_mb": 16}},
     {"memory_mb": 128, "timeout_s": 20},
     ("resource", "killed"), ("RESOURCE_EXCEEDED", "SANDBOX_KILLED")),
]


def _one(sb: sandbox.Sandbox, store: Store, spec: dict, extra: dict) -> dict:
    job = sb.run(kind="probe", store=store, **spec, **extra)
    return {k: job.get(k) for k in
            ("id", "status", "code", "killed", "cleaned", "duration_ms", "exit_code",
             "platform", "limits", "message", "stderr")}


def _check(report: dict) -> list[str]:
    """返回不符合期望的条目（空列表 = 全过）。"""
    bad: list[str] = []
    for row in report["probes"]:
        exp_s, exp_c = row["expected"]["status"], row["expected"]["code"]
        got_s, got_c = row["actual"]["status"], row["actual"]["code"]
        # 期望可以是集合：跨平台下「被系统限额终止」有 resource / killed 两种等价形态
        ok_s = got_s in exp_s
        ok_c = got_c in exp_c
        if not ok_s or not ok_c:
            bad.append(f"{row['case']}: 期望 {exp_s}/{exp_c}，实际 {got_s}/{got_c}"
                       f"（{row['actual']['message'] or row['actual']['stderr'] or ''}）")
        if not row["actual"]["cleaned"]:
            bad.append(f"{row['case']}: 作业目录未清理")
        if row["actual"]["platform"] != "posix-rlimit":
            bad.append(f"{row['case']}: platform 不是 posix-rlimit")
    r = report["rlimit"]
    if not r["cpu_limit_enforced"]:
        bad.append(f"RLIMIT_CPU 未见生效证据：{r['cpu_job']}")
    if not r["memory_limit_enforced"]:
        bad.append(f"RLIMIT_AS 未见生效证据：{r['memory_job']}")
    if not report["parse"]["ok"]:
        bad.append(f"rlimit 下解析探针失败：{report['parse']}")
    if report["credentials"]["leaked"]:
        bad.append("子进程继承了非白名单凭据变量")
    if report["timeout"]["killed"] is not True:
        bad.append("墙钟超时未标记 killed（os.killpg 进程组强杀未验证）")
    return bad


def run() -> dict:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        sb = sandbox.Sandbox(root=tmp / "sbx")
        store = Store(tmp / "jobs.db")
        (tmp / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")

        report: dict = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "os_name": os.name,
            "platform": "posix-rlimit" if not sandbox.IS_WIN else "windows-job-object",
            "python": sys.version.split()[0],
            "status": sandbox.status(store)["platform"],
            "limits": dict(sb.limits),
            "notes": [
                "内存超限探针接受 resource/RESOURCE_EXCEEDED 与 killed/SANDBOX_KILLED 两种等价形态："
                "前者是 worker 捕获 MemoryError 写出的结论，后者是 RLIMIT_AS 直接终止进程，"
                "两者都属于「被系统限额终止」，不因此放宽拦截结论。",
                "报告由 Linux CI 生成；本机 Windows 走 Job Object 分支，脚本打印 SKIP。",
            ],
            "probes": [],
        }

        for case, spec, extra, exp_s, exp_c in SPECS:
            a = _one(sb, store, spec, extra)
            report["probes"].append({"case": case, "input": spec, "limits": extra,
                                     "expected": {"status": [exp_s] if isinstance(exp_s, str) else list(exp_s),
                                                  "code": [exp_c] if isinstance(exp_c, str) else list(exp_c)},
                                     "actual": a})
            print(f"  {case}: {a['status']}/{a['code']} killed={a['killed']} "
                  f"cleaned={a['cleaned']} {a['duration_ms']}ms exit={a['exit_code']}")

        # POSIX 专属：RLIMIT_CPU=1s 下跑忙循环，应在 1 秒量级被 SIGXCPU 终止，
        # 而不是耗到 120s 墙钟上限；这证明 preexec_fn 设的 rlimit 真的生效。
        cpu_job = sb.run(kind="probe", store=store, probe="cpu", arg={"seconds": 30},
                         cpu_s=1.0, timeout_s=20)
        report["rlimit"] = {
            "cpu_job": {k: cpu_job.get(k) for k in
                        ("status", "code", "duration_ms", "exit_code", "killed", "cleaned", "message")},
            # 无结果文件 → status=killed / SANDBOX_KILLED，且远快于 120s 默认墙钟
            "cpu_limit_enforced": cpu_job["status"] in ("killed", "resource", "timeout")
                                  and cpu_job["duration_ms"] < 15000,
            "memory_job": report["probes"][4]["actual"],
            "memory_limit_enforced": report["probes"][4]["actual"]["status"] in
                                     ("resource", "killed", "timeout"),
        }
        print(f"  RLIMIT_CPU: {cpu_job['status']}/{cpu_job['code']} "
              f"{cpu_job['duration_ms']}ms exit={cpu_job['exit_code']}")

        # rlimit 下真实解析仍能跑通（验证 1536MB RLIMIT_AS 不至于把解析器掐死）
        pj = sb.run(kind="parse", store=store, filename="note.txt",
                    data="函数是组织好的、可以重复使用的一段代码。\n"
                         "print 负责把内容显示到屏幕上。\n"
                         "return 负责把计算结果交回调用处。\n".encode("utf-8"))
        report["parse"] = {"ok": pj["status"] == "ok", "status": pj["status"],
                           "code": pj.get("code"), "chars": (pj.get("result") or {}).get("chars"),
                           "duration_ms": pj["duration_ms"], "platform": pj["platform"]}
        print(f"  parse under rlimit: {pj['status']}/{pj.get('code')} "
              f"chars={report['parse']['chars']}")

        # 凭据隔离：父进程塞一个假 Key，子进程环境里不该出现
        os.environ["MULTIAGENT_LLM_KEY"] = "sk-posix-probe-placeholder"
        ej = sb.run(kind="probe", store=store, probe="env",
                    arg={"keys": ["MULTIAGENT_LLM_KEY", "OPENAI_API_KEY"]})
        present = ((ej.get("result") or {}).get("present") or [])
        report["credentials"] = {"leaked": bool(present), "present": present}
        print(f"  credentials leaked: {present}")
        os.environ.pop("MULTIAGENT_LLM_KEY", None)

        report["timeout"] = {k: report["probes"][3]["actual"][k] for k in ("killed", "cleaned", "exit_code")}
        report["jobs_in_db"] = store.sandbox_stats()["jobs_total"]
        report["checks_failed"] = _check(report)
    report["result"] = "PASS" if not report["checks_failed"] else "FAIL"
    return report


def main() -> int:
    if sandbox.IS_WIN:
        print("SKIP: 当前是 Windows（Job Object 分支），POSIX rlimit 校验只在 Linux/macOS CI 上跑。")
        return 0
    print("沙箱 POSIX 分支探针校验：")
    r = run()
    (EVALS / "sandbox_posix_report.json").write_text(
        json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    if r["checks_failed"]:
        print("FAIL 明细：")
        for x in r["checks_failed"]:
            print("  -", x)
    print(f"结果：{r['result']}（{len(r['probes'])} 个探针 + rlimit 专属证据 + 解析 + 凭据隔离）")
    print("已写：evals/sandbox_posix_report.json")
    return 0 if r["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
