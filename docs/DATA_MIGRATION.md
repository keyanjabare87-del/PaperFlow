# 数据迁移与回滚

> 原则：**只做加法，不删数据**；每一步可重复执行；提供备份与回滚路径。
> 本文覆盖本轮（阶段 9）引入的所有持久化变化。

---

## 一、变更清单

| # | 变更 | 类型 | 是否已执行 | 可回滚 |
|---|---|---|---|---|
| M1 | 新增 `data/api/model_configs.sqlite` | 新文件 | 是（首次启动自动） | 删除文件即可 |
| M2 | Chroma 集合写入元数据 `{embedding_model, embedding_dim, schema}` | 元数据 | 是（已补齐） | 可改回空对象 |
| M3 | 分析/分类缓存签名加入 `provider` / `config_id` | 逻辑 | 是（代码生效） | 旧缓存自动失效，重算即可 |
| M4 | 流水线入库后自动建向量 | 行为 | 是（默认开） | `PAPERFLOW_AUTO_INDEX=0` |
| M5 | 新增 `index_failures` 工作流状态字段 | 内存状态 | 是 | 无持久化影响 |
| M6 | 模型配置库新增 `task_bindings` / `schema_meta` 表 | 新表 | 是 | 同 M1 |

**没有修改**：`paper_registry_v2.sqlite` 的表结构、`api_tasks.sqlite` 的表结构、
`data/papers/`、`data/parsed/` 的文件布局。

---

## 二、M1：模型配置库

### 结构

```sql
model_configs(id, provider, kind, display_name, model_name, base_url, api_version,
              secret_blob, key_hint, timeout_s, temperature, max_tokens,
              capabilities_json, extra_json, enabled, is_default,
              last_status, last_checked, created_at, updated_at)
task_bindings(task_type, config_id, updated_at)
schema_meta(key, value)
```

- 幂等：`CREATE TABLE IF NOT EXISTS` + `PRAGMA user_version=1`；
- 首次初始化写入两个本地默认配置（`cfg-local-qwen3`、`cfg-embed-nomic`）；
- 默认唯一：部分唯一索引 `ON model_configs(kind) WHERE is_default=1`。

### 备份

```bash
# 停止 API 后执行（SQLite WAL 需一并复制）
copy data\api\model_configs.sqlite* backups\model_configs_backup\
```

### 回滚

1. 停止 API；
2. 删除 `data/api/model_configs.sqlite`（及 `-wal` / `-shm`）；
3. 重启：会重新生成空的默认配置；
4. 云端 Key 需重新录入（密文不保留）。

> 回滚会丢失模型配置与任务绑定，但**不影响论文、分析、分类、向量**。

---

## 三、M2：Chroma 集合元数据

### 现状

2026-12-03 已补齐：

```json
{"embedding_model": "nomic-embed-text", "embedding_dim": 768, "schema": 1}
```

补全过程**只调用** `collection.modify(metadata=...)`，不增删向量。
当前集合：`paperflow_papers`，175 条向量。

### 备份

```bash
# 停止 API 后整目录复制
xcopy data\chroma backups\chroma_before_phase6\ /E /I
```

（本轮已创建 `backups/chroma-before-phase6/`，2.4MB。）

### 回滚

若需恢复到"元数据为空"的状态：

```python
from app.rag.vector_store import get_vector_store
store = get_vector_store(ensure_metadata=False)
store._collection.modify(metadata={})
```

一般**不建议**回滚：缺少元数据会让 embedding 守卫失去依据。

### 换 embedding 模型的正确流程

1. 停止写入（暂停流水线）；
2. 设置 `PAPERFLOW_EMBED_MODEL=<新模型>`、可选 `PAPERFLOW_EMBED_DIM=<维度>`；
3. 逐篇 `POST /api/v1/papers/{id}/reindex`（会删除该篇旧向量再写入）；
4. 检查 `GET /api/v1/models/embedding`：`needs_reindex=false`；
5. 用 `tools/check_index_consistency.py` 复核孤儿/重复。

**不要**直接清空集合；那会让所有论文的检索同时失效且无法定位。

---

## 四、M3：缓存签名变化

旧签名：

```
parsed_sha256 + prompt_version + model + context_chars
```

新签名额外包含：

```
provider + config_id
```

影响：升级后首次运行，历史分析/分类结果会被视为"未命中"并重算一次。
这是**预期行为**（避免把不同模型/供应商的结果混用），不是数据丢失。

回滚：无状态；回滚代码后旧签名重新匹配，历史结果仍可读。

---

## 五、M4：自动索引开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `PAPERFLOW_AUTO_INDEX` | `1` | 设为 `0/false/off` 关闭 pipeline 入库后的自动索引 |

关闭后仍可手动 `reindex` / `ensure_indexed`；已建索引不受影响。

---

## 六、凭证迁移（DPAPI ↔ Fernet）

密文带后端前缀，正常情况不需要迁移。跨平台/跨用户时：

1. 在旧环境导出**明文**是不可取的（不要落盘）；
2. 推荐做法：在新环境重新填写 Key（`/admin` 编辑配置）；
3. 若必须脚本迁移：在旧环境用 `crypto.decrypt` 读入内存，直接调用新环境的
   `ModelConfigStore.update(api_key=...)` 写入，**不要**把明文写入日志或临时文件。

---

## 七、验证清单

```bash
# 1) 模型配置库
python -c "from app.models.store import ModelConfigStore; print(ModelConfigStore().stats())"

# 2) 集合元数据
python -c "from app.rag.embedding_guard import describe; print(describe())"

# 3) 索引一致性（只读）
python tools/check_index_consistency.py

# 4) 全量测试
python -m pytest tests -q
```

---

## 八、不可逆操作（需单独确认）

以下操作**不会**被任何脚本自动执行：

- 删除论文记录或 PDF；
- 删除 Chroma 集合/向量；
- 清空 `data/api/*.jsonl` 历史账本；
- 重置 `paper_registry_v2.sqlite`。

执行前必须：停止服务 → 备份 `data/` → 记录操作范围 → 二次确认。
