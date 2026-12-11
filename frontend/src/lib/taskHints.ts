/** 任务耗时预期与错误归一化（GAP-27 / GAP-28 / GAP-32）。
 *
 * 耗时数字**只来自实测报告**（`reports/PERFORMANCE_BENCHMARK.md`）：
 * - 单篇 LLM 分析 62.3s（历史基线，本轮未重测）
 * - 端到端 pipeline 85s
 * - 自动索引 6.07s（embedding 主导，样本相关）
 *
 * 没有可信测量值的任务类型只给"取决于什么"的定性说明，**不编造秒数**——
 * 给用户一个错误的精确数字，比给一个诚实的范围更糟。
 */

export interface TaskDurationHint {
  /** 一句话预期（如"单篇约 60–90 秒"）。 */
  expectation: string
  /** 影响耗时的因素（排队、页数、网络等）。 */
  note: string
}

/** 各 kind 的耗时预期。键与后端 `TaskManager.submit(kind=...)` 一致。 */
const DURATION_HINTS: Record<string, TaskDurationHint> = {
  analyze: {
    expectation: '单篇约 60–90 秒',
    note: '耗时由 LLM 生成主导；本地模型同一时间只跑一个任务，排队会延长等待。',
  },
  pipeline: {
    expectation: '单篇约 85 秒（端到端实测）',
    note: '解析 → 分析 → 分类 → 入库依次执行；页数多或需要排队时更久。',
  },
  reindex: {
    expectation: '单篇约 6 秒（实测，embedding 主导）',
    note: '耗时随页数与分块数增长；首次加载 embedding 模型会额外增加数秒。',
  },
  reparse: {
    expectation: '通常数秒',
    note: '只做 PDF 解析，不调用 LLM；扫描版 PDF 需要 OCR 时明显变慢。',
  },
  reclassify: {
    expectation: '每篇一次 LLM 调用',
    note: '论文越多耗时线性增加，且与本地模型队列共享并发额度。',
  },
  download: {
    expectation: '取决于网络与论文数量',
    note: '每篇数秒到数十秒；只下载开放获取 PDF，失败会跳过并记录。',
  },
  import: {
    expectation: '取决于 PDF 数量与页数',
    note: '扫描与解析阶段不调用 LLM；若同时触发分析，则按分析耗时累加。',
  },
  compare: {
    expectation: '涉及多次 LLM 调用，论文越多越慢',
    note: '本地模型串行推理，比较的论文数量直接决定总时长。',
  },
}

/** 未知 kind 的兜底说明。 */
const FALLBACK_HINT: TaskDurationHint = {
  expectation: '耗时取决于任务规模',
  note: '本地模型与磁盘 I/O 都会影响进度；可在「实时进度」里查看当前阶段。',
}

/**
 * 返回任务的耗时预期。
 *
 * 只在**未结束**的任务上展示：已完成的任务已有真实 `duration`，
 * 再给"预期"只会制造困惑。
 */
export function taskDurationHint(
  kind?: string | null,
  status?: string | null,
): TaskDurationHint | null {
  if (status !== 'pending' && status !== 'running') return null
  const hint = (kind && DURATION_HINTS[kind]) || FALLBACK_HINT
  if (status === 'pending') {
    return {
      expectation: '排队中',
      note: `${hint.expectation}。任务尚未开始执行，开始后${hint.note}`,
    }
  }
  return hint
}

export interface TaskErrorItem {
  code: string
  message: string
  /** `errors[]` 里除 code/message 外的附加字段（如 stage、paper_id）。 */
  details?: Record<string, unknown>
}

/** 把后端 `errors[]`（`{code, message, ...details}`）归一化成可渲染列表。 */
export function taskErrorItems(errors?: unknown[] | null): TaskErrorItem[] {
  if (!Array.isArray(errors)) return []
  const items: TaskErrorItem[] = []
  for (const raw of errors) {
    if (raw && typeof raw === 'object') {
      const record = raw as Record<string, unknown>
      const code = typeof record.code === 'string' ? record.code : ''
      const message =
        typeof record.message === 'string' && record.message
          ? record.message
          : JSON.stringify(record)
      const details = Object.fromEntries(
        Object.entries(record).filter(([key]) => key !== 'code' && key !== 'message'),
      )
      items.push({
        code,
        message,
        details: Object.keys(details).length ? details : undefined,
      })
      continue
    }
    items.push({ code: '', message: String(raw) })
  }
  return items
}

/** 合并 SSE 终态与详情接口的 errors，按 `code + message` 去重。 */
export function mergeTaskErrors(
  stored?: unknown[] | null,
  live?: unknown[] | null,
): TaskErrorItem[] {
  const seen = new Set<string>()
  const merged: TaskErrorItem[] = []
  for (const item of [...taskErrorItems(stored), ...taskErrorItems(live)]) {
    const key = `${item.code}\u0000${item.message}`
    if (seen.has(key)) continue
    seen.add(key)
    merged.push(item)
  }
  return merged
}
