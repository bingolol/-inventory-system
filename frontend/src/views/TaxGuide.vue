<template>
  <section class="tax-guide" aria-label="办税引导">
    <header class="guide-intro">
      <p class="guide-eyebrow">当前账本：{{ accountStore.currentAccount.name || '尚未选择' }} · 四川公司办税参考</p>
      <h1>从这套账的数据，走到下一步操作</h1>
      <p>先检查资料，再到对应税务平台办理，最后核对结果。本页不会代替税务平台提交申报。</p>
      <p v-if="otherTaxpayer" class="guide-notice" role="note">当前账本不是已确认的一般纳税人；本页一般纳税人指引不直接适用，请先核实账本设置。</p>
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
        <section class="ledger-context" aria-label="当前账本核对数据" aria-live="polite" :aria-busy="loading">
          <h3>先看这套账，下一步做什么</h3>
          <p v-if="!canRead">先选择并确认一般纳税人账本，才能读取核对数据。</p>
          <p v-else-if="loading">正在读取 {{ period }} 的账本数据，暂不显示上一期间结果…</p>
          <div v-else-if="loadError" role="alert"><p>{{ loadError }}</p><button type="button" @click="refreshKey++">重试读取</button></div>
          <template v-else-if="context">
            <p>{{ context.scope }}</p>
            <dl class="context-metrics"><div v-for="metric in context.metrics" :key="metric.label"><dt>{{ metric.label }}</dt><dd>{{ metric.value }}</dd></div></dl>
            <p class="next-action"><strong>下一步：</strong>{{ context.next }}</p>
            <p class="section-note">{{ context.note }}</p>
            <div v-if="context.records.length" class="context-records"><h4>{{ context.recordLabel }}</h4><p v-for="row in context.records" :key="row.id"><strong>{{ row.title }}</strong><br />{{ row.detail }}</p></div>
          </template>
          <div class="guide-links"><RouterLink v-for="link in contextLinks" :key="link.label" :to="link.to">{{ link.label }} →</RouterLink></div>
        </section>
        <aside class="guide-notice" role="note">
          <strong>四川当前菜单待核实</strong>
          <p>下列步骤依据公开官方资料整理，尚未登录四川企业账户实测。其他地区旧版资料仅供流程参考，以当前平台和企业实际认定为准。</p>
        </aside>

        <section class="guide-section">
          <h3>一、准备资料</h3>
          <ul><li v-for="item in guide.prepare" :key="item">{{ item }}</li></ul>
          <p class="section-note">上方数据直接读取系统已有报表和业务记录；资料是否齐全、税务处理是否适用，仍需结合原始凭据核实。</p>
        </section>

        <section class="guide-section">
          <h3>二、到税务平台操作</h3>
          <p class="guide-path">{{ guide.path }}</p>
          <ol class="operation-steps">
            <li v-for="step in guide.steps" :key="step.title"><h4>{{ step.title }}</h4><p>{{ step.text }}</p></li>
          </ol>
        </section>

        <section class="guide-section">
          <h3>三、核对并留存结果</h3>
          <ul><li v-for="item in guide.evidence" :key="item">{{ item }}</li></ul>
          <p class="section-note">本页不登记“已申报”状态。请在官方平台核实结果并下载资料，系统内记录与官方办理结果分别核对。</p>
        </section>

        <section class="guide-section">
          <h3>遇到问题</h3>
          <details v-for="item in guide.questions" :key="item.q"><summary>{{ item.q }}</summary><p>{{ item.a }}</p></details>
        </section>

        <footer class="guide-section sources">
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
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useAccountStore } from '../stores/account'
import { taxGuides, taxGuideSources, guideReviewedOn } from '../constants/taxGuides'
import { loadTaxGuideContext, previousGuideMonth, validGuidePeriod, guideTopics } from '../utils/taxGuideContext'

const accountStore = useAccountStore()
const route = useRoute()
const router = useRouter()
const fallbackPeriod = previousGuideMonth()
const period = computed({
  get: () => validGuidePeriod(route.query.guidePeriod) ? route.query.guidePeriod : fallbackPeriod,
  set: value => { if (validGuidePeriod(value)) router.replace({ query: { ...route.query, guidePeriod: value } }) }
})
const selected = computed({
  get: () => guideTopics.includes(route.query.guideTopic) ? route.query.guideTopic : 'input',
  set: value => router.replace({ query: { ...route.query, guideTopic: value, guidePeriod: period.value } })
})
const guide = computed(() => taxGuides.find(item => item.id === selected.value))
const canRead = computed(() => !!accountStore.currentAccountId && accountStore.currentAccount.taxpayer_type === 'general')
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
const otherTaxpayer = computed(() => {
  const type = accountStore.currentAccount.taxpayer_type
  return type && type !== 'general'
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
