<template>
  <section class="tax-guide" aria-label="办税引导">
    <header class="guide-intro">
      <p class="guide-eyebrow">当前账本：{{ accountStore.currentAccount.name || '尚未选择' }} · 四川公司办税参考</p>
      <h1>从这套账的数据，走到下一步操作</h1>
      <p>先检查资料，再到对应税务平台办理，最后核对结果。本页不会代替税务平台提交申报。</p>
      <p v-if="identityNote" class="guide-notice" role="note">{{ identityNote }}</p>
      <div class="guide-controls">
        <label>核对月份 <input v-model="period" type="month" aria-label="核对月份" /></label>
        <button type="button" @click="refreshKey++" :disabled="loading || !canRead">{{ loading ? '正在读取…' : '重新读取账本数据' }}</button>
      </div>
    </header>

    <div class="guide-layout">
      <nav class="guide-nav" aria-label="选择办税事项">
        <button v-for="(item, index) in taxGuides" :key="item.id" type="button"
          :data-topic="item.id" :aria-pressed="selected === item.id" @click="selected = item.id">
          <span class="guide-number">0{{ index + 1 }}</span>
          <span><strong>{{ item.title }}</strong><small>{{ item.short }}</small></span>
        </button>
        <a class="official-entry" href="https://sichuan.chinatax.gov.cn/" target="_blank" rel="noopener noreferrer">四川税务官网 ↗</a>
        <p class="nav-help">从官方入口进入办税平台；页面不符时，按事项名称搜索，查看平台帮助或咨询主管税务机关。</p>
      </nav>

      <article class="guide-body" :aria-label="guide.title">
        <header>
          <h2>{{ guide.title }}</h2>
          <p class="platform">办理平台：{{ guide.platform }}</p>
          <p>{{ guide.scope }}</p>
        </header>
        <section id="guide-context" class="ledger-context" aria-label="当前账本核对数据" aria-live="polite" :aria-busy="loading">
          <h3>先看这套账，下一步做什么</h3>
          <p v-if="!canRead">请先在左侧选择要核对的账本。</p>
          <p v-else-if="loading">正在读取 {{ period }} 的账本数据，暂不显示上一期间结果…</p>
          <div v-else-if="loadError" role="alert"><p>{{ loadError }}</p><button type="button" @click="refreshKey++">重试读取</button></div>
          <template v-else-if="context">
            <p>{{ context.scope }}</p>
            <dl class="context-metrics"><div v-for="metric in context.metrics" :key="metric.label"><dt>{{ metric.label }}</dt><dd>{{ metric.value }}</dd></div></dl>
            <p class="next-action"><strong>下一步：</strong>{{ context.next }}</p>
            <p class="section-note">{{ context.note }}</p>
            <div v-if="context.records.length" class="context-records"><h4>{{ context.recordLabel }}</h4><p v-for="row in context.records" :key="row.id"><strong>{{ row.title }}</strong><br />{{ row.detail }}</p></div>
          </template>
          <div class="guide-links"><RouterLink v-for="link in contextLinks" :key="link.label" :to="link.to" @click="rememberPosition">{{ link.label }} →</RouterLink></div>
        </section>
        <section v-if="canRead" class="tax-stages" aria-label="办税进度">
          <h3>本期办到哪一步</h3>
          <div v-for="stage in stages" :key="stage.key" class="stage-row" :data-stage="stage.key">
            <span class="stage-name">{{ stage.name }}</span>
            <span class="stage-state" :class="stage.tone">{{ stage.state }}</span>
            <span class="stage-next">{{ stage.next }}</span>
            <el-button link type="primary" size="small" @click="openBasis(stage)">查看依据</el-button>
          </div>
        </section>
        <aside class="guide-notice" role="note">
          <strong>四川当前菜单待核实</strong>
          <p>下列步骤依据公开官方资料整理，尚未登录四川企业账户实测。其他地区旧版资料仅供流程参考，以当前平台和企业实际认定为准。</p>
        </aside>

        <section id="guide-prepare" class="guide-section">
          <h3>一、准备资料</h3>
          <ul><li v-for="item in guide.prepare" :key="item">{{ item }}</li></ul>
          <p class="section-note">上方数据直接读取系统已有报表和业务记录；资料是否齐全、税务处理是否适用，仍需结合原始凭据核实。</p>
        </section>

        <section id="guide-operation" class="guide-section">
          <h3>二、到税务平台操作</h3>
          <p class="guide-path">{{ guide.path }}</p>
          <ol class="operation-steps">
            <li v-for="step in guide.steps" :key="step.title"><h4>{{ step.title }}</h4><p>{{ step.text }}</p></li>
          </ol>
        </section>

        <section id="guide-evidence" class="guide-section">
          <h3>三、核对并留存结果</h3>
          <ul><li v-for="item in guide.evidence" :key="item">{{ item }}</li></ul>
          <p class="section-note">本页不登记“已申报”状态。请在官方平台核实结果并下载资料，系统内记录与官方办理结果分别核对。</p>
        </section>

        <section id="guide-questions" class="guide-section">
          <h3>遇到问题</h3>
          <details v-for="item in guide.questions" :key="item.q"><summary>{{ item.q }}</summary><p>{{ item.a }}</p></details>
        </section>

        <footer id="guide-sources" class="guide-section sources">
          <h3>官方依据与资料版本</h3>
          <p>公开资料查阅：{{ guideReviewedOn }}。此日期不代表四川界面已实测，也不代表已核实此后全部政策变化。</p>
          <div v-for="key in guide.sources" :key="key" class="source-row">
            <a :href="taxGuideSources[key].url" target="_blank" rel="noopener noreferrer">{{ taxGuideSources[key].title }} ↗</a>
            <p>{{ taxGuideSources[key].publisher }} · {{ taxGuideSources[key].region }} · 发布 {{ taxGuideSources[key].published }}</p>
            <p>{{ taxGuideSources[key].limit }}</p>
          </div>
        </footer>
      </article>
    </div>
  </section>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useAccountStore } from '../stores/account'
import { taxGuides, taxGuideSources, guideReviewedOn } from '../constants/taxGuides'
import { loadTaxGuideContext, previousGuideMonth, validGuidePeriod, guideTopics } from '../utils/taxGuideContext'
import { chainItemText, chainTone } from '../utils/reportStatus'
import { getBusinessTodos } from '../api/businessTodos'
import { monthClosePreview } from '../api/finance'
import { listReportVersions } from '../api/reportVersions'
import { getPaymentDifferences } from '../api/taxDeclaration'
import { today, periodRange } from '../utils/date'

// 期末处理页透传的聚焦期间（待办直达 ?period= 带入）；引导页自身切换月份仍写 guidePeriod query
const props = defineProps({ focusPeriod: { type: String, default: '' } })

const accountStore = useAccountStore()
const route = useRoute()
const router = useRouter()
const fallbackPeriod = previousGuideMonth()
const period = computed({
  get: () => validGuidePeriod(route.query.guidePeriod) ? route.query.guidePeriod
    : validGuidePeriod(props.focusPeriod) ? props.focusPeriod : fallbackPeriod,
  set: value => { if (validGuidePeriod(value)) router.replace({ query: { ...route.query, guidePeriod: value } }) }
})
const selected = computed({
  get: () => guideTopics.includes(route.query.guideTopic) ? route.query.guideTopic : 'input',
  set: value => router.replace({ query: { ...route.query, guideTopic: value, guidePeriod: period.value } })
})
const guide = computed(() => taxGuides.find(item => item.id === selected.value))
// E.7：增值税月报与累计利润表的读取不依赖纳税人身份，身份只决定顶部说明，不决定能不能读
const canRead = computed(() => !!accountStore.currentAccountId)
const taxpayerType = computed(() => accountStore.currentAccount.taxpayer_type || 'unverified')
const identityNote = computed(() => ({
  general: '',
  small_scale: '当前是小规模纳税人账本：进项抵扣类指引不适用，增值税按征收率申报；下方数据仍按本账本实际记录读取。',
  unverified: '账本身份未确认：指引按通用流程展示，请先核实纳税人身份再据以办理。',
}[taxpayerType.value] || ''))
const context = ref(null)
const loading = ref(false)
const loadError = ref('')
const refreshKey = ref(0)
watch([() => accountStore.currentAccountId, canRead, period, selected, refreshKey, () => route.query.tab], async (_, __, onCleanup) => {
  let stale = false
  onCleanup(() => { stale = true })
  context.value = null
  loadError.value = ''
  loading.value = false
  if (!canRead.value || (route.query.tab && route.query.tab !== 'guide')) return
  loading.value = true
  try {
    const result = await loadTaxGuideContext(selected.value, period.value)
    if (!stale) context.value = result
  } catch (error) {
    console.error('办税引导上下文读取失败', error)
    if (!stale) loadError.value = '账本数据读取失败或尚不完整；请重新读取，或到原业务页面检查。此时不能判定为零或已核对通过。'
  } finally {
    if (!stale) loading.value = false
  }
}, { immediate: true })

const contextLinks = computed(() => guide.value.links.map(link => {
  const url = new URL(link.to, 'http://internal')
  const query = Object.fromEntries(url.searchParams)
  Object.assign(query, { guidePeriod: period.value, guideTopic: selected.value })
  if (url.pathname === '/invoices') {
    query.year = period.value.slice(0, 4)
    query.quarter = String(Math.ceil(Number(period.value.slice(5)) / 3))
    if (selected.value === 'input') query.direction = 'in'
  }
  if (url.pathname === '/funds/transactions') query.tab = 'payment'
  if (url.pathname === '/period-end-tax') query.report = selected.value === 'income' ? 'income-tax' : 'vat'
  return { label: url.pathname === '/invoices' ? '查看所在季度发票明细' : link.label, to: { path: url.pathname, query } }
}))

// T3.3 四段进度：判定在后端服务（月结预检、报表版本状态链、缴款差异视图），前端只把
// 接口字段映射成文字与颜色。任一段取不到数显示「取数失败/待核实」，空清单不当作已完成。
const stageData = ref(null)
const stageFailed = ref([])
// 装载器提为命名函数：响应键护栏（tests/unit/test_api_response_keys.py）以
// 文件#命名作用域#被调函数 做调用点身份，匿名箭头落 <module> 不是合法基线身份
const loadStageTodos = () => getBusinessTodos(today())
const loadStagePreview = () => monthClosePreview(period.value)
const loadStageVersions = () => listReportVersions()
const loadStagePaydiff = () => getPaymentDifferences()
const STAGE_SOURCES = [
  ['todos', loadStageTodos],
  ['preview', loadStagePreview],
  ['versions', loadStageVersions],
  ['paydiff', loadStagePaydiff],
]
watch([() => accountStore.currentAccountId, canRead, period, refreshKey, () => route.query.tab], async (_, __, onCleanup) => {
  let stale = false
  onCleanup(() => { stale = true })
  stageData.value = null
  stageFailed.value = []
  if (!canRead.value || (route.query.tab && route.query.tab !== 'guide')) return
  const results = await Promise.allSettled(STAGE_SOURCES.map(([, load]) => load()))
  if (stale) return
  stageData.value = Object.fromEntries(STAGE_SOURCES.map(([key], index) =>
    [key, results[index].status === 'fulfilled' ? results[index].value : null]))
  stageFailed.value = STAGE_SOURCES.map(([key], index) => results[index].status === 'fulfilled' ? null : key)
    .filter(Boolean)
  results.forEach((result, index) => {
    if (result.status === 'rejected') console.error('办税进度来源读取失败', STAGE_SOURCES[index][0], result.reason)
  })
}, { immediate: true })

const sourceFailed = keys => keys.some(key => stageFailed.value.includes(key))
const periodVersion = computed(() => {
  const items = stageData.value?.versions?.items
  if (!Array.isArray(items)) return null
  const { start, end } = periodRange(period.value)
  // 版本按 id 倒序返回，取期间与当前月份相交的第一个版本作为最新依据
  return items.find(row => row.period_start <= end && row.period_end >= start) || null
})
const chainItemOf = key => (periodVersion.value?.status_chain || []).find(item => item.key === key) || null

const preparedStage = computed(() => {
  if (sourceFailed(['todos', 'preview'])) return { state: '取数失败', tone: 'danger', next: '稍后重试读取，或到收件箱与期末处理页手动核对资料；取数失败不能当作资料已整理。' }
  const todos = stageData.value?.todos
  const preview = stageData.value?.preview
  if (!todos || !preview) return { state: '正在读取…', tone: 'info', next: '' }
  const parts = []
  if (Number(todos.active_count) > 0) parts.push(`业务待办 ${todos.active_count} 项`)
  if (Array.isArray(preview.blockers) && preview.blockers.length) parts.push(`月结预检阻断 ${preview.blockers.length} 项`)
  if (!parts.length) return { state: '待核实', tone: 'info', next: '接口没有待办与阻断记录；资料是否齐备须对照原始凭据核实，空清单不当作已整理。' }
  return { state: parts.join('，'), tone: 'warning', next: '先到收件箱处理待办、到期末处理页消除阻断，再进入申报环节。' }
})
const exportedStage = computed(() => {
  if (sourceFailed(['versions'])) return { state: '取数失败', tone: 'danger', next: '稍后重试读取，或到报表填报页直接核对版本与导出文件；取数失败不能当作已导出。' }
  if (!stageData.value) return { state: '正在读取…', tone: 'info', next: '' }
  const item = chainItemOf('exported')
  if (!item) return { state: '待核实', tone: 'info', next: '本期没有已保存的报表版本，或状态链缺导出段；先到报表填报页保存并导出本期报表。' }
  return {
    state: chainItemText(item),
    tone: chainTone(item),
    next: item.state === 'exported' ? '导出文件是办税留存的依据；到报表填报页可再次下载核对。' : '到报表填报页保存版本并导出文件，导出后才算留档。',
  }
})
const receiptStage = computed(() => {
  if (sourceFailed(['versions'])) return { state: '取数失败', tone: 'danger', next: '稍后重试读取，或到报表填报页直接核对申报凭据与回执；取数失败不能当作已登记。' }
  if (!stageData.value) return { state: '正在读取…', tone: 'info', next: '' }
  const item = chainItemOf('submitted')
  if (!item) return { state: '待核实', tone: 'info', next: '本期没有已保存的报表版本；申报凭据以版本记录为依据，先到报表填报页保存版本并登记凭据。' }
  return {
    state: chainItemText(item),
    tone: chainTone(item),
    next: '申报凭据与回执在报表填报页登记；登记不等于平台受理，以官方平台结果为准。',
  }
})
const paymentStage = computed(() => {
  if (sourceFailed(['paydiff'])) return { state: '取数失败', tone: 'danger', next: '稍后重试读取，或到缴款差异区块直接核对三口径；取数失败不能当作已缴款。' }
  if (!stageData.value) return { state: '正在读取…', tone: 'info', next: '' }
  const rows = stageData.value.paydiff?.rows
  if (!Array.isArray(rows)) return { state: '待核实', tone: 'info', next: '缴款差异接口未返回差异行；先确认本期是否已有申报快照与缴款登记。' }
  const matched = rows.filter(row => row.period === period.value)
  if (!matched.length) return { state: '待核实', tone: 'info', next: '该属期没有差异行：先核对是否已有申报快照与缴款登记，缺记录不当作已缴清。' }
  return {
    state: matched.map(row => `${row.tax_type_label}${row.status_label}`).join('；'),
    tone: matched.some(row => row.status !== 'matched') ? 'warning' : 'success',
    next: '金额与来源日期到缴款差异区块核对；有差额先查原因，不自动补税、退税或抵减。',
  }
})
const stages = computed(() => [
  { key: 'prepared', name: '资料已整理', ...preparedStage.value, to: '/intake' },
  { key: 'exported', name: '报表已导出', ...exportedStage.value, to: '/report-filling' },
  { key: 'receipt', name: '报送凭据', ...receiptStage.value, to: '/report-filling' },
  { key: 'payment', name: '缴款核对', ...paymentStage.value, to: '/tax-payment-register', focusQuery: { period: period.value } },
])
function openBasis(stage) {
  // 查看依据跳转带引导上下文：guidePeriod/guideTopic 供返回横幅用，from 标记来源；
  // 缴款段另带 period 让缴款登记页聚焦当前属期
  rememberPosition()
  router.push({ path: stage.to, query: { guidePeriod: period.value, guideTopic: selected.value, from: 'guide', ...stage.focusQuery } })
}

// T3.4 返回位置记忆：只记视口内第一个模块 id，不记滚动像素（像素在不同窗口高度下无意义）。
// 恢复只在同一事项下进行；期间与事项仍走 query（guidePeriod/guideTopic），不重复造轮子。
const RESTORE_KEY = 'tax-guide-position'
const guideModules = ['guide-context', 'guide-prepare', 'guide-operation', 'guide-evidence', 'guide-questions', 'guide-sources']
function rememberPosition() {
  const visible = guideModules.find(id => document.getElementById(id)?.getBoundingClientRect().top > -80)
  sessionStorage.setItem(RESTORE_KEY, JSON.stringify({ topic: selected.value, moduleId: visible || null }))
}
function scrollToModule(id) {
  const el = document.getElementById(id)
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
onMounted(() => {
  let saved = null
  try { saved = JSON.parse(sessionStorage.getItem(RESTORE_KEY) || 'null') } catch { saved = null }
  if (saved && saved.topic === selected.value && saved.moduleId) scrollToModule(saved.moduleId)
})
</script>

<style scoped>
.tax-guide { color: var(--text-regular); font-size: 14px; line-height: 1.75; }
.guide-intro { padding: 8px 0 24px; border-bottom: 1px solid var(--border-light); }
.guide-eyebrow { font-size: 13px; }
.guide-intro h1 { font-size: 22px; color: var(--text-primary); margin: 6px 0 8px; }
.guide-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 16px; margin-top: 18px; }
.guide-controls input, .guide-controls button, .ledger-context button { font: inherit; color: var(--text-regular); border: 1px solid var(--border-color); border-radius: var(--radius-sm); background: var(--bg-card); padding: 7px 12px; }
.guide-controls button, .ledger-context button { cursor: pointer; }
.guide-controls button:disabled { cursor: default; opacity: .6; }
.ledger-context { margin-top: 20px; padding: 18px 0; border-top: 2px solid var(--primary); border-bottom: 1px solid var(--border-color); }
.ledger-context h3 { font-size: 16px; margin-bottom: 6px; color: var(--text-primary); }
.context-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin: 18px 0; }
.context-metrics dd { font-size: 20px; font-weight: 600; color: var(--text-primary); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.next-action { margin: 12px 0; }
.context-records { margin-top: 18px; }
.context-records p { padding: 10px 0; border-bottom: 1px solid var(--border-light); }
.tax-stages { margin-top: 20px; padding: 18px 0; border-top: 2px solid var(--primary); border-bottom: 1px solid var(--border-color); }
.tax-stages h3 { font-size: 16px; margin-bottom: 6px; color: var(--text-primary); }
.stage-row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 16px; padding: 10px 0; border-bottom: 1px solid var(--border-light); }
.stage-row:last-child { border-bottom: none; }
.stage-name { flex: 0 0 6em; font-weight: 600; color: var(--text-primary); }
.stage-state { font-weight: 600; }
.stage-state.success { color: var(--el-color-success); }
.stage-state.warning { color: var(--el-color-warning-dark-2); }
.stage-state.danger { color: var(--el-color-danger); }
.stage-state.info { color: var(--text-regular); }
.stage-next { flex: 1 1 260px; min-width: 0; font-size: 13px; color: var(--text-regular); }
.guide-layout { display: grid; grid-template-columns: 230px minmax(0, 1fr); gap: 32px; padding-top: 24px; }
.guide-nav button { display: flex; width: 100%; text-align: left; align-items: baseline; gap: 12px; padding: 14px 12px; margin-bottom: 6px; border: 1px solid transparent; border-radius: var(--radius-sm); background: transparent; color: var(--text-regular); cursor: pointer; font: inherit; }
.guide-nav button[aria-pressed="true"] { background: var(--primary-light); border-color: var(--primary); color: var(--text-primary); }
.guide-nav button:hover { background: var(--bg-hover); }
.guide-nav button:focus-visible, a:focus-visible, summary:focus-visible { outline: 2px solid var(--primary); outline-offset: 3px; }
.guide-nav small { display: block; margin-top: 4px; font-size: 12px; }
.guide-number { font-variant-numeric: tabular-nums; font-size: 12px; }
.official-entry { display: inline-block; margin: 20px 12px 8px; }
.nav-help { padding: 0 12px; font-size: 12px; }
.guide-body { max-width: 850px; min-width: 0; }
.guide-body h2 { font-size: 20px; color: var(--text-primary); }
.platform { margin: 5px 0 10px; font-weight: 600; }
.guide-notice { margin-top: 18px; padding: 12px 16px; border-left: 3px solid var(--primary); background: var(--primary-lighter); color: var(--text-regular); }
.guide-section { padding: 22px 0; border-bottom: 1px solid var(--border-light); }
.guide-section h3 { font-size: 16px; color: var(--text-primary); margin-bottom: 12px; }
.guide-section ul { padding-left: 22px; }
.guide-section li + li { margin-top: 8px; }
.guide-links { display: flex; gap: 12px 20px; flex-wrap: wrap; margin: 16px 0 10px; }
a { color: var(--primary-dark); text-decoration: underline; text-underline-offset: 3px; overflow-wrap: anywhere; }
.section-note, .sources { font-size: 13px; }
.guide-path { background: var(--bg-page); padding: 12px 16px; border-radius: var(--radius-sm); margin-bottom: 20px; }
.operation-steps { padding-left: 24px; }
.operation-steps li { padding-left: 6px; margin-bottom: 18px; }
.operation-steps h4 { color: var(--text-primary); font-size: 14px; margin-bottom: 4px; }
details { border-top: 1px solid var(--border-light); padding: 12px 0; }
summary { cursor: pointer; font-weight: 600; }
details p { padding-top: 8px; }
.source-row { margin-top: 16px; }
.source-row a { font-weight: 600; }
@media (max-width: 850px) {
  .guide-layout { grid-template-columns: minmax(0, 1fr); gap: 20px; }
  .guide-nav { display: flex; flex-wrap: wrap; gap: 6px; }
  .guide-nav button { width: calc(50% - 3px); margin: 0; }
  .nav-help { flex-basis: 100%; }
}
@media (max-width: 480px) {
  .guide-nav button { width: 100%; }
  .guide-intro h1 { font-size: 20px; }
}
</style>
