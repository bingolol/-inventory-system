<template>
  <div v-if="visible" class="recurring-gaps">
    <div class="rg-head">
      <span class="rg-title">周期费用漏录提示（{{ period }}）</span>
      <el-button link size="small" @click="load" :loading="loading">重新读取</el-button>
    </div>
    <el-alert v-if="error" type="error" :closable="false" show-icon>
      <template #title>{{ error }}</template>
      读取失败时无法判断本月是否有漏录，不能当作"没有漏录"。
    </el-alert>
    <el-alert v-else-if="loading" :closable="false">
      <template #title>正在读取实际周期费用计划，暂不能判断是否有漏录</template>
    </el-alert>
    <template v-else-if="ready">
      <ul v-if="pending.length" class="rg-list">
        <li v-for="item in pending" :key="item.plan_id" class="rg-item">
          <span class="rg-cat">{{ item.category }}</span>
          <span class="rg-kind">{{ item.amount_kind_label }}</span>
          <span class="rg-amount">{{ formatAmount(item.amount) }}</span>
          <span class="rg-impact">{{ item.impact }}</span>
          <span class="rg-actions">
            <el-button link type="primary" size="small" @click="goExpense">去登记费用</el-button>
            <el-button link type="primary" size="small" data-testid="link-expense"
                       :disabled="!writable" @click="openLinkDialog(item)">关联已有费用</el-button>
            <el-button link size="small" :disabled="!writable" @click="mark(item, 'not_applicable')">本月不适用</el-button>
            <el-button link size="small" :disabled="!writable" @click="mark(item, 'missing')">本月确认未发生</el-button>
          </span>
        </li>
      </ul>
      <ul v-if="linked.length" class="rg-list" :class="{ 'rg-list-linked': pending.length }">
        <li v-for="item in linked" :key="item.plan_id" class="rg-item">
          <span class="rg-cat">{{ item.category }}</span>
          <span class="rg-source">{{ item.link_source === 'explicit' ? '已关联费用' : '已有同期费用单' }}</span>
          <span class="rg-amount">{{ formatAmount(item.amount) }}</span>
          <span v-if="item.voucher" class="rg-voucher">
            凭证 {{ item.voucher.name }}
            <el-button link type="primary" size="small" data-testid="voucher-link"
                       @click="goVoucher(item.voucher.id)">查看凭证</el-button>
          </span>
          <span v-if="item.link_source === 'explicit' && item.linked_at" class="rg-linked-meta">
            {{ item.linked_by }} 于 {{ item.linked_at.slice(0, 10) }} 关联
          </span>
          <span v-if="item.cancellable" class="rg-actions">
            <el-button link type="warning" size="small" data-testid="unlink-expense"
                       :disabled="!writable" @click="cancelLink(item)">撤销关联</el-button>
          </span>
          <span class="rg-impact">{{ item.impact }}</span>
        </li>
      </ul>
      <div v-if="!pending.length && !linked.length" class="rg-hint">本月已登记的周期费用计划均已落实，或没有需要检查的计划。</div>
      <div class="rg-note">{{ note }}</div>
    </template>

    <el-dialog v-model="linkDialog.visible" title="关联已有费用" width="min(720px, calc(100vw - 30px))">
      <template v-if="linkDialog.plan">
        <header class="rg-link-plan">
          <h3>把一张已有费用单分到对应属期</h3>
          <p>计划：{{ linkDialog.plan.category }}</p>
          <p>计划范围：{{ linkDialog.plan.period_start }} 至 {{ linkDialog.plan.period_end || `当前属期 ${period}（长期计划）` }}</p>
        </header>
        <el-alert v-if="linkDialog.loadError" type="error" :closable="false" show-icon>
          <template #title>{{ linkDialog.loadError }}</template>
        </el-alert>
        <template v-else>
          <div class="rg-link-field">
            <span class="rg-link-label">费用单（同类别、未冲红）</span>
            <el-select v-model="linkDialog.expenseId" filterable placeholder="选择费用单"
                       style="width:100%" data-testid="link-expense-select">
              <el-option v-for="exp in linkDialog.expenses" :key="exp.id" :value="exp.id"
                         :label="expenseOptionLabel(exp)">
                <span class="rg-opt-date">{{ (exp.expense_date || '').slice(0, 10) }}</span>
                <span class="rg-opt-amount">¥{{ Number(exp.amount).toFixed(2) }}</span>
                <span class="rg-opt-desc">{{ expenseDesc(exp) }}</span>
              </el-option>
            </el-select>
            <div v-if="linkDialog.expenseTotalTruncated" class="rg-link-truncated">
              同类别费用单共 {{ linkDialog.expenseTotal }} 条，这里只显示前 {{ linkDialog.expenses.length }} 条；找不到目标单时先缩小登记日期再查。
            </div>
          </div>
          <div class="rg-link-field">
            <span class="rg-link-label">各属期分摊金额</span>
            <el-table :data="linkDialog.rows" size="small" max-height="260"
                      data-testid="link-period-table">
              <el-table-column label="纳入" width="60" align="center">
                <template #default="{ row }"><el-checkbox v-model="row.checked" /></template>
              </el-table-column>
              <el-table-column prop="period" label="属期" width="110" />
              <el-table-column label="分摊金额（元）">
                <template #default="{ row }">
                  <el-input v-model="row.amount" size="small" placeholder="留空表示未填"
                            :disabled="!row.checked" />
                </template>
              </el-table-column>
            </el-table>
            <div class="rg-link-tools">
              <el-button size="small" data-testid="link-fill" @click="fillFromFirst">按首行已填金额填满其余勾选行</el-button>
            </div>
            <dl class="rg-link-review">
              <div><dt>原费用单总额</dt><dd>{{ selectedExpense ? formatAmount(selectedExpense.amount) : '未选择' }}</dd></div>
              <div><dt>当前分摊合计</dt><dd class="rg-link-sum">{{ checkedSumLabel }} · {{ checkedCount }} 期</dd></div>
            </dl>
            <div class="rg-link-hint">两边金额应相等。分摊留空不会自动补上。</div>
          </div>
          <el-alert v-if="linkDialog.localError" type="warning" :closable="false" show-icon>
            <template #title>{{ linkDialog.localError }}</template>
          </el-alert>
          <el-alert v-if="linkDialog.errorDetail" type="error" :closable="false" show-icon>
            <template #title>后端拒绝本次关联（未生效），可取消勾选冲突属期或改金额后重新提交</template>
            {{ linkDialog.errorDetail }}
          </el-alert>
        </template>
      </template>
      <template #footer>
        <el-button @click="closeLinkDialog">取消</el-button>
        <el-button v-if="linkDialog.lastBody" data-testid="link-retry"
                   :loading="linkDialog.submitting" @click="retryLink">原样重试</el-button>
        <el-button type="primary" data-testid="link-submit" :loading="linkDialog.submitting"
                   @click="submitLink">提交关联</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import expensesApi from '../api/expenses'
import { handleError, parseError } from '../utils/errorHandler'
import { newRequestId } from '../utils/requestId'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, DecodeError } from '../composables/readResource'
import { createLedgerScope } from '../utils/ledgerScope'

const props = defineProps({
  period: { type: String, default: '' },
})

const router = useRouter(), authority = createLedgerScope()
let alive = true

function decodeGaps(raw) {
  const label = '周期费用缺漏'
  const result = decodeFields(raw, {
    period:'string', items:'array', total:'number', pending_count:'number', coverage_note:'string',
  }, {label})
  if (result.period !== props.period || !result.coverage_note.trim() || !Number.isInteger(result.total)
      || result.total !== result.items.length || !Number.isInteger(result.pending_count)) {
    throw new DecodeError('周期费用缺漏响应的属期或合计不一致，请重新读取')
  }
  const ids = new Set()
  for (const item of result.items) {
    decodeFields(item, {
      plan_id:'number', category:'string', amount_kind_label:'string', state:'string', impact:'string',
    }, {label})
    if (!Number.isInteger(item.plan_id) || item.plan_id <= 0 || ids.has(item.plan_id)
        || !('amount' in item) || (item.amount !== null && !Number.isFinite(item.amount))
        || !['pending','expense_linked','not_applicable','missing'].includes(item.state)) {
      throw new DecodeError('周期费用计划的编号、金额或真实判定状态待核')
    }
    ids.add(item.plan_id)
    if (item.state === 'expense_linked') {
      if (!['auto','explicit'].includes(item.link_source) || !('voucher' in item)
          || (item.link_source === 'explicit' && item.cancellable !== true)
          || (item.link_source === 'auto' && item.cancellable === true)) {
        throw new DecodeError('周期费用的原关联来源待核')
      }
      if (item.voucher !== null) {
        decodeFields(item.voucher, {id:'number', name:'string'}, {label})
        if (!Number.isInteger(item.voucher.id) || item.voucher.id <= 0) throw new DecodeError('原费用凭证编号待核')
      }
    }
  }
  if (result.pending_count !== result.items.filter(item => item.state === 'pending').length) {
    throw new DecodeError('周期费用待处理数量不一致，请重新读取')
  }
  return result
}

const resource = httpReadResource({
  request: scope => expensesApi.getRecurringGaps(props.period, scope),
  decode: decodeGaps, key: () => props.period, label: '周期费用缺漏',
})
const ready = computed(() => resource.status.value === 'success' && resource.data.value?.period === props.period)
const loading = computed(() => resource.status.value === 'loading' ||
  (resource.status.value === 'success' && !ready.value))
const error = resource.errorMessage
const data = computed(() => ready.value ? resource.data.value : null)
const writable = computed(() => authority.capture().writable)
const pending = computed(() => data.value ? data.value.items.filter(i => i.state === 'pending') : [])
const linked = computed(() => data.value ? data.value.items.filter(i => i.state === 'expense_linked') : [])
const note = computed(() => data.value?.coverage_note || '')
const visible = computed(() => !!props.period)

function scopeFor(item, state) {
  const scope = authority.capture()
  if (!alive || !scope.verified || !scope.writable || !ready.value ||
      !data.value?.items.includes(item) || item.state !== state) return null
  return {scope, period:props.period}
}
const current = binding => alive && binding && authority.same(binding.scope) && props.period === binding.period

function formatAmount(amount) {
  // 金额未知显示"金额未知"，不显示 0
  if (amount === null || amount === undefined) return '金额未知'
  return `¥${Number(amount).toFixed(2)}`
}

function goExpense() {
  router.push('/expenses')
}

// 凭证深链：账簿页凭证查询 tab 内按 move_id 打开详情
function goVoucher(voucherId) {
  router.push({ path: '/finance/books', query: { tab: 'journal', move_id: voucherId } })
}

async function mark(item, state) {
  const binding = scopeFor(item, 'pending')
  if (!binding) return
  try {
    await expensesApi.markRecurringPeriod({
      plan_id: item.plan_id, period: binding.period, state, notes: '',
    }, binding.scope.api)
    if (!current(binding)) return
    ElMessage.success(state === 'not_applicable' ? '已标记本月不适用' : '已标记本月确认未发生')
    await load()
  } catch (e) {
    if (current(binding)) handleError(e, { defaultMsg: '标记失败' })
  }
}

function load() {
  if (!props.period) { resource.invalidate(); return Promise.resolve(false) }
  return resource.reload()
}

// ── 关联已有费用弹窗 ──
const LINK_DIALOG_INITIAL = {
  visible: false, loading: false, loadError: '',
  plan: null, expenses: [], expenseTotal: 0, expenseTotalTruncated: false,
  expenseId: null, rows: [],
  localError: '', errorDetail: '',
  submitting: false, lastBody: null,
}
const linkDialog = ref({ ...LINK_DIALOG_INITIAL })
let linkBinding = null
const linkCurrent = binding => current(binding) && linkBinding === binding && linkDialog.value.visible

const checkedRows = computed(() => linkDialog.value.rows.filter(r => r.checked))
const checkedCount = computed(() => checkedRows.value.length)
const checkedSumCents = computed(() => checkedRows.value.reduce(
  (sum, row) => sum + (toCents(row.amount) ?? 0), 0))
const checkedSumLabel = computed(() => `¥${(checkedSumCents.value / 100).toFixed(2)}`)
const selectedExpense = computed(() => linkDialog.value.expenses.find(
  exp => exp.id === linkDialog.value.expenseId) || null)

// 金额按"分"做整数比较：浮点直接相加会出现 0.30000000000000004 这类噪声
function toCents(value) {
  if (value === '' || value === null || value === undefined) return null
  const n = Number(value)
  if (!Number.isFinite(n)) return null
  return Math.round(n * 100)
}

function expenseDesc(exp) {
  const text = String(exp.description || '')
  return text.length > 40 ? `${text.slice(0, 40)}…` : text
}

function expenseOptionLabel(exp) {
  return `${(exp.expense_date || '').slice(0, 10)} ¥${Number(exp.amount).toFixed(2)} ${expenseDesc(exp)}`
}

// 计划覆盖属期：period_start → period_end；period_end 为空表示长期，只列到当前属期
function coveragePeriods(plan, currentPeriod) {
  if (!plan?.period_start || !currentPeriod) return []
  const end = plan.period_end || currentPeriod
  const periods = []
  const [startYear, startMonth] = plan.period_start.split('-').map(Number)
  if (!startYear || !startMonth) return []
  let year = startYear
  let month = startMonth
  // 防御上限 1200 期（100 年）：异常数据不进死循环
  for (let guard = 0; guard < 1200; guard += 1) {
    const period = `${year}-${String(month).padStart(2, '0')}`
    if (period > end) break
    periods.push(period)
    month += 1
    if (month > 12) { month = 1; year += 1 }
  }
  return periods
}

async function openLinkDialog(item) {
  const binding = scopeFor(item, 'pending')
  if (!binding) return
  linkBinding = binding
  linkDialog.value = { ...LINK_DIALOG_INITIAL, visible: true, loading: true }
  try {
    const plans = (await expensesApi.getRecurringPlans(binding.scope.api)) ?? []
    if (!linkCurrent(binding)) return
    const plan = plans.find(p => p.id === item.plan_id)
    if (!plan) {
      linkDialog.value.loading = false
      linkDialog.value.loadError = `找不到计划 #${item.plan_id}，可能已删除或已暂停；请重新读取缺口提示后再试。`
      return
    }
    // getExpenses(params) 直接收 axios 的 params 对象：{ category, page_size }；
    // 包一层 { params: ... } 会把参数嵌套丢掉，列表退回默认分页漏掉目标费用单
    const page = await expensesApi.getExpenses({ category: plan.category, page_size: 200 }, binding.scope.api)
    if (!linkCurrent(binding)) return
    const items = page?.items ?? []
    linkDialog.value.plan = plan
    linkDialog.value.expenses = items.filter(exp => !exp.is_reversed)
    linkDialog.value.expenseTotal = page?.total ?? items.length
    // 只按后端 total 与本页条数判定截断，不用前端过滤后的数量冒充分页事实
    linkDialog.value.expenseTotalTruncated = (page?.total ?? 0) > items.length
    linkDialog.value.rows = coveragePeriods(plan, binding.period)
      .map(period => ({ period, checked: true, amount: '' }))
    linkDialog.value.loading = false
  } catch (e) {
    if (!linkCurrent(binding)) return
    linkDialog.value.loading = false
    linkDialog.value.loadError = parseError(e).message || '弹窗初始化失败'
    handleError(e, { defaultMsg: '关联弹窗初始化失败' })
  }
}

function closeLinkDialog() {
  linkBinding = null
  linkDialog.value = { ...LINK_DIALOG_INITIAL }
}

// 用户显式动作：不自动预填任何金额
function fillFromFirst() {
  const rows = linkDialog.value.rows
  const source = rows.find(row => row.checked
    && row.amount !== '' && row.amount !== null && row.amount !== undefined
    && (toCents(row.amount) ?? 0) > 0)
  if (!source) {
    linkDialog.value.localError = '请先在第一行填好分摊金额，再点填满。'
    return
  }
  for (const row of rows) {
    if (row.checked && row !== source) row.amount = source.amount
  }
  linkDialog.value.localError = ''
}

function validateLocal() {
  if (!linkDialog.value.plan) return '计划信息还没读出来，先等弹窗加载完成。'
  if (!linkDialog.value.expenseId) return '请先选择要关联的费用单。'
  if (!checkedRows.value.length) return '请至少勾选一个属期。'
  const bad = checkedRows.value.find(row => (toCents(row.amount) ?? 0) <= 0)
  if (bad) return `属期 ${bad.period} 的分摊金额必须是大于 0 的数字；不确定就先核实，不要猜。`
  const expense = selectedExpense.value
  if (!expense) return '所选费用单已不在列表里，请重新选择。'
  const expenseCents = toCents(expense.amount)
  if (checkedSumCents.value !== expenseCents) {
    return `勾选属期的分摊合计 ¥${(checkedSumCents.value / 100).toFixed(2)}`
      + ` 与费用单金额 ¥${((expenseCents ?? 0) / 100).toFixed(2)} 不一致，请调整后再提交。`
  }
  return ''
}

async function submitLink() {
  if (!linkCurrent(linkBinding) || !writable.value) return
  const localError = validateLocal()
  if (localError) {
    linkDialog.value.localError = localError
    return
  }
  linkDialog.value.localError = ''
  linkDialog.value.errorDetail = ''
  // 每次提交生成新请求号；「原样重试」复用 lastBody（含同号），成功关闭后重开必是新号
  const body = {
    plan_id: linkDialog.value.plan.id,
    expense_id: linkDialog.value.expenseId,
    items: checkedRows.value.map(row => ({ period: row.period, amount: row.amount })),
    notes: '',
    request_id: newRequestId(),
  }
  await sendLink(body)
}

function retryLink() {
  // 逐字节复用上次请求体（含同请求号）：lastBody 保持同一对象引用，
  // JSON.stringify 对同一对象序列化字节一致，后端指纹比对才能命中幂等重放
  if (linkDialog.value.lastBody) sendLink(linkDialog.value.lastBody)
}

async function sendLink(body) {
  const binding = linkBinding
  if (!linkCurrent(binding) || !writable.value) return
  linkDialog.value.submitting = true
  try {
    const result = await expensesApi.linkPlanExpense(body, binding.scope.api)
    if (!linkCurrent(binding)) return
    const replayed = result?.idempotent_replay ? '（幂等重放，未产生新关联）' : ''
    ElMessage.success(`已关联 ${body.items.length} 个属期的费用${replayed}`)
    closeLinkDialog()
    await load()
  } catch (e) {
    if (!linkCurrent(binding)) return
    // 弹窗不关：422 的具体说明就地完整展示，用户取消勾选或改金额后重新提交
    const info = parseError(e)
    const details = info.data?.details
    linkDialog.value.errorDetail = details
      ? `${info.message}：${typeof details === 'string' ? details : JSON.stringify(details)}`
      : info.message
    linkDialog.value.lastBody = body
  } finally {
    if (linkCurrent(binding)) linkDialog.value.submitting = false
  }
}

async function cancelLink(item) {
  const binding = scopeFor(item, 'expense_linked')
  if (!binding || item.cancellable !== true) return
  try {
    await ElMessageBox.confirm(
      [
        `费用属期：${binding.period}。`,
        '撤销后，这期回到未处理。原费用单与凭证仍保留。',
        '要恢复使用同一费用单，先撤销同批其余属期，再整批关联；也可另选费用单。',
      ].join('\n'),
      '撤销关联',
      { confirmButtonText: '撤销关联', cancelButtonText: '不撤销', type: 'warning' },
    )
  } catch {
    return
  }
  if (!current(binding) || !scopeFor(item, 'expense_linked')) return
  try {
    const result = await expensesApi.unlinkPlanPeriod({
      plan_id: item.plan_id, period: binding.period, notes: '',
    }, binding.scope.api)
    if (!current(binding)) return
    ElMessage.success(result?.already_cancelled
      ? `属期 ${binding.period} 的关联此前已撤销，无需重复操作`
      : `已撤销属期 ${binding.period} 的费用关联`)
    await load()
  } catch (e) {
    if (current(binding)) handleError(e, { defaultMsg: '撤销关联失败' })
  }
}

// The reader invalidates the view synchronously on authority changes. Batch the
// next real request until the store has finished updating all identity fields.
watch([()=>props.period, authority.key], () => {closeLinkDialog();load()}, {immediate:true})
onBeforeUnmount(()=>{alive=false;closeLinkDialog()})
defineExpose({ refresh: load })
</script>

<style scoped>
.recurring-gaps { border:1px solid var(--border-lighter); border-radius:12px; padding:14px; background:var(--bg-elevated); }
.rg-head { display:flex; align-items:center; justify-content:space-between; margin-bottom:10px; }
.rg-title { font-size:13px; font-weight:600; color:var(--text-primary); }
.rg-list { margin:0; padding:0; list-style:none; display:flex; flex-direction:column; gap:8px; }
.rg-list-linked { margin-top:8px; padding-top:8px; border-top:1px dashed var(--border-lighter); }
.rg-item { display:flex; flex-wrap:wrap; align-items:center; gap:8px; font-size:12px; color:var(--text-regular); }
.rg-cat { font-weight:600; color:var(--text-primary); }
.rg-kind { color:var(--text-secondary); }
.rg-amount { font-family:var(--font-mono); }
.rg-source { color:var(--color-success, #67c23a); }
.rg-voucher { font-family:var(--font-mono); color:var(--text-primary); }
.rg-linked-meta { color:var(--text-placeholder); font-size:11px; }
.rg-impact { flex-basis:100%; color:var(--text-secondary); font-size:11px; }
.rg-actions { display:flex; gap:6px; }
.rg-hint { font-size:12px; color:var(--text-secondary); }
.rg-note { margin-top:8px; font-size:11px; color:var(--text-placeholder); line-height:1.6; }
.rg-link-plan { font-size:14px; color:var(--text-secondary); margin-bottom:12px; line-height:1.5; }
.rg-link-plan h3 { color:var(--text-primary); font-size:16px; margin:0 0 var(--spacing-1); }
.rg-link-plan p { margin:var(--spacing-1) 0; }
.rg-link-review {
  display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--spacing-3);
  margin:var(--spacing-2) 0; padding:var(--spacing-2) var(--spacing-3);
  border:1px solid var(--border-lighter); border-radius:var(--radius-sm);
  background:var(--bg-elevated);
}
.rg-link-review dt { color:var(--text-secondary); font-size:13px; }
.rg-link-review dd { margin:4px 0 0; color:var(--text-primary); font-weight:600; font-variant-numeric:tabular-nums; }

.rg-link-field { margin-bottom:14px; }
.rg-link-label { display:block; font-size:12px; color:var(--text-secondary); margin-bottom:6px; }
.rg-opt-date { width:88px; display:inline-block; }
.rg-opt-amount { width:90px; display:inline-block; font-family:var(--font-mono); }
.rg-opt-desc { color:var(--text-secondary); }
.rg-link-truncated { margin-top:4px; font-size:11px; color:var(--text-placeholder); }
.rg-link-tools { display:flex; align-items:center; gap:10px; margin-top:8px; }
.rg-link-sum { overflow-wrap: anywhere; }
.rg-link-hint { margin-top:6px; font-size:11px; color:var(--text-placeholder); }
</style>
