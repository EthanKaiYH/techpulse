<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import * as echarts from 'echarts'
import { api } from '../api/client'
import type {
  DigestMetrics,
  Freshness,
  RunDetailsResponse,
  RunHistoryItem,
  RunInfo,
  RunsHistoryResponse,
} from '../api/types'

/* ---------- 常量 ---------- */

const REFRESH_MS = 30_000 // 自动刷新周期
const HISTORY_HOURS = 24 // 历史窗口（接口允许 1..24）

type Phase = 'loading' | 'ready' | 'error'

/* ---------- 状态 ---------- */

const phase = ref<Phase>('loading')
const errorMsg = ref('')
const dataset = ref('')

const run = ref<RunInfo | null>(null)
const freshness = ref<Freshness | null>(null)
const hist = ref<RunsHistoryResponse | null>(null)

// 刷新失败时保留最近一次成功数据，只提示并给出重试入口
const refreshError = ref('')
const lastRefreshAt = ref<number | null>(null) // 页面最近一次成功刷新时刻（本地钟）
const refreshing = ref(false)
const digest = ref<DigestMetrics | null>(null)
const sourceLabels = { ok: '正常', failed: '失败', cached: '复用', skipped: '跳过' }
const sourceRows = computed(() => Object.entries(digest.value?.edition?.source_metrics ?? {})
  .sort(([, a], [, b]) => b.streak - a.streak || b.ms - a.ms))
const failedSources = computed(() => sourceRows.value.filter(([, row]) => row.status === 'failed').length)
function ratio(n: number, total: number) {
  return total ? Math.round(n / total * 100) + '%' : '—'
}

/* ---------- 工具 ---------- */

function utcTime(ts: number): string {
  return new Date(ts * 1000).toISOString().replace('T', ' ').slice(0, 16) + ' UTC'
}

function utcHM(ts: number): string {
  return new Date(ts * 1000).toISOString().slice(11, 16)
}

const statusLabels: Record<string, string> = {
  running: '进行中',
  success: '成功',
  partial: '部分成功',
  failed: '失败',
  interrupted: '中断',
}

function statusText(status: string): string {
  return statusLabels[status] ?? status
}

/* ---------- 顶部状态卡 ---------- */

const statusItems = computed(() => {
  const f = freshness.value
  return [
    {
      label: '最近 HN 采集',
      value: f?.hn_last_collected_at ? utcTime(f.hn_last_collected_at) : '缺测',
    },
    {
      label: '最近 GitHub 观测',
      value: f?.github_last_observed_at ? utcTime(f.github_last_observed_at) : '缺测',
    },
    {
      label: '最新任务状态',
      value: run.value
        ? `run #${run.value.id} · ${statusText(run.value.status)}`
        : '暂无运行',
    },
    {
      label: 'GitHub 冷却截止',
      value: f?.github_cooldown_until ? utcTime(f.github_cooldown_until) : '—',
    },
  ]
})

/* ---------- 运行表：最近 10 轮 ---------- */

const recentRuns = computed<RunHistoryItem[]>(() => (hist.value?.items ?? []).slice(0, 10))

/* ---------- 详情抽屉 ---------- */

type DrawerPhase = 'loading' | 'ready' | 'error'

const drawerOpen = ref(false)
const drawerRunId = ref<number | null>(null)
const drawerPhase = ref<DrawerPhase>('loading')
const drawerError = ref('')
const details = ref<RunDetailsResponse | null>(null)

// 晚到响应与快速切换：序号失效 + 中止上一次请求
let drawerSeq = 0
let drawerController: AbortController | null = null

function openDetails(id: number) {
  drawerOpen.value = true
  void loadDetails(id)
}

async function loadDetails(id: number | null) {
  if (id == null) return
  const seq = ++drawerSeq
  drawerController?.abort()
  drawerController = new AbortController()
  drawerRunId.value = id
  drawerPhase.value = 'loading'
  drawerError.value = ''
  try {
    const resp = await api.runDetails(id, drawerController.signal)
    if (seq !== drawerSeq) return // 已切到其他运行或已关闭
    details.value = resp
    drawerPhase.value = 'ready'
  } catch (err) {
    if (seq !== drawerSeq) return
    if (err instanceof DOMException && err.name === 'AbortError') return
    drawerError.value = err instanceof Error ? err.message : String(err)
    drawerPhase.value = 'error'
  }
}

function closeDrawer() {
  drawerOpen.value = false
  drawerSeq++ // 晚到响应一律丢弃
  drawerController?.abort()
  drawerController = null
}

/* ---------- 趋势图：近 24h 已结束轮次的 GitHub 请求数（时间从早到晚） ---------- */

const chartEl = ref<HTMLElement | null>(null)
let chart: echarts.ECharts | null = null

// 接口按 started_at DESC 返回；图按时间升序，仅取已结束轮次
const chartRuns = computed<RunHistoryItem[]>(() =>
  [...(hist.value?.items ?? [])].reverse().filter((r) => r.finished_at != null),
)

function renderChart() {
  if (!chartEl.value) return
  if (!chart) chart = echarts.init(chartEl.value)
  const runs = chartRuns.value
  chart.setOption({
    tooltip: {
      trigger: 'axis',
      formatter: (params: unknown) => {
        const list = params as { dataIndex: number }[]
        const r = runs[list[0]?.dataIndex ?? 0]
        if (!r) return ''
        return [
          `运行 #${r.id} · ${utcTime(r.started_at)}`,
          `状态：${statusText(r.status)}`,
          `GitHub 请求：${r.github_requests} 次`,
          `本轮延后：${r.github_deferred} 个任务`,
        ].join('<br/>')
      },
    },
    grid: { left: 48, right: 16, top: 28, bottom: 32 },
    xAxis: {
      type: 'category',
      data: runs.map((r) => utcHM(r.started_at)),
      axisLabel: { fontSize: 10 },
      name: 'UTC 时间',
      nameLocation: 'end',
      nameTextStyle: { fontSize: 10 },
    },
    yAxis: { type: 'value', minInterval: 1, name: '请求数' },
    series: [
      {
        name: 'GitHub 请求',
        type: 'line',
        showSymbol: true,
        symbolSize: 7,
        data: runs.map((r) => r.github_requests),
        lineStyle: { color: '#176b75', width: 2 },
        // 有延后项的轮次用暖色标记
        itemStyle: {
          color: (p: { dataIndex: number }) =>
            (runs[p.dataIndex]?.github_deferred ?? 0) > 0 ? '#b3402a' : '#176b75',
        },
      },
    ],
  })
}

function onResize() {
  chart?.resize()
}

/* ---------- 数据加载（单个刷新周期内互不重叠） ---------- */

let cycleSeq = 0
let controller: AbortController | null = null

async function refresh() {
  if (refreshing.value) return // 上一轮未结束则跳过，避免请求重叠
  refreshing.value = true
  const seq = ++cycleSeq
  controller?.abort()
  controller = new AbortController()
  const signal = controller.signal
  try {
    void api.digestMetrics(signal).catch(() => null).then(result => {
      if (seq === cycleSeq) digest.value = result
    })
    const [latestResp, historyResp] = await Promise.all([
      api.latestRun(signal),
      api.runsHistory(HISTORY_HOURS, signal),
    ])
    if (seq !== cycleSeq) return
    run.value = latestResp.run
    freshness.value = latestResp.freshness
    hist.value = historyResp
    if (!dataset.value) dataset.value = latestResp.dataset || historyResp.dataset
    refreshError.value = ''
    lastRefreshAt.value = Date.now()
    phase.value = 'ready'
    await nextTick()
    renderChart()
  } catch (err) {
    if (seq !== cycleSeq) return
    if (err instanceof DOMException && err.name === 'AbortError') return
    const msg = err instanceof Error ? err.message : String(err)
    if (phase.value === 'loading') {
      errorMsg.value = msg // 首次加载就失败且没有任何数据
      phase.value = 'error'
    } else {
      // 已有数据：保留最近一次成功展示，仅标注失败时间与重试入口
      refreshError.value = msg
    }
  } finally {
    if (seq === cycleSeq) refreshing.value = false
  }
}

/* ---------- 生命周期 ---------- */

let timer: number | undefined

onMounted(() => {
  document.title = 'TechPulse · 采集运行大屏'
  window.addEventListener('resize', onResize)
  void refresh()
  timer = window.setInterval(() => void refresh(), REFRESH_MS)
})

onBeforeUnmount(() => {
  window.clearInterval(timer)
  timer = undefined
  window.removeEventListener('resize', onResize)
  controller?.abort()
  drawerController?.abort()
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div class="mon-app">
    <main class="mon-main">
      <header class="mon-head">
        <div class="mon-head-top">
          <div class="mon-brand">
            <span class="logo-mark">TP</span>
            <h1>采集运行大屏</h1>
          </div>
          <div class="mon-head-meta">
            <span class="mon-badge" data-testid="dataset-badge">
              {{ dataset === 'sample' ? '样例数据' : '真实数据' }}
            </span>
            <a class="mon-back" href="/">← 返回榜单</a>
          </div>
        </div>
        <p class="mon-note">
          每 30 秒自动刷新 · 数据窗口近 {{ hist?.hours ?? HISTORY_HOURS }} 小时 ·
          <template v-if="hist">数据观测 {{ utcTime(hist.as_of) }}</template>
          <template v-else>数据观测 —</template>
          <template v-if="lastRefreshAt">
            · 页面刷新 {{ utcTime(Math.floor(lastRefreshAt / 1000)) }}
          </template>
        </p>
        <p v-if="hist?.truncated" class="mon-note warn">
          窗口内运行记录超过 100 条，仅展示最近 100 条（truncated）。
        </p>
        <div v-if="refreshError" class="mon-error" role="alert">
          刷新失败（保留 {{ lastRefreshAt ? utcTime(Math.floor(lastRefreshAt / 1000)) : '—' }} 的数据）：{{ refreshError }}
          <button type="button" @click="refresh">重试</button>
        </div>
      </header>

      <div v-if="phase === 'loading'" class="state-block">加载中…</div>

      <div v-else-if="phase === 'error'" class="state-block error">
        加载失败：{{ errorMsg }}
        <button class="retry" type="button" @click="refresh">重试</button>
      </div>

      <template v-else>
        <!-- 顶部状态卡 -->
        <section class="mon-cards" aria-label="采集状态总览">
          <div v-for="it in statusItems" :key="it.label" class="mon-card" data-testid="status-card">
            <div class="mon-card-k">{{ it.label }}</div>
            <div class="mon-card-v num">{{ it.value }}</div>
          </div>
        </section>

        <!-- 趋势图 -->
        <section class="mon-section" aria-label="GitHub 请求趋势">
          <div class="section-label">近 24 小时每轮 GitHub 请求次数（已结束轮次，红点 = 有延后项）</div>
          <div v-if="chartRuns.length > 0" class="mon-chart" ref="chartEl"></div>
          <div v-else class="state-block slim">窗口内暂无已结束的运行记录。</div>
        </section>

        <section class="mon-section" aria-label="AI 日报运行概览">
          <div class="section-label">AI 日报 · 最近一次采集 {{ digest?.edition?.issue_date }}</div>
          <template v-if="digest?.edition">
            <div class="mon-cards digest-cards">
              <div class="mon-card">
                <div class="mon-card-k">来源异常 / 总数</div>
                <div class="mon-card-v num" :class="{ alert: failedSources }">{{ failedSources }} / {{ sourceRows.length }}</div>
              </div>
              <div class="mon-card">
                <div class="mon-card-k">入选 / 候选 · 跨日去重</div>
                <div class="mon-card-v num">{{ digest.edition.edition_selected }} / {{ digest.edition.edition_candidates }}
                  ({{ ratio(digest.edition.edition_selected, digest.edition.edition_candidates) }}) ·
                  {{ digest.edition.previously_sent_duplicates }} 条</div>
              </div>
              <div class="mon-card">
                <div class="mon-card-k">AI 调用 / 失败 · 供应商报告的 Token</div>
                <div class="mon-card-v num">{{ digest.calls }} / {{ digest.failures }} · {{ digest.edition.tokens?.toLocaleString() ?? '—' }}</div>
              </div>
              <div class="mon-card">
                <div class="mon-card-k">SMTP 已接受 / 待发 / 失败 / 待核对</div>
                <div class="mon-card-v num" :class="{ alert: digest.failed || digest.unknown }">
                  {{ digest.accepted }} / {{ digest.pending }} / {{ digest.failed }} / {{ digest.unknown }} · 重试 {{ digest.retries }}
                </div>
              </div>
            </div>
            <details class="source-detail">
              <summary>来源明细 · 成功率与连续失败按最近 7 轮实际请求统计</summary>
              <div class="source-scroll">
                <table class="mon-table">
                  <thead><tr><th>来源</th><th>状态</th><th>耗时</th><th>请求</th><th>候选</th><th>成功率</th><th>连续失败</th></tr></thead>
                  <tbody>
                    <tr v-for="[name, row] in sourceRows" :key="name">
                      <td>{{ name }}</td>
                      <td :class="{ alert: row.status === 'failed' }">{{ sourceLabels[row.status] }} {{ row.stage }}</td>
                      <td>{{ row.ms }} ms</td><td>{{ row.requests }}</td><td>{{ row.count }}</td>
                      <td>{{ ratio(row.successes, row.observed) }}</td><td>{{ row.streak }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </details>
          </template>
          <div v-else class="state-block slim">{{ digest ? '暂无新版日报采集记录' : '日报指标暂不可用' }}</div>
        </section>

        <!-- 近期运行表 -->
        <section class="mon-section" aria-label="近期运行">
          <div class="section-label">最近 10 轮运行</div>
          <table v-if="recentRuns.length > 0" class="mon-table" data-testid="runs-table">
            <thead>
              <tr>
                <th>开始时间（UTC）</th>
                <th>状态</th>
                <th class="num-col">HN 新增</th>
                <th class="num-col">GitHub 请求</th>
                <th class="num-col">本轮延后</th>
                <th class="act-col">详情</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in recentRuns" :key="r.id">
                <td class="num">#{{ r.id }} · {{ utcTime(r.started_at) }}</td>
                <td>
                  <span
                    class="mon-status"
                    :class="{ running: r.status === 'running', warn: r.status === 'partial' || r.status === 'failed', bad: r.status === 'interrupted' }"
                  >{{ statusText(r.status) }}</span>
                </td>
                <td class="num-col num">{{ r.new_stories }}</td>
                <td class="num-col num">{{ r.github_requests }}</td>
                <td class="num-col num" :class="{ deferred: r.github_deferred > 0 }">{{ r.github_deferred }}</td>
                <td class="act-col">
                  <button
                    class="detail-btn"
                    type="button"
                    :data-testid="'detail-btn-' + r.id"
                    @click="openDetails(r.id)"
                  >查看详情</button>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-else class="state-block slim">
            暂无运行记录。运行 <code>python -m techpulse_collector run-once</code> 后这里会出现每轮统计。
          </div>
          <p class="mon-foot-note">
            延后数按本轮任务数计；同一任务可能连续多轮延后。冷却截止来自 collector_state（freshness.github_cooldown_until），任务状态来自 run.status，两者来源独立。
          </p>
        </section>
      </template>
    </main>

    <!-- 运行详情抽屉 -->
    <div v-if="drawerOpen" class="drawer-mask" data-testid="details-drawer" @click.self="closeDrawer">
      <aside class="drawer" role="dialog" aria-modal="true" :aria-label="`运行 #${drawerRunId ?? ''} 详情`">
        <header class="drawer-head">
          <h2>运行 #{{ drawerRunId ?? '—' }} 详情</h2>
          <button class="drawer-close" type="button" aria-label="关闭详情" @click="closeDrawer">✕</button>
        </header>
        <div class="drawer-body">
          <div v-if="drawerPhase === 'loading'" class="state-block slim" data-testid="drawer-loading">加载中…</div>
          <div v-else-if="drawerPhase === 'error'" class="state-block error" data-testid="drawer-error">
            查询失败：{{ drawerError }}
            <button type="button" @click="loadDetails(drawerRunId)">重试</button>
          </div>
          <template v-else-if="details">
            <section class="drawer-run" data-testid="drawer-run">
              <span
                class="mon-status"
                :class="{ running: details.run.status === 'running', warn: details.run.status === 'partial' || details.run.status === 'failed', bad: details.run.status === 'interrupted' }"
              >{{ statusText(details.run.status) }}</span>
              <dl class="run-facts">
                <div><dt>开始时间</dt><dd>{{ utcTime(details.run.started_at) }}</dd></div>
                <div><dt>完成时间</dt><dd>{{ details.run.finished_at ? utcTime(details.run.finished_at) : '—' }}</dd></div>
                <div><dt>HN 详情失败</dt><dd class="num">{{ details.run.failed_items }}</dd></div>
                <div><dt>GitHub 请求</dt><dd class="num">{{ details.run.github_requests }}</dd></div>
                <div><dt>本轮延后</dt><dd class="num" :class="{ deferred: details.run.github_deferred > 0 }">{{ details.run.github_deferred }}</dd></div>
              </dl>
            </section>

            <p v-if="details.general_note" class="drawer-note warn" data-testid="drawer-general-note">
              {{ details.general_note }}
            </p>

            <div class="drawer-section-label">原因分组（按事件条数）</div>
            <ul v-if="details.reasons.length > 0" class="reason-list" data-testid="reason-list">
              <li v-for="g in details.reasons" :key="g.source + '/' + g.stage + '/' + g.error_type">
                <div class="reason-top">
                  <span class="reason-cat">{{ g.category }}</span>
                  <span class="reason-count num">{{ g.count }} 条事件</span>
                </div>
                <div class="reason-desc">{{ g.description }}</div>
                <div class="reason-meta">来源 {{ g.source }} / 阶段 {{ g.stage }} · 类型 {{ g.error_type }}</div>
              </li>
            </ul>
            <div v-else class="state-block slim">本轮没有逐项事件记录。</div>

            <p v-if="freshness?.github_cooldown_until" class="drawer-note">
              当前 GitHub 冷却截止：{{ utcTime(freshness.github_cooldown_until) }}。
              这是大屏当前的整体冷却状态，不是这条历史记录的重试时间。
            </p>
          </template>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.mon-app {
  min-height: 100vh;
  background: var(--bg);
  color: var(--ink);
}

.mon-main {
  max-width: 960px;
  margin: 0 auto;
  padding: 28px 20px 48px;
}

.mon-head {
  margin-bottom: 18px;
}

.mon-head-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.mon-brand {
  display: flex;
  align-items: center;
  gap: 10px;
}

.mon-brand h1 {
  margin: 0;
  font-size: var(--fs-heading-lg);
  font-weight: 700;
}

.logo-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  background: var(--accent);
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.5px;
}

.mon-head-meta {
  display: flex;
  align-items: center;
  gap: 14px;
}

.mon-badge {
  padding: 3px 10px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  font-size: var(--fs-caption);
  color: var(--ink-3);
}

.mon-back {
  font-size: var(--fs-label);
  color: var(--accent-ink);
  text-decoration: none;
}

.mon-back:hover {
  text-decoration: underline;
}

.mon-note {
  margin: 8px 0 0;
  font-size: var(--fs-caption);
  color: var(--ink-4);
}

.mon-note.warn {
  color: var(--hot);
}

.mon-error {
  margin-top: 10px;
  padding: 8px 12px;
  border: 1px solid rgba(179, 64, 42, 0.35);
  border-radius: var(--radius-tile);
  background: rgba(179, 64, 42, 0.06);
  color: var(--hot);
  font-size: var(--fs-caption);
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.mon-error button {
  padding: 3px 12px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink-2);
  font: inherit;
  font-size: var(--fs-caption);
  cursor: pointer;
}

.mon-cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 10px;
}

.mon-card {
  padding: 12px 14px;
  border: 1px solid var(--line-soft);
  border-radius: var(--radius-tile);
  background: var(--surface);
  box-shadow: var(--shadow-card);
}

.mon-card-k {
  font-size: var(--fs-caption);
  color: var(--ink-4);
}

.mon-card-v {
  margin-top: 4px;
  font-size: var(--fs-body);
  color: var(--ink-2);
  word-break: break-all;
}

.mon-section {
  margin-top: 24px;
}

.digest-cards { margin: 10px 0; }
.alert { color: #be482d; }
.source-detail summary { cursor: pointer; color: var(--ink-3); font-size: var(--fs-label); }
.source-scroll { overflow-x: auto; }
.source-scroll table { white-space: nowrap; }

.mon-chart {
  width: 100%;
  height: 300px;
  margin-top: 10px;
  border: 1px solid var(--line-soft);
  border-radius: var(--radius-tile);
  background: var(--surface);
}

.mon-table {
  width: 100%;
  margin-top: 10px;
  border-collapse: collapse;
  border: 1px solid var(--line-soft);
  border-radius: var(--radius-tile);
  background: var(--surface);
  font-size: var(--fs-label);
  overflow: hidden;
}

.mon-table th,
.mon-table td {
  padding: 8px 12px;
  text-align: left;
  border-bottom: 1px solid var(--line-soft);
}

.mon-table thead th {
  background: var(--well);
  color: var(--ink-3);
  font-weight: 600;
  font-size: var(--fs-caption);
}

.mon-table tbody tr:last-child td {
  border-bottom: none;
}

.num-col {
  text-align: right;
}

.mon-status {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--accent-softer);
  color: var(--accent-ink);
  font-size: var(--fs-caption);
}

.mon-status.running {
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-weight: 600;
}

.mon-status.warn {
  background: rgba(179, 64, 42, 0.08);
  color: var(--hot);
}

.mon-status.bad {
  background: rgba(32, 42, 48, 0.1);
  color: var(--ink-3);
}

.mon-table td.deferred {
  color: var(--hot);
  font-weight: 600;
}

/* ---------- 详情抽屉 ---------- */

.act-col {
  text-align: right;
  white-space: nowrap;
}

.detail-btn {
  padding: 3px 10px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--accent-ink);
  font: inherit;
  font-size: var(--fs-caption);
  cursor: pointer;
}

.detail-btn:hover {
  background: var(--accent-softer);
}

.drawer-mask {
  position: fixed;
  inset: 0;
  background: rgba(16, 24, 28, 0.42);
  z-index: 60;
  display: flex;
  justify-content: flex-end;
}

.drawer {
  width: min(430px, 100%);
  height: 100%;
  background: var(--bg);
  border-left: 1px solid var(--line-soft);
  box-shadow: -12px 0 32px rgba(16, 24, 28, 0.18);
  display: flex;
  flex-direction: column;
  animation: drawer-in 0.18s ease-out;
}

@keyframes drawer-in {
  from {
    transform: translateX(24px);
    opacity: 0.6;
  }
  to {
    transform: translateX(0);
    opacity: 1;
  }
}

.drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 18px;
  border-bottom: 1px solid var(--line-soft);
}

.drawer-head h2 {
  margin: 0;
  font-size: var(--fs-heading-lg);
  font-weight: 700;
}

.drawer-close {
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink-2);
  width: 28px;
  height: 28px;
  font-size: 13px;
  cursor: pointer;
}

.drawer-body {
  padding: 16px 18px 24px;
  overflow-y: auto;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.drawer-run .run-facts {
  margin: 12px 0 0;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px 14px;
}

.drawer-run dt {
  font-size: var(--fs-caption);
  color: var(--ink-4);
}

.drawer-run dd {
  margin: 2px 0 0;
  font-size: var(--fs-label);
  color: var(--ink-2);
  word-break: break-all;
}

.drawer-section-label {
  font-size: var(--fs-caption);
  color: var(--ink-4);
  margin-top: 4px;
}

.reason-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.reason-list li {
  border: 1px solid var(--line-soft);
  border-radius: var(--radius-tile);
  background: var(--surface);
  padding: 10px 12px;
}

.reason-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.reason-cat {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--accent-softer);
  color: var(--accent-ink);
  font-size: var(--fs-caption);
}

.reason-count {
  font-size: var(--fs-caption);
  color: var(--ink-2);
}

.reason-desc {
  margin-top: 6px;
  font-size: var(--fs-label);
  color: var(--ink-2);
  line-height: 1.5;
}

.reason-meta {
  margin-top: 4px;
  font-size: var(--fs-caption-sm);
  color: var(--ink-4);
  word-break: break-all;
}

.drawer-note {
  margin: 0;
  font-size: var(--fs-caption);
  color: var(--ink-4);
  line-height: 1.6;
}

.drawer-note.warn {
  color: var(--hot);
}

.mon-foot-note {
  margin: 8px 2px 0;
  font-size: var(--fs-caption-sm);
  line-height: 1.6;
  color: var(--ink-4);
}

@media (max-width: 560px) {
  .mon-main {
    padding: 18px 12px 32px;
  }
  .mon-cards {
    grid-template-columns: 1fr 1fr;
  }
  .mon-table {
    font-size: var(--fs-caption);
  }
  .mon-table th,
  .mon-table td {
    padding: 6px 8px;
  }
  /* 窄屏：抽屉全屏宽，运行事实单列 */
  .drawer {
    width: 100%;
  }
  .drawer-run .run-facts {
    grid-template-columns: 1fr;
  }
  .detail-btn {
    padding: 4px 8px;
  }
}
</style>
