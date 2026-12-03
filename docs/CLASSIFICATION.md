# CLASSIFICATION.md — 自动分类与标签管理（阶段 4）

基于阶段 3 的结构化分析，把论文归入**受控分类体系**并生成三类标签；
低置信或体系外的结果进入人工确认队列，人工修改后保存为最终结果。

---

## 1. 模块与职责

```
app/classification/
├── category_schema.py        体系加载/校验/解析（YAML 或 JSON）
├── classifier.py             调 Qwen 产出分类，强制对齐体系，标记待确认
├── tag_generator.py          标签归一化 + 受控词表对齐 + 去重限量
├── classification_service.py 编排：读分析 → 分类 → 入库 → 人工修改 → 批量
├── store.py                  持久化：paper_classification + paper_tags
└── run_classification.py     CLI
config/taxonomy.yaml          分类体系（唯一事实来源，可直接编辑）
prompts/paper_classification.txt  分类提示词（classify-v1）
```

---

## 2. 分类体系（可配置）

`config/taxonomy.yaml`，默认 26 个节点、6 个一级分类、最深三层：

```
Machine Learning ─┬ Supervised Learning
                  ├ Unsupervised Learning
                  ├ Reinforcement Learning
                  └ Deep Learning ─┬ CNN
                                   ├ Transformer
                                   └ Multimodal Learning
Information Retrieval ─┬ Dense Retrieval
                       ├ Reranking
                       └ RAG
Optimization ─┬ Evolutionary Algorithms
              ├ Swarm Intelligence
              └ Convex Optimization
Statistics ─┬ Statistical Learning
            ├ Bayesian Methods
            └ Data Fusion
Natural Language Processing ─┬ Machine Translation
                             └ Language Modeling
Computer Vision ─┬ Image Classification
                 └ Vision-Language
```

节点字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 全局唯一且**保持稳定**（改名可以，改 id 会让历史记录失联） |
| `name` | 是 | 显示名，也是模型输出的匹配目标 |
| `aliases` | 否 | 容忍不同写法（`ML`、`机器学习`、`检索增强生成`） |
| `description` | 否 | 会进入提示词，帮助模型区分相近分类 |
| `children` | 否 | 任意深度嵌套 |

**扩展方式**：直接编辑 YAML 的 `children`，无需改代码。改完执行
`--show-taxonomy` 确认能被解析。

另有两个可选词表：`method_tags`（方法标签标准写法）、`application_domains`（应用领域）。
标签命中词表 → `source=controlled`；未命中 → `source=free`（保留，因为新方法常先以自由标签出现）。

加载支持 `.yaml` / `.yml` / `.json`；YAML 需要 PyYAML（当前环境已有 6.0.4），
缺依赖时会给出明确报错而不是静默失败。

---

## 3. 分类逻辑

### 输入

来自阶段 3 的 `PaperAnalysis`：研究问题、研究方法 + 模型结构、实验结果 + 评价指标、
主要贡献、作者自述领域，以及标题、摘要、数据集。
**不给整篇正文**：分类只需判断"是什么方向、用了什么方法、做了什么实验"。

### 输出

```json
{
  "l1": "Machine Learning", "l2": "Deep Learning", "l3": "Transformer",
  "path_ids": ["machine-learning", "deep-learning", "transformer"],
  "additional_paths": [["Information Retrieval", "RAG"]],
  "confidence": 0.9,
  "needs_review": false,
  "review_reasons": [],
  "reasoning": "论文提出基于注意力的架构并用于机器翻译……",
  "keywords": [{"tag": "Machine Translation", "tag_type": "keyword", "source": "free"}],
  "methods": [{"tag": "Transformer", "tag_type": "method", "source": "controlled"}],
  "applications": [{"tag": "Natural Language Processing", "tag_type": "application", "source": "controlled"}]
}
```

### 三道质量控制

| 层 | 做法 | 解决的问题 |
|---|---|---|
| 提示词 | 体系大纲入提示词，要求"名称必须与体系完全一致" | 减少自由发挥 |
| 解析 | `resolve_path` 逐段反查节点，校验父子关系 | 模型把 `Deep Learning` 挂到 `Optimization` 下会被拦下 |
| 置信度 | `< 0.6` 标记待确认（阈值可配） | "看起来对但没把握"的情况交给人 |

**多标签**：`additional_categories` 最多 2 条附加路径（跨学科论文），
标签本身三类都是列表。

### 待人工确认（`needs_review`）的触发条件

- 模型给出空路径（认为体系里没有合适分类）
- 分类不在体系内（`Quantum Computing` 这种自创分类）
- 部分层级无法解析（一级对、二级编错 → 保留一级 + 标记待确认）
- 置信度低于阈值
- 输出被截断
- 仅用标题/摘要降级分类（`--title-only`）

**待确认不等于失败**：结果照常入库，只是带上 `review_reasons`，供人工处理。

---

## 4. 标签

三类：`keyword`（关键词）/ `method`（方法）/ `application`（应用领域）。

归一化规则：

1. NFKC + 去首尾标点 + 折叠空白 + 限长 40；
2. 过滤无区分度的泛词（`paper`、`method`、`模型`、`实验`…）；
3. **受控对齐**（仅方法/应用领域）：
   - 完全相同：`transformer` → `Transformer`
   - 剥离泛化后缀后相同：`Transformer Architecture` → `Transformer`
   - **以受控词开头**：`Transformer Encoder` → `Transformer`
4. 同一类型内按归一化键去重，限量（关键词 12 / 方法 10 / 应用 5）。

**为什么只认前缀、不认任意包含**：若允许包含匹配，`Multi-head Self-Attention`
会被压成 `Attention`，丢掉 "multi-head" 这个论文的核心信息。
规范化的代价不应是信息损失。

**去重与分类重复的关键词**：分类已经写了 "Machine Learning"，
再把它当关键词存一遍只是噪声；与分类路径名称/别名相同的关键词会被丢弃，
与方法标签重复的关键词也会被丢弃（方法轴更具体）。

---

## 5. 持久化

与 `papers` 表同库（`paper_registry_v2.sqlite`），新增两张表，**不改 `papers` 结构**。

`paper_classification`（一论文一条）：

| 列 | 说明 |
|---|---|
| `l1` / `l2` / `l3` | **当前生效**分类名（人工改过就是改后的值） |
| `path_ids` / `path_names` | JSON 数组，完整路径 |
| `additional_paths` | 多标签附加路径 |
| `raw_path` | 模型原始输出（解析失败时唯一能看的东西） |
| `confidence` / `needs_review` / `review_reasons` | 质量信息 |
| `reasoning` | 分类理由 |
| `model` / `prompt_version` / `taxonomy_version` | 可回溯 |
| `auto_l1` / `auto_l2` / `auto_path_ids` / `auto_path_names` / `auto_confidence` / `auto_needs_review` | **机器原始结果快照** |
| `status` | `auto` / `reviewed` / `edited` |
| `review_note` | 人工备注 |

`paper_tags`：一条一标签（`paper_id, tag, tag_type, source`），
建索引以支持"按标签查论文"。标签单独建表而非塞 JSON，
是因为"找出所有用了 Transformer 的论文"若靠 JSON 字段就只能全表扫描。

**保留 `auto_*` 的意义**：没有它，人工改一次之后就再也说不清"模型原来判的是什么、
置信度多少"，也就无法评估分类器准确率。

---

## 6. 使用

```bash
# 确认体系可解析
python -m app.classification.run_classification --show-taxonomy

# 单篇 / 批量（需先有阶段 3 的分析结果）
python -m app.classification.run_classification --paper-id P-9c7de4a7b12a
python -m app.classification.run_classification --pending --limit 10

# 没有分析结果时降级分类（结果一律进人工确认）
python -m app.classification.run_classification --pending --title-only

# 人工确认 / 修改（保存为最终结果）
python -m app.classification.run_classification --review-ok P-9c7de4a7b12a
python -m app.classification.run_classification --edit P-9c7de4a7b12a \
    --l1 "Machine Learning" --l2 "Deep Learning" \
    --keywords "Attention, Sequence Transduction" \
    --add-methods "Multi-Head Attention" \
    --note "人工核对：Transformer 应归入深度学习架构"

# 查询
python -m app.classification.run_classification --review
python -m app.classification.run_classification --status
python -m app.classification.run_classification --show P-9c7de4a7b12a
python -m app.classification.run_classification --by-category "Machine Learning"
python -m app.classification.run_classification --by-tag Transformer
```

编程接口：

```python
from app.classification.classification_service import ClassificationService
service = ClassificationService()
outcome = service.classify("P-9c7de4a7b12a")   # 不抛异常，返回状态摘要
service.edit("P-9c7de4a7b12a", l1="Information Retrieval", l2="RAG", note="纠正")
```

---

## 7. 实测记录（真实执行）

环境：`D:\anaconda3\envs\local-agent\python.exe`（qwen3:4b / Ollama 0.40.19）
样本：*Attention Is All You Need*（阶段 3 已完成分析）

| 环节 | 结果 |
|---|---|
| 体系加载 | 26 节点 / 6 一级 / 最深 3 层，`--show-taxonomy` 正常 |
| 自动分类 | `Natural Language Processing / Language Modeling`，置信度 **0.95**，判为"已确定" |
| 标签 | 关键词 5、方法 3、应用 1；其中 `Transformer` 由 `Transformer Encoder/Decoder` 归一为 **controlled** |
| 人工修改 | 改为 `Machine Learning / Deep Learning`，状态 `edited`，**机器原始结果仍保留** |
| 按标签查询 | `--by-tag Transformer` 能命中该论文 |
| 统计 | `--status` 显示状态分布、一级分类分布、高频标签 |

---

## 8. 已知限制

1. **4B 模型的分类偏好**：容易把方法型论文归到应用任务（如把 Transformer 归到 Machine Translation）。
   这是模型能力问题，靠"置信度 + 人工确认"兜底，而不是靠更复杂的规则硬掰。
2. **受控词表较窄**：`method_tags` 只有 18 条，多数方法标签仍是 `free`。
   这是刻意的——先积累自由标签，再从高频 free 标签里提炼词表，比一开始就穷举更实际。
3. **`--title-only` 结果质量低**：仅凭标题/摘要，分类基本靠标题关键词，一律进人工确认。
4. **不支持层级超过三级的人工指定**：`--l1/--l2/--l3` 最多三级；更深层级可通过编辑 YAML 后重跑。
5. **重分类会覆盖人工结果**：`--force` 会重置 `status=auto` 与 `auto_*` 快照。
   非强制模式下，`edited`/`reviewed` 的记录不会被自动结果覆盖。
6. **不做跨论文比较与主题聚类**：本阶段只做单篇分类与标签管理。
