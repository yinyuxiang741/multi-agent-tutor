# 多级学习智能体（multi-agent-tutor）

输入一份学习资料（可直接插入 PDF / Word / PPTX / Excel / 图片，也可粘贴文字）→ 自动拆知识点 → 按知识点出「挖空题 + 定向题」→ 学生作答 → 批改 + 错因 + 提示 → 按掌握度排学习计划。
由 **1 个总控（L1）+ 6 个子智能体（L2）** 组成，每个子智能体只干一件事。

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
76 项：`test_pipeline.py` 17 项（离线抽取/引文校验、四类题型、批改、全流程、模型降级/幻觉拒收/合格输出采用、HTTP 冒烟）+ `test_docparse.py` 20 项（PDF/Word/PPTX/Excel/CSV/HTML/文本/图片 OCR、内嵌图片 OCR、不支持/空/损坏/超大文件报错、旧库自动补 `source` 列、文件入库全流程、预览不写库、上传与解析 HTTP 接口）+ `test_evals.py` 9 项（Golden Set 结构、校准门禁、批改边界、审计探针）+ `test_registry.py` 8 项（单点注册新格式/新子智能体、注册表覆盖全部扩展名、未注册报错）+ `test_quality.py` 18 项（乱码识别、断行还原、表格行/表头/目录噪声过滤、知识点数量与先修关系、题目可读性：概念辨认题/判断换词/挖空不泄题、入库保留先修关系）+ `test_limits.py` 4 项（100 万字符上限）。

## 五、目录

```
multi-agent-tutor/
├── run_cli.py              命令行入口（demo / file / serve）
├── app/
│   ├── contracts.py        校验与错误码
│   ├── offline_nlp.py      离线规则：抽取 / 出题 / 批改 / 规划 / 讲解
│   ├── docparse.py         多格式解析：PDF/Word/PPTX/Excel/CSV/HTML/文本 + OCR（PARSERS 注册表）
│   ├── llm.py              模型客户端（OpenAI 兼容，失败熔断）
│   ├── store.py            SQLite 存储（资料表带 source 来源字段）
│   ├── orchestrator.py     L1 总控
│   ├── server.py           FastAPI
│   ├── agents/             6 个子智能体（loader / material / question / grader / planner / tutor；AGENTS 注册表）
│   └── static/index.html   单页工作台
├── tests/                  test_pipeline / test_docparse / test_evals / test_registry / test_quality / test_limits（76 项）
├── evals/                  审计探针 + 批改 Golden Set + 留出集 + 校准脚本
├── .github/workflows/      ci.yml（单测 + 校准门禁 + 审计探针）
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

学生每次批改后可以点「有用 / 这题判错了」，系统把这次交互折成一个 0~1 的奖励分，低分或硬违规自动进入反思，产出可执行的教训，再生成候选策略过评估门；只有「投诉题被修好、Golden Set 零回退、κ 不低于 0.75」才允许晋升，每个版本留快照，可一键回滚。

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
- 评估门（全部满足才晋升）：① 投诉题用候选策略重判变成 `correct`；② Golden Set 原来对的题零回退；③ 正确数不低于基线且加权 κ ≥ 0.75；④ 没有目标题时必须多对至少 1 题。
- 拒绝也留痕：`history.jsonl` 记录每次候选的策略与拒绝原因；同一教训累计 2 次未通过则标 `rejected`，再次被投诉会重新打开。

### 落盘与接口

- 状态目录 `data/evolution/`（`MULTIAGENT_EVOLUTION_DIR` 可覆盖）：`state.json`（当前版本 + 全部历史版本 + 教训台账）、`episodes.jsonl`（奖励记录，只追加）、`history.jsonl`（晋升/拒绝/回滚，只追加）。
- `GET /api/evolution/status` · `POST /api/evolution/feedback`（`useful|useless|dispute`）· `POST /api/evolution/cycle` · `POST /api/evolution/rollback`（`{version}`）。
- CLI：`python run_cli.py evolve status | cycle | rollback --version N`（可加 `--json`、`--dir`）。
- 批改子智能体（`app/agents/grader_agent.py`）每次批改读当前生效策略；没跑过迭代时就是默认规则，与旧版行为一致。
- 工作台左侧「自我迭代」卡片显示当前版本、奖励记录数、待处理教训数；「跑一轮」触发反思 + 迭代；批改结果下方有「有用 / 这题判错了」反馈按钮。
- 测试：`tests/test_evolution.py` 24 项（奖励 / 白名单 / 提取 / 评估门 / 晋升与回滚 / 幂等），全量 100 项。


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
- 测试：`tests/test_platform.py` 13 项（技能生成/重复/过薄/非法名、四模式、总览结构、HTTP 冒烟），全量 113 项。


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
- 新表全部建在同一个 `data/agent.db`：`mistakes` / `study_sessions` / `tasks` / `notes` / `kp_chat`。
- 页面九个视图（同一页左侧导航切换，支持 `#today` `#study` `#kps` `#review` `#tasks` `#assistant` `#skills` `#team` `#evo` 深链）：今天 / 资料与练习 / 知识点对话 / 错题复习 / 待办 / 学科助手 / 学科技能 / 专家团 / 自我迭代。保留 `/tutor` 作为别名，指向同一页。

### 接口一览（融合层）

`GET /api/fused/today` · `GET /api/fused/agents` · `POST /api/fused/study/tick` · `GET /api/fused/study/stats` · `GET /api/fused/mistakes?due=1` · `POST /api/fused/mistakes/{id}/master` · `DELETE /api/fused/mistakes/{id}` · `GET|POST /api/fused/tasks` · `PATCH|DELETE /api/fused/tasks/{id}` · `GET|POST /api/fused/notes` · `DELETE /api/fused/notes/{id}` · `GET /api/fused/kps` · `GET|DELETE /api/fused/kps/{kp}/chat` · `POST /api/fused/kps/{kp}/ask`

### 知识点对话（`app/kp_chat.py`，补回）

- 每节一条独立会话：`kp_chat(kp_id, role, content, mode, created_at)`，`DELETE /api/fused/kps/{kp}/chat` 只清对话、不动知识点。
- 有模型：system 注入「知识点事实（名称/核心概念/书上原文/难度/先修）」+ 最近 6 轮历史 + 这一问；**事实由系统给，不让模型回忆**。
- 没模型 / 模型 502：自动用原文 + `offline_nlp.explain_kp` 拼规则回答（`origin=rule, degraded=true`），泛问（「是什么意思」）直接讲，问偏了就说「资料里没找到」；`MULTIAGENT_LLM_MODE=http` 时不降级，抛 503 `LLM_UNAVAILABLE`。失败不落库，前端把问题撤回输入框。
- 前端：顶部状态行如实标「模型通道在线 / 当前离线 / 刚才模型没连上已兜底」；卡片含上一节/下一节/练一练；「资料与练习」的知识点卡也多了一个「和它聊 →」直达入口。

### 测试与验证

- `tests/test_fusion.py` 15 项（错题间隔晋升与重置、计时封顶、待办校验、记录、今日建议与备选、11 个智能体清单、HTTP 闭环、`/learn/` 已下线）；`tests/test_kp_chat.py` 10 项（离线兜底只用原文、问偏了承认没写、模型带事实与历史上下文、模型挂了降级、http 模式 503 不落库、空问 400/未知知识点 404、清空不动知识点、索引分组与计数、HTTP 往返、页面含放大/恢复）；全量 **138 项通过**；审计探针 10.00 PASS。
- 用 Edge（playwright-core 无头）在 8765 上实测：展开卡片 → Enter 发问 → 轮数变 1 → 「⤢ 放大」进全屏层（卡宽 1040px、无横向溢出、背景锁滚）→ 放大态继续发问 → 「⤡ 恢复」回到列表第 1 位且按钮复原 → 刷新后 4 条消息仍在（2 轮）→ 全部展开/收起 → Esc 关放大 → 切视图不残留放大层；JS 报错 0。
