<template>
  <div>
    <p v-if="desktopVisuals" class="page-action-hint is-query-hint">先确定起止日期。带下划线的金额可以展开，查看单据和凭证来源。</p>
    <div class="is-top">
      <el-date-picker v-model="s" type="date" placeholder="开始日期" aria-label="利润表开始日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" @change="load" style="width:150px" />
      <span style="color:var(--text-secondary);">至</span>
      <el-date-picker v-model="e" type="date" placeholder="结束日期" aria-label="利润表结束日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" @change="load" style="width:150px" />
      <el-button type="primary" @click="load" :loading="loading">查询</el-button>
    </div>

    <div v-if="d" class="is-body">
      <div class="is-hero">
        <div>
          <div class="is-hero-title">利润表</div>
          <div class="is-hero-period">{{ formatDate(reading.start) }} ~ {{ formatDate(reading.end) }}</div>
        </div>
        <div class="is-hero-result">
          <div class="is-hero-label">净利润</div>
          <div class="is-hero-value" :style="{ color: d.net_profit >= 0 ? 'var(--success)' : 'var(--danger)' }">{{ formatMoney(d.net_profit) }}</div>
        </div>
      </div>

      <div class="is-cards">
        <div class="is-card">
          <div class="is-card-header c-primary">营业收入</div>
          <button v-if="hasDrill('revenue')" type="button" class="is-card-value is-amount-btn c-primary"
            :aria-expanded="openRow === 'revenue' ? 'true' : 'false'" aria-label="展开 营业收入 的组成项"
            @click="toggleRow('revenue')">{{ formatMoney(d.revenue) }}</button>
          <div v-else class="is-card-value c-primary">{{ formatMoney(d.revenue) }}</div>
          <div class="is-card-formula">总账 6001/6051 不含税净发生额 · 区间为所选起止日期</div>
          <ReportFieldDrill v-if="!desktopVisuals && openRow === 'revenue'" field-label="营业收入" :contributions="contribs.revenue || []" />
        </div>

        <div class="is-card">
          <div class="is-card-header c-warning">营业成本</div>
          <button v-if="hasDrill('cost_of_goods_sold')" type="button" class="is-card-value is-amount-btn c-warning"
            :aria-expanded="openRow === 'cost_of_goods_sold' ? 'true' : 'false'" aria-label="展开 营业成本 的组成项"
            @click="toggleRow('cost_of_goods_sold')">{{ formatMoney(d.cost_of_goods_sold) }}</button>
          <div v-else class="is-card-value c-warning">{{ formatMoney(d.cost_of_goods_sold) }}</div>
          <div class="is-card-formula">已售商品的成本合计</div>
          <ReportFieldDrill v-if="!desktopVisuals && openRow === 'cost_of_goods_sold'" field-label="营业成本" :contributions="contribs.cost_of_goods_sold || []" />
        </div>

        <div class="is-card is-card-hl">
          <div class="is-card-header">毛利润</div>
          <div class="is-card-value">{{ formatMoney(d.gross_profit) }}</div>
          <div class="is-card-formula">营业收入 − 营业成本 = 毛利润</div>
        </div>
      </div>

      <ReportFieldDrill v-if="desktopVisuals && topDrill" class="is-top-drill"
        :field-label="topDrill" :contributions="contribs[openRow]" />

      <div class="is-breakdown">
        <div class="is-breakdown-title">费用明细</div>
        <div class="is-breakdown-cols">
          <template v-for="item in EXPENSE_ITEMS" :key="item.key">
            <div class="is-bd-cell">
              <button v-if="hasDrill(item.key)" type="button" class="is-bd-item is-bd-btn"
                :aria-expanded="openRow === item.key ? 'true' : 'false'"
                :aria-label="`展开 ${item.label} 的组成项`"
                @click="toggleRow(item.key)">
                <span class="is-bd-label">{{ item.label }}</span><span class="is-bd-value">{{ formatMoney(d[item.key]) }}</span>
              </button>
              <div v-else class="is-bd-item">
                <span class="is-bd-label">{{ item.label }}</span><span class="is-bd-value">{{ formatMoney(d[item.key]) }}</span>
              </div>
              <ReportFieldDrill v-if="openRow === item.key" :field-label="item.label" :contributions="contribs[item.key] || []" />
            </div>
          </template>
          <div class="is-bd-item is-bd-total"><span class="is-bd-label">费用合计</span><span class="is-bd-value">{{ formatMoney(d.total_operating_expenses) }}</span></div>
        </div>
      </div>

      <div class="is-formula-chain">
        <div class="is-fc-step">
          <div class="is-fc-expr">毛利润 − 费用合计 = 营业利润</div>
          <div class="is-fc-num">{{ formatMoney(d.gross_profit) }} − {{ formatMoney(d.total_operating_expenses) }} = <strong>{{ formatMoney(d.operating_profit) }}</strong></div>
        </div>
        <div class="is-fc-step" v-if="d.non_operating_income || d.non_operating_expense">
          <div class="is-fc-expr">营业利润 + 营业外收入 − 营业外支出 = 利润总额</div>
          <div class="is-fc-num">
            {{ formatMoney(d.operating_profit) }} +
            <button v-if="hasDrill('non_operating_income')" type="button" class="is-fc-amount"
              :aria-expanded="openRow === 'non_operating_income' ? 'true' : 'false'" aria-label="展开 营业外收入 的组成项"
              @click="toggleRow('non_operating_income')">{{ formatMoney(d.non_operating_income) }}</button>
            <span v-else>{{ formatMoney(d.non_operating_income) }}</span>
            −
            <button v-if="hasDrill('non_operating_expense')" type="button" class="is-fc-amount"
              :aria-expanded="openRow === 'non_operating_expense' ? 'true' : 'false'" aria-label="展开 营业外支出 的组成项"
              @click="toggleRow('non_operating_expense')">{{ formatMoney(d.non_operating_expense) }}</button>
            <span v-else>{{ formatMoney(d.non_operating_expense) }}</span>
            = <strong>{{ formatMoney(d.gross_profit_total) }}</strong>
          </div>
          <ReportFieldDrill v-if="openRow === 'non_operating_income'" field-label="营业外收入" :contributions="contribs.non_operating_income || []" />
          <ReportFieldDrill v-if="openRow === 'non_operating_expense'" field-label="营业外支出" :contributions="contribs.non_operating_expense || []" />
        </div>
        <div class="is-fc-step">
          <div class="is-fc-expr">利润总额 − 所得税费用 = 净利润</div>
          <div class="is-fc-num">
            {{ formatMoney(d.gross_profit_total) }} −
            <button v-if="hasDrill('income_tax_expense')" type="button" class="is-fc-amount"
              :aria-expanded="openRow === 'income_tax_expense' ? 'true' : 'false'" aria-label="展开 所得税费用 的组成项"
              @click="toggleRow('income_tax_expense')">{{ formatMoney(d.income_tax_expense) }}</button>
            <span v-else>{{ formatMoney(d.income_tax_expense) }}</span>
            = <strong>{{ formatMoney(d.net_profit) }}</strong>
          </div>
          <ReportFieldDrill v-if="openRow === 'income_tax_expense'" field-label="所得税费用" :contributions="contribs.income_tax_expense || []" />
        </div>
      </div>
    </div>
    <el-alert v-else-if="sheetResource.status.value === 'error'" data-testid="income-statement-error"
              type="error" show-icon :closable="false" style="margin-top:16px;">
      <template #title>利润表读取失败：{{ sheetResource.errorMessage.value }}</template>
      <el-button size="small" @click="load">重新读取</el-button>
    </el-alert>
    <div v-else-if="sheetResource.status.value === 'loading'" style="padding:40px 0;text-align:center;color:var(--text-placeholder);">取数中…</div>
    <div v-else style="padding:40px 0;"><el-empty description="暂无数据，请先录入业务数据" /></div>
  </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import financeApi from '../api/finance'
import { formatMoney, formatDate } from '../utils/format'
import { normalizeTraceReadings } from '../utils/reportTrace'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { DecodeError } from '../composables/readResource'
import { handleError } from '../utils/errorHandler'
import { yearStart, today } from '../utils/date'
import ReportFieldDrill from './ReportFieldDrill.vue'

const EXPENSE_ITEMS = [
  { key: 'selling_expenses', label: '销售费用' },
  { key: 'administrative_expenses', label: '管理费用' },
  { key: 'financial_expenses', label: '财务费用' },
]

const props = defineProps({
  startDate: { type: String, default: () => yearStart() },
  endDate: { type: String, default: () => today() }
})
const desktopVisuals = useDesktopVisuals()
const accountStore = useAccountStore()
const openRow = ref('')
const s = ref(props.startDate)
const e = ref(props.endDate)

watch(() => [props.startDate, props.endDate], ([ns, ne]) => { s.value = ns; e.value = ne; load() })
// 利润表：读取走取数资源。原先失败时 d=null、模板落到「暂无数据，请先录入业务数据」
// ——把读取失败说成了「没有数据」，正是本票要根治的形态。
const sheetResource = httpReadResource({
  request: async () => {
    const start = s.value, end = e.value
    const raw = await financeApi.getIncomeStatement(start, end, { trace: true })
    return { raw, start, end }
  },
  // trace 响应是「行键 → 标量 或 { value, contributions }」的扁平对象
  decode: ({ raw, start, end }) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw) || !Object.keys(raw).length) {
      throw new DecodeError('利润表响应不是非空对象')
    }
    return { ...normalizeTraceReadings(raw), start, end }
  },
  key: () => `${accountStore.currentAccountId}|${s.value}~${e.value}`,
  label: '利润表',
})
const loading = computed(() => sheetResource.status.value === 'loading')
const reading = computed(() => sheetResource.data.value)
const d = computed(() => reading.value?.values)
const contribs = computed(() => reading.value?.contributions || {})
const topDrill = computed(() => ({ revenue: '营业收入', cost_of_goods_sold: '营业成本' })[openRow.value])

const load = async () => {
  openRow.value = ''
  await sheetResource.reload()
  if (sheetResource.status.value === 'error') {
    handleError(sheetResource.error.value, { defaultMsg: '加载利润表失败，请检查所选起止日期与总账数据' })
  }
}
const hasDrill = key => (contribs.value[key] || []).length > 0
const toggleRow = key => { openRow.value = openRow.value === key ? '' : key }
useAccountAwareData(load)
</script>

<style scoped>
.is-top { display: flex; align-items: center; gap: 8px; margin-bottom: 16px; }
.is-body { animation: if2 0.3s ease; }
@keyframes if2 { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }

.is-hero {
  background: linear-gradient(135deg, #1a1a2e, #16213e);
  border-radius: 14px; padding: 20px 24px; color: var(--bg-card);
  display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 20px;
}
.is-hero-title { font-size: 20px; font-weight: 700; }
.is-hero-period { font-size: 13px; color: rgba(255,255,255,0.4); margin-top: 4px; }
.is-hero-result { text-align: right; }
.is-hero-label { font-size: 12px; color: rgba(255,255,255,0.4); display: block; margin-bottom: 2px; }
.is-hero-value { font-size: 28px; font-weight: 800; letter-spacing: -1px; }

/* 暗色桌面用纸面文字色，期间与净利润名称和金额都能核对。 */
@media (prefers-color-scheme: dark) and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .is-hero {
    background: var(--bg-elevated);
    color: var(--text-primary);
    border: 1px solid var(--border-color);
    border-inline-start: var(--spacing-1) solid var(--action-fill);
    border-radius: var(--radius-md);
  }

  .is-hero-period, .is-hero-label { color: var(--text-secondary); }
}

.is-cards { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 16px; }
.is-card { background: var(--bg-elevated); border: 1px solid var(--border-lighter); border-radius: 12px; padding: 16px; }
.is-card-hl { background: var(--primary-light); border-color: var(--border-light); }
.is-card-header { font-size: 13px; font-weight: 600; color: var(--text-primary); margin-bottom: 6px; }
.is-card-value { font-size: 22px; font-weight: 700; margin-bottom: 6px; font-family: 'Consolas', 'Monaco', monospace; }
.is-card-formula { font-size: 12px; color: var(--text-secondary); }
.is-amount-btn {
  display: block; width: 100%; text-align: left; background: none; border: none;
  padding: 0; cursor: pointer; font: inherit; font-size: 22px; font-weight: 700;
  margin-bottom: 6px; font-family: 'Consolas', 'Monaco', monospace;
  text-decoration: underline dotted; text-underline-offset: 4px;
}
.is-amount-btn:hover, .is-amount-btn:focus-visible { text-decoration: underline; }
.is-amount-btn:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; border-radius: 4px; }

.is-breakdown { margin-bottom: 16px; }
.is-breakdown-title { font-size: 14px; font-weight: 600; color: var(--text-primary); margin-bottom: 8px; }
.is-breakdown-cols { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
.is-bd-item {
  background: var(--bg-elevated); border: 1px solid var(--border-lighter); border-radius: 8px;
  padding: 10px 12px; display: flex; flex-direction: column; gap: 4px;
}
.is-bd-label { font-size: 12px; color: var(--text-secondary); }
.is-bd-value { font-size: 16px; font-weight: 700; color: var(--danger); font-family: 'Consolas', 'Monaco', monospace; }
.is-bd-total { background: var(--danger-light); border-color: #fce4e4; }
.is-bd-total .is-bd-value { font-size: 18px; }
.is-bd-cell { display: flex; flex-direction: column; }
.is-bd-btn { font: inherit; text-align: left; cursor: pointer; }
.is-bd-btn .is-bd-value { text-decoration: underline dotted; text-underline-offset: 3px; }
.is-bd-btn:hover .is-bd-value, .is-bd-btn:focus-visible .is-bd-value { text-decoration: underline; }
.is-bd-btn:focus-visible { outline: 2px solid var(--primary); outline-offset: 1px; }

.is-formula-chain { display: flex; flex-direction: column; gap: 8px; }
.is-fc-step {
  background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 10px;
  padding: 14px 16px; box-shadow: 0 1px 4px rgba(0,0,0,0.02);
}
.is-fc-expr { font-size: 13px; color: var(--text-secondary); margin-bottom: 4px; font-family: 'Consolas', 'Monaco', monospace; }
.is-fc-num { font-size: 15px; color: var(--text-regular); font-family: 'Consolas', 'Monaco', monospace; }
.is-fc-num strong { color: var(--primary); font-size: 17px; }
.is-fc-amount {
  background: none; border: none; padding: 0; font: inherit; cursor: pointer;
  text-decoration: underline dotted; text-underline-offset: 3px;
}
.is-fc-amount:hover, .is-fc-amount:focus-visible { text-decoration: underline; }
.is-fc-amount:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; border-radius: 2px; }
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .is-query-hint { margin-bottom: var(--spacing-3); }
  .is-body {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 3fr);
    gap: var(--spacing-3);
    animation: none;
  }
  .is-hero, .is-card {
    background: var(--bg-card);
    color: var(--text-primary);
    border: 1px solid var(--border-light);
    border-radius: var(--radius-md);
  }
  .is-hero {
    flex-direction: column-reverse;
    justify-content: space-between;
    gap: var(--spacing-1);
    padding: var(--spacing-3);
    margin: 0;
  }
  .is-hero:where(*) { border-inline-start: var(--spacing-1) solid var(--action-fill); }
  .is-hero-title { font-size: 13px; }
  .is-hero-period, .is-hero-label { color: var(--text-secondary); }
  .is-hero-result { text-align: start; }
  .is-hero-value, .is-card-value { font-variant-numeric: tabular-nums; }
  .is-cards { margin-bottom: 0; gap: var(--spacing-2); }
  .is-card { padding: var(--spacing-3); }
  .is-card-hl { background: var(--bg-elevated); }
  .is-top-drill, .is-breakdown, .is-formula-chain { grid-column: 1 / -1; }
  .is-breakdown { margin-bottom: 0; }
  .is-fc-step { box-shadow: none; }
}
@media (min-width: 761px) and (max-width: 1000px) and (hover: hover) and (pointer: fine) {
  .is-body { grid-template-columns: minmax(0, 1fr); }
  .is-hero { flex-direction: row; }
}
</style>
