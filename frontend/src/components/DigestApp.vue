<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'
import type { DigestDetail, DigestIssue } from '../api/types'

const issues = ref<DigestIssue[]>([])
const detail = ref<DigestDetail>()
const active = ref('')
const busy = ref(true)
const error = ref('')
const original = ref('')
const originalError = ref('')
let request: AbortController | undefined

const sections = [
  ['model_release', '主力模型'],
  ['execution_model', '执行层模型'],
  ['model_data', '模型基础数据'],
  ['tool_update', '工具更新'],
  ['industry_news', '行业新闻'],
  ['agent_delivery', 'Agent 落地'],
] as const
const groups = computed(() => sections.map(([key, label]) => ({
  key, label, events: (detail.value?.events ?? []).filter(event => event.event_type === key),
})).filter(group => group.events.length))

const statuses = { sent: '已发送', pending: '待发送', failed: '发送失败' }
const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
})
function label(date: string) {
  const [, month, day] = date.split('-')
  return Number(month) + ' 月 ' + Number(day) + ' 日刊'
}

async function loadIssues() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  busy.value = true
  error.value = ''
  try {
    issues.value = (await api.digestIssues(controller.signal)).items
    if (!controller.signal.aborted && issues.value[0]) await selectIssue(issues.value[0].issue_date)
  } catch {
    if (!controller.signal.aborted) error.value = '暂时无法加载往期日报。'
  } finally {
    if (request === controller) busy.value = false
  }
}
async function selectIssue(day: string) {
  request?.abort()
  const controller = new AbortController()
  request = controller
  active.value = day
  detail.value = undefined
  original.value = ''
  originalError.value = ''
  error.value = ''
  busy.value = true
  try {
    detail.value = await api.digestDetail(day, controller.signal)
  } catch {
    if (!controller.signal.aborted) error.value = '暂时无法加载这期日报。'
  } finally {
    if (request === controller) busy.value = false
  }
}
async function loadOriginal() {
  if (original.value) return
  const day = active.value
  originalError.value = ''
  try {
    const response = await api.digestDetail(day, request?.signal, true)
    if (day === active.value) original.value = response.body_html ?? ''
  } catch {
    if (day === active.value) originalError.value = '暂时无法加载邮件正文。'
  }
}

onMounted(loadIssues)
onUnmounted(() => request?.abort())
</script>

<template>
  <main class="digest-shell">
    <header class="masthead">
      <a href="/">← TechPulse 首页</a>
      <h1>AI 日报</h1>
    </header>
    <div class="digest-layout">
      <aside v-if="issues.length">
        <h2>往期日报</h2>
        <nav aria-label="选择日报日期" class="editions">
          <button v-for="issue in issues" :key="issue.issue_date" type="button"
            :aria-current="active === issue.issue_date ? 'date' : undefined"
            @click="selectIssue(issue.issue_date)">
            <span>{{ issue.issue_date }}</span>
            <small>{{ statuses[issue.status] }}</small>
          </button>
        </nav>
      </aside>
      <article class="edition" :aria-busy="busy">
        <p v-if="busy" role="status">正在加载日报…</p>
        <div v-else-if="error" role="alert">
          <p>{{ error }}</p>
          <button type="button" @click="active ? selectIssue(active) : loadIssues()">重试</button>
        </div>
        <template v-else-if="detail">
          <header class="edition-header">
            <h2>{{ label(detail.issue.issue_date) }}</h2>
            <time :datetime="detail.issue.issue_date">{{ detail.issue.issue_date }}</time>
            <span :class="detail.issue.status">{{ statuses[detail.issue.status] }}</span>
            <span v-if="detail.issue.sent_at">{{ clock.format(detail.issue.sent_at * 1000) }}（北京时间）</span>
          </header>
          <p v-if="!detail.generated">本期尚未生成。</p>
          <p v-else-if="!detail.events.length">本期没有符合条件的条目。</p>
          <section v-for="group in groups" :key="group.key" class="digest-section">
            <h3>{{ group.label }}</h3>
            <ul>
              <li v-for="event in group.events" :key="event.id">
                <h4><a :href="event.source_url" target="_blank" rel="noopener noreferrer">{{ event.title }}</a></h4>
                <p v-if="event.summary_zh">{{ event.summary_zh }}</p>
                <p v-if="event.model_facts">{{ event.model_facts }}</p>
                <small>{{ event.source_id }}</small>
              </li>
            </ul>
          </section>
          <details v-if="detail.generated">
            <summary @click="loadOriginal">查看原始邮件</summary>
            <iframe v-if="original" title="日报邮件正文" :srcdoc="original" sandbox="" referrerpolicy="no-referrer"></iframe>
            <p v-else role="status">{{ originalError || '正在加载邮件正文…' }}</p>
          </details>
        </template>
      </article>
    </div>
  </main>
</template>

<style scoped>
.digest-shell {
  --digest-ink: #193337;
  --digest-accent: #176b75;
  --digest-line: #cad9d9;
  max-width: 1160px;
  margin: auto;
  padding: 24px clamp(16px, 4vw, 52px) 56px;
  color: var(--digest-ink);
}
.masthead { border-bottom: 3px double var(--digest-accent); padding: 0 0 15px; }
.masthead h1 { margin: 15px 0 0; font: 700 clamp(34px, 6vw, 60px)/1.15 Georgia, 'Songti SC', SimSun, serif; }
.digest-shell a { color: var(--digest-accent); text-decoration: underline; text-underline-offset: 3px; }
.digest-layout { display: grid; grid-template-columns: 210px minmax(0, 1fr); gap: 32px; padding-top: 24px; }
.digest-layout aside { border-right: 1px solid var(--digest-line); padding-right: 20px; min-width: 0; }
.digest-layout aside h2 { margin: 0 0 12px; font-size: 15px; }
.editions { display: grid; gap: 6px; }
.editions button { display: flex; gap: 8px; justify-content: space-between; align-items: center; }
button { font: inherit; cursor: pointer; padding: 8px 10px; border: 1px solid var(--digest-line); border-radius: 6px; color: inherit; background: transparent; }
button[aria-current] { background: var(--digest-accent); border-color: var(--digest-accent); color: white; }
.edition { min-width: 0; overflow-wrap: anywhere; }
.edition-header { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: baseline; padding-bottom: 17px; border-bottom: 1px solid var(--digest-line); }
.edition-header h2 { flex-basis: 100%; margin: 0; font: 700 32px/1.2 Georgia, 'Songti SC', SimSun, serif; }
.failed { color: #a23929; font-weight: 700; }
.sent, .pending { color: var(--digest-accent); }
.digest-section h3 { margin: 22px 0 0; color: var(--digest-accent); border-top: 2px solid var(--digest-line); padding-top: 9px; }
.digest-section ul { list-style: none; padding: 0; margin: 0; }
.digest-section li { padding: 12px 0; border-bottom: 1px solid var(--digest-line); }
.digest-section h4, .digest-section p { margin: 0 0 5px; }
.digest-section small { color: #486365; }
details { margin-top: 24px; }
summary { cursor: pointer; color: var(--digest-accent); }
iframe { display: block; width: 100%; height: 420px; border: 1px solid var(--digest-line); margin-top: 10px; }
:focus-visible { outline: 2px solid #a23929; outline-offset: 2px; }
@media (max-width: 879px) {
  .digest-layout { grid-template-columns: minmax(0, 1fr); gap: 18px; }
  .digest-layout aside { border-right: 0; padding-right: 0; }
  .editions { display: flex; gap: 8px; overflow-x: auto; padding: 4px; }
  .editions button { border-radius: 999px; white-space: nowrap; }
}
</style>
