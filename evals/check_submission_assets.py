"""提交资产自检：证据快照 sha256 一致 + 单一项目文档附录完整。

用法：python evals/check_submission_assets.py
CI 的 submission-doc job 在干净环境复跑 build_submission_doc.py 后调用本脚本，
断言「全部 Skills 完整提示词及 Tools 源码」在唯一项目文档里确实全文收录。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EV = ROOT / "evals" / "evolution_evidence"
DOC = ROOT / "项目文档.md"


def main() -> int:
    evidence_only = "--evidence-only" in sys.argv[1:]
    errors: list[str] = []

    manifest_path = EV / "evidence_manifest.json"
    if not manifest_path.is_file():
        errors.append("缺 evidence_manifest.json")
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for f in manifest.get("files", []):
            p = EV / f["name"]
            if not p.is_file():
                errors.append(f"证据缺失：{f['name']}")
                continue
            got = hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]
            if got != f["sha256_16"]:
                errors.append(f"证据 sha256 不符：{f['name']} {got} != {f['sha256_16']}")
        print(f"evidence files: {len(manifest.get('files', []))}")

    if evidence_only:
        print("evidence-only: 跳过文档附录检查（干净环境复跑前文档可能尚未重建）")
    elif not DOC.is_file():
        errors.append("缺 项目文档.md")
    else:
        text = DOC.read_text(encoding="utf-8")
        # 附录 A 的 SKILL.md 自身也含「## 一、」类标题，故按八个具体标题断言，不数正则命中
        required = [
            "## 一、项目说明与个人贡献", "## 二、Skills 完整提示词及 Tools 源码",
            "## 三、安装、启动、运行与清理", "## 四、架构图、任务时序图、角色权限及 SOP",
            "## 五、Sandbox 配置与测试证据", "## 六、测试、指标及基线对比",
            "## 七、完整任务日志", "## 八、进化报告（选做）",
        ]
        missing = [s for s in required if s not in text]
        skills = re.findall(r"^### A\.\d+ ", text, re.M)
        tools = re.findall(r"^### B\.\d+ ", text, re.M)
        fences = sum(1 for x in text.splitlines() if x.startswith("`" * 4))
        print(f"sections={len(required)-len(missing)}/8 skills={len(skills)} tools={len(tools)} 4fences={fences}")
        if missing:
            errors.append("八项清单章节缺失：" + ", ".join(missing))
        if len(skills) != 3:
            errors.append(f"附录 A 应有 3 份 Skills 全文，实为 {len(skills)}")
        if len(tools) < 35:
            errors.append(f"附录 B 应有 ≥35 个源码文件全文，实为 {len(tools)}")
        if fences % 2:
            errors.append("四反引号代码块未配对")
        if "⏳" in text:
            errors.append("文档仍有 ⏳ 未完成占位")

    if errors:
        for e in errors:
            print("FAIL:", e)
        return 1
    print("submission assets: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
