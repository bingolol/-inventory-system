<template>
  <div v-loading="loading">
    <div class="page-title-row"><span class="page-title">银行对账</span></div>
    <el-alert
      v-if="pendingLineId"
      :title="`待核对的原始流水 #${pendingLineId} 属于 ${pendingLinePeriod} 对账单`"
      type="warning"
      show-icon
      :closable="false"
      style="margin-bottom:16px;"
    />
    <StatCards :items="[
      { label: '对账期间', value: period, color: 'primary' },
      { label: '对账单状态', value: statementLabel, color: 'text-placeholder' },
      { label: '调节表状态', value: reconciliation?.status || '-', color: statusColor },
      { label: '是否平衡', value: reconciliation?.balanced === true ? '平衡 ✅' : reconciliation?.balanced === false ? '不平衡 ❌' : '-', color: reconciliation?.balanced === true ? 'success' : reconciliation?.balanced === false ? 'danger' : 'text-placeholder' }
    ]" />

    <!-- 对账结果读取失败：不得显示成「尚未导入对账单」——失败与确实没有数据是两件事 -->
    <el-alert
      v-if="reconciliationResource.status.value === 'error'"
      data-testid="reconcile-load-error"
      :title="`对账结果读取失败：${reconciliationResource.errorMessage.value}`"
      type="error"
      show-icon
      :closable="false"
      style="margin-bottom:16px;"
    >
      <template #default>
        <el-button size="small" @click="loadReconciliation">重新读取</el-button>
      </template>
    </el-alert>

    <FlowGuidance :title="reconciliation?.id ? '先看差异明细，再决定是否生成凭证或确认' : '先选月份，找到或导入这期的银行对账单'">
      {{ reconciliation?.id ? '对照银行对账单余额和账面余额；仍有差异先复核。' : '导入的是银行原始依据。没有对账单时不能把本期视作已经对平。' }}
    </FlowGuidance>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px;">
      <el-date-picker v-model="period" type="month" value-format="YYYY-MM" style="width:160px;" placeholder="选择月份" @change="loadReconciliation" />
      <el-button type="primary" @click="showImportDialog">导入对账单</el-button>
      <el-button @click="handleReconcile" :disabled="!statementImported || reconciling || reconciliation?.status === 'confirmed'">执行对账</el-button>
      <el-button @click="handleGenerateEntry" :disabled="!reconciliation?.id">生成补录凭证</el-button>
      <el-button type="success" @click="handleConfirm" :disabled="!reconciliation?.id || reconciliation?.status==='confirmed'">确认调节表</el-button>
      <el-button size="small" @click="showBankEntryDialog">银行手续费/利息</el-button>
    </div>

    <div v-if="reconciliation?.id" class="box" style="margin-bottom:16px;">
      <div class="bh"><span class="bt">调节表摘要</span></div>
      <table class="tbl">
        <tr><th>项目</th><th>金额</th></tr>
        <tr><td>银行对账单余额</td><td style="font-weight:600;">¥{{ formatMoney(reconciliation.statement_balance) }}</td></tr>
        <tr><td>公司账面余额（总账银行存款）</td><td style="font-weight:600;">¥{{ formatMoney(reconciliation.book_balance) }}</td></tr>
        <tr><td>调整后银行余额</td><td>¥{{ formatMoney(reconciliation.adjusted_statement) }}</td></tr>
        <tr><td>调整后账面余额（基于总账）</td><td>¥{{ formatMoney(reconciliation.adjusted_book) }}</td></tr>
      </table>
    </div>

    <div v-if="reconciliation?.items?.length" class="box">
      <div class="bh"><span class="bt">调节项目 ({{ reconciliation.items.length }})</span></div>
      <table class="tbl">
        <tr><th>类型</th><th>金额</th><th>方向</th><th>状态</th><th>备注</th></tr>
        <tr v-for="item in reconciliation.items" :key="item.id" :class="{ 'row-focus': item.id === highlightItemId }">
          <td>{{ item.item_type }}</td>
          <td style="font-weight:600;">¥{{ formatMoney(item.amount) }}</td>
          <td><span class="bg" :class="item.direction==='in'?'bs':'bd'">{{ item.direction==='in'?'加':'减' }}</span></td>
          <td><StatusTag :status="item.resolved?'resolved':'pending'" :color="item.resolved?'success':'warning'" :label="item.resolved?'已处理':'待处理'" /></td>
          <td style="color:var(--text-secondary);">{{ item.notes||'-' }}</td>
        </tr>
      </table>
    </div>

    <el-dialog v-model="importDialogVisible" title="导入银行对账单" width="560px">
      <FlowGuidance data-testid="bank-import-next" title="对好银行账户、所属月和原件余额" check>
        余额依据与明细来自银行原件；导入后再执行对账，不会据此宣告已平衡。
      </FlowGuidance>
      <el-form :model="stmtForm" label-width="0">
        <FormGroup title="对账单信息" color="primary">
          <FormField label="银行账户" label-width="90px">
            <el-select v-model="stmtForm.bank_account_id" placeholder="选择这份对账单归属的银行账户" style="width:100%;">
              <el-option v-for="acc in bankAccounts" :key="acc.id" :label="`${acc.bank_name} (${acc.account_number})`" :value="acc.id" />
            </el-select>
          </FormField>
          <FormField label="开始日期" label-width="90px"><el-date-picker v-model="stmtForm.period_start" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="结束日期" label-width="90px"><el-date-picker v-model="stmtForm.period_end" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="期初余额" label-width="90px"><el-input-number v-model="stmtForm.opening_balance" :precision="2" style="width:100%;" controls-position="right" placeholder="银行没给就留空" /></FormField>
          <FormField label="期末余额" label-width="90px"><el-input-number v-model="stmtForm.closing_balance" :precision="2" style="width:100%;" controls-position="right" placeholder="银行没给就留空" /></FormField>
          <div style="font-size:12px;color:var(--text-secondary);line-height:1.7;padding:0 0 4px 90px;">期初与期末至少填银行原文给出的一端；没给的那端留空，留空不是 0。</div>
        </FormGroup>
        <FormGroup title="余额依据" color="warning" style="margin-top:12px;">
          <FormField label="录入方式" label-width="90px">
            <el-select v-model="stmtForm.basis_source_type" placeholder="这份余额是怎么录进来的" style="width:100%;">
              <el-option v-for="opt in enumsStore.evidenceSourceTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
            </el-select>
          </FormField>
          <FormField label="依据正文" label-width="90px"><el-input v-model="stmtForm.basis_source_detail" type="textarea" :rows="3" maxlength="2000" placeholder="原件路径与 SHA256、观察时点、勾稽说明。例如：银行明细_20251218两笔收款.jpg，sha256=5f8590d8…，2025-12-18 日终余额 2000 元" /></FormField>
          <FormField label="已核对确认" label-width="90px"><el-switch v-model="stmtForm.basis_confirmed" /></FormField>
          <div style="font-size:12px;color:var(--text-secondary);line-height:1.7;padding:0 0 4px 90px;">只有依据齐全且已核对确认的对账单，才会被用作银行流水逐笔余额的计算起点。</div>
        </FormGroup>
        <FormGroup title="对账单明细" color="success" style="margin-top:12px;">
          <div v-for="(line, idx) in stmtForm.lines" :key="line._key" style="display:flex;gap:8px;align-items:center;margin-bottom:6px;">
            <el-date-picker v-model="line.transaction_date" type="date" value-format="YYYY-MM-DD" style="width:130px;" />
            <el-input-number v-model="line.amount" :precision="2" style="width:130px;" controls-position="right" />
            <el-input v-model="line.description" placeholder="描述" style="flex:1;" />
            <el-button size="small" type="danger" link @click="stmtForm.lines.splice(idx, 1)">×</el-button>
          </div>
          <el-button size="small" @click="stmtForm.lines.push({_key: newLineKey(), transaction_date:'',amount:0,description:''})">+ 添加一行</el-button>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="importDialogVisible=false">取消</el-button><el-button type="primary" @click="handleImport" :loading="importing">导入</el-button></template>
    </el-dialog>

    <el-dialog v-model="bankEntryDialogVisible" title="银行手续费/利息直录" width="460px">
      <FlowGuidance title="先查这笔手续费或利息有没有录过" check>
        若银行原流水已存在，请到银行账户确认性质，不要再通过直录新增一笔。
      </FlowGuidance>
      <el-form :model="bankEntryForm" label-width="0">
        <FormGroup title="录入信息" color="warning">
          <FormField label="类型" label-width="80px"><el-select v-model="bankEntryForm.entry_type" style="width:100%"><el-option label="利息收入" value="interest_income" /><el-option label="银行手续费" value="bank_fee" /></el-select></FormField>
          <FormField label="金额" label-width="80px"><el-input-number v-model="bankEntryForm.amount" :precision="2" style="width:100%;" controls-position="right" /></FormField>
          <FormField label="日期" label-width="80px"><el-date-picker v-model="bankEntryForm.transaction_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="描述" label-width="80px"><el-input v-model="bankEntryForm.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="bankEntryDialogVisible=false">取消</el-button><el-button type="primary" @click="handleBankEntry" :loading="bankEntering">录入</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import StatCards from '../components/StatCards.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatusTag from '../components/StatusTag.vue'
import bankReconcileApi from '../api/bankReconcile'
import bankAccountsApi from '../api/bankAccounts'
import { formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields } from '../composables/readResource'
import { handleError } from '../utils/errorHandler'
import { currentMonth, today, periodRange } from '../utils/date'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'

let lineKey = 0
function newLineKey() { return ++lineKey }

// 待办直达：/bank-reconcile?period=<YYYY-MM>&line=<id> 或 &item=<id>。
// period 预选对账期间；line 只用于页顶提示（原始流水明细不在本页展示）；
// item 由前端在调节项目里定位高亮，定位失败显式警告，不静默。
const route = useRoute()
const PERIOD_PATTERN = /^\d{4}-\d{2}$/
const routePeriod = typeof route.query.period === 'string' && PERIOD_PATTERN.test(route.query.period)
  ? route.query.period : ''

const period = ref(routePeriod || currentMonth())
const importDialogVisible = ref(false)
const importing = ref(false)
const bankEntryDialogVisible = ref(false)
const bankEntering = ref(false)
const bankAccounts = ref([])
const enumsStore = useEnumsStore()
const accountStore = useAccountStore()

// 对账结果：读取走取数资源。失败时状态是 error，页面显示错误条与重试，
// 不再把「读不到」渲染成「尚未导入对账单」。
const reconciliationResource = httpReadResource({
  request: () => bankReconcileApi.getReconciliation(period.value),
  // exists 是后端三态返回的一部分（false = 该期间还没有调节表，不是失败）。
  // 校验 exists 的类型后原样保留整包：调节项目、余额与状态都由页面消费，
  // 只声明 exists 会把 items 一起丢掉。
  decode: (raw) => {
    decodeFields(raw, { exists: 'boolean', statement_imported: 'boolean' }, { label: '对账结果' })
    return raw
  },
  isEmpty: (data) => data.exists === false && data.statement_imported === false,
  key: () => `${accountStore.currentAccountId}|${period.value}`,
  label: '对账结果',
})
const statementImported = computed(() => reconciliationResource.status.value === 'success'
  && reconciliationResource.data.value.statement_imported)
const statementLabel = computed(() => {
  const status = reconciliationResource.status.value
  if (status !== 'success') return '-'
  return statementImported.value ? '已导入' : '未导入'
})
const reconciliation = computed(() => {
  if (reconciliationResource.status.value !== 'success') return null
  return reconciliationResource.data.value.exists === false ? null : reconciliationResource.data.value
})
const loading = computed(() => reconciliationResource.status.value === 'loading')
// 执行对账是写操作，与读取状态分开：读取状态由资源拥有，写操作只用本页开关
const reconciling = ref(false)

const loadBankAccounts = async () => {
  try {
    const r = await bankAccountsApi.getBankAccounts()
    bankAccounts.value = r.items || []
  } catch (e) {
    bankAccounts.value = []
    handleError(e, { defaultMsg: '加载银行账户失败' })
  }
}

const stmtForm = ref({
  bank_account_id: null,
  period_start: '', period_end: '',
  opening_balance: null, closing_balance: null,
  basis_source_type: '', basis_source_detail: '', basis_confirmed: false,
  lines: []
})

const bankEntryForm = ref({
  entry_type: 'bank_fee', amount: 0, transaction_date: today(), description: ''
})

const statusColor = computed(() => {
  const s = reconciliation.value?.status
  if (!s) return 'text-placeholder'
  if (s === 'confirmed') return 'success'
  if (s === 'pending') return 'warning'
  return 'primary'
})

function queryId(key) {
  const id = Number(route.query[key])
  return Number.isInteger(id) && id > 0 ? id : null
}

// 待核对的原始流水 #id：本页没有流水明细列表，只给出「属于哪期对账单」的提示；
// 提示里的期间锁定为待办带来的期间，不随后续手动切换期间漂移
const pendingLineId = computed(() => queryId('line'))
const pendingLinePeriod = ref(routePeriod || currentMonth())

// 已在本页时再点待办，query 变化也要跟随预选并加载该期
watch(() => route.query.period, (value) => {
  if (typeof value !== 'string' || !PERIOD_PATTERN.test(value)) return
  period.value = value
  pendingLinePeriod.value = value
  loadReconciliation()
})

const highlightItemId = ref(null)
let locatedItemId = null
// 触发时机：对账结果每次变化都尝试（含加载失败/该期无对账单——不能只盯 items，
// 否则失败态 getter 值不变、定位静默未执行）；定位按参数值只消费一次——
// 重查/确认不重复警告，重新带参进入才重试
watch([reconciliation, () => route.query.item], () => {
  const id = queryId('item')
  if (id === null || id === locatedItemId) return
  locatedItemId = id
  const items = reconciliation.value?.items || []
  const row = items.find(item => item.id === id)
  if (!row) {
    ElMessage.warning(`待核对的调节项目 #${id} 不在当前对账结果中，可能已处理或属于其他期间；请核对期间后查找。`)
    return
  }
  highlightItemId.value = id
})

const loadReconciliation = async () => {
  if (!period.value) return
  await reconciliationResource.reload()
  if (reconciliationResource.status.value === 'error') {
    // 该账本还没有银行账户不是读取失败，不弹错误提示
    if (reconciliationResource.error.value?.code !== 'BANK_ACCOUNT_NOT_FOUND') {
      handleError(reconciliationResource.error.value, { defaultMsg: '获取对账结果失败' })
    }
    return
  }
}

const showImportDialog = async () => {
  const { start, end } = periodRange(period.value)
  await loadBankAccounts()
  stmtForm.value = {
    bank_account_id: bankAccounts.value.length === 1 ? bankAccounts.value[0].id : null,
    period_start: start,
    period_end: end,
    opening_balance: null, closing_balance: null,
    basis_source_type: '', basis_source_detail: '', basis_confirmed: false,
    lines: []
  }
  importDialogVisible.value = true
}

const handleImport = async () => {
  importing.value = true
  try {
    await bankReconcileApi.importBankStatement(stmtForm.value)
    ElMessage.success('对账单导入成功')
    importDialogVisible.value = false
    await loadReconciliation()
  } catch (e) { handleError(e, { defaultMsg: '导入对账单失败' }) }
  finally { importing.value = false }
}

const handleReconcile = async () => {
  if (!statementImported.value || reconciling.value || reconciliation.value?.status === 'confirmed') return
  reconciling.value = true
  try {
    await bankReconcileApi.reconcileBank(period.value)
    ElMessage.success('对账完成')
    await loadReconciliation()
  } catch (e) { handleError(e, { defaultMsg: '执行对账失败' }) }
  finally { reconciling.value = false }
}

const handleGenerateEntry = async () => {
  if (!reconciliation.value?.id) return
  try {
    await bankReconcileApi.generateReconciliationEntry(reconciliation.value.id)
    ElMessage.success('补录凭证已生成')
    await loadReconciliation()
  } catch (e) { handleError(e, { defaultMsg: '生成补录凭证失败' }) }
}

const handleConfirm = async () => {
  if (!reconciliation.value?.id) return
  if (reconciliation.value.status === 'confirmed') { ElMessage.warning('调节表已确认'); return }
  try {
    await bankReconcileApi.confirmReconciliation(reconciliation.value.id)
    ElMessage.success('调节表已确认')
    await loadReconciliation()
  } catch (e) { handleError(e, { defaultMsg: '确认调节表失败' }) }
}

const showBankEntryDialog = () => {
  bankEntryForm.value = {
    entry_type: 'bank_fee', amount: 0,
    transaction_date: today(), description: ''
  }
  bankEntryDialogVisible.value = true
}

const handleBankEntry = async () => {
  bankEntering.value = true
  try {
    await bankReconcileApi.createBankEntry(bankEntryForm.value)
    ElMessage.success('录入成功')
    bankEntryDialogVisible.value = false
    await loadReconciliation()
  } catch (e) { handleError(e, { defaultMsg: '录入失败' }) }
  finally { bankEntering.value = false }
}

enumsStore.fetchEnums()
useAccountAwareData(loadReconciliation)
</script>

<style scoped>
.box { background:var(--bg-card); border:1px solid var(--border-lighter); border-radius:10px; padding:16px; }
.bh { display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; }
.bt { font-size:13px; font-weight:600; color:var(--text-primary); }
.tbl { width:100%; border-collapse:collapse; }
.tbl th { text-align:left; padding:8px 10px; font-size:11px; font-weight:600; color:var(--text-secondary); border-bottom:1px solid var(--border-lighter); }
.tbl td { padding:8px 10px; font-size:13px; color:var(--text-regular); border-bottom:1px solid var(--bg-elevated); }
.tbl tr.row-focus td { background-color: var(--warning-light); }
.tbl tr:last-child td { border:none; }
.bg { display:inline-block; padding:1px 8px; border-radius:4px; font-size:11px; font-weight:500; }
.bs { background:var(--success-light); color:var(--success); }
.bd { background:var(--danger-light); color:var(--danger); }
.page-title-row { margin-bottom: 16px; }
</style>
