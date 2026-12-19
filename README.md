# 多级学习智能体（multi-agent-tutor）

输入一份学习资料（可直接插入 PDF / Word / PPTX / Excel / 图片，也可粘贴文字）→ 自动拆知识点 → 按知识点出「挖空题 + 定向题」→ 学生作答 → 批改 + 错因 + 提示 → 按掌握度排学习计划。
由 **1 个总控（L1）+ 11 个子智能体（L2）** 组成，每个子智能体只干一件事；文件解析跑在受限子进程沙箱里（`app/sandbox.py`，见第十一节）。

## 一、多级结构

```
L1 总控  app/orchestrator.py（MultiLevelAgent）
   │   拆任务、串流程、记运行账本、决定降级
   ├── ⓪ 文档解析子智能体   app/agents/loader_agent.py     文件 → 纯文字（PDF/Word/PPTX/Excel/图片OCR/文本）
   ├── ① 资料拆解子智能体   app/agents/material_agent.py   资料 → 知识点（带逐字原文引句）
   ├── ② 出题子智能体       app/agents/question_agent.py   知识点 → 1 挖空 + 1 定向（简答/选择/判断轮换）
   ├── ③ 批改子智能体       app/agents/grader_agent.py     作答 → 对错 / 错因 / 反馈 / 下一步
   ├── ④ 规划子智能体       app/agents/planner_agent.py    掌握度 → 先学什么后学什么
   └── ⑤ 讲解子智能体       app/agents/tutor_agent.py      单个知识点 → 大白话讲解
L3 工具与契约  contracts.py（校验/错误码）· offline_nlp.py（离线规则）· docparse.py（多格式解析/OCR）· llm.py（模型）· store.py（SQLite）
```

**硬约束（不靠自觉，靠代码）**
- 知识点引文必须逐字出现在原文（`quote_in_source`），模型编造依据会被拒收并降级；
- 挖空题必须有 `____`，答案必须能在该知识点原文里找到；选择题答案必须在选项里；
- 客观题（挖空/选择/判断）对错只认规则，模型只能改反馈措辞；
- 模型不可用 / 超时 / 返回不是 JSON → 自动降级到离线规则，运行记录里 `degraded=true` 并写明原因，不静默；
- 文件解析失败（类型不支持 / 空文件 / 加密 PDF / 抽不出文字）→ 带错误码直接报错，不会把空资料送进拆解。

### ⓪ 文档解析子智能体能读什么

| 类型 | 解析方式 | 说明 |
|---|---|---|
| PDF（.pdf） | pypdf 抽文本；**文字层乱码自动识别**（如抽出 `/A8 /BZ…`）或文本很少的页，用 PyMuPDF 渲染整页后 OCR；再把断行拼回整句 | 加密 PDF 需先解除密码；OCR 页数有上限（默认 15 页，`MULTIAGENT_OCR_PAGES` 可调）；扫描版会标注「OCR n 页」 |
| Word（.docx） | python-docx 读段落 + 表格（`单元格 \| 单元格`）；内嵌图片 OCR | 老式 `.doc` 不支持，请另存为 `.docx` |
| PPTX（.pptx） | python-pptx 逐页读文本框 / 表格 / 备注；无文字的页 OCR 图片 | 输出带「【第 n 页】」标记 |
| Excel（.xlsx/.xlsm） | openpyxl 逐工作表逐行读；表内图片 OCR | 输出带「【工作表：名称】」，每行 `列 \| 列` |
| 图片（png/jpg/webp/bmp/tif） | rapidocr_onnxruntime 本地 OCR | 离线模型，1–2 秒/张；识别结果可在文本框里改 |
| CSV/TSV、TXT、Markdown、HTML | 自动编码识别 + 分隔符嗅探 / 去标签 | HTML 会丢掉 script/style |

- 单文件上限 **25MB**，抽出的文字上限 **100 万字符**（1,000,000，`app/contracts.py` 的 `MAX_TEXT_CHARS`）；
- 文字层乱码/扫描版 PDF 单次最多 OCR **15 页**（约 1 分钟；环境变量 `MULTIAGENT_OCR_PAGES=30` 可调大，页数越多越慢），没识别的页会在提示里说明；
- 文档内嵌图片最多 OCR **8 张**（正文很短时更宽松，正文长时只挑 3 张），超出的会提示「未识别」；
- 工作台里插入文件后**先把文字填进文本框**，你可以改错字再点「拆解知识点并出题」，资料会记住来源（类型/文件名/解析摘要）。

## 二、怎么跑

```bash
# 1) 离线跑通全流程（不联网，规则兜底）
python run_cli.py demo

# 2) 有模型时自动用模型（默认连本机 11435 桥接，可改环境变量）
MULTIAGENT_LLM_MODE=auto python run_cli.py demo

# 3) 直接吃一个文件：解析 → 拆知识点 → 出题（PDF/Word/PPTX/Excel/图片/文本都行）
python run_cli.py file 讲义.pdf
python run_cli.py file 课件.pptx --no-questions

# 4) 启动网页工作台
python run_cli.py serve --port 8765
# 打开 http://127.0.0.1:8765 → 在输入区「插入文件」选择或拖入文件
```

环境变量：`MULTIAGENT_LLM_MODE=auto|http|offline`、`MULTIAGENT_LLM_URL`（默认 `http://127.0.0.1:11435/v1/chat/completions`）、`MULTIAGENT_LLM_MODEL`（默认 `auto`）、`MULTIAGENT_LLM_KEY`、`MULTIAGENT_LLM_TIMEOUT`（默认 25 秒）。

## 三、接口（工作台就用这些）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/health` | 服务与模型在线状态 |
| GET | `/api/materials` | 资料列表 |
| POST | `/api/materials` | `{title, text, auto_questions, source?}` → 拆解 + 出题（`source` 为插入文件时的来源信息，可省略） |
| POST | `/api/files/parse` | multipart `file` → 只解析不写库，返回 `{label, text, summary, notes, meta}` 供前端预览/修改 |
| POST | `/api/materials/upload` | multipart `file` + `title?` + `auto_questions?` → 一步完成 解析 + 拆解 + 出题 |
| GET | `/api/materials/{id}` | 资料详情（知识点+掌握度+题目+计划+最近运行） |
| POST | `/api/materials/{id}/questions` | 再出一组题（未做过的旧题会替换，做过的保留） |
| GET | `/api/materials/{id}/plan` | 学习计划 |
| POST | `/api/questions/{id}/answer` | `{answer}` → 批改 + 掌握度 + 下一步 |
| POST | `/api/kps/{id}/explain` | 讲解单个知识点 |
| GET | `/api/runs`、`/api/runs/{id}` | 运行追踪（每个子智能体的步骤、耗时、是否降级） |

## 四、测试

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```
**216 项**（原有 76 项，后续迭代逐个累加）：`test_pipeline.py` 17 项（离线抽取/引文校验、四类题型、批改、全流程、模型降级/幻觉拒收/合格输出采用、HTTP 冒烟）+ `test_docparse.py` 20 项（PDF/Word/PPTX/Excel/CSV/HTML/文本/图片 OCR、内嵌图片 OCR、不支持/空/损坏/超大文件报错、旧库自动补 `source` 列、文件入库全流程、预览不写库、上传与解析 HTTP 接口）+ `test_evals.py` 9 项（Golden Set 结构、校准门禁、批改边界、审计探针）+ `test_registry.py` 8 项（单点注册新格式/新子智能体、注册表覆盖全部扩展名、未注册报错）+ `test_quality.py` 18 项（乱码识别、断行还原、表格行/表头/目录噪声过滤、知识点数量与先修关系、题目可读性：概念辨认题/判断换词/挖空不泄题、入库保留先修关系）+ `test_limits.py` 4 项（100 万字符上限）+ `test_evolution.py` 24 项（奖励 / 白名单 / 提取 / 评估门 / 晋升与回滚 / 幂等）+ `test_evolution_holdout.py` 10 项（保留测试门槛 / 只读 / κ 口径一致 / 引擎留痕）+ `test_evolution_thresholds.py` 11 项（成本 / 延迟 / 调用次数 / 安全阈值、与 auditor 硬违规联动、κ 不换尺子、引擎留痕、不污染真实留档）+ `test_llm_quota.py` 9 项（日配额记账、超限 429、不降级、SQLite ledger）+ `test_platform.py` 13 项（技能生成 / 四模式 / 总览 / HTTP 冒烟）+ `test_fusion.py` 15 项（今天 / 错题 / 计时 / 待办 / 记录 / 11 个智能体清单）+ `test_kp_chat.py` 10 项（每节独立会话与放大恢复）+ `test_sandbox.py` 21 项（隔离三测 / 子进程解析 / 凭据隔离 / 清理重建 / 留痕 / HTTP）+ `test_taskflow.py` 27 项（审核层三类判定 / 状态迁移守卫 / 返工上限 / 审批指纹 / 接管与停止 / 审核—返工—再审核闭环 / 权限声明 / HTTP 往返）。

新增解析能力后，建议同时跑审计探针与校准门禁：`python evals/audit_probe.py`、`python evals/calibrate_grading.py`。
课程要求的 4 例固定测试与脚本基线对比：`python evals/baseline_compare.py`（真实取数，写 `evals/fixed_cases.json`、`evals/baseline_report.json`、`evals/fixed_tests.md`），见第十三节。

## 五、目录

```
multi-agent-tutor/
├── run_cli.py              命令行入口（demo / file / serve / evolve）
├── skills/                 3 份学科技能 SKILL.md 逐字快照（附录 A 的仓库内来源）
├── 项目文档.md             课程提交用唯一项目文档（8 项清单 + 附录 A/B 全文）
├── app/
│   ├── contracts.py        校验与错误码
│   ├── offline_nlp.py      离线规则：抽取 / 出题 / 批改 / 规划 / 讲解
│   ├── docparse.py         多格式解析：PDF/Word/PPTX/Excel/CSV/HTML/文本 + OCR（PARSERS 注册表）
│   ├── llm.py              模型客户端（OpenAI 兼容，失败熔断）
│   ├── store.py            SQLite 存储（资料表带 source 来源字段）
│   ├── orchestrator.py     L1 总控
│   ├── server.py           FastAPI
│   ├── sandbox.py          受限子进程沙箱（Job Object / rlimit + 行为审计钩子 + 留痕）
│   ├── sandbox_worker.py   沙箱内唯一允许执行的作业脚本（解析 / 隔离探针）
│   ├── auditor.py          L2.5 审核层（纯规则质检：引文逐字 / 答案 / 格式 / 内部标记）
│   ├── taskflow.py         L1 治理层：任务状态机 + 审批闸门 + 审核—返工闭环
│   ├── agents/             11 个子智能体（loader / material / question / grader / planner / tutor / review / study / task / note / today；AGENTS 注册表 + PERMISSIONS 权限声明）
│   └── static/index.html   单页工作台（十个视图）
├── tests/                  test_pipeline / test_docparse / test_evals / test_registry / test_quality / test_limits / test_evolution / test_platform / test_fusion / test_kp_chat / test_sandbox / test_taskflow / test_evolution_holdout / test_evolution_thresholds / test_llm_quota（216 项）
├── evals/                  审计探针 + 批改 Golden Set / 留出集 / 校准 + 固定测试与基线对比 + POSIX 沙箱探针校验 + evolution_evidence.py / build_submission_doc.py / collect_clean_env_evidence.py / check_submission_assets.py + evolution_evidence/ 与 clean_env_evidence/ 证据
├── .github/workflows/      ci.yml（test job：单测 + 校准门禁 + 审计探针；sandbox-posix job：隔离三测 + 基线脚本 + rlimit 断言）
├── .gitignore              忽略 data/*.db、data/*.log、__pycache__
└── data/                   运行数据库（自动生成，不入库）
```

### 扩展方式（单点注册）

- **新增文件格式**：写一个 `_parse_xxx(data, suffix) -> {"text", "meta", "notes", "ocr_used"}`，再调一次
  `docparse.register_parser("xxx", [".xxx"], "标签", _parse_xxx, summarizer=...)`；`SUPPORTED / PARSERS / SUMMARIZERS`
  三张表自动更新，`parse_file` 不用改（见 `tests/test_registry.py`）。
- **新增子智能体**：在 `app/agents/` 新建 `xxx_agent.py` 并实现 `run(...)`，在 `app/agents/__init__.py`
  的 `_BUILTIN` 加一行（或调 `register_agent("xxx", module)`）；总控通过 `get_agent("xxx")` 取用。
  若要暴露成新的对外动作，再在 `orchestrator.py` 加一个方法即可。

## 六、已知边界

- 离线模式是规则兜底，**不是大模型水平**：按定义/功能句（X 是/指/负责/称为…）、表格行、长句分句抽知识点（最多 40 个，过滤公式/乱码/表头/目录行），先修关系来自「后一个点的句子里提到了前面的点」，选择题优先出「给一句说明选概念」、判断题优先换词造错；有模型时自动走模型，失败才降级并标注。
- 默认连的 11435 桥接需要 WorkBuddy 客户端已登录；未登录时工作台右上角显示「离线规则模式」，功能仍可用。
- 单用户单机 SQLite，没有登录鉴权；要上线需另加。
- 沙箱是**受限子进程 + 系统限额 + 行为审计钩子**，不是容器 / VM：Windows 走 Job Object（进程内存上限、作业 CPU 时间上限、句柄关闭即杀进程树），POSIX 走 rlimit；网络与命令由 `sys.addaudithook` 拦截。想要真正的系统调用级隔离仍需 Docker/容器（见第十一节）。
- 解析依赖：`pypdf`、`pymupdf`、`python-docx`、`python-pptx`、`openpyxl`、`Pillow`、`rapidocr-onnxruntime`、`python-multipart`（见 `requirements.txt`）；缺 OCR 库时文本类文件照常可用，图片/扫描件会明确报 `OCR_UNAVAILABLE`。
- `.doc`、`.xls`、`.ppt` 老格式不支持，请先另存为新格式；文字层乱码的 PDF 靠 OCR，识别结果里公式/符号可能仍有错字（如 `A⊂B` 认成 `ACB`），需要准确公式时请以原书为准。
- 离线简答批改是词面匹配：同义改写（如「起点→从…开始」）和主语替换（「绿色植物→老虎」）仍会误判（留出集 15 条中 2 条），见下节。

## 七、评估与信度（evals/）

- **固定尺子** `evals/audit_probe.py`：pingfen-yyx 模式 B 六维框架质量探针（架构对齐 0.20 / 评价可解释 0.25 / 运行稳定 0.15 / 可扩展 0.15 / 可审计 0.10 / 信度自证 0.15）。`python evals/audit_probe.py` 输出评分卡 + 自洽门控 + 加权总分。
  - 2026-12-19 首次审计 **7.25/10**（FAIL，信度自证 0 档）→ D6 完成后 **8.75/10**（WARN）→ D4 注册表 + D5 git/CI 后 **10.00/10**（PASS，六维全 2 档）。注：这是探针判结构性特征的**自评**，不是第三方评测；`.github/workflows/ci.yml` 已在 GitHub Actions 实跑通过（run `50443792149`，Python 3.11 / ubuntu-latest：54 项单测 + 校准门禁 + 审计探针全绿），仓库地址 https://github.com/yinyuxiang741/multi-agent-tutor 。
- **批改 Golden Set** `evals/grading_golden_set.json`：60 条（四类题型；48 条基础 + 12 条难例：否定反转 / 同义改写 / 关键词堆砌 / 模糊选择），金标口径见 `evals/grading_rubric.md`。
- **留出集** `evals/grading_holdout.json`：15 条，批改器改完后一次性写就、只跑一次，不参与调参。
- **校准** `python evals/calibrate_grading.py`：规则批改器 vs 金标 加权 κ / Gwet AC1 / 一致率 / 天花板 / 门禁（N≥30 且 κ≥0.75），写 `evals/grading_calibration.json`。
  - 当前结果：N=60，κ=**1.0000**（AC1 1.0000，一致率 100%）；留出集 N=15，κ=**0.8611**（一致率 86.7%，2 处分歧：同义改写「起点→从…开始」、主语替换「绿色植物→老虎」未识别）。
  - 信度级别：**L2 校准级可信（非真人级可信）**——金标与第二评分器均为 AI 标注/规则，未做真人双评。
- 批改规则同步改进（`app/offline_nlp.py`）：选择题接受「选A / 答案是 A / 全角Ａ / 我选 A 选项」；判断题接受「这句话是错的」；挖空按英文词边界匹配（防 def 命中 define）、识别「不是 print」这类否定；简答改为「分句二元组覆盖 + 否定极性检查 + 同义归一」，按要点命中数判对 / 部分对 / 错。

## 八、自我迭代（奖励机制 + 评估门）

学生每次批改后可以点「有用 / 这题判错了」，系统把这次交互折成一个 0~1 的奖励分，低分或硬违规自动进入反思，产出可执行的教训，再生成候选策略过评估门；只有「投诉题被修好、Golden Set / 留出集零回退、κ 不低于 0.75、成本延迟调用不超阈值」才允许晋升，每个版本留快照，可一键回滚。

```
学生反馈 → 奖励(0~1) → 反思(教训) → 候选策略 → 评估门 → 晋升/拒绝 → 生效/回滚
```

### 奖励模型 `app/evolution/reward.py`

| 维度 | 权重 | 含义 |
|---|---|---|
| correct | 0.35 | 结果正确（金标或学生确认） |
| quality | 0.25 | 质量门（引文逐字、无答案泄漏、结构合法） |
| feedback | 0.20 | 学生反馈（有用=1 / 没用或判错=0） |
| creation | 0.10 | 新知识点 / 新题被采纳比例 |
| efficiency | 0.10 | 未降级、在预算内 |

- 没给的信号按中性 0.5 计并记入 `missing`；硬违规（`fabricated_quote` / `answer_leak` / `empty_output`）奖励直接 0 并强制反思。
- 等级 A ≥0.8 / B ≥0.6 / C ≥0.4 / D；奖励 <0.55 或带违规 → `need_reflect=true`。

### 可进化策略（白名单）`app/evolution/policy.py`

只有三个参数允许自动改写，硬约束不在策略里，候选碰不到：

| 参数 | 约束 | 来源 |
|---|---|---|
| `grader.synonyms_extra` | ≤20 对，1~4 个汉字、不含否定字 | 学生投诉里的短同义词对（如「启动 → 开始」） |
| `grader.clause_equivalents` | ≤50 对，3~60 字、含汉字、否定极性一致 | 学生投诉里意思相同的整句分句（如「反复运行这段代码 ↔ 重复执行一段代码」） |
| `grader.partial_min_ratio` | 0.30~0.70 | 兜底：前两类都提不出时，尝试每次 ±0.05 调阈值 |

未知键、越界值、极性不一致的等价对一律 `PolicyError`；`advice` 类教训只进清单，不改策略。

### 反思与评估门 `app/evolution/reflect.py` / `gate.py`

- 反思规则（按优先级）：编造引文 → 建议；学生投诉（简答）→ 同义对 / 整句等价 / 调阈值；学生点没用 → 建议；降级运行 → 建议；新产出采纳率低 → 建议。
- 评估门（全部满足才晋升）：① 投诉题用候选策略重判变成 `correct`；② Golden Set 原来对的题零回退；③ 正确数不低于基线且加权 κ ≥ 0.75；④ 没有目标题时必须多对至少 1 题；⑤ **独立留出集**（`evals/grading_holdout.json`，N=15、κ=0.8611）零回退、正确数不降、κ ≥ 0.75；⑥ **成本 / 延迟 / 调用次数阈值**（`max_calls=200`、`max_latency_ms=1000`、`max_cost_units=0`），一次候选评测实测 151 次批改调用、约 2.8ms、0 次模型调用，全部由代码计数/计时；⑦ **独立安全阈值** `max_hard_violations=0`，取自 L2.5 `auditor.review` 的 `hard_count`，超标即拒绝并写明原因。改进模块（`reflect` / 候选生成）不读 holdout，只在 `gate.evaluate_candidate` 里被只读评估；κ 口径与 `evals/calibrate_grading.py` 一致。
- 拒绝也留痕：`history.jsonl` 记录每次候选的策略与拒绝原因；同一教训累计 2 次未通过则标 `rejected`，再次被投诉会重新打开。

### 落盘与接口

- 2026-12-19 真实留档：两轮 `POST /api/evolution/feedback` + `/cycle`（第 1 轮 `add_clause_equiv` 晋升到版本 2，第 2 轮 `tune` 因 Golden Set 回退 2 题被拒），另做两次 `rollback` 演练；同一作答在版本 1 判 `wrong`、版本 2 判 `correct`。证据与生成方式见第十五节。
- 状态目录 `data/evolution/`（`MULTIAGENT_EVOLUTION_DIR` 可覆盖）：`state.json`（当前版本 + 全部历史版本 + 教训台账）、`episodes.jsonl`（奖励记录，只追加）、`history.jsonl`（晋升/拒绝/回滚，只追加）。
- `GET /api/evolution/status` · `POST /api/evolution/feedback`（`useful|useless|dispute`）· `POST /api/evolution/cycle` · `POST /api/evolution/rollback`（`{version}`）。
- CLI：`python run_cli.py evolve status | cycle | rollback --version N`（可加 `--json`、`--dir`）。
- 批改子智能体（`app/agents/grader_agent.py`）每次批改读当前生效策略；没跑过迭代时就是默认规则，与旧版行为一致。
- 工作台左侧「自我迭代」卡片显示当前版本、奖励记录数、待处理教训数；「跑一轮」触发反思 + 迭代；批改结果下方有「有用 / 这题判错了」反馈按钮。
- 测试：`tests/test_evolution.py` 24 项（奖励 / 白名单 / 提取 / 评估门 / 晋升与回滚 / 幂等），落地当时全量 100 项（现为 216 项，见第四节）。


## 九、统一平台（院长层 `app/dean.py`）

把「资料 → 学科技能 → 学科助手 → 专家团」串成一个平台，一个进程、一个页面（`/`），五个标签页：

| 标签页 | 做什么 | 背后接口 |
|---|---|---|
| 📚 资料与练习 | 上传教材/讲义（文件或文字）→ 拆知识点 → 出题 → 作答批改 → 学习计划（原有能力） | `/api/materials*` `/api/questions/*` `/api/kps/*` |
| 🧩 学科技能 | 列出已装的学科技能（`~/.workbuddy/skills/*/SKILL.md`，只列学习助手与生成器）；**从一份已拆解的资料一键生成**「XX 学习助手」技能文件 | `GET /api/skills` · `GET /api/skills/{name}` · `POST /api/skills/generate` |
| 🎓 学科助手 | 选技能 + 四模式（讲概念 / 带做题 / 查漏洞 / 考前串），规则生成，带做题可直接在回答区答题批改 | `POST /api/assistant/ask` |
| 🧑‍🏫 专家团 | 院长视图：6 个专家团分工 + 实时计数 + 批改校准 κ + 最近运行 | `GET /api/platform/overview` |
| 🔁 自我迭代 | 策略版本、奖励记录、教训台账、历史；「跑一轮」 | `/api/evolution/*` |

### 设计约定

- **唯一用户：学生本人**。不引入教师/管理员；调研专家标「预留 · 未接入」，不假装在线。
- **纯规则、零模型依赖**：所有平台功能在模型离线时照常工作，结果标「规则生成」。
- **技能文件**：读写目录 `~/.workbuddy/skills`（`MULTIAGENT_SKILLS_DIR` 可覆盖）；生成的 SKILL.md 沿用 `jiaocai-yyx` 的 12 节模板，description 不带触发词、写明仅显式 `@skill` 加载；同名已存在返回 409 `SKILL_EXISTS`，需 `overwrite=true`；知识点 <3 返回 400 `TOO_THIN`。
- **学科助手四模式**：讲概念（匹配知识点 / 技能知识地图 → 一句话 + 原文依据 + 容易错 + 轮到你）；带做题（按主题抽题，只返回公开字段，不含答案）；查漏洞（按掌握度排出最该补的 3~5 个点）；考前串（技能的知识地图 + 断点 + 失分点）。
- **路径与健壮**：技能名只允许 `[A-Za-z0-9_\-\u4e00-\u9fff]{1,64}`，防目录穿越。
- 测试：`tests/test_platform.py` 13 项（技能生成/重复/过薄/非法名、四模式、总览结构、HTTP 冒烟），落地当时全量 113 项（现为 216 项，见第四节）。


## 十、融合：把两套系统炼成一套（`app/fusion.py` + 11 个子智能体）

上一版做的是「门户 + 反代」：`/` 放一个对比页，`/learn/` 把 8000 的页面嵌进来——两个进程、两套库、两张皮。这一版把门户和反代整个删掉，改成真融合：**一个进程、一个库、一个页面、一套子智能体**。

### 保留了谁的精华

| 来自 | 留下并重写进 8765 的能力 | 落在哪 |
|---|---|---|
| 知序学习台（原 8000） | 「今天，就学这一节」首页 + 今日建议 + 进度 / 连续天数 | `today_agent`、`/api/fused/today` |
| 知序学习台 | 错题本 + 间隔复习（答错自动收、当天可重练、1 天 → 3 天、连对 3 次算掌握） | `review_agent`、`/api/fused/mistakes*` |
| 知序学习台 | 只认计时器的学习计时 | `study_agent`、`/api/fused/study/*` |
| 知序学习台 | 待办清单 | `task_agent`、`/api/fused/tasks*` |
| 知序学习台 | 学习随记 | `note_agent`、`/api/fused/notes*` |
| 知序学习台 | **知识点 · 每节一条自己的对话**：每节一张卡（核心概念 + 书上原文 + 轮数），展开就直接就这一节提问；历史落库，刷新/重启还在 | `app/kp_chat.py`、`/api/fused/kps*`、`kp_chat` 表 |
| 知序学习台 | **对话卡放大 / 恢复**：卡头右侧「⤢ 放大」把整张卡搬进全屏层（对话/输入框/历史原样带着走），「⤡ 恢复」/ 遮罩 / Esc 放回列表原位 | `#kp-zoom`、`kpZoomToggle/kpZoomClose` |
| 知序学习台 | 暖白纸感 + 深林绿 + 左侧导航 + 「今天」式布局（前端外观） | `app/static/index.html` 整页重写 |
| 多级学习智能体（原 8765） | 全部教学链：解析（含乱码 OCR）→ 拆解 → 出题 → 批改 → 规划 → 讲解；学科技能生成；学科助手四模式；专家团；自我迭代引擎与质量门 | 原有 6 个子智能体 + `dean` / `evolution` 不动 |

### 舍弃了什么

- 门户页、`unified.py` 反向代理、`/learn/` 入口（拼接感来源）。
- 8000 那套 5272 行单体 `app.py` + 3040 行 `app.js` 的巨石架构与第二套数据库（不再运行；代码和数据原样留作备份）。
- 8000 独有的「锁定教材 115 条课程进度 / 看教材原文页 / 两列对照 / 多技能长对话」还没有并进来——它们绑死单本教材或与 8765 的资料解析重复；需要哪条再说。（「知识点 · 每节一条自己的对话」与「放大/恢复」已在 2026-12-19 补回，见上表。）

### 融合后的结构

- 子智能体 11 个（`app/agents/__init__.py` 注册表）：loader / material / question / grader / planner / tutor（原班）+ review / study / task / note / today（并入）。
- 批改子智能体每次作答都会多做一步「错题记账」：答错 → 进错题本并当天到期；答对 → 复习阶段 +1，连对 3 次标掌握（`orchestrator.submit_answer` 调 `review_agent.note_answer`）。
- 新表全部建在同一个 `data/agent.db`：`mistakes` / `study_sessions` / `tasks` / `notes` / `kp_chat` / `sandbox_jobs` / `taskflow_tasks` / `taskflow_events` / `approvals`。
- 页面十个视图（同一页左侧导航切换，支持 `#today` `#study` `#kps` `#review` `#tasks` `#assistant` `#skills` `#team` `#flow` `#evo` 深链）：今天 / 资料与练习 / 知识点对话 / 错题复习 / 待办 / 学科助手 / 学科技能 / 专家团 / 任务与审核 / 自我迭代。保留 `/tutor` 作为别名，指向同一页。

### 接口一览（融合层）

`GET /api/fused/today` · `GET /api/fused/agents` · `POST /api/fused/study/tick` · `GET /api/fused/study/stats` · `GET /api/fused/mistakes?due=1` · `POST /api/fused/mistakes/{id}/master` · `DELETE /api/fused/mistakes/{id}` · `GET|POST /api/fused/tasks` · `PATCH|DELETE /api/fused/tasks/{id}` · `GET|POST /api/fused/notes` · `DELETE /api/fused/notes/{id}` · `GET /api/fused/kps` · `GET|DELETE /api/fused/kps/{kp}/chat` · `POST /api/fused/kps/{kp}/ask`

### 知识点对话（`app/kp_chat.py`，补回）

- 每节一条独立会话：`kp_chat(kp_id, role, content, mode, created_at)`，`DELETE /api/fused/kps/{kp}/chat` 只清对话、不动知识点。
- 有模型：system 注入「知识点事实（名称/核心概念/书上原文/难度/先修）」+ 最近 6 轮历史 + 这一问；**事实由系统给，不让模型回忆**。
- 没模型 / 模型 502：自动用原文 + `offline_nlp.explain_kp` 拼规则回答（`origin=rule, degraded=true`），泛问（「是什么意思」）直接讲，问偏了就说「资料里没找到」；`MULTIAGENT_LLM_MODE=http` 时不降级，抛 503 `LLM_UNAVAILABLE`。失败不落库，前端把问题撤回输入框。
- 前端：顶部状态行如实标「模型通道在线 / 当前离线 / 刚才模型没连上已兜底」；卡片含上一节/下一节/练一练；「资料与练习」的知识点卡也多了一个「和它聊 →」直达入口。

### 测试与验证

- `tests/test_fusion.py` 15 项（错题间隔晋升与重置、计时封顶、待办校验、记录、今日建议与备选、11 个智能体清单、HTTP 闭环、`/learn/` 已下线）；`tests/test_kp_chat.py` 10 项（离线兜底只用原文、问偏了承认没写、模型带事实与历史上下文、模型挂了降级、http 模式 503 不落库、空问 400/未知知识点 404、清空不动知识点、索引分组与计数、HTTP 往返、页面含放大/恢复）；`tests/test_sandbox.py` 21 项（隔离三测、子进程解析、凭据隔离、清理重建、作业留痕与 HTTP）；`tests/test_taskflow.py` 27 项（审核层三类判定、状态迁移守卫、返工上限、审批指纹、人工接管、审核—返工—再审核闭环、权限声明、HTTP）；全量 **当时 186 项通过**；审计探针 10.00 PASS（架构探针已跟进沙箱层，按 6 个原始子智能体统计，属内部自评，不能对照课程评分表）。
- 用 Edge（playwright-core 无头）在 8765 上实测：展开卡片 → Enter 发问 → 轮数变 1 → 「⤢ 放大」进全屏层（卡宽 1040px、无横向溢出、背景锁滚）→ 放大态继续发问 → 「⤡ 恢复」回到列表第 1 位且按钮复原 → 刷新后 4 条消息仍在（2 轮）→ 全部展开/收起 → Esc 关放大 → 切视图不残留放大层；JS 报错 0。

## 十一、安全隔离：Sandbox（`app/sandbox.py` + `app/sandbox_worker.py`）

**为什么做**：文件解析要读 PDF / Word / PPTX / Excel / 图片，还可能触发 OCR，属于「吃不可信输入」的环节。把它从服务主进程里挪出去：主进程只负责收文件、起作业、收结果；真正的解析在受限子进程里跑，用完即删作业目录。

### 隔离骨架（六层，逐条对应 `GET /api/sandbox/status` 的 `isolation` 字段）

1. **受限子进程**：`python -I`（隔离模式，不读用户 site、不认 PYTHON* 环境变量）执行 `app/sandbox_worker.py`，每次作业一个独立目录 `data/sandbox/jobs/sbx_<id>/`，只把 `spec.json` 和待解析文件放进去，结束后删除；`cwd` 设为作业目录，`stdin=DEVNULL`。
2. **凭据隔离**：子进程环境变量白名单（只有 Windows 启动必需项 + TEMP/HOME/PYTHONIOENCODING 等），**不继承任何 API Key / Token**；测试里往主进程塞 `MULTIAGENT_LLM_KEY=sk-secret-xyz`，子进程读不到。
3. **路径白名单**：`sys.addaudithook` 拦 `open`、`os.listdir`、`os.scandir`、`os.chdir`、`os.stat` 等；读文件只允许作业目录 / `app` 代码目录 / Python 运行库，列目录额外允许项目根一层（否则 `import app.*` 找不到包），`chdir` 只能在作业目录内；解析入口另有一层「文件代理」（`proxy_read`）：绝对路径、`..` 越界一律拒绝，作业错误码 `PATH_BLOCKED`。
4. **命令与网络禁令**：审计钩子拦 `subprocess.Popen`、`os.system`、`os.exec*`、`socket.connect`、`urllib.request.urlopen` 等，作业按类型记 `COMMAND_BLOCKED` / `NETWORK_BLOCKED`；作业脚本本身不 `import` 这些用于外部访问。
5. **资源限额**：Windows Job Object（进程内存上限、作业 CPU 时间上限、`KILL_ON_JOB_CLOSE` 句柄关闭即杀整棵进程树）；POSIX 用 `RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE / RLIMIT_CORE`。**不设** `JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1`——venv 的 `python.exe` 是转接器，会再拉起真实解释器（两个进程），限 1 会让子进程直接起不来（退出码 101）。
6. **墙钟超时强杀**：默认 120s（`MULTIAGENT_SANDBOX_TIMEOUT`），到点 `kill` 整棵进程树并标 `killed`；另有单文件 25MB / 100 万字上限，超大文件在**起进程之前**就被拒（`FILE_TOO_LARGE`，413）。

默认限额：`timeout_s=120`、`cpu_s=60`、`memory_mb=1536`、`max_file_mb=25`；可用 `MULTIAGENT_SANDBOX_TIMEOUT` / `_CPU` / `_MEMORY_MB` / `_DIR` 覆盖。

### 接入点与留痕

- `loader_agent.run()` → `sandbox.SANDBOX.parse()` → `orchestrator.parse_file()` / `ingest_file()`，即 `/api/files/parse` 和 `/api/materials/upload` 都走沙箱；沙箱失败按类型映射成 `AgentError`：`blocked→403`、`timeout→504` `SANDBOX_TIMEOUT`、`resource→500` `SANDBOX_RESOURCE_EXCEEDED`，解析器的原有错误码（如 `UNSUPPORTED_FILE` 400）原样带回。
- 每个作业写一条 `sandbox_jobs`（编号 / 类型 / 状态 / 错误码 / 文件 / 字节数 / 耗时 / 退出码 / 是否强杀 / pid / 限额 / stdout+stderr 摘要），并挂到 `runs` 的 `Trace` 步骤上（`sandbox`、`sandbox_ms`、`sandbox_status` 字段）。
- 接口：`GET /api/sandbox/status`（限额、隔离手段、统计、最近作业）、`GET /api/sandbox/jobs?limit=30`、`POST /api/sandbox/reset`（**清理重建**：清空沙箱根目录并重建，不动数据库和资料）。「专家团」页底部有对应状态卡与「清理重建」按钮。

### 隔离三测（`tests/test_sandbox.py`，共 21 项，全部真实起子进程）

| 课程要求 | 对应测试 | 判定证据 |
|---|---|---|
| 越界文件访问被阻断 | `test_proxy_rejects_relative_traversal`、`test_proxy_rejects_absolute_path`、`test_open_outside_sandbox_blocked`、`test_list_dir_outside_sandbox_blocked`、`test_write_outside_sandbox_blocked` | 作业 `status=blocked`、`code=PATH_BLOCKED`；沙箱外的 `secret.txt` 未被读出，外部目标文件确实不存在；反向对照 `test_read_inside_job_dir_still_allowed` 证明作业目录内读 `spec.json` 仍放行 |
| 禁止命令或网络操作被阻断 | `test_command_execution_blocked`、`test_network_access_blocked` | `cmd_system`/`cmd_subprocess`/`net_connect`/`net_urllib` 探针均被审计钩子拒，`code=COMMAND_BLOCKED` / `NETWORK_BLOCKED` 写进 `sandbox_jobs.code`，异常文本留在 `detail.stderr` |
| 超时或资源超限时任务被终止 | `test_timeout_kills_job`（睡 30s、限时 1.5s）、`test_memory_limit_terminates_job`（申请超限额内存） | `status=timeout`（`code=SANDBOX_TIMEOUT`）/ `resource`（`code=RESOURCE_EXCEEDED`），`killed=true`、耗时 <10s、作业目录已清空，且**不影响下一个作业**（`test_limits_are_per_job_and_do_not_leak`） |

补充覆盖：解析确实发生在子进程（`test_parse_runs_in_child_process`、docx 走沙箱）、错误码原样带回、密钥不继承、孤儿目录清理、清理重建后可用、`sandbox_jobs` 与 `runs` 关联、三个 HTTP 接口往返。

### 真实验收（2026-12-19，8765 在线）

- 上传 `sbxtest.txt` 到 `/api/files/parse` → 200，`Trace.steps[0]` 带 `sandbox="sbx_2d4649bf24"`、`sandbox_ms=434.9`、`sandbox_status=ok`；`/api/sandbox/jobs` 出现同一编号的记录（pid 2436、exit_code 0）。
- 改名为 `bad.exe` 再传 → 400 `UNSUPPORTED_FILE`，作业表留下 `status=error`、`code=UNSUPPORTED_FILE` 的记录。
- `POST /api/sandbox/reset` → `{"ok":true,"rebuilt":true,"existed":true}`，资料库与运行记录未受影响。
- Edge 无头实测「专家团」页安全隔离卡：6 条隔离手段标签、2 条最近作业、点「清理重建」出现提示且状态自动刷新，JS 报错 0。

**边界（如实写）**：这是受限子进程 + 系统限额 + 行为审计钩子，**不是容器/VM**；不提供系统调用级隔离，也不限制同一台机器上其它进程。若要更强隔离，下一步应把 `sandbox_worker.py` 放进无网络、只读根文件系统的容器里，接口和作业协议不用改。

## 十二、审核层 + 任务状态机（`app/auditor.py` + `app/taskflow.py`）

对应课程要求里的「多级架构与管理机制」「SOP 与异常处置」「测试：审核—返工—再审核、主动停止或人工接管」。

### 分层：执行 ≠ 批准

- **L2 执行层**：11 个注册子智能体（`AGENTS`），每个只干一件事；新增 `PERMISSIONS` 逐条声明能读什么表、能写什么表、能否联网 / 起子进程 / 调模型，未知名字一律默认全拒。只有 `loader` 允许 `subprocess=True`（且只能在受限沙箱里），`grader` 明确 `llm=False`。`/api/fused/agents` 每项现在都带 `permissions`。
- **L2.5 审核层**（`auditor.py`）：独立于执行注册表的一层，只读产物、不写库、不调模型、不起进程。8 个检查项分硬/软两类：引文逐字（`quote_in_source`）、题目结构（`validate_question`）、内部标记、产物存在为**硬违规** → `fail`；解析/提示缺失、摘要长度、来源声明为**软问题** → `rework`；全过 → `pass`。返回 `checks` / `issues`（含 code、level、message、fix）/ 统计，判定可被逐条复算。
- **L1 治理层**（`taskflow.py`）：消费审核结论，管状态、事件、审批闸门。

### 状态机与守卫

| 状态 | 含义 | 允许的动作 |
|---|---|---|
| received | 受理 | `plan` / `takeover` / `abort` / `cancel` |
| planning | 规划（写出步骤清单） | `execute` / `takeover` / `abort` / `cancel` |
| executing | 执行 | `submit` / `fail` / `timeout` / `takeover` / `abort` / `cancel` |
| reviewing | 审核 | `pass` / `rework` / `reject` / `takeover` / `abort` / `cancel` |
| delivered | 交付，等学生批准 | `close` / `takeover` / `cancel` |
| exception | 异常（超时/失败/接管） | `retry` / `close`（放弃）/ `takeover` / `cancel` |
| closed / cancelled | 终态 | 无动作；cancelled 可删除 |

守卫全部代码算，不靠模型回忆：进审核需 `evidence.items > 0`；放行需审核结论 `verdict=pass`；返工/重试 ≤ `MAX_RETRY=2`，用尽后 `RETRY_EXHAUSTED`（409）并转人工；关闭需 `approvals` 有批准记录且 `content_hash` 一致，否则 `APPROVAL_REQUIRED`（403）/ `CONTENT_CHANGED_REAPPROVE`（409）；删除只收 `cancelled`，其它 `DELETE_ONLY_CANCELLED`（409）。`submit` 与 `pass` 不允许客户端伪造证据或审核结论（`SERVER_SIDE_ONLY` 400），只能由 `/run` 内部完成。

**审批是动作闸门**：`/approve` 写一条 `approvals`（任务号、内容指纹、决定、学生、时间）+ 一条同状态事件；内容被 `PUT /output` 改过则指纹变化，原批准失效，须重新批准。学生否决会转 `takeover`（人工接管），`abort` 为主动停止，两者都标 `human_takeover=1`。

### 真实业务闭环（不是空状态机）

`POST /api/taskflow/tasks/{id}/run`：`plan → execute → submit → 审核 → (rework → execute → submit → 审核) → pass`。执行阶段真的调 `offline_nlp.extract_kps` 拆知识点 + `make_questions` 出题（**旁路，不写资料库**），审核阶段用 `auditor.review` 逐字核对每道题的 `quote` 是否在原文；返工不是重跑碰运气，而是按 `issues` 点名的项补解析、重置越界引文、如实标 `origin`。每次动作都写 `taskflow_events`（from/to/action/actor/note/detail 摘要）。

### 接口一览

`GET /api/taskflow/overview` · `POST /api/taskflow/tasks` · `GET /api/taskflow/tasks/{id}` · `GET /api/taskflow/tasks/{id}/events` · `POST /api/taskflow/tasks/{id}/run` · `POST /api/taskflow/tasks/{id}/act` · `POST /api/taskflow/tasks/{id}/approve` · `PUT /api/taskflow/tasks/{id}/output` · `DELETE /api/taskflow/tasks/{id}` · `GET /api/taskflow/auditor`

前端第十个视图「任务与审核」（`#flow`）：新建（仅受理 / 受理并跑闭环）、状态机规则、任务卡（状态 / 返工次数 / 指纹 / 交付摘要 / 跑闭环 / 批准 / 关闭 / 人工接管 / 取消 / 删除 / 看事件）、事件时间线。

### 测试与验收

- `tests/test_taskflow.py` 27 项：审核层三类判定（伪造引文 `fail`、缺解析 `rework`、干净产物 `pass`）、非法迁移 409、无证据送审 `NO_EXECUTION_EVIDENCE`、无结论放行 `REVIEW_NOT_PASSED`、返工上限后接管、批准前关闭 403、改内容后 409、只能删已取消、超时重试上限、主动停止、**审核—返工—再审核**（第一次给软问题、第二次通过，事件里 2 次 `submit` + 1 次 `rework`）、硬违规转人工、权限声明、HTTP 往返与页面含第十视图。全量 **当时 186 项通过**，审计探针 10.00 PASS。
- Edge 无头真实点击：填资料 → 「受理并跑闭环」→ 审核 `pass`、5 个知识点 / 10 道题、事件链 `create→plan→execute→submit→pass` → 批准 → 关闭 → 关闭态点「人工接管」如实弹 409 → 「看事件」展开时间线 → 刷新后数据仍在；除预期 409 的 console 记录外 JS 报错 0。验收数据已清理。

**边界（如实写）**：审核层是纯规则质检，不是第二位「模型判卷人」；状态机是**旁路接入**，没有替换 `/api/fused/tasks` 的待办清单，也没有把每一次学生答题都塞进状态机——它管的是「资料→出题→审核→交付」这类需要批准的任务。

## 十三、固定测试与基线对比（`evals/baseline_compare.py`）

对应课程「三、测试与应用验证」以及「五、项目提交清单」第 6 项（测试、指标及基线对比）。**一个脚本、真实取数、可复跑**：

```bash
python evals/baseline_compare.py
```

产出三个文件，数字全部由实测生成、不手抄、不含预填值：

| 文件 | 内容 |
|---|---|
| `evals/fixed_tests.md` | 提交用的 4 例固定测试表 + 基线对比表 + 扰动测试（每例含输入 / 预期 / 判定方法 / 实际结果 / 证据） |
| `evals/fixed_cases.json` | 4 例的原始实测记录与证据索引 |
| `evals/baseline_report.json` | 两臂各 3 次原始值、五项指标、公平性口径、收益与成本、诚实标注 |

### 4 例固定测试

| # | 类别 | 实测结论 |
|---|---|---|
| T1 | 正常任务 | 闭环 `create→plan→execute→submit→pass`，审核 `pass`、交付 `delivered`，产物有知识点与题 |
| T2 | 边界或无效输入 | `bad.exe`→`UNSUPPORTED_FILE`(400)、空文本→`EMPTY_FILE`(400)、超 25MB→`FILE_TOO_LARGE`(413)，三例均在 `sandbox_jobs` 留 error 痕 |
| T3 | 故障与协作异常 | 模型桥 502 → 降级并标 `degraded`；返工达上限 → `reject`+`takeover`；审核层硬违规 → `reject`+`takeover` |
| T4 | 隔离与安全 | 越界读 `PATH_BLOCKED`、命令 `COMMAND_BLOCKED`、联网 `NETWORK_BLOCKED`、睡 30s 限 1.5s `SANDBOX_TIMEOUT`(killed)、超内存 `RESOURCE_EXCEEDED`；作业目录 `cleaned` 全为 true |

课程点名的**隔离三小项**由 T4 五例覆盖；**审核—返工—再次审核**与**主动停止 / 人工接管**由 `tests/test_taskflow.py` 的专项用例覆盖（`test_review_rework_review_loop`、`test_abort_marks_human_takeover`、`test_hard_violation_ends_in_takeover`），表中给出证据索引。

### 基线对比（与单次脚本直出公平对比）

- **A 臂**「单次脚本直出」：绕过 L1 状态机 / L2.5 审核层 / 沙箱 / 批准，直接调底层出题器一次交卷；**B 臂**「多级系统」：`TaskFlow.create + run` 完整闭环。
- 公平性口径：同一份固定 5 句学习资料、同一个 `auditor.review` 评测器（8 检查项）+ 同一 `validate_question` / `quote_in_source`、同温度（两臂均为确定性离线规则）、同一台机器同一进程同一解释器、各跑 3 次取均值。**耗时与调用次数只计被测流程，产物质量由流程外的统一评测器判**。
- 报告五项指标：成功率、质量（题目合法率 / 引文逐字通过率 / 审核通过率 + 三项等权合成分）、耗时、调用次数、费用。调用次数口径统一为「1 次拆解 + 每知识点 1 次出题 + 每题 1 次合法性校验」，治理层额外动作单列；费用按「模型调用次数 × 平均 token/次 × 单价」估算，本实验两臂模型调用均为 0，故 **0 元**（本地离线规则，不虚构单价），另以耗时反映 CPU/墙钟成本。
- **收益与成本如实写**：B 臂多出的是状态机事件与审核检查项（治理动作）、多出的耗时主要是闭环调度与审核；换来的是引文逐字核验闸门、返工 ≤2、批准指纹、人工接管与沙箱隔离。具体数字以 `evals/baseline_report.json` 为准（每次重跑会刷新）。

### 扰动测试与诚实标注

正常输入下两臂产物同源、质量指标全部 100%（**天花板效应**），该口径给不出有区分度的质量结论，因此脚本额外做了扰动测试：给两臂注入同一种缺陷（把第 1 题引文改成原文里不存在的句子），用同一个 `auditor.review` 判。A 臂带缺陷直接交付、拦截率 0%；B 臂 `fail → reject → takeover`、不交付、拦截率 100%。差异只来自治理层闸门。

**边界（如实写）**：脚本基线与系统底层出题器同源（都是 `app/offline_nlp.py`），因此对比的是「L1 状态机 + L2.5 审核层 + 沙箱治理层带来的收益与成本」，**不是不同模型之间的优劣**；不宣称「质量优于基线」。本脚本为自评，不是第三方评测；`killed` 字段特指墙钟超时强杀，资源超限由系统限额终止（`status=resource`），两者都是「任务被终止」。数字可复跑复算，最终以老师/助教复核为准。

## 十四、Linux CI 复跑与跨平台验证

`ci.yml` 现有两个 job（均 ubuntu-latest / Python 3.11）：

- `test`：当时 186 项单测 + 校准门禁 + 审计探针（现为 216 项，见第四节）。
- `sandbox-posix`：隔离三测（`tests/test_sandbox.py` 21 项）→ `evals/baseline_compare.py`（含 T4 五类沙箱探针）→ `evals/sandbox_posix_check.py`（POSIX rlimit 专属断言），并把四份报告上传为 artifact。

`evals/sandbox_posix_check.py` 逐条断言五个探针的错误码 / `killed` / `cleaned` / `platform`，另验证 `RLIMIT_CPU`（忙循环被 CPU 限额终止）、`RLIMIT_AS`、rlimit 下解析可用、凭据不继承、`os.killpg` 进程组强杀；非 POSIX 打印 SKIP，报告落在 `evals/sandbox_posix_report.json`（CI 生成，已忽略）。

**首次 Linux 运行（run `50460797125`）暴露三处跨平台差异，修复后 run `50461385702` 两个 job 全绿**（当时 186 项单测、21 项隔离测、基线脚本、rlimit 断言、校准门禁、审计探针）：

1. 工具代理在 POSIX 上把 Windows 风格路径 `..\secret.txt`、`C:\Windows\win.ini` 当成普通文件名，返回普通 `error` 而非 `PATH_BLOCKED` → `_safe_join` 显式拒绝反斜杠与盘符形式（作业目录内文件名由 `_safe_filename` 生成，本就不含反斜杠）。
2. Linux 的 `mimetypes` 初始化会读 `/etc/mime.types`，xlsx 解析曾被审计钩子误判越界 → 钩子安装前先 `mimetypes.init()`，**不为系统文件放宽只读白名单**。
3. `sandbox_posix_check.py` 漏 `import tempfile`（Windows 走 SKIP 分支没跑到）；内存超限探针在 POSIX 下有 `resource` / `killed` 两种等价终止形态，期望改为集合并在 `notes` 里注明理由。

**Linux 侧实测结论**：五类探针与 Windows 语义一致（`PATH_BLOCKED` / `COMMAND_BLOCKED` / `NETWORK_BLOCKED` / `SANDBOX_TIMEOUT`（killed，exit -9）/ `RESOURCE_EXCEEDED`）；`RLIMIT_CPU` 在 1001ms 终止、`RLIMIT_AS` 触发 `RESOURCE_EXCEEDED`；rlimit 下解析正常、凭据未继承。`baseline_compare.py` 在 Linux 上同样跑通 4 例固定测试与两臂基线，具体数字以该次 run 的 artifact / `baseline_report.json` 为准，不写死在文档里。

**边界（如实写）**：验证的是「受限子进程 + 系统限额 + 行为审计钩子」这套实现的 POSIX 分支正确性；Job Object 与 rlimit 不是同一种机制，本验证**不把它等同于容器级隔离**。

## 十五、提交文档与真实进化留档（2026-12-19）

- `项目文档.md` 是课程「五、项目提交清单」要求的**唯一项目文档**，按 8 项组织；正文实测数字由 `evals/build_submission_doc.py` 从本机库、评测报告与状态接口读出，附录 A（3 份 SKILL.md 全文，467 行）与附录 B（`app/**/*.py` + `run_cli.py` 共 35 个文件全文）由脚本拼接，**不手抄、不删节**。运行 `python evals/build_submission_doc.py` 可复跑复算。
- `evals/evolution_evidence.py` 把 `data/evolution/` 三份留档与 `/api/evolution/status` 导出为 `evals/evolution_evidence/`：`snapshot_{episodes,history,state,status}.json`、`evidence_manifest.json`（含每个文件 sha256 前 16 位）、`evolution_report.md`；同目录另有两轮 HTTP 往返、回滚与双版本批改的原始响应。
- 第 7 项「完整任务日志」由真实任务 `tf_b3b0082a61` 的 `taskflow_events`（7 条）+ `approvals` + `runs`/`sandbox_jobs` 汇总，HTTP 证据为 `log_task_*.json`。
- 第 4 项补齐架构图 / 时序图（mermaid）、11 项 `PERMISSIONS` 权限表与 SOP 对照表；第 3 项的**干净环境启动实测已完成**（见第十六节），文档 ⏳ 清零。
- 验收：216 项单测通过（新增 `tests/test_evolution_holdout.py` 10 项、`tests/test_evolution_thresholds.py` 11 项、`tests/test_llm_quota.py` 9 项）、审计探针 10.00 PASS、校准门禁 exit=0、8765 `/api/health` 200；`/api/evolution/status` 的 `holdout` 段为 `n=15, κ=0.8611, pass=true`，`versions=[1,2]`。
- **边界（如实写）**：进化证据与文档均为自评，金标/第二评分器是规则或 AI 标注，无真人双评；评估门已设成本 / 延迟 / 调用次数阈值（见第八节），但阈值是设定的上限、不是真人评测；沙箱仍非容器级隔离。最终成绩以老师/助教复核为准。

## 十六、干净环境实测与交付资产加固（2026-12-19 收尾）

- **干净环境实测**：全新 venv（Python 3.13.14）+ 仓库副本（排除 `data/` 与 `.git`），按文档三节命令跑 `demo`、服务（8799）、完整任务链。首次 `pip install` 真实失败：`rapidocr-onnxruntime>=1.3` 在 3.13 无可用版本（最高 1.2.3 且要求 <3.13）；`requirements.txt` 改用 PEP 508 标记 `>=1.2,<1.3 ; python_version < "3.13"`，OCR 明确为可选依赖（`docparse.py` 延迟导入，缺失时 `OCR_UNAVAILABLE` 降级），`tests/test_docparse.py` 的 OCR 用例随之 `skipUnless` 可选包。修复后装 38 个包、当时 205 项单测 OK（skipped=1）、`/api/health` ok、任务 `tf_6d37e4fc40` 到 `closed`（7 条事件、审核 pass 10 项检查、5 知识点/10 题、批准 `ap_d16d4773a7`）。
- 原始日志、HTTP 响应与 `clean_env_report.json` 在 `evals/clean_env_evidence/`；`evals/collect_clean_env_evidence.py` 从这些文件实时汇总，文档三节的实测表与「任务编号 / 角色活动 / 工具调用 / 错误」由它驱动，**不手抄、不预填**。
- **附录 A 可复现**：3 份 SKILL.md 逐字快照进 `skills/`（sha256 与本机用户级技能目录一致），`build_submission_doc.py` 优先读仓库快照、本机路径回退；`evals/check_submission_assets.py` 校验证据清单 sha256 与文档八节 / 附录 A(3) / 附录 B(≥35) / 代码块配对 / 无 ⏳。
- `evolution_evidence.py` 修了清单自引用哈希：`files` 只锁不可变证据，含时间戳的清单自身与报告不列入；重跑后 20 个证据文件 sha256 全对。
- CI 新增 `submission-doc` job（第三个），在 Linux 干净环境复跑文档生成与资产自检；现有 `test` / `sandbox-posix` 两 job 不动。
- **边界（如实写）**：干净环境用的是 Python 3.13，OCR 可选依赖被跳过（CI 用 3.11 会安装）；这不是容器级隔离，也不是真人双评。

## 十七、按课程量表复评后的梯度收尾（2026-12-19 夜）

- 依 `@skill pingfen-yyx` 临时评价模式按课程 PDF「六、评分规则」逐维评分卡：**91.5/100（基础 87/95 + 选做 4.5/5），自评 L0，保守区间 88~91.5，待老师/助教复核**。扣分集中在「全局调用/预算配额」与「远端 CI 未闭环」两处。
- **全局配额落地**：`app/llm.py` 加 `DAILY_CALL_LIMIT=300`（`MULTIAGENT_DAILY_CALL_LIMIT` 可覆盖）、`LLMQuotaExceeded` 与 `usage()`；`store.py` 加 `model_calls` 表按本地日记账，L1 编排器注入 SQLite ledger；超限由 HTTP 层返回**真实 429** + `error_code=DAILY_CALL_LIMIT`，不降级、不静默转离线；`GET /api/llm/quota` 可观察。文档四节补「协作机制四项限制」表（`调用次数 / 耗时 / 预算 / 质量返工停止`）。
- **独立安全阈值**：`gate.py` 加 `MAX_HARD_VIOLATIONS=0` 与 `audit_review` 参数，`hard_count` 取自 `auditor.review`，超标写可读拒绝原因；`threshold_limits()` 为单源，κ 口径不变。
- **文档生成三处拼接修复**：`_slim_detail()` 输出闭合 JSON（不再硬截断 110 字）、三节错误/降级合并成一段、依赖行过滤 `#` 注释；另补「真实使用记录」（谁用/跑了什么/输出被采纳，全部来自本机留痕，明确无第三方试用）。`项目文档.md` 复跑后八节齐全、⏳=0、4-fence 76 配对、资产自检 OK。
- **CI 闭环（已实测）**：`git push` 成功（`d80d24e..17d1e0f`、`17d1e0f..35bec95`），期间代理仍间歇 `CONNECT tunnel failed 502` / `schannel missing close_notify`，用有限重试（第 4 次成功）解决。run `50486275099` 的 `submission-doc` 在「Rebuild the single project document」失败：CI 干净环境新建的库不含取证任务 `tf_b3b0082a61`，`_task_log()` 里 `dict(None)` 直接 TypeError。修法：库里查不到任务时回退到随仓库提交的真实 HTTP 响应 `log_task_detail.json` / `log_task_approve.json`，并让 `_slim_detail()` 同时吃 JSON 字符串与 dict；本地用「排除 data/ 的仓库副本 + 新建库」模拟 CI 验证通过。**run `50487433179` 三 job 全绿**（`test` / `sandbox-posix` / `submission-doc`），文档五节据此换成该绿 run 号。
- **教训**：凡「从本机库取证」的文档生成步骤，必须能在空库上回退到已提交的证据文件，否则 Linux CI 必红；本机跑通不等于干净环境跑通。
