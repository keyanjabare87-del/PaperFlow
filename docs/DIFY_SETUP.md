# Dify 部署与接入

> 当前状态（2026-12-03）：**Docker Desktop 未安装、Dify 未运行**。
> 本文的部署步骤未在本机执行；资产只做了离线结构/语法校验
> （`python tools/validate_dify_assets.py`）。真机导入联调仍是未完成项。

---

## 一、网络拓扑（最容易出错的地方）

```
浏览器 ──▶ Dify 容器（localhost:80）
              │  HTTP
              ▼
        host.docker.internal:8600  ← 宿主机上的 PaperFlow API
              │
              ├─ Ollama 11434（宿主机）
              ├─ SQLite data/database/*.sqlite
              └─ Chroma data/chroma
```

**禁止**在 Dify 的 HTTP 节点/工具里写 `http://localhost:8600`：
容器内的 `localhost` 指容器自身，不是 Windows 宿主机。
Docker Desktop for Windows 使用 `host.docker.internal`。

如果 PaperFlow 监听在 `127.0.0.1`，Docker Desktop 的 `host.docker.internal`
通常仍可访问；若不通，把监听地址改为 `0.0.0.0` **并同时设置**
`PAPERFLOW_API_KEY`（否则同网段任何人都能调用）。

---

## 二、部署步骤（需要管理员权限，未自动执行）

```powershell
# 1) 安装 Docker Desktop（官方安装包/脚本已由用户准备，需管理员运行）
# 2) 获取 Dify
git clone https://github.com/langgenius/dify.git --depth 1
cd dify\docker
copy .env.example .env

# 3) 启动（首次拉镜像 5–15 分钟）
docker compose up -d

# 4) 打开 http://localhost 创建管理员账号
```

验证：登录后能新建应用；容器内能访问
`http://host.docker.internal:8600/api/v1/health`（可在 Dify 的 HTTP 节点里测试）。

> 本项目**不会**自动安装 Docker、修改系统环境或执行管理员脚本。
> 以上命令需用户自行确认后执行。

---

## 三、导入 OpenAPI 工具

1. Dify →「工具」→「自定义」→「导入 API」；
2. 上传 `dify/paperflow_openapi.yaml`；
3. 服务器地址：`http://host.docker.internal:8600`；
4. 若设置了 `PAPERFLOW_API_KEY`：授权类型选 API Key，Header 名 `X-API-Key`；
5. 导入后应有 **32 个工具**（业务 18 + 模型管理 13 + 概览 1）。

工具分组：

| 分组 | 工具 |
|---|---|
| 发现/处理 | `paperflow_search`、`paperflow_download`、`paperflow_pipeline` |
| 任务 | `paperflow_task_status/list/cancel/resume` |
| 文献库 | `paperflow_list_papers`、`paperflow_paper_detail`、`paperflow_reindex_paper` |
| 分析 | `paperflow_analyze_paper`、`reparse`、`reclassify`、`compare` |
| 问答 | `paperflow_qa`（支持 `model_config_id`） |
| 模型 | `paperflow_models_list`、`model_create/update/delete/test/enable/disable`、`models_effective`、`model_set_default`、`model_bindings`、`model_bind_task`、`models_capabilities`、`models_usage`、`embedding_status` |
| 系统 | `paperflow_health`、`paperflow_dashboard` |

---

## 四、导入 Chatflow

1. Dify →「工作室」→「创建应用」→「导入 DSL」；
2. 选择 `dify/dsl/paperflow_chatflow.yml`；
3. 在应用「环境变量」中创建：
   - `PAPERFLOW_API_URL` = `http://host.docker.internal:8600`
   - `PAPERFLOW_API_KEY` = 你的访问 Key（未启用鉴权可留空）
4. 保存并预览。

当前 DSL：**40 节点 / 39 边 / 9 类意图**

| 意图 | 分支 |
|---|---|
| 论文问答 | RAG 问答（可识别 `cfg-xxx` 指定本次模型） |
| 论文发现 | 检索（query/year/authors/venue/sources/limit） |
| 流水线处理 | 提交 pipeline 任务 |
| 任务中心 | 任务列表/详情（含比较报告展开） |
| 文献库浏览 | 列表/详情（keyword/category/year/author） |
| 库内重算 | 重新解析/分析/分类 |
| 论文比较 | 提交 compare |
| 模型设置 | 查看默认模型、任务绑定、能力；**不收集 Key** |
| 首页概览 | `/dashboard` 聚合卡片 |

> 所有 HTTP 节点都显式带 `X-API-Key: {{#env.PAPERFLOW_API_KEY#}}`。
> 早期版本 headers 为空，开启鉴权后会 401，本轮已修复。

---

## 五、模型设置为什么不在 Dify 里做

Dify 的会话变量/普通变量可能随会话、日志、导出泄漏，不适合保存云模型 API Key。
因此：

- 对话分支只提供**只读**状态（当前默认模型、任务绑定、用量）；
- 新增/编辑/测试/启停/绑定在本地管理台 `http://127.0.0.1:8600/admin` 完成；
- Key 使用密码框提交一次，后端 DPAPI/Fernet 加密，永不回显；
- 删除配置需二次确认，默认模型/最后一个对话模型不可删除。

如果后续确实需要在 Dify 内做写操作，正确做法是：
Dify 只传 `config_id` 与操作类型，Key 由用户在管理台预先录入——**不要**在对话里收集 Key。

---

## 六、离线校验

```bash
python tools/validate_dify_assets.py
```

检查内容：

- OpenAPI YAML 可解析、operationId 唯一、路径在 FastAPI 路由表中存在；
- Chatflow 图结构完整（边两端存在）、9 类意图都有出边；
- 16 个代码节点全部通过 `compile`；
- 9 个 HTTP 节点都带鉴权头；
- 资产中不含 `sk-*` 形式的明文密钥。

**它不能替代真机导入**：Dify 版本差异、变量渲染、节点 schema 校验
都必须在 Docker 就绪后实际验证。

---

## 七、故障排查

| 现象 | 原因/处理 |
|---|---|
| 工具测试连接失败 | 容器内不能用 localhost；改 `host.docker.internal`；确认 API 监听地址 |
| 401 AUTH_FAILED | Dify 工具授权/HTTP 头未带 `X-API-Key`，或 Key 不一致 |
| DSL 导入版本不匹配 | 记录 Dify 版本；按节点表手动搭建或升级 DSL 格式（未验证） |
| 模型设置分支只显示状态 | 预期行为：写操作在 `/admin`，避免 Key 进入对话 |
| 任务一直 running | 查看 progress；服务重启会把遗留任务标 failed，可 resume |
| 问答拒答 | 先确认论文已索引：`python tools/check_index_consistency.py` |
