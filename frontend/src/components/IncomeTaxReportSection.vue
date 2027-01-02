<template>
  <div v-loading="loading">
    <FilterBar hint="先按季度查估算，再核对资质与实际报送材料；这里不是缴款凭据。" @search="getReport" @reset="resetFilters">
      <el-select v-model="year" placeholder="年份" style="width:120px">
        <el-option v-for="y in years" :key="y" :label="y" :value="y" />
      </el-select>
      <el-select v-model="quarter" placeholder="季度" style="width:120px">
        <el-option v-for="q in quarters" :key="q"
          :label="['第一季度','第二季度','第三季度','第四季度'][q - 1]" :value="q" />
      </el-select>
    </FilterBar>

    <div v-if="r" class="it-page">
      <div class="it-hero">
        <div class="it-hero-top">
          <div class="it-hero-title">企业所得税</div>
          <span class="it-period">已查询 {{ r.queryYear }} 年第 {{ r.queryQuarter }} 季度</span>
        </div>
        <div class="it-hero-main">
          <div class="it-hero-number">
            <span class="it-hero-label">系统估算企业所得税</span>
            <span class="it-hero-value">{{ formatMoney(r.tax_amount) }}</span>
          </div>
          <div class="it-hero-rate">
            <span>税率</span>
            <strong>{{ (Number(r.tax_rate) * 100).toFixed(1) }}%</strong>
          </div>
        </div>
      </div>

      <!-- GT-D10：利润在门槛内但两项法定条件未采集时，只说明"待核、不可据此过账"，不写死税率 -->
      <el-alert
        v-if="r.small_micro_unconfirmed"
        type="warning" :closable="false" show-icon class="it-unconfirmed"
      >
        <template #title>{{ r.reduction_item || '小微资格待核：测算结果为参考值，不可据此过账' }}</template>
        <el-button type="primary" link @click="openAccountSettings">去账本设置补录从业人数 / 资产总额</el-button>
      </el-alert>

      <div class="it-waterfall">
        <div class="it-step it-step-positive">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">营业收入</span>
            <span class="it-step-value">+ {{ formatMoney(r.total_revenue) }}</span>
          </div>
        </div>
        <div class="it-step it-step-negative">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">营业成本</span>
            <span class="it-step-value">- {{ formatMoney(r.total_cost) }}</span>
          </div>
        </div>
        <div class="it-step it-step-inter">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">毛利润</span>
            <span class="it-step-value">{{ formatMoney(r.gross_profit) }}</span>
          </div>
        </div>
        <div class="it-step it-step-negative">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">减：账面费用（扣除条件待核实）</span>
            <span class="it-step-value">- {{ formatMoney(r.operating_expenses) }}</span>
          </div>
        </div>
        <div class="it-step it-step-final">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">简化估算所得额</span>
            <span class="it-step-value">{{ formatMoney(r.taxable_income) }}</span>
          </div>
        </div>
        <div class="it-step it-step-result">
          <div class="it-step-line"></div>
          <div class="it-step-body">
            <span class="it-step-label">系统估算企业所得税</span>
            <span class="it-step-value">{{ formatMoney(r.tax_amount) }}</span>
          </div>
        </div>
      </div>

      <el-radio-group v-model="declarationKind" class="it-declaration-period">
        <el-radio-button value="quarter">本季度实际申报</el-radio-button>
        <el-radio-button value="annual">该年度实际申报</el-radio-button>
      </el-radio-group>
      <IncomeTaxDeclarationPanel :key="declarationPeriod" :period="declarationPeriod" />
      <div class="it-note">本页为所选季度的账面简化估算，未做纳税调整，不能直接作为累计预缴申报数。累计数据请在办税引导或利润表核对。</div>
    </div>

    <el-alert v-else-if="reportResource.status.value === 'error'" data-testid="income-tax-report-error"
              type="error" :closable="false" show-icon style="margin-top:16px;">
      <template #title>所得税报表读取失败：{{ reportResource.errorMessage.value }}</template>
      <el-button size="small" @click="getReport">重新读取</el-button>
    </el-alert>
    <el-empty v-else-if="!loading" description="选择年份和季度后点击查询" />
  </div>
</template>

<script setup>
import { computed, watch,ref } from 'vue'
import { useRoute } from 'vue-router'
import { validGuidePeriod } from '../utils/taxGuideContext'
import invoicesApi, { fromIncomeTaxReport } from '../api/invoices'
import { formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useReportYears } from '../composables/useReportYears'
import { httpReadResource } from '../composables/readAdapters'
import { readIncomeTaxEstimate } from '../utils/taxReadFacts'
import { handleError } from '../utils/errorHandler'
import { currentYear, currentQuarter } from '../utils/date'
import FilterBar from './FilterBar.vue'
import IncomeTaxDeclarationPanel from './IncomeTaxDeclarationPanel.vue'
import { useAccountStore } from '../stores/account'

const accountStore = useAccountStore()
const openAccountSettings = () => accountStore.requestAccountSettings()

const route = useRoute()
const guidePeriod = validGuidePeriod(route.query.guidePeriod) ? route.query.guidePeriod : null
// D-06/SS-D06：年份与季度共用账本身份基线，越界值在读取时即被收紧
const { years, year, quarter, quarters, ready, reset } = useReportYears(0, {
  year: guidePeriod ? Number(guidePeriod.slice(0, 4)) : currentYear(),
  quarter: guidePeriod ? Math.ceil(Number(guidePeriod.slice(5)) / 3) : currentQuarter(),
})
// 所得税季度估算报表：读取走取数资源，失败与「还没查询」严格分开。
// 核对服务返回的真实账套、所属期和完整金额后才可展示；缺字段不折成零。
const reportResource = httpReadResource({
  request: async (scope) => {
    const queryYear=year.value,queryQuarter=quarter.value
    return await invoicesApi.getIncomeTaxReport(queryYear,queryQuarter,scope)
  },
  decode: (raw) => {
    const actual=readIncomeTaxEstimate(raw,year.value,quarter.value,accountStore.currentAccountId)
    return {...fromIncomeTaxReport(actual),queryYear:actual.year,queryQuarter:actual.quarter}
  },
  key: () => `${year.value}-${quarter.value}`,
  label: '所得税报表',
})
const r = computed(() => (reportResource.status.value === 'success' ? reportResource.data.value : null))
const declarationKind=ref('quarter')
const declarationPeriod=computed(()=>r.value?(declarationKind.value==='annual'?String(r.value.queryYear):r.value.queryYear+'-Q'+r.value.queryQuarter):'')
const loading = computed(() => reportResource.status.value === 'loading')

const resetFilters = () => {
  reset()
  getReport()
}

const getReport = async () => {
  await reportResource.reload()
  if (reportResource.status.value === 'error') {
    handleError(reportResource.error.value, { defaultMsg: '获取所得税报表失败，请检查所选季度是否有收入数据' })
  }
}

watch(() => route.query.guidePeriod, value => {
  if (!validGuidePeriod(value)) return
  year.value = Number(value.slice(0, 4))
  quarter.value = Math.ceil(Number(value.slice(5)) / 3)
  getReport()
})
useAccountAwareData(async () => {
  await ready()
  getReport()
})
</script>

<style scoped>
.it-page { animation: itFade 0.3s ease; margin-top: 16px; }
.it-unconfirmed { margin-top: 16px; }
@keyframes itFade { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }

.it-hero {
  background: linear-gradient(135deg, #1a1a2e, #16213e);
  border-radius: 16px;
  padding: 24px 28px;
  color: var(--bg-card);
}
.it-hero-top {
  display: flex; justify-content: space-between; align-items: center;
  margin-bottom: 20px;
}
.it-hero-title { font-size: 18px; font-weight: 700; }
.it-period { font-size: 13px; padding: 4px 14px; background: rgba(255,255,255,0.1); border-radius: 9999px; }
.it-hero-main { display: flex; align-items: flex-end; gap: 24px; }
.it-hero-number { flex: 1; }
.it-hero-label { font-size: 13px; color: rgba(255,255,255,0.5); display: block; margin-bottom: 4px; }
.it-hero-value { font-size: 36px; font-weight: 700; letter-spacing: -1px; }
.it-hero-rate { font-size: 13px; color: rgba(255,255,255,0.5); padding: 8px 16px; background: rgba(255,255,255,0.06); border-radius: 10px; display: flex; flex-direction: column; align-items: center; gap: 4px; }
.it-hero-rate strong { font-size: 20px; color: var(--bg-card); }

.it-waterfall {
  margin-top: 20px;
  background: var(--bg-card);
  border-radius: 16px;
  border: 1px solid var(--border-lighter);
  padding: 8px 0;
  box-shadow: 0 2px 12px rgba(0,0,0,0.04);
}
.it-step {
  display: flex;
  align-items: stretch;
  padding: 0;
}
.it-step-line {
  width: 4px;
  flex-shrink: 0;
  margin: 0 20px;
  border-radius: 2px;
}
.it-step-positive .it-step-line { background: var(--success); }
.it-step-negative .it-step-line { background: var(--danger); }
.it-step-inter .it-step-line { background: var(--warning); }
.it-step-final .it-step-line { background: var(--primary); }
.it-step-result .it-step-line { background: linear-gradient(180deg, var(--primary), #6366f1); }

.it-step-body {
  flex: 1;
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 14px 20px 14px 0;
  border-bottom: 1px solid var(--border-lighter);
  font-size: 15px;
}
.it-step:last-child .it-step-body { border-bottom: none; }
.it-step-label { color: var(--text-regular); }
.it-step-value { font-weight: 700; font-family: 'Consolas', 'Monaco', monospace; }
.it-step-positive .it-step-value { color: var(--success); }
.it-step-negative .it-step-value { color: var(--danger); }
.it-step-final .it-step-value { color: var(--primary); font-size: 16px; }
.it-step-result .it-step-value { color: var(--bg-card); font-size: 18px; }
.it-step-result .it-step-body { background: linear-gradient(135deg, var(--primary), #6366f1); border-radius: 10px; margin: 4px 4px 4px 0; padding: 16px 20px; }
.it-step-result .it-step-label { color: rgba(255,255,255,0.7); }

.it-note {
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
  margin-top: 16px;
}
</style>
