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

        <div class="ob-bar" :class="isBalanced ? 'ob-bar-ok' : 'ob-bar-err'">
          <div class="ob-bar-left">
            <span class="ob-bar-icon">{{ isBalanced ? '✓' : '✗' }}</span>
            <span>{{ isBalanced ? '资产负债平衡' : '资产负债不平衡' }}</span>
          </div>
          <div class="ob-bar-right">
            <span>资产 {{ formatMoney(totalAssets) }}</span>
            <span class="ob-bar-vs">{{ isBalanced ? '=' : '≠' }}</span>
            <span>负债 {{ formatMoney(totalLiabilities) }}</span>
            <span class="ob-bar-vs">+</span>
            <span>权益 {{ formatMoney(totalEquity) }}</span>
          </div>
        </div>

        <div style="display:flex;gap:12px;margin-top:20px;">
          <el-button type="primary" @click="handleSave" :loading="saving" size="large">保存期初</el-button>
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
            <template #default="{ row }"><span class="money">¥{{ formatMoney(calculateTotalAssets(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="负债" min-width="120" align="right">
            <template #default="{ row }"><span class="money">¥{{ formatMoney(calculateTotalLiabilities(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="权益" min-width="120" align="right">
            <template #default="{ row }"><span class="money">¥{{ formatMoney(calculateTotalEquity(row)) }}</span></template>
          </el-table-column>
          <el-table-column label="操作" width="150" fixed="right">
            <template #default="{ row }">
              <el-button size="small" link type="primary" @click="openDetail(row)">查看</el-button>
              <el-button size="small" link type="warning" @click="openCorrection(row)">更正</el-button>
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

        <template v-if="recordDialogMode === 'view'">
          <div class="ob-record-groups">
            <div v-for="(g, gi) in groups" :key="gi" class="ob-record-group">
              <div class="ob-record-group-label">{{ g.label }}</div>
              <div v-for="f in g.fields" :key="f.key" class="ob-record-field">
                <span>{{ f.label }}</span>
                <span class="money">¥{{ formatMoney(activeRecord[f.key]) }}</span>
              </div>
            </div>
          </div>
          <div class="ob-record-totals">
            <span>资产 ¥{{ formatMoney(calculateTotalAssets(activeRecord)) }}</span>
            <span>负债 ¥{{ formatMoney(calculateTotalLiabilities(activeRecord)) }}</span>
            <span>权益 ¥{{ formatMoney(calculateTotalEquity(activeRecord)) }}</span>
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
            <div class="ob-bar" :class="correctionBalanced ? 'ob-bar-ok' : 'ob-bar-err'">
              <div class="ob-bar-left">
                <span class="ob-bar-icon">{{ correctionBalanced ? '✓' : '✗' }}</span>
                <span>{{ correctionBalanced ? '资产负债平衡' : '资产负债不平衡' }}</span>
              </div>
              <div class="ob-bar-right">
                <span>资产 {{ formatMoney(correctionTotalAssets) }}</span>
                <span class="ob-bar-vs">{{ correctionBalanced ? '=' : '≠' }}</span>
                <span>负债 {{ formatMoney(correctionTotalLiabilities) }}</span>
                <span class="ob-bar-vs">+</span>
                <span>权益 {{ formatMoney(correctionTotalEquity) }}</span>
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
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { ref, computed, watch, nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import financeApi from '../api/finance'
import { formatMoney, formatDateTime } from '../utils/format'
import { MONEY_TOLERANCE, amountOrNull } from '../constants/money'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { today } from '../utils/date'

const formRef = ref(null)
const saving = ref(false)
const accountStore = useAccountStore()
const router = useRouter()

// 期初余额历史：后端 GET /api/opening-balances 直接返回数组（不是分页信封）。
// 读取走取数资源：失败与空严格分开，失败不再渲染成「暂无历史记录」。
const historyResource = httpReadResource({
  request: () => financeApi.getOpeningBalances(),
  decode: (raw) => decodeList(raw, { label: '期初余额历史' }),
  isEmpty: (rows) => rows.length === 0,
  key: () => accountStore.currentAccountId,
  label: '期初余额历史',
})
const historyList = computed(() => (historyResource.status.value === 'success' ? historyResource.data.value : []))
const historyLoading = computed(() => historyResource.status.value === 'loading')

const defaultForm = () => ({
  date: today(),
  cash_balance: 0, bank_balance: 0, accounts_receivable: 0, inventory_value: 0,
  fixed_assets_original: 0, accumulated_depreciation: 0, intangible_assets_original: 0, accumulated_amortization: 0,
  accounts_payable: 0, tax_payable: 0,
  long_term_borrowings: 0,
  paid_in_capital: 0, retained_earnings: 0
})

const form = ref(defaultForm())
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

function totalsOf(r) {
  const assets = Number(r.cash_balance || 0) + Number(r.bank_balance || 0) +
    Number(r.accounts_receivable || 0) + Number(r.inventory_value || 0) +
    Number(r.fixed_assets_original || 0) - Number(r.accumulated_depreciation || 0) +
    Number(r.intangible_assets_original || 0) - Number(r.accumulated_amortization || 0)
  const liabilities = Number(r.accounts_payable || 0) + Number(r.tax_payable || 0) +
    Number(r.long_term_borrowings || 0)
  const equity = Number(r.paid_in_capital || 0) + Number(r.retained_earnings || 0)
  return { assets, liabilities, equity }
}

const totalAssets = computed(() => totalsOf(form.value).assets)
const totalLiabilities = computed(() => totalsOf(form.value).liabilities)
const totalEquity = computed(() => totalsOf(form.value).equity)
const isBalanced = computed(() => Math.abs(totalAssets.value - (totalLiabilities.value + totalEquity.value)) < MONEY_TOLERANCE)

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

const recordDialogTitle = computed(() => (
  recordDialogMode.value === 'correct' ? '期初更正' : '期初记录详情（只读）'
))
const recordBalanced = computed(() => {
  if (!activeRecord.value) return false
  const r = activeRecord.value
  return Math.abs(calculateTotalAssets(r) - (calculateTotalLiabilities(r) + calculateTotalEquity(r))) < MONEY_TOLERANCE
})

const correctionTotals = computed(() => totalsOf(correctionForm.value))
const correctionTotalAssets = computed(() => correctionTotals.value.assets)
const correctionTotalLiabilities = computed(() => correctionTotals.value.liabilities)
const correctionTotalEquity = computed(() => correctionTotals.value.equity)
const correctionBalanced = computed(() =>
  Math.abs(correctionTotalAssets.value - (correctionTotalLiabilities.value + correctionTotalEquity.value)) < MONEY_TOLERANCE)
const canConfirmCorrection = computed(() =>
  correctionPreview.value?.can_apply === true && correctionPreview.value?.requires_confirm === true)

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
  activeRecord.value = row
  recordDialogMode.value = 'view'
  recordDialogVisible.value = true
}
function openCorrection(row) {
  activeRecord.value = row
  recordDialogMode.value = 'correct'
  correctionPreview.value = null
  const nextForm = { date: row.date }
  // 金额字段缺失保持 null（不静默当 0），由用户显式补齐后再预览更正
  for (const field of OPENING_FIELDS) nextForm[field] = amountOrNull(row[field])
  correctionForm.value = nextForm
  recordDialogVisible.value = true
  nextTick(() => correctionFormRef.value?.clearValidate?.())
}

watch(correctionForm, () => { correctionPreview.value = null }, { deep: true })

async function previewCorrection() {
  if (!correctionFormRef.value) return
  const valid = await correctionFormRef.value.validate().catch(() => false)
  if (!valid) return
  previewing.value = true
  correctionPreview.value = null
  try {
    correctionPreview.value = await financeApi.previewOpeningCorrection({ ...correctionForm.value })
  } catch (e) {
    handleError(e, { defaultMsg: '期初更正预览失败，请稍后重试' })
  } finally {
    previewing.value = false
  }
}

async function confirmCorrection() {
  if (!canConfirmCorrection.value) return
  try {
    await ElMessageBox.confirm(
      `确认按预览结果更正期初？原期初 #${activeRecord.value.id} 与原凭证保留为历史，新期初只生效一次。`,
      '确认更正期初',
      { confirmButtonText: '确认更正', cancelButtonText: '取消', type: 'warning' }
    )
  } catch {
    return
  }
  correcting.value = true
  try {
    await financeApi.createOpeningBalance({ ...correctionForm.value, force: true })
    ElMessage.success('期初更正成功')
    recordDialogVisible.value = false
    resetForm()
    loadData()
  } catch (e) {
    handleError(e, { defaultMsg: '期初更正失败，请检查输入数据是否正确' })
  } finally {
    correcting.value = false
  }
}

// 原凭证深链：复用账簿页凭证查询（受当前账本权限限制），查不到凭证时不发假链接。
function journalHref(row) {
  const id = Number(row?.journal_move_id)
  if (!Number.isSafeInteger(id) || id <= 0) return ''
  return router.resolve({ path: '/finance/books', query: { tab: 'journal', move_id: id } }).href || ''
}

async function loadData() {
  await historyResource.reload()
  if (historyResource.status.value === 'error') {
    form.value = {}
    ElMessage.warning(`期初余额加载失败：${historyResource.errorMessage.value}`)
  }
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
  if (!formRef.value) return
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid) return
  if (!isBalanced.value) { ElMessage.error('资产负债不平衡，无法保存'); return }
  saving.value = true
  try {
    try {
      await financeApi.createOpeningBalance({ ...form.value, force: false })
      ElMessage.success('保存成功')
    } catch (e) {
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
    resetForm(); loadData()
  } catch (e) {
    handleError(e, { defaultMsg: '保存失败，请检查输入数据是否正确并确保借贷平衡' })
  }
  finally { saving.value = false }
}

function resetForm() {
  form.value = defaultForm()
  if (formRef.value) formRef.value.clearValidate()
}

useAccountAwareData(loadData)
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
