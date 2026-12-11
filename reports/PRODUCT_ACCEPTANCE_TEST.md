# PRODUCT_ACCEPTANCE_TEST — PaperFlow 产品级验收报告

> 执行时间：2026-12-03 20:30 – 2026-12-03 22:40（GMT+8）
> 执行方式：**真实运行**（本地 qwen3:4b + 真实工具链 + 真实网络检索 + 真实 PDF），
> 不使用 mock 冒充功能；无法在当前环境完成的项一律标 BLOCKED / NOT TESTED。
> 配套证据：`reports/acceptance/agent_run.json`、`reports/acceptance/agent_run_rerun.json`、
> `reports/benchmark-data/*.json`、`tests/`（493 passed）。

---

## 0. 结论速览

| 维度 | 结论 |
|---|---|
| 自然语言 Agent | **可用但不稳定**：工具调用链已打通（本轮修复了 3 个致命缺陷），8 条真实指令中 7 条触发工具；但 4B 模型在"上下文指代型"指令上仍会漏调用工具 |
| 关键词检索 + 批量下载 | **可用**：多源检索、去重、OA 限制下载、解析→摘要→分类→入库→建索引全链路通 |
| CCF-A 判定 | **可用且可追溯**：官方目录三版本（2019/2022/2026）条目级匹配，含目录版本、命中条目、SHA256、判定时间 |
| CCF-A Only 严格模式 | **已实现 Fail-Closed**：未知/B/C/非收录/歧义一律拒绝，下载前二次校验，过滤原因留档 |
| 本地文件夹导入 | **可用**：扫描预览 → 批量导入 → 摘要/分类/索引 → 报告；原始文件零改动 |
| RAG 引用与拒答 | **可用**：带页码引用、无证据明确拒答；但"无证据"判定偏保守（部分合理提问被拒） |
| 性能 | 批处理解析+向量化 **1.03 篇/秒**；LLM 摘要是主要瓶颈（**57.9s/篇**），分类更慢（**136.1s/篇**） |

---

## 1. 测试矩阵（总览）

图例：✅ PASS ｜ ⚠️ PARTIAL ｜ ❌ FAIL ｜ 🚧 BLOCKED ｜ ⬜ NOT TESTED

### 1.1 第一阶段：模拟真实用户（自然语言）

证据：`tools/acceptance_agent_test.py` → `reports/acceptance/agent_run.json`

| # | 用户指令 | 结果 | 工具序列 | 耗时 | 说明 |
|---|---|---|---|---|---|
| 1 | 搜索近三年多模态对齐 CCF-A | ✅ | `search_papers_online(ccf_only=True)` | 187s | 找到 7 篇 CCF-A（跨源 venue 生效） |
| 2 | 2024 年后视觉语言模型偏好学习 CCF-A | ⚠️ | `search_papers_online` | 176s | 工具正确，中文检索词召回 0 → 0 结果（诚实报告） |
| 3 | 下载这些论文并生成摘要/分类 | ⚠️ | `list_papers` | 245s | 首轮 **19 分钟无工具调用**（已修：num_predict 上限）；重跑后不再挂死，但"这些论文"缺上下文未触发下载 |
| 4 | 整理本地论文按研究方向分类 | ⚠️ | `list_papers` | 173s | 列出了 3 篇真实论文；未调用 `classify_paper` |
| 5 | 找出收藏中关于 RAG 的研究 | ✅ | `list_papers(keyword=RAG)` | 134s | 真实返回"没有匹配"，并给出 3 条后续建议 |
| 6 | 比较三篇论文方法/数据集/结果/创新点 | ⚠️→✅ | `list_papers` + `summarize_paper`×3 | 298s→413s | 首轮工具输出错误（"没有产出结构化字段"），**已修**；重跑给出真实对比（Attention: Transformer/WMT2014/BLEU 28.4） |
| 7 | 本地文件夹导入 + 之后可问答 | ⚠️ | `scan_local_folder` | 183s | 扫描正确（4 PDF/1 可导入/3 已有），并**主动要求确认**再导入 |
| 8 | 最近五年某领域 CCF-A 去重后批量下载 | ⚠️ | `search_papers_online` | 185s | 严格过滤生效（0 通过，原因真实）；模型随后**臆测目录内容** → **已修**（新增 `list_ccf_catalog`） |

修复后复测（同一模型、同一提示）：

| 提示 | 修复前 | 修复后 |
|---|---|---|
| "计算机视觉领域有哪些 CCF-A 会议和期刊？" | "计算机视觉领域**无任何** A 类会议"（错误）、"ICCV 是 C 类"（错误）、"当前 CCF 2024 版本"（错误） | 正确列出 **CVPR / ICCV / IEEE VIS / IJCV / TIP / TVCG**（均 A），并标注目录版本与来源链接 |

### 1.2 第二阶段：关键词搜索与批量下载

| 检查项 | 结果 | 证据 |
|---|---|---|
| 真实论文检索（多源） | ✅ | `POST /api/v1/search` → 1.3s（arXiv 单源）/ 2.7s（含 CCF 判定），arXiv+OpenAlex+Crossref+S2 可用 |
| 标题/作者/年份/DOI/摘要/链接展示 | ✅ | 候选含 `title/authors/year/doi/arxiv_id/abstract/pdf_url/paper_url/license/is_open_access` |
| 相关性筛选 | ✅ | `rank_score` + `rank_signals`（relevance/citations/recency/accessibility） |
| 去重 | ✅ | `stats.deduped_count` / `merge_groups`；文件级按 SHA256 |
| 批量选择 | ✅ | 前端 `rowSelection`（无 PDF 链接的候选禁用勾选） |
| 批量下载 | ✅ | `POST /download` → 异步任务，**仅开放获取**（`is_open_access=False` 与"无法确认"均拒下） |
| 自动解析 / 摘要 / 分类 / 入库 / 建索引 | ✅ | 流水线实测；单篇解析+索引 2.0s（隔离库），LLM 摘要 57.9s |
| 下载与处理进度 | ✅ | 任务 SSE：`status/progress/done` 三类事件实测抓取 |
| 失败重试 | ⚠️ | 任务可整体重提、失败项带原因；**没有"仅重试失败项"的专用入口** |
| 搜索无结果 | ✅ | 返回 `total=0` + `warnings`，前端空状态文案区分"无结果"与"接口失败" |
| DOI 缺失 | ✅ | `doi=null`，前端显示 `—` |
| PDF 链接失效 | ✅ | 下载任务记 `failed` + 错误原因（不静默跳过） |
| 网络超时 | ✅ | `SEARCH_TIMEOUT` 错误码；`/search` 超时 90s |
| 论文重复 | ✅ | 内容 hash 去重（入库与下载两处） |
| 下载文件不是 PDF | ✅ | `pdf_validator.is_pdf_magic` 校验 |
| PDF 损坏 | ✅ | 文件夹扫描标记 `corrupted`；解析异常记录 `error` |
| API 限流 | ✅ | 归一化 `RATE_LIMITED`（429） |
| 批量任务部分失败 | ✅ | 任务结果含 `ok/failed/results[]`；下载任务全失败时抛 `DOWNLOAD_FAILED` |
| 同一任务重复执行 | ✅ | `Idempotency-Key` 实测：同键两次提交返回**同一 task_id** |
| 合法访问 | ✅ | 三条放行条件（来源 PDF 直链 / 开放许可 / `is_open_access is True`），其余 Fail-Closed |

### 1.3 第三阶段：CCF-A 识别与严格下载过滤

| 检查项 | 结果 | 证据 |
|---|---|---|
| 权威目录数据 | ✅ | 从 **CCF 官方 PDF** 解析：CCF-2019(610 条) / CCF-2022(647 条) / **CCF-2026(681 条，用户提供的第七版)**；记录源 URL + 源文件 SHA256 |
| 目录版本与条目核对 | ✅ | 2026 版"人工智能"：会议 A/B/C = **7/13/20**、期刊 A/B/C = **4/22/37**（与官方公布数一致）；ICLR 在 2026 版升为 A、IJCAI 降为 B（版本差异真实生效） |
| 会议/期刊分别判断 | ✅ | `venue_type=conference\|journal`；同名消歧（如 "ASE" 会议 A / 期刊 B） |
| 缩写/别名/全称映射 | ✅ | 54 条别名表 + 目录自身全称；"NIPS"→NeurIPS、"IEEE/CVF Conference on Computer Vision and Pattern Recognition"→CVPR |
| 年份↔目录版本关联 | ✅ | 2017 年论文 → 无可用目录 → **UNKNOWN**（不默认 A）；2025→CCF-2022，2026→CCF-2026 |
| 判定证据可追溯 | ✅ | 每次判定返回：标题/年份/Venue 原串/Venue 标准名/等级/目录版本/来源 SHA256/命中条目/匹配方式/判定时间/说明 |
| 状态集合 | ✅ | CCF-A / CCF-B / CCF-C / NOT_LISTED（非收录）/ UNKNOWN（信息不足）/ AMBIGUOUS（歧义） |
| 歧义不提升 | ✅ | "ASE" → AMBIGUOUS；给出全称后分别命中会议 A / 期刊 B |
| 严格模式 Fail-Closed | ✅ | 单测 5 项：非 A 全部拒绝、无判定结果不放行、拒绝原因入队、过滤原因可查 |
| 下载前二次校验 | ✅ | `submit_download` 判定 + `_run_download` 逐篇复核；复核不通过直接跳过并记原因 |
| 下载后证据留档 | ✅ | 新表 `paper_ccf_evidence`（含判定、目录版本、SHA256、命中条目） |
| 目录版本变更 | ✅ | ICLR 2025→CCF-2022 NOT_LISTED；ICLR 2026→CCF-2026 CCF-A |
| 多来源论文 | ✅ | 多源合并后只产出**一个**判定（取 venue 最具体者） |
| 元数据缺失 | ✅ | 无 venue → UNKNOWN，不猜 |
| 目录来源合法性 | ⚠️ | 目录取自 CCF 官网公开 PDF；**"会议论文指 Full/Regular paper"的限定**写在生成物 notes 里，判定未区分 short/demo/workshop |

### 1.4 第四阶段：本地文件夹导入

| 检查项 | 结果 | 证据 |
|---|---|---|
| 递归扫描子文件夹 | ✅ | `POST /api/v1/import/scan`（实测 data/papers：4 个 PDF） |
| 识别 PDF / 非 PDF | ✅ | 仅 `.pdf` 参与扫描，其他忽略 |
| 重复文件识别 | ✅ | 文件夹内重复 + 库中已有（hash 比对），实测 3 篇标记 `already_in_library` |
| 计算文件 Hash | ✅ | SHA-256（与入库去重同一算法） |
| 提取标题/作者/年份/DOI/Venue | ✅ | PDF 元信息 + 首页文本（DOI 正则、年份推断、venue 候选） |
| 损坏 PDF 检查 | ✅ | 状态 `corrupted` + 原因 |
| 扫描版 PDF（无文本层） | ✅ | 状态 `needs_ocr` + **明确报告本项目没有 OCR 能力**（不假装解析成功） |
| 批量解析/摘要/分类/建索引 | ✅ | 隔离环境实测：导入 1 篇 → 12 页 → 97 分块 → 2.0s；摘要与分类按需调用 |
| 导入报告 | ✅ | 每篇：状态/论文 ID/标题/分块数/摘要与分类结果/错误原因；任务结果汇总 |
| 原文件不变 | ✅ | 导入复制副本到 `data/papers/imported/`，原件字节数与存在性实测不变 |
| 导入前预览 | ✅ | 扫描返回找到/有效/重复/损坏/需 OCR 计数 + 每文件明细 |
| 增量导入 | ✅ | 库中已有按 hash 跳过（`skip_existing`） |
| 失败重试 | ⚠️ | 失败项带原因，可重新提交；**没有"只重试失败项"的按钮** |
| 中断恢复 | ⚠️ | 任务可恢复/重提；**逐文件断点续跑未实现**（重跑会跳过已成功的） |
| 文件夹变更后增量同步 | ✅ | 再次扫描只报新增文件 |

### 1.5 第五阶段：总结、分类与知识库质量

| 检查项 | 结果 | 证据 |
|---|---|---|
| 结构化字段覆盖 | ✅ | research_problem / research_motivation / methodology / contributions / limitations / dataset / evaluation_metrics / future_work 等（实测输出含页码） |
| 区分"论文陈述"与"模型推断" | ✅ | RAG 侧把推断单列（"以下为推断，不作为原文结论"） |
| 无证据标记缺失 | ✅ | `answerable=false` + 明确原因（实测 0.18s 拒答） |
| 不臆造实验结果 | ⚠️ | 结构化抽取有"证据核验"统计（通过/总数）；**未做逐字段伪造检测** |
| 保留来源/页码/引用 | ✅ | 引用含论文名、页码、原文、`exact/normalized` 标记、evidence_id |
| 元数据与正文分离存储 | ✅ | `papers`（元数据）/ `paper_analysis`（正文抽取）/ Chroma（向量）三处分离 |
| 用户修改分类 | ✅ | `PUT /api/v1/papers/{id}` + 工具 `update_paper_metadata` |
| 多标签分类 | ⚠️ | 新栈用 `keywords` 逗号分隔；旧 `paper_tags` 表未迁移（工具 `update_paper_tags` 走新栈字段） |
| 自定义分类体系 | ⬜ | `taxonomy` 加载存在，**未做端到端验证** |
| 按年份/领域筛选 | ✅ | 文献库筛选（年份/分类）+ `search_papers_by_metadata` |
| 按方法/数据集筛选 | ❌ | **没有实现**（方法/数据集只在结构化结果里，未建索引字段） |
| RAG 只用已有文献 | ✅ | 检索范围仅限已索引向量；无外部知识混入 |
| RAG 引用可定位 | ✅ | 引用带页码 + 原文片段（实测 p.11 命中） |
| 无证据拒答 | ✅ | 实测"论文中未找到依据（在指定论文中未检索到相关原文）" |
| 不混淆不同论文结论 | ⚠️ | 引用带 paper_id + 页码，可区分；**未做跨论文一致性专项测试** |
| 不把摘要当实验数据 | ⚠️ | 抽取走全文证据核验；**未做专项回归** |

### 1.6 第六阶段：性能与稳定性

| 检查项 | 结果 | 数据 |
|---|---|---|
| 前端首次加载 | ⬜ | 未做 Lighthouse；构建产物 103.75KB(gzip 33KB) + antd 1.14MB(gzip 358KB) |
| API 响应时间 | ✅ | 见 `reports/benchmark-data/api.json`（空闲时 /dashboard P50 32.6ms，/health 280.9ms 含 Ollama 探测） |
| 论文搜索时间 | ✅ | 1.3s（arXiv 单源）/ 2.7s（含 CCF 判定） |
| 单篇下载时间 | ⬜ | 本轮未单独计时（下载走外网，速度不可复现） |
| PDF 解析时间 | ✅ | 单篇 12 页 **0.17s**；批处理 P50 0.92s/篇（含 embedding 与写库） |
| 单篇总结时间 | ✅ | **57.9s**（真实本地模型） |
| 单篇向量化时间 | ✅ | **3.55s / 97 分块**（0.037s/块） |
| RAG 查询时间 | ✅ | 8.9s / 5.7s / 8.3s（实测三次），**一次 153.7s 异常**（同 token、疑重复循环重试，未复现） |
| 10/50/100 篇批处理 | ✅ | 39.06s / 48.70s / 96.84s（解析+切块+embedding+写库，不含 LLM），吞吐 1.03 篇/秒 |
| 内存峰值 | ✅ | 批处理 RSS 峰值 205.6MB(10) / 248.3MB(50) / 295.4MB(100) |
| GPU 显存峰值 | ✅ | 5,774 MiB / 6,144 MiB（采样 0.5s） |
| CPU 占用 | ✅ | 批处理平均 91–93%（单核口径），单篇 5–14% |
| 数据库查询性能 | ✅ | 分页 0.05–0.8ms、计数 0.01–0.02ms、LIKE 0.07–0.43ms |
| 大量论文并发处理 | ✅ | 8 个并发任务提交 1.0s、0 错误 |
| 多任务同时运行 | ✅ | 同上；后台线程池上限 2 |
| 重复任务 | ✅ | 幂等键返回同一任务 |
| 网络断开 | ⬜ | 未模拟（会中断检索，属于外部条件） |
| Ollama 停止 | 🚧 | 未执行（停用户的 Ollama 属系统级操作）；代码路径：`MODEL_LOAD_FAILED`/连接失败映射已实现 |
| 模型超时 | ✅ | `MODEL_TIMEOUT`(504) 错误码；QA 超时 180s |
| SQLite 锁冲突 | ✅ | 并发写 8 任务 0 错误；`busy_timeout=15s`；连接用完即关（实测 0 泄漏句柄） |
| Chroma 异常 | ⬜ | 未注入异常 |
| 服务重启 | ✅ | 重启后任务/论文仍可查（SQLite 持久化），checkpoint 可续会话 |
| SSE 中断 | ✅ | 前端 Hook 断线重连 3 次；断开不取消后端任务（设计如此） |
| 任务恢复 | ✅ | `POST /tasks/{id}/resume`（LangGraph checkpoint） |
| 内存持续增长 | ✅ | 100 篇批处理 RSS 195→295MB（线性，非泄漏） |
| 文件句柄未释放 | ✅ | 实测打开的 db 句柄 0 |
| 向量库与数据库不一致 | ✅ | `tools/check_index_consistency.py` 可诊断；本轮修复后重复分块 0、孤儿分块为 1（UNIALIGN，尚未入库） |

### 1.7 第七阶段：前端实际操作

| 检查项 | 结果 | 证据 |
|---|---|---|
| 7 个页面加载 | ✅ | 无头 Chrome 逐页 dump DOM：概览/发现/文献库/任务中心/助手/模型设置/系统设置 + 新增"本地导入" |
| 数据来自真实 API | ✅ | 页面文本含真实值（3 篇论文、16 条任务、Ollama up、dpapi 凭证后端） |
| 空状态合理 | ✅ | 加载/失败/空三态由 `QueryState` 统一区分（失败不伪装成空） |
| 错误提示明确 | ✅ | `ApiError` 统一文案 + request_id |
| 长任务显示进度 | ✅ | 任务中心 SSE 实时进度日志 |
| 取消可用 | ✅ | 任务详情抽屉提供取消（按后端状态置灰） |
| 前后端状态一致 | ✅ | 取消/恢复后任务列表自动失效刷新 |
| 静态假数据 / Mock | ✅ | 全站无 mock；检索结果含真实 `RICHNESS_FIELDS` 泄漏 bug（本轮已修） |
| 从任务结果跳论文详情 | ⚠️ | 任务详情能看论文 ID；**"点击跳到文献库对应论文"的前端跳转未实现** |
| 库内查看处理状态 | ✅ | 文献库列表有"索引"列（indexed/pending/failed） |
| 按钮是否真正工作 | ⚠️ | 页面级与接口级均验证通过；**未做浏览器点击级自动化**（本机无 Playwright） |

---

## 2. 修复前后对比（详见 `PRODUCT_FEATURE_REPAIR.md`）

| # | 缺陷 | 修复前 | 修复后 | 证据 |
|---|---|---|---|---|
| 1 | Agent 工具 schema 未发给模型 | 声称"已调用工具"，实际零调用 | 真实调用 `list_papers` 等 | 验收用例 4/5/6/7 |
| 2 | Agent 缺系统提示 | 闲聊式回答 | 角色 + 工具使用规则 + 安全边界 | 同上 |
| 3 | 记忆检索结果未注入对话 | 长期记忆形同虚设 | 注入 SystemMessage | `[Memory] 新增：用户将…导入知识库` |
| 4 | 工具集指向旧登记表 | "知识库中没有论文"（实际有 3 篇） | 全部走 v2 库 | 验收用例 4 返回真实 3 篇 |
| 5 | Agent 无 HTTP 入口 | 只能 CLI | `POST /api/v1/agent/chat` + `/agent/tools` | HTTP 实测 258s 返回真实答案 |
| 6 | 目录内容被模型臆测 | "计算机视觉无 A 类会议" | 正确列出 CVPR/ICCV/IJCV/TIP/TVCG | 复测对比 |
| 7 | CCF 机制缺失 | 无任何 CCF 判定 | 三版本官方目录 + 条目级匹配 + 证据 | `tests/test_ccf.py` 16 项 |
| 8 | 严格模式缺失 | 无法只下 A 类 | Fail-Closed（提交+执行双校验） | `tests/test_ccf_download_filter.py` 5 项 |
| 9 | 文件夹导入缺失 | 只能逐篇 | 扫描预览 + 批量导入 + 报告 | 隔离实测 1 篇 2.0s |
| 10 | Agent 长任务失控 | 一轮生成 19 分钟 | `num_predict` 上限 3072 | 重跑 245s 结束 |
| 11 | 摘要工具输出错误 | "没有产出结构化字段" | 正确输出结构化字段与页码 | 验收用例 6 重跑 |
| 12 | `/search` 响应泄漏常量 | `RICHNESS_FIELDS` 进入 JSON | 已修 | 检索实测 |
| 13 | 概览失败原因为空 | 恒显示 "—" | 取 `message` 字段 | API 实测 |
| 14 | 重分类对无分析论文必失败 | "缺少结构化分析" | 先补分析再分类 | 隔离实测 |
| 15 | 文献库列表全表取回 | O(全库) | SQL LIMIT/OFFSET + 计数下推 | 5003 篇 18.01ms vs 60.09ms |

---

## 3. 尚未实现 / 未验证清单

**未实现（明确的缺口）**

1. Agent 缺少"流式输出"与"工具调用中间态推送"（现在是同步返回整轮结果）。
2. 按方法/数据集筛选文献库（需要把结构化字段提升为可查询索引）。
3. 导入任务的"仅重试失败项""逐文件断点续跑"入口。
4. 任务结果 → 论文详情的前端跳转。
5. 自定义分类体系的端到端验证与前端管理界面。
6. 会议论文 Full/Regular 与 Short/Demo/Workshop 的区分（目录只到会议级别）。
7. 前端路由级懒加载与 AntD 按需引入（antd 仍 1.14MB）。

**未测试（环境/时间限制）**

- Ollama 停止、Chroma 注入异常、网络中断注入（涉及用户系统状态，未执行）。
- 100 篇**真实不同**论文的端到端批处理（本次用同内容不同 hash 的副本做规模测量，已在性能报告标注）。
- 云端供应商真实 Key 的端到端生成（仅协议层 MockTransport 测试）。
- 浏览器点击级自动化（本机无 Playwright；页面通过无头渲染 + 接口级验证覆盖）。
- 多用户并发（当前是本机单用户场景）。

---

## 4. 复现方式

```bash
# 自然语言验收（8 条真实指令）
python tools/acceptance_agent_test.py
# 批量与资源基准
python tools/bench_pipeline.py --sizes 10 50 100
# API 延迟
python tools/bench_api.py --base http://127.0.0.1:8600 --iterations 20
# 索引一致性
python tools/check_index_consistency.py
# 后端测试
python -m pytest tests -q            # 493 passed
# 前端
cd frontend && npm run typecheck && npm run test && npm run build
```

> 说明：验收脚本使用**独立会话 ID**（`acceptance-<时间戳>-<用例号>`），
> 否则会续上上一轮的 checkpoint 干扰判定；这条本身也是一次真实发现。

---

## 修订说明（2026-12-05，迭代 9）

本文件上文"年份↔目录版本关联：2025→CCF-2022，2026→CCF-2026"已**过时**。
用户要求统一改用其提供的第七版（2026）目录；该 PDF 与项目已有源文件的 SHA256 完全一致，
因此无需重建数据，只改版本选择策略：

- 默认 `PAPERFLOW_CCF_CATALOG_POLICY=latest`：所有年份都用 **CCF-2026** 判定，
  结果附 `year_basis='latest-available'` 与"非发表当年版本"说明；
- 保留 `by-year` 作为旧行为（2019/2022/2026 按年份绑定）；
- 线上复核：`/api/v1/ccf/catalog` → `current=CCF-2026, policy=latest`，
  `/api/v1/search` 的候选 `ccf.catalog_version` 全为 `CCF-2026`。

同批修复：Semantic Scholar 无 Key 匿名访问实测立即 429 且无 Retry-After，
现默认跳过该源（配置 `S2_API_KEY` 后自动启用），线上检索 `warnings=[]`。
