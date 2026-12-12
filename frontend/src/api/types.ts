// 与 Go API 对齐的类型定义。

export interface Health {
  status: string
  schema_version: string
  dataset: string
}

export interface GrowthDates {
  current: string
  previous: string
}

export type ListWindow = '24h' | '7d' | '30d'
export type ListSort = 'mentions' | 'stars'

export interface RepoItem {
  id: number
  canonical_name: string
  display_name: string
  html_url: string
  language: string
  description: string
  description_zh?: string // LLM 翻译的中文简介（未翻译时缺省）
  latest_stars: number | null
  latest_forks: number | null
  last_observed_at: number | null
  last_observed_date: string
  available: boolean
  mentions: number
  mentions_7d: number
  star_growth_7d: number | null
  growth_dates: GrowthDates | null
  topics?: string[] // 仅详情返回
}

export interface ReposResponse {
  dataset: string
  window: ListWindow
  sort: ListSort
  total: number
  page: number
  page_size: number
  languages: string[]
  items: RepoItem[]
}

export interface StoryItem {
  id: number
  title: string
  url: string
  hn_url: string
  score: number | null
  descendants: number | null
  posted_at: number | null
}

export interface SnapshotPoint {
  date: string
  stars: number | null
  forks: number | null
  observed_at: number | null
}

export interface RepoDetail {
  dataset: string
  repo: RepoItem
  stories: StoryItem[]
  snapshots: SnapshotPoint[]
}

export interface RunInfo {
  id: number
  status: string
  mode: string
  dataset: string
  started_at: number
  finished_at: number | null
  hn_top_count: number | null
  hn_new_count: number | null
  discovered: number
  new_stories: number
  processed_items: number
  failed_items: number
  candidates_new: number
  linked: number
  snapshots: number
  github_requests: number
  github_deferred: number
  notes: string | null
}

export interface Freshness {
  first_hn_collected_at: number | null
  hn_last_collected_at: number | null
  github_last_observed_at: number | null
  github_cooldown_until: number | null
}

export interface RunsLatestResponse {
  dataset: string
  run: RunInfo | null
  freshness: Freshness
}

// /api/v1/runs/history 的公开数据契约（采集运行大屏共用）
export interface RunHistoryItem {
  id: number
  started_at: number
  finished_at: number | null
  status: string
  mode: string
  new_stories: number
  github_requests: number
  github_deferred: number
}

export interface RunsHistoryResponse {
  dataset: string
  hours: number
  as_of: number
  truncated: boolean
  items: RunHistoryItem[]
}

// /api/v1/runs/{id}/details 的公开数据契约（大屏「查看详情」抽屉用）
export interface RunDetailsRun {
  id: number
  status: string
  mode: string
  started_at: number
  finished_at: number | null
  failed_items: number
  github_requests: number
  github_deferred: number
  notes: string | null
}

export interface RunDetailReason {
  source: string
  stage: string
  error_type: string
  category: string // 受控分类：采集异常 / 本地预算延后 / 上游限流或冷却 / 观察结果
  description: string // 固定可读文案
  count: number // 事件记录条数
}

export interface RunDetailsResponse {
  dataset: string
  run: RunDetailsRun
  reasons: RunDetailReason[]
  general_note?: string // 缺少逐项事件或未记录延后原因时的兜底说明
}

export class ApiError extends Error {
  code: string
  constructor(code: string, message: string) {
    super(message)
    this.code = code
  }
}
export interface DigestIssue {
  issue_date: string
  status: 'pending' | 'sent' | 'failed'
  event_count: number
  sent_at: number | null
}

export interface DigestDetail {
  issue: DigestIssue
  generated: boolean
  body_html?: string
  events: {
    id: number
    source_id: string
    source_url: string
    title: string
    summary_zh: string
    model_facts: string
    event_type: string
  }[]
}

export interface SourceMetric {
  status: 'ok' | 'failed' | 'cached' | 'skipped'
  stage: string
  ms: number
  requests: number
  count: number
  observed: number
  successes: number
  streak: number
}

export interface DigestMetrics {
  edition: {
    issue_date: string
    source_metrics: Record<string, SourceMetric>
    edition_candidates: number
    edition_selected: number
    previously_sent_duplicates: number
    tokens: number | null
  } | null
  state: string
  started_at: number
  calls: number
  failures: number
  accepted: number
  failed: number
  unknown: number
  pending: number
  retries: number
}
