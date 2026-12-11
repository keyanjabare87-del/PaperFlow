# SECURITY_CHECKLIST.md — PaperFlow 安全核查表（Phase 8）
> **更新（2026-12-03）**：Dify / Docker 交互方案已废弃并清理；当前前端为
> `frontend/`（React + TypeScript + Vite）。本文中 Dify 相关章节仅作历史记录，
> 请以 `README.md` 与 `docs/FRONTEND_DEVELOPMENT.md` 为准。


> 每项含：要求 → 实现状态 → 证据（代码位置/实测命令）→ 配置建议。
> 实测环境：Windows 本机，API 绑定 127.0.0.1:8600，`PAPERFLOW_API_KEY` 已启用。

---

## 总览

| # | 要求 | 状态 | 证据 |
|---|---|---|---|
| 1 | API 不直接暴露 Ollama | ✅ | Ollama 仅监听 `127.0.0.1:11434`；API 无任意生成代理端点 |
| 2 | API 不直接暴露 SQLite | ✅ | 无 SQL 查询端点；仅业务语义接口 |
| 3 | 不允许任意路径读取本地文件 | ✅ | 无路径参数；`paper_id` 仅作数据库主键；列表/详情已脱敏绝对路径 |
| 4 | 限制下载文件类型 | ✅ | 仅 PDF：Content-Type + `%PDF-` 魔数校验 |
| 5 | 校验 PDF | ✅ | `pdf_validator.py` 魔数 + 大小上限 200MB |
| 6 | 防止路径遍历 | ✅ | 用户输入不拼接文件路径；解析缓存文件名对 `/`、`\` 做替换 |
| 7 | 限制请求参数 | ✅ | Pydantic 边界（query≤500、limit≤50、page_size≤100、paper_ids≤20/10、top_k≤20）+ 请求体 ≤2MB（413） |
| 8 | 设置 API 鉴权 | ✅（可选启用） | `X-API-Key`；实测无 Key 401、有 Key 200 |
| 9 | 限制高消耗任务并发 | ✅ | 2 worker + 队列 20（超出 429）；LLM 单请求串行（显存约束） |
| 10 | 不允许未授权删除论文 | ✅ | **API 无删除端点**；删除仅 CLI，需交互确认或显式 `--yes` |
| 11 | 删除/批量下载需确认 | ✅ | 批量下载 `confirm=true` 强制（实测 422 CONFIRM_REQUIRED）；删除 CLI 二次确认 |
| 12 | 不泄漏敏感信息到日志 | ✅ | 日志只记路径/状态/耗时/参数键名；不记请求体、问题原文、API Key |

---

## 1. Ollama 不对外暴露

**要求**：Dify/外部只能访问 PaperFlow API，不能直连 Ollama。

- 实测：`netstat -ano | findstr :11434` → `TCP 127.0.0.1:11434`（仅回环）。
- API 只暴露 `/llm/preflight`（固定 `ping`，`num_predict=1`），**没有**接受任意 prompt
  的生成端点。
- 配置建议：若系统环境变量把 `OLLAMA_HOST` 设为 `0.0.0.0`，改回 `127.0.0.1:11434`。
- 残余风险：同机其他进程可访问 Ollama（本地单用户场景可接受）。

## 2. SQLite 不直接暴露

- 全部接口为业务语义（搜索/论文/任务/问答），无 SQL 执行、无表结构查询。
- 任务库 `api_tasks.sqlite` 与业务库分离；API 仅通过 TaskStore/Registry 访问。

## 3. 不允许任意路径读取

- 所有 `paper_id` 仅用于数据库主键查询；文件路径来自数据库记录，**不来自请求参数**。
- 实测：`GET /papers?page_size=3` 返回项**不含 `file_path`**，只有 `file_name`
  （Phase 8 新增脱敏）；详情接口同样处理。
- 残余风险：`/tasks/{id}` 的 result 中下载任务含 `pdf_path`（运维可读，属本机路径）；
  如需彻底隐藏，可在 `_redact_paths` 中一并处理（当前保留便于排查）。

## 4–5. 下载类型限制与 PDF 校验

- `app/download/downloader.py`：先看 Content-Type，再校验首块 `%PDF-` 魔数；
  HTML 错误页/非 PDF 立即中止；单文件上限 200MB（`max_bytes`）。
- 实测（Phase 7 场景 C）：3 篇下载 attempts=1、成功率 100%，未出现非 PDF 落盘。

## 6. 路径遍历防护

- 无任何"按路径读取"的接口；解析缓存文件名对 `/`、`\` 做替换
  （`AnalysisStore.parsed_path`），避免 `paper_id` 注入路径分隔符。
- 建议：如未来新增导出/下载原文件接口，必须限定 `data/papers` 前缀并做 `resolve()` 校验。

## 7. 请求参数限制（实测边界）

| 参数 | 限制 | 校验位置 |
|---|---|---|
| query | 1–500 字符 | `SearchRequest` / `PipelineRequest` |
| limit | 1–50（search）/ 1–20（pipeline） | Pydantic |
| page_size | 1–100 | `/papers` Query |
| paper_ids | ≤20（download）/ 2–10（compare） | Pydantic |
| top_k | 1–20 | `QaRequest` |
| 请求体 | **≤2MB**（实测 3MB → 413） | 中间件 Content-Length 检查 |
| 年份 | 1900–2100 | Pydantic |

## 8. API 鉴权（实测）

```powershell
# 未带 Key
curl -s -o NUL -w "%{http_code}" http://127.0.0.1:8600/api/v1/papers        # → 401
# 带 Key
curl -s -o NUL -w "%{http_code}" -H "X-API-Key: test-key-123" .../papers     # → 200
```

- 配置：`.env` 中 `PAPERFLOW_API_KEY=...`，Dify 侧工具/HTTP 节点填同一值。
- 未设置 Key 且绑定非回环地址时，启动日志会打印**安全警告**（Phase 8 新增）。
- 建议：局域网/多用户场景必须设置；本机单用户可不设。

## 9. 高消耗任务并发限制

- 任务池 2 worker（`PAPERFLOW_API_TASK_WORKERS`），等待队列 20（超出 429 `TASK_QUEUE_FULL`）。
- Ollama 单请求串行：6GB 显存下双路推理必 OOM（Phase 7 实测 21% 已溢出 CPU）。
- 同步接口（search/qa）在独立线程池（4 线程）+ 超时（90s/180s），避免拖垮任务池。

## 10. 删除与确认机制

- **API 没有删除端点**——外部无法通过 HTTP 删除论文（要求"不允许未经授权删除"）。
- 删除只能通过 CLI：`python -m app.library.run_library --delete <paper_id>`，
  交互式确认；非交互环境必须显式 `--yes`（实测代码位置：`run_library.py:443`）。
- 批量下载：>1 篇必须 `confirm=true`（实测 422），单篇无需确认。
- 建议：如需在 Dify 暴露删除，必须先加"二次确认 + 审计日志"设计，本期不做。

## 11. 日志脱敏（Phase 6 实测）

- `events.jsonl` 字段：request_id / task_id / module / operation / duration / status / error /
  params_keys（**仅键名**）。
- 不记录：请求体、查询串、用户问题原文、API Key。
- 实测：`http.request` 事件只含 `GET /api/v1/tasks/...` 路径，不含查询参数。

## 12. 剩余风险与建议（如实声明）

| 风险 | 等级 | 建议 |
|---|---|---|
| API Key 为单一静态密钥，无轮换/速率限制 | 中 | 局域网部署时在反向代理层加 IP 白名单/限流 |
| 同机进程可访问 Ollama 与 SQLite 文件 | 低 | 单用户桌面场景可接受；多用户需系统账户隔离 |
| 任务 result 中保留本机 pdf_path | 低 | 对外部署时统一脱敏 |
| Dify 容器与宿主机同网段，无 TLS | 低 | 本机场景可接受；跨机部署建议加 Caddy/Nginx + HTTPS |
| 无审计日志（谁删了什么） | 中 | 若开放删除能力，先补审计事件（events.jsonl 加 actor 字段） |
