<template>
  <div>
    <StatCards :items="[
      { label: mode==='receipt'?'本月收款':'本月付款', value: formatMoney(monthTotal), color: mode==='receipt'?'success':'danger' },
      { label: '筛选合计', value: formatMoney(totalAmount), color: 'primary' },
      { label: '记录数', value: items.length + ' 笔' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="资金流水">
          <template #actions>
            <div style="display:flex;gap:8px;align-items:center;">
              <el-radio-group v-model="mode" @change="onModeChange">
                <el-radio value="receipt">收款</el-radio>
                <el-radio value="payment">付款</el-radio>
              </el-radio-group>
              <el-button type="primary" @click="openCreateDialog"><el-icon><Plus /></el-icon> 新增{{ mode==='receipt'?'收款':'付款' }}</el-button>
            </div>
          </template>
        </PageHeader>
      </template>
      <el-table :data="items" stripe style="width:100%" v-loading="loading">
        <template #empty><el-empty :description="`暂无${mode==='receipt'?'收款':'付款'}记录`" /></template>
        <el-table-column :prop="mode==='receipt'?'receipt_date':'payment_date'" label="日期" min-width="110">
          <template #default="{ row }">{{ formatDate(mode==='receipt'?row.receipt_date:row.payment_date) }}</template>
        </el-table-column>
        <el-table-column :label="mode==='receipt'?'收款类型':'付款类型'" min-width="100">
          <template #default="{ row }"><el-tag size="small">{{ mode==='receipt'?row.receipt_type:row.payment_type }}</el-tag></template>
        </el-table-column>
        <el-table-column v-if="mode==='payment'" label="税种/属期" min-width="140">
          <template #default="{ row }">
            <span v-if="row.tax_type">{{ taxTypeLabels[row.tax_type] || row.tax_type }} {{ row.tax_period || '' }}</span>
            <el-tag v-else-if="row.payment_type==='tax'" size="small" type="warning">未归属</el-tag>
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="金额" min-width="120" align="right">
          <template #default="{ row }"><span class="money" :style="{color:mode==='receipt'?'var(--success)':'var(--danger)'}">{{ mode==='receipt'?'+':'-' }}{{ formatMoney(row.amount) }}</span></template>
        </el-table-column>
        <el-table-column :prop="mode==='receipt'?'receipt_method':'payment_method'" label="方式" min-width="80" align="center">
          <template #default="{ row }"><StatusTag :status="mode==='receipt'?row.receipt_method:row.payment_method" :type="mode==='receipt'?'receipt_method':'payment_method'" /></template>
        </el-table-column>
        <el-table-column prop="description" label="描述" min-width="200" />
        <el-table-column prop="created_at" label="创建时间" min-width="130">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="120" align="center">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'reverse', label: '冲红', type: 'danger', confirm: `确定冲红此${mode==='receipt'?'收款':'付款'}？` }
            ]" @click="(key) => { if (key === 'reverse') handleReverse(row) }" />
          </template>
        </el-table-column>
      </el-table>
      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="total"
          :page-sizes="[20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="onCurrentChange"
          @size-change="onSizeChange"
        />
      </div>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="`新增${mode==='receipt'?'收款':'付款'}`" width="500px">
      <el-form :model="form" :rules="rules" ref="formRef" label-width="0">
        <FormGroup :title="`${mode==='receipt'?'收款':'付款'}信息`" :color="mode==='receipt'?'success':'danger'">
          <FormField :label="`${mode==='receipt'?'收款':'付款'}日期`" label-width="80px" prop="date"><el-date-picker v-model="form.date" type="date" value-format="YYYY-MM-DDTHH:mm:ss" style="width:100%;" /></FormField>
          <FormField :label="`${mode==='receipt'?'收款':'付款'}金额`" label-width="80px" prop="amount"><el-input v-model.number="form.amount" /></FormField>
          <FormField :label="`${mode==='receipt'?'收款':'付款'}类型`" label-width="80px"><el-select v-model="form.entity_type" style="width:100%" @change="form.related_entity_id = null">
            <el-option v-for="opt in entityTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select></FormField>
          <FormField v-if="mode==='receipt'" label="客户（筛选）" label-width="80px">
            <el-select v-model="customerFilter" filterable clearable style="width:100%" placeholder="选客户后只显示其未结清销售单" @change="onCustomerFilterChange">
              <el-option v-for="c in customers" :key="c.id" :label="c.name" :value="c.name" />
            </el-select>
          </FormField>
          <FormField label="关联单据" label-width="80px" prop="related_entity_id" v-if="showRelatedSelect"><el-select v-model="form.related_entity_id" filterable style="width:100%" :placeholder="`选择${relatedLabel}`"><el-option v-for="ref in references" :key="ref.key" :label="ref.label" :value="ref.id" /></el-select></FormField>
          <template v-if="mode==='payment' && form.entity_type==='tax'">
            <FormField label="缴款税种" label-width="80px">
              <el-select v-model="form.tax_type" style="width:100%">
                <el-option label="增值税" value="vat" />
                <el-option label="附加税" value="surcharge" />
                <el-option label="企业所得税" value="income_tax" />
              </el-select>
            </FormField>
            <FormField label="缴款属期" label-width="80px" prop="tax_period">
              <el-input v-model="form.tax_period" placeholder="如 2026-Q3 或 2026-09" />
            </FormField>
            <div class="form-hint">缴款金额必须等于申报快照的应缴未缴额；先申报，后缴款。</div>
          </template>
          <FormField label="结算方式" label-width="80px"><el-select v-model="form.method" style="width:100%"><el-option label="公司账户" value="company" /><el-option label="个人垫付" value="private_advance" /></el-select></FormField>
          <FormField label="银行账户" label-width="80px"><el-select v-model="form.bank_account_id" clearable style="width:100%" placeholder="选择银行账户（可选）"><el-option v-for="ba in bankAccounts" :key="ba.id" :label="ba.bank_name" :value="ba.id" /></el-select></FormField>
          <FormField label="描述" label-width="80px"><el-input v-model="form.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="dialogVisible=false">取消</el-button><el-button type="primary" :loading="submitting" @click="save">保存</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatusTag from '../components/StatusTag.vue'
import ActionColumn from '../components/ActionColumn.vue'
import receiptsApi from '../api/receipts'
import paymentsApi from '../api/payments'
import ordersApi from '../api/orders'
import expensesApi from '../api/expenses'
import partnersApi from '../api/partners'
import { formatMoney, formatDate, formatDateTime } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { usePagination } from '../composables/usePagination'
import { useBankAccounts } from '../composables/useBankAccounts'
import { useMonthTotal } from '../composables/useMonthTotal'
import { handleError } from '../utils/errorHandler'
import { nowLocal } from '../utils/date'

const route = useRoute()
const mode = ref(route.query.tab === 'payment' ? 'payment' : 'receipt')
const items = ref([])
const saleReferences = ref([])
const purchaseReferences = ref([])
const expenseReferences = ref([])
const { bankAccounts, loadBankAccounts } = useBankAccounts()
const customers = ref([])
const customerFilter = ref(null)
const loading = ref(false)

function createEmptyForm() {
  return {
    date: nowLocal(),
    amount: 0,
    entity_type: mode.value === 'receipt' ? 'sale' : 'purchase',
    related_entity_id: null,
    method: 'company',
    bank_account_id: null,
    tax_type: 'vat',
    tax_period: '',
    description: ''
  }
}

const entityTypeOptions = computed(() => {
  if (mode.value === 'receipt') return [{ label: '销售收款', value: 'sale' }]
  return [
    { label: '采购付款', value: 'purchase' },
    { label: '费用付款', value: 'expense' },
    { label: '工资', value: 'salary' },
    { label: '缴税', value: 'tax' },
  ]
})

const taxTypeLabels = { vat: '增值税', surcharge: '附加税', income_tax: '企业所得税', iit: '个人所得税' }

const api = computed(() => mode.value === 'receipt' ? receiptsApi : paymentsApi)
const dateField = computed(() => mode.value === 'receipt' ? 'receipt_date' : 'payment_date')
const typeField = computed(() => mode.value === 'receipt' ? 'receipt_type' : 'payment_type')
const methodField = computed(() => mode.value === 'receipt' ? 'receipt_method' : 'payment_method')

const references = computed(() => {
  if (mode.value === 'receipt') return saleReferences.value
  if (form.value.entity_type === 'purchase') return purchaseReferences.value
  if (form.value.entity_type === 'expense') return expenseReferences.value
  return []
})

const showRelatedSelect = computed(() => {
  return mode.value === 'receipt' || ['purchase', 'expense'].includes(form.value.entity_type)
})

const relatedLabel = computed(() => {
  if (mode.value === 'receipt') return '销售单'
  if (form.value.entity_type === 'purchase') return '采购单'
  if (form.value.entity_type === 'expense') return '费用'
  return ''
})

const totalAmount = computed(() => items.value.reduce((s, e) => s + (Number(e.amount) || 0), 0))
const monthTotal = useMonthTotal(items, (e) => mode.value === 'receipt' ? e.receipt_date : e.payment_date)

const loadItems = async () => {
  loading.value = true
  try {
    const apiFn = mode.value === 'receipt' ? receiptsApi.getReceipts : paymentsApi.getPayments
    const r = await apiFn({ page: page.value, page_size: pageSize.value })
    items.value = r?.items || []
    setTotal(r?.total || 0)
  } catch (e) { handleError(e, { defaultMsg: `获取${mode.value==='receipt'?'收款':'付款'}列表失败` }); items.value = []; setTotal(0) }
  finally { loading.value = false }
}

// 分页状态统一走 usePagination：翻页/改页大小后自动重新加载，onSizeChange 会先重置页码
const { page, pageSize, total, onCurrentChange, onSizeChange, resetPage, setTotal } = usePagination({ defaultPageSize: 20, onPageChange: loadItems })

const loadReferences = async () => {
  try {
    if (mode.value === 'receipt') {
      await loadSaleReferences()
      loadCustomers()
    } else {
      const [poR, expR] = await Promise.all([
        ordersApi.getPurchases({ limit: 200, status: 'completed' }),
        expensesApi.getExpenses({ limit: 200 })
      ])
      purchaseReferences.value = (poR?.items || []).filter(o => o.payment_status === 'unpaid').map(o => ({ id: o.id, key: `purchase-${o.id}`, label: `${o.order_no} - ¥${o.total_price}` }))
      expenseReferences.value = (expR?.items || []).filter(e => e.payment_status === 'unpaid').map(e => ({ id: e.id, key: `expense-${e.id}`, label: `${e.category} - ¥${e.amount}` }))
    }
  } catch (e) { ElMessage.warning('关联单据加载失败，部分参考选项不可用') }
  loadBankAccounts()
}

// A3 收款找单：选客户后由后端过滤其未结清销售单（避免 200 条截断漏单）
async function loadSaleReferences(customerName) {
  const params = customerName
    ? { limit: 200, status: 'completed', customer_name: customerName, payment_status: 'unpaid' }
    : { limit: 200, status: 'completed' }
  const r = await ordersApi.getSales(params)
  saleReferences.value = (r?.items || []).filter(o => o.payment_status === 'unpaid')
    .map(o => ({ id: o.id, key: `sale-${o.id}`, label: `${o.order_no} - ¥${o.total_price}` }))
}

async function onCustomerFilterChange(name) {
  form.value.related_entity_id = null
  try {
    await loadSaleReferences(name || null)
  } catch (e) { handleError(e, { defaultMsg: '按客户查询销售单失败', feedback: 'silent' }) }
}

async function loadCustomers() {
  try {
    const r = await partnersApi.getCustomers({ page: 1, page_size: 1000 })
    customers.value = r?.items || r || []
  } catch (e) { customers.value = [] }
}

// 原 save 的 payload 组装原样保留：字段名按收款/付款模式映射后端契约
const buildPayload = (f) => {
  const payload = {
    [dateField.value]: f.date,
    amount: f.amount,
    [typeField.value]: f.entity_type,
    [methodField.value]: f.method,
    bank_account_id: f.bank_account_id,
    description: f.description,
  }
  if (mode.value === 'receipt') {
    payload.related_entity_type = 'sale_order'
    payload.related_entity_id = f.related_entity_id
  } else {
    if (f.entity_type === 'purchase') {
      payload.related_entity_type = 'purchase_order'
      payload.related_entity_id = f.related_entity_id
    } else if (f.entity_type === 'expense') {
      payload.related_entity_type = 'expense'
      payload.related_entity_id = f.related_entity_id
    } else if (f.entity_type === 'tax') {
      payload.related_entity_type = 'tax_payable'
      payload.related_entity_id = f.related_entity_id || 0
      payload.tax_type = f.tax_type
      payload.tax_period = f.tax_period
    } else if (f.entity_type === 'salary') {
      payload.related_entity_type = 'expense'
      payload.related_entity_id = f.related_entity_id || 0
    }
  }
  return payload
}

// 新增弹窗统一走 useCrudDialog：create 按当前 mode 分发到 createReceipt / createPayment
const createFundRecord = (payload) => (
  mode.value === 'receipt' ? receiptsApi.createReceipt(payload) : paymentsApi.createPayment(payload)
)

const {
  dialogVisible,
  form,
  formRef,
  submitting,
  rules,
  openCreate,
  save
} = useCrudDialog({
  api: { create: createFundRecord },
  createEmptyForm,
  // 校验镜像后端必填：日期必填、金额必填且 > 0；付款关联采购/费用单时必选单据
  rules: {
    date: [{ required: true, message: '请选择日期', trigger: 'change' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' }
    ],
    related_entity_id: [{
      validator: (r, v, cb) => {
        if (mode.value === 'payment' && ['purchase', 'expense'].includes(form.value.entity_type) && !v) cb(new Error('请选择关联单据'))
        else cb()
      },
      trigger: 'change'
    }],
    tax_period: [{
      validator: (r, v, cb) => {
        if (mode.value === 'payment' && form.value.entity_type === 'tax' && !v) cb(new Error('请填写缴款属期'))
        else cb()
      },
      trigger: 'blur'
    }]
  },
  beforeSubmit: buildPayload,
  createText: '创建成功',
  onSuccess: () => loadItems()
})

const onModeChange = () => {
  form.value = createEmptyForm()
  customerFilter.value = null
  resetPage()
  loadItems()
}

const openCreateDialog = () => {
  openCreate()
  customerFilter.value = null
  loadReferences()
}

const handleReverse = async (row) => {
  try {
    if (mode.value === 'receipt') {
      await receiptsApi.reverseReceipt(row.id)
    } else {
      await paymentsApi.reversePayment(row.id)
    }
    ElMessage.success(`${mode.value==='receipt'?'收款':'付款'}已冲红`)
    loadItems()
  } catch (e) { handleError(e, { defaultMsg: '冲红失败' }) }
}

useAccountAwareData(() => { loadItems() })
</script>

<style scoped>
/* 样式已集中到 global.css */
.text-muted { color: var(--text-placeholder); }
.form-hint { margin: -4px 0 12px 80px; font-size: 12px; color: var(--text-placeholder); }
</style>
