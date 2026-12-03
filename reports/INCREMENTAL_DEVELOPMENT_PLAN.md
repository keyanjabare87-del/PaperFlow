# INCREMENTAL_DEVELOPMENT_PLAN.md — 增量开发实施计划（待确认，未动代码）

> 本文件是只读审计阶段的产出之一，**仅提出方案，未修改任何代码/数据库/Dify 配置/依赖**。
> 详细设计见 `docs/MODEL_INTEGRATION_PLAN.md`；事实依据见同目录 `PROJECT_AUDIT.md`、`MODEL_INTEGRATION_AUDIT.md`、`DIFY_UI_AUDIT.md`、`PERFORMANCE_AUDIT.md`。

---

## 一、目标与原则

在现有 PaperFlow 上**增量**新增：① 多模型 API 接入；② Dify 前端完善。硬性原则：

- 复用现有 Service / LangGraph / registry / 搜索/下载/解析/分类/RAG 模块，不重写业务逻辑。
- 默认行为保持本地 `qwen3:4b`，行为零变化；云端"配置了 Key 也不自动切换"，只有显式绑定/设默认才调用。
- 缓存签名不匹配一律重算，不复用过期结果；Embedding 独立，不随 Chat LLM 变化。
- 本地模型不伪造货币成本；凭证只存后端、加密、掩码返回，不进日志、不落 Dify 变量。
- 每步可独立验收、逐步汇报；每步跑现有回归（Phase 7 提到约 400 项测试）。

---

## 二、总体架构（增量）

```
Dify（对话分支：Dashboard / 发现 / 任务 / 文献库 / 问答 / 模型设置）
   │ 仅传 config_id / task_type（新增配置时一次透传 Key）
   ▼
PaperFlow API（新增 /api/v1/models/*）
   ├─ ModelConfigStore（独立 SQLite：data/api/model_configs.sqlite）
   │    └─ 凭证密文（DPAPI 优先，Fernet 兜底）；返回一律掩码
   ├─ ModelRouter v2：task_type → config_id → Provider 实例（带缓存）
   └─ Providers：ollama / openai_compatible（覆盖 openai/deepseek/qwen/zhipu/
                  moonshot/doubao）+ anthropic + gemini（均用 httpx，无厂商 SDK）
   ▼
业务服务（注入式，不改算法）：analyzer / classifier / qa / comparer / deep_reader
   ▼
SQLite + Chroma（Embedding 独立配置 + 维度/模型守卫）
```

---

## 三、文件清单

### 新增（14 个）
```
app/llm/base.py                       # 统一 ModelRequest/Response/BaseProvider/错误/能力
app/llm/model_registry.py             # 配置读取 + 解密 + 实例缓存
app/llm/model_router.py               # 任务级路由（升级版）
app/llm/providers/__init__.py
app/llm/providers/ollama_provider.py  # 包装现有 OllamaClient，行为零变化
app/llm/providers/openai_compatible.py# 基类覆盖 6 家兼容厂商
app/llm/providers/anthropic_provider.py
app/llm/providers/gemini_provider.py
app/models/store.py                   # model_configs.sqlite + 加密
app/models/crypto.py                  # DPAPI / Fernet 封装
app/models/service.py                 # CRUD/测试/绑定/生效视图
app/api/routers/models.py             # /api/v1/models/*
app/api/schemas_models.py             # 请求/响应模型（Key 掩码）
app/rag/embedding_guard.py            # 集合元数据/维度守卫
```

### 修改（最小侵入，10 个）
```
app/llm/router.py             # 保留 Tier 接口，内部委托 model_router（兼容壳）
app/llm/usage.py              # 记录 provider/config_id
app/analysis/paper_analyzer.py        # 默认 client → router("analysis")
app/classification/classifier.py     # 默认 client → router("classification")
app/assist/{qa,comparison,deep_reading,research}.py  # client → client_for(...)
app/workflow/nodes.py         # 分析/分类客户端按任务解析（意图保持 medium）
app/api/main.py               # 注册 models 路由 + embedding 守卫初始化
app/rag/vector_store.py       # embedding 模型名 env 化 + metadata 记录
app/core/cache_keys.py        # 签名加 provider/config_id
app/api/services/api_service.py      # qa/compare/analyze 支持可选 config_id
```

### Dify 资产（增量）
```
dify/paperflow_openapi.yaml   # +10 个模型管理工具
dify/dsl/paperflow_chatflow.yml# +1 类意图（模型设置）+ Dashboard 分支增强
```

---

## 四、实施顺序（每步独立验收）

| 步骤 | 内容 | 验收标准 |
|---|---|---|
| S1 | `base.py` + `ollama_provider`（包装现有客户端） | 现有测试全过；行为零变化 |
| S2 | `openai_compatible` + 兼容厂商（deepseek/qwen/zhipu/moonshot/doubao/openai） | 无 Key 时 health=unknown；有 Key 手工测试 |
| S3 | `anthropic` + `gemini` 适配器 | 同上；无真实 Key 只验证错误路径 |
| S4 | 凭证存储（DPAPI/Fernet）+ CRUD API | Key 不明文入库/不返前端/日志无泄漏（单测断言） |
| S5 | 任务级路由 + 服务接入 + 缓存签名扩展 | 绑定后实际生效（假 Provider 断言被调用）；签名含 provider/config_id |
| S6 | Embedding 守卫 | 换模型提示重建、不清库；维度不符拒写；集合写入 `{model,dim}` |
| S7 | Dify 工具 + 模型设置分支 + 各页面参数增强 | DSL 结构校验 + code 节点离线验证 |
| S8 | 兼容性回归 + 文档更新 | 全量测试 + 关键链路冒烟；不破坏 Phase 7 基准 |

---

## 五、需要用户确认的决策（确认后才进入代码修改）

1. **Dify 形态**：接受"模型设置页 = 对话分支 + 引导表单"，还是另建轻量本地 Web 管理页 `admin.html`（直接调 API，不走 Dify）？建议先做 Dify 分支，如需真页面再加。
2. **凭证加密**：单用户本地用 Windows DPAPI（推荐，无主密钥文件，跨机需重填 Key）是否接受？
3. **Provider 实现**：统一用 `httpx` REST（不引入厂商 SDK，`openai`/`anthropic` SDK 已装但不用）是否接受？
4. **任务级范围**：analysis / classification / qa / deep_reading / comparison 五类；是否加 intent？建议**不加**（英文规则短路，中文用默认本地）。
5. **云端默认行为**：配置 Key 也**绝不自动切换**，仅"设为默认/绑定任务"才调用——确认按此实现？
6. **Dify 联调时机**：Docker/Dify 未安装。建议先完成 S1–S6 后端 + S7 资产（不依赖 Docker），Dify 真机导入等 Docker 就绪后再做——是否同意？

---

## 六、约束与风险

- **Dify 没有页面概念**：所有"页面"落地为对话分支 + 结构化卡片；传统多页后台需另建前端。
- **Dify 未部署**：S7 只能离线校验；真机导入须先管理员运行 `C:\Users\obullo\install-dify.ps1` 装 Docker Desktop 与 Dify。
- **Embedding 元数据缺失**（实测 `metadata=None`，175 向量）：S6 必须写入并守卫，否则切换污染。
- **6GB 显存触顶**：默认本地模型不变，云端仅显式调用，避免行为与基准漂移。
- **缓存污染**：签名扩展 provider/config_id/prompt 版本，切换模型自动失效旧缓存。
- **SSRF / Key 泄露**：非 ollama 禁止私网地址；Key 一次透传、后端加密、掩码返回、不进日志。

---

## 七、停止条件

**本报告生成即停止，等待用户确认。未经确认不得进入 S1–S8 任何代码修改。** 用户确认上述 6 项决策后，再按 S1→S8 逐步实施并逐步汇报。
