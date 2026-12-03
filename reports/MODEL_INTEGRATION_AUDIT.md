# MODEL_INTEGRATION_AUDIT.md — 多模型 API 接入审计（只读）

> 只读审计产物。未修改任何代码、数据库、凭证或依赖；未进行真实云端调用测试。
> 事实来源：`app/llm/*`、`app/analysis/`、`app/classification/`、`app/assist/`、`app/rag/vector_store.py`、`app/core/cache_keys.py`、conda `local-agent` 依赖导入实测。

---

## 一、当前模型层结构（实测）

`app/llm/` 目录仅有 3 个文件：

| 文件 | 作用 | 关键事实 |
|---|---|---|
| `client.py` | `OllamaClient` | 唯一真实推理客户端；支持 generate/generate_detail、JSON 约束、repeat 重试、keep_alive、Session 复用、每次调用 usage 记账 |
| `router.py` | `ModelRouter` | **仅三层级** simple/medium/complex；`client_for(tier)` 恒返回 `OllamaClient`；env `PAPERFLOW_MODEL_MEDIUM/COMPLEX`、`PAPERFLOW_PROVIDER_COMPLEX`（非 ollama 抛 `NotImplementedError`） |
| `usage.py` | `UsageTracker` | 记录 model/tokens/duration/task_id/caller/cache_hit/resources；本地模型 `estimated_cost=None` |

`ModelRouter.resolve()` 对 `provider not in ("ollama","python-rules")` 直接抛错，注释明确写"Phase 5 仅建立路由接口，云接入未实现"——**这是多模型接入的核心改造点**。

---

## 二、LLM 客户端注入点盘点（源码核对）

### 走 Router（`client_for` / `get_router`），可平滑升级
- `app/analysis/paper_analyzer.py`、`app/classification/classifier.py`、`app/assist/qa.py`、`app/assist/comparison.py`、`app/assist/deep_reading.py`、`app/assist/research.py`、`app/workflow/intent.py`、`app/workflow/nodes.py`、`app/api/services/api_service.py`、`app/api/main.py`

### 旧链路直接 `ChatOllama`（当前 API / 新 workflow 未发现引用）
- `app/graph/agent_nodes.py`、`app/memory/manager.py`、`app/rag/qa_chain.py`

结论：只需改造"取客户端"的一行（默认 `router.client_for(task)`），即可让任务级模型选择生效，**算法零改动**。但 `app/graph/` 旧链路若要统一，需单独评估（当前不在 API 调用链上）。

---

## 三、依赖可用性（conda `local-agent` 实测导入）

| 依赖 | 状态 | 对方案的影响 |
|---|---|---|
| `cryptography` | ✅ | Fernet 兜底可用 |
| `win32crypt` | ✅ | Windows DPAPI 凭证加密可用（推荐，无独立主密钥文件） |
| `httpx` | ✅ | 统一 REST Provider 可用，无需厂商 SDK |
| `openai` | ✅ | 已装但建议不用（避免版本耦合） |
| `anthropic` | ✅ | 已装但建议不用 |
| `keyring` | ❌ | 不依赖 |
| `google.generativeai` | ❌ | Gemini 必须走 REST |

方案"全部用 `httpx` + 标准库，不新增厂商 SDK"与实测依赖一致，可行。

---

## 四、Embedding 现状（关键缺口）

- `app/rag/vector_store.py:104` 硬编码 `OllamaEmbeddings(model="nomic-embed-text")`；`keep_alive` 已被修正为秒（3600s），此前 Phase 5 的单位 bug 已解决。
- 只读探测（conda `local-agent` + chromadb）：
  ```
  collection: paperflow_papers  count: 175  metadata: None
  ```
- 问题：集合**未记录 embedding 模型与维度**；若切换 Chat LLM（或误切 embedding），无法检测维度混用。
- 方案要求：`collection.modify(metadata={"model":..., "dim":...})`，查询前比对，不一致返回 `EMBEDDING_MISMATCH` 并提示重建索引，**不自动清库**；写入时做维度守卫。该能力当前**不存在**，需新增 `app/rag/embedding_guard.py`。

---

## 五、缓存签名与多模型兼容性

`app/core/cache_keys.py` 提供 `content_signature()`（SHA-256 前 16 位）。实测签名要素：

- 分析（`app/analysis/analysis_service.py:544-560`）：
  ```
  parsed_sha256 = file_sha256(parsed_file)
  prompt_version = PROMPT_VERSION
  model = getattr(self.analyzer, "model", "")
  context_chars = default_context_chars()
  ```
- 分类（`app/classification/classification_service.py:508-515`）：分析 JSON + taxonomy + `model`。

缺口：签名含 `model` 字符串，但**不含 provider 与 config_id**。若两个配置 model 名相同而 provider 不同（如本地 Ollama 与 OpenAI 兼容端点都叫 `qwen3:4b`），缓存会错误复用。增量方案需把 `provider + config_id + prompt_version` 纳入签名（复用 `content_signature`，不改算法）。

---

## 六、凭证与 API 端点缺口

- 当前**无任何凭证存储**；`PAPERFLOW_API_KEY` 仅用于调用方鉴权（访问 PaperFlow 本身），与"云模型 API Key"是两回事。
- `QaRequest`（`app/api/schemas.py:103-108`）字段仅 `question / paper_id / top_k`，**无 `model_config_id`**；`CompareRequest` 同理。任务级选择若要经 API/Dify 生效，需在这些请求模型加可选字段并透传到 Service。
- 需新增 `/api/v1/models/*` 一组端点（列表/新增/编辑/删除/测试/启停/默认/绑定/effective/embedding），详见 `docs/MODEL_INTEGRATION_PLAN.md` §二.4。

---

## 七、任务级模型范围建议（呼应待确认决策）

| 任务 | 当前模型 | 是否建议纳入任务级选择 |
|---|---|---|
| analysis | qwen3:4b | 是 |
| classification | qwen3:4b | 是 |
| qa | qwen3:4b（complex） | 是 |
| deep_reading | qwen3:4b | 是 |
| comparison | qwen3:4b | 是 |
| intent | 中文 qwen3:4b / 英文规则短路 | **建议否**（SIMPLE 层规则覆盖，保持稳定） |

默认行为建议（待确认）：即使配置了云 Key，也**绝不自动切换**，只有显式"设为默认/绑定任务"才调用。这是成本控制与行为兼容的关键。

---

## 八、风险清单（审计视角）

1. 云端 JSON 输出不稳定 → `json_mode` + 解析失败重试 1 次 + 失败降级为规则/报错，禁止写脏数据。
2. 不同厂商 token 口径不同 → 记录原始 usage，缺失记 `unavailable`，**不估算**。
3. 切模型导致旧缓存"看似可用" → 签名扩展 provider/config_id/prompt 版本。
4. 换 embedding 混维 → 集合元数据守卫 + 写入维度校验 + 明确报错，不清库。
5. SSRF（自定义 base_url）→ 非 ollama provider 禁止私网/环回；仅 http/https；本地 Ollama 允许 `127.0.0.1:11434`。
6. Dify 会话泄露 Key → Key 仅在"新增配置"一次透传，之后只用 config_id；Dify 变量不落 Key。

---

## 九、结论

多模型接入具备清晰的改造面：**新增抽象层（base/providers/store/crypto/router v2）+ 最小侵入注入（服务层一行换客户端）+ Dify 工具/分支**。当前唯一数据一致性硬缺口是 **Embedding 集合元数据缺失（metadata=None）** 与 **缓存签名不含 provider/config_id**；二者必须在实现阶段一并解决，否则切换模型可能污染历史结果。
