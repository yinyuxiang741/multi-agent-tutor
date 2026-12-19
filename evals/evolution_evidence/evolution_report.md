# 进化报告（提交清单第 8 项 · 选做）

> 取证时间 2026-12-19T16:41:10；来源 `data/evolution/`，全部数字由 `evals/evolution_evidence.py` 实时读出。

## 闭环与边界

运行反馈（`reward`）→ 自主反思（`reflect`）→ 候选生成（`policy` 白名单 3 参数）→ 隔离评测（`gate` + 独立 holdout）→ 晋级或拒绝（`engine`）→ 观察与回滚（`rollback`）。改进模块不得修改评分标准、测试答案、权限边界或审计日志；本次改的是 `grader.clause_equivalents` 与阈值候选，均属白名单。

## 两轮真实改进尝试

| 轮次 | 时间 | 触发（episode） | 候选动作 | Golden Set | 独立留出集 | 判定 | 版本 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-19T16:03:30 | dispute · ep_7313cb2ed023 | add_clause_equiv | 60 → 60（κ 1.0） | κ 0.8611，回退 0 题，pass=True | promoted | 2 |
| 2 | 2026-12-19T16:03:38 | dispute · ep_156ce2b023ec | tune | 60 → 58（κ 0.9656） | κ 0.8611，回退 0 题，pass=True | rejected | 不变 |

拒绝原因（取自 history.jsonl 的 `gate.reasons`）：
- 第 2 轮：Golden Set 回退 2 题：G-034, G-053；正确数下降：60 → 58

## 回滚演练与策略生效

共 2 次真实回滚调用：2 → 1（2026-12-19T16:03:51）；1 → 2（2026-12-19T16:03:52）。
同一道题 `q_cea09f415c`、同一作答「print 显示内容」在两个版本下走真实批改端点：版本 1 判 `wrong`（`answer_under_v1.json`），回到版本 2 判 `correct`（`answer_under_v2.json`），证明晋升的策略确实改变了业务行为，回滚可观察、可复原。

## 独立评测（holdout 接门禁）

`evals/grading_holdout.json`（N=15，κ=0.8611，门槛 0.75，当前判定 pass=True）已接入 `app/evolution/gate.py` 的 `evaluate_candidate` 作为第 5 条门槛：零回退、正确数不降、κ ≥ 0.75。候选生成与反思阶段不读取该文件（`tests/test_evolution_holdout.py` 有专项断言）。κ 口径与 `evals/calibrate_grading.py` 一致，不存在两把尺子。

## 证据文件

`evals/evolution_evidence/`：`round1_*` / `round2_*`（反馈、cycle、status 的 HTTP 响应）、`rollback_*`、`answer_under_v1.json` / `answer_under_v2.json`、`snapshot_{episodes,history,state,status}.json`、`evidence_manifest.json`（含每个文件的 sha256 前 16 位）。

## 诚实标注

- 两次改进尝试均通过真实 HTTP 端点触发，history 为只追加留痕；不是脚本模拟出来的「案例」。
- 课程要求「其中一次为候选被拒绝或退化后回滚」：本次取「候选被拒绝」，另补了回滚演练。
- 真题批改产生了一条错题记录（版本 1 判错、版本 2 连对推进复习阶段），属真实业务留痕，未清理。
- 留出集与 Golden Set 均为规则/AI 标注，非真人双评；本节结论为自评，最终以老师/助教复核为准。
