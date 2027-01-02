<template>
  <div v-loading="loading">
    <div class="page-title-row"><span class="page-title">银行账户</span></div>
    <FlowGuidance title="先选银行账户，再核对流水">
      看账内计算余额前，先读余额依据；要与银行回单核实，请进入银行对账。
    </FlowGuidance>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
      <el-select v-model="currentAccountId" placeholder="选择银行账户" style="width:240px;" @change="onAccountChange">
        <el-option v-for="acc in accounts" :key="acc.id" :label="`${acc.bank_name} (${maskAccount(acc.account_number)})`" :value="acc.id">
          <div style="display:flex;justify-content:space-between;align-items:center;width:100%;"><span>{{ acc.bank_name }}</span><span style="font-weight:600;color:var(--primary);">{{ moneyText(moneyReady ? acc.balance : null) }}</span></div>
        </el-option>
      </el-select>
      <el-button size="small" :disabled="!moneyReady || writeBusy" @click="showManageAccounts=true">管理账户</el-button>
    </div>

    <div v-if="currentAccount" style="margin-bottom:16px;">
      <StatCards :items="statItems" />
    </div>

    <div style="display:flex;gap:8px;margin-bottom:12px;">
      <el-button size="small" @click="$router.push('/bank-reconcile')">银行对账</el-button>
    </div>
    <div class="box">
      <div class="bh"><span class="bt">银行流水</span><span style="font-size:11px;color:var(--text-placeholder);">由业务自动生成<span v-if="txTotal != null && txTotal > transactions.length">；列表仅显示最近 {{ transactions.length }} 条（共 {{ txTotal }} 条），上方合计按全部流水计算</span></span></div>
      <div v-if="refreshPending" data-testid="bank-tx-load-error" style="display:flex;align-items:center;gap:8px;padding:10px 12px;margin-bottom:10px;background:var(--danger-light);border-radius:6px;font-size:12px;color:var(--danger);">
        <span style="flex:1;">账户余额、银行流水与汇总待刷新：{{ bankPage.errorMessage.value || '后端取数缺必要字段，暂不可使用余额或办理业务' }}</span>
        <el-button size="small" :disabled="writeBusy || loading" @click="refreshBankPage">重新读取</el-button>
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
          <td>
            <div data-testid="bank-source-status">{{ sourceStatus(t) }}</div>
            <small v-if="sourceReason(t)" class="bank-source-reason">{{ sourceReason(t) }}</small>
            <div v-for="link in sourceLinks(t, sourceLinkBinding())" :key="link.key" class="bank-source-link">
              <router-link v-if="link.to" :to="link.to">去原单：{{ link.label }}</router-link>
              <span v-else>{{ link.label }}（按原单编号核对）</span>
            </div>
            <ActionColumn :actions="rowActions(t)" @click="(key) => handleAction(key, t)" />
          </td>
        </tr>
      </table>
      <!-- 只有「成功且确实为空」才说暂无流水；读取失败时只留错误条与重试入口 -->
      <div v-else-if="refreshPending" data-testid="bank-tx-error-placeholder" style="padding:24px 0;text-align:center;color:var(--danger);font-size:13px;">流水读取失败，数据未取到，不代表没有流水</div>
      <div v-else-if="loading" style="padding:24px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">取数中…</div>
      <div v-else data-testid="bank-tx-empty" style="padding:24px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">暂无流水记录</div>
    </div>

    <el-dialog v-model="showManageAccounts" title="管理银行账户" width="600px">
      <FlowGuidance data-testid="bank-account-next" title="先核对账本里的账户名称和尾号">
        找到已有账户就编辑资料；不要把同一个账户重复新增。这里不是录收付款的入口。
      </FlowGuidance>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div v-for="acc in accounts" :key="acc.id" style="display:flex;align-items:center;gap:12px;padding:10px 12px;background:var(--bg-elevated);border-radius:6px;">
          <div style="flex:1;"><div style="font-size:14px;font-weight:600;color:var(--text-primary);">{{ acc.bank_name }}</div><div style="font-size:12px;color:var(--text-secondary);">{{ maskAccount(acc.account_number) }}</div></div>
          <div style="font-size:16px;font-weight:700;">{{ moneyText(moneyReady ? acc.balance : null) }}</div>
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
        <el-alert data-testid="unallocated-recipient-warning" type="warning" show-icon :closable="false"
          title="收款归属待核">系统尚未核验实际收款人及代收授权。分配时请人工核对银行回单和垫付单；此提示不限制分配。</el-alert>
        <FormField label="说明" label-width="50px"><el-input v-model="repaymentDescription" type="textarea" :rows="2" maxlength="500" placeholder="选填，例如转账回单待核" /></FormField>
      </div>
      <template #footer><el-button @click="repaymentDialogVisible=false">取消</el-button><el-button type="primary" :loading="repaymentSubmitting" data-testid="submit-unallocated-repayment" :disabled="!liveAction(repaymentTx, 'create_unallocated_repayment')" @click="submitRepayment">生成凭证</el-button></template>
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
            <el-radio value="interest_income" :disabled="!liveAction(recognizeTx, 'recognize_interest')">利息收入（流入流水）</el-radio>
            <el-radio value="bank_fee" :disabled="!liveAction(recognizeTx, 'recognize_fee')">手续费（流出流水）</el-radio>
          </el-radio-group>
        </FormField>
        <div style="font-size:12px;color:var(--text-secondary);line-height:1.8;">
          凭证：利息收入 借 1002 银行存款 / 贷 6603 财务费用；手续费 借 6603 / 贷 1002。<br>
          <strong>关联已有流水，仅生成凭证</strong>：不新建流水、不改银行余额；性质须与流水方向一致，重复确认返回原凭证。
        </div>
        <FormField label="确认依据" label-width="70px"><el-input v-model="recognizeBasis" type="textarea" :rows="2" maxlength="500" placeholder="选填，例如银行扣费短信截图、对账单说明" /></FormField>
        <FormField label="说明" label-width="50px"><el-input v-model="recognizeNote" maxlength="500" placeholder="选填" /></FormField>
      </div>
      <template #footer><el-button @click="recognizeDialogVisible=false">取消</el-button><el-button type="primary" :loading="recognizeSubmitting" data-testid="submit-recognize-voucher" :disabled="!liveAction(recognizeTx, recognizeKind === 'interest_income' ? 'recognize_interest' : 'recognize_fee')" @click="submitRecognize">生成凭证</el-button></template>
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
        <el-button v-if="liveAction(classifyTx, 'revoke_classification')" :loading="classifySubmitting" data-testid="revoke-classification" @click="submitRevokeClassify">撤销认领</el-button>
        <el-button type="primary" :loading="classifySubmitting" :disabled="!classifyCode || !liveAction(classifyTx, 'classify')" data-testid="submit-classification" @click="submitClassify">确认认领</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed, watch } from 'vue'
import { ElMessage } from 'element-plus'
import bankAccountsApi from '../api/bankAccounts'
import bankTxApi from '../api/bankTransactions'
import personalAdvancesApi from '../api/personalAdvances'
import { formatMoney, formatDate } from '../utils/format'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { bankActionAllowed, sourceStatus, sourceReason, sourceLinks } from '../utils/bankSourceAuthority'
import { useCrudDialog } from '../composables/useCrudDialog'
import { httpReadResource } from '../composables/readAdapters'
import { DecodeError, decodeFields, decodePage } from '../composables/readResource'
import { handleError, isResultUnknown } from '../utils/errorHandler'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import ActionColumn from '../components/ActionColumn.vue'
import StatCards from '../components/StatCards.vue'
import { useEnumsStore } from '../stores/enums'

const accountStore = useAccountStore()
const authStore = useAuthStore()
const currentAccountId = ref(null)
const showManageAccounts = ref(false)
const enumsStore = useEnumsStore()
const writeBusy = ref(false)
const amountKnown = value => value != null && value !== '' && Number.isFinite(Number(value))
const ledgerKey = () => JSON.stringify([accountStore.instanceId, accountStore.currentAccountId,
  accountStore.currentAccount?.ledger_uid, authStore.username, authStore.sessionRevision])
const readKey = () => JSON.stringify([ledgerKey(), currentAccountId.value])
function sourceLinkBinding() {
  return {
    source_account: String(accountStore.currentAccountId),
    source_instance: accountStore.instanceId,
    source_ledger: accountStore.currentAccount?.ledger_uid || '',
    source_session: String(authStore.sessionRevision ?? ''),
  }
}

// 同一代请求仅在账户列表、所选账户流水、后端全量汇总都取回后发布。
// 任何一步失败都不允许以前一代余额当作当前余额。切账途中不读取上一账银行ID。
const bankPage = httpReadResource({
  key: readKey,
  label: '银行账户、流水及汇总',
  async request() {
    const key = readKey()
    const requestLedger = ledgerKey()
    const selectedBefore = currentAccountId.value
    const result = await bankAccountsApi.getBankAccounts()
    const { items } = decodeFields(result, {items:'array'}, {label:'银行账户'})
    if (readKey() !== key) throw new DecodeError('银行账户读取期间账本或选择已变化')
    const selected = selectedBefore == null ? items[0]?.id ?? null
      : items.find(a => a.id === selectedBefore)?.id ?? null
    if (selected === null) return { accounts: items, selected, txPage: null, ledger: requestLedger }
    const txRaw = await bankTxApi.getBankTransactions(selected, {page_size:100})
    return {accounts:items, selected, txPage:decodePage(txRaw, {label:'银行流水'}), ledger:requestLedger}
  },
  decode: snapshot => snapshot
})
const snapshot = computed(() => bankPage.status.value === 'success' &&
  bankPage.data.value?.ledger === ledgerKey() ? bankPage.data.value : null)
const accounts = computed(() => snapshot.value?.accounts || [])
const currentAccount = computed(() => accounts.value.find(a => a.id === snapshot.value?.selected))
const txSummary = computed(() => snapshot.value?.txPage?.raw?.summary ?? null)
const txTotal = computed(() => snapshot.value?.txPage?.total ?? null)
const loading = computed(() => bankPage.status.value === 'loading')
const moneyReady = computed(() => Boolean(snapshot.value) && (!currentAccount.value ||
  (amountKnown(currentAccount.value.balance) && amountKnown(txSummary.value?.inflow_total)
    && amountKnown(txSummary.value?.outflow_total))))
const refreshPending = computed(() => bankPage.status.value === 'error'
  || (bankPage.status.value === 'success' && !moneyReady.value))
const transactions = computed(() => moneyReady.value ? snapshot.value?.txPage?.items || [] : [])
function moneyText(value) { return amountKnown(value) ? formatMoney(value) : '—' }
const statItems = computed(() => currentAccount.value ? [
  { label: currentAccount.value.bank_name, value: moneyText(moneyReady.value ? currentAccount.value.balance : null), subtitle: '当前余额' },
  { label: '累计收入', value: moneyText(moneyReady.value ? txSummary.value?.inflow_total : null), color: 'success', subtitle: '该账户全部流水收入合计' },
  { label: '累计支出', value: moneyText(moneyReady.value ? txSummary.value?.outflow_total : null), color: 'danger', subtitle: '该账户全部流水支出合计' }
] : [])
const maskAccount = num => {
  const s = String(num ?? '')
  return s.length > 4 ? '****' + s.slice(-4) : s
}

// 实际操作以读回的权威对象为准，不以旧相关单据字段或交易方向自行判断权限。
function liveAction(row, key) {
  if (!row || !moneyReady.value || writeBusy.value) return false
  const current = transactions.value.find(item => item === row)
  return bankActionAllowed(current, key)
}
const rowActions = row => [
  { key:'classify', label:'认领现金流分类', show:liveAction(row, 'classify') || liveAction(row, 'revoke_classification') },
  { key:'recognize', label:'确认性质', show:liveAction(row, 'recognize_interest') || liveAction(row, 'recognize_fee') },
  { key:'repayment', label:'生成偿还凭证', show:liveAction(row, 'create_unallocated_repayment') },
  { key:'reverse', label:'冲红', type:'danger', show:liveAction(row, 'reverse'), confirm:'红冲 银行流水 #' + row.id + '？' }
]
function handleAction(key, row) {
  if (key === 'reverse' && liveAction(row, 'reverse')) handleReverseTx(row)
  else if (key === 'repayment' && liveAction(row, 'create_unallocated_repayment')) openRepaymentDialog(row)
  else if (key === 'recognize' && (liveAction(row,'recognize_interest') || liveAction(row,'recognize_fee'))) openRecognizeDialog(row)
  else if (key === 'classify' && (liveAction(row,'classify') || liveAction(row,'revoke_classification'))) openClassifyDialog(row)
}
const refreshBankPage = async () => {
  const key = readKey()
  await bankPage.reload()
  if (key !== readKey()) return false
  if (snapshot.value) currentAccountId.value = snapshot.value.selected
  if (bankPage.status.value === 'error') {
    handleError({response:{data:{error:{...bankPage.error.value}}}}, {defaultMsg:'账户和流水读取失败，余额待刷新'})
  }
  return moneyReady.value
}
const onAccountChange = () => { resetBankDialogs(); bankPage.invalidate(); refreshBankPage() }

async function performBankWrite(row, action, request, successText, close) {
  if (!liveAction(row, action)) return
  const key = readKey()
  writeBusy.value = true
  try {
    await request()
    if (readKey() !== key) return
    close?.()
    const complete = await refreshBankPage()
    if (readKey() !== key) return
    if (complete) ElMessage.success(successText)
    else ElMessage.warning('本次操作已完成，账户余额、流水和汇总待刷新。请重新读取，勿重复提交。')
  } catch (error) {
    if (readKey() === key) {
      handleError(error, {defaultMsg:'未收到明确结果，请核对原流水，勿重复操作'})
      // 即使丢了写响应，也只重读权威状态，绝不自动重发写请求。
      if (isResultUnknown(error)) close?.()
      await refreshBankPage()
    }
  } finally { writeBusy.value = false }
}

// 余额口径与来源由后端随每条流水发出（整账户一致），前端只展示，不另算一份
const balanceBasis = computed(() => transactions.value.find(t => t.balance_basis)?.balance_basis || null)
const balanceOrderBasis = computed(() => transactions.value[0]?.balance_order_basis || '')
const balanceStatusLabel = (status) => enumsStore.getLabel('bank_balance_status', status)

let accountFormLedger = null
const assertBankAccountForm = () => {
  if (accountFormLedger !== ledgerKey() || !moneyReady.value) throw new Error('原银行账户表单所属账本已切换或余额待刷新，请重新打开原表单')
}
const {
  dialogVisible: accountDialogVisible,
  editingId: editingAccountId,
  form: accountForm,
  formRef: accountFormRef,
  submitting: accountSubmitting,
  rules: accountRules,
  openCreate: crudOpenCreateAccount,
  openEdit: crudEditAccount,
  save: saveAccount
} = useCrudDialog({
  api: {
    create: (data,scope) => { assertBankAccountForm(); return bankAccountsApi.createBankAccount(data,scope) },
    update: (id,data,scope) => { assertBankAccountForm(); return bankAccountsApi.updateBankAccount(id,data,scope) },
  },
  createEmptyForm: () => ({ bank_name: '', account_number: '', balance: 0, description: '' }),
  rules: {
    bank_name: [{ required: true, message: '请输入银行名称', trigger: 'blur' }],
    account_number: [{ required: true, message: '请输入账号', trigger: 'blur' }]
  },
  mapEdit: (acc) => ({ bank_name: acc.bank_name, account_number: acc.account_number, balance: acc.balance, description: acc.description || '' }),
  createText: '创建成功',
  editText: '更新成功',
  onSuccess: () => refreshBankPage()
})
const openCreateAccount = () => {
  if (moneyReady.value) { accountFormLedger=ledgerKey(); crudOpenCreateAccount() }
}
const editAccount = row => {
  if (moneyReady.value && accounts.value.includes(row)) { accountFormLedger=ledgerKey(); crudEditAccount(row) }
}

const deleteAccount = async id => {
  if (!moneyReady.value || writeBusy.value) return
  const key = readKey()
  writeBusy.value = true
  try {
    await bankAccountsApi.deleteBankAccount(id)
    if (readKey() === key) {
      currentAccountId.value = null
      const complete = await refreshBankPage()
      if (complete) ElMessage.success('已删除')
      else ElMessage.warning('账户已删除，页面待刷新；勿重复提交')
    }
  } catch (error) { handleError(error, {defaultMsg:'删除失败'}) }
  finally { writeBusy.value = false }
}
const handleReverseTx = row => performBankWrite(row, 'reverse',
  () => bankTxApi.reverseBankTransaction(row.id), '流水已冲红')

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
  const row = repaymentTx.value
  if (!liveAction(row,'create_unallocated_repayment')) return
  repaymentSubmitting.value = true
  try {
    await performBankWrite(row, 'create_unallocated_repayment',
      () => personalAdvancesApi.createUnallocatedRepayment({
        bank_transaction_id: row.id, description: repaymentDescription.value
      }), '待分配偿还凭证已生成，未新建银行支出', ()=>{repaymentDialogVisible.value=false})
  } finally { repaymentSubmitting.value = false }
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
  classifyDialogVisible.value = true
}

const submitClassify = async () => {
  const row = classifyTx.value
  if (!classifyCode.value || !liveAction(row,'classify')) return
  classifySubmitting.value = true
  try {
    await performBankWrite(row, 'classify', () => bankTxApi.classifyBankTransaction(row.id, {
      cash_flow_item_code: classifyCode.value, basis: classifyBasis.value
    }), '已认领：该流水有明确现金流分类依据', ()=>{classifyDialogVisible.value=false})
  } finally { classifySubmitting.value=false }
}
const submitRevokeClassify = async () => {
  const row = classifyTx.value
  if (!liveAction(row,'revoke_classification')) return
  classifySubmitting.value=true
  try {
    await performBankWrite(row,'revoke_classification',
      ()=>bankTxApi.revokeBankTransactionClassification(row.id,'用户在界面上撤销'),
      '已撤销认领：该流水重新回到待确认', ()=>{classifyDialogVisible.value=false})
  } finally { classifySubmitting.value=false }
}

const openRecognizeDialog = (row) => {
  recognizeTx.value = row
  recognizeKind.value = liveAction(row,'recognize_interest') ? 'interest_income' : 'bank_fee'
  recognizeBasis.value = ''
  recognizeNote.value = ''
  recognizeDialogVisible.value = true
}

const submitRecognize = async () => {
  const row=recognizeTx.value
  const action=recognizeKind.value==='interest_income' ? 'recognize_interest' : 'recognize_fee'
  if (!liveAction(row,action)) return
  recognizeSubmitting.value=true
  try {
    await performBankWrite(row,action,()=>bankTxApi.recognizeBankTransaction(row.id, {
      entry_type:recognizeKind.value, basis:recognizeBasis.value, note:recognizeNote.value
    }), '凭证已生成：关联已有流水，仅生成凭证，银行余额未动', ()=>{recognizeDialogVisible.value=false})
  } finally { recognizeSubmitting.value=false }
}
function resetBankDialogs() {
  accountFormLedger=null
  showManageAccounts.value=false
  accountDialogVisible.value=false
  repaymentDialogVisible.value=false
  recognizeDialogVisible.value=false
  classifyDialogVisible.value=false
  repaymentTx.value=null
  recognizeTx.value=null
  classifyTx.value=null
}
enumsStore.fetchEnums()
watch(ledgerKey, () => {
  bankPage.invalidate()
  currentAccountId.value=null
  resetBankDialogs()
  refreshBankPage()
}, {immediate:true})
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
.bank-source-reason { display:block; color:var(--text-secondary); font-size:11px; }
.bank-source-link { font-size:11px; padding-top:3px; }
</style>
