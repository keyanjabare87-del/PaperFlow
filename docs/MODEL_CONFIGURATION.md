# 模型配置与多供应商接入

> 适用版本：阶段 9（多模型层）。本文只描述**已经实现并测试**的能力；
> 未验证的能力（如各厂商真实 Key 下的端到端调用）会明确标注。

---

## 一、默认行为：本地优先，绝不自动上云

| 场景 | 行为 |
|---|---|
| 首次启动 | 自动创建默认配置 `cfg-local-qwen3`（`ollama` / `qwen3:4b`） |
| 用户未做任何配置 | 所有任务（分析/分类/问答/深读/比较/意图）都用本地 `qwen3:4b` |
| 配置了云端 Key 但未设默认/未绑定 | **不会**调用云端 |
| 本地模型失败 | 直接报错，**不会**自动切换云端 |
| 任务运行中有人改默认模型 | 正在运行的任务继续用它启动时解析到的配置（客户端已固定） |

任务级解析优先级：

```
本次请求显式 config_id  >  任务绑定  >  全局默认  >  环境变量本地回退
```

环境变量回退只在**配置库整体不可用**时发生，且回退目标一定是本地 Ollama。

---

## 二、配置存储

- 文件：`data/api/model_configs.sqlite`（独立库，不改论文库结构）
- 表：
  - `model_configs`：模型配置（含密文列 `secret_blob`、掩码列 `key_hint`）
  - `task_bindings`：任务 → 配置 ID
  - `schema_meta`：schema 版本
- 初始化幂等：`CREATE TABLE IF NOT EXISTS`，可重复执行；不会覆盖已有配置。
- 默认唯一：部分唯一索引 `ON model_configs(kind) WHERE is_default=1`，
  从数据库层保证同一用途只有一个默认模型。
- 可用 `PAPERFLOW_MODEL_DB` 覆盖库路径（测试/多环境）。

---

## 三、凭证安全

| 要求 | 实现 |
|---|---|
| 加密保存 | Windows 优先 DPAPI（`win32crypt`，用户级，无主密钥文件）；否则 Fernet |
| 主密钥 | 非 Windows：`PAPERFLOW_MASTER_KEY`（base64 32 字节）或 `data/api/.secret.key`（600） |
| 不返回前端 | 列表/详情只返回 `has_key` 与 `key_hint`（如 `sk-a…3f9a`） |
| 不写日志 | 日志只记录 provider / model / config_id；异常信息不含请求头 |
| 不进 Prompt | 密钥只在 HTTP 请求头中使用，从不拼进提示词 |
| 删除即清除 | 删除配置时整行删除（含密文）；更新时空串表示清除 |
| 导出脱敏 | 当前未提供配置导出功能；如后续新增，默认只导出 `public_dict()` |
| 明文不入库 | 单元测试断言数据库文件字节流中不含明文 Key |

**已知限制**：DPAPI 密文与当前 Windows 用户绑定，换机器/换用户无法解密，
需要重新填写 Key（这是设计选择，不提供可迁移的主密钥备份）。

---

## 四、供应商与能力（如实声明）

| provider | 协议 | 默认 Base URL | 需要 Key | 结构化输出 |
|---|---|---|---|---|
| `ollama` | Ollama `/api/generate`、`/api/chat` | `http://localhost:11434` | 否 | `json_object`（约束解码） |
| `openai` | OpenAI Chat Completions | `https://api.openai.com/v1` | 是 | `json_object` |
| `deepseek` | OpenAI 兼容 | `https://api.deepseek.com/v1` | 是 | `json_object` |
| `qwen` | 百炼 OpenAI 兼容模式 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 是 | `json_object` |
| `zhipu` | OpenAI 兼容 | `https://open.bigmodel.cn/api/paas/v4` | 是 | `json_object` |
| `moonshot` | OpenAI 兼容 | `https://api.moonshot.cn/v1` | 是 | `json_object` |
| `doubao` | 方舟 v3 Chat Completions | `https://ark.cn-beijing.volces.com/api/v3` | 是 | `json_object` |
| `openai_compatible` | 自定义兼容端点 | 必填 | 是 | 可配置 |
| `anthropic` | Messages API | `https://api.anthropic.com` | 是 | `prompt_json`（无 response_format） |
| `gemini` | generateContent v1beta | `https://generativelanguage.googleapis.com` | 是 | `json_mime` |

**能力差异不会被隐藏**：

- `tool_calling` 对所有供应商暂时声明为 `false`——本项目业务链路未使用 Tool Calling，
  未逐模型验证前不声称支持。
- Anthropic 没有 `response_format`，JSON 只能靠提示词约束；能力字段明确写 `prompt_json`。
- Gemini 用 `responseMimeType=application/json`，不是 JSON Schema 级约束。
- 流式响应默认不返回 usage，因此流式调用的 token 记为 `null`，**不估算**。

---

## 五、通过 API 管理配置

所有接口需要与业务接口相同的鉴权（若配置了 `PAPERFLOW_API_KEY`，带 `X-API-Key`）。

```bash
# 1) 查看可选供应商与能力
curl http://127.0.0.1:8600/api/v1/models/providers

# 2) 新增 DeepSeek（Key 只在此请求体出现一次）
curl -X POST http://127.0.0.1:8600/api/v1/models \
  -H "Content-Type: application/json" \
  -d '{"provider":"deepseek","model_name":"deepseek-chat","api_key":"sk-...","temperature":0.3}'

# 3) 连接测试（优先 /models 探测；不支持时用 1-token 请求兜底）
curl -X POST http://127.0.0.1:8600/api/v1/models/cfg-xxxxxxxxxx/test

# 4) 设为默认（显式操作；之后才发现流量离开本机）
curl -X PUT http://127.0.0.1:8600/api/v1/models/default \
  -H "Content-Type: application/json" -d '{"config_id":"cfg-xxxxxxxxxx"}'

# 5) 只给"多论文比较"绑定云端，其余任务保持本地
curl -X PUT http://127.0.0.1:8600/api/v1/models/tasks/comparison \
  -H "Content-Type: application/json" -d '{"config_id":"cfg-xxxxxxxxxx"}'

# 6) 查看当前生效模型（不含密钥）
curl http://127.0.0.1:8600/api/v1/models/effective

# 7) 用量与调用历史
curl "http://127.0.0.1:8600/api/v1/models/usage?limit=20"
curl "http://127.0.0.1:8600/api/v1/models/cfg-xxxxxxxxxx/usage"
```

接口清单：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/models` | 列表（`kind=chat|embedding`、`enabled_only`） |
| POST | `/api/v1/models` | 新增 |
| GET | `/api/v1/models/{id}` | 详情 |
| PUT | `/api/v1/models/{id}` | 部分更新（不传 key 保留；空串清除） |
| DELETE | `/api/v1/models/{id}` | 删除（默认模型/最后一个对话模型不可删） |
| POST | `/api/v1/models/{id}/test` | 连接测试 |
| POST | `/api/v1/models/{id}/enable` / `disable` | 启停（默认模型不可禁用） |
| GET/PUT | `/api/v1/models/default` | 查看/设置默认 |
| GET | `/api/v1/models/tasks` | 任务绑定视图 |
| PUT | `/api/v1/models/tasks/{task_type}` | 绑定/解绑（`config_id=null` 解绑） |
| GET | `/api/v1/models/effective` | 生效视图 |
| GET | `/api/v1/models/usage`、`/{id}/usage` | 用量与最近调用 |
| GET | `/api/v1/models/capabilities` | 能力目录 |
| GET | `/api/v1/models/providers` | 供应商目录 |

请求级模型选择（不改全局配置）：

```bash
curl -X POST http://127.0.0.1:8600/api/v1/qa \
  -H "Content-Type: application/json" \
  -d '{"question":"...","model_config_id":"cfg-xxxxxxxxxx"}'
```

`/compare` 同样支持 `model_config_id`。

---

## 六、缓存与切换模型

分析/分类缓存签名已包含：

```
输入内容 hash + prompt_version + provider + config_id + model + 参数
```

因此切换模型后旧结果不会被误用（签名不匹配自动重算）。
**Embedding 独立于 Chat 模型**，换 Chat 模型不影响向量库；
Embedding 的模型/维度守卫已实现于 `app/rag/embedding_guard.py`，
集合元数据当前为 `nomic-embed-text / 768`；不一致时拒绝写入并提示重建（不清库）。

---

## 七、错误码与排查

| API 错误码 | 含义 | 排查 |
|---|---|---|
| `MODEL_CONFIG_INVALID` | 配置参数非法（缺 Key、Base URL 非法、不能删默认） | 看 `details.llm_code` 与 message |
| `MODEL_CONFIG_NOT_FOUND` | 配置 ID 不存在 | `GET /models` 确认 ID |
| `MODEL_AUTH_FAILED` | 上游 401/403 | 重新填 Key；检查 Key 是否过期 |
| `MODEL_RATE_LIMITED` | 上游 429 | 降低并发或稍后重试 |
| `MODEL_TIMEOUT` | 连接/读取超时 | 检查网络/代理；调大 `timeout_s`（≤600） |
| `MODEL_LOAD_FAILED` | 上游 404（模型不存在/未拉取） | Ollama：`ollama pull qwen3:4b`；云端：核对 `model_name` |
| `MODEL_CAPABILITY_UNSUPPORTED` | 调用了未声明能力 | 看 `/models/capabilities` |
| `SERVICE_UNAVAILABLE` | 无法连接（本地 Ollama 未启动） | `ollama serve`；`GET /llm/preflight` |

快速自检：

```bash
# 默认模型能否真正推理（会消耗 1 token）
curl http://127.0.0.1:8600/api/v1/llm/preflight

# 当前默认/绑定/密文后端
curl http://127.0.0.1:8600/api/v1/models/effective
```

---

## 八、测试

```bash
D:/anaconda3/envs/local-agent/python.exe -m pytest tests/test_models.py -q
D:/anaconda3/envs/local-agent/python.exe -m pytest tests -q
```

`tests/test_models.py` 使用临时 SQLite + `httpx.MockTransport`，
不访问外网、不调用真实模型。覆盖：加密/掩码/明文不落库、CRUD 保护、
任务路由优先级、三家协议适配器、SSE 流式、错误归一化。

---

## 九、未验证项（如实声明）

- 未用真实云端 Key 做端到端生成测试（本轮无可用凭证）；协议层用 MockTransport 验证。
- 各厂商对 `response_format`、`max_tokens` 的实际支持可能存在版本差异，
  若上游返回 400，错误会原样暴露（不静默降级）。
- 流式调用的 token 用量未采集（多数厂商默认不在流中返回 usage）。
