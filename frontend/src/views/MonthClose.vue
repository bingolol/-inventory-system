<template>
  <div>
    <StatCards :items="[
      { label: '月结期间', value: period, color: 'primary' },
      { label: '月结状态', value: closedLabel, color: closedColor },
      { label: '可执行状态', value: canCloseLabel, color: canCloseColor },
      { label: '更正方式', value: '凭证锁定，冲红重结', valueClass: 'is-small' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="期末处理">
          <template #actions>
            <el-date-picker v-model="period" type="month" value-format="YYYY-MM" style="width:160px;" placeholder="选择月份" />
            <el-button type="danger" @click="handleMonthClose" :loading="monthClosing">执行月结</el-button>
          </template>
        </PageHeader>
      </template>

      <MonthClosePreview ref="previewRef" :period="period" class="preview-box" @loaded="syncCards" />

      <div class="info-box">
        <div class="info-title">月结将自动完成以下操作</div>
        <div class="info-steps">
          <div class="info-step"><span class="info-num">1</span><span>计提固定资产折旧与无形资产摊销</span></div>
          <div class="info-step"><span class="info-num">2</span><span>按引擎计算的应纳增值税计提税金（以预检与执行结果为准，页面不写死比例）</span></div>
          <div class="info-step"><span class="info-num">3</span><span>结转损益至本年利润（12 月追加年结）</span></div>
          <div class="info-step"><span class="info-num">4</span><span>月结后自动税务核对</span></div>
        </div>
        <div class="info-footnote">附加税不在月结自动计提：由税务申报录入时过账。</div>
      </div>

      <div v-if="lastResult" class="result-box">
        <div class="result-title">上次月结结果 ({{ lastPeriod }})</div>
        <div class="result-grid">
          <div class="result-item"><span class="result-label">折旧笔数</span><span class="result-value">{{ lastResult.depreciation_count ?? '-' }}</span></div>
          <div class="result-item"><span class="result-label">当前增值税</span><span class="result-value">¥{{ formatMoney(lastResult.curr_vat) }}</span></div>
          <div class="result-item"><span class="result-label">所得税</span><span class="result-value">¥{{ formatMoney(lastResult.target_income_tax) }}</span></div>
        </div>
      </div>

      <el-alert
        v-if="lastResult?.income_tax_unconfirmed"
        type="warning" :closable="false" show-icon class="income-tax-hint"
      >
        <template #title>{{ incomeTaxNote }}</template>
        <el-button type="primary" link @click="openAccountSettings">去账本设置补录从业人数 / 资产总额</el-button>
      </el-alert>
    </el-card>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import MonthClosePreview from '../components/MonthClosePreview.vue'
import { runMonthClose, MONTH_CLOSE_CANCELLED } from '../utils/monthClose'
import { formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { handleError } from '../utils/errorHandler'
import { currentMonth } from '../utils/date'
import { useAccountStore } from '../stores/account'

const accountStore = useAccountStore()
const openAccountSettings = () => accountStore.requestAccountSettings()

const period = ref(currentMonth())
const monthClosing = ref(false)
const lastResult = ref(null)
const lastPeriod = ref('')
const previewRef = ref(null)
// 月结状态与可执行状态都取后端预检（判据唯一真相源），页面不再自建 closedMonths 数组
const closedLabel = ref('读取中')
const closedColor = ref('warning')
const canCloseLabel = ref('读取中')
const canCloseColor = ref('warning')

const incomeTaxNote = computed(() => lastResult.value?.income_tax_note
  || '小微资格待核：预计计提为参考值，不可据此过账；请补录从业人数与资产总额后重读预检')

function syncCards(data) {
  if (!data) return
  closedLabel.value = data.closed_state?.label || '未知'
  closedColor.value = data.closed_state?.closed ? undefined : 'warning'
  canCloseLabel.value = data.can_close ? '可执行' : '存在阻断'
  canCloseColor.value = data.can_close ? undefined : 'danger'
}

async function handleMonthClose() {
  if (!period.value) { ElMessage.warning('请先选择月结期间'); return }
  try {
    await ElMessageBox.confirm(
      `确认执行 ${period.value} 月结？

月结会生成折旧/摊销、税金计提与损益结转凭证，该期间凭证随即锁定。
需要更正时走既有冲红重结流程（force 重跑），不直接修改已过账凭证。
存在未结转项目成本时先提示确认；资格待核等硬阻断不会被确认绕过。

请先看上方预检的阻断原因与待核事项。`,
      '月结确认',
      { confirmButtonText: '执行月结', cancelButtonText: '取消', type: 'warning' })
  } catch { return }
  monthClosing.value = true
  try {
    const res = await runMonthClose(period.value)
    if (res === MONTH_CLOSE_CANCELLED) return
    // 前端带 X-Operator: user，不走 AI 网关信封，响应就是扁平结果 dict
    const data = res ?? {}
    ElMessage.success(`${period.value} 月结完成`)
    lastResult.value = data
    lastPeriod.value = period.value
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

useAccountAwareData(() => { previewRef.value?.refresh?.() })
</script>

<style scoped>
.preview-box { margin-bottom:16px; }
.info-box { background:var(--bg-elevated); border:1px solid var(--border-lighter); border-radius:12px; padding:20px; margin-bottom:16px; }
.info-title { font-size:14px; font-weight:600; color:var(--text-primary); margin-bottom:12px; }
.info-steps { display:flex; flex-direction:column; gap:8px; }
.info-step { display:flex; align-items:center; gap:10px; font-size:13px; color:var(--text-regular); }
.info-num { width:22px; height:22px; border-radius:50%; background:var(--primary-light); color:var(--primary); font-size:12px; font-weight:700; display:flex; align-items:center; justify-content:center; flex-shrink:0; }
.info-footnote { margin-top:12px; font-size:12px; color:var(--text-secondary); }

.result-box { background:var(--bg-elevated); border:1px solid var(--border-lighter); border-radius:12px; padding:20px; }
.result-title { font-size:14px; font-weight:600; color:var(--text-primary); margin-bottom:12px; }
.result-grid { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
.result-item { background:var(--bg-card); border-radius:8px; padding:12px; text-align:center; }
.result-label { display:block; font-size:11px; color:var(--text-secondary); margin-bottom:4px; }
.result-value { font-size:18px; font-weight:700; color:var(--text-primary); font-family:var(--font-mono); }
.income-tax-hint { margin-top:12px; }
</style>
