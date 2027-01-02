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
      { label: '调节表状态', value: writeBusy ? '待刷新' : reconciliation?.status || '-', color: statusColor },
      { label: '是否平衡', value: writeBusy || !validAuthority ? '—' : reconciliation?.balanced === true ? '平衡 ✅' : reconciliation?.balanced === false ? '不平衡 ❌' : '-', color: writeBusy || !validAuthority ? 'text-placeholder' : reconciliation?.balanced === true ? 'success' : reconciliation?.balanced === false ? 'danger' : 'text-placeholder' }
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
        <el-button size="small" :disabled="writeBusy" @click="refreshSelection">重新读取</el-button>
      </template>
    </el-alert>

    <FlowGuidance :title="reconciliation?.id ? '先看差异明细，再决定是否生成凭证或确认' : '先选月份，找到或导入这期的银行对账单'">
      {{ reconciliation?.id ? '对照银行对账单余额和账面余额；仍有差异先复核。' : '导入的是银行原始依据。没有对账单时不能把本期视作已经对平。' }}
    </FlowGuidance>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px;">
      <el-select v-model="selectedBankId" :disabled="writeBusy" data-testid="reconcile-bank-select" placeholder="选择银行账户" style="width:220px;">
        <el-option v-for="acc in bankAccounts" :key="acc.id" :label="acc.bank_name + '（' + String(acc.account_number || '').slice(-4) + '）'" :value="acc.id" />
      </el-select>
      <el-date-picker v-model="period" :disabled="writeBusy" type="month" value-format="YYYY-MM" style="width:160px;" placeholder="选择月份" />
      <el-select v-if="originalStatements.length" v-model="selectedStatementId" :disabled="writeBusy" data-testid="reconcile-statement-select" placeholder="选择银行原件" style="min-width:260px;">
        <el-option v-for="stmt in originalStatements" :key="stmt.id" :label="statementOption(stmt)" :value="stmt.id" :disabled="!statementEligible(stmt.id)" />
      </el-select>
      <el-button type="primary" :disabled="!writable || !bankAccounts.length || writeBusy" @click="showImportDialog">导入对账单</el-button>
      <el-button @click="handleReconcile" :disabled="!reconcileAllowed || writeBusy">执行对账</el-button>
      <el-button v-if="canRevise" type="warning" :disabled="writeBusy" @click="handleRevise">更正重算（保留原表）</el-button>
      <el-button @click="handleGenerateEntry" :disabled="!canGenerate || writeBusy">生成补录凭证</el-button>
      <el-button type="success" @click="handleConfirm" :disabled="!canConfirm || writeBusy">确认调节表</el-button>
      <el-button size="small" :disabled="!writable || !selectedBank || writeBusy" @click="showBankEntryDialog">银行手续费/利息</el-button>
    </div>

    <el-alert v-if="bankResource.status.value === 'error'" title="银行账户读取失败，不能使用旧账户或执行对账" type="error" :closable="false">
      <el-button :disabled="writeBusy" @click="refreshSelection">重新读取银行账户</el-button>
    </el-alert>
    <el-alert v-else-if="bankAccounts.length > 1 && !selectedBank" title="有多个银行账户，请明确选择要对账的账户；系统不会默认第一户" type="info" :closable="false" />
    <el-alert v-if="queryId('item') && (!selectedBank || !selectedStatementId)" title="待办的调节项目需先明确真实银行账户和原件，系统不会自动在其他账户查找" type="info" :closable="false" />
    <el-alert v-if="originalStatements.length && !authorityReady" data-testid="reconcile-authority-pending" title="后端未核实原件资格及该户账载事实，先核对，不得执行或猜选" type="warning" :closable="false" />
    <el-alert v-else-if="snapshot?.raw.legacy_pending" data-testid="reconcile-legacy-pending"  :title="snapshot.raw.reason_code === 'bank_book_source_changed' ? '账载已变化或明细未核实。请先选择原银行对账单，核对后点击“更正重算（保留原表）”。' : '历史调节表缺确切的原件或该户账载依据，先核对，不能用全账余额冒充这一户'" type="warning" :closable="false" />
    <el-alert v-else-if="snapshot?.raw.requires_statement_selection && !selectedStatementId" data-testid="reconcile-choose-statement" title="有多个不同的合格原件，请明确选择本次对账依据；系统不会任取第一份" type="info" :closable="false" />
    <el-alert v-else-if="snapshot?.raw.book_balance_scope === 'unknown'" title="该银行账户的账载余额未核实，不能把总账1002或其他账户余额当作这户的余额" type="warning" :closable="false" />
    <el-alert v-else-if="snapshot?.raw.reason_code && !reconcileAllowed && !reconciliation?.id" :title="reasonLabel(snapshot.raw.reason_code)" type="warning" :closable="false" />
    <div v-if="originalStatements.length" class="box" style="margin-bottom:16px;" data-testid="reconcile-original-evidence">
      <div class="bh"><span class="bt">该银行对账原件（以原文与后端可办理状态为准）</span></div>
      <table class="tbl">
        <tr><th>原件编号</th><th>原件期间</th><th>原件期初 / 期末</th><th>来源与原文依据</th><th>核对状态</th></tr>
        <tr v-for="stmt in originalStatements" :key="stmt.id" :class="{'statement-focus':stmt.id === selectedStatementId}">
          <td>#{{ stmt.id }}</td><td>{{ stmt.period_start }} 至 {{ stmt.period_end }}</td>
          <td>{{ amountText(stmt.opening_balance) }} / {{ amountText(stmt.closing_balance) }}</td>
          <td>{{ stmt.basis_source_detail || '未登记原依据' }}</td>
          <td>{{ stmt.basis_confirmed === true ? '已人工核对' : stmt.basis_confirmed === false ? '未核对' : '未登记确认状态' }}；{{ statementEligible(stmt.id) ? '可供选择' : reasonLabel(candidate(stmt.id)?.reason_code) }}</td>
        </tr>
      </table>
    </div>
    <div v-if="!writeBusy && reconciliation?.id" class="box" style="margin-bottom:16px;">
      <div class="bh"><span class="bt">调节表摘要</span><span v-if="reconciliation.statement_id">已保留原件 #{{ reconciliation.statement_id }}</span></div>
      <table class="tbl">
        <tr><th>项目</th><th>金额</th></tr>
        <tr v-if="reconciliation.supersedes_id"><td>更正版本</td><td>保留原表 #{{reconciliation.supersedes_id}}；{{reconciliation.correction_reason}}</td></tr>
        <tr><td>银行对账单余额</td><td style="font-weight:600;">{{ amountText(reconciliation.statement_id ? reconciliation.statement_balance : null) }}</td></tr>
        <tr><td>{{ bookBalanceLabel }}</td><td style="font-weight:600;">{{ amountText(reconciliation.book_balance_scope === 'bank_account' ? reconciliation.book_balance : null) }}</td></tr>
        <tr><td>调整后银行余额</td><td>{{ amountText(reconciliation.statement_id && reconciliation.book_balance_scope === 'bank_account' ? reconciliation.adjusted_statement : null) }}</td></tr>
        <tr><td>调整后账面余额（基于总账）</td><td>{{ amountText(reconciliation.book_balance_scope === 'bank_account' ? reconciliation.adjusted_book : null) }}</td></tr>
      </table>
    </div>

    <div v-if="!writeBusy && reconciliation?.items?.length" class="box">
      <div class="bh"><span class="bt">调节项目 ({{ reconciliation.items.length }})</span></div>
      <table class="tbl">
        <tr><th>类型</th><th>金额</th><th>方向</th><th>状态</th><th>原件与性质</th><th>备注</th></tr>
        <tr v-for="item in reconciliation.items" :key="item.id" :class="{ 'row-focus': item.id === highlightItemId }">
          <td>{{ item.item_type }}</td>
          <td style="font-weight:600;">¥{{ formatMoney(item.amount) }}</td>
          <td><span class="bg" :class="item.direction==='in'?'bs':'bd'">{{ item.direction==='in'?'加':'减' }}</span></td>
          <td><StatusTag :status="item.resolved?'resolved':'pending'" :color="item.resolved?'success':'warning'" :label="item.resolved?'已处理':'待处理'" /></td>
          <td>
            <div v-if="item.statement_line_id">原件行 #{{ item.statement_line_id }} · {{ item.statement_line_date }} · {{ item.statement_line_description || '无摘要' }}</div>
            <div v-if="item.fee_kind">已人工确认 {{ item.fee_kind==='bank_fee'?'银行手续费':'银行利息' }}，依据：{{item.fee_basis}}</div>
            <div v-else-if="item.legacy_fee_unverified">历史自动标记，不是已确认性质；{{item.generated_move_id ? "旧凭证 #"+item.generated_move_id+" 保留，需核对" : "须按原件重新人工确认"}}</div>
            <div v-else-if="item.fee_suggestion">摘要提示：可能为{{item.fee_suggestion==='bank_fee'?'银行手续费':'银行利息'}}，不是入账依据。</div>
            <el-button v-if="writable && validAuthority && item.can_confirm_fee" size="small" :disabled="writeBusy" @click="handleConfirmFee(item)">逐行确认{{item.direction==='out'?'银行手续费':'银行利息'}}</el-button>
          </td>
          <td style="color:var(--text-secondary);">{{ item.notes||'-' }}</td>
        </tr>
      </table>
    </div>

    <div v-if="snapshot?.raw.history?.length" class="box" style="margin:16px 0">
      <div class="bh"><span class="bt">调节表历史版本（只读）</span></div>
      <details v-for="old in snapshot.raw.history" :key="old.id">
        <summary>原表 #{{old.id}} · 原状态 {{old.status}} · 后续版本 #{{old.superseded_by_id}}</summary>
        <div>原账载 {{amountText(old.book_balance)}} / 原对账单 {{amountText(old.statement_balance)}}，调节后 {{amountText(old.adjusted_book)}} / {{amountText(old.adjusted_statement)}}</div>
        <div>原匹配：{{old.archived_matches?.map(m => '#'+m.line_id+' → '+(m.matched_tx_ids?.join(',')||'未匹配')).join('；')||'无明细'}}</div>
        <div v-for="item in old.items" :key="item.id">原项 #{{item.id}} · {{item.item_type}} · ¥{{formatMoney(item.amount)}} · {{item.resolved?'已处理':'未处理'}}</div>
      </details>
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
          <FormField label="银行账户" label-width="80px"><el-select v-model="bankEntryForm.bank_account_id" style="width:100%;">
            <el-option v-for="acc in bankAccounts" :key="acc.id" :label="acc.bank_name + '（' + String(acc.account_number || '').slice(-4) + '）'" :value="acc.id" />
          </el-select></FormField>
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
import { ElMessage, ElMessageBox } from 'element-plus'
import StatCards from '../components/StatCards.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatusTag from '../components/StatusTag.vue'
import bankReconcileApi from '../api/bankReconcile'
import bankAccountsApi from '../api/bankAccounts'
import { formatMoney } from '../utils/format'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, DecodeError } from '../composables/readResource'
import { handleError, isResultUnknown } from '../utils/errorHandler'
import { currentMonth, today, periodRange } from '../utils/date'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'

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
const enumsStore = useEnumsStore()
const accountStore = useAccountStore()
const authStore = useAuthStore()
const selectedBankId = ref(null)
const selectedStatementId = ref(null)
const writeBusy = ref(false)

function ledgerKey() {
  return JSON.stringify([accountStore.instanceId, accountStore.currentAccountId,
    accountStore.currentAccount?.ledger_uid, accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,accountStore.currentLedgerState,accountStore.selectionRevision,authStore.username, authStore.sessionRevision])
}
function binding() {
  return { key: ledgerKey(), api: {
    _boundInstanceId: accountStore.instanceId, _boundAccountId: String(accountStore.currentAccountId),
    _boundLedgerUid: accountStore.currentAccount?.ledger_uid,_boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant, _boundAuthSession: authStore.sessionRevision,
  } }
}
function readKey() {
  return JSON.stringify([ledgerKey(), selectedBankId.value, period.value, selectedStatementId.value])
}
function amountText(value) {
  return value == null || value === '' || !Number.isFinite(Number(value)) ? '未核实' : '¥' + formatMoney(value)
}

const bankResource = httpReadResource({
  key: ledgerKey, label: '银行账户',
  async request() {
    const key = ledgerKey()
    const result = await bankAccountsApi.getBankAccounts()
    const { items } = decodeFields(result, {items:'array'}, {label:'银行账户'})
    return {key, items}
  },
  decode: data => data,
})
const bankAccounts = computed(() => bankResource.status.value === 'success' &&
  bankResource.data.value?.key === ledgerKey() ? bankResource.data.value.items : [])
const selectedBank = computed(() => bankAccounts.value.find(row => row.id === selectedBankId.value))

const reconciliationResource = httpReadResource({
  key: readKey, label: '对账原件与调节表',
  async request() {
    const key = readKey(), current = binding(), bank = selectedBank.value?.id
    if (!bank || !period.value) throw new DecodeError('未明确选择银行账户与期间')
    const raw = await bankReconcileApi.getReconciliation(period.value, bank, selectedStatementId.value, current.api)
    decodeFields(raw, {exists:'boolean', statement_imported:'boolean',statement_ids:'array'}, {label:'对账结果'})
    if (raw.bank_account_id !== bank) throw new DecodeError('后端返回的银行账户不等于当前选择')
    // 只查服务端返回的编号，拒绝来源串户。原件资格不能用前端金额或日期推断。
    const statements = await Promise.all(raw.statement_ids.map(id => bankReconcileApi.getBankStatement(id, current.api)))
    // Dates and balances must be actual fields. Null is the explicit historical
    // absence of a bank observation, not zero. Eligibility remains backend-owned.
    const isoDay=value=>typeof value==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(value)&&
      Number.isFinite(Date.parse(value))&&new Date(value).toISOString().slice(0,10)===value
    const amount=value=>value===null||(typeof value==='number'&&Number.isFinite(value))
    if (statements.some((stmt, i) => !stmt||!Number.isInteger(stmt.id)||stmt.id<=0||
        stmt.id !== raw.statement_ids[i] || stmt.bank_account_id !== bank||
        !isoDay(stmt.period_start)||!isoDay(stmt.period_end)||
        !amount(stmt.opening_balance)||!amount(stmt.closing_balance)||
        !(stmt.basis_source_detail===null||typeof stmt.basis_source_detail==='string')||
        !(stmt.basis_confirmed===null||typeof stmt.basis_confirmed==='boolean'))) {
      throw new DecodeError('返回的对账原件归属或原始依据不完整')
    }
    return {key,raw,statements}
  },
  decode: data => data,
})
const snapshot = computed(() => selectedBank.value && reconciliationResource.status.value === 'success' &&
  reconciliationResource.data.value?.key === readKey() ? reconciliationResource.data.value : null)
const originalStatements = computed(() => snapshot.value?.statements || [])
const statementImported = computed(() => snapshot.value?.raw.statement_imported === true)
const statementLabel = computed(() => !snapshot.value ? '—' : statementImported.value ? '已导入'
  : originalStatements.value.length ? '已导入，暂无合格原件' : '未导入')
const rawFact = computed(() => snapshot.value?.raw)
const reconciliation = computed(() => {
  const fact = rawFact.value
  if (!fact?.exists) return null
  if (fact.legacy_pending && selectedStatementId.value == null) return fact
  if (!selectedStatementId.value || fact.statement_id !== selectedStatementId.value) return null
  return fact
})
const loading = computed(() => bankResource.status.value === 'loading' ||
  (selectedBank.value && reconciliationResource.status.value === 'loading'))
// 后端同时给出候选资格、操作许可、确切分户口径；旧版本缺一个都不猜。
const authorityReady = computed(() => Boolean(rawFact.value) &&
  Array.isArray(rawFact.value.statement_candidates) && Array.isArray(rawFact.value.eligible_statement_ids) &&
  ['bank_account','unknown'].includes(rawFact.value.book_balance_scope) &&
  ['can_reconcile','can_generate','can_confirm'].every(k => typeof rawFact.value[k] === 'boolean') &&
  rawFact.value.statement_candidates.every(item => Number.isInteger(item.statement_id)
    && typeof item.eligible === 'boolean' && originalStatements.value.some(stmt=>stmt.id===item.statement_id)))
function candidate(id) {
  return authorityReady.value ? rawFact.value.statement_candidates.find(x=>x.statement_id===id) : null
}
function statementEligible(id) {
  return authorityReady.value && candidate(id)?.eligible === true && rawFact.value.eligible_statement_ids.includes(id)
}
const selectedEligible = computed(() => Boolean(selectedStatementId.value && statementEligible(selectedStatementId.value)))
const validAuthority = computed(() => authorityReady.value && selectedEligible.value &&
  rawFact.value.book_balance_scope === 'bank_account' && rawFact.value.legacy_pending !== true)
const writable=computed(()=>accountStore.currentLedgerWritable)
const reconcileAllowed = computed(() => writable.value && validAuthority.value && rawFact.value.can_reconcile === true)
const canRevise = computed(() => writable.value && authorityReady.value && selectedEligible.value && Boolean(reconciliation.value?.id) && rawFact.value.can_revise === true)
const canGenerate = computed(() => writable.value && validAuthority.value && Boolean(reconciliation.value?.id) && rawFact.value.can_generate === true)
const canConfirm = computed(() => writable.value && validAuthority.value && Boolean(reconciliation.value?.id) && rawFact.value.can_confirm === true)
const bookBalanceLabel = computed(() => reconciliation.value?.book_balance_scope === 'bank_account'
  ? '所选银行账户账载余额' : '该户账载余额待核')
function reasonLabel(code) {
  const messages = {
    PERIOD_CLOSED: '该期间已结账',
    TRUTH_SOURCE_FIELD_MISSING: '原件或账载依据缺失',
    DATA_INTEGRITY_ERROR: '来源冲突或数据待核对',
    BANK_ACCOUNT_NOT_FOUND: '找不到该银行账户',
  }
  return messages[code] || '后端判定暂不可办理，请核对原件和账载依据'
}
function statementOption(stmt) {
  return '#' + stmt.id + ' · ' + stmt.period_start + ' 至 ' + stmt.period_end + ' · 期末 ' + amountText(stmt.closing_balance)
}
async function refreshBankAccounts() {
  const key = ledgerKey()
  await bankResource.reload()
  if (ledgerKey() !== key || bankResource.status.value !== 'success') return
  if (!selectedBank.value) {
    const requested = queryId('bank_account_id')
    // A todo target must be an actual account in this ledger. Never substitute
    // a different bank if the requested account is no longer available.
    selectedBankId.value = hasQuery('bank_account_id')
      ? (requested !== null && bankAccounts.value.some(row => row.id === requested) ? requested : null)
      : (bankAccounts.value.length === 1 ? bankAccounts.value[0].id : null)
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
  bank_account_id: null, entry_type: 'bank_fee', amount: 0, transaction_date: today(), description: ''
})

const statusColor = computed(() => {
  const s = reconciliation.value?.status
  if (!s) return 'text-placeholder'
  if (s === 'confirmed') return 'success'
  if (s === 'pending') return 'warning'
  return 'primary'
})

function hasQuery(key) {
  return Object.prototype.hasOwnProperty.call(route.query, key)
}
function queryId(key) {
  const raw = route.query[key]
  if (typeof raw !== 'string' || !/^[1-9]\d*$/.test(raw)) return null
  const id = Number(raw)
  return Number.isSafeInteger(id) ? id : null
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
})

const highlightItemId = ref(null)
let locatedItemId = null
// 触发时机：对账结果每次变化都尝试（含加载失败/该期无对账单——不能只盯 items，
// 否则失败态 getter 值不变、定位静默未执行）；定位按参数值只消费一次——
// 重查/确认不重复警告，重新带参进入才重试
watch([reconciliation, snapshot, () => route.query.item], () => {
  const id = queryId('item')
  if (id === null || id === locatedItemId || !snapshot.value || !selectedBank.value || !selectedEligible.value) return
  locatedItemId = id
  const items = reconciliation.value?.items || []
  const row = items.find(item => item.id === id)
  if (!row) {
    ElMessage.warning(`待核对的调节项目 #${id} 不在当前对账结果中，可能已处理或属于其他期间；请核对期间后查找。`)
    return
  }
  highlightItemId.value = id
})

async function loadReconciliation() {
  if (!period.value || !selectedBank.value) return false
  const key = readKey()
  await reconciliationResource.reload()
  if (key !== readKey()) return false
  if (reconciliationResource.status.value === 'error') {
    handleError(reconciliationResource.error.value, { defaultMsg: '获取对账结果失败' })
    return false
  }
  // 显式保存过的合格原件是原事实；没有保存来源时，仅唯一合格允许预选。
  // 多份候选的首尾、金额、创建时间都不是选择依据。
  if (!selectedStatementId.value && authorityReady.value && rawFact.value.legacy_pending !== true) {
    const saved = rawFact.value.statement_id
    const eligible = rawFact.value.eligible_statement_ids.filter(statementEligible)
    const requested = queryId('statement_id')
    const requestedBank = queryId('bank_account_id')
    // A requested original is usable only after the actual bank/window
    // response proves it eligible; an invalid target must not select another.
    const selected = hasQuery('statement_id') && requestedBank === selectedBankId.value
      ? (requested !== null && statementEligible(requested) ? requested : null)
      : saved && statementEligible(saved) ? saved : eligible.length === 1 ? eligible[0] : null
    if (selected) {
      selectedStatementId.value = selected
      return false // 新键的 watch 会独立读回，不使未选旧请求授权本次写
    }
  }
  return Boolean(snapshot.value)
}

async function refreshSelection() {
  const key = ledgerKey()
  await refreshBankAccounts()
  if (ledgerKey() !== key || bankResource.status.value !== 'success') return false
  if (!selectedBank.value) return false
  return loadReconciliation()
}

let importBinding = null, entryBinding = null
const showImportDialog = async () => {
  if(!writable.value)return
  const key = ledgerKey()
  await refreshBankAccounts()
  if (ledgerKey() !== key || !bankAccounts.value.length) return
  const { start, end } = periodRange(period.value)
  importBinding = binding()
  stmtForm.value = {
    bank_account_id: selectedBank.value?.id ?? null,
    period_start:start, period_end:end,
    opening_balance:null, closing_balance:null,
    basis_source_type:'', basis_source_detail:'', basis_confirmed:false, lines:[]
  }
  importDialogVisible.value=true
}

// 写入只有一次；随后从同一选定账套/银行/原件重新 GET，不用旧数据冒充成功读回。
async function writeThenRead({current,request,successText,close,after,verify}) {
  if (!writable.value || writeBusy.value || current.key !== ledgerKey()) return
  const original = readKey()
  writeBusy.value = true
  try {
    await request()
    if (ledgerKey() !== current.key) return
    if (original !== readKey()) {
      ElMessage.warning('操作结果属于原银行或原件，请回原选择核对，不要重复提交')
      return
    }
    close?.()
    after?.()
    const complete = await refreshSelection()
    if (ledgerKey() !== current.key) return
    if (complete && (!verify || verify())) ElMessage.success(successText)
    else ElMessage.warning('本次请求已收到成功回执，但对应银行、原件及调节表待刷新。请重新读取，勿重复提交。')
  } catch (error) {
    if (ledgerKey() === current.key && original === readKey()) {
      handleError(error, {defaultMsg:'未收到明确业务结果，请核对原操作，勿重复提交'})
      // 明确校验失败可保留表单纠正；可能已经入账则关旧表单，仅GET读回，不自动重发。
      if (isResultUnknown(error)) close?.()
      await refreshSelection()
    }
  } finally { writeBusy.value = false }
}
const handleImport = async () => {
  const current = importBinding
  const data = stmtForm.value
  if (!current || current.key !== ledgerKey() || !bankAccounts.value.some(a=>a.id===data.bank_account_id) || writeBusy.value) return
  importing.value=true
  try {
    await writeThenRead({
      current, request:()=>bankReconcileApi.importBankStatement(data,current.api), successText:'对账单导入成功',
      close:()=>{importDialogVisible.value=false},
      after:()=>{
        selectedBankId.value=data.bank_account_id
        selectedStatementId.value=null
        if (typeof data.period_start === 'string' && PERIOD_PATTERN.test(data.period_start.slice(0,7))) {
          period.value=data.period_start.slice(0,7)
        }
      },
    })
  } finally { importing.value=false }
}
const handleReconcile = () => {
  if (!reconcileAllowed.value || writeBusy.value) return
  const current=binding(), month=period.value, bank=selectedBankId.value, statement=selectedStatementId.value
  return writeThenRead({
    current, request:()=>bankReconcileApi.reconcileBank(month,bank,statement,current.api), successText:'对账完成',
    verify:()=>reconciliation.value?.statement_id===statement && reconciliation.value?.bank_account_id===bank,
  })
}
const handleRevise = async () => {
  if (!canRevise.value || writeBusy.value) return
  const current=binding(), prev=reconciliation.value.id, key=readKey()
  let reason
  try {
    const result=await ElMessageBox.prompt('说明账载为何变化或为何需要更正。原调节表及匹配证据将保留，不改动银行流水、凭证。', '明确更正调节表', {inputType:'textarea',inputValidator:v=>Boolean(v?.trim())||'请输入更正原因'})
    reason=result.value.trim()
  } catch { return }
  if (key!==readKey() || current.key!==ledgerKey() || reconciliation.value?.id!==prev || !canRevise.value) return
  return writeThenRead({current,request:()=>bankReconcileApi.reviseReconciliation(prev,reason,current.api),
    successText:'已生成更正版本，原表历史留存',verify:()=>reconciliation.value?.supersedes_id===prev})
}
const handleConfirmFee = async item => {
  if (!writable.value || !validAuthority.value || !item.can_confirm_fee || writeBusy.value) return
  const current=binding(), key=readKey(), id=reconciliation.value.id, itemId=item.id, lineId=item.statement_line_id
  const kind=item.direction==='out'?'bank_fee':'interest_income'
  let basis
  try {
    const result=await ElMessageBox.prompt(`核对银行原件行 #${lineId}（${item.statement_line_date} / ¥${formatMoney(item.amount)} / ${item.statement_line_description||'无摘要'}）。只有明确是银行自身手续费或结息才确认；普通消费、物业费不得确认。请输入原件证据（不能只凭摘要关键词）。`,'人工逐行确认性质',{inputType:'textarea',inputValidator:v=>Boolean(v?.trim())||'请输入实际核实依据'})
    basis=result.value.trim()
  } catch {return}
  if (key!==readKey() || current.key!==ledgerKey() || reconciliation.value?.id!==id
      || !reconciliation.value?.items?.some(i=>i.id===itemId && i.statement_line_id===lineId && i.can_confirm_fee)) return
  return writeThenRead({current,request:()=>bankReconcileApi.confirmReconciliationFee(id,itemId,{statement_line_id:lineId,fee_kind:kind,basis},current.api),
    successText:'原件性质已人工确认，尚未入账',verify:()=>reconciliation.value?.items?.some(i=>i.id===itemId&&i.fee_kind===kind)})
}
const handleGenerateEntry = () => {
  if (!canGenerate.value || writeBusy.value) return
  const current=binding(), id=reconciliation.value.id
  return writeThenRead({current,request:()=>bankReconcileApi.generateReconciliationEntry(id,current.api),
    successText:'补录凭证已生成',verify:()=>reconciliation.value?.id===id})
}
const handleConfirm = () => {
  if (!canConfirm.value || writeBusy.value) return
  const current=binding(), id=reconciliation.value.id
  return writeThenRead({current,request:()=>bankReconcileApi.confirmReconciliation(id,current.api),
    successText:'调节表已确认',verify:()=>reconciliation.value?.id===id && reconciliation.value?.status==='confirmed'})
}

const showBankEntryDialog = () => {
  if (!writable.value || !selectedBank.value || writeBusy.value) return
  entryBinding=binding()
  bankEntryForm.value = {
    bank_account_id:selectedBank.value.id, entry_type:'bank_fee', amount:0, transaction_date:today(), description:''
  }
  bankEntryDialogVisible.value=true
}
const handleBankEntry = async () => {
  const current=entryBinding, data=bankEntryForm.value
  if (!current || current.key !== ledgerKey() || !bankAccounts.value.some(a=>a.id===data.bank_account_id) || writeBusy.value) return
  bankEntering.value=true
  try {
    await writeThenRead({current,request:()=>bankReconcileApi.createBankEntry(data,current.api),successText:'录入成功',
      close:()=>{bankEntryDialogVisible.value=false},
      after:()=>{if(selectedBankId.value!==data.bank_account_id) {
        selectedBankId.value=data.bank_account_id; selectedStatementId.value=null
      }}})
  } finally { bankEntering.value=false }
}

enumsStore.fetchEnums()
watch(ledgerKey, () => {
  bankResource.invalidate()
  reconciliationResource.invalidate()
  selectedBankId.value=null
  selectedStatementId.value=null
  importDialogVisible.value=false
  bankEntryDialogVisible.value=false
  importBinding=null
  entryBinding=null
  refreshBankAccounts()
}, {immediate:true})
watch([() => route.query.bank_account_id, () => route.query.statement_id], () => {
  const requested = queryId('bank_account_id')
  if (!hasQuery('bank_account_id') || bankResource.status.value !== 'success') return
  selectedBankId.value = requested !== null && bankAccounts.value.some(row => row.id === requested) ? requested : null
  selectedStatementId.value = null
  if (selectedBank.value) loadReconciliation()
})
watch([selectedBankId, period], () => {
  reconciliationResource.invalidate()
  selectedStatementId.value=null
  loadReconciliation()
})
watch(selectedStatementId, () => {
  if (selectedStatementId.value !== null) loadReconciliation()
})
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
