<template>
  <div v-loading="loading">
    <div class="vat-top">
      <span v-if="taxReport" class="vat-taxpayer" :class="taxReport.taxpayer_type === 'small_scale' ? 'small' : 'general'">
        {{ taxReport.taxpayer_type === 'small_scale' ? '小规模纳税人' : '一般纳税人' }}
      </span>
      <el-radio-group v-model="reportType" @change="onReportTypeChange" size="small">
        <el-radio-button value="quarterly">按季度</el-radio-button>
        <el-radio-button value="monthly">按月份</el-radio-button>
      </el-radio-group>
    </div>

    <FilterBar v-if="reportType === 'quarterly'" hint="按季度查建议值与本季发票；实际申报看对应申报记录。" @search="getTaxReport" @reset="resetFilters">
      <el-select v-model="quarterYear" placeholder="年份" style="width:120px">
        <el-option v-for="year in years" :key="year" :label="year" :value="year" />
      </el-select>
      <el-select v-model="quarterText" placeholder="季度" style="width:120px">
        <el-option v-for="q in vatQuarters" :key="q" :label="quarterLabel(q)" :value="String(q)" />
      </el-select>
    </FilterBar>
    <FilterBar v-else hint="选择月份后查询；结果上写的是实际已经读取的期间。" @search="getMonthlyTaxReport" @reset="resetFilters">
      <el-select v-model="monthYear" placeholder="年份" style="width:120px">
        <el-option v-for="year in years" :key="year" :label="year" :value="year" />
      </el-select>
      <el-select v-model="month" placeholder="月份" style="width:120px">
        <el-option v-for="m in months" :key="m" :label="m + '月'" :value="m" />
      </el-select>
    </FilterBar>

    <div v-if="taxReport" class="vat-report">
      <div class="vat-report-title">
        <span>增值税报表</span>
        <span class="vat-period">已查询：{{ taxReport.period_start }} ~ {{ taxReport.period_end }}</span>
      </div>

      <p v-if="taxReport.tax_payable_basis" class="vat-period">{{ taxReport.tax_payable_basis }}</p>
      <el-table :data="tableData" style="width:100%" :show-header="false">
        <el-table-column prop="item" label="项目" min-width="300">
          <template #default="scope">
            <span :class="['vat-item', {
              'vat-header': scope.row.isHeader,
              'vat-total': scope.row.isTotal,
              'vat-indent': scope.row.indent
            }]">
              <span v-if="scope.row.isHeader" class="vat-bullet">▸</span>
              {{ scope.row.item }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="value" label="金额" min-width="200" align="right">
          <template #default="scope">
            <span :class="['vat-amount', { 'vat-amount-total': scope.row.isTotal }]">
              {{ scope.row.isHeader ? scope.row.value : formatMoney(scope.row.value) }}
            </span>
          </template>
        </el-table-column>
      </el-table>

      <div class="vat-invoice-summary">
        <div class="vat-inv-title">涉及发票（后端按属期全部发票聚合）</div>
        <div class="vat-inv-row">
          <div class="vat-inv-card">
            <span class="vat-inv-label">销项发票</span>
            <span class="vat-inv-count">{{ countText(invoiceStats.outCount) }} 张</span>
            <span class="vat-inv-amount">不含税 {{ moneyText(invoiceStats.outAmount) }}</span>
          </div>
          <div class="vat-inv-card">
            <span class="vat-inv-label">进项发票</span>
            <span class="vat-inv-count">{{ countText(invoiceStats.inCount) }} 张</span>
            <span class="vat-inv-amount">不含税 {{ moneyText(invoiceStats.inAmount) }}</span>
          </div>
          <div class="vat-inv-card vat-inv-link" @click="goToInvoices">
            <span class="vat-inv-label">查看全部发票 →</span>
            <span class="vat-inv-count">共 {{ countText(invoiceStats.total) }} 张</span>
          </div>
        </div>
      </div>
    </div>

    <el-alert v-else-if="reportResource.status.value === 'error'" data-testid="vat-report-error"
              type="error" :closable="false" show-icon style="margin-top:16px;">
      <template #title>增值税报表读取失败：{{ reportResource.errorMessage.value }}</template>
      <el-button size="small" @click="fetchData">重新读取</el-button>
    </el-alert>
    <el-empty v-else-if="!loading" description="请选择年份和季度后点击查询" />
  </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { validGuidePeriod } from '../utils/taxGuideContext'
import invoicesApi from '../api/invoices'
import { fromTaxReport } from '../api/invoices'
import { formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useReportYears } from '../composables/useReportYears'
import { httpReadResource } from '../composables/readAdapters'
import { DecodeError } from '../composables/readResource'
import { handleError } from '../utils/errorHandler'
import { currentYear, currentMonth } from '../utils/date'
import FilterBar from './FilterBar.vue'

const router = useRouter()
const route = useRoute()
const guidePeriod = validGuidePeriod(route.query.guidePeriod) ? route.query.guidePeriod : null

const reportType = ref(guidePeriod ? 'monthly' : 'quarterly')
// D-06/SS-D06：年份与月份/季度共用账本身份基线，越界值在读取时即被收紧，
// 页面不再需要自己判断「什么时候该收紧」。
const {
  years, year: quarterYear, quarter, quarters: vatQuarters, ready: quarterReady, reset: resetQuarter,
} = useReportYears(2)
const {
  year: monthYear, month, months, ready: monthReady, reset: resetMonth,
} = useReportYears(2, {
  year: guidePeriod ? Number(guidePeriod.slice(0, 4)) : currentYear(),
  month: Number((guidePeriod || currentMonth()).split('-')[1]),
})
const quarterLabel = (q) => `第${{ 1: '一', 2: '二', 3: '三', 4: '四' }[q]}季度`
// 季度下拉的选项值是字符串（沿用既有契约），写回时由属期选择器收紧
const quarterText = computed({
  get: () => String(quarter.value),
  set: (value) => { quarter.value = Number(value) },
})
const tableData = computed(() => {
  if (!taxReport.value) return []
  const r = taxReport.value
  if (r.taxpayer_type === 'small_scale') {
    return [
      { item: '一、计税依据', value: '', isHeader: true },
      { item: '应征增值税不含税销售额', value: r.output_total, indent: true },
      { item: '二、税款计算', value: '', isHeader: true },
      { item: '销项税额', value: r.output_tax, indent: true },
      { item: '进项税额', value: r.input_tax, indent: true },
      { item: '应纳税额合计', value: r.tax_payable, isTotal: true },
    ]
  }
  return [
    { item: '销项税额', value: r.output_tax },
    { item: '进项税额', value: r.input_tax },
    { item: '应纳税额合计', value: r.tax_payable, isTotal: true },
  ]
})

// #180：「涉及发票」卡片只显示后端 invoice_summary 聚合结果
// （out/in 张数与不含税合计，与 invoice_list 同一批数据、销项与申报表 output_total 同口径）；
// 前端不得再对 invoice_list filter+reduce
const invoiceStats = computed(() => {
  const s = taxReport.value?.invoice_summary
  return {
    outCount: s ? s.out_count : null,
    inCount: s ? s.in_count : null,
    total: s ? s.out_count + s.in_count : null,
    outAmount: s ? s.out_amount_without_tax : null,
    inAmount: s ? s.in_amount_without_tax : null,
  }
})

function moneyText(value) {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  return Number.isNaN(numeric) ? '—' : formatMoney(numeric)
}

function countText(value) {
  return value === null || value === undefined ? '—' : value
}

const goToInvoices = () => router.push('/invoices')

// 增值税报表（季度/月度）：读取走取数资源，失败与「还没查询」严格分开。
// 请求键含报表类型与属期：切换季度/月度或换年份季度时，旧请求的迟到返回不覆盖新状态。
const reportResource = httpReadResource({
  request: () => (
    reportType.value === 'quarterly'
      ? invoicesApi.getTaxReport(quarterYear.value, quarter.value)
      : invoicesApi.getTaxReportMonthly(monthYear.value, month.value)
  ).then(fromTaxReport),
  decode: (raw) => {
    // 税种身份与应纳税额是页面渲染的前提；缺键说明响应契约漂移，显式失败
    if (!('taxpayer_type' in raw)) {
      throw new DecodeError('增值税报表响应缺少字段 taxpayer_type')
    }
    return raw
  },
  key: () => (
    reportType.value === 'quarterly'
      ? `q|${quarterYear.value}-${quarter.value}`
      : `m|${monthYear.value}-${month.value}`
  ),
  label: '增值税报表',
})
const taxReport = computed(() => (reportResource.status.value === 'success' ? reportResource.data.value : null))
const loading = computed(() => reportResource.status.value === 'loading')

const getTaxReport = async () => {
  await reportResource.reload()
  if (reportResource.status.value === 'error') {
    handleError(reportResource.error.value, { defaultMsg: '获取税务报表失败，请检查所选季度是否有发票数据' })
  }
}

const getMonthlyTaxReport = async () => {
  await reportResource.reload()
  if (reportResource.status.value === 'error') {
    handleError(reportResource.error.value, { defaultMsg: '获取月度税务报表失败，请检查所选月份是否有发票数据' })
  }
}

const onReportTypeChange = () => {
  reportResource.invalidate()
  if (reportType.value === 'quarterly') getTaxReport(); else getMonthlyTaxReport()
}

const fetchData = () => {
  if (reportType.value === 'quarterly') getTaxReport(); else getMonthlyTaxReport()
}

const resetFilters = () => {
  resetQuarter()
  resetMonth()
  fetchData()
}

watch(() => route.query.guidePeriod, value => {
  if (!validGuidePeriod(value)) return
  monthYear.value = Number(value.slice(0, 4))
  month.value = Number(value.slice(5))
  reportType.value = 'monthly'
  fetchData()
})
useAccountAwareData(async () => {
  await Promise.all([quarterReady(), monthReady()])
  fetchData()
})
</script>

<style scoped>
.vat-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 16px;
}
.vat-taxpayer {
  padding: 4px 14px;
  border-radius: 9999px;
  font-size: 13px;
  font-weight: 600;
}
.vat-taxpayer.small { background: var(--primary-light); color: var(--primary); }
.vat-taxpayer.general { background: var(--danger-light); color: var(--danger); }

.vat-report {
  animation: vatFade 0.3s ease;
}
@keyframes vatFade {
  from { opacity: 0; transform: translateY(6px); }
  to { opacity: 1; transform: translateY(0); }
}
.vat-report-title {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 16px;
  font-weight: 700;
  color: var(--text-primary);
  margin: 16px 0;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-lighter);
}
.vat-period {
  font-size: 13px;
  font-weight: 400;
  color: var(--text-secondary);
}

.vat-item {
  font-size: 14px;
  color: var(--text-regular);
  padding: 4px 0;
  display: flex;
  align-items: center;
  gap: 6px;
}
.vat-header {
  font-weight: 700;
  color: var(--text-primary);
  font-size: 15px;
}
.vat-total {
  font-weight: 800;
  color: var(--primary);
  font-size: 17px;
  background: var(--primary-light);
  margin: 4px -12px;
  padding: 6px 12px;
  border-radius: 8px;
}
.vat-indent {
  padding-left: 24px;
  color: var(--text-secondary);
}
.vat-bullet {
  color: var(--primary);
  font-size: 12px;
}
.vat-amount {
  font-family: 'Consolas', 'Monaco', monospace;
  font-size: 14px;
  color: var(--text-regular);
}
.vat-amount-total {
  font-weight: 800;
  font-size: 17px;
  color: var(--primary);
  background: var(--primary-light);
  padding: 2px 10px;
  border-radius: 6px;
  display: inline-block;
}

.vat-invoice-summary {
  margin-top: 24px;
  padding-top: 20px;
  border-top: 1px solid var(--border-lighter);
}
.vat-inv-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 12px;
}
.vat-inv-row {
  display: flex;
  gap: 12px;
}
.vat-inv-card {
  flex: 1;
  background: var(--bg-elevated);
  border: 1px solid var(--border-lighter);
  border-radius: 12px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.vat-inv-link {
  cursor: pointer;
  background: linear-gradient(135deg, var(--primary-light), var(--primary-light));
  border-color: var(--border-light);
  justify-content: center;
  align-items: center;
  text-align: center;
}
.vat-inv-link:hover {
  border-color: var(--primary);
}
.vat-inv-label {
  font-size: 12px;
  color: var(--text-secondary);
  font-weight: 500;
}
.vat-inv-count {
  font-size: 18px;
  font-weight: 700;
  color: var(--text-primary);
}
.vat-inv-amount {
  font-size: 13px;
  color: var(--text-regular);
}
.vat-inv-link .vat-inv-label {
  color: var(--primary);
  font-weight: 600;
  font-size: 13px;
}
</style>
