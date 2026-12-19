"""命令行入口：离线演示 或 启动网页工作台。

    python run_cli.py demo                 # 离线规则跑通 资料→知识点→出题→批改→规划
    python run_cli.py demo --llm auto      # 有模型时走模型，没有自动降级
    python run_cli.py file 讲义.pdf        # 直接吃 PDF/Word/PPTX/Excel/图片：解析→知识点→出题
    python run_cli.py serve --port 8765    # 启动网页工作台
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.contracts import AgentError  # noqa: E402
from app.llm import LLMClient  # noqa: E402
from app.orchestrator import MultiLevelAgent  # noqa: E402

SAMPLE = """在 Python 中，函数是组织好的、可以重复使用的一段代码。
print 负责把内容显示到屏幕上，它不会改变变量的值。
return 负责把计算结果交回给调用函数的地方，并立刻结束当前函数的执行。
如果函数里没有执行 return 语句，这个函数会返回 None。
变量是给数据起的名字，赋值语句用等号把右边的值存进左边的变量。
列表是一种可以按顺序存放多个元素的数据结构，用方括号表示。
字典用键值对保存数据，通过键可以快速找到对应的值。
循环用于重复执行一段代码，for 循环适合遍历列表或字典。
条件语句根据判断结果选择执行哪一段代码，if 后面跟判断条件。"""


def demo(mode: str) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    db = Path(__file__).resolve().parent / "data" / f"demo-{mode}.db"
    if db.exists():
        db.unlink()
    agent = MultiLevelAgent(db, LLMClient(mode))
    print(f"== 模型模式：{mode}（在线={agent.llm.online}）==")
    res = agent.ingest(SAMPLE, "Python 基础：函数与返回值")
    mid = res["material"]["id"]
    print(f"\n【① 资料拆解】{len(res['knowledge_points'])} 个知识点")
    for kp in res["knowledge_points"]:
        print(f"  {kp['idx'] + 1}. {kp['title']}（难度{kp['difficulty']}）— {kp['statement'][:42]}")
    print(f"\n【② 出题】{len(res['questions'])} 道题")
    for q in res["questions"][:6]:
        print(f"  [{q['type']}] {q['stem'][:60]}  options={q['options']}")
    q1 = res["questions"][0]
    # 故意答对第一题、答错第二题，展示批改与规划
    for q, ans in ((res["questions"][0], "print"), (res["questions"][1], "我乱写的")):
        out = agent.submit_answer(q["id"], ans)
        g = out["grade"]
        print(f"\n【③ 批改】{q['stem'][:34]}… 作答={ans!r} → {g['verdict']}（{g['score']}）"
              f"\n   反馈：{g['feedback'][:80]}\n   提示：{g['next_hint']}")
    plan = agent.plan(mid)["steps"]
    print("\n【④ 学习规划】")
    for s in plan[:5]:
        print(f"  {s['order']}. {s['title']} — {s['priority']} → {s['action']}")
    ex = agent.explain(res["knowledge_points"][0]["id"])
    print(f"\n【⑤ 讲解】{ex['title']}\n{ex['explanation'][:160]}")
    print(f"\n【追踪】run={res['run']['id']} mode={res['run']['mode']} degraded={res['run']['degraded']}")
    for st in res["run"]["steps"]:
        print(f"  - {st['agent']} / {st['action']} / {st['status']} / {st['ms']}ms / {st['note']}")
    print(json.dumps({"material_id": mid}, ensure_ascii=False))
    return 0


def file_ingest(path: str, mode: str, auto_questions: bool) -> int:
    """把一个文件（PDF/Word/PPTX/Excel/图片/文本）喂给多级智能体。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    src = Path(path)
    if not src.is_file():
        print(f"找不到文件：{path}", file=sys.stderr)
        return 1
    db = Path(__file__).resolve().parent / "data" / f"file-{mode}.db"
    agent = MultiLevelAgent(db, LLMClient(mode))
    res = agent.ingest_file(src.name, src.read_bytes(), auto_questions=auto_questions)
    mat = res["material"]
    s = mat.get("source") or {}
    print(f"【⓪ 文档解析】{s.get('label')}「{s.get('filename')}」→ {s.get('summary')}")
    for n in s.get("notes") or []:
        print(f"   提示：{n}")
    print(f"【① 资料拆解】{len(res['knowledge_points'])} 个知识点")
    for kp in res["knowledge_points"]:
        print(f"  {kp['idx'] + 1}. {kp['title']}（难度{kp['difficulty']}）— {kp['statement'][:42]}")
    print(f"【② 出题】{len(res['questions'])} 道题")
    print(f"【追踪】run={res['run']['id']} kind={res['run']['kind']} mode={res['run']['mode']} degraded={res['run']['degraded']}")
    for st in res["run"]["steps"]:
        print(f"  - {st['agent']} / {st['action']} / {st['status']} / {st['ms']}ms / {st['note']}")
    print(json.dumps({"material_id": mat["id"]}, ensure_ascii=False))
    return 0


def serve(host: str, port: int) -> int:
    import uvicorn
    uvicorn.run("app.server:app", host=host, port=port, log_level="info")
    return 0


def evolve(action: str, version: int | None, as_json: bool, base_dir: str | None) -> int:
    """自我迭代：status 看状态 / cycle 跑一轮 / rollback 回滚到旧版本。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from app.evolution.engine import EvolutionEngine
    from app.evolution.policy import PolicyError
    eng = EvolutionEngine(base_dir=base_dir)
    try:
        if action == "status":
            out = eng.status()
        elif action == "cycle":
            out = eng.run_cycle()
        elif action == "rollback":
            if version is None:
                print("rollback 需要 --version N", file=sys.stderr)
                return 2
            out = eng.rollback(version)
        else:
            print(f"未知动作：{action}", file=sys.stderr)
            return 2
    except PolicyError as exc:
        print(f"策略错误：{exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if action == "status":
        print(f"策略版本：v{out['version']}（历史版本 {out['versions']}）")
        print(f"策略：{json.dumps(out['policy'], ensure_ascii=False)}")
        print(f"奖励记录：{out['episodes']} 条，平均奖励 {out['avg_reward']}，等级分布 {out['grades']}")
        print(f"教训：共 {out['lessons']['total']} 条，待处理 {out['lessons']['open']} 条")
        for l in out["lessons"]["items"][:8]:
            print(f"  - [{l['status']}] {l['key']} ×{l['count']}：{l['suggestion']}")
        if out.get("last_cycle"):
            print(f"上一轮：{out['last_cycle']}")
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="多级学习智能体")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="离线跑一遍完整流程")
    d.add_argument("--llm", choices=("offline", "auto", "http"), default="offline")
    f = sub.add_parser("file", help="上传一个文件（PDF/Word/PPTX/Excel/图片/文本）跑完整流程")
    f.add_argument("path", help="文件路径")
    f.add_argument("--llm", choices=("offline", "auto", "http"), default="offline")
    f.add_argument("--no-questions", action="store_true", help="只拆知识点，不出题")
    s = sub.add_parser("serve", help="启动网页工作台")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    e = sub.add_parser("evolve", help="自我迭代：status / cycle / rollback")
    e.add_argument("action", choices=("status", "cycle", "rollback"))
    e.add_argument("--version", type=int, default=None)
    e.add_argument("--dir", dest="base_dir", default=None, help="状态目录（默认 data/evolution）")
    e.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        if args.cmd == "demo":
            return demo(args.llm)
        if args.cmd == "file":
            return file_ingest(args.path, args.llm, not args.no_questions)
        if args.cmd == "evolve":
            return evolve(args.action, args.version, args.json, args.base_dir)
        return serve(args.host, args.port)
    except AgentError as exc:
        print(f"错误[{exc.code}]：{exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
