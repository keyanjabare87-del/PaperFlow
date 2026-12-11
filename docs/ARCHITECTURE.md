# 架构说明

> 本文描述**当前代码实际结构**。历史设计文档（`FINAL_ARCHITECTURE.md`、
> `docs/WORKFLOW.md`）仍可参考，但与本文冲突时以代码与本文为准。

---

## 一、分层

```
┌──────────────────────────────────────────────────────────────┐
│ 交互层   React 前端（frontend/）    |  本地运维页 /admin（静态页）   │
│          只做参数收集、调用 API、渲染结果，不含业务逻辑             │
└───────────────────────────┬──────────────────────────────────┘
                            │ HTTP + X-API-Key（可选）
┌───────────────────────────▼──────────────────────────────────┐
│ API 层   app/api/                                            │
│  routers/  → 只做校验、鉴权、信封                                │
│  services/api_service.py → 门面：编排 Service、任务提交          │
│  task_manager / task_store → 异步任务、幂等、取消、恢复           │
│  observability → 结构化事件日志（request_id / task_id）          │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│ 业务层   app/{discovery,download,analysis,classification,      │
│          library,assist,rag,workflow}                         │
│  每个领域一个 Service；Router 不写业务；节点不直接 import 具体实现 │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│ 模型层   app/llm/ + app/models/                               │
│  BaseProvider（统一接口/能力/错误）                              │
│  providers: ollama / openai-compatible / anthropic / gemini    │
│  ModelRouter：请求 config_id > 任务绑定 > 全局默认 > 本地回退      │
│  ModelConfigStore：独立 SQLite + DPAPI/Fernet 凭证               │
│  UsageTracker：provider/config_id/task_type/tokens/耗时        │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│ 数据层   SQLite（论文/任务/配置） + Chroma（向量） + 文件系统       │
└──────────────────────────────────────────────────────────────┘
```

**依赖方向**：上层依赖下层；`app/workflow` 不依赖 `app/api`（取消异常由 API 层翻译）。
唯一例外是 `app/library/vector_index.py` 复用 `app/rag/vector_store` 的 embedding 配置——
这是有意的单一来源，避免两套模型名。

---

## 二、主流程（LangGraph 8 节点）

```
parse_query → search_papers → [review_candidates] → download_papers
   → analyze_papers → classify_papers → save_to_library → generate_summary
```

| 节点 | 职责 | 关键约束 |
|---|---|---|
| `parse_query` | 中文意图 → 检索参数；模型失败走规则 | 不阻塞主流程 |
| `search_papers` | 多源召回、去重、筛选、排序 | 单源失败只记 warning |
| `review_candidates` | 人工确认（可选） | API 场景自动通过 |
| `download_papers` | 下载状态机、文件校验 | 论文间检查取消标志 |
| `analyze_papers` | PDF 解析 + 结构化抽取 + 证据核验 | 单篇失败隔离 |
| `classify_papers` | 受控分类体系 + 标签 | 低置信度标记待复核 |
| `save_to_library` | 四者一致性校验 + 自动向量索引 | 索引失败不丢元数据 |
| `generate_summary` | 报告落盘 + 执行摘要 | 任何分支都必须收尾 |

**状态与恢复**：`WorkflowState` 持久化到 `data/database/paperflow_checkpoints.sqlite`；
`thread_id = task_id`；失败/中断后可 `POST /tasks/{id}/resume` 从最近 checkpoint 继续。

**取消**：`should_cancel` 注入每个节点入口（包装器），命中抛 `WorkflowCancelled`。
取消只发生在节点边界——一次 LLM 调用不会被中途打断，但不会把任务伪装成成功。

---

## 三、模型层设计

### 3.1 统一接口

所有供应商实现 `BaseProvider`：

- `generate` / `generate_detail`（prompt → text / 诊断信息）
- `chat` / `chat_detail`（messages）
- `stream`（SSE 增量）
- `structured_output`（JSON 解析 + 必填字段检查）
- `health_check`
- `get_capabilities`

同步接口：业务链路本身是同步的（后台线程执行），不在同一层混用 async，
避免"看起来支持异步、实际仍阻塞"。

### 3.2 路由优先级

```
请求显式 config_id  >  任务绑定  >  全局默认  >  环境变量本地回退
```

- 显式指定失败（不存在/禁用/用途不符）→ **报错**，不悄悄换模型。
- 配置库整体不可用 → 回退本地 Ollama（绝不回退云端）。
- 客户端实例缓存键：`(config_id, timeout, temperature, max_tokens)`；
  配置变更由 Service 调 `invalidate()` 清空并关闭连接。
- 任务开始时解析出的配置固定在客户端上（配置快照），运行中改默认不影响在跑任务。

### 3.3 为什么不用厂商 SDK

统一用 `httpx` REST：避免 `openai` / `anthropic` SDK 的版本耦合与隐式重试，
也便于对超时、错误码、usage 字段做一致处理。代价是需要自己维护协议细节，
因此每个适配器都注明官方端点与字段来源。

### 3.4 能力差异

| 能力 | ollama | openai 兼容 | anthropic | gemini |
|---|---|---|---|---|
| 流式 | ✅ | ✅ | ✅ | ✅ |
| JSON 约束 | `format=json` | `response_format`（可配） | 仅提示词 | `responseMimeType` |
| Tool Calling | 未声明 | 未声明 | 原生（未使用） | 原生（未使用） |
| Token usage | ✅ | ✅（流式通常无） | ✅ | ✅ |

未验证的能力一律声明为 `false`/`prompt_json`，不用"支持"掩盖差异。

---

## 四、数据一致性

### 4.1 论文处理状态 vs 索引状态

`papers.index_status` 独立于 `paper_analysis.analysis_status` / `paper_classification.status`：

- 入库成功但索引失败 → 论文仍在库中，`index_status=failed`，可单独重试；
- 索引成功但分析缺失 → 不会发生（save 节点先校验分析存在）。

### 4.2 Chroma 元数据

集合 `paperflow_papers` 记录 `{embedding_model, embedding_dim, schema}`：

- 首次构造向量库时补齐（只写元数据，不重建）；
- 写入前守卫：模型名/维度不一致 → 拒绝写入并提示重建；
- **不自动清库**；重建是显式操作（单篇 `reindex`）。

### 4.3 旧向量兼容

历史 122 条向量没有 `paper_id`，只有 `source` / `file_path`。
`PathIndex` 与 `count_for_paper` 都按 "paper_id → file_path → 文件名" 三层回退归属；
文件名同名多篇时不认领（宁可不归属，也不猜错）。

---

## 五、任务系统

| 能力 | 实现 |
|---|---|
| 生命周期 | `pending / running / completed / failed / cancelled` + 阶段 + 进度行 |
| 幂等 | `Idempotency-Key`；锁内二次检查防并发重复创建 |
| 防双击 | 同 kind + 同参数 + 60s 窗口合并 |
| 取消 | pending 立即；download / pipeline 协作式；其余 409 并说明原因 |
| 恢复 | pipeline 从 checkpoint 恢复，新任务继承 thread_id |
| 重启 | 启动时把遗留 pending/running 标为 failed（可 resume） |
| SSE | 只读推送，客户端断开**不会**取消任务 |

---

## 六、关键取舍

1. **不做 LLM 响应级缓存**：分析/分类已有基于输入签名的结果缓存，覆盖了主要成本；
   再加一层 prompt 哈希缓存会引入"同 prompt 不同上下文"的误用风险。
2. **不自动切换云端**：成本与隐私红线；宁可报错让用户处理。
3. **不自动删除向量**：孤儿/重复只报告；删除不可逆，必须显式确认。
4. **旧链路保留**：`app/graph`、`memory`、`rag/qa_chain` 依赖 LangChain `.invoke()`
   契约，机械替换会改变行为；统一到 `build_legacy_chat_model` 只为收敛模型名。
5. **`/admin` 仅作临时运维页**：模型设置等能力后续由 React 前端接管；后端 API 不变。

---

## 七、已知限制

- 6GB 显存：本地生成串行；embedding 与生成共享 GPU，未做统一调度。
- React 前端处于阶段 1：仅 Dashboard 接入真实数据，其余页面为明确占位。
- 云端模型未用真实 Key 端到端验证。
- 任务取消粒度是节点边界，不是任意指令级中断。
