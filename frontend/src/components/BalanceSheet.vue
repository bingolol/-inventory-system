<template>
  <div>
    <FlowGuidance title="先查截至日，再核资产与负债权益">
      带下划线的金额可以打开逐笔来源；标「待确认」不是零，也不是已经查清。
    </FlowGuidance>
    <div class="bs-top">
      <el-date-picker v-model="reportDate" type="date" placeholder="选择日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" @change="loadBalanceSheet" style="width:160px" />
      <el-button type="primary" @click="loadBalanceSheet" :loading="loading">查询</el-button>
    </div>
    <el-alert v-if="gaps.length" data-testid="balance-sheet-gaps" type="warning" show-icon :closable="false" style="margin-bottom:16px;">
      <template #title>报表存在未入账业务，以下金额待确认</template>
      <div v-for="gap in gaps" :key="gap.code" class="bs-gap-line">{{ gap.message }}；{{ gap.next_action }}</div>
    </el-alert>
    <div v-if="d" class="bs-body">
      <div class="bs-title">
        <span class="bs-title-text">资产负债表</span>
        <span class="bs-title-date">截至 {{ formatDate(reading.date) }}</span>
      </div>
      <div class="bs-cols">
        <div class="bs-col">
          <div class="bs-col-header">资 产</div>
          <div class="bs-table">
            <template v-for="row in LEFT_ROWS" :key="row.key || row.label">
              <div v-if="row.kind === 'header'" class="bs-row bs-main" :style="row.gap ? 'margin-top:8px;' : ''"><span>{{ row.label }}</span><span></span></div>
              <div v-else-if="row.kind === 'total'" class="bs-row bs-total"><span>{{ row.label }}</span><span>{{ formatMoney(d[row.key]) }}</span></div>
              <div v-else-if="row.kind === 'grand'" class="bs-row bs-grand-total"><span>{{ row.label }}</span><span>{{ formatMoney(d[row.key]) }}</span></div>
              <template v-else>
                <button v-if="hasDrill(row.key)" type="button" class="bs-row bs-row-btn"
                  :aria-expanded="openRow === row.key ? 'true' : 'false'"
                  :aria-label="`展开 ${row.label} 的组成项`"
                  @click="toggleRow(row.key)">
                  <span>{{ row.label }}</span><span class="bs-val">{{ valueText(row.key) }}</span>
                </button>
                <div v-else class="bs-row"><span>{{ row.label }}</span><span class="bs-val">{{ valueText(row.key) }}</span></div>
                <ReportFieldDrill v-if="openRow === row.key" :field-label="row.label" :contributions="contribs[row.key] || []" />
              </template>
            </template>
          </div>
        </div>
        <div class="bs-col">
          <div class="bs-col-header">负债和所有者权益</div>
          <div class="bs-table">
            <template v-for="row in RIGHT_ROWS" :key="row.key || row.label">
              <div v-if="row.kind === 'header'" class="bs-row bs-main" :style="row.gap ? 'margin-top:8px;' : ''"><span>{{ row.label }}</span><span></span></div>
              <div v-else-if="row.kind === 'total'" class="bs-row bs-total"><span>{{ row.label }}</span><span>{{ formatMoney(d[row.key]) }}</span></div>
              <div v-else-if="row.kind === 'grand'" class="bs-row bs-grand-total"><span>{{ row.label }}</span><span>{{ formatMoney(d[row.key]) }}</span></div>
              <template v-else>
                <button v-if="hasDrill(row.key)" type="button" class="bs-row bs-row-btn"
                  :aria-expanded="openRow === row.key ? 'true' : 'false'"
                  :aria-label="`展开 ${row.label} 的组成项`"
                  @click="toggleRow(row.key)">
                  <span>{{ row.label }}</span><span class="bs-val">{{ valueText(row.key) }}</span>
                </button>
                <div v-else class="bs-row"><span>{{ row.label }}</span><span class="bs-val">{{ valueText(row.key) }}</span></div>
                <ReportFieldDrill v-if="openRow === row.key" :field-label="row.label" :contributions="contribs[row.key] || []" />
              </template>
            </template>
          </div>
        </div>
      </div>
      <el-alert :title="d.balanced ? '✓ 资产负债表等式成立（仅同源复算一致，不代表账务无误）' : '⚠ 资产负债表不平衡'"
                :type="d.balanced ? 'success' : 'error'" show-icon :closable="false" style="margin-top:16px;" />
      <el-alert v-if="checksError" data-testid="reconciliation-checks-error" type="warning" show-icon :closable="false" style="margin-top:12px;">
        <template #title>核对结果读取失败：{{ checksError }}；不能当作核对通过</template>
      </el-alert>
      <ReconciliationChecks v-else :summary="reconciliation" @refresh="loadBalanceSheet" />
    </div>
    <el-alert v-else-if="sheetResource.status.value === 'error'" data-testid="balance-sheet-error"
              type="error" show-icon :closable="false" style="margin-top:16px;">
      <template #title>资产负债表读取失败：{{ sheetResource.errorMessage.value }}</template>
      <el-button size="small" @click="loadBalanceSheet">重新读取</el-button>
    </el-alert>
    <div v-else-if="sheetResource.status.value === 'loading'" style="padding:40px 0;text-align:center;color:var(--text-placeholder);">取数中…</div>
    <div v-else style="padding:40px 0;"><el-empty description="暂无数据，请先设置期初余额并录入业务数据" /></div>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { ref, computed, watch } from 'vue'
import financeApi from '../api/finance'
import { formatMoney, formatDate } from '../utils/format'
import { normalizeTraceReadings } from '../utils/reportTrace'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { DecodeError, RESOURCE_SUCCESS } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { today } from '../utils/date'
import ReportFieldDrill from './ReportFieldDrill.vue'
import ReconciliationChecks from './ReconciliationChecks.vue'

// 行次与标签的唯一清单：明细行可下钻，合计/总计与表头行不可下钻（合计是派生数，
// 组成项与明细行重复，不在这里再造一遍）。
const LEFT_ROWS = [
  { kind: 'header', label: '流动资产：' },
  { key: 'monetary_funds', label: '货币资金' },
  { key: 'ending_bank', label: '其中：银行存款' },
  { key: 'accounts_receivable', label: '应收账款' },
  { key: 'prepayments', label: '预付账款' },
  { key: 'inventory', label: '存货' },
  { kind: 'total', key: 'total_current_assets', label: '流动资产合计' },
  { kind: 'header', label: '非流动资产：', gap: true },
  { key: 'fixed_assets_original', label: '固定资产原值' },
  { key: 'accumulated_depreciation', label: '减：累计折旧' },
  { key: 'fixed_assets_net', label: '固定资产净值' },
  { key: 'intangible_assets_original', label: '无形资产原值' },
  { key: 'accumulated_amortization', label: '减：累计摊销' },
  { key: 'intangible_assets_net', label: '无形资产净值' },
  { kind: 'total', key: 'total_non_current_assets', label: '非流动资产合计' },
  { kind: 'grand', key: 'total_assets', label: '资产总计' },
]
const RIGHT_ROWS = [
  { kind: 'header', label: '流动负债：' },
  { key: 'accounts_payable', label: '应付账款' },
  { key: 'other_payable', label: '其他应付款' },
  { key: 'tax_payable', label: '应交税费' },
  { kind: 'total', key: 'total_current_liabilities', label: '流动负债合计' },
  { kind: 'header', label: '非流动负债：', gap: true },
  { key: 'long_term_borrowings', label: '长期借款' },
  { kind: 'total', key: 'total_non_current_liabilities', label: '非流动负债合计' },
  { kind: 'total', key: 'total_liabilities', label: '负债合计' },
  { kind: 'header', label: '所有者权益：', gap: true },
  { key: 'paid_in_capital', label: '实收资本' },
  { key: 'retained_earnings', label: '未分配利润' },
  { key: 'period_profit', label: '本期利润' },
  { kind: 'total', key: 'total_equity', label: '所有者权益合计' },
  { kind: 'grand', key: 'total_liabilities_and_equity', label: '负债和所有者权益总计' },
]

const props = defineProps({ date: { type: String, default: () => today() } })
const accountStore = useAccountStore()
const openRow = ref('')
const reportDate = ref(props.date)

// 资产负债表：读取走取数资源。原先失败时 d=null、模板落到「暂无数据，请先设置期初余额」
// ——把读取失败说成了「没有数据」，正是本票要根治的形态。
const sheetResource = httpReadResource({
  request: async () => {
    const date = reportDate.value
    return { raw: await financeApi.getBalanceSheet(date, { trace: true }), date }
  },
  // trace 模式的响应是「行键 → 标量 或 { value, contributions }」的扁平对象，
  // 不是包一层 values/contributions。这里只校验「是非空对象」，
  // 逐键归一再交给 normalizeTraceReadings（它认得两种形态）。
  decode: ({ raw, date }) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw) || !Object.keys(raw).length) {
      throw new DecodeError('资产负债表响应不是非空对象')
    }
    return { ...normalizeTraceReadings(raw), gaps: raw._gaps, date }
  },
  key: () => `${accountStore.currentAccountId}|${reportDate.value}`,
  label: '资产负债表',
})
// 核对结果：与月结预览、助手同一份（四行分项，只读，不改报表原值）
const checksResource = httpReadResource({
  request: async () => {
    const date = reportDate.value
    return { raw: await financeApi.getReconciliationSummary(date), date }
  },
  decode: ({ raw, date }) => {
    if (!raw || typeof raw !== 'object' || !Array.isArray(raw.checks)) {
      throw new DecodeError('核对结果响应缺少 checks')
    }
    return { raw, date }
  },
  key: () => `${accountStore.currentAccountId}|${reportDate.value}`,
  label: '核对结果',
})
const reconciliation = computed(() =>
  checksResource.status.value === RESOURCE_SUCCESS ? checksResource.data.value.raw : null)
const checksError = computed(() =>
  checksResource.status.value === 'error' ? checksResource.errorMessage.value : '')
const loading = computed(() => sheetResource.status.value === 'loading')
const reading = computed(() => sheetResource.status.value === RESOURCE_SUCCESS ? sheetResource.data.value : null)
const d = computed(() => reading.value?.values)
const contribs = computed(() => reading.value?.contributions || {})
const gaps = computed(() => Array.isArray(reading.value?.gaps) ? reading.value.gaps : [])
const gapFields = computed(() =>
  new Set(gaps.value.flatMap(gap => gap.fields || [])))
const valueText = key => gapFields.value.has(key) ? '待确认' : formatMoney(d.value[key])

watch(() => props.date, (v) => { reportDate.value = v; loadBalanceSheet() })

const loadBalanceSheet = async () => {
  openRow.value = ''
  await Promise.all([sheetResource.reload(), checksResource.reload()])
  if (sheetResource.status.value === 'error') {
    handleError(sheetResource.error.value, { defaultMsg: '加载资产负债表失败，请检查期初余额是否已设置' })
  }
}

const hasDrill = key => (contribs.value[key] || []).length > 0
const toggleRow = key => { openRow.value = openRow.value === key ? '' : key }

useAccountAwareData(loadBalanceSheet)
</script>

<style scoped>
.bs-top { display: flex; gap: 8px; margin-bottom: 16px; }
.bs-body { animation: bf 0.3s ease; }
@keyframes bf { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
.bs-title { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--border-lighter); }
.bs-title-text { font-size: 18px; font-weight: 700; color: var(--text-primary); }
.bs-title-date { font-size: 13px; color: var(--text-secondary); }
.bs-cols { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.bs-col-header { font-size: 14px; font-weight: 700; color: var(--primary); padding: 8px 0; margin-bottom: 4px; border-bottom: 2px solid var(--primary-light); }
.bs-table { display: flex; flex-direction: column; }
.bs-row { display: flex; justify-content: space-between; padding: 6px 0; font-size: 13px; color: var(--text-regular); border-bottom: 1px solid var(--border-lighter); }
.bs-main { font-weight: 700; color: var(--text-primary); font-size: 14px; border-bottom: none; }
.bs-val { font-family: 'Consolas', 'Monaco', monospace; }
.bs-total { font-weight: 700; color: var(--primary); font-size: 14px; border-bottom: 2px solid var(--primary-light); padding: 8px 0; }
.bs-grand-total { font-weight: 800; color: var(--text-primary); font-size: 16px; border-bottom: none; padding: 10px 0; border-top: 2px solid var(--text-primary); margin-top: 4px; }
.bs-row-btn {
  width: 100%; background: none; border: none; font: inherit; text-align: left;
  cursor: pointer; border-radius: 0;
}
.bs-row-btn .bs-val { text-decoration: underline dotted; text-underline-offset: 3px; }
.bs-row-btn:hover .bs-val, .bs-row-btn:focus-visible .bs-val { text-decoration: underline; }
.bs-row-btn:focus-visible { outline: 2px solid var(--primary); outline-offset: 1px; }
.bs-gap-line { font-size: 13px; line-height: 1.8; }
/* 高缩放桌面：明细在表内横滚，不让双栏的最小宽度撑动整个应用。 */
@media (min-width: 761px) and (max-width: 1023px) and (hover: hover) and (pointer: fine) {
  .bs-cols {
    grid-template-columns: minmax(0, 1fr);
  }

  .bs-col,
  .bs-table {
    min-inline-size: 0;
  }

  .bs-col :deep(.rfd-panel),
  .bs-col :deep(.rfd-table) {
    min-inline-size: 0;
    max-inline-size: 100%;
  }

  .bs-col :deep(.rfd-table .el-scrollbar__bar.is-horizontal) {
    opacity: 1;
  }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) and (prefers-reduced-motion: reduce) {
  .bs-body {
    animation: none;
  }
}
</style>
