<template>
  <div class="financial-reports-container">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">财务报表</span>
          <div>
            <span style="font-size:12px;color:var(--text-placeholder);margin-right:8px;">月结期间</span>
            <el-date-picker v-model="monthClosePeriod" type="month" value-format="YYYY-MM" style="width:140px;" />
            <el-button type="danger" size="small" @click="handleMonthClose" :loading="monthClosing">执行月结</el-button>
          </div>
        </div>
      </template>

      <MonthClosePreview ref="previewRef" :period="monthClosePeriod" class="preview-box" />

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
import { ElMessage, ElMessageBox } from 'element-plus'
import { runMonthClose, MONTH_CLOSE_CANCELLED } from '../utils/monthClose'
import BalanceSheet from '../components/BalanceSheet.vue'
import IncomeStatement from '../components/IncomeStatement.vue'
import OpeningBalanceTab from '../components/OpeningBalanceTab.vue'
import CWBBXQYKJZZ from '../components/CWBBXQYKJZZ.vue'
import MonthClosePreview from '../components/MonthClosePreview.vue'
import { handleError } from '../utils/errorHandler'
import { today, yearStart, currentMonth } from '../utils/date'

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
const monthClosePeriod = ref(currentMonth())
const monthClosing = ref(false)
const previewRef = ref(null)

const handleTabChange = (tab) => {
  activeTab.value = tab
}

const handleMonthClose = async () => {
  if (!monthClosePeriod.value) { ElMessage.warning('请先选择月结期间'); return }
  try {
    await ElMessageBox.confirm(
      `确认执行 ${monthClosePeriod.value} 月结？\n\n月结会生成折旧/摊销、税金计提与损益结转凭证，该期间凭证随即锁定；\n需要更正时走既有冲红重结流程（force 重跑），不直接修改已过账凭证。\n附加税不在月结自动计提，由税务申报录入时过账。\n存在未结转项目成本时会另行显示金额与利润影响，需针对该项确认；资格待核等硬阻断不会被确认绕过。\n\n请先看上方预检的阻断原因与待核事项。`,
      '月结确认', { confirmButtonText: '执行月结', cancelButtonText: '取消', type: 'warning' })
  } catch {
    return
  }
  monthClosing.value = true
  try {
    const res = await runMonthClose(monthClosePeriod.value)
    if (res === MONTH_CLOSE_CANCELLED) return
    // 前端带 X-Operator: user，不走 AI 网关信封，响应就是扁平结果 dict
    const data = res ?? {}
    ElMessage.success(`${monthClosePeriod.value} 月结完成`)
    let msg = ''
    if (data.curr_vat !== undefined) msg += `\n当前增值税: ¥${data.curr_vat}`
    if (data.target_income_tax !== undefined) msg += `\n所得税: ¥${data.target_income_tax}`
    if (data.depreciation_count !== undefined) msg += `\n折旧: ${data.depreciation_count}项`
    if (msg) ElMessage({ type: 'info', message: `月结详情:${msg}`, duration: 6000 })
    // 执行后刷新预检：状态与待核清单都以最新读数展示
    await previewRef.value?.refresh?.()
  } catch (e) { handleError(e, { defaultMsg: '月结失败，请检查该期间是否已月结或存在未处理事务' }) }
  finally { monthClosing.value = false }
}
</script>

<style scoped>
.financial-reports-container {
  padding: 0;
}
.preview-box { margin-bottom: 16px; }
</style>
