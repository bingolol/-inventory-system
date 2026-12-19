<template>
  <el-card shadow="never">
    <template #header><div class="card-header"><span class="page-title">期末税务</span></div></template>
    <FlowGuidance data-testid="tax-stages-next" title="先确认要查什么，再走相应步骤">
      看当期测算用税务报表；核对申报与缴款用缴款差异；需要关账先看期末处理的预检。它们不是同一个动作。
    </FlowGuidance>
    <el-tabs v-model="activeTab">
      <el-tab-pane label="办税引导" name="guide" lazy><TaxGuide :focus-period="focusPeriod" /></el-tab-pane>
      <el-tab-pane label="税务报表" name="tax" lazy><TaxReport /></el-tab-pane>
      <el-tab-pane label="附加税申报" name="surcharge" lazy><SurchargeDeclaration /></el-tab-pane>
      <el-tab-pane label="缴款差异" name="paydiff" lazy>
        <TaxPaymentDifferenceBlock :period="focusPeriod" :tax="focusTax" @clear-focus="clearFocus" />
      </el-tab-pane>
      <el-tab-pane label="历史税务证据" name="evidence" lazy><HistoricalTaxEvidence /></el-tab-pane>
      <el-tab-pane label="期末处理" name="close" lazy><MonthClose /></el-tab-pane>
    </el-tabs>
  </el-card>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import TaxReport from './TaxReport.vue'
import SurchargeDeclaration from './SurchargeDeclaration.vue'
import MonthClose from './MonthClose.vue'
import TaxGuide from './TaxGuide.vue'
import HistoricalTaxEvidence from './HistoricalTaxEvidence.vue'
import TaxPaymentDifferenceBlock from '../components/TaxPaymentDifferenceBlock.vue'
const route = useRoute()
const router = useRouter()
const TABS = ['guide', 'tax', 'close', 'surcharge', 'paydiff', 'evidence']
const activeTab = computed({
  get: () => TABS.includes(route.query.tab) ? route.query.tab : 'tax',
  set: tab => router.replace({ query: { ...route.query, tab } })
})
// 待办直达（/period-end-tax?tab=paydiff&period=<period>&tax=<tax_type>）带来的聚焦参数，
// 透传给缴款差异区块定位对应属期；不带参数时区块显示全部属期
const focusPeriod = computed(() => (route.query.period ? String(route.query.period) : ''))
const focusTax = computed(() => (route.query.tax ? String(route.query.tax) : ''))
const clearFocus = () => {
  const { period, tax, ...rest } = route.query
  router.replace({ query: rest })
}
</script>
