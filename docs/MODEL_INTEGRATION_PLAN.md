> **历史设计文档（已过时）**：Dify/Docker 前端方案已废弃，交互层改为 React（`frontend/`）。
> 多模型接入部分已按本文落地；Dify 相关章节仅作决策记录保留，不代表当前架构。

# 多模型接入与 Dify 界面完善 — 实施方案（待确认，未动代码）

> 依据：Phase 9 增量开发需求。**本文件只做审计与设计，未修改任何业务代码。**
> 审计日期：2026-12-03；项目路径 `D:\学习\PapperFlow`；环境 conda `local-agent`。

---

## 一、审计结论（现状 vs 需求）

### 1. 已有可复用资产（不重写）

| 层 | 现状 | 复用方式 |
|---|---|---|
| LLM 客户端 | `app/llm/client.py`：`OllamaClient`（generate/generate_detail、JSON 约束、repeat 重试、keep_alive、Session、用量记账） | 抽象为 `BaseProvider` 的 Ollama 实现，保留原类名兼容 |
| 模型路由 | `app/llm/router.py`：**仅三层级**（simple=规则 / medium / complex），env 覆盖模型名，`client_for(tier)` | 升级为"配置注册表 + 任务级选择"，保留 tier 作为默认回退 |
| 用量账本 | `app/llm/usage.py`：tokens/耗时/cache_hit/task_id/caller + JSONL | 直接复用，增加 provider/model_config_id 字段 |
| 服务注入点 | PaperAnalyzer/Classifier 构造可传 `client`；QA/Comparer/DeepReader/Research 有 `client` 属性注入 | **只加参数，不改算法**；由 Router 决定注入哪个客户端 |
| 工作流 | LangGraph 8 节点 + 断点恢复 | 不改节点结构，仅节点内取客户端的方式改为 Router |
| API | FastAPI 16 端点（search/papers/tasks/analyze/reparse/reclassify/compare/qa/usage/health） | 新增 `/models/*` 一组端点；其余不动 |
| 缓存 | 分析/分类缓存签名已含 `model` 字段（`app/core/cache_keys.py`） | 签名扩展 provider + config_id + prompt 版本 |
| 安全 | API Key（访问 PaperFlow 的）已有；业务无凭证存储 | 新增凭证存储（DPAPI/Fernet），与访问 Key 分离 |
| Dify 资产 | OpenAPI 15 工具 + Chatflow 34 节点（7 类意图） | 增量加"模型设置"分支 + 3 个工具，不重建 |

### 2. 缺口清单

| 缺口 | 影响 |
|---|---|
| 无 `base.py`/`providers/`，只有 Ollama | 无法接云端；参数/错误/流式不统一 |
| Router 只按 tier，无"用户配置"概念 | 无法新增/编辑/测试/默认模型/任务级选择 |
| 无凭证存储与掩码返回 | 无法安全保存 API Key |
| Embedding 硬编码 `nomic-embed-text`，Chroma 集合无模型元数据（实测 `metadata=None`，175 条向量） | 换 embedding 无保护，可能混用不同维度 |
| 服务层只能拿"层级默认客户端" | 任务级模型选择无法生效 |
| Dify 无模型管理入口 | 用户无法自助配置 |
| **Docker/Dify 未安装**（实测：Docker Desktop 未安装、localhost 无响应） | Dify 侧改动只能离线校验，无法真机导入验证 |

### 3. 硬约束（必须先对齐）

1. **Dify 没有"页面"概念**：它只能渲染对话流（Chatflow 分支）、表单变量与工具调用。
   所谓 Dashboard/Paper Discovery/Task Center/My Library/AI Assistant/Model Settings
   只能实现为**对话内的功能分支 + 结构化卡片**，无法做成传统多页 Web 后台。
   若需要真正的多页管理后台，需另建轻量前端（不在 Dify 内），请确认取舍。
2. **Dify 不能安全持久化 API Key**：其会话变量/普通变量会随会话与日志暴露。
   因此凭证**只存 PaperFlow 后端**（本地加密），Dify 仅在"提交配置"时透传一次，
   之后所有调用由后端按 config_id 取用。
3. **Dify 未部署**：本阶段 Dify 资产可完成并做结构与离线逻辑校验；
   真机导入/联调需先完成 Docker Desktop 安装（安装包与脚本已就绪）。

---

## 二、总体设计

```
Dify（对话分支：Dashboard / 发现 / 任务 / 文献库 / 问答 / 模型设置）
   │ 仅传 config_id / task_type，不传 API Key（新增配置时除外，一次透传）
   ▼
PaperFlow API（新增 /api/v1/models/*）
   ├─ ModelConfigStore（独立 SQLite：data/api/model_configs.sqlite）
   │    └─ 凭证密文（DPAPI 优先，Fernet 兜底）；返回一律掩码
   ├─ ModelRouter v2：task_type → config_id → Provider 实例（带缓存）
   └─ Providers：ollama / openai / anthropic / gemini / deepseek / qwen /
                  zhipu / moonshot / doubao / openai_compatible
   ▼
业务服务（注入式，不改算法）：analyzer / classifier / qa / comparer / deep_reader
   ▼
SQLite + Chroma（Embedding 独立配置 + 维度/模型守卫）
```

### 1. 统一调用接口（`app/llm/base.py`）

```python
@dataclass
class ModelRequest:      # 统一入参（能力差异用 capabilities 判定）
    prompt: str | None = None
    messages: list[dict] | None = None
    system: str | None = None
    json_mode: bool = False          # 需要结构化 JSON
    temperature: float = 0.2
    max_tokens: int | None = None
    timeout: float | None = None
    think: bool | None = None        # 仅部分模型支持，忽略不报错

@dataclass
class ModelResponse:
    text: str
    prompt_tokens: int | None        # 拿不到 → None（UI 显示 unavailable）
    output_tokens: int | None
    finish_reason: str = ""
    model: str = ""
    provider: str = ""
    elapsed_s: float = 0.0
    raw_usage: dict | None = None

class BaseProvider(ABC):
    name: str
    capabilities: set[str]           # {"chat","json","stream","tools"}
    def generate(self, req: ModelRequest) -> ModelResponse: ...
    def chat(self, req: ModelRequest) -> ModelResponse: ...      # messages 形态
    def stream(self, req: ModelRequest) -> Iterator[str]: ...    # 不支持则抛 CapabilityError
    def structured(self, req, schema: dict) -> dict: ...         # json_mode 或 tool 强制
    def health_check(self) -> ProviderHealth: ...                # 不消耗生成额度（尽量）
```

统一错误模型：`ProviderError(code, message, retryable, status)`，
code ∈ `AUTH_FAILED / RATE_LIMITED / MODEL_NOT_FOUND / TIMEOUT / BAD_REQUEST /
UPSTREAM_ERROR / CAPABILITY_UNSUPPORTED`。重试策略：仅 429/5xx/超时，指数退避，最多 2 次。

### 2. Provider 实现策略（避免十套重复代码）

| Provider | 实现 | 说明 |
|---|---|---|
| ollama | 复用现有 `OllamaClient` 包一层 | 行为零变化 |
| openai_compatible | 一个 REST 适配器（httpx） | OpenAI/DeepSeek/Qwen(兼容模式)/Moonshot/豆包(v3)/自定义 共用 |
| openai | 继承 compatible，默认 base_url/api_version 差异 | 官方规范 |
| deepseek | 继承 compatible，默认 `https://api.deepseek.com` | 官方规范 |
| qwen（百炼） | 继承 compatible（DashScope compatible-mode） | 默认 `dashscope.aliyuncs.com/compatible-mode/v1` |
| moonshot | 继承 compatible | `api.moonshot.cn/v1` |
| doubao（火山方舟） | 继承 compatible | 走 v3 chat completions；model 为 endpoint id 或模型名 |
| zhipu | 继承 compatible | `open.bigmodel.cn/api/paas/v4` |
| anthropic | 独立适配器（messages API，`x-api-key` + `anthropic-version`） | 不兼容 OpenAI 格式 |
| gemini | 独立适配器（`generativelanguage.googleapis.com/v1beta`，key 走 query/header） | 无 SDK 依赖，用 httpx |

依赖：全部用 `httpx`（项目已间接安装）+ 标准库，**不新增厂商 SDK**；
`openai`/`anthropic` SDK 虽已安装但不使用，避免版本耦合。

### 3. 模型配置存储（`app/models/store.py`）

独立 SQLite `data/api/model_configs.sqlite`（**不动业务库**）：

```sql
CREATE TABLE model_configs (
  id            TEXT PRIMARY KEY,          -- cfg-xxxxxxxx
  provider      TEXT NOT NULL,
  model_name    TEXT NOT NULL,
  base_url      TEXT,
  api_version   TEXT,
  temperature   REAL,
  max_tokens    INTEGER,
  timeout_s     REAL,
  extra_json    TEXT,                      -- 厂商特有字段
  secret_blob   TEXT,                      -- DPAPI/Fernet 密文（NULL=本地模型）
  key_hint      TEXT,                      -- 掩码提示，如 "sk-…3f9a"
  enabled       INTEGER DEFAULT 1,
  is_default    INTEGER DEFAULT 0,
  last_status   TEXT,                      -- ok / auth_failed / unreachable / unknown
  last_checked  TEXT,
  created_at    TEXT, updated_at TEXT
);
CREATE TABLE task_bindings (               -- 任务级模型
  task_type     TEXT PRIMARY KEY,          -- analysis/classification/qa/deep_reading/comparison
  config_id     TEXT,                      -- NULL → 默认
  updated_at    TEXT
);
```

加密：**Windows DPAPI（`win32crypt.CryptProtectData`，用户级）** 为主——
密钥由系统托管，磁盘上无独立主密钥；非 Windows 回退 Fernet（密钥文件
`data/api/.secret.key`，权限 600，且 env 可覆盖 `PAPERFLOW_MASTER_KEY`）。
实测依赖：`cryptography` ✅、`win32crypt` ✅、`openai` ✅、`anthropic` ✅、Gemini SDK ❌（用 REST）。

### 4. API 端点（新增，统一信封）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/models` | 列表（**永不返回明文 Key**，只返回 `key_hint`/`has_key`） |
| POST | `/api/v1/models` | 新增（Key 只在请求体一次，落库即加密） |
| PATCH | `/api/v1/models/{id}` | 编辑（不传 key 则保留旧凭证） |
| DELETE | `/api/v1/models/{id}` | 删除配置（连带清除密文） |
| POST | `/api/v1/models/{id}/test` | 连接测试（最小请求，记录 last_status，不扣业务额度） |
| POST | `/api/v1/models/{id}/enable` | 启用/禁用 |
| POST | `/api/v1/models/{id}/default` | 设为默认 |
| GET/PUT | `/api/v1/models/tasks` | 任务级绑定查询/更新（5 类任务） |
| GET | `/api/v1/models/effective` | 当前实际生效模型（Dashboard/前端展示用） |
| GET | `/api/v1/models/embedding` | 当前 embedding 模型 + 向量集合元数据 + 是否需要重建 |

参数校验：provider 枚举、model_name 非空、base_url 仅 http/https 且禁止内网环回？
（本地 Ollama 需允许 `http://127.0.0.1:11434`——**允许本机回环，禁止云配置指向私网**，
防 SSRF：非 ollama provider 的 base_url 拒绝 RFC1918/loopback）。超时上限 300s。

### 5. 任务级路由（`app/llm/router.py` 升级）

```python
class ModelRouter:
    def resolve(self, task: TaskType) -> ModelRoute      # 绑定 → 默认 → tier 回退
    def client_for(self, task: TaskType) -> BaseProvider # 带实例缓存（key 变更失效）
    def describe(self) -> dict                            # effective 视图（无密钥）
```

`TaskType`：`analysis / classification / qa / deep_reading / comparison`（+ `intent` 内部用）。
默认全部 → 本地 qwen3:4b（`provider=ollama`，无 config 记录也能工作）。

业务接入（最小改动，均为"取客户端"一行）：
- `PaperAnalyzer.__init__` 默认 client 改为 `router.client_for("analysis")`（仍可显式传参）
- `PaperClassifier` 同理（`classification`）
- `QAService/Comparer/DeepReader/ResearchAssistant` 的 `client` 属性改 `client_for(...)`
- `workflow/nodes.py` 的 `_analysis_client` 改为按任务解析（意图节点保持 medium）
- 缓存签名增加 `provider + config_id + prompt_version`（复用 `cache_keys.content_signature`）

### 6. Embedding 独立管理

- `app/rag/vector_store.py`：模型名从 env `PAPERFLOW_EMBED_MODEL` 读（默认 nomic-embed-text），
  **不随 Chat LLM 变化**。
- 启动时把 `{model, dim}` 写入 Chroma collection metadata（`collection.modify(metadata=...)`，
  不重建、不清空）；查询前比对：不一致 → 返回明确错误
  `EMBEDDING_MISMATCH`（提示"需重建索引"，不自动清库）。
- `GET /models/embedding` 返回当前模型、集合元数据、向量数、是否需重建。
- 维度守卫：首次写入时记录维度；后续 embedding 结果维度不符直接拒绝写入。

### 7. Dify 前端方案（增量，不重建）

在现有 Chatflow（34 节点）上**加第 8 类意图「模型设置」**（约 8 个节点）：

```
用户："模型设置" / "配置 DeepSeek"
  → 引导式表单（provider → model_name → base_url → api_key → 测试 → 保存）
  → 工具调用：POST /models → POST /models/{id}/test → 展示掩码结果
  → 子命令："设为默认"、"绑定 分类→cfg-xxx"、"当前模型"、"删除 cfg-xxx"（需二次确认）
```

其余 5 个"页面"落地方式（不新增前端框架）：

| 页面 | Dify 实现 | 数据来源 |
|---|---|---|
| Dashboard | 新分支：一次并行调 3 个接口（papers/tasks/models/effective）→ 卡片 | 真实 API，无假数据 |
| Paper Discovery | 现有"论文发现"分支增强：补 作者/期刊/数据源/数量 参数提取 + 批量选择提示 | /search |
| Task Center | 现有分支增强：补 成功/失败数、耗时、错误（Phase 6 已有） | /tasks |
| My Library | 现有分支增强：作者筛选、标签展示、重新分析/分类按钮化提示 | /papers |
| AI Assistant | 现有问答分支增强：**模型选择**（config_id 参数）+ 引用卡片 | /qa |
| Model Settings | 新增分支（上述） | /models/* |

新增 OpenAPI 工具 10 个（models CRUD/test/bindings/effective/embedding），
Chatflow 节点从 34 → ~44；所有新增代码节点做离线渲染验证。

### 8. 性能与成本控制

- 默认本地；云端仅当任务绑定或显式选择时调用；
- 每次调用记账：`provider / model / config_id / tokens / 耗时 / 失败原因`（复用 usage.jsonl）；
- 拿不到 usage → 记 `unavailable`（不估算）；
- 超时：连接 10s / 读 120s（可配）；429/5xx 重试 ≤2 次指数退避；
- 缓存：分析/分类签名已含 model，扩展 config_id + prompt 版本；搜索/翻译缓存不动。

---

## 三、文件清单（新增 / 修改）

### 新增（14 个）

```
app/llm/base.py                    # 统一接口/错误/能力/重试
app/llm/model_registry.py          # 配置读取 + 解密 + 实例缓存
app/llm/model_router.py            # 任务级路由（升级版，保留旧 router 兼容壳）
app/llm/providers/__init__.py
app/llm/providers/ollama_provider.py
app/llm/providers/openai_compatible.py   # 基类（覆盖 openai/deepseek/qwen/zhipu/moonshot/doubao）
app/llm/providers/anthropic_provider.py
app/llm/providers/gemini_provider.py
app/models/store.py                # model_configs.sqlite + 加密
app/models/crypto.py               # DPAPI / Fernet 封装
app/models/service.py              # CRUD/测试/绑定/生效视图（API 门面）
app/api/routers/models.py          # /api/v1/models/*
app/api/schemas_models.py          # 请求/响应模型（Key 掩码）
app/rag/embedding_guard.py         # 集合元数据/维度守卫
```

### 修改（10 个，均为最小侵入）

```
app/llm/router.py            # 保留 Tier 接口，内部委托 model_router（兼容旧调用）
app/llm/usage.py             # 记录 provider/config_id
app/analysis/paper_analyzer.py   # 默认 client 走 router("analysis")
app/classification/classifier.py # 默认 client 走 router("classification")
app/assist/{qa,comparison,deep_reading,research}.py  # client 属性走 router
app/workflow/nodes.py        # 分析/分类客户端按任务解析
app/api/main.py              # 注册 models 路由 + embedding 守卫初始化
app/rag/vector_store.py      # embedding 模型名 env 化 + metadata 记录
app/core/cache_keys.py       # 签名加 provider/config_id
app/api/services/api_service.py  # qa/compare/analyze 支持 config_id 参数（可选）
```

### Dify 资产

```
dify/paperflow_openapi.yaml       # +10 个模型管理工具
dify/dsl/paperflow_chatflow.yml   # +1 类意图（模型设置）+ Dashboard 分支增强
```

---

## 四、实施顺序（每步可独立验收，逐步汇报）

| 步骤 | 内容 | 验收 |
|---|---|---|
| S1 | base.py + ollama_provider（包装现有客户端） | 现有 400 测试全过；行为零变化 |
| S2 | openai_compatible + 4 个兼容厂商 | 无 Key 时 health=unknown；有 Key 手工测试 |
| S3 | anthropic + gemini 适配器 | 同上（无真实 Key 时只验证错误路径） |
| S4 | 凭证存储（DPAPI/Fernet）+ CRUD API | Key 不明文入库/不返前端/日志无泄漏（单测断言） |
| S5 | 任务级路由 + 服务接入 + 缓存签名 | 绑定后实际生效（用假 Provider 断言被调用） |
| S6 | Embedding 守卫 | 换模型提示重建、不清库；维度不符拒写 |
| S7 | Dify 工具 + 模型设置分支 + 各页面增强 | DSL 结构校验 + 代码节点离线验证 |
| S8 | 兼容性回归 + 5 份文档 | 400 测试 + 关键链路冒烟 |

---

## 五、需要你确认的决策（确认后我按 S1→S8 执行）

1. **Dify 形态**：接受"设置页 = 对话分支 + 表单"（受 Dify 能力限制），
   还是要我另做一个轻量本地 Web 管理页（HTML，直接调 API，不走 Dify）？
   → 建议：先按 Dify 分支实现；如你更想要真页面，我再加一个 `admin.html`（1 小时级）。
2. **凭证加密**：单用户本地 → DPAPI（推荐，无主密钥文件）；跨机迁移需重新填 Key。
   是否接受？（多用户隔离本阶段不做，接口预留 user_id 字段。）
3. **Provider 实现**：统一用 httpx REST（不引入厂商 SDK），是否接受？
4. **任务级选择范围**：analysis / classification / qa / deep_reading / comparison 五类，
   是否还要加 intent（意图解析）？→ 建议不加（SIMPLE 层规则已覆盖英文，中文意图用默认本地模型）。
5. **云端默认行为**：配置了 Key 也**绝不自动切换**，只有显式"设为默认/绑定任务"才调用——
   确认按此实现？
6. **Dify 联调**：Docker 尚未安装（脚本已就绪）。是先完成 S1–S6 后端 + S7 资产，
   Dify 真机导入等你装好 Docker 后再做；还是先停下来等你装 Docker？
   → 建议前者（后端与资产不依赖 Docker）。

---

## 六、风险与规避

| 风险 | 规避 |
|---|---|
| 云端模型 JSON 输出不稳定 | `json_mode` + 解析失败重试 1 次 + 失败降级为规则/报错，绝不写入脏数据 |
| 不同厂商 token 计数口径不同 | 统一记录原始 usage，缺失记 unavailable，不做估算 |
| 切换模型导致旧分析"看似可用" | 缓存签名含 provider/config_id/prompt 版本，不匹配自动重算 |
| 换 embedding 混用维度 | 集合元数据守卫 + 写入维度校验 + 明确报错，不自动清库 |
| SSRF（自定义 base_url） | 非 ollama provider 禁止私网/环回地址；仅 http/https |
| Dify 会话泄露 Key | Key 只在"新增配置"一次透传，之后只用 config_id；Dify 变量不落 Key |
| 破坏现有工作流 | 所有改动保持"默认走本地 qwen3:4b"，S1 起每步跑 400 项回归 |
