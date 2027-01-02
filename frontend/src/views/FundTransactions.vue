<template>
  <div>
    <el-card v-if="sourceFocusId" shadow="never" data-testid="fund-source-focus" style="margin-bottom:12px;">
      <template #header><strong v-if="sourceFocusCurrent">原{{ sourceFocusMode === 'receipt' ? '收款' : '付款' }}单 #{{ sourceFocusId }}</strong><strong v-else>原单链接已失效</strong></template>
      <div v-if="!sourceFocusCurrent">账套或登录会话已变化。请返回当前银行流水重新选择原单，不能把原单编号用于另一个账本。</div>
      <div v-else-if="sourceFocus.status.value === 'success'">
        <span>日期：{{ formatDate(sourceFocusMode === 'receipt' ? sourceFocus.data.value.receipt_date : sourceFocus.data.value.payment_date) }}</span>
        <span style="margin-left:12px;">原业务金额：{{ moneyText(sourceFocus.data.value.amount) }}</span>
        <p>原单摘要：{{ sourceFocus.data.value.description || '未登记' }}</p>
        <p>已按当前账套、原单编号读取记录。请核对原流水与对应凭证，不要重复办理资金冲红。</p>
      </div>
      <div v-else-if="sourceFocus.status.value === RESOURCE_ERROR">
        原单读取失败，不代表原单不存在或可重新登记。
        <el-button size="small" @click="sourceFocus.reload()">重新读取原单</el-button>
      </div>
      <div v-else>正在读取对应原单…</div>
    </el-card>
    <StatCards :items="[
      { label: mode==='receipt'?'本月收款':'本月付款', value: moneyText(monthTotal), color: mode==='receipt'?'success':'danger' },
      { label: mode==='receipt'?'收款合计':'付款合计', value: moneyText(totalAmount), color: 'primary', subtitle: '全账套净额·后端聚合' },
      { label: '记录数', value: total + ' 笔' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="资金流水" description="这里只登记已发生的收款或付款；银行账单匹配在「银行对账」。" >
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
        <template #empty>
          <ReadFeedback :status="listResource.status.value" empty
            :data-testid="listResource.status.value === RESOURCE_ERROR ? 'fund-list-error' : undefined"
            :error-text="`${mode==='receipt'?'收款':'付款'}列表读取失败，不能当作没有记录`"
            :empty-text="`暂无${mode==='receipt'?'收款':'付款'}记录`" @retry="loadItems" />
        </template>
        <el-table-column :prop="mode==='receipt'?'receipt_date':'payment_date'" label="日期" min-width="110">
          <template #default="{ row }">{{ formatDate(mode==='receipt'?row.receipt_date:row.payment_date) }}</template>
        </el-table-column>
        <el-table-column :label="mode==='receipt'?'收款类型':'付款类型'" min-width="100">
          <template #default="{ row }"><el-tag size="small">{{ mode==='receipt'?row.receipt_type:row.payment_type }}</el-tag></template>
        </el-table-column>
        <el-table-column v-if="mode==='payment'" label="税种/属期" min-width="140">
          <template #default="{ row }">
            <span v-if="row.tax_type">{{ taxTypeLabel(row.tax_type) }} {{ row.tax_period || '' }}</span>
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
        <el-table-column v-if="mode==='payment'" label="垫付人" min-width="100">
          <template #default="{ row }">{{ row.advancer_name || '—' }}</template>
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

    <el-dialog v-model="dialogVisible" :title="`新增${mode==='receipt'?'收款':'付款'}`" width="500px"
      :close-on-click-modal="!submitting && !uncertainReceipt" :close-on-press-escape="!submitting" :show-close="!submitting">
      <el-alert v-if="uncertainReceipt" type="warning" :closable="false" show-icon
        title="没有收到收款结果，银行与原单可能已登记。可核对原次请求，不要另开窗口重复登记。" />
      <el-form class="fund-visual-form" :model="form" :rules="rules" ref="formRef" label-width="0"
        :disabled="submitting || !!uncertainReceipt">
        <FormGroup :title="`${mode==='receipt'?'收款':'付款'}信息`" :color="mode==='receipt'?'success':'danger'">
          <FormField :label="`${mode==='receipt'?'收款':'付款'}日期`" label-width="80px" prop="date"><el-date-picker v-model="form.date" type="date" value-format="YYYY-MM-DDTHH:mm:ss" style="width:100%;" /></FormField>
          <FormField :label="`${mode==='receipt'?'收款':'付款'}金额`" label-width="80px" prop="amount"><el-input v-model.number="form.amount" :readonly="mode==='payment' && form.entity_type==='tax'" /></FormField>
          <FormField :label="`${mode==='receipt'?'收款':'付款'}类型`" label-width="80px"><el-select v-model="form.entity_type" style="width:100%" @change="form.related_entity_id = null">
            <el-option v-for="opt in entityTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select></FormField>
          <FormField v-if="mode==='receipt'" label="客户（筛选）" label-width="80px">
            <el-select v-model="customerFilter" filterable clearable style="width:100%" placeholder="选客户后只显示其待收销售单（未收款与部分收款）" @change="onCustomerFilterChange">
              <el-option v-for="c in customers" :key="c.id" :label="`${c.name}（#${c.id}）`" :value="c.id" />
            </el-select>
          </FormField>
          <FormField label="关联单据" label-width="80px" prop="related_entity_id" v-if="showRelatedSelect"><el-select v-model="form.related_entity_id" filterable style="width:100%" :loading="mode === 'receipt' && salesLoading" :disabled="mode === 'receipt' && salesLoading" :placeholder="`选择${relatedLabel}`"><el-option v-for="ref in references" :key="ref.key" :label="ref.label" :value="ref.id" /></el-select></FormField>
          <el-alert v-if="mode === 'receipt' && salesError" :title="salesError" type="warning" :closable="false" show-icon>
            <el-button link @click="onCustomerFilterChange(customerFilter)">重新读取</el-button>
          </el-alert>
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
            <FormField v-if="declarationStatuses.length > 1" label="申报属期段" label-width="80px">
              <el-select v-model="selectedStatusKey" style="width:100%">
                <el-option v-for="row in declarationStatuses" :key="statusKey(row)" :label="statusOptionLabel(row)" :value="statusKey(row)" />
              </el-select>
            </FormField>
            <div class="tax-status">
              <div v-if="declarationLoading" class="form-hint">正在读取申报快照…</div>
              <template v-else-if="declarationStatus && declarationStatus.status !== '未申报'">
                <div class="tax-status-grid">
                  <span>申报状态</span>
                  <el-tag size="small" :type="declarationStatusTagType">{{ declarationStatus.status }}</el-tag>
                  <span>申报属期</span>
                  <strong>{{ declarationStatus.period }}</strong>
                  <template v-if="declarationStatus.taxpayer_type">
                    <span>纳税人类型</span>
                    <strong>{{ taxpayerTypeLabel(declarationStatus.taxpayer_type) }}</strong>
                  </template>
                  <template v-if="declarationStatus.period_start">
                    <span>申报区间</span>
                    <strong>{{ declarationStatus.period_start }} ~ {{ declarationStatus.period_end }}</strong>
                  </template>
                  <span>申报额</span>
                  <strong>{{ formatMoney(declarationStatus.declared_amount) }}</strong>
                  <span>已缴</span>
                  <strong>{{ formatMoney(declarationStatus.paid_amount) }}</strong>
                  <span>应缴未缴</span>
                  <strong class="tax-remaining">{{ formatMoney(declarationStatus.remaining_amount) }}</strong>
                </div>
                <div v-if="taxDebitLines.length" class="debit-lines">
                  <div class="debit-title">缴款借方科目</div>
                  <div v-for="line in taxDebitLines" :key="line.account_code" class="debit-line">
                    <span>{{ line.account_code }} {{ line.account_name }}</span>
                    <span>{{ formatMoney(line.amount) }}</span>
                  </div>
                </div>
                <div v-if="declarationStatus.unattributed_payment_count" class="form-hint">
                  另有 {{ declarationStatus.unattributed_payment_count }} 笔历史缴款未归属，金额 {{ formatMoney(declarationStatus.unattributed_payment_amount) }}。
                </div>
                <el-alert v-if="declarationError" :title="declarationError" type="warning" :closable="false" show-icon />
              </template>
              <el-alert v-else-if="declarationError" :title="declarationError" type="warning" :closable="false" show-icon />
              <div v-else class="form-hint">填写有效属期后自动带出申报快照、应缴未缴额和借方科目。</div>
            </div>
          </template>
          <FormField label="结算方式" label-width="80px"><el-select v-model="form.method" style="width:100%"><el-option label="公司账户" value="company" /><el-option label="个人垫付" value="private_advance" /></el-select></FormField>
          <FormField v-if="mode==='payment' && form.method==='private_advance'" label="实际垫付人" label-width="80px" prop="advancer_name"><el-input v-model="form.advancer_name" placeholder="必须填写真实垫付人姓名" /></FormField>
          <FormField v-if="mode!=='payment' || form.method!=='private_advance'" label="银行账户" label-width="80px"><el-select v-model="form.bank_account_id" clearable style="width:100%"  :placeholder="desktopVisuals && form.method === 'company' ? '选择本账本实际收付款账户' : '选择银行账户（可选）'"><el-option v-for="ba in bankAccounts" :key="ba.id" :label="ba.bank_name" :value="ba.id" /></el-select></FormField>
          <!-- 代扣个人所得税：工资发放填代扣税额（实发=金额，应发=金额+代扣），
               其余付款填 0。后端不判定起征点，按用户口径落账。 -->
          <FormField v-if="mode==='payment'" label="代扣个税" label-width="80px">
            <el-input-number v-model="form.withholding_tax_amount" :precision="2" :min="0" style="width:100%" controls-position="right" />
            <div class="form-hint">{{ form.entity_type === 'salary' ? '工资：填代扣个税，实发=金额，应发=金额+代扣。' : '非工资付款填 0。' }}</div>
          </FormField>
          <FormField label="描述" label-width="80px"><el-input v-model="form.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <div v-if="desktopVisuals || mode === 'receipt'" class="fund-review" data-testid="fund-save-review">
          <strong>保存前核对{{ mode === 'receipt' ? '已实际到账' : '已实际付款' }}的信息</strong>
          <dl class="fund-review-facts">
            <div v-for="fact in fundReview" :key="fact.label" :class="{ 'fund-review-source': fact.long }">
              <dt>{{ fact.label }}</dt><dd :class="{ 'fund-review-amount': fact.money }">{{ fact.value }}</dd>
            </div>
          </dl>
          <p class="fund-review-effect">保存会正式登记这笔流水。银行账单请到「银行对账」核对。</p>
        </div>
        <el-button :disabled="submitting" @click="dialogVisible=false">{{ uncertainReceipt ? '关闭，稍后查原记录' : '取消' }}</el-button>
        <el-button type="primary" :loading="submitting" @click="save">{{ uncertainReceipt ? '核对原次登记' : '保存' }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { RESOURCE_ERROR } from '../composables/readResource'

const desktopVisuals = useDesktopVisuals()
import StatusTag from '../components/StatusTag.vue'
import ActionColumn from '../components/ActionColumn.vue'
import receiptsApi from '../api/receipts'
import paymentsApi from '../api/payments'
import ordersApi from '../api/orders'
import expensesApi from '../api/expenses'
import partnersApi from '../api/partners'
import { getDeclarationStatus } from '../api/taxDeclaration'
import { formatMoney, formatDate, formatDateTime } from '../utils/format'
import { newRequestId } from '../utils/requestId'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { usePagination } from '../composables/usePagination'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage, decodeFields, DecodeError } from '../composables/readResource'
import { useBankAccounts } from '../composables/useBankAccounts'
import { useEnumsStore } from '../stores/enums'
import { handleError, isResultUnknown, parseError } from '../utils/errorHandler'
import { nowLocal } from '../utils/date'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { readAllPages } from '../composables/readAllPages'

const route = useRoute()
const enumsStore = useEnumsStore()
const mode = ref(route.query.tab === 'payment' ? 'payment' : 'receipt')
const paymentRequestId = ref('')
const receiptRequestId = ref('')
const uncertainReceipt = ref(null)
let dialogAccountId
const accountStore = useAccountStore()
const authStore = useAuthStore()
const sourceFocusMode = computed(() => ['payment','receipt'].includes(route.query.tab) ? route.query.tab : null)
const sourceFocusId = computed(() => {
  const value = Number(route.query.source_id)
  return sourceFocusMode.value && Number.isSafeInteger(value) && value > 0 ? value : null
})
const sourceLedger = () => JSON.stringify([accountStore.instanceId, accountStore.currentAccountId,
  accountStore.currentAccount?.ledger_uid, authStore.username, authStore.sessionRevision])
const sourceBinding = ref(null)
const sourceLink = () => JSON.stringify([sourceFocusId.value, sourceFocusMode.value,
  route.query.source_account, route.query.source_instance, route.query.source_ledger, route.query.source_session])
const sourceScope = () => JSON.stringify([sourceLedger(), sourceLink()])
const sourceFocusCurrent = computed(() => sourceBinding.value === sourceScope() &&
  String(route.query.source_account || '') === String(accountStore.currentAccountId) &&
  String(route.query.source_instance || '') === accountStore.instanceId &&
  String(route.query.source_ledger || '') === (accountStore.currentAccount?.ledger_uid || '') &&
  String(route.query.source_session || '') === String(authStore.sessionRevision ?? ''))
const sourceFocus = httpReadResource({
  key:sourceScope, label:'关联资金原单',
  request:async scope=>{
    if (!sourceFocusCurrent.value) throw new DecodeError('原单链接作用域已经变化')
    if (sourceFocusMode.value === 'receipt') return await receiptsApi.getReceipt(sourceFocusId.value, scope)
    if (sourceFocusMode.value === 'payment') return await paymentsApi.getPayment(sourceFocusId.value, scope)
    throw new DecodeError('缺少当前资金原单类型')
  },
  decode:record=>{
    const receipt = sourceFocusMode.value === 'receipt'
    const dateField = receipt ? 'receipt_date' : 'payment_date'
    const typeField = receipt ? 'receipt_type' : 'payment_type'
    const otherDate = receipt ? 'payment_date' : 'receipt_date'
    const otherType = receipt ? 'payment_type' : 'receipt_type'
    decodeFields(record, { id:'number', account_id:'number', description:'string',
      [dateField]:'string', [typeField]:'string' }, { label:'关联资金原单' })
    const amount = record.amount
    const date = record[dateField]
    // 收付款分别编号；同一个数字ID、同一账套仍不足以证明是正确的资金原件。
    if (record.id !== sourceFocusId.value || String(record.account_id) !== String(accountStore.currentAccountId) ||
        otherDate in record || otherType in record || !record[typeField].trim() ||
        !/^\d{4}-\d{2}-\d{2}T/.test(date) || !Number.isFinite(Date.parse(date)) ||
        !['number','string'].includes(typeof amount) ||
        (typeof amount === 'string' && !amount.trim()) || !Number.isFinite(Number(amount))) {
      throw new DecodeError('返回的资金原单身份、类型、日期或金额与当前核对目标不符')
    }
    return record
  }
})
watch(sourceLink, () => {
  sourceBinding.value = sourceFocusId.value ? sourceScope() : null
  sourceFocus.invalidate()
  if (sourceFocusId.value && sourceFocusCurrent.value) sourceFocus.reload()
}, {immediate:true})
watch(sourceLedger, () => { sourceFocus.invalidate() })
watch(sourceFocusMode, (newMode)=>{if(sourceFocusId.value && mode.value!==newMode){mode.value=newMode; onModeChange()}})
let refVersion = 0
let salesVersion = 0
const salesLoading = ref(false)
const salesError = ref('')
const saleReferences = ref([])
const purchaseReferences = ref([])
const expenseReferences = ref([])
const { bankAccounts, loadBankAccounts } = useBankAccounts()
const customers = ref([])
const customerFilter = ref(null)

function createEmptyForm() {
  return {
    date: nowLocal(),
    amount: 0,
    entity_type: mode.value === 'receipt' ? 'sale' : 'purchase',
    related_entity_id: null,
    method: 'company',
    advancer_name: '',
    bank_account_id: null,
    tax_type: 'vat',
    tax_period: '',
    // 代扣个人所得税：仅工资发放会用到（实发=金额，应发=金额+代扣），
    // 其余付款为 0。T4 起后端无默认值，必须显式给出。
    withholding_tax_amount: 0,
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

// 缴款税种标签唯一出处 /api/enums 的 payment_tax_type（backend/enums.PaymentTaxType）。
// 与知识规则目标域取值不同（income_tax vs cit），这里只认缴款域。
const taxTypeLabel = (key) => enumsStore.getLabel('payment_tax_type', key) || key

const declarationStatuses = ref([])
const selectedStatusKey = ref('')
const declarationLoading = ref(false)
const declarationError = ref('')
let declarationRequestId = 0

const taxpayerTypeLabels = { small_scale: '小规模纳税人', general: '一般纳税人' }
const taxpayerTypeLabel = (type) => taxpayerTypeLabels[type] || type || ''
const statusKey = (row) => [row?.period, row?.taxpayer_type || '', row?.period_start || '', row?.period_end || ''].join('|')
const statusOptionLabel = (row) => {
  const parts = [row.period]
  if (row.taxpayer_type) parts.push(taxpayerTypeLabel(row.taxpayer_type))
  if (row.period_start && row.period_end) parts.push(`${row.period_start}~${row.period_end}`)
  parts.push(row.status)
  if (row.remaining_amount !== null && row.remaining_amount !== undefined) {
    parts.push(`应缴 ${formatMoney(row.remaining_amount)}`)
  }
  return parts.join(' · ')
}

const declarationStatus = computed(() => (
  declarationStatuses.value.find(row => statusKey(row) === selectedStatusKey.value)
  || declarationStatuses.value[0]
  || null
))

const isValidTaxPeriod = (period) => /^\d{4}-(0[1-9]|1[0-2]|Q[1-4])$/.test(period)

const resetDeclarationStatus = () => {
  declarationRequestId += 1
  declarationStatuses.value = []
  selectedStatusKey.value = ''
  declarationLoading.value = false
  declarationError.value = ''
}

const applyDeclarationStatus = () => {
  const status = declarationStatus.value
  declarationError.value = ''
  if (!status) {
    form.value.amount = 0
    if (declarationStatuses.value.length) declarationError.value = '没有读取到申报状态，请稍后重试'
    return
  }
  if (status.status === '未申报') {
    form.value.amount = 0
    declarationError.value = '该属期还没有申报快照，请先完成申报再缴款'
    return
  }
  if (status.status === '已缴清') {
    form.value.amount = 0
    declarationError.value = '该属期已缴清，无需重复缴款'
    return
  }
  const paid = Number(status.paid_amount)
  if (paid > 0) {
    form.value.amount = 0
    declarationError.value = '该属期已有归属缴款，不能重复缴款；请先红冲原缴款'
    return
  }
  const remaining = taxRemaining.value
  if (remaining !== null && remaining > 0) {
    form.value.amount = remaining
  } else {
    form.value.amount = 0
    declarationError.value = '该属期已缴清，无需重复缴款'
  }
}

const loadDeclarationStatus = async () => {
  const requestId = ++declarationRequestId
  declarationStatuses.value = []
  selectedStatusKey.value = ''
  declarationError.value = ''
  if (mode.value !== 'payment' || form.value.entity_type !== 'tax') return
  const period = String(form.value.tax_period || '').trim()
  if (!isValidTaxPeriod(period)) return
  declarationLoading.value = true
  try {
    const response = await getDeclarationStatus(period, form.value.tax_type)
    if (requestId !== declarationRequestId) return
    const rows = (Array.isArray(response) ? response : [response])
      .filter(row => row && (!row.tax_type || row.tax_type === form.value.tax_type))
    declarationStatuses.value = rows
    if (!rows.length) {
      form.value.amount = 0
      declarationError.value = '没有读取到申报状态，请稍后重试'
      return
    }
    const preferred = rows.find(row => row.status !== '已缴清' && Number(row.remaining_amount) > 0) || rows[0]
    selectedStatusKey.value = statusKey(preferred)
    applyDeclarationStatus()
  } catch (e) {
    if (requestId !== declarationRequestId) return
    declarationStatuses.value = []
    selectedStatusKey.value = ''
    form.value.amount = 0
    declarationError.value = '申报状态读取失败，请稍后重试'
    handleError(e, { defaultMsg: '读取申报状态失败', feedback: 'silent' })
  } finally {
    if (requestId === declarationRequestId) declarationLoading.value = false
  }
}

const taxRemaining = computed(() => {
  const raw = declarationStatus.value?.remaining_amount
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
})
const toCents = (value) => Math.round(Number(value) * 100)
const taxDebitLines = computed(() => declarationStatus.value?.debit_lines || [])
const declarationStatusTagType = computed(() => {
  if (declarationStatus.value?.status === '已缴清') return 'success'
  if (declarationStatus.value?.status === '已申报未缴') return 'warning'
  return 'info'
})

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

const totalAmount = computed(() => {
  const raw = summary.value && summary.value.amount_total
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
})
const monthTotal = computed(() => {
  const raw = summary.value && summary.value.month_total
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
})

// #180：合计一律读后端按整个账套聚合的 summary（amount_total 全量净额、
// month_total 本自然月净额，冲红为负记录天然抵减）；前端不得对 items
// （当前页，默认 20 条）filter+reduce 推算期间合计。缺值显示占位符。
function moneyText(value) {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  return Number.isNaN(numeric) ? '—' : formatMoney(numeric)
}

// 收款/付款列表：读取走取数资源，失败与空严格分开。
// 合计只读后端按整个账套聚合的 summary，前端不对当前页 items 求和（#180）。
const listRequest = () => {
  const apiFn = mode.value === 'receipt' ? receiptsApi.getReceipts : paymentsApi.getPayments
  return apiFn({ page: page.value, page_size: pageSize.value })
}
const listResource = httpReadResource({
  request: () => listRequest(),
  decode: (raw) => decodePage(raw, { label: mode.value === 'receipt' ? '收款列表' : '付款列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${mode.value}|${page.value}|${pageSize.value}`,
  label: '收付款列表',
})
const items = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
// 后端聚合的列表合计（#180）：amount_total 全量净额、month_total 本自然月净额
const summary = computed(() => (listResource.status.value === 'success' ? listResource.data.value.raw.summary ?? null : null))
const loading = computed(() => listResource.status.value === 'loading')

const loadItems = async () => {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: `获取${mode.value==='receipt'?'收款':'付款'}列表失败` })
    setTotal(0)
    return
  }
  setTotal(listResource.data.value.total ?? 0)
}

// 分页状态统一走 usePagination：翻页/改页大小后自动重新加载，onSizeChange 会先重置页码
const { page, pageSize, total, onCurrentChange, onSizeChange, resetPage, setTotal } = usePagination({ defaultPageSize: 20, onPageChange: loadItems })

async function readPurchaseReferencePage(params) {
  const purchasePageResponse = await ordersApi.getPurchases(params)
  return { items: purchasePageResponse.items, total: purchasePageResponse.total }
}

const loadReferences = async () => {
  const version = ++refVersion
  const accountId = accountStore.currentAccountId
  const requestedMode = mode.value
  const isCurrent = () => version === refVersion && accountId === accountStore.currentAccountId
    && requestedMode === mode.value && dialogVisible.value
  loadBankAccounts()
  try {
    if (requestedMode === 'receipt') {
      customers.value = []
      const customerLoad = readAllPages(partnersApi.getCustomers, {}, isCurrent)
      await Promise.all([
        loadSaleReferences(customerFilter.value),
        customerLoad.then(rows => { if (isCurrent()) customers.value = rows }),
      ])
    } else {
      purchaseReferences.value = []
      expenseReferences.value = []
      const [purchases, expenses] = await Promise.all([
        readAllPages(readPurchaseReferencePage, { status: 'completed' }, isCurrent),
        readAllPages(expensesApi.getExpenses, {}, isCurrent),
      ])
      if (!isCurrent()) return
      purchaseReferences.value = purchases.filter(o => o.payment_status !== 'paid').map(o => ({ id: o.id, key: `purchase-${o.id}`, label: `${o.order_no} - ¥${o.total_price}` }))
      expenseReferences.value = expenses.filter(e => e.payment_status !== 'paid' && !e.is_reversed).map(e => ({ id: e.id, key: `expense-${e.id}`, label: `${e.category} - ¥${e.amount}（#${e.id}）` }))
    }
  } catch (e) {
    if (isCurrent()) handleError(e, { defaultMsg: '关联单据加载失败，请重新打开后再试' })
  }
}

// #179 待收子集（未收款 + 部分收款）：取值经 /api/enums 来自 enums.py 真相源，
// 这里不散写状态字面量清单（护栏 G-33 的判据正好会拦住注释里的抄本）。
const pendingReceiptStatuses = computed(() => enumsStore.getValues('pending_receipt_payment_status'))

async function loadSaleReferences(customerId) {
  const version = ++salesVersion
  const accountId = accountStore.currentAccountId
  const isCurrent = () => version === salesVersion && accountId === accountStore.currentAccountId
    && (customerFilter.value || null) === customerId && mode.value === 'receipt' && dialogVisible.value
  saleReferences.value = []
  salesError.value = ''
  salesLoading.value = true
  try {
    if (!pendingReceiptStatuses.value.length) await enumsStore.fetchEnums()
    if (!isCurrent()) return
    const statuses = pendingReceiptStatuses.value
    if (!statuses.length) throw new Error('未取得待收状态')
    const params = { status: 'completed', payment_status: statuses.join(','), include_receivable: true }
    if (customerId != null) params.customer_id = customerId
    const orders = await readAllPages(ordersApi.getSales, params, isCurrent)
    if (!isCurrent()) return
    saleReferences.value = orders.filter(o => statuses.includes(o.payment_status)
      && (customerId == null || o.customer_id === customerId))
      .map(o => {
        const customer = o.customer_id == null ? '散客' : `${o.customer_name || '客户'}（#${o.customer_id}）`
        const remaining = o.remaining_receivable == null ? '待核对' : `¥${formatMoney(o.remaining_receivable)}`
        return {
          id: o.id, key: `sale-${o.id}`, customerId: o.customer_id, customer, remaining,
          label: `${o.order_no} · ${customer} · 原单 ¥${formatMoney(o.total_price)} · 剩余 ${remaining}（${enumsStore.getLabel('payment_status', o.payment_status)}）`
        }
      })
  } catch (error) {
    if (isCurrent()) {
      salesError.value = '待收销售单读取失败，请重新读取后选择。'
      handleError(error, { defaultMsg: salesError.value, feedback: 'silent' })
    }
  } finally {
    if (isCurrent()) salesLoading.value = false
  }
}

function onCustomerFilterChange(customerId) {
  form.value.related_entity_id = null
  return loadSaleReferences(customerId || null)
}

// 原 save 的 payload 组装原样保留：字段名按收款/付款模式映射后端契约
const fundReview = computed(() => {
  const selectedBank = bankAccounts.value.find(row => row.id === form.value.bank_account_id)
  const selectedOrder = references.value.find(row => row.id === form.value.related_entity_id)
  const facts = [
    { label: '金额', value: form.value.amount > 0 ? `¥${formatMoney(form.value.amount)}` : '未填金额', money: true },
    { label: '日期', value: form.value.date ? formatDate(form.value.date) : '未填日期' },
  ]
  if (mode.value === 'receipt') facts.push({ label: '客户', value: selectedOrder?.customer || '未选销售单', long: true })
  if (showRelatedSelect.value) facts.push({ label: '原单', value: selectedOrder?.label || '未选关联单据', long: true })
  if (form.value.method === 'company') {
    facts.push({ label: '银行账户', value: selectedBank?.bank_name || '未选银行账户', long: true })
  } else if (mode.value === 'payment') {
    facts.push({ label: '实际垫付人', value: form.value.advancer_name || '未填垫付人', long: true })
  }
  return facts
})

const validReceiptReference = id => !salesLoading.value && saleReferences.value.some(row => (
  row.id === id && (!customerFilter.value || row.customerId === customerFilter.value)
))

const buildPayload = (f) => {
  if (!dialogVisible.value || accountStore.currentAccountId !== dialogAccountId) {
    throw new Error('账本已切换，请重新打开登记窗口')
  }
  if (mode.value === 'receipt' && uncertainReceipt.value) return uncertainReceipt.value
  const payload = {
    [dateField.value]: f.date,
    amount: f.amount,
    [typeField.value]: f.entity_type,
    [methodField.value]: f.method,
    bank_account_id: f.bank_account_id,
    description: f.description,
  }
  if (mode.value === 'receipt') {
    if (!receiptRequestId.value || !validReceiptReference(f.related_entity_id)) {
      throw new Error('请选择本账本当前客户的待收销售单')
    }
    payload.idempotency_key = receiptRequestId.value
    payload.related_entity_type = 'sale_order'
    payload.related_entity_id = f.related_entity_id
  } else {
    // 代扣个税：PaymentCreate 必填（T4 起无默认值）。非工资付款恒为 0，工资按用户填写。
    payload.withholding_tax_amount = Number(f.withholding_tax_amount) || 0
    payload.idempotency_key = paymentRequestId.value || newRequestId()
    if (f.method === 'private_advance') {
      payload.advancer_name = String(f.advancer_name || '').trim()
    }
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
      payload.tax_period = declarationStatus.value?.period || f.tax_period
    } else if (f.entity_type === 'salary') {
      payload.related_entity_type = 'expense'
      payload.related_entity_id = f.related_entity_id || 0
    }
  }
  return payload
}

// 新增弹窗统一走 useCrudDialog：create 按当前 mode 分发到 createReceipt / createPayment
async function createFundRecord(payload,scope) {
  if (mode.value !== 'receipt') return paymentsApi.createPayment(payload,scope)
  try {
    const result = await receiptsApi.createReceipt(payload,scope)
    const original=result?.data
    // A transport success is not proof that this receipt is the requested
    // ledger's original. Preserve the same idempotency key if readback is bad.
    const cents=value=>{
      const text=String(value??'')
      return /^\d+(?:\.\d{1,2})?$/.test(text) ? Math.round(Number(text)*100) : NaN
    }
    if(result?.success!==true||result.entity_type!=='receipt'||
      !Number.isSafeInteger(result.entity_id)||result.entity_id<=0||original?.id!==result.entity_id||
      String(original?.account_id)!==String(scope?._boundAccountId)||
      original.receipt_type!==payload.receipt_type||original.related_entity_type!==payload.related_entity_type||
      original.related_entity_id!==payload.related_entity_id||original.receipt_method!==payload.receipt_method||
      (original.bank_account_id??null)!==(payload.bank_account_id??null)||
      String(original.receipt_date??'').slice(0,10)!==String(payload.receipt_date??'').slice(0,10)||
      !Number.isFinite(cents(payload.amount))||cents(original.amount)!==cents(payload.amount)||
      original.idempotency_key!==('key:'+String(payload.idempotency_key??'').trim())){
      if(dialogVisible.value&&dialogAccountId===accountStore.currentAccountId&&
        payload.idempotency_key===receiptRequestId.value) uncertainReceipt.value=payload
      throw new Error('收款已提交但原单回执待核，请用原次登记核对，不要重新录入')
    }
    uncertainReceipt.value = null
    return result
  } catch (error) {
    const sameDialog = dialogVisible.value && dialogAccountId === accountStore.currentAccountId
      && payload.idempotency_key === receiptRequestId.value
    if (sameDialog && parseError(error).data.status === 'reversed') {
      uncertainReceipt.value = null
      dialogVisible.value = false
      loadItems()
    } else if (sameDialog && error?.config && isResultUnknown(error)) {
      uncertainReceipt.value = payload
    }
    throw error
  }
}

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
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' },
      {
        validator: (r, v, cb) => {
          if (mode.value !== 'payment' || form.value.entity_type !== 'tax') return cb()
          if (declarationLoading.value) return cb(new Error('正在读取申报快照，请稍候'))
          const status = declarationStatus.value
          if (!status || status.status === '未申报') return cb(new Error('请先完成该属期申报'))
          if(status.basis_review_required===true)return cb(new Error('申报版本依据待核，不能认定已缴清或自动缴款'))
          if (status.status === '已缴清') return cb(new Error('该属期已缴清，无需重复缴款'))
          if (Number(status.paid_amount) > 0) return cb(new Error('该属期已有归属缴款，不能重复缴款'))
          const remaining = taxRemaining.value
          if (remaining === null || remaining <= 0) return cb(new Error('该属期已缴清，无需重复缴款'))
          if (toCents(v) !== toCents(remaining)) return cb(new Error(`缴款金额必须等于应缴未缴额 ${formatMoney(remaining)}`))
          cb()
        },
        trigger: 'blur'
      }
    ],
    related_entity_id: [{
      validator: (r, v, cb) => {
        if (mode.value === 'receipt' && !validReceiptReference(v)) cb(new Error('请选择当前客户的待收销售单'))
        else if (mode.value === 'payment' && ['purchase', 'expense'].includes(form.value.entity_type) && !v) cb(new Error('请选择关联单据'))
        else cb()
      },
      trigger: 'change'
    }],
    advancer_name: [{
      validator: (r, v, cb) => {
        if (mode.value === 'payment' && form.value.method === 'private_advance' && !String(v || '').trim()) {
          return cb(new Error('请填写实际垫付人'))
        }
        cb()
      },
      trigger: 'blur'
    }],
    tax_period: [{
      validator: (r, v, cb) => {
        if (mode.value === 'payment' && form.value.entity_type === 'tax') {
          if (!v) return cb(new Error('请填写缴款属期'))
          if (!isValidTaxPeriod(v)) return cb(new Error('属期格式应为 YYYY-MM 或 YYYY-Qn'))
        }
        cb()
      },
      trigger: 'blur'
    }]
  },
  beforeSubmit: buildPayload,
  createText: result => result?._idempotent ? '已返回原登记，未重复记账' : '创建成功',
  onError: error => !!uncertainReceipt.value && isResultUnknown(error),
  onSuccess: () => loadItems()
})

watch(
  () => form.value.method,
  (method) => {
    if (mode.value === 'payment' && method === 'private_advance') {
      form.value.bank_account_id = null
    }
  }
)

watch(form, () => {
  if (mode.value === 'payment') paymentRequestId.value = newRequestId()
}, { deep: true })

watch(
  () => [form.value.entity_type, form.value.tax_type, form.value.tax_period],
  () => {
    if (mode.value === 'payment' && form.value.entity_type === 'tax') {
      loadDeclarationStatus()
    } else {
      resetDeclarationStatus()
    }
  }
)

watch(selectedStatusKey, () => {
  if (mode.value === 'payment' && form.value.entity_type === 'tax') {
    applyDeclarationStatus()
  }
})

const onModeChange = () => {
  form.value = createEmptyForm()
  customerFilter.value = null
  resetDeclarationStatus()
  resetPage()
  loadItems()
}

const openCreateDialog = () => {
  if (submitting.value) return
  openCreate()
  uncertainReceipt.value = null
  dialogAccountId = accountStore.currentAccountId
  // This key never becomes a fresh write by retrying, even if the original has been reversed.
  receiptRequestId.value = mode.value === 'receipt' ? `fund-transactions.receipt-intent.v1:${newRequestId()}` : ''
  paymentRequestId.value = newRequestId()
  customerFilter.value = null
  resetDeclarationStatus()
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

useAccountAwareData(() => {
  refVersion++
  salesVersion++
  if (dialogVisible.value) dialogVisible.value = false
  if (accountStore.currentAccountId) loadItems()
})
</script>

<style scoped>
/* 样式已集中到 global.css */
.text-muted { color: var(--text-placeholder); }
.form-hint { margin: -4px 0 12px 80px; font-size: 12px; color: var(--text-placeholder); }
.tax-status { margin: -4px 0 12px 80px; }
.tax-status .form-hint { margin: 6px 0 0; }
.tax-status-grid { display: grid; grid-template-columns: 64px 1fr 64px 1fr; gap: 6px 10px; align-items: center; font-size: 12px; color: var(--text-regular); }
.tax-status-grid strong { font-weight: 600; }
.tax-remaining { color: var(--danger); }
.debit-lines { margin-top: 8px; padding: 8px 10px; border-radius: 4px; background: var(--el-fill-color-lighter, #f5f7fa); }
.debit-title { margin-bottom: 4px; font-size: 12px; color: var(--text-regular); }
.debit-line { display: flex; justify-content: space-between; font-size: 12px; line-height: 1.8; }

/* 电脑端给原有资金表单留足控件宽度，不改变确认或填写逻辑。 */
@media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
  :global(.el-dialog:has(.fund-visual-form)) {
    inline-size: min(42rem, calc(100vw - var(--spacing-12)));
  }

  .fund-visual-form :deep(.ff > .fc) {
    flex: 1;
    min-inline-size: 0;
  }

  .fund-visual-form :deep(.el-select__wrapper) {
    display: flex;
    inline-size: 100%;
  }

  .fund-visual-form :deep(.el-select__selection) {
    flex: 1;
    min-inline-size: 0;
  }
}
.fund-review {
  text-align: start;
  margin-bottom: var(--spacing-2);
  padding: var(--spacing-2) var(--spacing-3);
  border: 1px solid var(--border-light);
  border-radius: var(--radius-sm);
  background: var(--bg-elevated);
}
.fund-review > strong { display: block; color: var(--text-primary); }
.fund-review-facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-1) var(--spacing-4);
  margin: var(--spacing-2) 0;
  line-height: 1.45;
}
.fund-review-facts div { display: grid; grid-template-columns: 6em minmax(0, 1fr); gap: var(--spacing-2); align-items: baseline; font-size: 14px; }
.fund-review-source { grid-column: 1 / -1; }
.fund-review-facts dt { color: var(--text-secondary); }
.fund-review-facts dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.fund-review-amount { font-variant-numeric: tabular-nums; }
.fund-review-effect { margin: 0; color: var(--text-secondary); font-size: 13px; line-height: 1.5; }
</style>
