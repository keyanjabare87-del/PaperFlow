# 安全说明

> 适用范围：单用户本地部署（Windows + conda）。多用户隔离、租户配额、
> 审计合规不在当前范围内。本文只描述**已实现**的控制；未实现的明确标注。

---

## 一、需要保护的资产

| 资产 | 位置 | 泄露后果 |
|---|---|---|
| 云模型 API Key | `data/api/model_configs.sqlite`（密文） | 被盗刷、费用损失 |
| PaperFlow 访问 Key | 环境变量 `PAPERFLOW_API_KEY` | 本机 API 被任意调用 |
| 论文全文 / 笔记 | `data/papers/`、`data/parsed/` | 隐私/未发表内容泄露 |
| 用量与事件日志 | `data/api/usage.jsonl`、`data/api/logs/` | 行为画像（不含正文） |

---

## 二、凭证管理（模型 API Key）

### 2.1 加密

| 环境 | 后端 | 说明 |
|---|---|---|
| Windows（默认） | **DPAPI** `win32crypt.CryptProtectData` | 密钥由系统按当前用户托管，磁盘无独立主密钥 |
| 非 Windows / DPAPI 不可用 | **Fernet** | 主密钥来自 `PAPERFLOW_MASTER_KEY`（base64 32B）或 `data/api/.secret.key`（600） |

密文带前缀（`dpapi:v1:` / `fernet:v1:`），解密按前缀选择后端，便于迁移。
**主密钥不硬编码在源码中。**

### 2.2 最小暴露

- API 响应只返回 `has_key` 与 `key_hint`（如 `sk-a…3f9a`）；
- `public_dict()` 不含密文与明文；`get_secret()` 是唯一出口，只在 Provider 工厂内存中使用；
- 请求头构造后不写日志；错误信息截断上游响应，不包含我方请求头；
- 校验错误中的 `api_key` 输入被替换为 `***`（防 Pydantic 回显）；
- Dify 对话不收集 Key；Chatflow 只展示状态；
- 单元测试断言：配置库文件字节流中不含明文 Key、effective 视图不含 Key。

### 2.3 生命周期

| 操作 | 行为 |
|---|---|
| 新增 | 一次写入密文 + 掩码提示 |
| 编辑不传 Key | 保留旧密文 |
| 传空串 | 清除密文与提示 |
| 删除配置 | 整行删除（含密文）；若被任务绑定则置空 |
| 换机器/换用户 | DPAPI 解密失败 → 明确报错，要求重填（**不提供**可迁移主密钥备份） |

### 2.4 残余风险（如实声明）

1. 同一 Windows 用户下的其他进程可以调用 DPAPI 解密——本地单用户模型下无法防御。
2. 密钥在 Provider 实例存活期间存在于进程内存；内存转储可获取。
3. `data/api/.secret.key`（Fernet 回退）与密文同盘；能读文件即可解密，
   安全性弱于 DPAPI，仅作为非 Windows 兜底。
4. 未做密钥轮换自动化；轮换需在 `/admin` 重新填写并删除旧配置。

---

## 三、网络与 SSRF

- 云端供应商的 `base_url` 只允许 `http/https`，并拒绝回环/私网/链路本地地址；
- Ollama 允许 `127.0.0.1:11434`（本地服务）；
- **未做 DNS 解析后的二次校验**（避免配置阶段阻塞），因此自定义域名仍应可信；
- Dify 容器访问宿主机必须用 `host.docker.internal`，不要在容器内写 `localhost`。

---

## 四、API 鉴权

- `PAPERFLOW_API_KEY` 非空时，业务接口要求 `X-API-Key`；
- `/api/v1/health` 与 `/admin` 静态页本身不鉴权（页面内数据请求仍带 Key）；
- 监听非回环地址且未设置 Key 时，启动日志会告警；
- 请求体上限 2MB；错误响应不返回堆栈。

**未实现**：速率限制、IP 白名单、多用户身份、按接口授权。
如暴露到局域网，建议在反向代理层补充。

---

## 五、日志与可观测性

结构化事件字段：`ts / event / request_id / task_id / task_type / module /
operation / status / duration_s / error / error_message / params_keys`。

- 只记录 `params_keys`（参数名），不记录参数值；
- 不记录查询串、请求体、提示词、论文正文；
- 模型调用账本只记录 provider/model/config_id/tokens/耗时，不含输入内容；
- 异常日志可能包含上游错误文本，但不含我方请求头。

---

## 六、提示词与数据外发

- 默认所有推理在本地；云端仅在用户显式设默认/绑定后调用；
- 调用云端时，发送内容是**任务所需的提示词与论文片段**——这是用户显式选择的结果；
- 不做隐藏的云端 fallback；本地失败直接报错；
- RAG 证据来自本地向量库，引用带 paper_id/页码，减少模型自由发挥。

---

## 七、数据操作安全

- 不自动删除论文、向量、数据库；
- 索引一致性工具默认只读；修复需 `--apply`；
- 删除模型配置需二次确认；默认模型/最后一个对话模型不可删除；
- 向量重建按单篇执行（`reindex`），不提供"清空集合"接口。

---

## 八、验证

```bash
pytest tests/test_models.py tests/test_models_api.py -q
```

覆盖：加解密往返、掩码、明文不落库、Key 不回显、校验错误脱敏、
云 Base URL SSRF 拦截、错误码归一化（401/429/5xx）、默认模型保护。

---

## 九、事件响应建议

1. 怀疑泄露：在 `/admin` 删除该配置（清除密文），在厂商侧吊销 Key，重新创建；
2. 访问 Key 泄露：修改 `PAPERFLOW_API_KEY` 并重启 API；
3. 日志排查：`data/api/logs/events.jsonl` 按 `request_id` / `task_id` 检索，
   注意其中**没有**密钥与论文正文；
4. 数据损坏：先备份 `data/`，再按 `docs/DATA_MIGRATION.md` 的回滚步骤处理。
