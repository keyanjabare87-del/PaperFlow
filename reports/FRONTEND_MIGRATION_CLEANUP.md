# FRONTEND_MIGRATION_CLEANUP.md — Dify / Docker 资产清理

> 执行时间：2026-12-03 19:20–19:40（GMT+8）
> 原则：精确目标、逐项确认、可恢复（项目文件由 Git 记录；个人文件移入回收站）。
> **未提交 Git**。

---

## 一、清理前状态

### 1.1 Git

```
分支：main
提交：562e63c chore: 初始化版本控制（阶段 9 交付基线）
未提交修改（清理前，来自上一阶段）：
  M app/library/library_service.py
  M app/library/vector_index.py
  M reports/benchmark-data/paper_detail.json
```

已保存补丁与状态快照：

- `backups/uncommitted-before-frontend.patch`
- `backups/git-status-before-frontend.txt`

未执行 `git reset` / `git clean` / 强制 checkout。

### 1.2 目标核对

| 目标 | 存在 | 性质 | 规模 |
|---|---|---|---|
| `dify/` | 是 | 3 个文件：OpenAPI、Chatflow DSL、README | 93,651 bytes |
| `tools/validate_dify_assets.py` | 是 | 仅校验 Dify 资产 | 6,862 bytes |
| `docs/DIFY_SETUP.md` | 是 | Dify 部署说明 | 5,943 bytes |
| `docs/DIFY_APP_DESIGN.md` | 是 | Dify 前端设计 | 8,283 bytes |
| `DIFY_CONNECTION_GUIDE.md` | 是 | Dify 接入指南 | 7,808 bytes |
| `DIFY_INTEGRATION_PLAN.md` | 是 | Dify 集成计划 | 8,943 bytes |
| `C:\Users\obullo\Downloads\docker-install\Docker Desktop Installer.exe` | 是 | Docker 安装包 | 603,889,584 bytes |
| `C:\Users\obullo\dify-main\` | 是 | Dify 源码（含 docker-compose） | 17,888 文件 / 161.8MB |
| `C:\Users\obullo\install-dify.ps1` | 是 | 仅用于安装 Docker/Dify | 4,230 bytes |

Docker Desktop 安装状态：**未安装**（`C:\Program Files\Docker\Docker\Docker Desktop.exe` 不存在）。

---

## 二、删除清单（项目内，Git 可恢复）

| 文件 | 大小 | SHA-256 前 16 位 |
|---|---|---|
| `dify/paperflow_openapi.yaml` | 18,894 | `025a47f78a53c8be` |
| `dify/dsl/paperflow_chatflow.yml` | 63,455 | `fe09a70bc071d760` |
| `dify/README.md` | 11,302 | `00a7e4e820efc255` |
| `tools/validate_dify_assets.py` | 6,862 | `cb83ba72f318bf05` |
| `docs/DIFY_SETUP.md` | 5,943 | `972128ab3252ecd8` |
| `docs/DIFY_APP_DESIGN.md` | 8,283 | `f99d0b908a73b736` |
| `DIFY_CONNECTION_GUIDE.md` | 7,808 | `a1535505ba4fd05b` |
| `DIFY_INTEGRATION_PLAN.md` | 8,943 | `ccfce6c984a4a510` |

目录 `dify/`（含 `dify/dsl/`）已移除。

删除后验证：`git status` 显示上述文件为 `D`（未暂存、未提交）；`grep` 确认 Python/TS 代码不再引用
`dify/`、`validate_dify_assets`、`DIFY_SETUP`、`DIFY_CONNECTION_GUIDE`、`DIFY_INTEGRATION_PLAN`。

---

## 三、删除清单（个人目录，已移入回收站）

以下操作使用 `Microsoft.VisualBasic.FileIO` 的 `SendToRecycleBin`，**未永久删除**：

| 路径 | 类型 | 大小 |
|---|---|---|
| `C:\Users\obullo\Downloads\docker-install\Docker Desktop Installer.exe` | 文件 | 603,889,584 bytes |
| `C:\Users\obullo\dify-main\` | 目录 | 17,888 文件 / 161.8MB |
| `C:\Users\obullo\install-dify.ps1` | 文件 | 4,230 bytes |

`C:\Users\obullo\Downloads\docker-install\` 文件删除后目录自动消失。

验证：三者 `Test-Path` 均为 `False`；Docker Desktop 仍未安装。

---

## 四、保留清单与理由

| 保留项 | 理由 |
|---|---|
| `reports/DIFY_UI_AUDIT.md` | 审计历史，按要求保留 |
| `reports/IMPLEMENTATION_*.md`、`PERFORMANCE_*.md`、`PROJECT_AUDIT.md` | 项目开发记录，含 Dify 历史结论 |
| `docs/MODEL_INTEGRATION_PLAN.md` | 历史设计文档；已在顶部加“已过时”横幅，保留决策记录 |
| `app/api/static/index.html`（`/admin`） | 非 Dify 资产，是 PaperFlow 自带运维页 |
| FastAPI 源码、通用 API Schema、SQLite/Chroma、论文 PDF | 核心资产，未触碰 |
| 根目录 `API_DESIGN.md`、`DEPLOYMENT_GUIDE.md` 等历史报告 | 通用项目文档，非 Dify 专属；未删除 |

---

## 五、未删除的模糊目标

| 目标 | 处理 |
|---|---|
| 根目录 `DEPLOYMENT_GUIDE.md`、`USER_GUIDE.md`、`SECURITY_CHECKLIST.md`、`PERFORMANCE_*.md` 中的 Dify 段落 | 这些是通用项目文档/历史报告，不是 Dify 专属文件；未删除。README 与 `docs/ARCHITECTURE.md` 已改为 React 前端。 |
| `reports/` 下所有 Dify 历史说明 | 按要求保留为审计记录。 |
| `.workbuddy/` 记忆中的 Dify 记录 | 项目过程记录，不对外、不参与构建；未删除。 |

---

## 六、依赖与引用检查

| 检查项 | 结果 |
|---|---|
| `requirements.txt` 是否有 Dify 依赖 | 无；仅注释由“Dify 对接”改为“前端/API 调用方” |
| Python 代码是否引用 Dify 资产 | 无（`grep` 验证） |
| TypeScript/前端是否引用 Dify | 无 |
| 启动脚本是否要求 Dify | 无 |
| README 是否仍把 Dify 当当前前端 | 否；已改为 React 前端，仅保留一行“方案已废弃”说明 |
| `docs/API_ENDPOINTS.md` | Dify 章节已替换为“前端接入（React）” |
| `docs/ARCHITECTURE.md` | 交互层改为 React 前端 + `/admin` 运维页 |

---

## 七、清理结果

- 纯 Dify 项目资产：**已全部移除**（Git 记录可恢复）。
- Docker 安装包 / Dify 源码 / 安装脚本：**已移入回收站**。
- Docker Desktop：**未安装、未卸载**（本就没有安装）。
- 未删除任何论文、PDF、SQLite、Chroma、模型、Conda 环境或其他下载文件。
- 未修改注册表、未执行系统级卸载。
- 未提交 Git。

---

## 八、回滚方式

| 对象 | 回滚 |
|---|---|
| 项目内 Dify 文件 | `git checkout 562e63c -- dify tools/validate_dify_assets.py docs/DIFY_SETUP.md docs/DIFY_APP_DESIGN.md DIFY_CONNECTION_GUIDE.md DIFY_INTEGRATION_PLAN.md` |
| 个人目录文件 | 打开回收站，右键还原（Docker 安装包 / dify-main / install-dify.ps1） |
