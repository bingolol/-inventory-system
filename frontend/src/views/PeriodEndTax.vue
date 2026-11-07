<template>
  <el-card shadow="never">
    <template #header><div class="card-header"><span class="page-title">期末税务</span></div></template>
    <el-tabs v-model="activeTab">
      <el-tab-pane label="办税引导" name="guide" lazy><TaxGuide /></el-tab-pane>
      <el-tab-pane label="税务报表" name="tax" lazy><TaxReport /></el-tab-pane>
      <el-tab-pane label="附加税申报" name="surcharge" lazy><SurchargeDeclaration /></el-tab-pane>
      <el-tab-pane label="缴款差异" name="paydiff" lazy><TaxPaymentDifferenceBlock /></el-tab-pane>
      <el-tab-pane label="历史税务证据" name="evidence" lazy><HistoricalTaxEvidence /></el-tab-pane>
      <el-tab-pane label="期末处理" name="close" lazy><MonthClose /></el-tab-pane>
    </el-tabs>
  </el-card>
</template>

<script setup>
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
const activeTab = computed({
  get: () => ['guide', 'tax', 'close', 'surcharge', 'paydiff', 'evidence'].includes(route.query.tab) ? route.query.tab : 'tax',
  set: tab => router.replace({ query: { ...route.query, tab } })
})
</script>
