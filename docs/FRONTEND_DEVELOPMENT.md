# 前端开发指南

> 当前范围（阶段 2–7）：完整的 React 前端——概览、论文发现、文献库、任务中心（SSE）、
> AI 助手（RAG + 多论文比较）、模型设置、系统设置。所有页面使用真实 API，无 mock 数据。

---

## 一、环境要求

| 项 | 版本/说明 |
|---|---|
| Node.js | ≥ 20（本机验证：v22.22.2） |
| npm | ≥ 10（本机验证：10.9.7） |
| 后端 | Python 3.11 + `D:/anaconda3/envs/local-agent/python.exe` |
| 后端地址 | `http://127.0.0.1:8600` |

不使用 Docker、Docker Compose、Dify 或任何容器化部署。

---

## 二、安装与启动

```bash
# 1) 启动后端（另开终端，项目根目录）
D:/anaconda3/envs/local-agent/python.exe -m uvicorn app.api.main:app --host 127.0.0.1 --port 8600

# 2) 安装前端依赖
cd frontend
npm install

# 3) 开发模式
npm run dev
# → http://localhost:5173
```

其他命令：

```bash
npm run typecheck   # TypeScript 项目检查（tsc -b）
npm run test        # Vitest 单元测试（SSE 帧解析、格式化）
npm run build       # 类型检查 + 生产构建（frontend/dist）
npm run preview     # 预览生产构建（默认 4173）
```

### 生产部署：FastAPI 同源托管

`npm run build` 后，FastAPI 会自动托管 `frontend/dist`：

- `/` → `index.html`（SPA fallback）
- `/assets/*` → 构建产物
- `/api/*` → 业务接口（不会被 SPA fallback 吞掉，未知接口仍返回 JSON 404）
- `/admin` → 旧版运维静态页（保留，不再作为主入口）

因此生产环境只需要一个进程，不需要额外的 Nginx。若用 Nginx，也可以自行配置
反代 `/api` + SPA fallback，行为一致。

---

## 三、Vite 代理

`frontend/vite.config.ts`：

```ts
const proxyTarget = process.env.PF_PROXY_TARGET?.trim() || 'http://127.0.0.1:8600'
server: { port: 5173, strictPort: true, proxy: { '/api': { target: proxyTarget, changeOrigin: true } } }
```

- 浏览器只请求同源 `/api/v1/*`，**不硬编码**后端地址；
- 需要用另一个后端实例联调（例如不想重启正在运行的 8600）时：

```bash
PF_PROXY_TARGET=http://127.0.0.1:8601 npm run dev
```

- 可通过 `.env.local` 的 `VITE_API_BASE_URL` 覆盖前缀（默认 `/api/v1`）。

---

## 四、鉴权与安全边界

- 后端未设置 `PAPERFLOW_API_KEY` 时，本机可直接访问；
- 若启用了鉴权，在「系统设置 → 访问密钥」中填写，或：

```js
sessionStorage.setItem('paperflow_api_key', '<访问 Key>')
```

关闭标签页即失效，不写入磁盘、不进入构建产物。

**禁止**：

- 把 `PAPERFLOW_API_KEY` 写入 `VITE_*` 环境变量（会被打包进 JS）；
- 在前端保存模型供应商的 API Key（模型 Key 只存后端，DPAPI/Fernet 加密；
  前端表单提交后不回填、不缓存）；
- 在前端直连 Ollama（11434）或读取 SQLite/Chroma 路径。

---

## 五、目录结构

```text
frontend/
├── public/paperflow.svg
├── src/
│   ├── api/
│   │   ├── client.ts        Axios 实例、鉴权头、错误归一化、request_id
│   │   ├── types.ts         后端 Schema/真实响应对应的 TS 类型
│   │   ├── health.ts        /health、/llm/preflight、/usage/summary
│   │   ├── dashboard.ts     /dashboard 聚合
│   │   ├── papers.ts        列表/详情/编辑/删除/重解析/重分类/重建索引/facets
│   │   ├── search.ts        /search、/download（支持 ccf_only）、/pipeline
│   │   ├── tasks.ts         /tasks、取消、恢复
│   │   ├── models.ts        /models CRUD、测试、任务绑定、embedding、usage
│   │   ├── qa.ts            /qa、/compare
│   │   ├── ccf.ts           /ccf/catalog、/ccf/check、/ccf/paper/{id}
│   │   ├── imports.ts       /import/scan、/import/start
│   │   └── agent.ts         /agent/chat、/agent/tools
│   ├── components/          Header/Sidebar/连接状态/错误边界/状态包装
│   │   ├── PaperDetailDrawer.tsx / PaperEditModal.tsx
│   │   ├── TaskDetailDrawer.tsx  / TaskStatusTag.tsx
│   │   ├── ModelFormModal.tsx    / Markdown.tsx / QueryState.tsx
│   ├── hooks/useTaskEvents.ts   SSE（fetch-stream）+ 单元测试
│   ├── layouts/MainLayout.tsx
│   ├── lib/format.ts            时间/耗时/错误文案/截断
│   ├── pages/               Dashboard / Discovery / Library / LocalImport /
│   │                        TaskCenter / Assistant / ModelSettings / SystemSettings / NotFound
│   ├── router/index.tsx
│   ├── styles/global.css
│   ├── App.tsx              ConfigProvider + QueryClient + Router
│   └── main.tsx
├── .env.example
├── package.json
├── tsconfig*.json
└── vite.config.ts
```

---

## 六、API 客户端约定

```ts
import { papersApi } from '../api/papers'
import { modelsApi } from '../api/models'

const page = await papersApi.list({ page: 1, page_size: 20, index_status: 'indexed' })
const models = await modelsApi.list({ kind: 'chat' })
```

- 返回值已解包为 `data`（不重复处理 `{success, data}` 信封）；
- 失败统一抛 `ApiError`：`code / message / status / requestId / details`；
- 只读请求支持 `AbortSignal`（TanStack Query 自动传入）；
- 请求 ID 从响应头 `X-Request-ID` 读取，用于错误提示与日志排查；
- **不伪造类型**：`types.ts` 的字段均对照运行中实例的真实响应核对过
  （例如用量行是 `ts/task_type/duration_s/cache_hit`，不是猜的 `timestamp/seconds`）。

### 后端版本差异

新增接口（`/dashboard`、`/papers/facets`、`PUT|DELETE /papers/{id}`、`/models/*`）需要
**重启 FastAPI** 才生效。旧进程会返回 404；前端显示"接口不可用"，不伪造数据。

---

## 七、SSE

`useTaskEvents(taskId, { enabled })`：

- 使用 `fetch` + `ReadableStream`，因为原生 `EventSource` 不支持自定义 `X-API-Key`；
- 解析 `status / progress / done` 事件（`parseFrame` 已导出并有单元测试）；
- 组件卸载或 taskId 变化时 abort；
- 断线最多重连 3 次（1s/2s/4s），收到 `done` 后不再重连；
- **前端断开不会取消后端任务**，也不修改任务状态；
- 任务中心在存在 pending/running 任务时每 5s 轮询列表，SSE 只负责当前打开任务的细粒度进度。

---

## 八、常见问题

| 现象 | 排查 |
|---|---|
| 页面显示"后端未连接" | 后端是否在 8600 启动；`curl http://127.0.0.1:8600/api/v1/health` |
| 401 / 访问被拒绝 | 后端启用了 `PAPERFLOW_API_KEY`，在「系统设置」填写访问 Key |
| `/dashboard`、`/models` 404 | 运行中的 FastAPI 是旧进程；重启后端后可用 |
| 论文列表筛选不生效 | 同上是旧进程；`/papers/facets` 也需要重启后才有 |
| 端口 5173 被占用 | `strictPort` 会直接报错；关闭占用进程或修改 `vite.config.ts` |
| 生产构建后刷新 404 | 用 FastAPI 托管时已内置 SPA fallback；自建 Nginx 需自行配置回退 |
| 模型测试连接超时 | 云端冷启动可能 10–30s；本地 Ollama 未拉取模型会 404（`MODEL_LOAD_FAILED`） |

---

## 九、已知限制

- 会话历史存在浏览器 `localStorage`（最多 30 条），不跨设备同步、不写入后端；
- 停止生成只中断 HTTP 请求，后端线程可能仍完成本次推理（不会写库）；
- 比较任务的结果在任务中心，页面内轮询只展示最近一次；
- 无深色主题与国际化（当前仅中文、浅色学术风格）。
