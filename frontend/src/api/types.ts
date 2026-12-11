/**
 * PaperFlow API 类型定义。
 *
 * 依据：后端 Pydantic Schema（app/api/schemas*.py）与运行中实例的真实响应
 * （2026-12-03 逐一核对）。
 * 原则：只声明前端实际使用的字段；未知结构用 `unknown`，不用 `any` 编造字段。
 */

export interface ApiEnvelope<T> {
  success: true
  data: T
  message: string
}

export interface ApiErrorBody {
  success: false
  error_code: string
  message: string
  details?: Record<string, unknown>
}

/* ------------------------------- 系统 / 健康 ------------------------------- */

export interface HealthConfig {
  host: string
  port: number
  auth: string
  task_workers: number
  task_queue_max: number
  task_db?: string
  search_timeout?: number
  qa_timeout?: number
  log_level?: string
}

export interface DefaultModelInfo {
  config_id: string | null
  provider: string | null
  model: string | null
}

export interface HealthData {
  status: string
  ollama: string
  ollama_hint: string | null
  tasks: { running: number }
  config: HealthConfig
  models?: {
    local_first: boolean
    cloud_auto_switch: boolean
    default: DefaultModelInfo
  }
}

export interface PreflightData {
  llm: string
}

export interface UsageByModel {
  calls: number
  input_tokens: number
  output_tokens: number
  seconds: number
}

export interface UsageTotals {
  model_call_count: number
  input_tokens: number
  output_tokens: number
  llm_seconds: number
  cache_hit_count: number
  estimated_cost: number | null
  by_model: Record<string, UsageByModel>
  by_provider?: Record<string, UsageByModel>
  by_config?: Record<string, UsageByModel>
  by_task_type?: Record<string, number>
}

export interface UsageSummaryData {
  task: unknown | null
  totals: {
    totals: UsageTotals
    recent_tasks: Record<string, number>
  }
  router: Record<string, unknown>
}

export interface DashboardTaskRow {
  task_id: string
  kind: string
  status: TaskStatus
  current_stage: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
  duration_s: number | null
  error_message: string
}

export interface DashboardData {
  papers: {
    total: number
    indexed: number
    pending_index: number
    failed_index: number
    by_category: Record<string, number>
  }
  recent_papers: PaperSummary[]
  tasks: {
    counts: Partial<Record<TaskStatus, number>>
    running: number
    failed: number
    pending: number
    recent: DashboardTaskRow[]
  }
  models: {
    local_first: boolean
    cloud_auto_switch: boolean
    default: DefaultModelInfo
    usage: UsageTotals
  }
  ollama: string
  generated_at: string
}

/* --------------------------------- 文献库 --------------------------------- */

export interface PaperSummary {
  paper_id: string
  title: string
  authors?: string
  year?: number | null
  category?: string
  abstract?: string
  keywords?: string
  /** 期刊/会议出处，CCF 与 SCI 分区判定的输入 */
  publication?: string
  issn?: string
  eissn?: string
  doi?: string
  arxiv_id?: string
  metadata_provenance?: Record<string, { source: string; confidence: string; locked: boolean; updated_at: string }>
  file_name?: string
  total_pages?: number
  index_status?: string
  ranking?: RankingData | null
  created_at?: string
  updated_at?: string
}

/** CCF + SCI 分区摘要（均由本地目录判定，非模型猜测） */
export interface RankingData {
  available: boolean
  /** 出处是否为程序从 PDF 首页推断（非用户/检索元数据提供） */
  venue_inferred?: boolean
  ccf: {
    status: string | null
    rank: string | null
    venue_raw?: string | null
    venue_canonical?: string | null
    venue_type?: string | null
    venue_category?: string | null
    matched_entry?: CCFMatchedEntry | null
    match_mode?: string | null
    candidates?: Array<{ abbr: string; rank: string; category: string; type: string }>
    catalog_version: string | null
    catalog_policy: string | null
    year_basis: string | null
    match_note: string | null
    catalog_source?: string | null
    catalog_source_sha256?: string | null
    checked_at?: string | null
  } | null
  sci: {
    catalog_version: string | null
    year_basis: string | null
    year_note: string | null
    jcr: {
      status: string | null
      quartile: string | null
      journal: string | null
      categories: { name: string; quartile: string; rank: string }[]
      match_mode: string | null
      match_note: string | null
    } | null
    cas: {
      status: string | null
      quartile: number | null
      major: string | null
      top: boolean | null
      journal: string | null
      match_mode: string | null
      match_note: string | null
    } | null
  } | null
}

export interface PaperListData {
  items: PaperSummary[]
  total: number
  page: number
  page_size: number
}

export interface PaperFacetItem {
  value: string | number
  count: number
}

export interface PaperFacetsData {
  categories: PaperFacetItem[]
  years: PaperFacetItem[]
  index_status: Record<string, number>
}

export interface PaperDetailData {
  success: boolean
  paper: PaperSummary
  analysis?: Record<string, unknown> | null
  classification?: Record<string, unknown> | null
  download?: Record<string, unknown> | null
  structured?: Record<string, unknown> | null
  parsed?: Record<string, unknown> | null
  tags?: Record<string, string[]>
  vector_chunks?: number
  ranking?: RankingData | null
  file?: { exists: boolean; name?: string; size_bytes?: number }
  metadata_history?: Array<{ field: string; old_value: string | null; new_value: string | null; old_source: string | null; new_source: string; changed_at: string }>
  metadata_conflicts?: Array<{ field: string; current_value: string | null; candidate_value: string | null; current_source: string; candidate_source: string; status: string; created_at: string }>
}

export interface PaperUpdatePayload {
  title?: string
  authors?: string
  year?: number | null
  abstract?: string
  keywords?: string
  category?: string
  publication?: string
  issn?: string
  eissn?: string
  doi?: string
  arxiv_id?: string
}

export interface PaperMutationResult {
  success: boolean
  paper_id: string
  changed?: Record<string, unknown>
  paper?: PaperSummary
  vectors_removed?: number
  rows_removed?: Record<string, number>
  parsed_removed?: boolean
  file_removed?: boolean
  kept_files?: string[]
  message?: string
}

/* -------------------------------- 论文发现 -------------------------------- */

export type SourceName = 'arxiv' | 'openalex' | 'crossref' | 'semantic_scholar' | 'openreview'

export interface SearchResultItem {
  paper_id: string
  title: string
  authors: string[]
  abstract: string
  year: number | null
  doi: string | null
  arxiv_id: string | null
  source: string
  sources: string[]
  publication: string | null
  issn?: string | null
  eissn?: string | null
  paper_url: string | null
  pdf_url: string | null
  license: string | null
  is_open_access: boolean | null
  citation_count: number | null
  publication_type: string | null
  keywords: string[]
  in_library: boolean
  rank_score: number
  field_conflicts: Record<string, unknown>
  /** CCF 判定（由后端按目录匹配，非模型主观评级） */
  ccf?: CCFVerdict
  /** JCR / 中科院分区（同样来自本地目录） */
  sci?: {
    status: string | null
    quartile: string | null
    catalog_version: string | null
    year_basis: string | null
    cas_status: string | null
    cas_quartile: number | null
  }
  /** LLM 从原文抽取期刊时必须附带的证据（程序校验过原文包含该片段） */
  venue_source?: 'llm_extracted' | string
  venue_evidence?: string
  venue_evidence_field?: string
}

export interface SearchSourceStat {
  source: string
  requests: number
  seconds: number
}

export interface SearchData {
  results: SearchResultItem[]
  total: number
  search_id: string
  stats: {
    raw_count: number
    deduped_count: number
    merge_groups: number
    elapsed_sources: SearchSourceStat[]
  }
  ccf?: {
    enabled: boolean
    required_rank?: string | null
    evaluated: number
    passed: number
    excluded?: Record<string, number>
    excluded_total?: number
    catalog_versions?: string[]
    rejected?: Array<{ paper_id?: string; title?: string; status: string; reason?: string; catalog_version?: string }>
  }
  warnings: Array<{ source: string; type: string; retryable: boolean }>
}

export interface SearchPayload {
  query: string
  year_start?: number
  year_end?: number
  authors?: string[]
  venue?: string
  limit?: number
  sources?: SourceName[]
  /** 严格模式：只保留经 CCF 目录确认的 A 类候选 */
  ccf_only?: boolean
  ccf_rank?: 'A' | 'B' | 'C'
}

export interface PipelinePayload {
  query: string
  year_start?: number
  year_end?: number
  limit?: number
  auto_download?: boolean
  auto_analyze?: boolean
  auto_classify?: boolean
  sources?: SourceName[]
}

/* ---------------------------------- 任务 ---------------------------------- */

export type TaskStatus = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled'

export interface TaskSummary {
  task_id: string
  kind: string
  status: TaskStatus
  stage?: string | null
  stage_label_en?: string
  message?: string
  progress?: string[]
  params?: Record<string, unknown>
  result?: Record<string, unknown> | null
  result_summary?: Record<string, unknown> | null
  errors?: unknown[]
  resumable?: boolean
  resume_of?: string | null
  thread_id?: string | null
  created_at?: string
  started_at?: string | null
  completed_at?: string | null
  updated_at?: string
  duration?: number | null
  error_message?: string
  heartbeat_at?: string | null
  last_updated_at?: string | null
  failure_stage?: string
  retryable?: boolean
  recommended_action?: string
}

export interface TaskListData {
  items: TaskSummary[]
  total: number
}

export interface TaskAcceptedData {
  task_id: string
  status: TaskStatus
  kind: string
  duplicate?: boolean
}

export interface ComparePayload {
  paper_ids: string[]
  use_llm?: boolean
  model_config_id?: string
}

/* ---------------------------------- 模型 ---------------------------------- */

export interface ModelConfigView {
  id: string
  provider: string
  kind: 'chat' | 'embedding'
  model_name: string
  display_name: string
  base_url: string
  api_version: string
  timeout_s: number
  temperature: number
  max_tokens: number
  enabled: boolean
  is_default: boolean
  has_key: boolean
  key_hint: string
  capabilities: Record<string, unknown>
  last_status: string
  last_checked: string
  created_at: string
  updated_at: string
}

export interface ProviderCapability {
  chat: boolean
  streaming: boolean
  structured_output: string
  tool_calling: boolean
  token_usage: boolean
  vision: boolean
  max_context: number | null
  notes: string[]
}

export interface ProviderInfo {
  provider: string
  label: string
  api_style: string
  default_base_url: string
  requires_key: boolean
  supports_json_mode: boolean
  local: boolean
  default_api_version: string
  docs_url: string
  capabilities: ProviderCapability
}

export interface ModelListData {
  items: ModelConfigView[]
  total: number
  stats: {
    schema_version: number
    crypto_backend: string
    total: number
    enabled: number
  }
  providers: ProviderInfo[]
}

export interface TaskBinding {
  task_type: string
  label: string
  config_id: string | null
  source: 'binding' | 'default'
  resolved: ModelConfigView | null
}

export interface EffectiveModelsData {
  default: ModelConfigView | null
  embedding: ModelConfigView | null
  tasks: Record<string, TaskBinding>
  crypto_backend: string
  local_first: boolean
  cloud_auto_switch: boolean
}

export interface ModelCapabilitiesData {
  providers: ProviderInfo[]
  task_types: Array<{ task_type: string; label: string }>
  bindable_tasks: string[]
}

export interface ModelCreatePayload {
  provider: string
  model_name: string
  kind?: 'chat' | 'embedding'
  display_name?: string
  base_url?: string
  api_version?: string
  api_key?: string
  timeout_s?: number
  temperature?: number
  max_tokens?: number
  make_default?: boolean
}

export interface ModelUpdatePayload {
  model_name?: string
  display_name?: string
  base_url?: string
  api_version?: string
  api_key?: string
  timeout_s?: number
  temperature?: number
  max_tokens?: number
  enabled?: boolean
  make_default?: boolean
}

export interface ModelTestResult {
  ok: boolean
  status: string
  note: string
  latency_ms: number | null
  provider: string
  model: string
  config_id: string
}

/** `/models/usage` 的 recent 行（后端 UsageTracker.recent 的真实字段）。 */
export interface ModelUsageRow {
  ts: string
  task_id: string
  task_type: string
  provider: string
  config_id: string | null
  model: string
  input_tokens: number | null
  output_tokens: number | null
  duration_s: number | null
  cache_hit: boolean
  error: boolean
}

export interface ModelUsageData {
  totals: UsageTotals
  recent: ModelUsageRow[]
}

export interface EmbeddingStatusData {
  collection: string
  vectors: number
  current_model: string
  current_dim: number | null
  recorded_model: string | null
  recorded_dim: number | null
  metadata_complete: boolean
  needs_reindex: boolean
  reasons: string[]
}

/* ---------------------------------- 问答 ---------------------------------- */

export interface QaCitation {
  fact: string
  paper_id: string
  title: string
  page: number | null
  quote: string
  verified: boolean
  exact: boolean
}

export interface QaEvidence {
  evidence_id: string
  paper_id: string
  title: string
  page: number | null
  score: number
  excerpt: string
}

export interface QaData {
  answer: string
  answerable: boolean
  reason: string
  citations: QaCitation[]
  evidence: QaEvidence[]
  inference_count: number
  rejected_count: number
  elapsed_seconds: number
}

export interface QaPayload {
  question: string
  paper_id?: string
  top_k?: number
  model_config_id?: string
}

/* ---------------------------------- SSE ----------------------------------- */

export interface TaskSseStatusEvent {
  task_id: string
  status: TaskStatus
  current_stage: string
  stage_label_en: string
  message: string
  progress_seq?: number
  last_updated_at?: string | null
}

export interface TaskSseProgressEvent {
  lines: string[]
  seq?: number
}

/**
 * 服务端进度窗口已滚动、丢弃了本客户端没见过的行。
 * 客户端必须**替换**而不是追加，否则会重复或错位。
 */
export interface TaskSseProgressResetEvent {
  lines: string[]
  /** 被服务端截断丢弃、本客户端永远看不到的行数 */
  dropped: number
  seq?: number
}

export interface TaskSseDoneEvent {
  status: TaskStatus
  result_summary?: Record<string, unknown> | null
  errors?: unknown[]
}

/* ---------------------------------- CCF ---------------------------------- */

export type CCFStatus = 'CCF-A' | 'CCF-B' | 'CCF-C' | 'NOT_LISTED' | 'UNKNOWN' | 'AMBIGUOUS'

export interface CCFMatchedEntry {
  abbr: string
  full_name: string
  type: string
  category: string
  rank: string
  publisher: string
  source_url: string
  aliases: string[]
}

export interface CCFVerdict {
  title?: string
  year?: number | null
  venue_raw?: string
  venue_canonical?: string | null
  venue_type?: string | null
  venue_category?: string | null
  status: CCFStatus
  rank?: string | null
  catalog_version: string
  catalog_source?: string
  catalog_source_sha256?: string
  matched_entry?: CCFMatchedEntry | null
  match_mode?: string | null
  match_note?: string
  strict_eligible?: boolean
  strict_rejection_reason?: string
  checked_at?: string
  venue_candidates?: string[]
  candidates?: Array<{ abbr: string; rank: string; category: string; type: string }>
}

export interface CCFCatalogVersion {
  catalog_version: string
  title: string
  publisher: string
  source_page: string
  source_sha256: string
  applicable_from: number | null
  applicable_to: number | null
  entry_count: number
  notes: string[]
}

export interface CCFCatalogInfo {
  versions: CCFCatalogVersion[]
  current: string | null
  alias_count: number
}

export interface CCFCheckResult {
  results: CCFVerdict[]
  total: number
  ccf_a: number
  not_ccf_a: number
}

/* -------------------------------- 本地导入 -------------------------------- */

export interface ImportScanItem {
  path: string
  filename: string
  size_bytes: number
  sha256: string
  pages: number | null
  text_chars: number
  status: 'ok' | 'duplicate' | 'already_in_library' | 'corrupted' | 'needs_ocr' | 'unreadable'
  title_guess: string
  authors_guess: string
  year: number | null
  doi: string | null
  venue_guess: string | null
  ccf_status: string
  error: string
}

export interface ImportScanSummary {
  found: number
  valid: number
  duplicate_in_folder: number
  already_in_library: number
  corrupted: number
  needs_ocr: number
  unreadable: number
  truncated: boolean
  root: string
}

export interface ImportScanData {
  success: boolean
  summary: ImportScanSummary
  items: ImportScanItem[]
}

/* --------------------------------- Agent --------------------------------- */

export interface AgentStep {
  type: 'tool_call' | 'tool_result'
  tool: string
  args?: Record<string, unknown>
  id?: string
  content?: string
  ok?: boolean
}

export interface AgentChatData {
  message: string
  session_id: string
  steps: AgentStep[]
  tool_count: number
}

export interface AgentToolInfo {
  name: string
  description: string
}

/* ------------------------------ 研究 Agent ------------------------------ */

export interface ResearchSession {
  session_id: string
  goal: string
  intent: string
  status: 'planning' | 'approved' | 'running' | 'awaiting_approval' | 'paused' | 'completed' | 'cancelled' | 'failed'
  scope: Record<string, unknown>
  current_step: number
  created_at: string
  updated_at: string
  completed_at?: string | null
}

export interface ResearchStep {
  step_id: string
  ordinal: number
  objective: string
  rationale: string
  tool: string
  params: Record<string, unknown>
  status: 'pending' | 'running' | 'completed' | 'failed' | 'blocked' | 'skipped'
  result_summary: string
  error: string
  retryable: boolean
  adjust_reason: string
  tool_call_id: string
  needs_confirmation?: boolean
  started_at?: string | null
  ended_at?: string | null
  result_metrics?: Record<string, unknown>
  trace_id?: string
}

export interface ResearchEvidence {
  evidence_id: string
  step_id: string
  paper_id: string
  title: string
  page: number | null
  quote: string
  source_tool: string
  coverage: 'full_text' | 'metadata' | 'candidate' | string
  dimension?: string
  candidate_id?: string
  verified?: boolean | null
  created_at: string
}

export interface ResearchDecision {
  decision_id: string
  kind: string
  detail: Record<string, unknown>
  created_at: string
}

export interface ResearchSnapshot extends ResearchSession {
  plan: {
    plan_id: string
    version: number
    summary: string
    status: string
    steps: ResearchStep[]
  } | null
  steps: ResearchStep[]
  evidence: ResearchEvidence[]
  decisions: ResearchDecision[]
  strategy: {
    strategy_id: string
    version: number
    source: string
    content: {
      subquestions: {
        id: string
        question: string
        concepts: string[]
        synonyms: string[]
        exclusions: string[]
        query: string
        source: string
        rationale: string
      }[]
      scope_notes: string[]
    }
  } | null
  relations: {
    relation_id: string
    from_paper: string
    to_paper: string
    relation: string
    source: string
    obtained_at: string
  }[]
  checkpoint: { checkpoint_id: string; step_id: string; safe: boolean; created_at: string } | null
}

export interface ResearchSubQuestion {
  id: string
  question: string
  concepts: string[]
  synonyms: string[]
  exclusions: string[]
  query: string
  source: string
  rationale: string
}

export interface ResearchCommandResult {
  applied: boolean
  command: {
    action: string
    step_id: string
    preview: string
    reason: string
    needs_confirm: boolean
    confidence: number
  }
}

export interface ResearchGenerationResult {
  session_id: string
  source: 'model' | 'template'
  text: string
  fallback_reason: string
  model_info: Record<string, unknown>
  reused: boolean
}

export interface ResearchConflictAnalysis {
  session_id: string
  items: {
    conflict_id: string
    evidence_a: string
    evidence_b: string
    relation: string
    reason: string
    source: string
  }[]
  rejected: string[]
  fallback_reason: string
  reused: boolean
}

export interface ResearchMemorySnapshot {
  session_id: string
  task_state: { memory_id: string; memory_key: string; content: Record<string, unknown> }[]
  preferences: { memory_id: string; memory_key: string; content: unknown }[]
  evidence_facts: { evidence_id: string; paper_id: string; quote: string; source_tool: string }[]
  note: string
}

export interface ResearchSynthesisItem {
  statement: string
  paper_id?: string
  title?: string
  page?: number | null
  evidence_id?: string
  source_tool?: string
  coverage?: string
  uncertainty?: 'low' | 'medium' | 'high' | string
  reasoning_chain?: string[]
  supporting_evidence?: string[]
  supporting_papers?: string[]
  counter_papers?: string[]
  kind?: string
  dimension?: string
}

export interface ResearchComparisonCell {
  subject: string
  statement: string
  page: number | null
  evidence_id: string
  coverage: string
  verified: boolean | null
}

export interface ResearchComparison {
  subjects: string[]
  rows: { dimension: string; label: string; cells: ResearchComparisonCell[] }[]
  note: string
}

export interface ResearchSynthesis {
  session_id: string
  goal: string
  facts: ResearchSynthesisItem[]
  inferences: ResearchSynthesisItem[]
  suggestions: ResearchSynthesisItem[]
  conflicts: {
    kind: string
    dimension: string
    reason: string
    evidence_ids: string[]
    papers: string[]
  }[]
  comparison: ResearchComparison
  narrative: string
  narrative_source: 'model' | 'template'
  narrative_content: {
    sections: { key: string; heading: string; text: string; evidence_ids: string[] }[]
    disclaimer?: string
  } | null
  semantic_conflicts: {
    conflict_id: string
    evidence_a: string
    evidence_b: string
    relation: 'conflict' | 'incomparable'
    reason: string
    source: string
  }[]
  relations: { relation: string; source: string; from_paper: string; to_paper: string }[]
  relation_note: string
  needs_input?: { question: string; reason: string } | null
  failed_steps: { step_id: string; objective: string; error: string; retryable: boolean; adjust_reason: string }[]
  no_evidence_reason: string
  disclaimer: string
}

/* --------------------------------- 报告 ---------------------------------- */

export type ReportType = 'chinese_summary' | 'technical_report'
export type ReportSource = 'model' | 'user_edit' | 'restored'
export type ReportStatus = 'pending' | 'ok' | 'failed'

export interface ReportEvidenceItem {
  quote: string
  page: number | null
  section: string
  verified: boolean | null
  note: string
  locator: string
}

export interface ReportSummaryDimension {
  key: string
  label: string
  content: string
  evidence: ReportEvidenceItem[]
  missing: boolean
  supported: boolean
}

export interface ReportTechnicalDimension {
  key: string
  label: string
  content: string
  evidence: ReportEvidenceItem[]
  applicable: boolean
  skip_reason: string
  supported: boolean
}

export interface ReportContent {
  overview?: string
  paper_type?: string
  type_reason?: string
  warnings?: string[]
  dimensions?: ReportSummaryDimension[]
  sections?: ReportTechnicalDimension[]
}

export interface ReportVersion {
  report_id: string
  paper_id: string
  report_type: ReportType
  generation_version: number
  source: ReportSource
  status: ReportStatus
  content: ReportContent
  evidence: ReportEvidenceItem[]
  model_name: string
  prompt_version: string
  user_instruction: string
  focus_sections: string[]
  template_id: string
  depth: string
  signature: string
  error: string
  created_at: string
  updated_at: string
}

export interface ReportOutcome {
  paper_id: string
  report_type: ReportType
  report_id: string
  generation_version: number
  status: ReportStatus
  from_cache: boolean
  llm_calls: number
  sections_analyzed: number
  evidence_total: number
  evidence_verified: number
  elapsed_seconds: number
  error: string
  warnings: string[]
}

export interface ReportListData {
  items: ReportVersion[]
  total: number
}

export interface ReportGeneratePayload {
  report_type: ReportType
  user_instruction?: string
  focus_sections?: string[]
  depth?: 'quick' | 'standard' | 'deep'
  template_id?: string
  force?: boolean
}

export interface ReportDiffChange {
  key: string
  label: string
  before: string
  after: string
}

export interface ReportDiffData {
  paper_id: string
  report_type: ReportType
  before: { report_id: string; version: number }
  after: { report_id: string; version: number }
  changes: ReportDiffChange[]
}
