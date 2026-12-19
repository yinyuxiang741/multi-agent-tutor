"""汇总干净环境实测证据，生成 evals/clean_env_evidence/clean_env_report.json。

用法：python evals/collect_clean_env_evidence.py
只读同目录下的原始日志 / HTTP 响应，全部数字由文件实时解析，不手抄、不预填。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "evals" / "clean_env_evidence"


def _text(name: str) -> str:
    p = OUT / name
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def _json(name: str):
    p = OUT / name
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def main() -> int:
    pip_log = _text("pip_install.log")
    first_log = _text("pip_install_first_attempt.log")
    unit = _text("unit_stdout.txt")
    demo = _text("demo_stdout.txt")
    freeze = _text("pip_freeze.txt")
    health = _json("health.json")
    detail = _json("task_detail.json")
    evo = _json("evolution_status.json")
    ver = _text("python_version.txt").splitlines()

    ran = re.search(r"Ran (\d+) tests", unit)
    skipped = re.search(r"skipped=(\d+)", unit)
    demo_run = re.search(r"【追踪】run=(\S+)", demo)
    trace_steps = re.findall(r"^  - (\S+) / ", demo, re.M)
    task = detail.get("task") or {}
    events = detail.get("events") or []

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "environment": {
            "python": ver[0] if ver else "",
            "platform": ver[1] if len(ver) > 1 else "",
            "venv": "全新 venv（不复用 managed venv），仓库副本排除 data/ 与 .git",
            "port": 8799,
        },
        "install": {
            "first_attempt_failed": "No matching distribution found" in first_log,
            "first_attempt_error": next((x for x in first_log.splitlines()
                                         if "No matching distribution found" in x), ""),
            "fix": "requirements.txt 用 PEP 508 标记把 OCR 可选依赖限定为 python_version < 3.13",
            "second_attempt_ok": "Successfully installed" in pip_log,
            "packages": len([x for x in freeze.splitlines() if "==" in x]),
        },
        "demo": {"run_id": demo_run.group(1) if demo_run else "",
                 "trace_steps": trace_steps,
                 "trace_count": len(trace_steps)},
        "tests": {"ran": int(ran.group(1)) if ran else None,
                  "skipped": int(skipped.group(1)) if skipped else 0,
                  "ok": "OK" in unit},
        "serve": {"health": health.get("status"), "llm_mode": (health.get("llm") or {}).get("mode"),
                  "llm_online": (health.get("llm") or {}).get("online")},
        "task": {
            "id": task.get("id"), "status": task.get("status"), "retry": task.get("retry"),
            "evidence": task.get("evidence"), "approval_id": task.get("approval_id"),
            "content_hash_16": (task.get("content_hash") or "")[:16],
            "event_count": len(events),
            "actions": [(e.get("action"), e.get("from_status"), e.get("to_status"), e.get("actor"))
                        for e in events],
            "review": next(((e.get("detail") or {}).get("review")
                            for e in events if (e.get("detail") or {}).get("review")), None),
        },
        "evolution_status": {"version": evo.get("version"), "thresholds": evo.get("thresholds")},
        "errors": [
            "首次 pip install 因 rapidocr-onnxruntime>=1.3 在 Python 3.13 无可用版本而失败（已按 PEP 508 标记修复）",
            "OCR 为可选依赖，Python 3.13 环境跳过；docparse.py 延迟导入，读图时返回 OCR_UNAVAILABLE 降级",
            f"干净环境单测 skipped={int(skipped.group(1)) if skipped else 0}（OCR 真识别用例需要中文字体与 OCR 包）",
        ],
        "sources": sorted(p.name for p in OUT.iterdir() if p.is_file() and p.name != "clean_env_report.json"),
    }
    (OUT / "clean_env_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"install_ok={report['install']['second_attempt_ok']} "
          f"packages={report['install']['packages']} tests={report['tests']['ran']} "
          f"task={report['task']['id']} status={report['task']['status']} events={report['task']['event_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
