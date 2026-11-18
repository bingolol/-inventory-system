<template>
  <div class="financial-reports-container">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">{{ route.meta.title }}</span>
          <div>
            <el-button size="small" @click="$router.push('/period-end-tax?tab=close')">去月结</el-button>
          </div>
        </div>
      </template>

      <el-tabs v-model="activeTab" @tab-change="handleTabChange">
        <el-tab-pane label="资产负债表" name="balance-sheet">
          <BalanceSheet :date="reportDate" />
        </el-tab-pane>
        <el-tab-pane label="利润表" name="income-statement">
          <IncomeStatement :start-date="startDate" :end-date="endDate" />
        </el-tab-pane>
        <el-tab-pane label="期初余额" name="opening-balance">
          <OpeningBalanceTab />
        </el-tab-pane>
        <el-tab-pane label="小企业会计准则报表" name="cwbb-xqykjzz">
          <CWBBXQYKJZZ :date="reportDate" />
        </el-tab-pane>
      </el-tabs>
    </el-card>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { validGuidePeriod } from '../utils/taxGuideContext'
import BalanceSheet from '../components/BalanceSheet.vue'
import IncomeStatement from '../components/IncomeStatement.vue'
import OpeningBalanceTab from '../components/OpeningBalanceTab.vue'
import CWBBXQYKJZZ from '../components/CWBBXQYKJZZ.vue'
import { today, yearStart } from '../utils/date'

const route = useRoute()
// 待办直达：/financial-reports?tab=<tab>&version=<id>。tab 只接受这四个合法值
// （G 票 e2e 同口径），version 由 ReportVersionPanel 消费；非法 tab 不静默改页，回落默认
const REPORT_TABS = ['balance-sheet', 'income-statement', 'opening-balance', 'cwbb-xqykjzz']
const activeTab = ref(REPORT_TABS.includes(route.query.tab) ? route.query.tab : 'income-statement')
// 已在本页时再点待办，query 变化也要跟随切换
watch(() => route.query.tab, (tab) => {
  if (REPORT_TABS.includes(tab)) activeTab.value = tab
})
const guidePeriod = validGuidePeriod(route.query.guidePeriod) ? route.query.guidePeriod : null
const reportDate = ref(today())
const startDate = ref(guidePeriod ? `${guidePeriod.slice(0, 4)}-01-01` : yearStart())
const endDate = ref(guidePeriod ? `${guidePeriod}-${new Date(Number(guidePeriod.slice(0, 4)), Number(guidePeriod.slice(5)), 0).getDate()}` : today())

const handleTabChange = (tab) => {
  activeTab.value = tab
}
</script>

<style scoped>
.financial-reports-container {
  padding: 0;
}
</style>
