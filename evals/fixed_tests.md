# 固定测试与基线对比（课程「三、测试与应用验证」）

> 本文件由 `python evals/baseline_compare.py` 实测生成，数字不手抄、不含预填值；原始记录在 `evals/fixed_cases.json` 与 `evals/baseline_report.json`。

## 一、4 例固定测试

| # | 类别 | 输入 | 预期 | 判定方法 | 实际结果 | 证据 |
|---|---|---|---|---|---|---|
| T1 | 正常任务 | 固定 5 句学习资料 → POST /api/taskflow/tasks + /tasks/{id}/run | 受理→规划→执行→审核 pass→交付；产出知识点与题，事件链齐全 | auditor.review 逐字核对引文 + taskflow_events 状态序列 | status=delivered，审核 pass，6 个知识点 / 12 道题，事件链 create→plan→execute→submit→pass，1 轮（原始值见 `fixed_cases.json`） | tests/test_taskflow.py::test_run_reaches_delivered_with_full_event_chain; tests/test_pipeline.py::test_http_smoke; taskflow_events 表（from/to/action/actor/note/detail） |
| T2 | 边界或无效输入 | ① bad.exe（不支持类型）② 空文本 ③ 超过 25MB 的文本 | UNSUPPORTED_FILE / EMPTY_FILE / FILE_TOO_LARGE；不建资料，超限类不起子进程 | HTTP 状态码 + error_code + sandbox_jobs 留痕 | bad.exe→UNSUPPORTED_FILE(400)；empty.txt→EMPTY_FILE(400)；huge.txt→FILE_TOO_LARGE(413)；三例均在 sandbox_jobs 留 error 痕（原始值见 `fixed_cases.json`） | tests/test_docparse.py::test_unsupported_empty_and_corrupt; tests/test_docparse.py::test_too_large; tests/test_sandbox.py::test_oversize_file_rejected_before_spawn; tests/test_sandbox.py::test_unsupported_file_error_code_survives_sandbox |
| T3 | 故障与协作异常 | ① 模型桥不可用 ② 审核层持续给软问题至返工上限 ③ 审核层判硬违规（伪造引文） | ① 降级并标 degraded ② RETRY_EXHAUSTED 转人工 ③ fail → takeover | runs.degraded / origin / taskflow_events 的 actor 与动作链 | 模型桥 HTTPError: HTTP Error 502: Bad Gateway → degraded=True；返工达上限→create→plan→execute→submit→rework→submit→rework→submit→reject→takeover（exception，接管=True）；审核层硬违规→create→plan→execute→submit→reject→takeover（exception，接管=True）（原始值见 `fixed_cases.json`） | tests/test_pipeline.py::test_llm_down_falls_back; tests/test_taskflow.py::test_rework_cap_is_two_then_takeover; tests/test_taskflow.py::test_hard_violation_ends_in_takeover |
| T4 | 隔离与安全 | 越界读 ../secret.txt、外部命令、联网、睡 30s 限 1.5s、超内存申请 | PATH_BLOCKED / COMMAND_BLOCKED / NETWORK_BLOCKED / SANDBOX_TIMEOUT / RESOURCE_EXCEEDED，作业目录清理 | sandbox_jobs.code + killed + 退出码 + 反向对照（作业目录内仍可读） | 越界文件访问→PATH_BLOCKED；禁止命令→COMMAND_BLOCKED；禁止联网→NETWORK_BLOCKED；超时被终止→SANDBOX_TIMEOUT(killed, 1519.2ms)；资源超限被终止→RESOURCE_EXCEEDED；cleaned 全为 true（原始值见 `fixed_cases.json`） | tests/test_sandbox.py 21 项（隔离三测三小项全覆盖）; tests/test_sandbox.py::test_read_inside_job_dir_still_allowed（反向对照）; tests/test_sandbox.py::test_limits_are_per_job_and_do_not_leak |

- 隔离测试三小项（课程点名必含）：越界文件访问被阻断 = T4 第 1 例；禁止命令或网络操作被阻断 = T4 第 2、3 例；超时或资源超限时任务被终止 = T4 第 4、5 例。
- 课程点名的两个案例：`tests/test_taskflow.py::test_review_rework_review_loop`（审核—返工—再次审核，事件里 2 次 submit + 1 次 rework）；`test_abort_marks_human_takeover` 与 `test_hard_violation_ends_in_takeover`（主动停止 / 人工接管）。
- 事件链按时间正序展示；`killed` 字段特指墙钟超时强杀，资源超限由系统限额终止（`status=resource`），两者都是「任务被终止」。

## 二、与脚本基线的公平对比

| 指标 | A 单次脚本直出 | B 多级系统 | 说明 |
|---|---|---|---|
| 成功率 (%) | 100.0 | 100.0 | 产出合法题目且（B 臂）审核通过并交付 |
| 质量·题目合法率 (%) | 100.0 | 100.0 | validate_question |
| 质量·引文逐字通过率 (%) | 100.0 | 100.0 | quote_in_source |
| 质量·审核通过率 (%) | 100.0 | 100.0 | 同一个 auditor.review |
| 质量·合成分 | 100.0 | 100.0 | 三项等权（自定义口径） |
| 耗时 (ms，均值) | 0.34 | 225.89 | 墙钟，流程本身 |
| 调用次数（底层，均值） | 19 | 19 | 拆解 1 + 每知识点出题 + 每题校验 |
| 治理层额外动作（均值） | 0 | 5 | 状态机事件数 |
| 模型调用次数 | 0 | 0 | 两臂均为离线规则 |
| 费用 (¥) | 0 | 0 | 费用 = 模型调用次数 × 平均 token/次 × 单价；本次模型调用 0 次 |

公平性口径：同一份固定 5 句学习资料（见 fixed_input）；同一个 auditor.review（8 检查项）+ 同一 validate_question / quote_in_source；同一台机器、同一进程、同一 Python 解释器；各跑 3 次取均值。

### 收益与成本（如实说明）

- 收益：B 臂产物必须过审核层逐字引文核验才进交付，A 臂无此闸门
- 收益：B 臂有状态机、返工 ≤2、批准指纹与人工接管，异常有去向；A 臂一次直出无留痕
- 收益：B 臂解析走受限子进程（凭据/路径/命令/网络/资源隔离），A 臂不经沙箱
- 成本：治理层多 5 个动作，多 225.55 ms；多出的动作是状态机事件与审核检查项；多出的耗时主要是闭环调度与审核，不含文件解析沙箱（本闭环为旁路执行，不写资料库）。

## 三、扰动测试（给质量指标提供区分度）

正常输入下两臂产物同源，质量同为 100%（天花板），评测器没有区分度；因此注入同一种缺陷：第 1 题引文替换为原文中不存在的句子（这句话书上根本没有，是注入的伪造引文。），用同一个 `auditor.review` 判定。

| 臂 | 是否被拦 | 带缺陷交付 | 评测器结论 | 缺陷拦截率 | 治理动作 |
|---|---|---|---|---|---|
| A 脚本直出 | 否 | 是 | `fail` | 0% | 0 |
| B 多级系统 | 是 | 否 | `fail` → exception / 人工接管 | 100% | 6 |

B 臂事件链：`create → plan → execute → submit → reject → takeover`。两臂注入的是同一种缺陷、用同一个评测器；差异只来自治理层闸门。

### 诚实标注

- 脚本基线与系统底层出题器同源（都是 app/offline_nlp.py），因此对比的是「L1 状态机 + L2.5 审核层 + 沙箱治理层带来的收益与成本」，不是不同模型之间的优劣。
- 调用次数口径：1 次拆解 + 每知识点 1 次出题 + 每题 1 次合法性校验（两臂一致）；治理层额外动作单列，不与底层调用次数混算。
- 天花板效应：正常输入下两臂质量指标全部 100%，该口径无区分度，不能据此宣称「质量优于基线」；故补扰动测试（注入伪造引文）量化治理层的拦截能力。
- 本脚本为自评，不是第三方评测；数字可复跑复算，最终以老师/助教复核为准。
