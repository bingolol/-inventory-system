<template>
  <div>
    <StatCards :items="[
      { label: '本月费用（利润表口径）', value: monthTotalText, color: 'danger' },
      { label: '筛选合计（不含已冲红）', value: filteredTotalText, color: 'primary' },
      { label: '记录数', value: pagination.total.value + ' 笔', color: 'success' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="费用管理" description="找费用用年份筛选；已经付过的钱应登记在对应费用上，不要重新新增一笔费用。">
          <template #actions>
            <el-button @click="planDialogVisible = true">周期费用计划</el-button>
            <el-button type="primary" @click="openCreateDialog">
              <el-icon><Plus /></el-icon> 新增费用
            </el-button>
          </template>
        </PageHeader>
      </template>
      <RecurringExpenseGaps ref="gapsRef" :period="gapPeriod" class="gaps-box" />

      <FilterBar hint="筛选合计只包括筛选里的未冲红记录，不等于实际付款总额。" @search="searchExpenses" @reset="resetFilter">
        <el-select v-model="filterForm.year" placeholder="年份" clearable style="width:120px;">
          <el-option v-for="y in years" :key="y" :label="y" :value="y" />
        </el-select>
        <template #extra-actions>
          <el-button size="small" @click="$router.push('/funds/transactions?tab=payment')"><el-icon><Plus /></el-icon> 付款管理</el-button>
        </template>
      </FilterBar>
      <el-table :data="expenses" stripe style="width:100%" v-loading="loading">
        <template #empty>
          <!-- 读取失败不得显示「暂无费用记录」 -->
          <el-empty v-if="listResource.status.value === 'error'" data-testid="expenses-error"
                    description="费用列表读取失败，不能当作没有费用">
            <el-button size="small" @click="getExpenses">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无费用记录" />
        </template>
        <el-table-column prop="expense_date" label="日期" min-width="110">
          <template #default="{ row }">{{ formatDate(row.expense_date) }}</template>
        </el-table-column>
        <el-table-column label="类别" min-width="100">
          <template #default="{ row }"><el-tag size="small">{{ row.category }}</el-tag></template>
        </el-table-column>
        <el-table-column label="功能分类" min-width="100">
          <template #default="{ row }"><StatusTag :status="row.functional_category || '管理费用'" type="functional_category" /></template>
        </el-table-column>
        <el-table-column label="金额" min-width="120" align="right">
          <template #default="{ row }">
            <span class="money" style="color:var(--danger);">-{{ formatMoney(row.amount) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="付款状态" min-width="90" align="center">
          <template #default="{ row }">
            <StatusTag v-if="enumsReady" :status="row.payment_status" type="payment_status" />
            <span v-else class="text-muted">-</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="90" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.is_reversed" type="info" size="small">已冲红</el-tag>
            <span v-else class="text-muted">-</span>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="描述" min-width="160">
          <template #default="{ row }">{{ row.description || '-' }}</template>
        </el-table-column>
        <el-table-column label="附件" width="76" align="center">
          <template #default="{row}"><RecordAttachmentButton business-type="expense" :record-id="row.id" /></template>
        </el-table-column>
        <el-table-column label="操作" width="220" align="center">
          <template #default="{ row }">
            <ActionColumn v-if="!row.is_reversed" :actions="[
              { key: 'pay', label: '付款', type: 'danger', show: row.payment_status !== 'paid' },
              { key: 'reverse', label: '删除（冲红）', type: 'danger', confirm: '确定删除这笔费用？系统会冲红凭证，原单保留在历史中。' }
            ]" @click="(key) => {
              if (key === 'pay') openPaymentDialog(row)
              else if (key === 'reverse') handleReverse(row)
            }" />
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="pagination.page.value"
          v-model:page-size="pagination.pageSize.value"
          :total="pagination.total.value"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="getExpenses"
          @size-change="pagination.onSizeChange"
        />
      </div>
    </el-card>

    <el-dialog v-model="dialogVisible" title="新增费用" width="500px">
      <FlowGuidance title="先核对费用事实" check>
        公司账户方式先登记费用和应付，不从银行扣款；若实际由个人垫付，请填写真实垫付人。保存后不能修改，录错请冲红后重新录入。
      </FlowGuidance>
      <el-form :model="expenseForm" :rules="expenseRules" ref="expenseFormRef" label-width="0">
        <FormGroup title="费用信息" color="primary">
          <FormField label="日期" prop="expense_date"><el-date-picker v-model="expenseForm.expense_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="类别" prop="category"><el-input v-model="expenseForm.category" placeholder="如 办公用品" /></FormField>
          <FormField label="功能分类"><el-select v-model="expenseForm.functional_category" style="width:100%"><el-option v-for="opt in enumsStore.expenseFunctionCategoryOptions" :key="opt.value" :label="opt.label" :value="opt.value" /></el-select></FormField>
          <FormField label="金额" prop="amount"><el-input v-model.number="expenseForm.amount" /></FormField>
          <FormField label="付款方式">
            <el-select v-model="expenseForm.payment_method" style="width:100%">
              <el-option label="公司账户（挂应付，未付）" value="company" />
              <el-option label="个人垫付（挂其他应付款，直接记已付）" value="private_advance" />
            </el-select>
          </FormField>
          <template v-if="expenseForm.payment_method === 'private_advance'">
            <FormField label="实际垫付人" prop="advancer_name"><el-input v-model="expenseForm.advancer_name" placeholder="必须填写真实垫付人姓名" /></FormField>
            <FormField label="垫付日期"><el-date-picker v-model="expenseForm.advance_date" type="date" value-format="YYYY-MM-DD" style="width:100%" placeholder="默认等于费用日期，须与费用日期同日" /></FormField>
          </template>
          <FormField label="描述"><el-input v-model="expenseForm.description" type="textarea" :rows="2" /></FormField>
          <FormField label="附件"><DraftAttachmentPicker business-type="expense" :active="dialogVisible" v-model="expenseDraftAttachment" @busy="expenseDraftBusy=$event" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="dialogVisible=false">取消</el-button><el-button type="primary" :loading="expenseSubmitting" :disabled="expenseDraftBusy" @click="saveExpense">保存</el-button></template>
    </el-dialog>

    <el-dialog v-model="paymentDialogVisible" title="费用付款" width="460px">
      <FlowGuidance data-testid="expense-payment-next" title="确认前核对这笔实际付款" check>
        先核对原费用、实付金额与付款日期，再选实际出款方；这一步不是修改原费用金额。
      </FlowGuidance>
      <el-form :model="paymentForm" :rules="paymentRules" ref="paymentFormRef" label-width="0" v-if="paymentTarget">
        <FormGroup :title="`费用 ${paymentTarget.category}, 金额 ¥${formatMoney(paymentTarget.amount)}`" color="danger">
          <FormField label="付款金额" prop="amount"><el-input v-model.number="paymentForm.amount" /></FormField>
          <FormField label="付款日期" prop="payment_date"><el-date-picker v-model="paymentForm.payment_date" type="date" value-format="YYYY-MM-DDTHH:mm:ss" style="width:100%;" /></FormField>
          <FormField label="方式"><el-select v-model="paymentForm.payment_method" style="width:100%"><el-option label="公司账户" value="company" /><el-option label="个人垫付" value="private_advance" /></el-select></FormField>
          <FormField v-if="paymentForm.payment_method==='private_advance'" label="实际垫付人" prop="advancer_name"><el-input v-model="paymentForm.advancer_name" placeholder="必须填写真实垫付人姓名" /></FormField>
          <FormField v-if="paymentForm.payment_method!=='private_advance'" label="银行账户"><el-select v-model="paymentForm.bank_account_id" clearable style="width:100%" placeholder="选填"><el-option v-for="ba in bankAccounts" :key="ba.id" :label="ba.bank_name" :value="ba.id" /></el-select></FormField>
          <!-- 代扣个人所得税：工资类费用发放时填代扣税额，其余填 0（PaymentCreate 必填，无默认值） -->
          <FormField label="代扣个税"><el-input-number v-model="paymentForm.withholding_tax_amount" :precision="2" :min="0" style="width:100%" controls-position="right" /></FormField>
          <FormField label="描述"><el-input v-model="paymentForm.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="paymentDialogVisible=false">取消</el-button><el-button type="danger" :loading="paymentSubmitting" @click="confirmPayment">确认付款</el-button></template>
    </el-dialog>

    <el-dialog v-model="planDialogVisible" title="周期费用计划" width="720px">
      <FlowGuidance title="费用计划与已发生费用分开">
        先找已有计划或检查缺口；计划用于后续核对，不要把计划金额当成已经支付。
      </FlowGuidance>
      <div class="plan-hint">
        计划只用于提醒"这个月应该有没有这笔费用"，不会自动生成费用、凭证或银行流水；
        估计金额不是实付，补录仍走新增费用。
      </div>
      <el-table :data="plans" size="small" style="width:100%">
        <template #empty><el-empty description="还没有登记周期费用计划" /></template>
        <el-table-column prop="category" label="类别" min-width="80" />
        <el-table-column prop="amount_kind_label" label="金额性质" min-width="100" />
        <el-table-column label="金额" min-width="110" align="right">
          <template #default="{ row }">{{ row.amount === null ? '金额未知' : formatMoney(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="生效区间" min-width="150">
          <template #default="{ row }">{{ row.period_start }} ~ {{ row.period_end || '长期' }}</template>
        </el-table-column>
        <el-table-column prop="fact_source" label="事实来源" min-width="200" show-overflow-tooltip />
      </el-table>
      <el-divider content-position="left">新增计划</el-divider>
      <el-form label-width="110px">
        <FormGroup>
          <FormField label="费用类别" prop="category">
            <el-select v-model="planForm.category" style="width:100%">
              <el-option v-for="c in expenseCategories" :key="c" :label="c" :value="c" />
            </el-select>
          </FormField>
          <FormField label="功能分类" prop="functional_category">
            <el-select v-model="planForm.functional_category" style="width:100%">
              <el-option v-for="c in functionalCategories" :key="c" :label="c" :value="c" />
            </el-select>
          </FormField>
          <FormField label="金额性质" prop="amount_kind">
            <el-select v-model="planForm.amount_kind" style="width:100%">
              <el-option v-for="opt in amountKindOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
            </el-select>
          </FormField>
          <FormField label="计划金额">
            <el-input-number v-model="planForm.amount" :precision="2" :min="0" :disabled="planForm.amount_kind === 'unknown'" style="width:100%" controls-position="right" />
            <div v-if="planForm.amount_kind === 'unknown'" class="plan-hint">金额未知就留空，不填 0</div>
          </FormField>
          <FormField label="开始属期" prop="period_start">
            <el-date-picker v-model="planForm.period_start" type="month" value-format="YYYY-MM" style="width:100%" />
          </FormField>
          <FormField label="结束属期">
            <el-date-picker v-model="planForm.period_end" type="month" value-format="YYYY-MM" clearable style="width:100%" placeholder="留空=长期有效" />
          </FormField>
        </FormGroup>
        <FormField label="事实来源" prop="fact_source">
          <el-input v-model="planForm.fact_source" type="textarea" :rows="2" placeholder="谁在何时依据什么确定该计划，例：bigboss 2026-01-05 口述，房租每月 1300 元" />
        </FormField>
      </el-form>
      <template #footer>
        <el-button @click="planDialogVisible=false">关闭</el-button>
        <el-button type="primary" :loading="planSubmitting" @click="submitPlan">登记计划</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import RecordAttachmentButton from '../components/RecordAttachmentButton.vue'
import DraftAttachmentPicker from '../components/DraftAttachmentPicker.vue'
import {useAttachmentScope} from '../composables/useLedgerBoundBlob'
import {createLedgerScope} from '../utils/ledgerScope'
import {bindDraftAfterSave} from '../utils/draftAttachment'
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { expenseAttempt } from '../utils/expenseAttempt'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import expensesApi from '../api/expenses'
import financeApi from '../api/finance'
import paymentsApi from '../api/payments'
import { formatMoney, formatDate } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { useBankAccounts } from '../composables/useBankAccounts'
import { usePagination } from '../composables/usePagination'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage } from '../composables/readResource'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { generateYears, getMonthRange, nowLocal } from '../utils/date'
import { newRequestId } from '../utils/requestId'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatusTag from '../components/StatusTag.vue'
import ActionColumn from '../components/ActionColumn.vue'
import RecurringExpenseGaps from '../components/RecurringExpenseGaps.vue'

const enumsStore = useEnumsStore()
const accountStore = useAccountStore()
const expenseAuthority = createLedgerScope()
let expenseOpen = 0
let currentAttempt = null
function invalidateExpense() {
  expenseOpen++
  currentAttempt = null
}
watch(expenseAuthority.key, invalidateExpense, { flush: 'sync' })
onBeforeUnmount(invalidateExpense)
// 枚举未就绪时不渲染原始 payment_status（unpaid 等英文），避免列表先返回时闪一下
const enumsReady = computed(() => enumsStore.loaded && !!enumsStore.enums)
const years = ref([])
const filterForm = ref({ year: '' })
// 漏录提示按"本月"看：与费用列表的年份筛选无关，避免筛了别的年份就把提示藏掉
const gapsRef = ref(null)
const gapPeriod = ref(new Date().toISOString().slice(0, 7))

// ── 周期费用计划 ──
const planDialogVisible = ref(false)
const planSubmitting = ref(false)
const plans = ref([])
// 一次登记意图持有一个请求号：同号重试必须逐字节复用同一份请求体，
// 所以在对话框内不换号；打开新对话框才另发新号。
const planRequestId = ref(newRequestId())
const planForm = ref({
  category: '房租', functional_category: '管理费用',
  amount_kind: 'confirmed', amount: null,
  period_start: gapPeriod.value, period_end: null, fact_source: '',
})
const expenseCategories = computed(() => enumsStore.getValues('expense_categories'))
const functionalCategories = computed(() => enumsStore.getValues('expense_functional_categories'))
const amountKindOptions = computed(() =>
  enumsStore.getValues('recurring_amount_kind').map(value => ({
    value, label: enumsStore.getLabel('recurring_amount_kind', value),
  })))

async function loadPlans() {
  try {
    plans.value = (await expensesApi.getRecurringPlans()) ?? []
  } catch (e) { handleError(e, { defaultMsg: '周期费用计划读取失败' }) }
}

async function submitPlan() {
  if (!planForm.value.fact_source.trim()) {
    ElMessage.warning('请填写事实来源：谁在何时依据什么确定该计划')
    return
  }
  planSubmitting.value = true
  try {
    const payload = { ...planForm.value, request_id: planRequestId.value }
    // 金额未知时不传金额（不填 0）
    if (payload.amount_kind === 'unknown') payload.amount = null
    if (payload.amount === null && payload.amount_kind !== 'unknown') {
      ElMessage.warning('请填写计划金额，或把金额性质改为"金额未知"')
      return
    }
    await expensesApi.createRecurringPlan(payload)
    ElMessage.success('计划已登记（不会自动生成费用或付款）')
    await loadPlans()
    await gapsRef.value?.refresh?.()
  } catch (e) { handleError(e, { defaultMsg: '计划登记失败' }) }
  finally { planSubmitting.value = false }
}

watch(planDialogVisible, (open) => {
  if (!open) return
  planRequestId.value = newRequestId()
  loadPlans()
})

const { bankAccounts, loadBankAccounts } = useBankAccounts()
const paymentDialogVisible = ref(false)
const paymentTarget = ref(null)
const paymentForm = ref({ amount: 0, payment_date: '', payment_method: 'company', advancer_name: '', bank_account_id: null, withholding_tax_amount: 0, description: '' })
const paymentRequestId = ref('')
const paymentFormRef = ref(null)
const paymentSubmitting = ref(false)
const paymentRules = {
  amount: [
    { required: true, message: '请输入付款金额', trigger: 'blur' },
    { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('付款金额必须大于 0'))), trigger: 'blur' }
  ],
  payment_date: [{ required: true, message: '请选择付款日期', trigger: 'change' }],
  advancer_name: [{
    validator: (r, v, cb) => {
      if (paymentForm.value.payment_method === 'private_advance' && !String(v || '').trim()) {
        return cb(new Error('请填写实际垫付人'))
      }
      cb()
    },
    trigger: 'blur'
  }]
}

watch(
  () => paymentForm.value.payment_method,
  (method) => {
    if (method === 'private_advance') paymentForm.value.bank_account_id = null
  }
)

watch(paymentForm, () => { paymentRequestId.value = newRequestId() }, { deep: true })

years.value = generateYears(-2, 0)

// 本月费用取申报口径利润表的营业费用合计（总账费用科目借方发生额），与首页看板
// 「费用」同一端点、同一区间；冲红费用在总账里已被反向凭证抵掉，因此这张卡自动净额。
// 筛选合计与记录数由 /api/expenses 按整个筛选集返回，不再对当前页 reduce（#174）。
const monthTotal = ref(null)
const filteredTotal = ref(null)
// 金额卡自己的加载态：列表请求与金额请求是两条独立的取数，用列表的 loading 会错位
const totalsLoading = ref(true)
// 加载中与取数失败要分开：还没回来时显示「取数中…」，否则会在数据到达前先宣称失败
const monthTotalText = computed(() => {
  if (monthTotal.value === null) return totalsLoading.value ? '取数中…' : '取数失败'
  return formatMoney(monthTotal.value)
})
const filteredTotalText = computed(() => {
  if (filteredTotal.value === null) return loading.value ? '取数中…' : '取数失败'
  return formatMoney(filteredTotal.value)
})

const pagination = usePagination({ onPageChange: () => getExpenses() })

async function loadMonthExpense() {
  const range = getMonthRange()
  totalsLoading.value = true
  try {
    const statement = await financeApi.getIncomeStatement(range.start, range.end)
    const value = Number(statement?.total_operating_expenses)
    monthTotal.value = Number.isFinite(value) ? value : null
  } catch (e) {
    handleError(e, { defaultMsg: '获取本月费用失败' })
    monthTotal.value = null
  } finally { totalsLoading.value = false }
}

// 费用列表：读取走取数资源，失败与空严格分开；合计读后端按筛选集聚合的 amount_total
const listParams = () => {
  const params = { page: pagination.page.value, page_size: pagination.pageSize.value }
  if (filterForm.value.year) params.year = filterForm.value.year
  return params
}
const listResource = httpReadResource({
  request: () => expensesApi.getExpenses(listParams()),
  decode: (raw) => decodePage(raw, { label: '费用列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '费用列表',
})
const expenses = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const loading = computed(() => listResource.status.value === 'loading')

const getExpenses = async () => {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '获取费用列表失败' })
    pagination.setTotal(0)
    filteredTotal.value = null
    return
  }
  pagination.setTotal(listResource.data.value.total ?? 0)
  const total = Number(listResource.data.value.raw.amount_total)
  filteredTotal.value = Number.isFinite(total) ? total : null
  return true
}

const searchExpenses = () => { pagination.resetPage(); getExpenses() }
const reloadAll = () => { getExpenses(); loadMonthExpense() }
const resetFilter = () => { filterForm.value = { year: '' }; pagination.resetPage(); getExpenses() }

async function openCreateDialog() {
  if (expenseSubmitting.value || dialogVisible.value) return
  const run = ++expenseOpen
  const scope = expenseAuthority.capture()
  const valid = () => run === expenseOpen && expenseAuthority.same(scope)
  try {
    let attempt = expenseAttempt(scope, expenseAuthority.auth.username)
    if (attempt.id) {
      const result = await expensesApi.getExpenses({ request_id: attempt.id }, scope.api)
      if (!valid()) return
      if (!Array.isArray(result?.items) || result.total !== result.items.length || result.total > 1) {
        throw new Error('原费用回执不完整，请先核对费用列表')
      }
      const prior = result.items[0]
      if (prior) {
        await getExpenses()
        if (!valid()) return
        const status = prior.is_reversed ? '已冲红' : '已登记'
        await ElMessageBox.confirm(
          '费用 #' + prior.id + '（' + formatDate(prior.expense_date) + '，' + prior.category +
          '，¥' + formatMoney(prior.amount) + '）' + status + '。无需重复保存。请在列表核对原单及附件。',
          '上次费用已有回执', { confirmButtonText: '已核对，另记新费用', cancelButtonText: '返回列表核对' })
        if (!valid()) return
        attempt.acknowledge()
        attempt = expenseAttempt(scope, expenseAuthority.auth.username)
        if (attempt.id) throw new Error('待核费用已变化，请重新核对')
      } else {
        ElMessage.info('上次费用暂未查到回执。请核对后按原内容重试，系统会沿用原请求编号。')
      }
    }
    if (!valid()) return
    currentAttempt = attempt
    startExpenseDialog()
  } catch (e) {
    if (valid() && e !== 'cancel' && e !== 'close') {
      ElMessage.warning('未能核实上次费用，暂不新增。请检查本地存储和网络后重试。')
    }
  }
}

async function createExpenseWithConfirm(data, scope, valid) {
  try {
    return await expensesApi.createExpense(data, scope)
  } catch (e) {
    const error = e?.response?.data?.error
    if (!valid() || error?.code !== 'EXPENSE_DUPLICATE_SUSPECTED') throw e
    const duplicateId = error.data?.expense_id
    try {
      await ElMessageBox.confirm(
        [
          `已有费用编号：${duplicateId}`,
          `日期：${formatDate(data.expense_date)}　金额：¥${formatMoney(data.amount)}`,
          `系统发现 ${error.data?.window_seconds ?? 60} 秒内有一笔相同内容。`,
          '暂不新增会保留当前输入。要查原记录，请关闭表单后回费用列表。',
        ].join('\n'),
        '疑似重复费用',
        { type: 'warning', confirmButtonText: '确为另一笔，创建', cancelButtonText: '暂不新增' },
      )
    } catch (reason) {
      // 复用 CRUD 弹窗的主动取消约定；不写入、不显示虚假的“保存失败”。
      if (reason === 'cancel' || reason === 'close') throw Object.assign(new Error('用户取消新增'), { cancelled: true })
      throw reason
    }
    if (!valid()) throw Object.assign(new Error('账套或窗口已变化'), { cancelled: true })
    return expensesApi.createExpense({
      ...data,
      confirm_duplicate_expense_id: duplicateId,
    }, scope)
  }
}

const expenseDraftAttachment=ref(null)
const expenseDraftBusy=ref(false)
const attachmentScope=useAttachmentScope()
async function createExpenseWithAttachment(payload, apiScope, scope){
  const attempt = currentAttempt
  const valid = () => expenseAuthority.same(scope) && attempt === currentAttempt && dialogVisible.value
  if (!attempt || !valid()) throw new Error('请重新打开费用窗口')
  const attachment=expenseDraftAttachment.value,current=attachmentScope.capture()
  const request_id = attempt.reserve()
  const result = await createExpenseWithConfirm({ ...payload, request_id }, apiScope, valid)
  const id=result?.entity_id
  if (result?.success !== true || result.operation !== 'create' || result.entity_type !== 'expense' ||
      !Number.isSafeInteger(id) || id <= 0 || result.data?.id !== id ||
      result.data?.account_id !== Number(scope.api._boundAccountId) ||
      result.data?.request_id !== request_id) throw new Error('费用回执待核，请勿重复录入')
  if (!valid()) return result
  if(attachment)await bindDraftAfterSave(attachment,'expense',id,attachmentScope,current)
  if (valid()) attempt.acknowledge()
  if(attachmentScope.same(current))expenseDraftAttachment.value=null
  return result
}

const {
  dialogVisible,
  form: expenseForm,
  formRef: expenseFormRef,
  submitting: expenseSubmitting,
  rules: expenseRules,
  openCreate: startExpenseDialog,
  save: saveExpense
} = useCrudDialog({
  // 费用重复提交的确认出口：409 时让用户看过提示后带 confirm_duplicate_expense_id 重试
  api: { create: createExpenseWithAttachment },
  createEmptyForm: () => ({
    category:'', functional_category:'管理费用', amount:0, expense_date:'', description:'',
    // payment_method / payment_status 自 T4 起必填。公司账户=贷 2202 应付，个人垫付=贷 2241
    // 并同时生成垫付明细；垫付须给出真实垫付人与垫付日期（后端强制，二者须同日）。
    payment_method: 'company', advancer_name: '', advance_date: ''
  }),
  // 后端 CreateExpense 会按 payment_method 重新判定状态（垫付=已付、其余=未付），
  // 这里按同一规则给出，避免 payload 与实际落账状态矛盾。
  beforeSubmit: (f) => {
    const isAdvance = f.payment_method === 'private_advance'
    return {
      category: f.category,
      functional_category: f.functional_category,
      amount: f.amount,
      expense_date: f.expense_date,
      description: f.description || '',
      payment_method: f.payment_method || 'company',
      payment_status: isAdvance ? 'paid' : 'unpaid',
      advancer_name: isAdvance ? String(f.advancer_name || '').trim() : null,
      advance_date: isAdvance ? (f.advance_date || f.expense_date) : null,
    }
  },
  rules: {
    expense_date: [{ required: true, message: '请选择日期', trigger: 'change' }],
    category: [{ required: true, message: '请输入类别', trigger: 'blur' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' }
    ],
    advancer_name: [{
      validator: (r, v, cb) => {
        if (expenseForm.value?.payment_method === 'private_advance' && !String(v || '').trim()) {
          return cb(new Error('请填写实际垫付人'))
        }
        return cb()
      },
      trigger: 'blur'
    }]
  },
  createText: result => result?.changes?.replayed ? '已查到上次费用，未重复记账' : '创建成功',
  onSuccess: () => { loadMonthExpense(); return getExpenses() }
})

const handleReverse = async (row) => {
  try {
    const accountId = accountStore.currentAccountId
    const needsRefund = row.has_active_payment === true
    if (needsRefund) {
      try {
        await ElMessageBox.confirm(
          `费用 #${row.id} 有付款记录。只有全部款项已实际退回，才能一并冲销。此操作不会向银行发起退款。`,
          '确认退款情况',
          { confirmButtonText: '已实际退款，一并冲销', cancelButtonText: '取消', type: 'warning' }
        )
      } catch (e) {
        if (e === 'cancel' || e === 'close') return
        throw e
      }
      if (accountId !== accountStore.currentAccountId) return
    }
    const res = await expensesApi.reverseExpense(row.id, needsRefund ? 'refund' : 'reject')
    const data = res?.data || {}
    const pending = data.pending_payments || []
    if (pending.length) {
      const detail = data.pending_summary || pending
        .map(item => `付款 #${item.id}（${item.amount} 元）`).join('、')
      ElMessage.warning({
        message: `费用已冲红，但已付款 ${data.pending_funds} 元仍需处理：${detail}。`
          + '请在资金流水页冲红对应付款，或按实际退款登记。',
        duration: 8000
      })
    } else {
      ElMessage.success(data.reversed_payment_ids?.length
        ? `费用已冲红，已一并冲销 ${data.reversed_payment_ids.length} 笔付款`
        : '费用已冲红')
    }
    reloadAll()
  } catch (e) { handleError(e, { defaultMsg:'冲红失败' }) }
}

const openPaymentDialog = async (row) => {
  paymentTarget.value = row
  paymentForm.value = {
    amount: Number(row.amount) || 0,
    payment_date: nowLocal(),
    payment_method: 'company',
    advancer_name: '',
    bank_account_id: null,
    // 费用付款不涉及代扣个税；PaymentCreate 必填，显式传 0
    withholding_tax_amount: 0,
    description: `费用 ${row.category} 付款`
  }
  paymentRequestId.value = newRequestId()
  await loadBankAccounts()
  paymentFormRef.value?.clearValidate?.()
  paymentDialogVisible.value = true
}

const confirmPayment = async () => {
  if (paymentSubmitting.value) return
  if (paymentFormRef.value) {
    const valid = await paymentFormRef.value.validate().then(() => true).catch(() => false)
    if (!valid) return
  }
  paymentSubmitting.value = true
  try {
    const payload = { ...paymentForm.value }
    if (payload.payment_method !== 'private_advance') delete payload.advancer_name
    await paymentsApi.createPayment({
      payment_type: 'expense', related_entity_type: 'expense',
      related_entity_id: paymentTarget.value.id,
      idempotency_key: paymentRequestId.value || newRequestId(),
      ...payload
    })
    ElMessage.success('付款成功')
    paymentDialogVisible.value = false
    getExpenses()
  } catch (e) { handleError(e, { defaultMsg: '付款失败' }) }
  finally { paymentSubmitting.value = false }
}

useAccountAwareData(getExpenses, loadMonthExpense, () => gapsRef.value?.refresh?.())
// 深链/刷新直接打开本页时也要有枚举，付款状态才能显示中文（不依赖先访问发票页）
enumsStore.fetchEnums()
</script>

<style scoped>
.gaps-box { margin-bottom: 12px; }
/* 样式已集中到 global.css */
.text-muted { color: var(--text-placeholder); }
</style>
