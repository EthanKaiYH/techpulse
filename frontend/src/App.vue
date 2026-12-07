<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import * as echarts from 'echarts'
import { api, type RepoQuery } from './api/client'
import TpSelect from './components/TpSelect.vue'
import type { Freshness, ListSort, ListWindow, RepoDetail, RepoItem, RunInfo } from './api/types'

type Phase = 'loading' | 'ready' | 'error'

const phase = ref<Phase>('loading')
const errorMsg = ref('')
const dataset = ref('')
const run = ref<RunInfo | null>(null)
const freshness = ref<Freshness | null>(null)
const runsError = ref('')

/* ---------- 榜单查询状态（服务端筛选/排序/分页） ---------- */

const windowSel = ref<ListWindow>('7d')
const sortSel = ref<ListSort>('mentions')
const langSel = ref('') // '' = 全部语言
const searchInput = ref('') // 输入框内容
const q = ref('') // 实际生效的搜索词（提交或防抖后）
const page = ref(1)
const pageSize = ref(20)
const repos = ref<RepoItem[]>([])
const total = ref(0)
const languages = ref<string[]>([])
const listLoading = ref(false)
const listError = ref('')

const selectedId = ref<number | null>(null)
const detail = ref<RepoDetail | null>(null)
const detailLoading = ref(false)
const refreshing = ref(false)
const scrolled = ref(false)

const chartEl = ref<HTMLElement | null>(null)
let chart: echarts.ECharts | null = null

const windowLabels: Record<ListWindow, string> = {
  '24h': '日榜 · 近 24 小时',
  '7d': '周榜 · 近 7 日',
  '30d': '月榜 · 近 30 日',
}
const windowShorts: Record<ListWindow, string> = { '24h': '24 小时', '7d': '7 日', '30d': '30 日' }
const windowLabel = computed(() => windowLabels[windowSel.value])
const windowShort = computed(() => windowShorts[windowSel.value])
// 详情快照展示范围沿用现有接口查询范围口径
const detailDays = computed(() => ({ '24h': 1, '7d': 7, '30d': 30 }[windowSel.value]))

/* ---------- 派生数据 ---------- */

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))
const hasFilters = computed(() => q.value !== '' || langSel.value !== '' || sortSel.value !== 'mentions')

const sortOptions = [
  { value: 'mentions', label: '按提及数' },
  { value: 'stars', label: '按总星标' },
]
const langOptions = computed(() => [
  { value: '', label: '全部语言' },
  ...languages.value.map((l) => ({ value: l, label: l })),
])

const current = computed(() => repos.value.find((r) => r.id === selectedId.value) ?? null)
const hero = computed(() => repos.value[0] ?? null)
// 概况卡跟随当前选中仓库；未选中（或选中丢失）时回落榜首
const card = computed(() => current.value ?? hero.value)
const isHeroCard = computed(() => card.value != null && card.value.id === hero.value?.id)
const spotlight = computed(() =>
  repos.value.slice(1, 6).filter((r) => r.id !== current.value?.id),
)
const prevRepo = computed(() => {
  const i = repos.value.findIndex((r) => r.id === selectedId.value)
  return i > 0 ? repos.value[i - 1] : null
})
const nextRepo = computed(() => {
  const i = repos.value.findIndex((r) => r.id === selectedId.value)
  return i >= 0 && i < repos.value.length - 1 ? repos.value[i + 1] : null
})

/* 列表子状态：正常 / 无匹配 / 完全无数据 / 页码超出 */
const listState = computed(() => {
  if (repos.value.length > 0) return 'ok'
  if (total.value === 0) return hasFilters.value ? 'no-match' : 'no-data'
  return 'page-out'
})

/* 概况卡：仅当详情确实属于当前显示仓库时才引用 stories / snapshots / topics */
const cardDetail = computed(() =>
  detail.value && card.value && detail.value.repo.id === card.value.id ? detail.value : null,
)
const heroSnapDays = computed(() => {
  const n = cardDetail.value?.snapshots.length ?? 0
  return n > 0 ? `${n} 天` : '—'
})
const heroTopScore = computed(() => {
  const stories = cardDetail.value?.stories ?? []
  const scores = stories.map((s) => s.score).filter((v): v is number => v != null)
  return scores.length ? Math.max(...scores) : null
})
const heroTopics = computed(() => cardDetail.value?.repo.topics ?? [])
/* HN 讨论语境：当前仓库分数最高的帖子标题，作为简介的补充 */
const cardTopStory = computed(() => {
  const stories = cardDetail.value?.stories ?? []
  if (stories.length === 0) return null
  return stories.reduce((a, b) => ((b.score ?? 0) > (a.score ?? 0) ? b : a))
})

const updatedAt = computed(() => {
  if (run.value?.finished_at) return utcTime(run.value.finished_at)
  const latest = repos.value
    .map((r) => r.last_observed_at ?? 0)
    .reduce((a, b) => Math.max(a, b), 0)
  return latest ? utcTime(latest) : '—'
})

const stats = computed(() => {
  const mentions = repos.value.reduce((s, r) => s + r.mentions, 0)
  const langs = languages.value.length
  const stories = detail.value?.stories.length ?? 0
  return {
    repos: total.value,
    mentions,
    langs,
    readtime: stories > 0 ? `约 ${Math.max(1, Math.round(stories / 5))} 分钟读完` : '',
  }
})

/* 报头日期盒：以最近采集完成日为准 */
const issue = computed(() => {
  const ts = run.value?.finished_at ?? repos.value[0]?.last_observed_at ?? 0
  if (!ts) return null
  const d = new Date(ts * 1000)
  const week = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六'][d.getUTCDay()]
  return {
    day: d.getUTCDate(),
    month: `${d.getUTCFullYear()} 年 ${d.getUTCMonth() + 1} 月`,
    week,
    label: windowShort.value,
    issueNo: run.value?.id ?? 0,
  }
})

/* 迷你热力日历：榜首仓库近 5 周的 Star 增量（扁平格子，适配 7 列 grid） */
const calCells = computed(() => {
  const snaps = detail.value?.snapshots ?? []
  const map = new Map<string, number>()
  snaps.forEach((p, i) => {
    if (p.stars == null) return
    const prev = i > 0 ? snaps[i - 1].stars : null
    if (prev != null) map.set(p.date, p.stars - prev)
  })
  const cells: { key: string; date: string; delta: number | null }[] = []
  const today = new Date()
  const mondayOffset = (today.getUTCDay() + 6) % 7 // 周一=0
  for (let i = 0; i < mondayOffset; i++) cells.push({ key: 'pad-' + i, date: '', delta: null })
  for (let i = 34; i >= 0; i--) {
    const d = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() - i))
    const key = d.toISOString().slice(0, 10)
    cells.push({ key, date: key, delta: map.get(key) ?? null })
  }
  while (cells.length % 7 !== 0) cells.push({ key: 'tail-' + cells.length, date: '', delta: null })
  return cells
})

const calMonthLabel = computed(() => {
  const d = new Date()
  return `${d.getUTCFullYear()} 年 ${d.getUTCMonth() + 1} 月`
})

/* 日历交互：点击某天显示当日 Star 观测（当前查看仓库口径） */
const selectedCalDate = ref<string | null>(null)
function pickCalCell(date: string) {
  selectedCalDate.value = selectedCalDate.value === date ? null : date
}
const calInfo = computed(() => {
  if (!selectedCalDate.value) return null
  const date = selectedCalDate.value
  const point = detail.value?.snapshots.find((p) => p.date === date) ?? null
  const delta = calCells.value.find((c) => c.date === date)?.delta ?? null
  return { date, stars: point?.stars ?? null, delta }
})

/* ---------- 采集状态展示 ---------- */

const statusItems = computed(() => {
  const f = freshness.value
  return [
    { label: '首条帖子收录', value: f?.first_hn_collected_at ? utcTime(f.first_hn_collected_at) : '缺测' },
    { label: '最近 HN 采集', value: f?.hn_last_collected_at ? utcTime(f.hn_last_collected_at) : '缺测' },
    { label: '最近 GitHub 观测', value: f?.github_last_observed_at ? utcTime(f.github_last_observed_at) : '缺测' },
    {
      label: '冷却截止',
      value: f?.github_cooldown_until ? utcTime(f.github_cooldown_until) : '—',
    },
  ]
})

/* ---------- 工具 ---------- */

function utcTime(ts: number): string {
  return new Date(ts * 1000).toISOString().replace('T', ' ').slice(0, 16) + ' UTC'
}

function growthText(v: number | null): string {
  if (v === null || v === undefined) return '—'
  return (v > 0 ? '+' : '') + v
}

/* ---------- 数据加载（请求序号 + AbortController 保护竞态） ---------- */

let listSeq = 0
let listController: AbortController | null = null

async function loadRepos(selectWhenMissing = true) {
  const seq = ++listSeq
  listController?.abort()
  listController = new AbortController()
  listLoading.value = true
  listError.value = ''
  const signal = listController.signal
  const query: RepoQuery = {
    window: windowSel.value,
    q: q.value,
    language: langSel.value,
    sort: sortSel.value,
    page: page.value,
    pageSize: pageSize.value,
  }
  try {
    const resp = await api.repos(query, signal)
    if (seq !== listSeq) return // 已有更新的请求，丢弃旧响应
    repos.value = resp.items
    total.value = resp.total
    languages.value = resp.languages
    dataset.value = resp.dataset || dataset.value
    if (resp.items.length === 0) {
      selectedId.value = null
      detail.value = null
    } else if (selectWhenMissing && !resp.items.some((r) => r.id === selectedId.value)) {
      void selectRepo(resp.items[0].id) // 原选中项不在新结果 → 选新页首条
    }
    phase.value = 'ready'
  } catch (err) {
    if (seq !== listSeq) return
    if (err instanceof DOMException && err.name === 'AbortError') return
    const msg = err instanceof Error ? err.message : String(err)
    if (phase.value === 'loading' || repos.value.length === 0) {
      errorMsg.value = msg
      phase.value = 'error'
    } else {
      listError.value = msg // 已有数据时保留列表，仅提示
    }
  } finally {
    if (seq === listSeq) listLoading.value = false
  }
}

function retryList() {
  void loadRepos()
}

let detailSeq = 0
let detailController: AbortController | null = null

async function selectRepo(id: number) {
  selectedId.value = id
  selectedCalDate.value = null // 换仓库后旧日期观测不再适用
  const seq = ++detailSeq
  detailController?.abort()
  detailController = new AbortController()
  detailLoading.value = true
  try {
    const d = await api.repoDetail(id, detailDays.value, detailController.signal)
    if (seq !== detailSeq) return
    detail.value = d
    await nextTick()
    renderChart()
  } catch (err) {
    if (seq !== detailSeq) return
    if (err instanceof DOMException && err.name === 'AbortError') return
    detail.value = null
  } finally {
    if (seq === detailSeq) detailLoading.value = false
  }
}

let runsSeq = 0
async function loadRuns() {
  const seq = ++runsSeq
  try {
    const resp = await api.latestRun()
    if (seq !== runsSeq) return
    run.value = resp.run
    freshness.value = resp.freshness
    runsError.value = ''
    if (!dataset.value) dataset.value = resp.dataset
  } catch (err) {
    if (seq !== runsSeq) return
    if (err instanceof DOMException && err.name === 'AbortError') return
    runsError.value = err instanceof Error ? err.message : String(err)
  }
}

function renderChart() {
  if (!chartEl.value || !detail.value) return
  if (!chart) chart = echarts.init(chartEl.value)
  const points = detail.value.snapshots
  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: (params: unknown) => {
        const list = params as { name: string; value: number | null }[]
        const p = list[0]
        return `${p.name}<br/>Stars: ${p.value ?? '缺测'}`
      },
    },
    grid: { left: 42, right: 12, top: 24, bottom: 28 },
    xAxis: {
      type: 'category',
      data: points.map((p) => p.date),
      axisLabel: { fontSize: 10 },
    },
    yAxis: { type: 'value', scale: true },
    series: [
      {
        name: 'Stars',
        type: 'line',
        connectNulls: false,
        showSymbol: true,
        symbolSize: 5,
        data: points.map((p) => p.stars),
        lineStyle: { color: '#176b75', width: 2 },
        itemStyle: { color: '#176b75' },
      },
    ],
  })
}

/* ---------- 用户操作 ---------- */

async function refresh() {
  refreshing.value = true
  try {
    await Promise.all([loadRepos(), loadRuns()])
  } finally {
    refreshing.value = false
  }
}

function setWindow(win: ListWindow) {
  if (windowSel.value === win) return
  windowSel.value = win
  page.value = 1 // 条件变化回到第 1 页
  void loadRepos()
}

function setSort(s: ListSort) {
  if (sortSel.value === s) return
  sortSel.value = s
  page.value = 1
  void loadRepos()
}

function setLanguage(lang: string) {
  if (langSel.value === lang) return
  langSel.value = lang
  page.value = 1
  void loadRepos()
}

let searchTimer: number | undefined
function onSearchInput() {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(applySearch, 350)
}
function applySearch() {
  window.clearTimeout(searchTimer)
  const next = searchInput.value.trim()
  if (next === q.value) return
  q.value = next
  page.value = 1
  void loadRepos()
}
function clearSearch() {
  window.clearTimeout(searchTimer)
  searchInput.value = ''
  if (q.value !== '') {
    q.value = ''
    page.value = 1
    void loadRepos()
  }
}
function resetFilters() {
  clearSearch()
  setLanguage('')
}

function goPage(p: number) {
  if (p < 1 || p > totalPages.value || p === page.value) return
  page.value = p // 翻页携带当前查询条件
  void loadRepos()
}

function onScroll() {
  scrolled.value = window.scrollY > 400
}

function onResize() {
  chart?.resize()
}

function scrollToId(id: string) {
  document.getElementById(id)?.scrollIntoView({ behavior: 'smooth' })
}

function scrollToTop() {
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

onMounted(async () => {
  window.addEventListener('scroll', onScroll, { passive: true })
  window.addEventListener('resize', onResize)
  onScroll()
  await refresh()
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', onScroll)
  window.removeEventListener('resize', onResize)
  listController?.abort()
  detailController?.abort()
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div class="tp-app">
    <!-- 全局左栏（桌面） -->
    <aside class="side">
      <div class="side-logo">
        <span class="logo-mark">TP</span>
        <span>Tech<b style="color: var(--accent)">Pulse</b></span>
      </div>
      <nav aria-label="主导航">
        <div class="side-group">看板</div>
        <a class="side-link is-active" href="#top-rank" @click.prevent="scrollToId('top-rank')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2.5L4.5 13.5H11l-1 8L19.5 10.5H13z" /></svg>
          排行榜
        </a>
        <a class="side-link" href="#trend" @click.prevent="scrollToId('trend')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></svg>
          趋势图
        </a>
        <a class="side-link" href="#stories" @click.prevent="scrollToId('stories')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="3.5" width="14" height="17" rx="2" /><path d="M8.5 8h7M8.5 12h7M8.5 16h4" /></svg>
          来源帖子
        </a>
        <a class="side-link" href="#status" @click.prevent="scrollToId('status')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9" /><path d="M12 8v4l2.5 2.5" /></svg>
          采集状态
        </a>
        <div class="side-group">更多</div>
        <a class="side-link" href="/monitor" data-testid="monitor-link">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="13" rx="2" /><path d="M8 21h8M12 17v4M7 12l2.5-3 2.5 2 3-4 2 2.5" /></svg>
          采集运行大屏
        </a>
        <a class="side-link" href="/digest" data-testid="digest-link">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2" /><path d="M3 7.5l9 5.5 9-5.5" /></svg>
          AI 日报
        </a>
      </nav>
      <div class="side-foot">
        <button class="side-refresh" type="button" :disabled="refreshing" @click="refresh">
          {{ refreshing ? '刷新中…' : '刷新数据' }}
        </button>
        <div class="side-meta">HN × GitHub · 每日采集</div>
      </div>
    </aside>

    <main class="main">
      <div class="report-shell">
        <!-- 往期/榜单面板（桌面） -->
        <aside class="day-panel">
          <div class="seg" role="tablist" aria-label="榜单窗口">
            <button class="seg-btn" :aria-current="windowSel === '24h'" :disabled="listLoading" @click="setWindow('24h')">日榜</button>
            <button class="seg-btn" :aria-current="windowSel === '7d'" :disabled="listLoading" @click="setWindow('7d')">周榜</button>
            <button class="seg-btn" :aria-current="windowSel === '30d'" :disabled="listLoading" @click="setWindow('30d')">月榜</button>
          </div>
          <div class="panel-title">榜单 · 共 {{ total }} 个 · 第 {{ page }}/{{ totalPages }} 页</div>
          <ul class="day-list">
            <li
              v-for="(repo, idx) in repos"
              :key="repo.id"
              class="day-item"
              :class="{ 'is-active': repo.id === selectedId }"
              @click="selectRepo(repo.id)"
            >
              <span class="day-num">{{ (page - 1) * pageSize + idx + 1 }}</span>
              <span>
                <span class="day-title">{{ repo.display_name }}</span>
                <span class="day-week">{{ repo.language || '—' }} · 提及 {{ repo.mentions }}</span>
              </span>
            </li>
          </ul>
          <div class="panel-pager">
            <button type="button" :disabled="page <= 1 || listLoading" @click="goPage(page - 1)">上一页</button>
            <span class="num">{{ page }} / {{ totalPages }}</span>
            <button type="button" :disabled="page >= totalPages || listLoading" @click="goPage(page + 1)">下一页</button>
          </div>
          <p class="panel-note">{{ windowLabel }} · 提及数按当前窗口可见 HN 帖子统计</p>
        </aside>

        <div class="report-body">
          <article class="article">
            <!-- 移动端粘性分段条 -->
            <div class="mobile-bar">
              <div class="seg" role="tablist" aria-label="榜单窗口">
                <button class="seg-btn" :aria-current="windowSel === '24h'" :disabled="listLoading" @click="setWindow('24h')">日榜</button>
                <button class="seg-btn" :aria-current="windowSel === '7d'" :disabled="listLoading" @click="setWindow('7d')">周榜</button>
                <button class="seg-btn" :aria-current="windowSel === '30d'" :disabled="listLoading" @click="setWindow('30d')">月榜</button>
              </div>
              <button class="mb-refresh" type="button" :disabled="refreshing" @click="refresh">
                {{ refreshing ? '…' : '刷新' }}
              </button>
            </div>

            <!-- 搜索与筛选条 -->
            <div class="filter-bar" role="search">
              <div class="search-box">
                <input
                  v-model="searchInput"
                  type="search"
                  placeholder="搜索仓库（owner/repo 或展示名）"
                  aria-label="搜索仓库"
                  maxlength="80"
                  @input="onSearchInput"
                  @keyup.enter="applySearch"
                />
                <button v-if="searchInput || q" class="fb-clear" type="button" aria-label="清空搜索" @click="clearSearch">清空</button>
              </div>
              <TpSelect :model-value="langSel" :options="langOptions" label="语言筛选" @update:model-value="setLanguage" />
              <TpSelect :model-value="sortSel" :options="sortOptions" label="排序方式" @update:model-value="(v) => setSort(v as ListSort)" />
              <span v-if="phase === 'ready'" class="fb-result num">共 {{ total }} 个 · 第 {{ page }}/{{ totalPages }} 页</span>
              <!-- 窄屏翻页（桌面由榜单面板承担） -->
              <div class="filter-pager" aria-label="榜单翻页">
                <button type="button" :disabled="page <= 1 || listLoading" @click="goPage(page - 1)">上一页</button>
                <span class="num">{{ page }} / {{ totalPages }}</span>
                <button type="button" :disabled="page >= totalPages || listLoading" @click="goPage(page + 1)">下一页</button>
              </div>
            </div>

            <div v-if="listError && phase === 'ready'" class="state-block error slim">
              榜单刷新失败：{{ listError }}
              <button class="retry" type="button" @click="retryList">重试</button>
            </div>

            <div v-if="phase === 'loading'" class="state-block">加载中…</div>

            <div v-else-if="phase === 'error'" class="state-block error">
              加载失败：{{ errorMsg }}
              <button class="retry" type="button" @click="refresh">重试</button>
            </div>

            <div v-else-if="listState === 'no-data'" class="state-block">
              暂无仓库数据。请先运行采集：
              <code>python -m techpulse_collector run-once</code>
              （或对样例库执行 <code>seed-demo</code>），然后刷新本页。
            </div>

            <div v-else-if="listState === 'no-match'" class="state-block">
              当前筛选没有匹配的仓库。
              <button class="retry" type="button" @click="resetFilters">清空筛选</button>
            </div>

            <div v-else-if="listState === 'page-out'" class="state-block">
              第 {{ page }} 页超出结果范围（共 {{ totalPages }} 页）。
              <button class="retry" type="button" @click="goPage(1)">回到第 1 页</button>
            </div>

            <template v-else-if="hero">
              <!-- 报头 -->
              <header id="top-rank">
                <div class="topbar">
                  <span class="num">{{ issue?.month ?? '' }} · {{ issue?.week ?? '' }}</span>
                  <span class="mid">黑客新闻 × GitHub</span>
                  <span data-testid="dataset-badge">
                    {{ dataset === 'sample' ? '样例库' : '真实库' }} · 每天 08:00 出刊
                  </span>
                </div>
                <div class="header-wrap">
                  <div class="brand">
                    <h1>
                      Tech<span class="accent">Pulse</span>
                    </h1>
                    <p class="brand-sub">HN × GitHub 技术趋势看板</p>
                  </div>
                  <div class="date-box" v-if="issue">
                    <div class="date-main">
                      <span class="date-label">{{ issue.label }}榜{{ issue.issueNo ? ' · 任务 ' + issue.issueNo : '' }}</span>
                      <span class="date-num">{{ issue.day }}</span>
                      <span class="date-month">{{ issue.month }}</span>
                      <span class="date-week">{{ issue.week }}</span>
                    </div>
                    <div class="mini-cal">
                      <div class="cal-head">
                        <b>{{ calMonthLabel }}</b>
                        <span class="num">星标增量</span>
                      </div>
                      <div class="cal-grid">
                        <span v-for="w in ['一', '二', '三', '四', '五', '六', '日']" :key="w">{{ w }}</span>
                      </div>
                      <div class="cal-week">
                        <span
                          v-for="cell in calCells"
                          :key="cell.key"
                          class="cal-cell"
                        >
                          <button
                            v-if="cell.date !== ''"
                            type="button"
                            class="cal-cell-btn"
                            :class="{
                              has: cell.delta != null && cell.delta > 0,
                              mid: cell.delta != null && cell.delta <= 0,
                              'is-active': selectedCalDate === cell.date,
                            }"
                            :title="cell.delta != null ? cell.date + '：' + cell.delta : cell.date + '：缺测'"
                            :aria-label="cell.date + (cell.delta != null ? '，增量 ' + cell.delta : '，缺测')"
                            @click="pickCalCell(cell.date)"
                          ></button>
                        </span>
                      </div>
                      <div class="cal-info" v-if="calInfo" aria-live="polite">
                        <template v-if="calInfo.stars !== null">
                          {{ calInfo.date }} · 星标 {{ calInfo.stars }}<template v-if="calInfo.delta !== null">（较前日 {{ calInfo.delta > 0 ? '+' : '' }}{{ calInfo.delta }}）</template>
                        </template>
                        <template v-else>{{ calInfo.date }} · 当日缺测</template>
                      </div>
                      <div class="cal-info" v-else>点击日期查看当日 Star</div>
                    </div>
                  </div>
                </div>
                <div class="stat-strip">
                  <span class="stat-item">
                    <span class="n num">{{ stats.repos }}</span><span class="t">个仓库</span>
                  </span>
                  <span class="stat-item">
                    <span class="n num">{{ stats.mentions }}</span><span class="t">次提及（{{ windowShort }}）</span>
                  </span>
                  <span class="stat-item">
                    <span class="n num">{{ stats.langs }}</span><span class="t">种语言</span>
                  </span>
                  <span class="stat-readtime">{{ stats.readtime || '数据更新 ' + updatedAt }}</span>
                </div>
              </header>

              <!-- 头版 -->
              <section class="headline-grid">
                <div class="col-main">
                  <div class="section-label">
                    <template v-if="isHeroCard">头条 · {{ windowLabel }}</template>
                    <template v-else>当前查看 · {{ card.display_name }}</template>
                    <template v-if="sortSel === 'stars'"> · 按总星标排序</template>
                  </div>
                  <!-- 头条概况卡 -->
                  <figure class="headline-figure">
                    <div class="hero-head">
                      <div class="hero-mark">{{ card.display_name.slice(0, 2).toUpperCase() }}</div>
                      <div class="hero-id">
                        <div class="hero-path">{{ card.canonical_name }}</div>
                        <span class="hero-lang"><span class="dot"></span>{{ card.language || '—' }}</span>
                      </div>
                      <a class="hero-link" :href="card.html_url" target="_blank" rel="noopener">
                        打开仓库
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="13" height="13"><path d="M7 17L17 7M9 7h8v8" /></svg>
                      </a>
                    </div>
                    <p class="hero-desc">
                      <template v-if="card.description_zh">{{ card.description_zh }}</template>
                      <template v-else-if="card.description">{{ card.description }}</template>
                      <template v-else>该仓库未填写简介。</template>
                      <span
                        v-if="card.description_zh && card.description"
                        class="hero-desc-orig"
                      >原文：{{ card.description }}</span>
                      <a
                        v-if="cardTopStory"
                        class="hero-hn"
                        :href="cardTopStory.hn_url"
                        target="_blank"
                        rel="noopener"
                      >HN 讨论：{{ cardTopStory.title }}（{{ cardTopStory.score ?? '—' }} 分）</a>
                    </p>
                    <div v-if="heroTopics.length" class="topic-row" aria-label="技术栈标签">
                      <span class="topic-chip" v-for="t in heroTopics" :key="t">{{ t }}</span>
                    </div>
                    <dl class="hero-stats">
                      <div class="hero-stat">
                        <dt>星标</dt>
                        <dd class="num">{{ card.latest_stars ?? '—' }}</dd>
                      </div>
                      <div class="hero-stat">
                        <dt>派生</dt>
                        <dd class="num">{{ card.latest_forks ?? '—' }}</dd>
                      </div>
                      <div class="hero-stat">
                        <dt>7 日增长</dt>
                        <dd
                          class="num growth"
                          :class="{
                            pos: (card.star_growth_7d ?? 0) > 0,
                            neg: (card.star_growth_7d ?? 0) < 0,
                            na: card.star_growth_7d === null,
                          }"
                        >
                          {{ growthText(card.star_growth_7d) }}
                        </dd>
                      </div>
                      <div class="hero-stat">
                        <dt>提及（{{ windowShort }}）</dt>
                        <dd class="num">{{ card.mentions }}</dd>
                      </div>
                      <div class="hero-stat">
                        <dt>近 7 日提及</dt>
                        <dd class="num">{{ card.mentions_7d }}</dd>
                      </div>
                      <div class="hero-stat" v-if="cardDetail">
                        <dt>HN 帖子</dt>
                        <dd class="num">
                          {{ cardDetail.stories.length }}<span v-if="heroTopScore !== null" class="hero-sub"> · 最高分 {{ heroTopScore }}</span>
                        </dd>
                      </div>
                      <div class="hero-stat">
                        <dt>观测天数</dt>
                        <dd class="num">{{ heroSnapDays }}</dd>
                      </div>
                      <div class="hero-stat">
                        <dt>最近观测</dt>
                        <dd class="num">{{ card.last_observed_date || '—' }}</dd>
                      </div>
                    </dl>
                  </figure>
                  <h2 class="headline-title">
                    <a :href="card.html_url" target="_blank" rel="noopener">{{ card.display_name }}</a>
                  </h2>
                </div>

                <aside class="col-side">
                  <div class="spotlight">
                    <div class="section-label">看点</div>
                    <ol class="spot-list">
                      <li
                        v-for="(repo, idx) in spotlight"
                        :key="repo.id"
                        class="spot-item"
                        @click="selectRepo(repo.id)"
                      >
                        <span class="spot-num">{{ idx + 2 }}</span>
                        <span>
                          <span class="spot-title">{{ repo.display_name }}</span>
                          <span class="spot-src">
                            {{ repo.language || '—' }} · 提及 {{ repo.mentions }} · Stars {{ repo.latest_stars ?? '—' }} ·
                            {{ growthText(repo.star_growth_7d) }}
                          </span>
                        </span>
                      </li>
                      <li v-if="spotlight.length === 0" class="spot-src">暂无更多仓库。</li>
                    </ol>
                  </div>
                </aside>
              </section>

              <!-- 趋势图 -->
              <section id="trend" class="trend-block">
                <div class="section-label">星标趋势</div>
                <figure class="trend-figure" v-if="current">
                  <div class="chart-wrap" ref="chartEl"></div>
                  <figcaption class="trend-note">
                    {{ current.display_name }} · 每日首次实际观测值（UTC 日期），断点表示当日缺测。
                  </figcaption>
                </figure>
                <div v-if="detailLoading" class="trend-note">加载详情中…</div>
              </section>

              <!-- 来源帖子 -->
              <section id="stories" class="stories-block">
                <div class="section-label">来源 HN 帖子</div>
                <ul class="stories-list" v-if="detail">
                  <li v-for="story in detail.stories" :key="story.id">
                    <a class="story-title" :href="story.hn_url" target="_blank" rel="noopener">{{ story.title }}</a>
                    <a
                      v-if="story.url"
                      class="story-orig"
                      :href="story.url"
                      target="_blank"
                      rel="noopener"
                      >[原文]</a
                    >
                    <span class="story-src">
                      {{ story.posted_at ? utcTime(story.posted_at) : '时间未知' }} · 分数
                      {{ story.score ?? '—' }} · 评论 {{ story.descendants ?? '—' }}
                    </span>
                  </li>
                  <li v-if="detail.stories.length === 0" class="story-src">窗口内没有可见的原帖。</li>
                </ul>
                <ul class="stories-list" v-else>
                  <li class="story-src">未选中仓库或详情缺测。</li>
                </ul>
              </section>

              <!-- 前后翻页 -->
              <nav class="pn" aria-label="相邻仓库">
                <a v-if="prevRepo" class="pn-link" @click="selectRepo(prevRepo.id)">
                  <span class="pn-dir">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" width="13" height="13"><path d="M19 12H5M11 18l-6-6 6-6" /></svg>
                    前一名
                  </span>
                  <span class="pn-title">{{ prevRepo.display_name }}</span>
                </a>
                <span v-else class="pn-link"></span>
                <a v-if="nextRepo" class="pn-link" @click="selectRepo(nextRepo.id)">
                  <span class="pn-dir">
                    后一名
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" width="13" height="13"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
                  </span>
                  <span class="pn-title">{{ nextRepo.display_name }}</span>
                </a>
                <span v-else class="pn-link"></span>
              </nav>

              <!-- 采集状态 -->
              <section id="status" class="status-section">
                <div class="section-label">采集状态</div>
                <div v-if="runsError" class="state-block error slim">
                  采集状态加载失败：{{ runsError }}
                  <button class="retry" type="button" @click="loadRuns">重试</button>
                </div>
                <div v-else class="status-grid">
                  <div class="status-card">
                    <div class="status-row" v-for="it in statusItems" :key="it.label">
                      <span class="k">{{ it.label }}</span>
                      <span class="v num">{{ it.value }}</span>
                    </div>
                  </div>
                  <div class="status-card" v-if="run" data-testid="run-status">
                    <div class="status-row">
                      <span class="k">最近一轮</span>
                      <span class="v">run #{{ run.id }} · {{ run.status }} · {{ run.finished_at ? utcTime(run.finished_at) : '进行中' }}</span>
                    </div>
                    <div class="status-row">
                      <span class="k">GitHub 请求</span>
                      <span class="v num">{{ run.github_requests }} 次</span>
                    </div>
                    <div class="status-row">
                      <span class="k">最近一轮延后</span>
                      <span class="v num">{{ run.github_deferred }} 个</span>
                    </div>
                    <div class="status-row" v-if="freshness?.github_cooldown_until">
                      <span class="k">冷却</span>
                      <span class="v">GitHub 请求预计 {{ utcTime(freshness.github_cooldown_until) }} 后恢复</span>
                    </div>
                  </div>
                  <div v-else class="status-card">暂无观测。运行 <code>run-once</code> 后这里会显示最近一轮任务与数据新鲜度。</div>
                </div>
                <p class="trend-note">
                  排行基于本项目已收录的 HN Top/New 样本{{ dataset === 'sample' ? '（样例库演示数据）' : '' }}；时间窗口是统计区间，采集起点是数据实际记录。
                </p>
                <p class="status-link-row">
                  <a class="status-link" href="/monitor" data-testid="monitor-link">进入采集运行大屏 →</a>
                  <a class="status-link" href="/digest">AI 日报 →</a>
                </p>
              </section>

              <!-- 页脚 -->
              <footer class="footer">
                <div class="footer-end">（本期完）</div>
                <p class="footer-note">
                  TechPulse 日报 根据公开 HN 帖子自动
                  <a href="#stories">整理</a>，每条都附原文 ·
                  <a
                    href="https://github.com/KKKKhazix/AIHOT"
                    target="_blank"
                    rel="noopener"
                    >样式参考</a
                  >
                </p>
              </footer>
            </template>
          </article>
        </div>
      </div>
    </main>

    <!-- 移动端底栏 -->
    <nav class="bottom-nav" aria-label="底部导航">
      <div class="bottom-nav-inner">
        <a class="bn-item is-active" href="#top-rank" @click.prevent="scrollToId('top-rank')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2.5L4.5 13.5H11l-1 8L19.5 10.5H13z" /></svg>
          排行
        </a>
        <a class="bn-item" href="#trend" @click.prevent="scrollToId('trend')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></svg>
          趋势
        </a>
        <button class="bn-item" type="button" @click="refresh">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6" /></svg>
          刷新
        </button>
        <a class="bn-item" href="#status" @click.prevent="scrollToId('status')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9" /><path d="M12 8v4l2.5 2.5" /></svg>
          状态
        </a>
      </div>
    </nav>

    <button
      class="back-top"
      :class="{ show: scrolled }"
      type="button"
      aria-label="回到顶部"
      @click="scrollToTop"
    >
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M6 11l6-6 6 6" /></svg>
    </button>
  </div>
</template>
