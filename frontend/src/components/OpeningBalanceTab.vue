<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">期初余额设置</span>
        </div>
      </template>

      <FlowGuidance data-testid="opening-balance-next" title="先对齐启用日和期初凭据" check>
        这里保存已有资金、欠款和资产的期初，不是登记新收款。资产负债平衡只表示算式对，仍需核对来源。
      </FlowGuidance>
      <el-form :model="form" :rules="rules" ref="formRef" class="ob-main-form">
        <div class="ob-date">
          <span class="ob-date-label">期初日期</span>
          <el-date-picker v-model="form.date" type="date" placeholder="选择日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" style="width:200px" />
        </div>

        <div class="ob-groups">
          <div v-for="(g, gi) in groups" :key="gi" class="ob-group" :style="{ borderLeftColor: g.color }">
            <div class="ob-group-header">
              <span class="ob-group-tag" :style="{ background: g.bg, color: g.color }">{{ g.label }}</span>
            </div>
            <div class="ob-group-body">
              <div v-for="f in g.fields" :key="f.key" class="ob-field">
                <span class="ob-field-label">{{ f.label }}</span>
                <el-input-number
                  v-model="form[f.key]"
                  :precision="2"
                  :min="f.allowNegative ? -Infinity : 0"
                  controls-position="right"
                  style="width:100%"
                  size="small"
                />
              </div>
            </div>
          </div>
        </div>

        <OpeningBankAllocation v-model="formBankItems" v-model:pending-confirmed="formPendingConfirmed"
          :total="form.bank_balance" :accounts="bankAccounts" :status="bankStatus" :disabled="writingOpening"
          :allow-pending="true" @reload="loadData" />
        <el-alert v-if="openingNeedsReview" data-testid="opening-result-pending" title="上一笔期初操作结果待核对，不能重新登记" type="warning" :closable="false">
          <el-button size="small" @click="reviewOpening">重新读取并核对</el-button>
        </el-alert>

        <div class="ob-bar" :class="isBalanced ? 'ob-bar-ok' : 'ob-bar-err'">
          <div class="ob-bar-left">
            <span class="ob-bar-icon">{{ isBalanced ? '✓' : '✗' }}</span>
            <span>{{ isBalanced ? '资产负债平衡' : '资产负债不平衡' }}</span>
          </div>
          <div class="ob-bar-right">
            <span>资产 {{ moneyDisplay(totalAssets) }}</span>
            <span class="ob-bar-vs">{{ isBalanced ? '=' : '≠' }}</span>
            <span>负债 {{ moneyDisplay(totalLiabilities) }}</span>
            <span class="ob-bar-vs">+</span>
            <span>权益 {{ moneyDisplay(totalEquity) }}</span>
          </div>
        </div>

        <div style="display:flex;gap:12px;margin-top:20px;">
          <el-button type="primary" @click="handleSave" :loading="saving" :disabled="!formAllocation.valid || !historyReady || writingOpening || openingNeedsReview" size="large">保存期初</el-button>
          <el-button @click="resetForm">重置</el-button>
        </div>
      </el-form>

      <div class="ob-history">
        <div class="ob-history-title">历史记录
          <span class="ob-history-note">只读：不能直接编辑或删除，更正请走「更正」入口</span>
        </div>
        <el-table :data="historyList" stripe style="width:100%" v-loading="historyLoading">
          <template #empty>
          <!-- 读取失败不得显示「暂无历史记录」 -->
          <el-empty v-if="historyResource.status.value === 'error'" data-testid="opening-balance-error"
                    description="期初余额历史读取失败，不能当作没有历史记录">
            <el-button size="small" @click="loadData">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="historyResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无历史记录" />
        </template>
          <el-table-column prop="date" label="期初日期" min-width="120" />
          <el-table-column label="资产" min-width="120" align="right">
            <template #default="{ row }"><span class="money">{{ moneyDisplay(calculateTotalAssets(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="负债" min-width="120" align="right">
            <template #default="{ row }"><span class="money">{{ moneyDisplay(calculateTotalLiabilities(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="权益" min-width="120" align="right">
            <template #default="{ row }"><span class="money">{{ moneyDisplay(calculateTotalEquity(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="银行分户" min-width="150">
            <template #default="{row}"><span data-testid="opening-bank-status">{{ allocationStatusLabel(row) }}</span></template>
          </el-table-column>
          <el-table-column label="操作" width="230" fixed="right">
            <template #default="{ row }">
              <el-button size="small" link type="primary" @click="openDetail(row)">查看</el-button>
              <el-button size="small" link type="warning" :disabled="writingOpening || openingNeedsReview" @click="openCorrection(row)">更正</el-button>
              <el-button v-if="row.can_bind === true && row.bank_allocation_status === 'pending'" size="small" link type="primary"
                data-testid="opening-bind-banks" :disabled="!bankAccounts.length || writingOpening || openingNeedsReview" @click="openBankBinding(row)">明确分户</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>

    <el-dialog v-model="recordDialogVisible" :title="recordDialogTitle" width="min(720px, calc(100vw - 32px))"
      data-testid="opening-record-dialog">
      <div v-if="activeRecord" class="ob-record">
        <dl class="ob-record-facts">
          <div><dt>记录编号</dt><dd data-testid="opening-record-id">#{{ activeRecord.id }}</dd></div>
          <div><dt>期初日期</dt><dd>{{ activeRecord.date }}</dd></div>
          <div><dt>创建时间</dt><dd>{{ formatDateTime(activeRecord.created_at) }}</dd></div>
        </dl>
        <div class="ob-record-voucher">
          <span>原凭证：</span>
          <a v-if="journalHref(activeRecord)" :href="journalHref(activeRecord)" target="_blank" rel="noopener"
            data-testid="opening-original-voucher">查看原凭证 #{{ activeRecord.journal_move_id }} ↗</a>
          <span v-else data-testid="opening-original-voucher-missing">未找到对应凭证</span>
        </div>

        <section data-testid="opening-existing-allocation" class="ob-record-guidance">
          <strong>{{ allocationStatusLabel(activeRecord) }}</strong>
          <template v-if="activeRecord.bank_allocation_status === 'allocated'">
            <p v-for="item in activeRecord.bank_items || []" :key="item.allocation_id ?? item.bank_account_id">
              {{ bankName(item.bank_account_id) }}：¥{{ formatMoney(item.amount) }}
            </p>
          </template>
          <p v-else-if="activeRecord.bank_allocation_status === 'pending'">总额已登记，实际银行分户待明确。绑定不生成第二张总额凭证。</p>
          <p v-else-if="activeRecord.bank_allocation_status == null">历史分户缺依据，不能用首个银行账户或当前余额猜测。</p>
          <p v-if="activeRecord.bank_allocation_status === 'pending' && activeRecord.can_bind !== true">{{ bindReasonLabel(activeRecord.bind_reason_code) }}</p>
          <p v-if="activeRecord.bank_allocation_status === 'pending' && !bankAccounts.length && bankStatus==='success'">
            先到 <router-link to="/bank-accounts">银行账户</router-link> 建立实际银行账户，再回来核对绑定。
          </p>
          <el-button v-if="activeRecord.can_bind === true && activeRecord.bank_allocation_status === 'pending'"
            :disabled="!bankAccounts.length || writingOpening || openingNeedsReview" @click="openBankBinding(activeRecord)">明确分户</el-button>
        </section>

        <template v-if="recordDialogMode === 'view'">
          <div class="ob-record-groups">
            <div v-for="(g, gi) in groups" :key="gi" class="ob-record-group">
              <div class="ob-record-group-label">{{ g.label }}</div>
              <div v-for="f in g.fields" :key="f.key" class="ob-record-field">
                <span>{{ f.label }}</span>
                <span class="money">{{ moneyDisplay(activeRecord[f.key]) }}</span>
              </div>
            </div>
          </div>
          <div class="ob-record-totals">
            <span>资产 {{ moneyDisplay(calculateTotalAssets(activeRecord)) }}</span>
            <span>负债 {{ moneyDisplay(calculateTotalLiabilities(activeRecord)) }}</span>
            <span>权益 {{ moneyDisplay(calculateTotalEquity(activeRecord)) }}</span>
            <span :class="recordBalanced ? 'ob-record-ok' : 'ob-record-err'">{{ recordBalanced ? '资产负债平衡' : '资产负债不平衡' }}</span>
          </div>
          <p class="ob-record-guidance">期初记录只读，不能直接编辑或删除；如需更正请走「更正」入口。</p>
        </template>

        <template v-else>
          <el-alert type="warning" :closable="false" show-icon
            data-testid="opening-correction-readonly"
            title="期初记录只读：不能直接编辑、删除或重建"
            description="更正按更正流程办理：先预览更正前后影响，确认后保留原记录和原凭证为历史，新期初只生效一次。" />
          <p class="ob-record-guidance" data-testid="opening-correction-guidance">
            办理更正时请引用记录编号 #{{ activeRecord.id }}<template v-if="activeRecord.journal_move_id"> 和原凭证 #{{ activeRecord.journal_move_id }}</template>，便于追溯。
          </p>

          <el-form :model="correctionForm" :rules="rules" ref="correctionFormRef" class="ob-correction-form">
            <div class="ob-date ob-date-compact">
              <span class="ob-date-label">新期初日期</span>
              <el-date-picker v-model="correctionForm.date" type="date" placeholder="选择日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" style="width:200px" />
            </div>
            <div class="ob-groups">
              <div v-for="(g, gi) in groups" :key="gi" class="ob-group" :style="{ borderLeftColor: g.color }">
                <div class="ob-group-header">
                  <span class="ob-group-tag" :style="{ background: g.bg, color: g.color }">{{ g.label }}</span>
                </div>
                <div class="ob-group-body">
                  <div v-for="f in g.fields" :key="f.key" class="ob-field">
                    <span class="ob-field-label">{{ f.label }}</span>
                    <el-input-number v-model="correctionForm[f.key]" :precision="2"
                      :min="f.allowNegative ? -Infinity : 0"
                      controls-position="right" style="width:100%" size="small" />
                  </div>
                </div>
              </div>
            </div>
            <OpeningBankAllocation test-id="opening-correction-bank-allocation"
              v-model="correctionBankItems" v-model:pending-confirmed="correctionPendingConfirmed"
              :total="correctionForm.bank_balance" :accounts="bankAccounts" :status="bankStatus"
              :allow-pending="true" :disabled="writingOpening" @reload="loadData" />
            <div class="ob-bar" :class="correctionBalanced ? 'ob-bar-ok' : 'ob-bar-err'">
              <div class="ob-bar-left">
                <span class="ob-bar-icon">{{ correctionBalanced ? '✓' : '✗' }}</span>
                <span>{{ correctionBalanced ? '资产负债平衡' : '资产负债不平衡' }}</span>
              </div>
              <div class="ob-bar-right">
                <span>资产 {{ moneyDisplay(correctionTotalAssets) }}</span>
                <span class="ob-bar-vs">{{ correctionBalanced ? '=' : '≠' }}</span>
                <span>负债 {{ moneyDisplay(correctionTotalLiabilities) }}</span>
                <span class="ob-bar-vs">+</span>
                <span>权益 {{ moneyDisplay(correctionTotalEquity) }}</span>
              </div>
            </div>
          </el-form>

          <div v-if="correctionPreview" class="ob-preview" data-testid="opening-correction-preview">
            <el-alert v-if="correctionPreview.can_apply" type="success" :closable="false" show-icon
              data-testid="opening-correction-applyable"
              title="可以更正：确认后旧期初冲红，新期初只生效一次"
              :description="previewApplyDescription" />
            <el-alert v-else type="error" :closable="false" show-icon
              data-testid="opening-correction-blocked"
              title="不能自动更正：本次未改动库存、资金和凭证"
              :description="previewBlockedDescription" />
            <table v-if="correctionPreview.before" class="ob-preview-table" data-testid="opening-preview-table">
              <thead>
                <tr><th>项目</th><th>更正前（当前生效期初）</th><th>更正后（新期初）</th><th>变化</th></tr>
              </thead>
              <tbody>
                <tr>
                  <td>期初日期</td>
                  <td>{{ previewBeforeDates }}</td>
                  <td>{{ correctionPreview.after.date }}</td>
                  <td>—</td>
                </tr>
                <tr>
                  <td>银行存款</td>
                  <td>¥{{ formatMoney(correctionPreview.before.opening_bank_balance) }}</td>
                  <td>¥{{ formatMoney(correctionPreview.after.bank_balance) }}</td>
                  <td>{{ signedMoney(correctionPreview.changes.bank_balance) }}</td>
                </tr>
                <tr>
                  <td>存货价值</td>
                  <td>¥{{ formatMoney(correctionPreview.before.opening_inventory_value) }}</td>
                  <td>¥{{ formatMoney(correctionPreview.after.inventory_value) }}</td>
                  <td>{{ signedMoney(correctionPreview.changes.inventory_value) }}</td>
                </tr>
                <tr>
                  <td>库存数量</td>
                  <td>{{ formatQuantity(correctionPreview.before.inventory_quantity) }}</td>
                  <td>{{ formatQuantity(correctionPreview.after.inventory_quantity) }}</td>
                  <td>{{ signedQuantity(correctionPreview.changes.inventory_quantity) }}</td>
                </tr>
                <tr>
                  <td>总资产</td>
                  <td>¥{{ formatMoney(correctionPreview.before.opening_total_assets) }}</td>
                  <td>¥{{ formatMoney(correctionPreview.after.total_assets) }}</td>
                  <td>{{ signedMoney(correctionPreview.changes.total_assets) }}</td>
                </tr>
                <tr>
                  <td>负债合计</td>
                  <td>¥{{ formatMoney(correctionPreview.before.opening_total_liabilities) }}</td>
                  <td>¥{{ formatMoney(correctionPreview.after.total_liabilities) }}</td>
                  <td>{{ signedMoney(correctionPreview.changes.total_liabilities) }}</td>
                </tr>
                <tr>
                  <td>权益合计</td>
                  <td>¥{{ formatMoney(correctionPreview.before.opening_total_equity) }}</td>
                  <td>¥{{ formatMoney(correctionPreview.after.total_equity) }}</td>
                  <td>{{ signedMoney(correctionPreview.changes.total_equity) }}</td>
                </tr>
              </tbody>
            </table>
            <p v-if="correctionPreview.affected_periods?.length" class="ob-record-guidance"
              data-testid="opening-preview-periods">
              影响期间：{{ correctionPreview.affected_periods[0] }}<template v-if="correctionPreview.affected_periods.length > 1"> 至 {{ correctionPreview.affected_periods[correctionPreview.affected_periods.length - 1] }}</template>
            </p>
          </div>
        </template>
      </div>
      <template v-if="recordDialogMode === 'correct'" #footer>
        <el-button @click="recordDialogVisible = false">取消</el-button>
        <el-button :loading="previewing" data-testid="opening-correction-preview-btn"
          @click="previewCorrection">预览更正影响</el-button>
        <el-button type="warning" :loading="correcting" :disabled="!canConfirmCorrection"
          data-testid="opening-correction-confirm-btn" @click="confirmCorrection">确认更正</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="bindDialogVisible" title="明确期初银行分户（不重复入账）"
      width="min(680px, calc(100vw - 32px))" data-testid="opening-bind-dialog">
      <p v-if="bindRecord">原期初 #{{ bindRecord.id }} · {{ bindRecord.date }} · 银行存款总额 ¥{{ formatMoney(bindRecord.bank_balance) }}</p>
      <OpeningBankAllocation v-if="bindRecord" test-id="opening-bind-allocation" v-model="bindBankItems"
        :total="bindRecord.bank_balance" :accounts="bankAccounts" :status="bankStatus"
        :disabled="writingOpening" @reload="loadData" />
      <template #footer>
        <el-button @click="bindDialogVisible=false">取消</el-button>
        <el-button type="primary" :loading="bindingBank" :disabled="!bindAllocation.valid || !canBindRecord || writingOpening || openingNeedsReview"
          data-testid="opening-bind-confirm" @click="confirmBinding">确认分户，不重复入账</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import OpeningBankAllocation from './OpeningBankAllocation.vue'
import { ref, computed, watch, nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import financeApi from '../api/finance'
import bankAccountsApi from '../api/bankAccounts'
import {bankAllocationReview, allocationStatusLabel, bindReasonLabel, moneyCents} from '../utils/openingBankAllocation'
import { formatMoney, formatDateTime } from '../utils/format'
import { MONEY_TOLERANCE, amountOrNull } from '../constants/money'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList, decodeFields } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { handleError, isResultUnknown } from '../utils/errorHandler'
import { today } from '../utils/date'

const formRef = ref(null)
const saving = ref(false)
const accountStore = useAccountStore()
const authStore = useAuthStore()
const router = useRouter()
const openingNeedsReview=ref(false)
function ledgerKey() {
  return JSON.stringify([accountStore.instanceId,accountStore.currentAccountId,
    accountStore.currentAccount?.ledger_uid,accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,accountStore.currentLedgerState,accountStore.selectionRevision,authStore.username,authStore.sessionRevision])
}
function scopeBinding() {
  return {key:ledgerKey(),api:{
    _boundInstanceId:accountStore.instanceId,_boundAccountId:String(accountStore.currentAccountId),
    _boundLedgerUid:accountStore.currentAccount?.ledger_uid,_boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant,_boundAuthSession:authStore.sessionRevision,
  }}
}
function ownScope(binding) {return binding?.key===ledgerKey()}

// 期初余额历史：后端 GET /api/opening-balances 直接返回数组（不是分页信封）。
// 读取走取数资源：失败与空严格分开，失败不再渲染成「暂无历史记录」。
const historyResource = httpReadResource({
  async request() {
    const current=scopeBinding()
    return {key:current.key,rows:decodeList(await financeApi.getOpeningBalances(current.api),{label:'期初余额历史'})}
  },
  decode: value=>value,
  isEmpty: value=>value.rows.length===0,
  key: ledgerKey,
  label: '期初余额历史',
})
const historyReady = computed(() => historyResource.status.value==='success' && historyResource.data.value?.key===ledgerKey())
const historyList = computed(() => historyReady.value ? historyResource.data.value.rows : [])
const historyLoading = computed(() => historyResource.status.value === 'loading')
const bankResource=httpReadResource({
  key:ledgerKey,label:'期初分户银行账户',
  async request(){
    const current=scopeBinding()
    const raw=await bankAccountsApi.getBankAccounts(current.api)
    const items=decodeFields(raw,{items:'array'},{label:'银行账户'}).items
    if(items.some(row=>!positiveId(row?.id) || !sameBoundAccount(row,current) ||
      typeof row.bank_name!=='string' || !row.bank_name.trim() || typeof row.account_number!=='string') ||
      new Set(items.map(row=>row.id)).size!==items.length)throw Error('银行账户原件或所属账本待核')
    return {key:current.key,items}
  },decode:value=>value,
})
const bankStatus=computed(()=>bankResource.status.value==='success' && bankResource.data.value?.key!==ledgerKey() ? 'loading' : bankResource.status.value)
const bankAccounts=computed(()=>bankStatus.value==='success'?bankResource.data.value.items:[])
function bankName(id){return bankAccounts.value.find(x=>x.id===id)?.bank_name || '银行账户 #' + id}

const defaultForm = () => ({
  date: today(),
  cash_balance: 0, bank_balance: 0, accounts_receivable: 0, inventory_value: 0,
  fixed_assets_original: 0, accumulated_depreciation: 0, intangible_assets_original: 0, accumulated_amortization: 0,
  accounts_payable: 0, tax_payable: 0,
  long_term_borrowings: 0,
  paid_in_capital: 0, retained_earnings: 0
})

const form = ref(defaultForm())
const formBankItems=ref([])
const formPendingConfirmed=ref(false)
const correctionBankItems=ref([])
const correctionPendingConfirmed=ref(false)
const formAllocation=computed(()=>bankAllocationReview(form.value.bank_balance,formBankItems.value,bankAccounts.value,{
  readReady:bankStatus.value==='success',allowPending:true,pendingConfirmed:formPendingConfirmed.value,
}))
const correctionAllocation=computed(()=>bankAllocationReview(correctionForm.value.bank_balance,correctionBankItems.value,bankAccounts.value,{
  readReady:bankStatus.value==='success',allowPending:true,pendingConfirmed:correctionPendingConfirmed.value,
}))
const rules = { date: [{ required: true, message: '请选择期初日期', trigger: 'change' }] }

const groups = [
  { label: '流动资产', color: 'var(--primary)', bg: 'var(--primary-light)', fields: [
    { key: 'cash_balance', label: '现金余额' },
    { key: 'bank_balance', label: '银行存款' },
    { key: 'accounts_receivable', label: '应收账款' },
    { key: 'inventory_value', label: '库存价值' },
  ]},
  { label: '非流动资产', color: 'var(--warning)', bg: 'var(--warning-light)', fields: [
    { key: 'fixed_assets_original', label: '固定资产原值' },
    { key: 'accumulated_depreciation', label: '累计折旧' },
    { key: 'intangible_assets_original', label: '无形资产原值' },
    { key: 'accumulated_amortization', label: '累计摊销' },
  ]},
  { label: '流动负债', color: 'var(--danger)', bg: 'var(--danger-light)', fields: [
    { key: 'accounts_payable', label: '应付账款' },
    { key: 'tax_payable', label: '应交税费' },
  ]},
  { label: '非流动负债', color: 'var(--success)', bg: 'var(--success-light)', fields: [
    { key: 'long_term_borrowings', label: '长期借款' },
  ]},
  { label: '权益', color: 'var(--primary)', bg: 'var(--primary-light)', fields: [
    { key: 'paid_in_capital', label: '实收资本' },
    // 累计亏损时未分配利润为负（记借方 4104），输入框不设 0 下限
    { key: 'retained_earnings', label: '未分配利润', allowNegative: true },
  ]},
]

const OPENING_FIELDS = groups.flatMap(g => g.fields.map(f => f.key))

function positiveId(value){return Number.isSafeInteger(value)&&value>0}
function sameBoundAccount(row,current){
  return positiveId(row?.account_id)&&String(row.account_id)===current?.api?._boundAccountId
}
function openingCents(value){
  if(typeof value!=='string'&&typeof value!=='number')return null
  const text=String(value)
  const negative=text.startsWith('-')
  const cents=moneyCents(negative?text.slice(1):text)
  return cents===null?null:negative?-cents:cents
}
function sameOpeningAmounts(row,expected,allowUnknown=false){
  return !!row && !!expected && OPENING_FIELDS.every(key=>
    Object.hasOwn(row,key)&&Object.hasOwn(expected,key)&&
    (expected[key]===null?allowUnknown&&row[key]===null:
      openingCents(expected[key])!==null&&openingCents(row[key])===openingCents(expected[key])))
}
function sameOpeningIdentity(row,current,id,date){
  return positiveId(id)&&row?.id===id&&sameBoundAccount(row,current)&&
    typeof date==='string'&&row.date===date
}

function totalsOf(row) {
  const values=Object.fromEntries(OPENING_FIELDS.map(key=>[key,amountOrNull(row[key])]))
  const sum=(keys)=>keys.every(key=>Number.isFinite(values[key])) ? keys.reduce((n,key)=>n+values[key],0) : null
  const assetsGross=sum(['cash_balance','bank_balance','accounts_receivable','inventory_value','fixed_assets_original','intangible_assets_original'])
  const contra=sum(['accumulated_depreciation','accumulated_amortization'])
  return {
    assets:Number.isFinite(assetsGross)&&Number.isFinite(contra)?assetsGross-contra:null,
    liabilities:sum(['accounts_payable','tax_payable','long_term_borrowings']),
    equity:sum(['paid_in_capital','retained_earnings']),
  }
}
function balancedTotals(assets,liabilities,equity) {
  return [assets,liabilities,equity].every(Number.isFinite) && Math.abs(assets-(liabilities+equity))<MONEY_TOLERANCE
}
function moneyDisplay(value) {
  return value==null || value==='' || !Number.isFinite(Number(value)) ? '待核' : '¥'+formatMoney(value)
}

const totalAssets = computed(() => totalsOf(form.value).assets)
const totalLiabilities = computed(() => totalsOf(form.value).liabilities)
const totalEquity = computed(() => totalsOf(form.value).equity)
const isBalanced = computed(() => balancedTotals(totalAssets.value,totalLiabilities.value,totalEquity.value))

function calculateTotalAssets(r) { return totalsOf(r).assets }
function calculateTotalLiabilities(r) { return totalsOf(r).liabilities }
function calculateTotalEquity(r) { return totalsOf(r).equity }

const recordDialogVisible = ref(false)
const recordDialogMode = ref('view')
const activeRecord = ref(null)
const correctionFormRef = ref(null)
const correctionForm = ref(defaultForm())
const correctionPreview = ref(null)
const previewing = ref(false)
const correcting = ref(false)
const bindingBank=ref(false)
const bindDialogVisible=ref(false)
const bindRecord=ref(null)
const bindBankItems=ref([])
let activeBinding=null, bankBinding=null, previewBinding=null
const writingOpening=computed(()=>!accountStore.currentLedgerWritable || saving.value || correcting.value || bindingBank.value)
const bindAllocation=computed(()=>bankAllocationReview(bindRecord.value?.bank_balance,bindBankItems.value,bankAccounts.value,{
  readReady:bankStatus.value==='success',allowPending:false,
}))
const canBindRecord=computed(()=>ownScope(bankBinding) && historyReady.value &&
  positiveId(bindRecord.value?.journal_move_id) && sameBoundAccount(bindRecord.value,bankBinding) &&
  historyList.value.some(row=>sameOpeningIdentity(row,bankBinding,bindRecord.value.id,bindRecord.value.date) &&
  row.bank_allocation_status==='pending' && row.can_bind===true &&
  sameOpeningAmounts(row,bindRecord.value,true) &&
  row.journal_move_id===bindRecord.value.journal_move_id))

const recordDialogTitle = computed(() => (
  recordDialogMode.value === 'correct' ? '期初更正' : '期初记录详情（只读）'
))
const recordBalanced = computed(() => {
  if (!activeRecord.value) return false
  const r = activeRecord.value
  return balancedTotals(calculateTotalAssets(r),calculateTotalLiabilities(r),calculateTotalEquity(r))
})

const correctionTotals = computed(() => totalsOf(correctionForm.value))
const correctionTotalAssets = computed(() => correctionTotals.value.assets)
const correctionTotalLiabilities = computed(() => correctionTotals.value.liabilities)
const correctionTotalEquity = computed(() => correctionTotals.value.equity)
const correctionBalanced = computed(() =>
  balancedTotals(correctionTotalAssets.value,correctionTotalLiabilities.value,correctionTotalEquity.value))
function payloadOf(form,allocation,force) {
  return {...form,bank_items:allocation.payload,force}
}
const PREVIEW_TOTALS=['bank_balance','inventory_value','total_assets','total_liabilities','total_equity']
function previewTotals(row){
  if(!OPENING_FIELDS.every(key=>openingCents(row?.[key])!==null))return null
  const totals=totalsOf(row)
  const rounded=value=>Number.isFinite(value)&&Number.isSafeInteger(Math.round(value*100))?Math.round(value*100):null
  const values=[openingCents(row.bank_balance),openingCents(row.inventory_value),
    rounded(totals.assets),rounded(totals.liabilities),rounded(totals.equity)]
  return values.every(value=>value!==null)?values:null
}
function previewEnvelope(result,payload){
  if(!result||typeof result.can_apply!=='boolean'||typeof result.requires_confirm!=='boolean'||
     typeof result.has_existing!=='boolean'||typeof result.balanced!=='boolean'||
     !['replace','create','blocked'].includes(result.action) ||
     result.date!==payload.date||result.after?.date!==payload.date||
     !Array.isArray(result.existing_openings)||!Array.isArray(result.blocked_reasons)||
     !Array.isArray(result.check_failures)||!Array.isArray(result.affected_periods)||
     !result.affected_periods.length||result.affected_periods.some(period=>typeof period!=='string'||!/^\d{4}-\d{2}$/.test(period))||
     [...result.blocked_reasons,...result.check_failures].some(reason=>typeof reason?.message!=='string'||!reason.message.trim())||
     result.existing_openings.some(row=>!positiveId(row?.id)||typeof row.date!=='string'))return false
  const beforeKeys=PREVIEW_TOTALS.map(key=>'opening_'+key).concat('inventory_quantity')
  const afterKeys=PREVIEW_TOTALS.concat('inventory_quantity')
  const displayFields=(row,keys)=>!!row&&keys.every(key=>Object.hasOwn(row,key)&&
    (row[key]===null||typeof row[key]==='string'&&openingCents(row[key])!==null))
  return displayFields(result.after,afterKeys)&&
    (result.before===null?result.changes===null:
      displayFields(result.before,beforeKeys)&&displayFields(result.changes,afterKeys))&&
    (result.can_apply?result.action!=='blocked':result.action==='blocked')
}
function previewDisplaysActualFacts(result,payload){
  const fresh=previewTotals(payload)
  const previous=historyList.value.map(previewTotals)
  if(!fresh||previous.some(row=>!row))return false
  const sums=PREVIEW_TOTALS.map((_,i)=>previous.reduce((total,row)=>total+row[i],0))
  if(!PREVIEW_TOTALS.every((key,i)=>openingCents(result.after[key])===fresh[i]&&
    openingCents(result.before?.['opening_'+key])===sums[i]&&
    openingCents(result.changes?.[key])===fresh[i]-sums[i]))return false
  if(!['total_assets','total_liabilities','total_equity'].every((key,i)=>openingCents(result[key])===fresh[i+2]))return false
  const quantities=[result.before?.inventory_quantity,result.after.inventory_quantity,result.changes?.inventory_quantity].map(openingCents)
  return quantities.every(value=>value!==null)&&quantities[1]-quantities[0]===quantities[2]&&
    sameBankPlan(result.after.bank_items,payload.bank_items)
}
function reviewedCorrection(result,payload,current) {
  const review=result?.review, rows=result?.existing_openings
  if(!previewEnvelope(result,payload)||result.can_apply!==true||result.requires_confirm!==true||
     result.balanced!==true||result.blocked_reasons.length||result.check_failures.length||
     result.impact!==null||result.impact_summary!==null||
     !previewDisplaysActualFacts(result,payload)||
     result?.date!==payload.date || result?.after?.date!==payload.date ||
     result?.action!=='replace' || result?.has_existing!==true ||
     String(review?.account_id)!==current.api._boundAccountId ||
     review?.ledger_uid!==current.api._boundLedgerUid ||
     !Array.isArray(rows) || !rows.length || !Array.isArray(review?.expected_current_ids) ||
     !/^auto:opening-preview:[0-9a-f]{64}$/.test(review?.expected_preview_fingerprint || ''))return false
  const exactAmount=(actual,expected)=>moneyCents(actual)!==null && moneyCents(actual)===moneyCents(expected)
  if(!exactAmount(result.after.bank_balance,payload.bank_balance) ||
     !exactAmount(result.after.inventory_value,payload.inventory_value))return false
  const ids=rows.map(row=>row.id)
  const validIds=ids.every(id=>Number.isSafeInteger(id)&&id>0)&&new Set(ids).size===ids.length
  const historyIds=historyList.value.map(row=>row.id)
  return validIds && ids.includes(activeRecord.value?.id) &&
    JSON.stringify(ids)===JSON.stringify(review.expected_current_ids) &&
    JSON.stringify([...ids].sort((a,b)=>a-b))===JSON.stringify([...historyIds].sort((a,b)=>a-b)) &&
    rows.every(row=>historyList.value.some(old=>sameOpeningIdentity(old,current,row.id,row.date) &&
      exactAmount(row.bank_balance,old.bank_balance) && exactAmount(row.inventory_value,old.inventory_value)))
}
const canConfirmCorrection = computed(() =>
  correctionPreview.value?.can_apply === true && correctionPreview.value?.requires_confirm === true &&
  correctionAllocation.value.valid && ownScope(activeBinding) && ownScope(previewBinding) &&
  historyReady.value && reviewedCorrection(correctionPreview.value,payloadOf(correctionForm.value,correctionAllocation.value,true),activeBinding) &&
  previewBinding?.payload === JSON.stringify(payloadOf(correctionForm.value,correctionAllocation.value,true)) &&
  !writingOpening.value && !openingNeedsReview.value)

const previewBeforeDates = computed(() => {
  const rows = correctionPreview.value?.existing_openings || []
  return rows.length ? rows.map(row => row.date).join('、') : '—'
})
const previewApplyDescription = computed(() => {
  const p = correctionPreview.value
  if (!p) return ''
  const periods = p.affected_periods || []
  const periodText = periods.length > 1 ? `${periods[0]} 至 ${periods[periods.length - 1]}` : (periods[0] || '')
  return periodText
    ? `确认后旧期初冲红、新期初只生效一次；将复核影响期间 ${periodText} 的期末余额。`
    : '确认后旧期初冲红、新期初只生效一次。'
})
const previewBlockedDescription = computed(() => {
  const p = correctionPreview.value
  if (!p) return ''
  const parts = []
  for (const reason of p.blocked_reasons || []) parts.push(reason.message)
  for (const failure of p.check_failures || []) parts.push(failure.message)
  return parts.length ? parts.join('\n') : '当前输入不能执行更正，请检查后重试。'
})

function formatQuantity(value) {
  if (value === null || value === undefined || value === '') return '—'
  const num = Number(value)
  if (Number.isNaN(num)) return '—'
  return Number.isInteger(num)
    ? String(num)
    : num.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}
function signedMoney(value) {
  if (value === null || value === undefined || value === '') return '—'
  const num = Number(value)
  if (Number.isNaN(num)) return '—'
  const prefix = num > 0 ? '+' : (num < 0 ? '-' : '')
  return `${prefix}¥${formatMoney(Math.abs(num))}`
}
function signedQuantity(value) {
  if (value === null || value === undefined || value === '') return '—'
  const num = Number(value)
  if (Number.isNaN(num)) return '—'
  const prefix = num > 0 ? '+' : (num < 0 ? '-' : '')
  return `${prefix}${formatQuantity(Math.abs(num))}`
}

function openDetail(row) {
  if(!historyReady.value || !historyList.value.includes(row))return
  activeBinding=scopeBinding()
  activeRecord.value = row
  recordDialogMode.value = 'view'
  recordDialogVisible.value = true
}
function openCorrection(row) {
  if(!historyReady.value || !historyList.value.includes(row) || writingOpening.value || openingNeedsReview.value)return
  activeBinding=scopeBinding()
  activeRecord.value = row
  recordDialogMode.value = 'correct'
  correctionPreview.value = null
  const nextForm = { date: row.date }
  // 金额字段缺失保持 null（不静默当 0），由用户显式补齐后再预览更正
  for (const field of OPENING_FIELDS) nextForm[field] = amountOrNull(row[field])
  correctionForm.value = nextForm
  correctionBankItems.value = row.bank_allocation_status==='allocated' && Array.isArray(row.bank_items)
    ? row.bank_items.map(item=>({bank_account_id:item.bank_account_id,amount:amountOrNull(item.amount)})) : []
  correctionPendingConfirmed.value=false
  previewBinding=null
  recordDialogVisible.value = true
  nextTick(() => correctionFormRef.value?.clearValidate?.())
}

watch([correctionForm,correctionBankItems,correctionPendingConfirmed], () => {correctionPreview.value = null;previewBinding=null}, { deep: true })

async function previewCorrection() {
  if(!correctionFormRef.value || !ownScope(activeBinding) || !correctionAllocation.value.valid || previewing.value || writingOpening.value || openingNeedsReview.value)return
  const current=activeBinding
  const valid = await correctionFormRef.value.validate().catch(() => false)
  if (!valid || !ownScope(current) || !correctionAllocation.value.valid) return
  const payload=payloadOf(correctionForm.value,correctionAllocation.value,true)
  previewing.value = true
  correctionPreview.value = null
  try {
    const {force: _force, ...previewPayload}=payload
    const result=await financeApi.previewOpeningCorrection(previewPayload,current.api)
    if(ownScope(current) && JSON.stringify(payloadOf(correctionForm.value,correctionAllocation.value,true))===JSON.stringify(payload)){
      if(!previewEnvelope(result,payload)||(result.can_apply===true && !reviewedCorrection(result,payload,current))){
        previewBinding=null
        ElMessage.warning('期初预演与当前账套、日期或原记录不一致，请刷新并重新核对。')
        return
      }
      previewBinding={...current,payload:JSON.stringify(payload)}
      correctionPreview.value=result
    }
  } catch (e) {
    if(ownScope(current))handleError(e, { defaultMsg: '期初更正预览失败，请稍后重试' })
  } finally { previewing.value = false }
}

async function confirmCorrection() {
  if (!canConfirmCorrection.value) return
  const current=activeBinding
  const payload=payloadOf(correctionForm.value,correctionAllocation.value,true)
  const review=correctionPreview.value.review
  const expected={expected_current_ids:[...review.expected_current_ids],
    expected_preview_fingerprint:review.expected_preview_fingerprint}
  try {
    await ElMessageBox.confirm(
      `确认按预览结果更正期初？原期初 ${expected.expected_current_ids.map(id=>'#'+id).join('、')} 与原凭证保留为历史，新期初只生效一次。`,
      '确认更正期初',
      { confirmButtonText: '确认更正', cancelButtonText: '取消', type: 'warning' }
    )
  } catch { return }
  if(!ownScope(current) || !canConfirmCorrection.value || correctionPreview.value.review!==review ||
     JSON.stringify(payload)!==JSON.stringify(payloadOf(correctionForm.value,correctionAllocation.value,true)))return
  correcting.value = true
  try {
    const response=await financeApi.createOpeningBalance({...payload,...expected},current.api)
    if(!ownScope(current))return
    recordDialogVisible.value = false
    resetForm()
    await readCreatedOpening(current,response,payload,'期初更正成功')
  } catch (e) {
    if(ownScope(current)){
      if(e?.response?.data?.error?.code==='OPENING_BALANCE_PREVIEW_STALE'){
        previewBinding=null
        correctionPreview.value=null
        recordDialogVisible.value=false
      }
      await handleOpeningFailure(e,'期初更正失败，请检查输入数据是否正确')
    }
  } finally { correcting.value = false }
}

function openBankBinding(row) {
  if(!historyReady.value || !historyList.value.some(x=>x.id===row.id && x.can_bind===true && x.bank_allocation_status==='pending'))return
  if(!bankAccounts.value.length || writingOpening.value || openingNeedsReview.value)return
  bankBinding=scopeBinding()
  bindRecord.value=row
  bindBankItems.value=[]
  recordDialogVisible.value=false
  bindDialogVisible.value=true
}
function bankPlan(rows,actual=false){
  if(!Array.isArray(rows)||rows.some(row=>!positiveId(row?.bank_account_id)||
    moneyCents(row.amount)===null||moneyCents(row.amount)<=0||(actual&&!positiveId(row.allocation_id)))||
    new Set(rows.map(row=>row.bank_account_id)).size!==rows.length||
    (actual&&new Set(rows.map(row=>row.allocation_id)).size!==rows.length))return null
  return rows.map(row=>[row.bank_account_id,moneyCents(row.amount),...(actual?[row.allocation_id]:[])]).sort((a,b)=>a[0]-b[0])
}
function sameBankPlan(left,right){
  const actual=bankPlan(left),expected=bankPlan(right)
  return actual!==null&&expected!==null&&JSON.stringify(actual)===JSON.stringify(expected)
}
function equalAllocation(record,payload){
  return bankPlan(record?.bank_items,true)!==null&&sameBankPlan(record.bank_items,payload)
}
function sameAllocationEvidence(left,right){
  const a=bankPlan(left?.bank_items,true),b=bankPlan(right?.bank_items,true)
  return a!==null&&b!==null&&JSON.stringify(a)===JSON.stringify(b)
}
async function confirmBinding(){
  if(!canBindRecord.value || !bindAllocation.value.valid || writingOpening.value || openingNeedsReview.value)return
  const current=bankBinding,id=bindRecord.value.id,payload=bindAllocation.value.payload
  const original={...bindRecord.value}
  const originalVoucher=original.journal_move_id
  try{
    await ElMessageBox.confirm('只将已有期初银行存款总额明确分配给实际银行账户，不新建收款或第二张期初凭证。确认原文依据与各户金额一致？',
      '确认期初分户',{confirmButtonText:'确认分户',cancelButtonText:'取消',type:'warning'})
  }catch{return}
  if(!ownScope(current) || !canBindRecord.value || !bindAllocation.value.valid ||
     JSON.stringify(payload)!==JSON.stringify(bindAllocation.value.payload))return
  bindingBank.value=true
  try{
    const result=await financeApi.bindOpeningBankAllocations(id,{bank_items:payload},current.api)
    if(!ownScope(current))return
    bindDialogVisible.value=false
    await loadData()
    if(!ownScope(current))return
    const reread=await financeApi.getOpeningBalanceById(id,current.api)
    if(!ownScope(current))return
    const listRow=historyList.value.find(row=>row.id===id)
    const sourceMatches=row=>sameOpeningIdentity(row,current,id,original.date)&&
      sameOpeningAmounts(row,original,true)&&row.bank_allocation_evidence_status==='known'&&
      row.bank_allocation_status==='allocated'&&row.journal_move_id===originalVoucher&&equalAllocation(row,payload)
    const receiptEvidence={bank_items:Array.isArray(result?.bank_items)?result.bank_items.map(row=>({
      allocation_id:row?.allocation_id,bank_account_id:row?.bank_account_id,amount:row?.amount})):null}
    if(result?.opening_id===id && result.opening_reversed===false &&
      result.bank_allocation_status==='allocated'&&typeof result.idempotent_replay==='boolean'&&
      equalAllocation(receiptEvidence,payload)&&reread?.id===id&&sourceMatches(reread)&&sourceMatches(listRow)&&
      sameAllocationEvidence(receiptEvidence,reread)&&sameAllocationEvidence(reread,listRow)&&bankStatus.value==='success'){
      ElMessage.success('已明确分户，原期初仍只生效一次')
    }else markOpeningReview()
  }catch(e){if(ownScope(current))await handleOpeningFailure(e,'分户失败，请核对原期初与银行账户')}
  finally{bindingBank.value=false}
}

// 原凭证深链：复用账簿页凭证查询（受当前账本权限限制），查不到凭证时不发假链接。
function journalHref(row) {
  const id = Number(row?.journal_move_id)
  if (!Number.isSafeInteger(id) || id <= 0) return ''
  return router.resolve({ path: '/finance/books', query: { tab: 'journal', move_id: id } }).href || ''
}

async function loadData() {
  const key=ledgerKey()
  await Promise.all([historyResource.reload(),bankResource.reload()])
  if(key!==ledgerKey())return
  if(historyResource.status.value==='error')ElMessage.warning(`期初余额加载失败：${historyResource.errorMessage.value}`)
}
function markOpeningReview(){
  openingNeedsReview.value=true
  ElMessage.warning('已提交期初操作，现有原单及分户读回待核；请重新读取，勿重复登记。')
}
async function reviewOpening(){
  const key=ledgerKey()
  await loadData()
  if(key===ledgerKey() && historyReady.value && bankStatus.value==='success')openingNeedsReview.value=false
}
async function readCreatedOpening(current,response,payload,message){
  try{
    await loadData()
    if(!ownScope(current))return
    const id=response?.entity_id,receipt=response?.data
    const expected=payload.bank_items.length?'allocated':moneyCents(payload.bank_balance)===0?'not_applicable':'pending'
    const matches=row=>sameOpeningIdentity(row,current,id,payload.date)&&sameOpeningAmounts(row,payload)&&
      row.bank_allocation_status===expected&&row.bank_allocation_evidence_status==='known'&&
      positiveId(row.journal_move_id)&&equalAllocation(row,payload.bank_items)
    if(!historyReady.value||bankStatus.value!=='success'||response?.success!==true||
       response.operation!=='create'||response.entity_type!=='opening_balance'||!matches(receipt)||
       typeof receipt.existing_fact_readback!=='boolean'){markOpeningReview();return}
    const detail=await financeApi.getOpeningBalanceById(id,current.api)
    if(!ownScope(current))return
    const found=historyList.value.find(row=>row.id===id)
    if(detail?.id===id&&matches(detail)&&matches(found)&&detail.journal_move_id===receipt.journal_move_id&&
       found.journal_move_id===receipt.journal_move_id&&sameAllocationEvidence(receipt,detail)&&sameAllocationEvidence(detail,found))
      ElMessage.success(receipt.existing_fact_readback?'已核对现有同事实期初，未重复登记':message)
    else markOpeningReview()
  }catch(e){if(ownScope(current))markOpeningReview()}
}
async function handleOpeningFailure(error,defaultMsg){
  handleError(error,{defaultMsg})
  if(isResultUnknown(error))openingNeedsReview.value=true
  await loadData()
}

// force 自 T4 起必填（无声明层默认）：false = 不遮蔽原期初。
// 已有期初或已过账业务时后端返回需要确认的错误码；本页不引导直接重建
// （不弹确认框、不发 force=true），只把用户指向历史记录里的「更正」入口。
const FORCE_CONFIRM_CODES = [
  'OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED',
  'OPENING_BALANCE_LATE_CONFIRM_REQUIRED',
  'OPENING_BALANCE_HAS_POSTED_MOVES',
]

async function handleSave() {
  if (!formRef.value || !historyReady.value || !formAllocation.value.valid || writingOpening.value || openingNeedsReview.value) return
  const current=scopeBinding()
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid || !ownScope(current) || !formAllocation.value.valid) return
  if (!isBalanced.value) { ElMessage.error('资产负债不平衡，无法保存'); return }
  const payload=payloadOf(form.value,formAllocation.value,false)
  saving.value = true
  try {
    try {
      const response=await financeApi.createOpeningBalance(payload,current.api)
      if(!ownScope(current))return
      resetForm()
      await readCreatedOpening(current,response,payload,'保存成功')
    } catch (e) {
      if(!ownScope(current))return
      const errorInfo = e?.response?.data?.error
      const code = errorInfo?.code
      if (code === 'OPENING_BALANCE_REBUILD_BLOCKED') {
        await ElMessageBox.alert(
          [
            errorInfo.message || '旧期初已影响后续业务，不能自动替换',
            '如需更正，请在下方历史记录中点击对应记录的「更正」入口先预览影响范围。',
          ].join('\n'),
          '旧期初已影响后续业务，不能自动替换',
          { confirmButtonText: '知道了' }
        ).catch(() => {})
        return
      }
      if (!FORCE_CONFIRM_CODES.includes(code)) throw e
      await ElMessageBox.alert(
        [
          '当前账本已有期初记录或已过账业务，本页不直接重建期初。',
          '如需更正，请在下方历史记录中点击对应记录的「更正」入口：原期初记录和原凭证会保留，便于追溯。',
        ].join('\n'),
        '期初不能直接重建',
        { confirmButtonText: '知道了' }
      ).catch(() => {})
      return
    }
  } catch (e) {
    if(ownScope(current))await handleOpeningFailure(e,'保存失败，请检查输入数据是否正确并确保借贷平衡')
  }
  finally { saving.value = false }
}

function resetForm() {
  form.value = defaultForm()
  formBankItems.value=[]
  formPendingConfirmed.value=false
  if (formRef.value) formRef.value.clearValidate()
}

watch(ledgerKey,()=>{
  historyResource.invalidate()
  bankResource.invalidate()
  activeBinding=null; bankBinding=null; previewBinding=null
  openingNeedsReview.value=false
  recordDialogVisible.value=false;bindDialogVisible.value=false
  activeRecord.value=null;bindRecord.value=null
  bindBankItems.value=[];correctionBankItems.value=[];correctionPendingConfirmed.value=false
  resetForm()
  loadData()
},{immediate:true})
</script>

<style scoped>
.ob-date {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 24px;
  padding-bottom: 20px;
  border-bottom: 1px solid var(--border-lighter);
}
.ob-date-label {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}

.ob-groups {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
  gap: 16px;
  margin-bottom: 20px;
}
.ob-group {
  background: var(--bg-elevated);
  border: 1px solid var(--border-lighter);
  border-left: 4px solid;
  border-radius: 12px;
  overflow: hidden;
}
.ob-group-header {
  padding: 12px 16px 8px;
}
.ob-group-tag {
  display: inline-block;
  padding: 2px 12px;
  border-radius: 9999px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.5px;
}
.ob-group-body {
  padding: 4px 16px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ob-field {
  display: flex;
  align-items: center;
  gap: 12px;
}
.ob-field-label {
  font-size: 13px;
  color: var(--text-regular);
  min-width: 90px;
  flex-shrink: 0;
}

.ob-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 12px 18px;
  border-radius: 10px;
  font-size: 14px;
  font-weight: 500;
}
.ob-bar-ok {
  background: var(--success-light);
  color: var(--success);
}
.ob-bar-err {
  background: var(--danger-light);
  color: var(--danger);
}
.ob-bar-left {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ob-bar-icon {
  font-weight: 700;
  font-size: 18px;
}
.ob-bar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-family: 'Consolas', 'Monaco', monospace;
}
.ob-bar-right span { font-weight: 600; }
.ob-bar-vs {
  color: var(--text-placeholder);
  font-weight: 400 !important;
}

.ob-history {
  margin-top: 28px;
  padding-top: 24px;
  border-top: 1px solid var(--border-lighter);
}
.ob-history-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  margin-bottom: 12px;
}
.ob-history-note {
  margin-left: 10px;
  font-size: 12px;
  font-weight: 400;
  color: var(--text-secondary);
}

.ob-record-facts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px 16px;
  margin: 12px 0;
}
.ob-record-facts div { display: flex; flex-direction: column; gap: 2px; }
.ob-record-facts dt { font-size: 12px; color: var(--text-secondary); }
.ob-record-facts dd { margin: 0; font-weight: 600; color: var(--text-primary); }
.ob-record-groups {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px 16px;
  margin: 12px 0;
}
.ob-record-group { border: 1px solid var(--border-lighter); border-radius: 8px; padding: 8px 12px; }
.ob-record-group-label { font-size: 12px; font-weight: 600; color: var(--text-secondary); margin-bottom: 6px; }
.ob-record-field { display: flex; justify-content: space-between; gap: 8px; font-size: 13px; line-height: 1.8; }
.ob-record-field .money { font-variant-numeric: tabular-nums; }
.ob-record-totals {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--bg-elevated);
  font-size: 13px;
  font-weight: 600;
}
.ob-record-ok { color: var(--success); }
.ob-record-err { color: var(--danger); }
.ob-record-voucher { margin-top: 12px; font-size: 13px; }
.ob-record-voucher a { color: var(--primary); text-decoration: underline; text-underline-offset: 3px; }
.ob-record-guidance { margin: 10px 0 0; font-size: 13px; line-height: 1.6; color: var(--text-secondary); }
.ob-date-compact { margin-bottom: 14px; padding-bottom: 12px; }
.ob-correction-form { margin-top: 14px; }
.ob-preview { margin-top: 16px; display: flex; flex-direction: column; gap: 10px; }
.ob-preview-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.ob-preview-table th, .ob-preview-table td {
  border-bottom: 1px solid var(--border-lighter);
  padding: 8px 10px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.ob-preview-table th:first-child, .ob-preview-table td:first-child { text-align: left; }
.ob-preview-table th { color: var(--text-secondary); font-weight: 600; }
</style>
