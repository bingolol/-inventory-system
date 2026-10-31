<template>
  <div>
    <StatCards :items="[
      { label: '本月费用', value: formatMoney(monthTotal), color: 'danger' },
      { label: '筛选合计', value: formatMoney(totalAmount), color: 'primary' },
      { label: '记录数', value: expenses.length + ' 笔', color: 'success' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="费用管理">
          <template #actions>
            <el-button type="primary" @click="openCreateDialog">
              <el-icon><Plus /></el-icon> 新增费用
            </el-button>
          </template>
        </PageHeader>
      </template>
      <FilterBar @search="getExpenses" @reset="resetFilter">
        <el-select v-model="filterForm.year" placeholder="年份" clearable style="width:120px;">
          <el-option v-for="y in years" :key="y" :label="y" :value="y" />
        </el-select>
        <template #extra-actions>
          <el-button size="small" @click="$router.push('/funds/transactions?tab=payment')"><el-icon><Plus /></el-icon> 付款管理</el-button>
        </template>
      </FilterBar>
      <el-table :data="expenses" stripe style="width:100%" v-loading="loading">
        <template #empty>
          <el-empty description="暂无费用记录" />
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
        <el-table-column prop="description" label="描述" min-width="160">
          <template #default="{ row }">{{ row.description || '-' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="220" align="center">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'edit', label: '编辑', type: 'primary' },
              { key: 'pay', label: '付款', type: 'danger', show: row.payment_status !== 'paid' },
              { key: 'reverse', label: '冲红', type: 'danger', confirm: '确定冲红此费用？' }
            ]" @click="(key) => {
              if (key === 'edit') editExpense(row)
              else if (key === 'pay') openPaymentDialog(row)
              else if (key === 'reverse') handleReverse(row)
            }" />
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="currentExpenseId?'编辑费用':'新增费用'" width="500px">
      <el-form :model="expenseForm" :rules="expenseRules" ref="expenseFormRef" label-width="0">
        <FormGroup title="费用信息" color="primary">
          <FormField label="日期" prop="expense_date"><el-date-picker v-model="expenseForm.expense_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="类别" prop="category"><el-input v-model="expenseForm.category" placeholder="如 办公用品" /></FormField>
          <FormField label="功能分类"><el-select v-model="expenseForm.functional_category" style="width:100%"><el-option label="管理费用" value="管理费用" /><el-option label="销售费用" value="销售费用" /><el-option label="财务费用" value="财务费用" /><el-option label="税金及附加" value="税金及附加" /></el-select></FormField>
          <FormField label="金额" prop="amount"><el-input v-model.number="expenseForm.amount" /></FormField>
          <FormField label="描述"><el-input v-model="expenseForm.description" type="textarea" :rows="2" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="dialogVisible=false">取消</el-button><el-button type="primary" :loading="expenseSubmitting" @click="saveExpense">{{ currentExpenseId?'更新':'保存' }}</el-button></template>
    </el-dialog>

    <el-dialog v-model="paymentDialogVisible" title="费用付款" width="460px">
      <el-form :model="paymentForm" :rules="paymentRules" ref="paymentFormRef" label-width="0" v-if="paymentTarget">
        <FormGroup :title="`费用 ${paymentTarget.category}, 金额 ¥${formatMoney(paymentTarget.amount)}`" color="danger">
          <FormField label="付款金额" prop="amount"><el-input v-model.number="paymentForm.amount" /></FormField>
          <FormField label="付款日期" prop="payment_date"><el-date-picker v-model="paymentForm.payment_date" type="date" value-format="YYYY-MM-DDTHH:mm:ss" style="width:100%;" /></FormField>
          <FormField label="方式"><el-select v-model="paymentForm.payment_method" style="width:100%"><el-option label="公司账户" value="company" /><el-option label="个人垫付" value="private_advance" /></el-select></FormField>
          <FormField v-if="paymentForm.payment_method==='private_advance'" label="实际垫付人" prop="advancer_name"><el-input v-model="paymentForm.advancer_name" placeholder="必须填写真实垫付人姓名" /></FormField>
          <FormField v-if="paymentForm.payment_method!=='private_advance'" label="银行账户"><el-select v-model="paymentForm.bank_account_id" clearable style="width:100%" placeholder="选填"><el-option v-for="ba in bankAccounts" :key="ba.id" :label="ba.bank_name" :value="ba.id" /></el-select></FormField>
          <FormField label="描述"><el-input v-model="paymentForm.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="paymentDialogVisible=false">取消</el-button><el-button type="danger" :loading="paymentSubmitting" @click="confirmPayment">确认付款</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import expensesApi from '../api/expenses'
import paymentsApi from '../api/payments'
import { formatMoney, formatDate } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { useBankAccounts } from '../composables/useBankAccounts'
import { useMonthTotal } from '../composables/useMonthTotal'
import { useEnumsStore } from '../stores/enums'
import { handleError } from '../utils/errorHandler'
import { generateYears, nowLocal } from '../utils/date'
import { newRequestId } from '../utils/requestId'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatusTag from '../components/StatusTag.vue'
import ActionColumn from '../components/ActionColumn.vue'

const enumsStore = useEnumsStore()
// 枚举未就绪时不渲染原始 payment_status（unpaid 等英文），避免列表先返回时闪一下
const enumsReady = computed(() => enumsStore.loaded && !!enumsStore.enums)
const expenses = ref([])
const loading = ref(false)
const years = ref([])
const filterForm = ref({ year: '' })

const { bankAccounts, loadBankAccounts } = useBankAccounts()
const paymentDialogVisible = ref(false)
const paymentTarget = ref(null)
const paymentForm = ref({ amount: 0, payment_date: '', payment_method: 'company', advancer_name: '', bank_account_id: null, description: '' })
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

const totalAmount = computed(() => expenses.value.reduce((s,e) => s+(Number(e.amount)||0), 0))
const monthTotal = useMonthTotal(expenses, 'expense_date')

const getExpenses = async () => {
  loading.value = true
  try {
    const params = {}
    if (filterForm.value.year) params.year = filterForm.value.year
    const r = await expensesApi.getExpenses(params)
    expenses.value = r?.items || []
  } catch (e) { handleError(e, { defaultMsg:'获取费用列表失败' }); expenses.value = [] }
  finally { loading.value = false }
}

const resetFilter = () => { filterForm.value = { year: '' }; getExpenses() }

const {
  dialogVisible,
  editingId: currentExpenseId,
  form: expenseForm,
  formRef: expenseFormRef,
  submitting: expenseSubmitting,
  rules: expenseRules,
  openCreate: openCreateDialog,
  openEdit: editExpense,
  save: saveExpense
} = useCrudDialog({
  api: { create: expensesApi.createExpense, update: expensesApi.updateExpense },
  createEmptyForm: () => ({ category:'', functional_category:'管理费用', amount:0, expense_date:'', description:'' }),
  rules: {
    expense_date: [{ required: true, message: '请选择日期', trigger: 'change' }],
    category: [{ required: true, message: '请输入类别', trigger: 'blur' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' }
    ]
  },
  mapEdit: (e) => ({ category:e.category, functional_category:e.functional_category||'管理费用', amount:e.amount, expense_date:e.expense_date, description:e.description||'' }),
  createText: '创建成功',
  editText: '更新成功',
  onSuccess: () => getExpenses()
})

const handleReverse = async (row) => {
  try { await expensesApi.reverseExpense(row.id); ElMessage.success('费用已冲红'); getExpenses() }
  catch (e) { handleError(e, { defaultMsg:'冲红失败' }) }
}

const openPaymentDialog = async (row) => {
  paymentTarget.value = row
  paymentForm.value = {
    amount: Number(row.amount) || 0,
    payment_date: nowLocal(),
    payment_method: 'company',
    advancer_name: '',
    bank_account_id: null,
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
      client_request_id: paymentRequestId.value || newRequestId(),
      ...payload
    })
    ElMessage.success('付款成功')
    paymentDialogVisible.value = false
    getExpenses()
  } catch (e) { handleError(e, { defaultMsg: '付款失败' }) }
  finally { paymentSubmitting.value = false }
}

useAccountAwareData(getExpenses)
// 深链/刷新直接打开本页时也要有枚举，付款状态才能显示中文（不依赖先访问发票页）
enumsStore.fetchEnums()
</script>

<style scoped>
/* 样式已集中到 global.css */
.text-muted { color: var(--text-placeholder); }
</style>
