<template>
  <div class="cash-report" v-loading="loading">
    <div class="box" style="margin-bottom:16px;">
      <PageHeader title="现金流量表" description="先查询起止日期，再核对净现金流量与期初、期末余额；下方历史只供查阅。">
        <template #actions>
          <el-button v-if="!desktopVisuals" size="small" type="primary" @click="showCreateDialog">新增流水</el-button>
        </template>
      </PageHeader>
      <FilterBar hint="修改日期后点查询，结果旁显示实际取数的期间。" @search="loadFirstPage" @reset="resetDates">
        <el-date-picker v-model="q.startDate" type="date" placeholder="开始日期" value-format="YYYY-MM-DD" style="width:150px;" />
        <span style="color:var(--text-placeholder);line-height:32px;">至</span>
        <el-date-picker v-model="q.endDate" type="date" placeholder="结束日期" value-format="YYYY-MM-DD" style="width:150px;" />
      </FilterBar>
    </div>

    <p v-if="d && desktopVisuals" class="page-action-hint cash-period" data-testid="cash-statement-period">统计期间：{{ formatDate(reading.start) }} 至 {{ formatDate(reading.end) }} · 金额单位：元</p>
    <ReadFeedback v-if="!d" :status="statement.status.value" :empty="statement.empty.value"
      error-text="现金流量表读取失败，请检查期间或重试。下方历史流水独立读取。"
      empty-text="该期间没有可展示的现金流量表" data-testid="cash-statement-state" @retry="load" />
    <div v-if="d" class="row cash-groups" style="margin-bottom:16px;">
      <div class="c4" v-for="s in sections" :key="s.title">
        <div class="c" :style="{ borderLeft:'3px solid '+s.color }">
          <div class="cl">{{ s.title }}</div>
          <div class="cr"><span>流入</span><span class="cv-sm c-success">{{ formatMoney(s.data.inflows) }}</span></div>
          <div class="cr"><span>流出</span><span class="cv-sm c-danger">{{ formatMoney(s.data.outflows) }}</span></div>
          <div class="cr" style="border-top:1px solid var(--border-lighter);margin-top:4px;padding-top:4px;"><span style="font-weight:600;">净额</span><span class="cv-sm" :style="{ color: s.data.net>=0?'var(--primary)':'var(--danger)' }">{{ formatMoney(s.data.net) }}</span></div>
        </div>
      </div>
    </div>

    <div v-if="d" class="box" style="margin-bottom:16px;">
      <table class="tbl">
        <tr><th>项目</th><th style="width:140px;">金额</th></tr>
        <tr><td>净现金流量</td><td style="font-weight:700;">{{ formatMoney(d.net_cash_flow) }}</td></tr>
        <tr><td>期初余额</td><td>{{ formatMoney(d.beginning_cash_balance) }}</td></tr>
        <tr><td style="font-weight:600;">期末余额</td><td style="font-weight:700;color:var(--primary);">{{ formatMoney(d.ending_cash_balance) }}</td></tr>
      </table>
    </div>

    <div class="box cash-history">
      <div class="bh"><span class="bt">{{ desktopVisuals ? '历史现金流水' : '现金流水' }}</span></div>
      <p v-if="desktopVisuals" class="page-action-hint">下表只展示本期已登记的历史现金流水；手工新增和冲红未开放。</p>
      <table class="tbl" v-if="tx.length">
        <tr><th>日期</th><th style="width:60px;">类型</th><th style="width:120px;">金额</th><th>描述</th><th v-if="!desktopVisuals" style="width:100px;">操作</th></tr>
        <tr v-for="t in tx" :key="t.id">
          <td>{{ formatDate(t.transaction_date) }}</td>
          <td><span class="bg" :class="t.type==='inflow'?'bs':'bd'">{{ t.type==='inflow'?'流入':'流出' }}</span></td>
          <td :style="{ color:t.type==='inflow'?'var(--success)':'var(--danger)', fontWeight:600 }">{{ t.type==='inflow'?'+':'-' }}{{ formatMoney(t.amount) }}</td>
          <td style="color:var(--text-secondary);">{{ t.description||'-' }}</td>
          <td v-if="!desktopVisuals">
            <el-popconfirm title="确定冲红此流水？" @confirm="handleReverse(t)">
              <template #reference><el-button size="small" link type="danger">冲红</el-button></template>
            </el-popconfirm>
          </td>
        </tr>
      </table>
      <ReadFeedback v-else :status="txResource.status.value" :empty="txResource.empty.value"
        :data-testid="txResource.status.value === RESOURCE_ERROR ? 'cash-flow-tx-error' : txResource.empty.value ? 'cash-flow-tx-empty' : undefined"
        :error-text="`流水读取失败：${txResource.errorMessage.value}`" empty-text="暂无流水记录"
        retry-text="重新读取" @retry="loadHistory" />
      <el-pagination v-if="historyTotal > historyPageSize" v-model:current-page="historyPage"
         :page-size="historyPageSize" :total="historyTotal" layout="total, prev, pager, next"
         @current-change="loadHistory" />
    </div>

    <el-dialog v-model="dialogVisible" title="新增现金流水" width="500px">
      <el-form :model="cfForm" :rules="cfRules" ref="cfFormRef" label-width="0">
        <FormGroup title="流水信息" color="primary">
          <FormField label="日期" label-width="70px" prop="transaction_date"><el-date-picker v-model="cfForm.transaction_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="类型" label-width="70px"><el-select v-model="cfForm.type" style="width:100%"><el-option label="流入" value="inflow" /><el-option label="流出" value="outflow" /></el-select></FormField>
          <FormField label="金额" label-width="70px" prop="amount"><el-input-number v-model="cfForm.amount" :precision="2" :min="0" style="width:100%;" controls-position="right" /></FormField>
          <!-- 分类由后端按对方科目派生（#216），前端不再传分类字面量；对方科目必填 -->
          <FormField label="对方科目" label-width="70px" prop="counter_account_code"><el-select v-model="cfForm.counter_account_code" filterable style="width:100%" placeholder="请选择对方科目"><el-option v-for="opt in enumsStore.cashFlowCounterAccountOptions" :key="opt.value" :label="opt.label" :value="opt.value" /></el-select></FormField>
          <FormField label="描述" label-width="70px"><el-input v-model="cfForm.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="dialogVisible=false">取消</el-button><el-button type="primary" :loading="cfSubmitting" @click="saveCashFlow">保存</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import financeApi from '../api/finance'
import { formatMoney, formatDate } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage, decodeFields, decodeNumbers, RESOURCE_ERROR, RESOURCE_LOADING, RESOURCE_SUCCESS } from '../composables/readResource'
import { handleError } from '../utils/errorHandler'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { yearStart, today } from '../utils/date'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import FilterBar from '../components/FilterBar.vue'
import PageHeader from '../components/PageHeader.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'

const enumsStore = useEnumsStore()
const accountStore = useAccountStore()

const q = reactive({ startDate: yearStart(), endDate: today() })
const requested = reactive({ startDate: q.startDate, endDate: q.endDate })
const historyPage = ref(1)
const historyTotal = ref(0)
const historyPageSize = 20
const desktopVisuals = useDesktopVisuals()
const statementKey = () => `${accountStore.currentAccountId}|${requested.startDate}~${requested.endDate}`
const statement = httpReadResource({
  request: async () => {
    const start = requested.startDate, end = requested.endDate
    const raw = await financeApi.getCashFlowStatement(start, end)
    return { raw, start, end }
  },
  decode: ({ raw, start, end }) => {
    const groups = decodeFields(raw, {
      operating_activities: 'object', investing_activities: 'object', financing_activities: 'object',
    }, { label: '现金流量表' })
    const totals = decodeNumbers(raw, ['net_cash_flow', 'beginning_cash_balance', 'ending_cash_balance'],
      { label: '现金流量表' })
    for (const [key, value] of Object.entries(groups)) {
      groups[key] = decodeNumbers(value, ['inflows', 'outflows', 'net'], { label: '现金流量分类' })
    }
    return { values: { ...totals, ...groups }, start, end }
  },
  key: statementKey,
  label: '现金流量表',
})
const reading = computed(() => statement.data.value)
const d = computed(() => reading.value?.values)
const loading = computed(() => statement.status.value === RESOURCE_LOADING)

// 现金流水列表：读取走取数资源。原先这里是 `catch (_) { tx.value = [] }`——
// 请求失败被静默吞掉，页面显示「暂无流水记录」，正是本票要根治的形态。
const txParams = () => ({
  start_date: requested.startDate, end_date: requested.endDate, page: historyPage.value, page_size: historyPageSize,
})
const txResource = httpReadResource({
  request: () => financeApi.getCashFlowTransactions(txParams()),
  decode: (raw) => decodePage(raw, { label: '现金流水' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(txParams())}`,
  label: '现金流水',
})
const tx = computed(() => (txResource.status.value === RESOURCE_SUCCESS ? txResource.data.value.items : []))

const sections = computed(() => {
  const s = d.value
  if (!s) return []
  return [
    { title:'经营', color:'var(--primary)', data:s.operating_activities },
    { title:'投资', color:'var(--success)', data:s.investing_activities },
    { title:'筹资', color:'var(--warning)', data:s.financing_activities },
  ]
})

const {
  dialogVisible,
  form: cfForm,
  formRef: cfFormRef,
  submitting: cfSubmitting,
  rules: cfRules,
  openCreate: showCreateDialog,
  save: saveCashFlow
} = useCrudDialog({
  api: { create: financeApi.createCashFlowTransaction },
  createEmptyForm: () => ({ transaction_date: today(), type: 'inflow', amount: 0, counter_account_code: '', description: '' }),
  rules: {
    transaction_date: [{ required: true, message: '请选择日期', trigger: 'change' }],
    counter_account_code: [{ required: true, message: '请选择对方科目', trigger: 'change' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' }
    ]
  },
  createText: '流水已创建',
  onSuccess: () => load()
})

const loadHistory = async () => {
  await txResource.reload()
  if (txResource.status.value === RESOURCE_SUCCESS) historyTotal.value = txResource.data.value.total
}

const load = async () => {
  // 两个查询都发布各自状态。历史记录成功不能掩盖报表失败，反之亦然。
  await Promise.all([statement.reload(), loadHistory()])
  if (statement.status.value === RESOURCE_ERROR) {
    handleError(statement.error.value, { defaultMsg: '获取现金流量表失败', feedback: 'silent' })
  }
  if (txResource.status.value === RESOURCE_ERROR) {
    handleError(txResource.error.value, { defaultMsg: '获取现金流水失败', feedback: 'silent' })
  }
}

const loadFirstPage = () => {
  requested.startDate = q.startDate
  requested.endDate = q.endDate
  historyPage.value = 1
  historyTotal.value = 0
  return load()
}

const resetDates = () => {
  q.startDate = yearStart()
  q.endDate = today()
  return loadFirstPage()
}

const handleReverse = async (row) => {
  try {
    await financeApi.reverseCashFlowTransaction(row.id)
    ElMessage.success('流水已冲红')
    load()
  } catch (e) { handleError(e, { defaultMsg:'冲红失败' }) }
}

useAccountAwareData(loadFirstPage)
</script>

<style scoped>
.row { display:flex; gap:12px; }
.c4 { flex:1; }
.c { background:var(--bg-card); border:1px solid var(--border-lighter); border-radius:10px; padding:14px 16px; }
.cl { font-size:12px; color:var(--text-regular); font-weight:500; margin-bottom:8px; }
.cr { display:flex; justify-content:space-between; padding:2px 0; font-size:13px; color:var(--text-regular); }
.cv-sm { font-weight:600; font-family:'Consolas','Monaco',monospace; }
.box { background:var(--bg-card); border:1px solid var(--border-lighter); border-radius:10px; padding:16px; }
.bh { display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; }
.bt { font-size:13px; font-weight:600; color:var(--text-primary); }
.tbl { width:100%; border-collapse:collapse; }
.tbl th { text-align:left; padding:8px 10px; font-size:11px; font-weight:600; color:var(--text-secondary); border-bottom:1px solid var(--border-lighter); }
.tbl td { padding:8px 10px; font-size:13px; color:var(--text-regular); border-bottom:1px solid var(--bg-elevated); }
.tbl tr:last-child td { border:none; }
.bg { display:inline-block; padding:1px 8px; border-radius:4px; font-size:11px; font-weight:500; }
.bs { background:var(--success-light); color:var(--success); }
.bd { background:var(--danger-light); color:var(--danger); }
.c-success { color:var(--success); }
.c-danger { color:var(--danger); }

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .cash-period { margin: var(--spacing-3) 0; }
  .cash-groups { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .cash-history .page-action-hint { margin-bottom: var(--spacing-2); }
  .tbl th:not(:first-child), .tbl td:not(:first-child) { font-variant-numeric: tabular-nums; }
}
</style>
