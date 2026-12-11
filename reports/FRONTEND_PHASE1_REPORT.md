# FRONTEND_PHASE1_REPORT.md — Dify 清理 + React 前端初始化

> 执行时间：2026-12-03 19:20–19:50（GMT+8）
> 项目：`D:\学习\PapperFlow`｜后端：FastAPI `127.0.0.1:8600`（运行中）
> 性质：阶段 1，仅完成基础框架与 Dashboard；未提前实现其他业务页面。

---

## 1. Dify 清理情况

**已删除（项目内，Git 可恢复）**：

| 文件 | 说明 |
|---|---|
| `dify/paperflow_openapi.yaml` | Dify 工具导入用 OpenAPI（含 Dify operationId / host.docker.internal） |
| `dify/dsl/paperflow_chatflow.yml` | Dify Chatflow DSL |
| `dify/README.md` | Dify 部署说明 |
| `tools/validate_dify_assets.py` | 仅校验 Dify 资产 |
| `docs/DIFY_SETUP.md` | Dify 部署/网络说明 |
| `docs/DIFY_APP_DESIGN.md` | Dify 前端设计 |
| `DIFY_CONNECTION_GUIDE.md` | Dify 接入指南 |
| `DIFY_INTEGRATION_PLAN.md` | Dify 集成计划 |

目录 `dify/` 已移除。**未提交 Git**，`git status` 显示为 `D`。

**保留**：`reports/DIFY_UI_AUDIT.md` 及 `reports/` 下所有审计历史；
`docs/MODEL_INTEGRATION_PLAN.md` 保留为历史设计（顶部已加“已过时”横幅）。

**引用检查**：Python / TypeScript 代码不再引用上述文件；`requirements.txt` 无 Dify 依赖；
README、`docs/ARCHITECTURE.md`、`docs/API_ENDPOINTS.md` 已改为 React 前端。

---

## 2. Docker 下载文件清理情况

以下路径经确认后**移入回收站**（非永久删除）：

| 路径 | 类型 | 规模 |
|---|---|---|
| `C:\Users\obullo\Downloads\docker-install\Docker Desktop Installer.exe` | 文件 | 603,889,584 bytes |
| `C:\Users\obullo\dify-main\` | 目录 | 17,888 文件 / 161.8MB |
| `C:\Users\obullo\install-dify.ps1` | 文件 | 4,230 bytes |

验证：三者均不存在；`Downloads\docker-install` 目录已随文件删除消失。
未清理 Downloads 其他内容，未删除 Conda/Ollama/论文数据。

---

## 3. 是否仍安装 Docker

**否**。`C:\Program Files\Docker\Docker\Docker Desktop.exe` 不存在；未执行安装或卸载。
此前 WSL 被安全策略阻断，Docker Desktop 无法在本机运行（Windows 家庭版，无 Hyper-V 后端）。

---

## 4. Node.js / npm 环境

| 项 | 版本 |
|---|---|
| Node.js | v22.22.2 |
| npm | 10.9.7 |
| 项目内既有 React/Vite | 无（`frontend/` 为新建） |

---

## 5. React 初始化结果

- 目录：`frontend/`
- 技术栈：React 18.3.1 + TypeScript 5.9.3 + Vite 6.4.6 + Ant Design 5.29.3 +
  React Router 6.30.6 + TanStack Query 5.108.4 + Axios 1.22.0
- 未使用 Next.js / SSR / Docker / Dify。
- 依赖安装：`npm install` 成功，166 个包。

---

## 6. 前端目录结构

```text
frontend/
├── public/paperflow.svg
├── src/
│   ├── api/
│   │   ├── client.ts        Axios 实例、X-API-Key、错误归一化、request_id
│   │   ├── types.ts         依据后端 Schema/真实响应定义
│   │   ├── health.ts        /health、/llm/preflight、/usage/summary
│   │   ├── papers.ts        /papers、/papers/{id}
│   │   ├── tasks.ts         /tasks、cancel、resume
│   │   └── models.ts        /models、/models/effective（预留）
│   ├── components/          AppHeader / AppSidebar / ConnectionStatus
│   ├── hooks/useTaskEvents.ts
│   ├── layouts/MainLayout.tsx
│   ├── pages/               Dashboard / ComingSoon / NotFound
│   ├── router/index.tsx
│   ├── styles/global.css
│   ├── App.tsx
│   └── main.tsx
├── .env.example
├── index.html
├── package.json / package-lock.json
├── tsconfig.json / tsconfig.app.json / tsconfig.node.json
└── vite.config.ts
```

共 18 个 `src` 源文件。

---

## 7. 新增依赖

| 包 | 版本 | 用途 |
|---|---|---|
| react / react-dom | 18.3.1 | UI |
| react-router-dom | 6.30.6 | 路由 |
| antd | 5.29.3 | 组件库 |
| @ant-design/icons | 5.6.1 | 图标 |
| @tanstack/react-query | 5.108.4 | 请求缓存 |
| axios | 1.22.0 | HTTP |
| vite | 6.4.6 | 构建 |
| @vitejs/plugin-react | 4.7.0 | React 插件 |
| typescript | 5.9.3 | 类型 |
| @types/react / @types/react-dom | 18.3.32 / 18.3.7 | 类型 |

未引入第二个数据请求库。

---

## 8. API Client 实现

`src/api/client.ts`：

- Base URL：`VITE_API_BASE_URL`（默认 `/api/v1`），开发期走 Vite 代理；
- 超时：默认 30s，可按请求覆盖（preflight 120s）；
- 鉴权：从 `sessionStorage` 读取访问 Key → `X-API-Key`；**不写入 VITE_*、不进入构建产物**；
- 统一解包 `{success,data,message}`；
- 错误统一为 `ApiError`：`code / message / status / requestId / details`；
- 读取响应头 `X-Request-ID`，错误提示可带 request_id；
- 只读请求支持 `AbortSignal`；
- 网络错误/超时/401/HTTP 状态均有明确中文提示。

---

## 9. 已连接的真实 API（实测）

| 接口 | 验证方式 | 结果 |
|---|---|---|
| `GET /api/v1/health` | Vite 代理 `:5173/api/v1/health` | 200，`status=ok`、`ollama=up` |
| `GET /api/v1/papers?page_size=100` | 浏览器渲染 + 代理 | 200，总数 3、索引 3 |
| `GET /api/v1/tasks?limit=50` | 浏览器渲染 | 200，最近 16 条、失败 5 条 |
| `GET /api/v1/usage/summary` | 浏览器渲染 | 200，调用 0 次（真实账本） |
| `GET /api/v1/llm/preflight` | 直接调用（按钮触发） | 200，`llm=ok` |

Dashboard 渲染实测（无头 Chrome）：

```
论文总数 3｜已建立索引 3｜运行中任务 0｜最近 16 条任务中失败 5 条
Ollama up｜后端已连接
```

---

## 10. 尚未实现 / 运行中后端不可用的接口

| 接口 | 状态 | 说明 |
|---|---|---|
| `GET /api/v1/dashboard` | 源码已实现；**运行中旧进程 404** | 前端 Dashboard 改用多接口聚合，避免依赖新版 |
| `GET /api/v1/models/*` | 源码已实现；**运行中旧进程 404** | `models.ts` 仅预留类型与调用；重启后端后可用 |
| `/search`、`/download`、`/pipeline`、`/qa`、`/compare`、`reparse/reclassify/reindex` | 后端已有 | 前端未接页面（本阶段范围外） |

前端对 404 显示“接口不可用/需重启后端”，**不伪造成功响应或统计数据**。

---

## 11. 页面实现情况

| 页面 | 状态 |
|---|---|
| Dashboard `/` | ✅ 真实数据（健康、论文数、索引数、任务、用量、模型检测按钮） |
| 论文发现 `/discovery` | ⏳ 明确“开发中”占位 |
| 我的文献库 `/library` | ⏳ 占位 |
| 任务中心 `/tasks` | ⏳ 占位 |
| AI 助手 `/assistant` | ⏳ 占位 |
| 模型设置 `/models` | ⏳ 占位 |
| 系统设置 `/settings` | ⏳ 占位 |
| 404 | ✅ |

布局：左侧导航（可折叠/响应式断点）、顶部 Header（连接状态 30s 轮询）、主内容区。
视觉：浅色学术工具风格、Ant Design 规范、桌面优先、基本响应式。

---

## 12. SSE 实现情况

`src/hooks/useTaskEvents.ts`：

- fetch + ReadableStream（原生 EventSource 不能带 `X-API-Key`）；
- 解析 `status / progress / done`；
- 组件卸载/taskId 变化 abort；
- 断线最多重连 3 次（1s/2s/4s），收到 `done` 停止；
- 只读，不取消任务、不改任务状态、不伪造进度；
- **尚未在页面使用**（任务中心后续阶段接入）。

---

## 13. TypeScript 检查结果

```
npm run typecheck → tsc -b
退出码 0，无错误
```

`strict: true`、`noUnusedLocals`、`noUnusedParameters` 均开启；无 `any` 滥用。

---

## 14. Build 结果

```
npm run build → tsc -b && vite build
✓ 3143 modules transformed
dist/index.html                 0.80 kB
dist/assets/index-*.css         5.41 kB
dist/assets/index-*.js         24.82 kB
dist/assets/react-*.js         60.61 kB
dist/assets/data-*.js         109.98 kB
dist/assets/antd-*.js       1,012.01 kB (gzip 318.08 kB)
✓ built in 16.15s
```

已配置手动分包（react / antd / data）。AntD 体积仍有 500kB 警告，属于组件库体积，
不影响构建成功；后续可做路由级懒加载。

---

## 15. 测试结果

| 项 | 结果 |
|---|---|
| 前端单元测试 | 项目尚无前端测试框架；本阶段未引入（避免过度依赖） |
| TypeScript | ✅ 通过 |
| 生产构建 | ✅ 通过 |
| 代理连通性 | ✅ `/api/v1/health`、`/api/v1/papers` 经 5173 返回 200 |
| 浏览器渲染 | ✅ 无头 Chrome 渲染出真实统计值，无连接错误 |
| 后端测试 | 本阶段未改业务逻辑；上一阶段基线 466 passed |

---

## 16. 修改文件列表（Git 未提交）

**新增**：

```
frontend/（package.json、package-lock.json、vite.config.ts、tsconfig*.json、
          index.html、.env.example、public/paperflow.svg、src/ 18 个文件）
docs/FRONTEND_DEVELOPMENT.md
reports/FRONTEND_MIGRATION_CLEANUP.md
reports/FRONTEND_PHASE1_REPORT.md
```

**修改**：

```
.gitignore                排除 frontend/node_modules、dist、.vite、*.tsbuildinfo
README.md                 前端章节、目录、限制、文档索引
.env.example              注释改为“前端/API 调用方”
requirements.txt          注释改为“前端/API 调用方”
docs/ARCHITECTURE.md      交互层改为 React；限制更新
docs/API_ENDPOINTS.md     Dify 章节替换为“前端接入（React）”
docs/MODEL_INTEGRATION_PLAN.md  顶部加“历史设计已过时”横幅
docs/SECURITY.md          Dify 表述改为前端安全边界
docs/OBSERVABILITY.md     顶部加历史说明
DEPLOYMENT_GUIDE.md       顶部加“Dify 方案已废弃”说明
USER_GUIDE.md             同上
SECURITY_CHECKLIST.md     同上
app/api/errors.py         注释：Dify → 前端/调用方
app/api/observability.py  注释
app/api/schemas.py        注释
app/api/services/api_service.py  注释
app/assist/qa.py          注释
app/assist/retrieval.py   注释
app/llm/base.py           注释
app/rag/vector_store.py   注释
```

> 上一阶段遗留的 `app/library/library_service.py`、`app/library/vector_index.py`、
> `reports/benchmark-data/paper_detail.json` 仍未提交，已备份补丁。

---

## 17. 删除文件列表

项目内 8 个文件（见 §1）+ `dify/` 目录；个人目录 3 个目标（见 §2，回收站）。

---

## 18. 保留文件列表

- `reports/DIFY_UI_AUDIT.md` 及历史审计报告；
- `docs/MODEL_INTEGRATION_PLAN.md`（历史设计，已标注过时）；
- FastAPI 源码、API Schema、SQLite/Chroma、论文 PDF；
- `/admin` 静态运维页（非 Dify 资产）；
- 所有非 Dify 的文档、工具、测试。

---

## 19. 未解决问题

1. **运行中的 FastAPI 是旧进程**：`/dashboard`、`/models/*` 返回 404；重启后端即可用
   （未擅自重启用户服务）。
2. AntD 单 chunk 约 1MB（gzip 318KB），未做路由级懒加载。
3. Dashboard 的“已索引”统计仅基于单页最多 100 篇样本；超过时显示 `—`，
   待新版 `/dashboard` 提供全库精确值。
4. 前端尚无单元测试框架。
5. 访问 Key 目前通过 `sessionStorage` 手动设置，未做设置界面（安全优先）。
6. 生产部署需要同源反向代理（`/api` → 8600，SPA fallback 到 index.html）。

---

## 20. 下一阶段建议

1. 重启 FastAPI，确认 `/dashboard` 与 `/models/*` 可用（由用户执行或确认）。
2. 实现 Task Center：列表、详情、SSE 实时进度、取消/恢复（复用 `useTaskEvents`）。
3. 实现 Paper Discovery + My Library：搜索、筛选、详情、reparse/reclassify/reindex。
4. 实现 Model Settings：列表、连接测试、任务绑定；Key 使用密码框一次性提交。
5. 路由级懒加载 + 错误边界；补充 Vitest/Testing Library 基础测试。
6. 生产部署方案：Nginx/Caddy 同源代理 + SPA fallback。
