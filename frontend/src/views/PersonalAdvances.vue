<template>
  <div>
    <StatCards :items="[
      { label: '总垫付', value: moneyText(totals?.total_amount, totalsLoading), color: 'primary' },
      { label: '已偿还', value: moneyText(totals?.paid_amount, totalsLoading), color: 'success' },
      { label: '台账未还余额', value: moneyText(totals?.remaining_amount, totalsLoading), color: 'danger', subtitle: '只按各垫付单已还金额算' },
      { label: '待分配偿还款', value: moneyText(totals?.pending_repayment_amount, totalsLoading), color: 'warning', subtitle: '钱已付、尚未指定冲哪张单' },
      { label: '扣除待分配后未还', value: moneyText(totals?.remaining_after_pending, totalsLoading), color: 'danger', subtitle: '台账未还 − 待分配偿还款' }
    ]" />

    <ReadFeedback v-if="totalsResource.status.value === RESOURCE_ERROR" :status="totalsResource.status.value"
                  error-text="垫付汇总读取失败，余额待核" empty-text="" @retry="loadList" />
    <ReadFeedback v-if="unallocatedResource.status.value !== RESOURCE_SUCCESS" :status="unallocatedResource.status.value"
                  error-text="待分配偿还读取失败，不能认定没有待分配" empty-text="" @retry="loadList" />
    <el-card v-if="unallocated.length" shadow="never" style="margin-bottom:16px;">
      <template #header>
        <PageHeader title="待分配偿还">
          <template #actions>
            <span style="font-size:12px;color:var(--text-secondary);">在「银行账户」页对未关联的支出流水点「生成偿还凭证」新增</span>
          </template>
        </PageHeader>
      </template>
      <el-table :data="unallocated" stripe style="width:100%" v-loading="unallocatedLoading">
        <el-table-column label="偿还日期" min-width="110">
          <template #default="{ row }">{{ formatDate(row.repayment_date) }}</template>
        </el-table-column>
        <el-table-column label="原偿还金额" min-width="120" align="right">
          <template #default="{ row }"><span class="money" style="color:var(--warning);">{{ formatMoney(row.amount) }}</span></template>
        </el-table-column>
        <el-table-column label="关联银行流水" min-width="130">
          <template #default="{ row }">#{{ row.bank_transaction_id }}</template>
        </el-table-column>
        <el-table-column prop="description" label="说明" min-width="200">
          <template #default="{ row }">
            {{ row.description || '-' }}
            <div v-for="warning in row.warnings" :key="warning" class="recipient-warning"
                 data-testid="repayment-recipient-warning">{{ warning }}</div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100" align="center">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'reverse', label: '冲红', type: 'danger', disabled: unallocatedBusy, confirm: '确定整笔冲红此偿还凭证？已分配明细一并回滚，银行流水原样保留，不会新建支出。' }
            ]" @click="(key) => { if (key === 'reverse') handleReverseUnallocated(row) }" />
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <PageHeader title="个人垫付管理" description="先找原垫付单再偿还；待分配的款已出账，不能因此再付一次。">
          <template #actions>
            <el-button type="primary" @click="openCreateDialog">
              <el-icon><Plus /></el-icon> 新增垫付
            </el-button>
          </template>
        </PageHeader>
      </template>
      <FilterBar hint="可按实际垫付人、日期和偿还状态找原单；已还／未还按当前这张单核对。" @search="loadList" @reset="resetFilter">
        <el-input v-model="filterForm.advancer_name" placeholder="垫付人姓名" clearable style="width:160px;" />
        <el-select v-model="filterForm.status" placeholder="状态" clearable style="width:120px;">
          <el-option label="未偿还" value="unpaid" />
          <el-option label="部分偿还" value="partial" />
          <el-option label="已还清" value="paid" />
        </el-select>
        <el-date-picker v-model="filterForm.start_date" type="date" value-format="YYYY-MM-DD" placeholder="开始日期" style="width:150px;" />
        <el-date-picker v-model="filterForm.end_date" type="date" value-format="YYYY-MM-DD" placeholder="结束日期" style="width:150px;" />
      </FilterBar>
      <el-table :data="advances" stripe style="width:100%" v-loading="loading">
        <template #empty>
          <!-- 读取失败不得显示「暂无垫付记录」：失败与确实没有数据是两件事 -->
          <el-empty v-if="listResource.status.value === 'error'" data-testid="advances-error"
                    description="垫付列表读取失败，不能当作没有垫付记录">
            <el-button size="small" @click="loadList">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无垫付记录" />
        </template>
        <el-table-column prop="advance_no" label="单号" min-width="140">
          <template #default="{ row }">
            <span :class="{ 'reversed-tag': row.is_reversed }">{{ row.advance_no }}</span>
            <el-tag v-if="row.is_reversed" size="small" type="info" style="margin-left:6px;">已冲红</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="来源" min-width="130">
          <template #default="{ row }">{{ sourceLabel(row) }}</template>
        </el-table-column>
        <el-table-column prop="advancer_name" label="垫付人" min-width="100" />
        <el-table-column label="日期" min-width="110">
          <template #default="{ row }">{{ formatDate(row.advance_date) }}</template>
        </el-table-column>
        <el-table-column label="金额" min-width="120" align="right">
          <template #default="{ row }"><span class="money">{{ formatMoney(row.amount) }}</span></template>
        </el-table-column>
        <el-table-column label="借方科目" min-width="100">
          <template #default="{ row }">{{ debitAccountLabel(row.debit_account_code) }}</template>
        </el-table-column>
        <el-table-column label="已还/未还" min-width="160" align="right">
          <template #default="{ row }">
            <div>{{ formatMoney(row.paid_amount) }} / <span :style="{ color: row.remaining_amount > 0 ? 'var(--danger)' : 'var(--success)' }">{{ formatMoney(row.remaining_amount) }}</span></div>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="100" align="center">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.repayment_status)" size="small">{{ statusLabel(row.repayment_status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="说明" min-width="180">
          <template #default="{ row }">{{ row.description || '-' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="240" align="center" fixed="right">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'repay', label: '偿还', disabled: row.is_reversed || row.remaining_amount <= 0 },
              { key: 'repayments', label: '偿还记录', type: 'info' },
              { key: 'reverse', label: '冲红', type: 'danger', confirm: '确定冲红此垫付单？（须先冲红所有偿还记录）', disabled: row.is_reversed }
            ]" @click="(key) => {
              if (key === 'repay') openRepayDialog(row)
              else if (key === 'repayments') viewRepayments(row)
              else if (key === 'reverse') handleReverseAdvance(row)
            }" />
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 创建垫付对话框 -->
    <el-dialog v-model="createDialogVisible" title="新增个人垫付" width="min(540px, calc(100vw - 28px))">
      <FlowGuidance title="记录实际由个人先付的钱" check>
        原业务已记录垫付时，不要再新增。这里只记个人先付的事实，不是公司已偿还。
      </FlowGuidance>
      <el-form :model="createForm" :rules="createDialogRules" ref="createFormRef" label-width="0">
        <FormGroup title="垫付信息" color="primary">
          <FormField label="垫付人" label-width="90px" prop="advancer_name"><el-input v-model="createForm.advancer_name" placeholder="如 老板张三" /></FormField>
          <FormField label="金额" label-width="90px" prop="amount"><el-input v-model.number="createForm.amount" type="number" /></FormField>
          <FormField label="垫付日期" label-width="90px" prop="advance_date"><el-date-picker v-model="createForm.advance_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="用途（借方科目）" label-width="90px">
            <el-select v-model="createForm.debit_account_code" style="width:100%;" @change="onDebitChange">
              <el-option v-for="o in debitAccountOptions.filter(o => !o.value.startsWith('222'))" :key="o.value" :label="o.label" :value="o.value" />
            </el-select>
          </FormField>
          <FormField v-if="createForm.debit_account_code === '6711'" label="业务性质" label-width="90px" prop="business_nature">
            <el-select v-model="createForm.business_nature" placeholder="请选择业务性质" style="width:100%;">
              <el-option label="税收滞纳金" value="tax_late_fee" />
            </el-select>
          </FormField>
          <FormField label="说明" label-width="90px" prop="description"><el-input v-model="createForm.description" type="textarea" :rows="2" :placeholder="createForm.debit_account_code === '6711' ? '必填：属期/缴款书号/事由' : '用途说明（可选）'" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="createDialogVisible=false">取消</el-button>
        <el-button type="primary" :loading="createSubmitting" @click="saveCreate">保存垫付</el-button>
      </template>
    </el-dialog>

    <!-- 偿还对话框 -->
    <el-dialog v-model="repayDialogVisible" :title="`偿还垫付单 ${repayTarget?.advance_no || ''}`" width="500px">
      <FlowGuidance data-testid="advance-repay-next" title="对照原单核对实付银行、金额和日期" check>
        不预选银行；现金或出款账户尚不明确就先停，不要选别的银行顶替。
      </FlowGuidance>
      <el-form :model="repayForm" :rules="repayRules" ref="repayFormRef" label-width="0">
        <FormGroup title="偿还信息" color="success">
          <div class="info-line">垫付人: <b>{{ repayTarget?.advancer_name }}</b></div>
          <div class="info-line">总额: {{ formatMoney(repayTarget?.amount) }}　已还: {{ formatMoney(repayTarget?.paid_amount) }}　未还: <span style="color:var(--danger);">{{ formatMoney(repayTarget?.remaining_amount) }}</span></div>
          <FormField label="偿还金额" label-width="90px" prop="amount"><el-input v-model.number="repayForm.amount" type="number" /></FormField>
          <FormField label="偿还日期" label-width="90px" prop="repayment_date"><el-date-picker v-model="repayForm.repayment_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></FormField>
          <FormField label="支付方式" label-width="90px">
            <el-select v-model="repayForm.bank_account_id" placeholder="选择本账本实际出款银行" clearable style="width:100%;">
              <el-option v-for="b in bankAccounts" :key="b.id" :label="`${b.bank_name} (${formatMoney(b.balance)})`" :value="b.id" />
            </el-select>
          </FormField>
          <FormField label="说明" label-width="90px"><el-input v-model="repayForm.description" type="textarea" :rows="2" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="repayDialogVisible=false">取消</el-button>
        <el-button type="primary" :loading="repaySubmitting" @click="saveRepay">确认偿还</el-button>
      </template>
    </el-dialog>

    <!-- 偿还记录抽屉 -->
    <el-drawer v-model="repaymentsDrawerVisible" :title="`偿还记录 - ${repayTarget?.advance_no || ''}`" size="600px" direction="rtl">
      <FlowGuidance title="核对原单的已偿还日期和金额">
        历史记录只供核对，不要照着再发一笔偿还；冲红前确认选中的是哪张原凭证。
      </FlowGuidance>
      <el-table :data="repayments" stripe v-loading="repaymentsLoading">
        <template #empty>
          <ReadFeedback :status="repaymentsResource.status.value" :empty="repaymentsResource.empty.value"
            error-text="偿还记录读取失败，不代表这张单没有偿还过。" empty-text="这张垫付单还没有偿还记录。"
            @retry="repaymentsResource.reload()" />
        </template>
        <el-table-column label="日期" min-width="110">
          <template #default="{ row }">{{ formatDate(row.repayment_date) }}</template>
        </el-table-column>
        <el-table-column label="金额" min-width="100" align="right">
          <template #default="{ row }"><span style="color:var(--success);">{{ formatMoney(row.amount) }}</span></template>
        </el-table-column>
        <el-table-column label="支付方式" min-width="120">
          <template #default="{ row }">{{ row.bank_account_id ? '银行' : '现金' }}</template>
        </el-table-column>
        <el-table-column prop="description" label="说明" min-width="160">
          <template #default="{ row }">
            {{ row.description || '-' }}
            <div v-for="warning in row.warnings" :key="warning" class="recipient-warning"
                 data-testid="repayment-recipient-warning">{{ warning }}</div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="80" align="center">
          <template #default="{ row }">
            <ActionColumn :actions="[{ key: 'reverse', label: '冲红', type: 'danger', confirm: '确定冲红此偿还记录？', disabled: row.is_reversed }]" @click="(key) => { if (key === 'reverse') handleReverseRepayment(row) }" />
          </template>
        </el-table-column>
      </el-table>
    </el-drawer>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import ActionColumn from '../components/ActionColumn.vue'
import FilterBar from '../components/FilterBar.vue'
import advancesApi from '../api/personalAdvances'
import { formatMoney, formatDate } from '../utils/format'
import { moneyText } from '../utils/metricText'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useBankAccounts } from '../composables/useBankAccounts'
import { useCrudDialog } from '../composables/useCrudDialog'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList, decodeNumbers, decodePage, decodeFields, DecodeError, RESOURCE_ERROR, RESOURCE_LOADING, RESOURCE_SUCCESS } from '../composables/readResource'
import { createLedgerScope } from '../utils/ledgerScope'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { today } from '../utils/date'

const accountStore = useAccountStore()
const advanceAuthority = createLedgerScope()
const unallocatedBusy = ref(false)
const totalsKeys = ['total_amount', 'paid_amount', 'remaining_amount',
  'pending_repayment_amount', 'remaining_after_pending']
const validMoney = value => ['number','string'].includes(typeof value) &&
  String(value).trim() !== '' && Number.isFinite(Number(value))
const positiveId = value => Number.isSafeInteger(value) && value > 0
const totalsResource = httpReadResource({
  request: async scope => await advancesApi.getPersonalAdvanceTotals(scope),
  decode: raw => {
    const facts = decodeNumbers(raw, totalsKeys, { label: '垫付汇总' })
    if(!totalsKeys.every(key => validMoney(raw[key]) && Number.isFinite(facts[key]))) {
      throw new DecodeError('垫付汇总金额不完整')
    }
    return facts
  },
  label: '垫付汇总',
})
const unallocatedResource = httpReadResource({
  request: async scope => await advancesApi.getUnallocatedRepayments(scope),
  decode: raw => {
    const rows = decodeList(raw, { label: '待分配偿还' })
    for(const row of rows){
      decodeFields(row, {id:'number',account_id:'number',bank_account_id:'number',bank_transaction_id:'number',
        repayment_date:'string',description:'string',warnings:'array',is_reversed:'boolean',
        allocation_status:'string'}, {label:'待分配偿还原件'})
      if(!positiveId(row.id)||String(row.account_id)!==String(accountStore.currentAccountId)||
          row.advance_id!==null||row.is_reversed||row.allocation_status!=='pending'||
          !positiveId(row.bank_account_id)||!positiveId(row.bank_transaction_id)||
          !validMoney(row.amount)||Number(row.amount)<=0||
          !/^\d{4}-\d{2}-\d{2}T/.test(row.repayment_date)||!Number.isFinite(Date.parse(row.repayment_date))||
          !row.warnings.every(warning=>typeof warning==='string')){
        throw new DecodeError('待分配偿还原件归属、金额、银行流水或状态待核')
      }
    }
    return rows
  },
  isEmpty: rows => rows.length === 0,
  label: '待分配偿还',
})
const totals = computed(() => totalsResource.status.value === RESOURCE_SUCCESS ? totalsResource.data.value : null)
const totalsLoading = computed(() => totalsResource.status.value === RESOURCE_LOADING)
const unallocated = computed(() => unallocatedResource.status.value === RESOURCE_SUCCESS ? unallocatedResource.data.value : [])
const unallocatedLoading = computed(() => unallocatedResource.status.value === RESOURCE_LOADING)
const filterForm = ref({ advancer_name: '', status: '', start_date: '', end_date: '' })

// 垫付列表：读取走取数资源，失败与空严格分开（页面按 status 显示空态）
const listParams = () => {
  const params = {}
  if (filterForm.value.advancer_name) params.advancer_name = filterForm.value.advancer_name
  if (filterForm.value.status) params.status = filterForm.value.status
  if (filterForm.value.start_date) params.start_date = filterForm.value.start_date
  if (filterForm.value.end_date) params.end_date = filterForm.value.end_date
  return params
}
const listResource = httpReadResource({
  request: () => advancesApi.getPersonalAdvances(listParams()),
  decode: (raw) => decodePage(raw, { label: '垫付列表' }),
  isEmpty: (page) => page.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '垫付列表',
})
const advances = computed(() => (
  listResource.status.value === 'success' ? listResource.data.value.items : []
))
const loading = computed(() => listResource.status.value === 'loading')

// 借方科目选项（与后端 PERSONAL_ADVANCE_DEBIT_ACCOUNTS 一致）
const debitAccountOptions = [
  { value: '6601', label: '6601 管理费用（默认）' },
  { value: '6602', label: '6602 销售费用' },
  { value: '1403', label: '1403 原材料（个人垫付采购）' },
  { value: '1405', label: '1405 库存商品' },
  { value: '1601', label: '1601 固定资产' },
  { value: '1701', label: '1701 无形资产' },
  { value: '2202', label: '2202 应付账款（代付原业务）' },
  { value: '2211', label: '2211 应付职工薪酬（代发工资）' },
  { value: '222103', label: '222103 应交增值税-小规模' },
  { value: '222105', label: '222105 应交所得税' },
  { value: '222107', label: '222107 未交增值税' },
  { value: '222110', label: '222110 应交城市维护建设税' },
  { value: '222111', label: '222111 应交教育费附加' },
  { value: '222112', label: '222112 应交地方教育附加' },
  { value: '1221', label: '1221 其他应收款' },
  { value: '6711', label: '6711 营业外支出—税收滞纳金' },
]
const debitAccountLabel = (code) => {
  const option = debitAccountOptions.find(o => o.value === code)
  return option ? option.label.replace(/^\d+\s*/, '') : code
}
const sourceLabel = (row) => {
  if (!row.settled_entity_type || row.settled_entity_id == null) return '-'
  const labels = {
    payment: '付款单',
    purchase_order: '采购单',
    sale_order: '销售单',
    expense: '费用单',
    expense_direct: '费用单',
    fixed_asset: '固定资产',
  }
  return `${labels[row.settled_entity_type] || '关联单据'} #${row.settled_entity_id}`
}
const statusLabel = (s) => ({ unpaid: '未偿还', partial: '部分偿还', paid: '已还清' }[s] || s)
const statusTagType = (s) => ({ unpaid: 'danger', partial: 'warning', paid: 'success' }[s] || 'info')

// 创建垫付（useCrudDialog 统一骨架，校验镜像原手写预检）
const {
  dialogVisible: createDialogVisible,
  form: createForm,
  formRef: createFormRef,
  submitting: createSubmitting,
  rules: createDialogRules,
  openCreate: openCreateDialog,
  save: saveCreate
} = useCrudDialog({
  api: { create: advancesApi.createPersonalAdvance },
  createEmptyForm: () => ({ advancer_name: '', amount: 0, advance_date: today(), debit_account_code: '6601', business_nature: null, description: '' }),
  rules: {
    advancer_name: [{ required: true, message: '请填写垫付人', trigger: 'blur' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('金额必须大于 0'))), trigger: 'blur' }
    ],
    advance_date: [{ required: true, message: '请选择垫付日期', trigger: 'change' }],
    business_nature: [{ validator: (r, v, cb) => (createForm.value.debit_account_code !== '6711' || v === 'tax_late_fee' ? cb() : cb(new Error('请选择业务性质：税收滞纳金'))), trigger: 'change' }],
    description: [{ validator: (r, v, cb) => (createForm.value.debit_account_code !== '6711' || String(v || '').trim() ? cb() : cb(new Error('6711 税收滞纳金必须填写说明（属期/缴款书号/事由）'))), trigger: 'blur' }]
  },
  beforeSubmit: (form) => {
    const payload = { ...form }
    if (payload.debit_account_code !== '6711') delete payload.business_nature
    return payload
  },
  createText: '垫付单已创建',
  onSuccess: () => loadList()
})

const onDebitChange = (value) => {
  if (value !== '6711') createForm.value.business_nature = null
}

// 偿还（非标准 CRUD 形状：独立 repay API，保持手写骨架但校验走 rules）
const repayDialogVisible = ref(false)
const repayTarget = ref(null)
const repayForm = ref({ amount: 0, repayment_date: '', bank_account_id: null, description: '' })
const repayFormRef = ref(null)
const repaySubmitting = ref(false)
const { bankAccounts, loadBankAccounts } = useBankAccounts()
const repayRules = {
  amount: [
    { required: true, message: '请输入偿还金额', trigger: 'blur' },
    { validator: (r, v, cb) => (Number(v) > 0 ? cb() : cb(new Error('偿还金额必须大于 0'))), trigger: 'blur' },
    { validator: (r, v, cb) => (Number(v) <= Number(repayTarget.value?.remaining_amount) ? cb() : cb(new Error(`偿还金额超过未还余额 ${repayTarget.value?.remaining_amount}`))), trigger: 'blur' }
  ],
  repayment_date: [{ required: true, message: '请选择偿还日期', trigger: 'change' }]
}

// 偿还记录抽屉
const repaymentsDrawerVisible = ref(false)
const repaymentsResource = httpReadResource({
  request: () => advancesApi.listPersonalAdvanceRepayments(repayTarget.value.id),
  key: () => `${accountStore.currentAccountId}|${repayTarget.value?.id}`,
  decode: raw => decodeList(raw, { label: '偿还记录' }),
  isEmpty: items => items.length === 0,
  label: '偿还记录',
})
const repayments = computed(() => repaymentsResource.status.value === RESOURCE_SUCCESS ? repaymentsResource.data.value : [])
const repaymentsLoading = computed(() => repaymentsResource.status.value === RESOURCE_LOADING)

const loadList = async () => {
  // Independent reads start together in the same actual ledger generation. A
  // late list request cannot trigger a later read under another account.
  await Promise.all([listResource.reload(), totalsResource.reload(), unallocatedResource.reload()])
}

const resetFilter = () => { filterForm.value = { advancer_name: '', status: '', start_date: '', end_date: '' }; loadList() }

const openRepayDialog = async (row) => {
  const book = accountStore.currentAccountId
  repayTarget.value = row
  repayForm.value = {
    amount: row.remaining_amount,
    repayment_date: today(),
    bank_account_id: null,
    description: '',
  }
  await loadBankAccounts()
  if (accountStore.currentAccountId === book && repayTarget.value?.id === row.id) repayDialogVisible.value = true
}

const saveRepay = async () => {
  if (!repayTarget.value) { ElMessage.warning('请先选择垫付单'); return }
  const valid = await repayFormRef.value.validate().then(() => true).catch(() => false)
  if (!valid) return
  if (repaySubmitting.value) return
  repaySubmitting.value = true
  try {
    await advancesApi.repayPersonalAdvance(repayTarget.value.id, repayForm.value)
    ElMessage.success('偿还成功')
    repayDialogVisible.value = false
    loadList()
  } catch (e) { handleError(e, { defaultMsg: '偿还失败' }) }
  finally { repaySubmitting.value = false }
}

const viewRepayments = async (row) => {
  repayTarget.value = row
  repaymentsDrawerVisible.value = true
  await repaymentsResource.reload()
}

const handleReverseAdvance = async (row) => {
  try {
    await advancesApi.reversePersonalAdvance(row.id)
    ElMessage.success('垫付单已冲红')
    loadList()
  } catch (e) { handleError(e, { defaultMsg: '冲红失败' }) }
}

const handleReverseRepayment = async (row) => {
  const target = repayTarget.value
  if (!target) { ElMessage.warning('请先选择垫付单'); return }
  try {
    await advancesApi.reversePersonalAdvanceRepayment(target.id, row.id)
    ElMessage.success('偿还记录已冲红')
    // 刷新偿还记录 + 列表
    if (repayTarget.value === target && repaymentsDrawerVisible.value) viewRepayments(target)
    loadList()
  } catch (e) { handleError(e, { defaultMsg: '冲红失败' }) }
}

const handleReverseUnallocated = async (row) => {
  const scope = advanceAuthority.capture()
  if(!scope.verified||!scope.writable||unallocatedBusy.value||
      unallocatedResource.status.value!==RESOURCE_SUCCESS||!unallocated.value.includes(row))return
  unallocatedBusy.value=true
  try {
    await advancesApi.reverseUnallocatedRepayment(row.id,scope.api)
    if(!advanceAuthority.same(scope))return
    ElMessage.success('待分配偿还凭证已冲红，银行流水原样保留')
    await loadList()
  } catch (e) {
    if(advanceAuthority.same(scope))handleError(e, { defaultMsg: '冲红失败' })
  } finally { unallocatedBusy.value=false }
}

useAccountAwareData(() => {
  repayDialogVisible.value = false
  repaymentsDrawerVisible.value = false
  repayTarget.value = null
  repaymentsResource.invalidate()
  loadList()
})
</script>

<style scoped>
.info-line { font-size:13px; color:var(--text-regular); margin-bottom:4px; }
.reversed-tag { color: var(--text-secondary); text-decoration: line-through; }
.money { font-variant-numeric: tabular-nums; }
.recipient-warning { color: var(--warning); font-size: 12px; line-height: 1.5; margin-top: 4px; white-space: normal; overflow-wrap: anywhere; }
</style>
