# DIFY_INTEGRATION_PLAN.md — PaperFlow × Dify 集成计划（Phase 1 设计稿）

- 前置阅读：`PERFORMANCE_AUDIT.md`（现状与实测）、`API_DESIGN.md`（接口契约）、`BOTTLENECK_ANALYSIS.md`（瓶颈编号 B-xx 本文复用）
- 约束：不删除功能、不重建项目、**不迁移核心业务逻辑到 Dify**、不改数据库结构、优化待确认后执行
- 一句话方案：**PaperFlow 保持为唯一业务后端，新增 `app/api/`（FastAPI 壳）暴露 REST/SSE；
  Dify 只负责聊天界面、意图路由、工具调用与知识库召回 UI。**

---

## 1. 现状与目标的差距（为什么不能"直接接"）

| 差距 | 证据 | 对 Dify 的影响 |
|---|---|---|
| 没有 HTTP 层 | 全部入口是 CLI [静态] | Dify 只能靠 HTTP/工具对接 |
| 长任务同步阻塞 | 工具内同步跑全流程 [静态]；单篇 82s [历史] | Agent 回合必超时 |
| 工作流不产出向量 | nodes 无 ingest 调用 [静态] | 入库后 RAG 检索不到（B-03） |
| 冷启动 4–5.5s | [实测] import 计时 | 不能用"每请求起子进程"模式 |
| 工具层重对象反复构造 | PaperManagementService 129ms/次 [实测] | 高频轻操作变慢 |
| 弱删除语义 | `PaperManagementService.delete_paper` 只删 papers 行 [静态] | Agent 删论文会留脏数据 |

结论：先有 API 层（M0–M2），再谈 Dify 配置（M3–M4）。

---

## 2. 集成模式选型

| 模式 | 描述 | 评估 |
|---|---|---|
| A. Dify Workflow 全托管 | 业务逻辑改写为 Dify 工作流节点 | ❌ 违反"不迁移业务逻辑"；双套提示词必然漂移 |
| **B. Chatflow + 工具 API（推荐）** | Dify 做对话/路由/渲染；PaperFlow 工具 API 做全部业务 | ✅ 业务零迁移；Dify 侧只有 OpenAPI 工具描述 |
| C. Agent + External Knowledge | Dify Agent 自主决定调哪个工具；知识库走 /retrieval | ✅ 作为 B 的增强（问答用知识库召回 + 引用 UI） |
| D. 每请求子进程跑 CLI | Dify HTTP 节点直接 `python -m ...` 包装 | ❌ 冷启动 +4–5.5s/请求 [实测]；无流式、无取消 |

**采用 B + C 组合**：

```
Dify Chatflow（UI/路由）
  ├─ 知识库检索节点 ──→ PaperFlow /retrieval（外部知识库 API）
  ├─ 工具: paperflow_search        → POST /search（同步 2–17s）
  ├─ 工具: paperflow_pipeline      → POST /jobs（202，立即返回）
  ├─ 工具: paperflow_job_status    → GET  /jobs/{id}（轮询）
  ├─ 工具: paperflow_library       → GET/DELETE /papers...（管理）
  └─ LLM 节点（Dify 侧模型）        → 仅做意图分类与回答组织，不做抽取/分类
```

Dify 的模型供应商配置为同一个 Ollama（`http://host.docker.internal:11434` 或宿主机 IP）：
意图分类用小参数即可，与 PaperFlow 的 `qwen3:4b` 共存（已实测两模型可同时驻留）。

---

## 3. 分阶段实施计划

### M0 — API 骨架（先决条件，工作量 ~1 天）

新增 `app/api/`（不改既有模块）：

```
app/api/
├── main.py            # FastAPI 实例、生命周期、全局异常
├── deps.py            # API Key 校验、单例 ServiceBundle/Retriever
├── jobs.py            # InProcessJobRegistry + data/api/jobs/*.json
├── schemas.py         # Pydantic 请求/响应模型
└── routers/
    ├── papers.py      # GET /papers, /papers/{id}, /analysis, /file, DELETE, metadata
    ├── search.py      # POST /search
    ├── jobs.py        # POST /jobs, GET /jobs/{id}, GET /jobs/{id}/events (SSE)
    ├── assist.py      # POST /qa (SSE), /compare (job), /papers/{id}/read (job)
    └── retrieval.py   # POST /retrieval（Dify 外部知识库兼容）
```

关键实现点（全部是对现有代码的"调用"，不是重写）：

1. 单例缓存：`@lru_cache` 按 `(db_path, chroma_dir)` 缓存 `ServiceBundle`/`ChromaVectorIndex`/`EvidenceRetriever`
   ——消除 B-08 的 129ms/次与 B-10 的冷启动。
2. Job 执行器：`ThreadPoolExecutor(max_workers=2)`；
   pipeline 任务内部复用 `build_services` + `build_workflow_graph` + `SqliteSaver`，
   `on_event` 回调把 `emit(...)` 文本写进 job.progress 并推 SSE。
3. job_id ↔ LangGraph `thread_id` 一一映射，取消 = 复用 interrupt（checkpoint 已有）。
4. 配置：`PAPERFLOW_API_KEY`、`PAPERFLOW_API_HOST/PORT` 进 `.env`（沿用 `load_env_file` 机制）。

验收标准：

- `curl -H "X-API-Key: ..." POST /search` 返回候选 JSON；
- `POST /jobs kind=pipeline` 202 后，`GET /jobs/{id}` 能看到 `stage=search_papers→...` 推进；
- 进程重启后 `GET /jobs` 仍能列出历史 job（快照）。

### M1 — RAG 与管理接口（~0.5 天）

- `POST /qa` SSE：`QAService.ask` 结果按 evidence → statements → done 事件输出；
- 管理 CRUD：GET 列表/详情、metadata 更新、DELETE（**走 LibraryService.delete**，B-11 的修正同时落地）；
- `POST /papers/{id}/reindex`（2–3s，同步）。

验收：Dify HTTP 节点手工调用 `/qa` 能在聊天里流式看到"事实/推断/拒答"三段结构。

### M2 — Dify Chatflow 搭建（~0.5 天，纯 Dify 配置）

1. 模型供应商：Ollama（Dify 容器需可达宿主机 11434）；
2. Chatflow 结构按 API_DESIGN §5.1（意图路由 + 4 类分支）；
3. 导入 §5.2 的 OpenAPI 工具（3 个工具起步）；
4. 超时/轮询参数按 API_DESIGN §5.3；
5. 回答节点模板：把 `/qa` 的 statements 渲染成
   `**事实**（引文+页码）/ **推断** / 未找到依据` 三段式（与 CLI 渲染一致）。

验收：在 Dify 会话里完成"搜论文 → 入库 → 问这篇论文的方法"全链路。

### M3 — External Knowledge API + pipeline 自动向量化（~1 天）

1. `POST /retrieval` 兼容 Dify 外部知识库（API_DESIGN §3.4），接 `ChromaVectorIndex`；
2. **B-03 补全**：pipeline 的 `save_to_library` 成功后自动 `reindex`（+2–3s/篇），
   使"入库 → 知识库可召回"闭环；该改动在 Phase 2 执行，本阶段只写进计划；
3. Dify 知识库页配置外部 API + `top_k=6`（与 `ask(k=6)` 对齐）。

验收：Dify 知识库测试命中功能返回带 `paper_id/page` 的引用；入库 5 分钟后新论文可召回。

### M4 — 硬化（~1 天，可与优化并行评审）

- 并发限制（job=2）、`Idempotency-Key`、429 语义；
- SSE 心跳与断线重连（Last-Event-ID）；
- 日志：uvicorn access log + job.progress 已够用，等 Phase 2 的 logging 改造统一；
- 部署脚本：`start_api.ps1`（激活 conda 环境 + uvicorn）+ README 更新。

---

## 4. Dify 侧资产清单（全部是配置，不是代码）

| 资产 | 内容 | 来源 |
|---|---|---|
| 模型供应商 | Ollama: qwen3:4b / nomic-embed-text | 环境配置 |
| Chatflow | 意图路由 + 4 分支 + 回答模板 | Dify 画布 |
| 自定义工具 | `paperflow_search` / `paperflow_pipeline` / `paperflow_job_status` / `paperflow_library` | API_DESIGN §5.2 OpenAPI |
| 外部知识库 | knowledge_id=paperflow → `/retrieval` | API_DESIGN §3.4 |
| 系统提示词 | "工具返回的是结构化事实，引用必须保留 paper_id 与页码；拒答文案原样透传" | 新写（仅编排层） |

明确禁止：在 Dify 侧实现检索后处理规则、分类映射、证据校验——这些只存在于 PaperFlow。

---

## 5. 风险与对策

| 风险 | 触发条件 | 对策 |
|---|---|---|
| Ollama 并发排队 | Dify 意图分类与 PaperFlow 抽取同时打满 | Dify 意图分类用小 max_tokens；job 并发=2；`OLLAMA_NUM_PARALLEL` 压测后决定 |
| 显存换页 | 两模型 + Dify 模型同驻留 | 部署时设 `OLLAMA_KEEP_ALIVE`；监控 `ollama ps`；必要时 Dify 侧意图分类改规则 |
| SQLite 锁等待 | 管理/分析并发写 | 写操作应用层串行（job 单队列）；B-09 的 WAL 验证在 Phase 2 |
| SSE 被 Dify 版本限制 | 老版本 Chatflow 不支持流式工具 | 降级为 `/qa` 同步 JSON（整段返回），交互略降级 |
| Chroma 与 SQLite 不一致 | pipeline 中途失败 | 现有 `--health/repair/gc` 诊断已在；job 失败时 API 返回修复建议文案 |
| 用户在 Dify 删论文 | 弱删除产生孤儿（B-11） | API 层 DELETE 强制走 `LibraryService.delete`；M1 一并修正 |

---

## 6. 里程碑与验收总表

| 里程碑 | 交付 | 验收 |
|---|---|---|
| M0 | `app/api/` 骨架 + jobs | curl 全通；SSE 可见阶段推进 |
| M1 | qa/管理接口 + 强删除 | Dify 手工调用出结构化事实 |
| M2 | Dify Chatflow 可用 | 全链路演示：搜索→入库→问答 |
| M3 | /retrieval + pipeline 自动向量化 | 知识库命中新论文；引用带页码 |
| M4 | 限流/幂等/部署脚本 | 并发 2 用户压测无锁等待（<2s 写延迟） |

每阶段独立可回滚：API 层是纯新增，下线 `uvicorn` 即回到 CLI-only 形态，不影响任何既有功能。
