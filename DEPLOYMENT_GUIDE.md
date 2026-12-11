# DEPLOYMENT_GUIDE.md — PaperFlow 本地部署指南（Phase 8）
> **更新（2026-12-03）**：Dify / Docker 交互方案已废弃并清理；当前前端为
> `frontend/`（React + TypeScript + Vite）。本文中 Dify 相关章节仅作历史记录，
> 请以 `README.md` 与 `docs/FRONTEND_DEVELOPMENT.md` 为准。


> 目标：在一台 Windows 机器上把 PaperFlow 后端真正跑起来（Ollama + FastAPI + SQLite + Chroma + 本地 PDF），
> 并与 Dify 连接。本文命令均在本机实测过（除标注"可选"的服务化步骤）。

---

## 一、部署架构

```
┌────────────────────────── Windows 本机 ──────────────────────────┐
│  Dify（Docker Desktop，可选/已交付资产）                          │
│    │ http://host.docker.internal:8600                            │
│    ▼                                                            │
│  PaperFlow FastAPI（127.0.0.1:8600，单进程常驻）                  │
│    ├── Ollama（127.0.0.1:11434，仅回环监听）                      │
│    ├── SQLite（data/database/paper_registry_v2.sqlite，WAL）      │
│    ├── Chroma（data/chroma）                                     │
│    └── PDF（data/papers）                                        │
└─────────────────────────────────────────────────────────────────┘
```

## 二、前置条件

| 组件 | 要求 | 检查命令 |
|---|---|---|
| Python | 3.11+（本项目用 conda 环境 `local-agent`） | `D:\anaconda3\envs\local-agent\python.exe -V` |
| Ollama | 已安装并启动 | `ollama --version` |
| 生成模型 | qwen3:4b | `ollama list` |
| 嵌入模型 | nomic-embed-text | `ollama list` |
| 磁盘 | ≥ 10GB 可用（模型 ~3GB + 数据） | — |
| GPU（可选） | RTX 3060 6GB 实测可跑（21% 溢出 CPU） | `nvidia-smi` |

若模型缺失：

```powershell
ollama pull qwen3:4b
ollama pull nomic-embed-text
```

## 三、启动步骤（实测）

### 1. 配置环境变量（项目根目录 `.env`，参考 `.env.example`）

最小配置（本地开发）：

```ini
# 可选：启用 API 鉴权（强烈建议；Dify 侧同步填写）
PAPERFLOW_API_KEY=change-me-please
# 性能相关（Phase 4–5 实测推荐值）
PAPERFLOW_OLLAMA_KEEP_ALIVE=60m
PAPERFLOW_ANALYSIS_CONTEXT_CHARS=16000
PAPERFLOW_SEARCH_CACHE_TTL=3600
```

### 2. 启动 Ollama（若未作为服务运行）

```powershell
ollama serve
```

确认监听仅本机：`netstat -ano | findstr :11434` 应显示 `127.0.0.1:11434`（实测如此）。
若显示 `0.0.0.0:11434`，设置 `OLLAMA_HOST=127.0.0.1:11434` 后重启（安全要求：不暴露 Ollama）。

### 3. 启动 PaperFlow API

```powershell
cd D:\学习\PapperFlow
D:\anaconda3\envs\local-agent\python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600
```

启动日志应出现：

```
PaperFlow API 启动：{... 'auth': 'api_key', 'task_workers': 2 ...}
服务单例就绪：registry=N papers, task_db=D:\学习\PapperFlow\data\api\api_tasks.sqlite
Uvicorn running on http://127.0.0.1:8600
```

首次启动约 5s（导入 chromadb 等）；之后常驻，**不要用子进程模式逐请求启动**。

### 4. 健康检查

```powershell
curl http://127.0.0.1:8600/api/v1/health -H "X-API-Key: change-me-please"
# {"success":true,"data":{"status":"ok","ollama":"up",...}}

curl http://127.0.0.1:8600/api/v1/llm/preflight -H "X-API-Key: change-me-please"
# {"success":true,"data":{"llm":"ok"}}  ← 真实发一次 num_predict=1 的推理
```

### 5. （可选）注册为 Windows 服务

用 [NSSM](https://nssm.cc/) 或任务计划程序，把上面的 uvicorn 命令注册为开机自启：

```
nssm install PaperFlowAPI "D:\anaconda3\envs\local-agent\python.exe" "-m uvicorn app.api.main:app --host 127.0.0.1 --port 8600"
nssm set PaperFlowAPI AppDirectory "D:\学习\PapperFlow"
nssm start PaperFlowAPI
```

> 未实测（本机未安装 NSSM），命令为标准用法；服务化后注意工作目录与 `.env` 路径。

## 四、数据目录与备份

| 目录 | 内容 | 备份建议 |
|---|---|---|
| `data/database/paper_registry_v2.sqlite` | 论文/分析/分类/标签/下载记录 | 定期复制（WAL 模式先 `PRAGMA wal_checkpoint(TRUNCATE)`） |
| `data/papers/` | PDF 原文件 | 与库一起备份 |
| `data/chroma/` | 向量库 | 可重建（`--reindex`），优先级低 |
| `data/parsed/` | 解析 JSON + 缓存签名 | 可重建 |
| `data/api/api_tasks.sqlite` | 任务历史 | 可选 |
| `data/api/usage.jsonl` / `logs/events.jsonl` | 用量/事件日志 | 可选（按需清理） |

一键备份示例（PowerShell）：

```powershell
Compress-Archive -Path data\database,data\papers,data\api -DestinationPath backup-$(Get-Date -f yyyyMMdd).zip
```

## 五、升级与回滚

1. 升级：替换代码 → 重启 API（任务库自动迁移，schema 变更幂等）；
2. 回滚：恢复代码 + 用备份覆盖 `data/database`（WAL 文件同时恢复）；
3. 缓存签名变更（改 Prompt/模型）后，首次分析会自动重算并写新签名——属预期行为。

## 六、常见启动故障

| 现象 | 原因 | 处理 |
|---|---|---|
| 端口 8600 被占用 | 旧进程未退出 | `netstat -ano \| findstr :8600` 找到 PID 后结束 |
| `无法连接 Ollama` | Ollama 未启动/端口不符 | `ollama serve`；确认 `OLLAMA_HOST` |
| `MODEL_LOAD_FAILED` | 模型未拉取 | `ollama pull qwen3:4b` |
| `attempt to write a readonly database` | 数据目录只读/被其他进程锁定 | 检查目录权限；关闭占用 SQLite 的工具 |
| 启动报 `chromadb` 导入错误 | 依赖版本不符 | `pip install -r requirements.txt` |
| 任务一直 pending | 队列满（20）或 worker 卡死 | 看 `GET /tasks`；重启 API 会自动把遗留任务标记失败（可 resume） |
