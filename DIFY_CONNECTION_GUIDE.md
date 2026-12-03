# DIFY_CONNECTION_GUIDE.md — Dify 与 PaperFlow 连接指南（Phase 8）

> 本文覆盖：网络连通性（Docker 场景重点）、API 地址、鉴权、超时、HTTP 节点配置、
> 参数映射、响应解析、验证步骤与故障排查。Dify 侧资产见 `dify/`（OpenAPI 15 工具 + Chatflow DSL 34 节点）。

---

## 一、网络连通性（最容易踩坑）

Dify 运行在 Docker 容器里时，**容器内的 `localhost` 是容器自己**，不是 Windows 主机。
按部署方式选择地址：

| Dify 部署方式 | PaperFlow 地址（Dify 内填） | 说明 |
|---|---|---|
| Docker Desktop（Windows，推荐） | `http://host.docker.internal:8600` | Docker Desktop 内置该域名指向宿主机；实测可用（Phase 2/3 冒烟） |
| Docker Engine（Linux/WSL2） | `http://<Windows 主机局域网 IP>:8600` | 需把 API 绑定改为 `0.0.0.0` 或 `::`，并放行防火墙 8600 |
| 本机直装（非 Docker） | `http://127.0.0.1:8600` | 同一台机器 |
| 另一台电脑访问 | `http://<主机 IP>:8600` | API 绑 `0.0.0.0` + 防火墙放行 + **必须设置 API Key** |

### 关键配置（Docker 场景）

1. **API 绑定**：默认 `127.0.0.1` 只允许本机进程访问；Docker 容器通过
   `host.docker.internal` 访问宿主机时，目标仍是宿主机的回环地址——Docker Desktop
   会做端口转发，实测 `127.0.0.1:8600` 可被容器访问。若不通，改为 `--host 0.0.0.0`
   并在 Windows 防火墙放行 8600（仅专用网络）。
2. **Ollama 不要绑定 0.0.0.0**：Dify 只应访问 PaperFlow API，不直连 Ollama
   （安全要求）。实测 Ollama 监听 `127.0.0.1:11434`，无需改动。
3. **防火墙**：`New-NetFirewallRule -DisplayName "PaperFlow API" -Direction Inbound -LocalPort 8600 -Protocol TCP -Action Allow -Profile Private`（需管理员）。

### 连通性自检（在 Dify 容器内）

```bash
docker exec -it docker-api-1 sh -c "wget -qO- http://host.docker.internal:8600/api/v1/health"
```

返回 `success:true` 即通。若失败：先在宿主机 `curl` 确认 API 正常，再查防火墙/绑定地址。

---

## 二、API 基础配置

| 配置项 | 值 | 位置 |
|---|---|---|
| Base URL | `http://host.docker.internal:8600` | DSL 环境变量 `PAPERFLOW_API_URL` / OpenAPI servers |
| 鉴权 | `X-API-Key: <PAPERFLOW_API_KEY>` | 自定义工具「授权」或 HTTP 节点「授权 → API Key」 |
| Content-Type | `application/json` | 所有 POST |
| 超时（同步接口） | search 90s、qa 180s、papers/tasks 30s | HTTP 节点 timeout |
| 超时（异步提交） | 30s（提交即返回 task_id） | pipeline/download/analyze/compare |
| 轮询 | 3–5s 起，退避至 10s，终态停止 | Agent 或页面逻辑 |

> API Key 未设置时所有接口开放（本地开发默认）；**绑定非回环地址且无 Key 时，
> 服务启动会打印安全警告**。生产/局域网务必设置。

## 三、HTTP 节点配置模板（Chatflow）

```yaml
method: post
url: "{{#env.PAPERFLOW_API_URL#}}/api/v1/pipeline"
headers: "Content-Type:application/json"
authorization:            # 设置了 API Key 时
  type: api-key
  config: { type: header, name: X-API-Key, value: "{{#env.PAPERFLOW_API_KEY#}}" }
body:
  type: json
  data: '{"query":"{{#code_body.query#}}","limit":3,"auto_download":true,"auto_analyze":true,"auto_classify":true}'
timeout: { connect: 10, read: 30, write: 10 }
```

## 四、工具参数映射（15 个 OpenAPI 工具）

| 工具 | 方法/路径 | 必填参数 | 关键可选参数 | 返回 data |
|---|---|---|---|---|
| `paperflow_search` | POST /search | query | year_start/year_end/authors/venue/limit(≤50)/sources | results[]、total、search_id、warnings |
| `paperflow_download` | POST /download | paper_ids[] | search_id、**confirm**（>1 篇必须 true） | task_id、status、duplicate |
| `paperflow_pipeline` | POST /pipeline | query | limit(≤20)、auto_download/analyze/classify、sources | task_id、status |
| `paperflow_task_status` | GET /tasks/{task_id} | task_id | — | status/stage/stage_label_en/progress/result_summary/duration/error_message |
| `paperflow_task_list` | GET /tasks | — | status、limit | items[] |
| `paperflow_task_cancel` | POST /tasks/{id}/cancel | task_id | — | 任务快照 |
| `paperflow_task_resume` | POST /tasks/{id}/resume | task_id | — | 新 task_id |
| `paperflow_list_papers` | GET /papers | — | keyword/category/year/page/page_size | items[]、total |
| `paperflow_paper_detail` | GET /papers/{id} | paper_id | — | paper/analysis/classification/tags/file |
| `paperflow_analyze_paper` | POST /papers/{id}/analyze | paper_id | — | task_id |
| `paperflow_reparse_paper` | POST /papers/{id}/reparse | paper_id | — | task_id |
| `paperflow_reclassify_paper` | POST /papers/{id}/reclassify | paper_id | — | task_id |
| `paperflow_compare` | POST /compare | paper_ids[2–10] | use_llm | task_id（结果含 markdown） |
| `paperflow_qa` | POST /qa | question | paper_id、top_k(≤20) | answer/answerable/citations/evidence |
| `paperflow_health` | GET /health | — | — | status/ollama/tasks |

**参数映射要点**：
- `paper_id` 有两种前缀：候选 `C-`（检索结果，仅用于下载）与库内 `P-`（分析/详情/问答/比较）；
- `search_id` 来自 `/search` 返回，传给 `/download` 可限定候选范围；
- 所有响应统一信封：`{"success":true,"data":{...}}` / `{"success":false,"error_code","message","details"}`。

## 五、响应解析（Chatflow code 节点约定）

| 场景 | 解析方式 |
|---|---|
| 成功判定 | `data.success === true` |
| 任务提交 | `data.data.task_id`；`data.data.duplicate` 为 true 表示合并到既有任务 |
| 任务进度 | `data.data.status ∈ {pending,running,completed,failed,cancelled}`；`stage_label_en` 直接展示；`result_summary.success_count/failure_count` 给计数 |
| 比较报告 | 任务 `result.markdown`（Chatflow 任务中心已支持单任务展开） |
| 问答 | `answer`、`citations[].title/page/quote`、`evidence[]`；`answerable=false` 时展示 `reason`（业务结果，不是错误） |
| 错误 | `error_code` 映射提示（见 `docs/API_ENDPOINTS.md` 错误码表） |

## 六、接入验证清单（按顺序）

1. 宿主机 `curl /health` 返回 success → API 正常；
2. Dify 容器内 `wget /health` 返回 success → 网络通；
3. Dify 工具「测试」调用 `paperflow_health` 成功；
4. Chatflow 预览发送"搜索 2023 年以后的多模态对齐论文" → 返回候选列表；
5. 发送"流水线处理 多模态对齐，只要 1 篇" → 返回 task_id；
6. 发送"任务 <task_id> 进度" → 状态/阶段推进到 completed；
7. 发送"库里有什么" → 文献库列表；
8. 发送"比较 P-xxx 与 P-yyy" → 提交比较任务，完成后任务详情展开报告。

## 七、故障排查

| 现象 | 排查顺序 |
|---|---|
| Dify 报连接失败/超时 | ① 宿主机 curl 是否通；② 容器内 wget；③ 地址是否写成容器内 localhost；④ 防火墙 8600 |
| 401 AUTH_FAILED | Dify 节点未带 `X-API-Key` 或值与 `.env` 不一致 |
| 404 路径不存在 | Base URL 少了 `/api/v1` 或多了尾部斜杠 |
| 422 INVALID_PARAM | 看 `details.errors`；常见：query 空、limit 超限、paper_ids 少于 2（compare） |
| 422 CONFIRM_REQUIRED | 批量下载需 `confirm=true`（单篇不需要） |
| 413 PAYLOAD_TOO_LARGE | 请求体 >2MB（本系统不接受批量正文，只接受 ID 列表） |
| 503 MODEL_LOAD_FAILED | Ollama 模型未拉取；`/llm/preflight` 自检 |
| SSE 无事件 | 用 `GET /tasks/{id}/events`；确认任务存在且未终态（终态会立即发 done 并关闭） |
| 中文乱码 | 请求头 `Content-Type: application/json` 且 UTF-8；Dify 变量不要二次转义 |
