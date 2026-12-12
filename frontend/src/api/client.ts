import {
  ApiError,
  type DigestDetail,
  type DigestMetrics,
  type DigestIssue,
  type Health,
  type ListSort,
  type ListWindow,
  type RepoDetail,
  type ReposResponse,
  type RunDetailsResponse,
  type RunsHistoryResponse,
  type RunsLatestResponse,
} from './types'

// 与 API 同源（开发态经 Vite 代理，生产经 Nginx 转发）。
async function getJSON<T>(path: string, signal?: AbortSignal): Promise<T> {
  let resp: Response
  try {
    resp = await fetch(path, {
      headers: { Accept: 'application/json' },
      signal,
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') throw err
    throw new ApiError('network_error', '无法连接 API：' + String(err))
  }
  if (!resp.ok) {
    let code = 'http_' + resp.status
    let message = resp.statusText || '请求失败'
    try {
      const body = (await resp.json()) as { code?: string; message?: string }
      if (body && body.code) {
        code = body.code
        message = body.message ?? message
      }
    } catch {
      // 非 JSON 错误体，保留状态码信息
    }
    throw new ApiError(code, message)
  }
  return (await resp.json()) as T
}

export interface RepoQuery {
  window: ListWindow
  q: string
  language: string // 空串表示全部
  sort: ListSort
  page: number
  pageSize: number
}

function buildReposPath(p: RepoQuery): string {
  const params = new URLSearchParams()
  params.set('window', p.window)
  if (p.q) params.set('q', p.q)
  if (p.language) params.set('language', p.language)
  if (p.sort !== 'mentions') params.set('sort', p.sort)
  params.set('page', String(p.page))
  params.set('page_size', String(p.pageSize))
  return `/api/v1/repos?` + params.toString()
}

export const api = {
  digestMetrics: (signal?: AbortSignal) => getJSON<DigestMetrics>('/api/v1/digest/metrics', signal),
  digestIssues: (signal?: AbortSignal) =>
    getJSON<{ items: DigestIssue[] }>('/api/v1/digest/issues', signal),
  digestDetail: (date: string, signal?: AbortSignal, original = false) =>
    getJSON<DigestDetail>('/api/v1/digest/issues/' + encodeURIComponent(date) + (original ? '?original=1' : ''), signal),
  health: (): Promise<Health> => getJSON<Health>('/healthz'),
  repos: (query: RepoQuery, signal?: AbortSignal): Promise<ReposResponse> =>
    getJSON<ReposResponse>(buildReposPath(query), signal),
  repoDetail: (id: number, days = 30, signal?: AbortSignal): Promise<RepoDetail> =>
    getJSON<RepoDetail>(`/api/v1/repos/${id}?days=${days}`, signal),
  latestRun: (signal?: AbortSignal): Promise<RunsLatestResponse> =>
    getJSON<RunsLatestResponse>('/api/v1/runs/latest', signal),
  runsHistory: (hours = 24, signal?: AbortSignal): Promise<RunsHistoryResponse> =>
    getJSON<RunsHistoryResponse>(`/api/v1/runs/history?hours=${hours}`, signal),
  runDetails: (id: number, signal?: AbortSignal): Promise<RunDetailsResponse> =>
    getJSON<RunDetailsResponse>(`/api/v1/runs/${id}/details`, signal),
}
