<template>
  <div v-loading="loading">
    <div class="page-title-row"><span class="page-title">银行账户</span></div>
    <FlowGuidance title="先选银行账户，再核对流水">
      看账内计算余额前，先读余额依据；要与银行回单核实，请进入银行对账。
    </FlowGuidance>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
      <el-select v-model="currentAccountId" placeholder="选择银行账户" style="width:240px;" @change="onAccountChange">
        <el-option v-for="acc in accounts" :key="acc.id" :label="`${acc.bank_name} (${maskAccount(acc.account_number)})`" :value="acc.id">
          <div style="display:flex;justify-content:space-between;align-items:center;width:100%;"><span>{{ acc.bank_name }}</span><span style="font-weight:600;color:var(--primary);">{{ formatMoney(acc.balance) }}</span></div>
        </el-option>
      </el-select>
      <el-button size="small" @click="showManageAccounts=true">管理账户</el-button>
    </div>

    <div v-if="currentAccount" style="margin-bottom:16px;">
      <StatCards :items="statItems" />
    </div>

    <div style="display:flex;gap:8px;margin-bottom:12px;">
      <el-button size="small" @click="$router.push('/bank-reconcile')">银行对账</el-button>
    </div>
    <div class="box">
      <div class="bh"><span class="bt">银行流水</span><span style="font-size:11px;color:var(--text-placeholder);">由业务自动生成<span v-if="txTotal != null && txTotal > transactions.length">；列表仅显示最近 {{ transactions.length }} 条（共 {{ txTotal }} 条），上方合计按全部流水计算</span></span></div>
      <div v-if="tx.status.value === 'error'" data-testid="bank-tx-load-error" style="display:flex;align-items:center;gap:8px;padding:10px 12px;margin-bottom:10px;background:var(--danger-light);border-radius:6px;font-size:12px;color:var(--danger);">
        <span style="flex:1;">流水读取失败：{{ tx.errorMessage.value }}</span>
        <el-button size="small" @click="loadTransactions">重新读取</el-button>
      </div>
      <div v-if="balanceOrderBasis" style="padding:10px 12px;margin-bottom:10px;background:var(--bg-elevated);border-radius:6px;font-size:12px;color:var(--text-secondary);line-height:1.8;">
        <div>余额口径：{{ balanceOrderBasis }}</div>
        <div v-if="balanceBasis" data-testid="bank-balance-basis">银行原文依据：对账单 #{{ balanceBasis.statement_id }} · {{ balanceBasis.boundary_date }} {{ balanceBasis.kind === 'closing' ? '日终' : '日初' }} {{ formatMoney(balanceBasis.amount) }}（{{ balanceBasis.source_label }}）</div>
        <div v-else data-testid="bank-balance-no-basis">尚未录入带来源的银行余额依据，逐笔余额显示「未核实」，不按录入顺序缓存或 0 顶替。</div>
      </div>
      <table class="tbl" v-if="transactions.length">
        <tr><th>日期</th><th>流水号</th><th style="width:60px;">类型</th><th style="width:120px;">金额</th><th style="width:130px;" title="按交易时间与录入时间累计得出的账内余额，不是银行原文的逐笔余额">账内计算余额</th><th>描述</th><th style="width:150px;">操作</th></tr>
        <tr v-for="t in transactions" :key="t.id">
          <td>{{ formatDate(t.transaction_date) }}</td>
          <td style="color:var(--text-secondary);">{{ t.reference_no }}</td>
          <td><span class="bg" :class="t.transaction_type==='inflow'?'bs':'bd'">{{ t.transaction_type==='inflow'?'收入':'支出' }}</span></td>
          <td :style="{ color:t.transaction_type==='inflow'?'var(--success)':'var(--danger)', fontWeight:600 }">{{ t.transaction_type==='inflow'?'+':'-' }}{{ formatMoney(t.amount) }}</td>
          <td style="font-family:'Consolas','Monaco',monospace;">
            <span v-if="t.balance_after === null || t.balance_after === undefined" data-testid="bank-balance-unverified" style="color:var(--text-placeholder);font-family:inherit;" :title="balanceStatusLabel(t.balance_status)">未核实</span>
            <span v-else data-testid="bank-balance-computed">{{ formatMoney(t.balance_after) }}</span>
          </td>
          <td style="color:var(--text-secondary);">{{ t.description||'-' }}</td>
          <td><ActionColumn :actions="[
            { key: 'classify', label: '认领现金流分类', show: !t.is_reversed },
            { key: 'recognize', label: '确认性质', show: !t.related_entity_type && !t.is_reversed },
            { key: 'repayment', label: '生成偿还凭证', show: t.transaction_type==='outflow' && !t.related_entity_type },
            { key: 'reverse', label: '冲红', type: 'danger', confirm: `红冲 银行流水 #${t.id}？` }
          ]" @click="(key) => { if (key === 'reverse') handleReverseTx(t); else if (key === 'repayment') openRepaymentDialog(t); else if (key === 'recognize') openRecognizeDialog(t); else if (key === 'classify') openClassifyDialog(t) }" /></td>
        </tr>
      </table>
      <!-- 只有「成功且确实为空」才说暂无流水；读取失败时只留错误条与重试入口 -->
      <div v-else-if="tx.status.value === 'error'" data-testid="bank-tx-error-placeholder" style="padding:24px 0;text-align:center;color:var(--danger);font-size:13px;">流水读取失败，数据未取到，不代表没有流水</div>
      <div v-else-if="tx.status.value === 'loading'" style="padding:24px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">取数中…</div>
      <div v-else data-testid="bank-tx-empty" style="padding:24px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">暂无流水记录</div>
    </div>

    <el-dialog v-model="showManageAccounts" title="管理银行账户" width="600px">
      <FlowGuidance data-testid="bank-account-next" title="先核对账本里的账户名称和尾号">
        找到已有账户就编辑资料；不要把同一个账户重复新增。这里不是录收付款的入口。
      </FlowGuidance>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div v-for="acc in accounts" :key="acc.id" style="display:flex;align-items:center;gap:12px;padding:10px 12px;background:var(--bg-elevated);border-radius:6px;">
          <div style="flex:1;"><div style="font-size:14px;font-weight:600;color:var(--text-primary);">{{ acc.bank_name }}</div><div style="font-size:12px;color:var(--text-secondary);">{{ maskAccount(acc.account_number) }}</div></div>
          <div style="font-size:16px;font-weight:700;">{{ formatMoney(acc.balance) }}</div>
          <ActionColumn :actions="[
            { key: 'edit', label: '编辑' },
            { key: 'delete', label: '删除', type: 'danger', confirm: '确定删除？' }
          ]" @click="(key) => {
            if (key === 'edit') editAccount(acc)
            else if (key === 'delete') deleteAccount(acc.id)
          }" />
        </div>
        <el-button class="bank-add-account" @click="openCreateAccount">+ 添加银行账户</el-button>
      </div>
    </el-dialog>

    <el-dialog v-model="accountDialogVisible" :title="editingAccountId?'编辑银行账户':'新增银行账户'" width="460px">
      <el-form :model="accountForm" :rules="accountRules" ref="accountFormRef" label-width="0">
        <FormGroup title="账户信息" color="primary">
          <FormField label="银行名称" label-width="70px" prop="bank_name"><el-input v-model="accountForm.bank_name" /></FormField>
          <FormField label="账号" label-width="70px" prop="account_number"><el-input v-model="accountForm.account_number" /></FormField>
          <FormField label="余额" label-width="70px"><el-input-number v-model="accountForm.balance" :precision="2" :min="0" style="width:100%;" controls-position="right" /></FormField>
          <FormField label="描述" label-width="70px"><el-input v-model="accountForm.description" /></FormField>
        </FormGroup>
      </el-form>
      <template #footer><el-button @click="accountDialogVisible=false">取消</el-button><el-button type="primary" :loading="accountSubmitting" @click="saveAccount">{{ editingAccountId?'保存':'创建' }}</el-button></template>
    </el-dialog>

    <el-dialog v-model="repaymentDialogVisible" title="生成待分配偿还凭证" width="520px">
      <FlowGuidance title="原支出已存在，只补偿还凭证" check>
        钱已付但暂不确定对应哪张垫付单时用此操作；它不会再从银行出款。
      </FlowGuidance>
      <div v-if="repaymentTx" style="display:flex;flex-direction:column;gap:12px;">
        <div style="padding:10px 12px;background:var(--bg-elevated);border-radius:6px;font-size:13px;line-height:1.9;">
          <div>流水日期：<strong>{{ formatDate(repaymentTx.transaction_date) }}</strong></div>
          <div>支出金额：<strong style="color:var(--danger);">{{ formatMoney(repaymentTx.amount) }}</strong></div>
          <div>流水号：{{ repaymentTx.reference_no || '—' }}</div>
          <div style="color:var(--text-secondary);font-size:12px;">金额与日期取自这条流水，不可改写。</div>
        </div>
        <div style="font-size:12px;color:var(--text-secondary);line-height:1.8;">
          凭证：借 2241 其他应付款 / 贷 1002 银行存款。<br>
          <strong>不会新建银行支出</strong>，银行余额与流水条数原样不动。<br>
          暂不分配到具体垫付单：垫付台账未还合计不变，这笔钱以待分配偿还款显式展示。
        </div>
        <FormField label="说明" label-width="50px"><el-input v-model="repaymentDescription" type="textarea" :rows="2" maxlength="500" placeholder="选填，例如转账回单待核" /></FormField>
      </div>
      <template #footer><el-button @click="repaymentDialogVisible=false">取消</el-button><el-button type="primary" :loading="repaymentSubmitting" data-testid="submit-unallocated-repayment" @click="submitRepayment">生成凭证</el-button></template>
    </el-dialog>

    <el-dialog v-model="recognizeDialogVisible" title="确认流水性质并生成凭证" width="520px">
      <FlowGuidance title="按银行原文确认性质，不重复录流水" check>
        核对原日期、方向和金额；若不是利息或手续费，不能为了处理这条记录而猜选。
      </FlowGuidance>
      <div v-if="recognizeTx" style="display:flex;flex-direction:column;gap:12px;">
        <div style="padding:10px 12px;background:var(--bg-elevated);border-radius:6px;font-size:13px;line-height:1.9;">
          <div>流水日期：<strong>{{ formatDate(recognizeTx.transaction_date) }}</strong></div>
          <div>金额：<strong :style="{ color: recognizeTx.transaction_type==='inflow'?'var(--success)':'var(--danger)' }">{{ recognizeTx.transaction_type==='inflow'?'+':'-' }}{{ formatMoney(recognizeTx.amount) }}</strong>（{{ recognizeTx.transaction_type==='inflow'?'流入':'流出' }}）</div>
          <div>流水号：{{ recognizeTx.reference_no || '—' }}</div>
          <div style="color:var(--text-secondary);font-size:12px;">金额、日期、账户、方向取自这条流水，不可改写。</div>
        </div>
        <FormField label="业务性质" label-width="70px">
          <el-radio-group v-model="recognizeKind">
            <el-radio value="interest_income">利息收入（流入流水）</el-radio>
            <el-radio value="bank_fee">手续费（流出流水）</el-radio>
          </el-radio-group>
        </FormField>
        <div style="font-size:12px;color:var(--text-secondary);line-height:1.8;">
          凭证：利息收入 借 1002 银行存款 / 贷 6603 财务费用；手续费 借 6603 / 贷 1002。<br>
          <strong>关联已有流水，仅生成凭证</strong>：不新建流水、不改银行余额；性质须与流水方向一致，重复确认返回原凭证。
        </div>
        <FormField label="确认依据" label-width="70px"><el-input v-model="recognizeBasis" type="textarea" :rows="2" maxlength="500" placeholder="选填，例如银行扣费短信截图、对账单说明" /></FormField>
        <FormField label="说明" label-width="50px"><el-input v-model="recognizeNote" maxlength="500" placeholder="选填" /></FormField>
      </div>
      <template #footer><el-button @click="recognizeDialogVisible=false">取消</el-button><el-button type="primary" :loading="recognizeSubmitting" data-testid="submit-recognize-voucher" @click="submitRecognize">生成凭证</el-button></template>
    </el-dialog>

    <el-dialog v-model="classifyDialogVisible" title="认领现金流量表分类" width="560px">
      <FlowGuidance title="为已有银行流水补报表归类" check>
        先对照银行流水原文，确认分类再提交；这一步不是新增或冲红现金流水。
      </FlowGuidance>
      <div v-if="classifyTx" style="display:flex;flex-direction:column;gap:12px;">
        <div style="padding:10px 12px;background:var(--bg-elevated);border-radius:6px;font-size:13px;line-height:1.9;">
          <div>流水日期：<strong>{{ formatDate(classifyTx.transaction_date) }}</strong></div>
          <div>金额：<strong :style="{ color: classifyTx.transaction_type==='inflow'?'var(--success)':'var(--danger)' }">{{ classifyTx.transaction_type==='inflow'?'+':'-' }}{{ formatMoney(classifyTx.amount) }}</strong>（{{ classifyTx.transaction_type==='inflow'?'流入':'流出' }}）</div>
          <div>摘要：{{ classifyTx.description || '—' }}</div>
        </div>
        <div style="font-size:12px;color:var(--text-secondary);line-height:1.8;">
          系统不猜归属：没有关联单据、对方科目或人工认领的流水<strong>不会进现金流量表的任何一行</strong>，
          只会出现在待确认清单里。这里是你明确告诉系统「这笔钱是什么」的地方。<br>
          认领记在独立表（含依据与认领人），流水本身不可改写；改判会保留旧记录。
        </div>
        <FormField label="现金流量表项目" label-width="110px">
          <el-select v-model="classifyCode" placeholder="选择这笔钱属于哪一行" style="width:100%;" data-testid="classify-code">
            <el-option v-for="opt in classifyOptions" :key="opt.code" :label="opt.label" :value="opt.code" />
          </el-select>
        </FormField>
        <FormField label="认领依据" label-width="110px">
          <el-input v-model="classifyBasis" type="textarea" :rows="2" maxlength="500"
                    placeholder="选填，例如银行回单注明货款、合同编号、对账单第几笔" />
        </FormField>
      </div>
      <template #footer>
        <el-button @click="classifyDialogVisible=false">取消</el-button>
        <el-button v-if="classifyHasClaim" :loading="classifySubmitting" data-testid="revoke-classification" @click="submitRevokeClassify">撤销认领</el-button>
        <el-button type="primary" :loading="classifySubmitting" :disabled="!classifyCode" data-testid="submit-classification" @click="submitClassify">确认认领</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'
import bankAccountsApi from '../api/bankAccounts'
import bankTxApi from '../api/bankTransactions'
import personalAdvancesApi from '../api/personalAdvances'
import { formatMoney, formatDate } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCrudDialog } from '../composables/useCrudDialog'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage } from '../composables/readResource'
import { handleError } from '../utils/errorHandler'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import ActionColumn from '../components/ActionColumn.vue'
import StatCards from '../components/StatCards.vue'
import { useEnumsStore } from '../stores/enums'

const loading = ref(false)
const accounts = ref([])
const currentAccountId = ref(null)
const showManageAccounts = ref(false)
const enumsStore = useEnumsStore()

const currentAccount = computed(() => accounts.value.find(a => a.id === currentAccountId.value))
// #180：流入/流出合计读后端对整个账户聚合的 summary，不是已加载流水之和；
// 前端不得 filter+reduce 当前页流水冒充"期间合计"
const txSummary = computed(() => tx.data.value?.raw?.summary ?? null)
const txTotal = computed(() => tx.data.value?.total ?? null)
function moneyText(value) {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  return Number.isNaN(numeric) ? '—' : formatMoney(numeric)
}
const statItems = computed(() => currentAccount.value ? [
  { label: currentAccount.value.bank_name, value: formatMoney(currentAccount.value.balance), subtitle: '当前余额' },
  { label: '累计收入', value: moneyText(txSummary.value && txSummary.value.inflow_total), color: 'success', subtitle: '该账户全部流水收入合计' },
  { label: '累计支出', value: moneyText(txSummary.value && txSummary.value.outflow_total), color: 'danger', subtitle: '该账户全部流水支出合计' }
] : [])
const maskAccount = (num) => {
  const s = String(num ?? '')
  return s.length > 4 ? '****' + s.slice(-4) : s
}

// 流水读取走取数资源：失败与空严格分开，失败时不发布数据（不留旧数字冒充当前结果）
const tx = httpReadResource({
  request: () => (
    currentAccountId.value
      // 旧参数名 limit 后端不识别（契约是 page_size），实际一直只加载了默认 20 条（#180 顺带修正）
      ? bankTxApi.getBankTransactions(currentAccountId.value, { page_size: 100 })
      : Promise.resolve({ items: [], total: 0 })
  ),
  decode: (raw) => decodePage(raw, { label: '银行流水' }),
  isEmpty: (page) => page.items.length === 0,
  key: () => currentAccountId.value,
  label: '银行流水',
})
const transactions = computed(() => (tx.status.value === 'success' ? tx.data.value.items : []))

// 余额口径与来源由后端随每条流水发出（整账户一致），前端只展示，不另算一份
const balanceBasis = computed(() => transactions.value.find(t => t.balance_basis)?.balance_basis || null)
const balanceOrderBasis = computed(() => transactions.value[0]?.balance_order_basis || '')
const balanceStatusLabel = (status) => enumsStore.getLabel('bank_balance_status', status)

const {
  dialogVisible: accountDialogVisible,
  editingId: editingAccountId,
  form: accountForm,
  formRef: accountFormRef,
  submitting: accountSubmitting,
  rules: accountRules,
  openCreate: openCreateAccount,
  openEdit: editAccount,
  save: saveAccount
} = useCrudDialog({
  api: { create: bankAccountsApi.createBankAccount, update: bankAccountsApi.updateBankAccount },
  createEmptyForm: () => ({ bank_name: '', account_number: '', balance: 0, description: '' }),
  rules: {
    bank_name: [{ required: true, message: '请输入银行名称', trigger: 'blur' }],
    account_number: [{ required: true, message: '请输入账号', trigger: 'blur' }]
  },
  mapEdit: (acc) => ({ bank_name: acc.bank_name, account_number: acc.account_number, balance: acc.balance, description: acc.description || '' }),
  createText: '创建成功',
  editText: '更新成功',
  onSuccess: () => loadAccounts()
})

const loadAccounts = async () => {
  try { const r = await bankAccountsApi.getBankAccounts(); accounts.value = r.items||[]; if (!currentAccountId.value && accounts.value.length) currentAccountId.value = accounts.value[0].id }
  catch (e) { handleError(e, { defaultMsg:'加载银行账户失败' }) }
}
const loadTransactions = async () => {
  loading.value = true
  try {
    await tx.reload()
    // 读取失败要让用户看到统一错误提示；数据不发布由资源保证
    if (tx.status.value === 'error') {
      handleError({ response: { data: { error: { ...tx.error.value } } } }, { defaultMsg: '加载流水失败' })
    }
  } finally { loading.value = false }
}
const onAccountChange = () => { tx.invalidate(); loadTransactions() }

const deleteAccount = async (id) => {
  try { await bankAccountsApi.deleteBankAccount(id); ElMessage.success('已删除'); loadAccounts() }
  catch (e) { handleError(e, { defaultMsg:'删除失败' }) }
}

const handleReverseTx = async (row) => {
  try { await bankTxApi.reverseBankTransaction(row.id); ElMessage.success('流水已冲红'); loadTransactions() }
  catch (e) { handleError(e, { defaultMsg:'冲红失败' }) }
}

const repaymentDialogVisible = ref(false)
const repaymentSubmitting = ref(false)
const repaymentTx = ref(null)
const repaymentDescription = ref('')

const openRepaymentDialog = (row) => {
  repaymentTx.value = row
  repaymentDescription.value = ''
  repaymentDialogVisible.value = true
}

const submitRepayment = async () => {
  if (!repaymentTx.value) return
  repaymentSubmitting.value = true
  try {
    // 只传流水ID与说明：金额、日期、银行账户由后端取流水真相源
    await personalAdvancesApi.createUnallocatedRepayment({
      bank_transaction_id: repaymentTx.value.id,
      description: repaymentDescription.value,
    })
    ElMessage.success('待分配偿还凭证已生成，未新建银行支出')
    repaymentDialogVisible.value = false
    loadTransactions()
  }
  catch (e) { handleError(e, { defaultMsg:'生成偿还凭证失败' }) }
  finally { repaymentSubmitting.value = false }
}

const recognizeDialogVisible = ref(false)
const recognizeSubmitting = ref(false)
const recognizeTx = ref(null)
const recognizeKind = ref('bank_fee')
const recognizeBasis = ref('')
const recognizeNote = ref('')

// ── 认领现金流量表分类 ──
// 系统不猜归属：没有明确依据的流水不进任何一行，只进待确认。用户在这里明确指定。
// 选项与后端 CF_LINE_MAP 同源（现金流量表项目码 → 申报表行次）。
const classifyDialogVisible = ref(false)
const classifySubmitting = ref(false)
const classifyTx = ref(null)
const classifyCode = ref('')
const classifyBasis = ref('')
const classifyHasClaim = ref(false)

const classifyOptions = computed(() => [
  { code: 'CF01', label: '销售产成品、商品、提供劳务收到的现金' },
  { code: 'CF02', label: '收到其他与经营活动有关的现金' },
  { code: 'CF03', label: '购买原材料、商品、接受劳务支付的现金' },
  { code: 'CF04', label: '支付的职工薪酬' },
  { code: 'CF05', label: '支付的税费' },
  { code: 'CF06', label: '支付其他与经营活动有关的现金' },
  { code: 'CF08', label: '收回短期投资、长期债券投资和长期股权投资收到的现金' },
  { code: 'CF09', label: '取得投资收益收到的现金' },
  { code: 'CF10', label: '处置固定资产、无形资产和其他非流动资产收回的现金净额' },
  { code: 'CF11', label: '短期投资、长期债券投资和长期股权投资支付的现金' },
  { code: 'CF12', label: '购建固定资产、无形资产和其他非流动资产支付的现金' },
  { code: 'CF14', label: '取得借款收到的现金' },
  { code: 'CF15', label: '吸收投资者投资收到的现金' },
  { code: 'CF16', label: '偿还借款本金支付的现金' },
  { code: 'CF17', label: '偿还借款利息支付的现金' },
  { code: 'CF18', label: '分配利润支付的现金' },
].map(opt => ({ ...opt, label: `${opt.label}（${opt.code}）` })))

const openClassifyDialog = (row) => {
  classifyTx.value = row
  classifyCode.value = row.cash_flow_item_code || ''
  classifyBasis.value = ''
  classifyHasClaim.value = Boolean(row.cash_flow_item_code)
  classifyDialogVisible.value = true
}

const submitClassify = async () => {
  if (!classifyTx.value || !classifyCode.value) return
  classifySubmitting.value = true
  try {
    await bankTxApi.classifyBankTransaction(classifyTx.value.id, {
      cash_flow_item_code: classifyCode.value,
      basis: classifyBasis.value,
    })
    ElMessage.success('已认领：该流水从此有明确依据，不再出现在待确认清单')
    classifyDialogVisible.value = false
    loadTransactions()
  } catch (e) {
    handleError(e, { defaultMsg: '认领现金流分类失败' })
  } finally { classifySubmitting.value = false }
}

const submitRevokeClassify = async () => {
  if (!classifyTx.value) return
  classifySubmitting.value = true
  try {
    await bankTxApi.revokeBankTransactionClassification(classifyTx.value.id, '用户在界面上撤销')
    ElMessage.success('已撤销认领：该流水重新回到待确认')
    classifyDialogVisible.value = false
    loadTransactions()
  } catch (e) {
    handleError(e, { defaultMsg: '撤销分类认领失败' })
  } finally { classifySubmitting.value = false }
}

const openRecognizeDialog = (row) => {
  recognizeTx.value = row
  // 性质按流水方向预选，用户可改选；改错方向由后端拒绝（方向一致性守卫）
  recognizeKind.value = row.transaction_type === 'inflow' ? 'interest_income' : 'bank_fee'
  recognizeBasis.value = ''
  recognizeNote.value = ''
  recognizeDialogVisible.value = true
}

const submitRecognize = async () => {
  if (!recognizeTx.value) return
  recognizeSubmitting.value = true
  try {
    // 只传性质与依据说明：金额、日期、账户、方向由后端取流水真相源
    await bankTxApi.recognizeBankTransaction(recognizeTx.value.id, {
      entry_type: recognizeKind.value,
      basis: recognizeBasis.value,
      note: recognizeNote.value,
    })
    ElMessage.success('凭证已生成：关联已有流水，仅生成凭证，银行余额未动')
    recognizeDialogVisible.value = false
    loadTransactions()
  }
  catch (e) { handleError(e, { defaultMsg:'生成凭证失败' }) }
  finally { recognizeSubmitting.value = false }
}

enumsStore.fetchEnums()
useAccountAwareData(async () => { await loadAccounts(); if (currentAccountId.value) await loadTransactions() })
</script>

<style scoped>
.bank-add-account { min-height: 40px; width: 100%; }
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
.page-title-row { margin-bottom: 16px; }
</style>
