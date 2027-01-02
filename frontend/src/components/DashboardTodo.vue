<template>
  <section :class="['d-todo-box', { 'workbench-todos': props.workbench }]" data-testid="business-todos" aria-label="真实业务待办" v-loading="loading">
    <div v-if="!props.workbench" class="card-header">
      <h2>接下来要做的事</h2>
      <label>核对截至日期 <input type="date" v-model="asOf" aria-label="待办核对截至日期" @change="load" /></label>
      <el-button :disabled="loading || saving" @click="load">刷新待办</el-button>
    </div>

    <p v-if="noAccount" role="alert" class="todo-error">请先选择要操作的账本</p>
    <p v-else-if="error" role="alert" class="todo-error">
      待办查询失败；当前无法判断是否还有未完成事项。
      <el-button link type="primary" @click="load">刷新待办</el-button>
    </p>
    <p v-else-if="loading" role="status">正在检查待办…</p>
    <template v-else>
      <p v-if="notice" role="status" data-testid="todo-form-closed">{{ notice }}</p>
      <p v-if="!items.length && !props.workbench" class="todo-empty">
        当前账本暂无待处理事项。
        <el-button link type="primary" @click="$router.push('/intake?upload=1')">上传资料</el-button>
        <el-button link type="primary" @click="$router.push('/daily')">记一笔</el-button>
      </p>
      <div v-if="items.length && !props.workbench" class="focus-summary">
        <h3>{{ urgentItems.length ? `${urgentItems.length} 项待办需要优先处理` : activeCount ? `还有 ${activeCount} 项待办` : '当前待办均已暂缓' }}</h3>
        <p v-if="!urgentItems.length">{{ urgentItems.length ? '先看下面的事项，其余待办可稍后查看。' : activeCount ? '没有执行失败、已确认逾期或决定失效的事项。按清单逐项办理即可。' : '需要继续办理时，可从全部待办中恢复。' }}</p>
      </div>
      <p v-if="items.length && !filteredItems.length && selectedFilter !== 'focus'" class="todo-empty">此状态下没有待办，请切换其他状态查看。</p>
      <template v-if="props.workbench">
        <div v-for="(group, groupIndex) in workbenchGroups" :key="group.key" class="business-task" :data-todo-group="group.key">
          <div><span class="business-label">{{ group.label }}</span><h3>{{ group.title }}</h3><p>{{ group.description }}</p>
            <p v-if="group.overdue || group.failed || group.changed" class="todo-error"><span v-if="group.overdue">其中 {{ group.overdue }} 项已超过已确认期限。 </span><span v-if="group.failed">其中 {{ group.failed }} 项未办成，请核对原因。 </span><span v-if="group.changed">内容有变化，请重新核对。</span></p>
          </div>
          <el-button :type="openedKind === group.key || groupIndex > 0 ? 'default' : 'primary'" @click="openWorkbenchGroup(group)">{{ openedKind === group.key ? '收起' : group.action }}</el-button>
        </div>

      </template>
      <article v-for="(item, index) in visibleItems" :key="item.key" :class="['todo-item', { 'primary-task': index === 0 && selectedFilter === 'focus' }]" :data-task-key="item.key">
        <div class="todo-overview">
          <div class="todo-title"><strong>{{ props.workbench ? `第 ${index + 1} 项${openedKind === 'deferred' ? '暂缓事项' : '待处理资料或业务'}` : item.title }}</strong><span class="todo-status" :class="{ 'todo-error': item.status === 'execution_failed' }">{{ statusLabels[item.status] }}</span><span v-if="item.decision_stale" class="todo-status">决定需重核</span></div>
          <p v-if="!props.workbench && index === 0 && selectedFilter === 'focus' && item.reason" class="primary-reason">{{ item.reason }}</p>
          <div v-if="item.deadline.status === 'confirmed'" class="todo-deadline" :class="{ 'todo-error': item.deadline.status === 'confirmed' && item.deadline.overdue }">{{ item.deadline.status === 'confirmed' ? `截止 ${item.deadline.due_on}` : '期限待核实' }}<strong v-if="item.deadline.status === 'confirmed' && item.deadline.overdue"> · 已逾期</strong></div>
        </div>
        <details class="todo-evidence"><summary>查看原始记录和处理历史</summary><p v-if="props.workbench">{{ item.title }}</p><p v-if="item.deadline.status !== 'confirmed'">期限尚未核实。</p>        <p v-if="item.decision_stale" role="alert" class="todo-stale">该决定因内容变化失效，请按当前情况重新核对。</p>
        <p v-if="props.workbench || index !== 0 || selectedFilter !== 'focus'" class="todo-reason">{{ item.reason }}</p>
        <p v-if="item.source?.last_error">执行失败：{{ item.source.last_error.message }}</p>
        <div class="todo-meta">
        <p>所属期：{{ item.period_start || '待核实' }} 至 {{ item.period_end || '待核实' }} · {{ taxLabels[item.tax_kind] }}</p>


        </div>
<p>历史身份：{{ identityLabels[item.taxpayer_identity?.type] }}；{{ item.taxpayer_identity?.source }}</p><p>期限依据：{{ item.deadline.source }}</p><p>{{ sourceSummary(item.source) }}</p>
          <p v-for="(row, index) in item.source.rows || item.source.differences || []" :key="index">{{ row.name }} · 行次 {{ row.line_no }}：原值 {{ row.external_amount ?? row.saved_amount ?? '未知' }}；当前 {{ row.current_amount ?? '未知' }}；差额 {{ row.current_difference ?? row.difference ?? '待核实' }}</p>
          <p v-for="row in item.source.assets || []" :key="`${row.quarter}-${row.column}`">第{{ row.quarter }}季度资产：外部 {{ row.external_amount }} 元，账内 {{ row.saved_amount ?? '未知' }} 元；差额 {{ row.difference ?? '待核实' }} 元；{{ row.source }}</p>
          <p v-for="row in item.source.taxes || []" :key="row.key">{{ row.label }}：外部 {{ row.external_amount ?? '未知' }} 元；差额 {{ row.difference ?? '待核实' }} 元；{{ row.basis }}</p>
          <p v-if="item.source.missing_quarters?.length">缺少季度：{{ item.source.missing_quarters.join('、') }}</p>
          <p v-for="entry in item.decision_history" :key="entry.revision">记录 {{ entry.revision }}：{{ actionLabels[entry.action] }} · {{ entry.reason }} · {{ formatDateTime(entry.created_at) }}</p>
        </details>
        <div class="todo-actions">
          <el-button :type="index === 0 && selectedFilter === 'focus' ? 'primary' : 'default'" :link="props.workbench || index !== 0 || selectedFilter !== 'focus'" @click="$router.push(item.route)">{{ props.workbench && item.kind === 'missing_facts' ? '继续填写' : todoActionLabel(item.kind) }}</el-button>
          <el-button link :disabled="saving" @click="editDecision(item)">处理决定</el-button>
        </div>
        <form v-if="editing === item.key" @submit.prevent class="todo-form">
          <label>决定原因<input v-model="reason" aria-label="待办决定原因" required maxlength="2000" /></label>
          <el-button :loading="saving" :disabled="!reason.trim()" @click="decide(item.status === 'deferred' ? 'resume' : 'defer')">{{ item.status === 'deferred' ? '恢复处理' : '暂缓处理' }}</el-button>
          <details class="deadline-review">
            <summary>登记已核对的期限依据</summary>
            <p>先核对通知或原凭证，再记录页面、日期和适用属期。这里仅保存依据，不会申报、缴款或改账。</p>
            <div class="deadline-fields">
              <label>凭证截止日期<input type="date" v-model="dueOn" aria-label="凭证截止日期" /></label>
              <label>适用身份<select v-model="deadlineTaxpayer" aria-label="期限依据适用身份"><option value="unverified">待核实</option><option value="small_scale">小规模纳税人</option><option value="general">一般纳税人</option></select></label>
              <label>凭证属期起<input type="date" v-model="deadlineStart" aria-label="期限依据属期起" /></label>
              <label>凭证属期止<input type="date" v-model="deadlineEnd" aria-label="期限依据属期止" /></label>
              <label class="deadline-source">原始凭证与位置<input v-model="deadlineSource" aria-label="期限原始依据" maxlength="2000" /></label>
            </div>
            <label class="deadline-check"><input type="checkbox" v-model="deadlineConfirmed" />已核对该事项、税种、属期和身份适用的凭证期限</label>
            <el-button :loading="saving" :disabled="!dueOn || !deadlineSource.trim() || !reason.trim() || !deadlineConfirmed" @click="decide('set_deadline')">保存期限依据</el-button>
          </details>
        </form>
      </article>
      <p v-if="!props.workbench && props.compact && items.length > visibleItems.length && !expanded" class="todo-more">
        <el-button link type="primary" @click="expanded = true; selectedFilter = 'all'">
          查看全部 {{ items.length }} 项（含暂缓 {{ items.length - activeCount }} 项）
        </el-button>
      </p>
      <el-button v-if="!props.workbench && props.compact && selectedFilter !== 'focus'" link @click="selectedFilter = 'focus'; expanded = false">返回重点</el-button>
      <details v-if="!props.workbench && items.length" class="list-options"><summary>查找其他待办 / 查看说明</summary><p>按本地业务与证据更新；未登记不代表外部未办理。完成事项自动消除，暂缓不改账面金额。</p>
      <div class="status-filters" role="group" aria-label="筛选待办状态">
        <button v-for="filter in todoFilters" :key="filter.key" type="button" :aria-pressed="selectedFilter === filter.key" @click="selectedFilter = filter.key; expanded = true">{{ filter.label }}（{{ filter.count }}）</button>
      </div>
      </details>
    </template>
    <slot />
    <details v-if="props.workbench" class="workbench-more"><summary>查看暂缓事项与更新设置</summary>
        <details v-if="deferredItems.length" class="workbench-deferred"><summary>已暂缓的事项 · {{ deferredItems.length }} 项</summary><el-button link @click="openedKind = 'deferred'; selectedFilter = 'deferred'; expanded = true">查看事项</el-button></details>
    <details v-if="props.workbench" class="workbench-settings"><summary>查看截至日期与更新设置</summary><label>核对截至日期<input type="date" v-model="asOf" aria-label="待办核对截至日期" @change="load" /></label><el-button :disabled="loading || saving" @click="load">刷新待办</el-button><p>这里只反映系统内已登记的业务，未登记不代表外部未办理。</p></details>
    </details>
  </section>
</template>

<script setup>
import { computed, ref, watchEffect,onBeforeUnmount } from 'vue'
import { ElMessageBox } from 'element-plus'
import { getBusinessTodos, saveTodoDecision } from '../api/businessTodos'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { formatDateTime } from '../utils/format'
import { todoActionLabel } from '../utils/todoActions'
import { groupWorkbenchTodos } from '../utils/workbenchPresentation'
import { today } from '../utils/date'
import {createLedgerScope} from '../utils/ledgerScope'
const store = useAccountStore(),authority=createLedgerScope()
const asOf = ref(today()), items = ref([]), activeCount = ref(0), loading = ref(false), saving = ref(false), error = ref(''), noAccount = ref(false)
const editing = ref(null), editingAccount = ref(''), editingTitle = ref(''), notice = ref('')
const draftFingerprint = ref('')
const emit = defineEmits(['state'])
const props = defineProps({ compact: { type: Boolean, default: false }, workbench: { type: Boolean, default: false } })
const expanded = ref(false)
const openedKind = ref(null)
const workbenchGroups = computed(() => groupWorkbenchTodos(items.value))
const deferredItems = computed(() => items.value.filter(item => item.status === 'deferred'))
function openWorkbenchGroup(group) {
  openedKind.value = openedKind.value === group.key ? null : group.key
  expanded.value = true
}
const selectedFilter = ref(props.compact ? 'focus' : 'all')
const needsAttention = item => item.status === 'execution_failed' || item.decision_stale || (item.deadline.status === 'confirmed' && item.deadline.overdue)
const urgentItems = computed(() => items.value.filter(item => item.status !== 'deferred' && needsAttention(item)))
const todoFilters = computed(() => [
  { key: 'active', label: '待处理', count: activeCount.value },
  { key: 'attention', label: '重点关注', count: items.value.filter(needsAttention).length },
  { key: 'deferred', label: '已暂缓', count: items.value.filter(item => item.status === 'deferred').length },
  { key: 'all', label: '全部', count: items.value.length }
])
const filteredItems = computed(() => selectedFilter.value === 'focus'
  ? (urgentItems.value.length ? urgentItems.value : items.value.filter(item => item.status !== 'deferred'))
  : items.value.filter(item => selectedFilter.value === 'all'
  || (selectedFilter.value === 'active' && item.status !== 'deferred')
  || (selectedFilter.value === 'deferred' && item.status === 'deferred')
  || (selectedFilter.value === 'attention' && needsAttention(item))))
const visibleItems = computed(() => props.workbench
  ? openedKind.value === 'deferred' ? deferredItems.value : items.value.filter(item => openedKind.value !== null && item.kind === openedKind.value && item.status !== 'deferred')
  : props.compact && !expanded.value ? filteredItems.value.slice(0, 3) : filteredItems.value)
const editingItem = computed(() => items.value.find(row => row.key === editing.value) || null)
const contentChanged = computed(() => !!editingItem.value && editingItem.value.fingerprint !== draftFingerprint.value)
const reason = ref(''), dueOn = ref(''), deadlineSource = ref(''), deadlineConfirmed = ref(false)
const deadlineStart = ref(''), deadlineEnd = ref(''), deadlineTaxpayer = ref('unverified')
const statusLabels = { pending_confirmation: '待确认', pending_execution: '待执行', executing: '执行中', execution_failed: '执行失败', deferred: '暂缓处理' }
const actionLabels = { defer: '暂缓处理', resume: '恢复处理', set_deadline: '登记期限依据' }
const taxLabels = { none: '业务事项', vat: '增值税相关事项', income_tax: '企业所得税' }
const identityLabels = { general: '一般纳税人', small_scale: '小规模纳税人', unverified: '待核实' }
function sourceSummary(source) {
  return [source.filename && `原件：${source.filename}`, source.periods && `缺失期间：${source.periods.join('、')}`,
    source.tax_amount && `票面税额：${source.tax_amount}元`, source.amount && `来源金额：${source.amount}元`,
    source.remaining_proof && `尚缺缴款证明：${source.remaining_proof}元`, source.source,
    source.description, source.evidence_id && `资料编号：${source.evidence_id}`].filter(Boolean).join('；') || '请从“去核对”查看原始业务及资料'
}
let sequence = 0,alive=true
let editingScope=null,editingAsOf=null
onBeforeUnmount(()=>{alive=false;sequence++})
function closeForm(message = '') {
  editing.value = null; editingAccount.value = ''; editingTitle.value = ''; notice.value = message
  draftFingerprint.value = '';editingScope=null;editingAsOf=null
  reason.value = ''; dueOn.value = ''; deadlineSource.value = ''; deadlineConfirmed.value = false
  deadlineStart.value = ''; deadlineEnd.value = ''; deadlineTaxpayer.value = 'unverified'
}
function editDecision(item) {
  const sameItem = editing.value === item.key
  closeForm()
  if (sameItem) return
  editing.value = item.key; editingAccount.value = store.currentAccountId; editingTitle.value = item.title
  editingScope=authority.capture();editingAsOf=asOf.value
  draftFingerprint.value = item.fingerprint
  deadlineStart.value = item.period_start || ''; deadlineEnd.value = item.period_end || ''
  deadlineTaxpayer.value = item.taxpayer_identity.type
}
async function load() {
  const current=++sequence,scope=authority.capture(),requested=asOf.value
  const account=store.currentAccountId
  const isCurrent=()=>alive&&current===sequence&&authority.same(scope)&&asOf.value===requested
  items.value=[];activeCount.value=0;error.value='';noAccount.value=false;notice.value=''
  if(editing.value&&(!authority.same(editingScope)||editingAsOf!==requested))closeForm()
  if(!account){loading.value=false;noAccount.value=true;return}
  if(!scope.verified){loading.value=false;error.value='待办查询失败';return}
  loading.value=true
  try{
    const result=await getBusinessTodos(requested,scope.api)
    if(!isCurrent())return
    if(result?.account_id!==Number(scope.api._boundAccountId) || result.as_of!==requested || !Array.isArray(result.items) ||
      !Number.isSafeInteger(result.active_count) ||
      result.active_count!==result.items.filter(item=>item.status!=='deferred').length){
      throw new Error('待办回读截至日期或数量与实际清单不一致，请重新查询')
    }
    items.value=result.items;activeCount.value=result.active_count
    if(editing.value&&editingAccount.value===account&&!items.value.some(item=>item.key===editing.value))
      closeForm(`「${editingTitle.value}」已不在当前待办清单，未保存的处理决定已关闭。`)
  }catch(e){
    if(isCurrent()){
      handleError(e,{defaultMsg:'待办查询失败',feedback:'silent'})
      error.value='待办查询失败'
    }
  }finally{if(isCurrent())loading.value=false}
}
function decisionData(action,target,requested){
  const data={key:target.key,as_of:requested,expected_fingerprint:target.fingerprint,
    expected_revision:target.decision_revision,action,reason:reason.value}
  if(action==='set_deadline')data.deadline={due_on:dueOn.value,source:deadlineSource.value,
    confirmed:deadlineConfirmed.value,tax_kind:target.tax_kind,period_start:deadlineStart.value,
    period_end:deadlineEnd.value,taxpayer_type:deadlineTaxpayer.value}
  return data
}
async function decide(action) {
  const target=editingItem.value,scope=authority.capture(),current=sequence,requested=asOf.value
  if(saving.value||loading.value||!scope.verified||!scope.writable||!authority.same(editingScope)||editingAsOf!==requested||!target)return
  const data=decisionData(action,target,requested)
  const isCurrent=()=>alive&&current===sequence&&authority.same(scope)&&asOf.value===requested
  saving.value=true
  try{
    if(contentChanged.value){
      try{
        await ElMessageBox.confirm(
          `这项待办的内容在你填写期间已经变化。你填的理由：「${data.reason}」。确认这句理由仍适用于变化后的内容才会提交；选择不提交时，理由和表单都保留。`,
          '待办内容有变化',
          {confirmButtonText:'仍然适用，提交',cancelButtonText:'先不提交',type:'warning'}
        )
      }catch{return}
    }
    if(!isCurrent()||editingItem.value!==target||JSON.stringify(data)!==JSON.stringify(decisionData(action,target,requested))){
      if(alive&&authority.same(scope)&&editing.value===target.key)
        notice.value='待办内容或填写内容已变化，请重新核对后提交。'
      return
    }
    draftFingerprint.value=data.expected_fingerprint
    await saveTodoDecision(data,scope.api)
    if(isCurrent()){closeForm();await load()}
  }catch(e){
    if(isCurrent())handleError(e,{defaultMsg:'保存待办决定失败'})
  }finally{if(alive)saving.value=false}
}
useAccountAwareData(load)
watchEffect(() => {
  const remaining = items.value.filter(item => item.status !== 'deferred')
  const item = remaining.find(row => row.status !== 'executing')
  // 主动作沿用真实待办的判定和目标；不从原件名推断类型，也不加未确认的日期。
  const group = item && groupWorkbenchTodos([item])[0]
  const primary = group ? {
    title: group.title,
    reason: item.kind === 'missing_facts' ? item.reason || group.description : group.description,
    route: item.route,
    action: item.kind === 'missing_facts' ? '继续填写' : todoActionLabel(item.kind),
  } : null
  emit('state', { loading: loading.value, error: !!error.value || noAccount.value, count: remaining.length, primary })
})
</script>

<style scoped>
.d-todo-box { background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 12px; padding: 24px; color: var(--text-primary); }
.card-header, .todo-title, .todo-actions { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
h2 { font-size: 16px; margin: 0; }
p { font-size: 15px; line-height: 1.7; margin: 8px 0; }
.todo-error { color: var(--danger); }
.todo-item { border-top: 1px solid var(--border-lighter); padding: 18px 0; overflow-wrap: anywhere; }
label { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 14px; margin: 8px 0; }
input { font: inherit; color: inherit; border: 1px solid var(--border-lighter); border-radius: 4px; padding: 6px; max-width: 100%; box-sizing: border-box; }
.todo-form { padding: 8px 0; }
pre { white-space: pre-wrap; font-size: 12px; line-height: 1.8; }
summary { cursor: pointer; padding: 8px 0; }
.todo-actions { margin-top: 8px; }
.card-header h2 { margin-right: auto; font-size: 18px; }
.section-description { color: var(--text-secondary); max-width: 75ch; margin: 14px 0 20px; }
.todo-title strong { font-size: 16px; line-height: 1.6; }
.todo-reason { max-width: 75ch; }
.todo-evidence { color: var(--text-secondary); }
.todo-evidence[open] { margin: 12px 0; padding: 0 16px 12px; background: var(--bg-hover); border-radius: 8px; }
.todo-actions { margin-top: 14px; }
input, select { background: var(--bg-card); }
select { font: inherit; color: inherit; padding: 6px; border: 1px solid var(--border-light); border-radius: 4px; }
.todo-form { margin-top: 16px; padding: 16px; background: var(--bg-hover); border-radius: 8px; }
@media (max-width: 600px) { .d-todo-box { padding: 18px 14px; } .card-header h2 { width: 100%; } .todo-form { padding: 12px; } }
.todo-meta { display: flex; flex-wrap: wrap; column-gap: 24px; color: var(--text-secondary); }
.todo-meta p { margin: 4px 0; font-size: 14px; }
/* 每条待办先展示事项、状态、期限和操作，依据在详情中保留。 */
.todo-item { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 24px; align-items: center; padding: 16px 0; }
.todo-overview { min-width: 0; }
.todo-deadline { margin-top: 6px; font-size: 14px; color: var(--text-secondary); }
.todo-actions { margin: 0; grid-column: 2; grid-row: 1; }
.todo-evidence, .todo-form { grid-column: 1 / -1; }
.todo-evidence summary { width: fit-content; font-size: 14px; padding: 4px 0; }

.todo-deadline.todo-error { color: var(--danger); }
.status-filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0 12px; }
.status-filters button { font: inherit; font-size: 14px; color: var(--text-regular); background: var(--bg-card); border: 1px solid var(--border-light); border-radius: 8px; padding: 8px 12px; cursor: pointer; }
.status-filters button[aria-pressed="true"] { background: var(--primary-light); color: var(--primary-dark); border-color: var(--primary); font-weight: 600; }
.status-filters button:hover { border-color: var(--primary); }
.section-help { color: var(--text-secondary); font-size: 13px; margin-top: 8px; }
.list-count { font-size: 13px; color: var(--text-secondary); }
@media (max-width: 700px) { .todo-item { grid-template-columns: minmax(0, 1fr); } .todo-actions { grid-column: 1; grid-row: auto; } }
.focus-summary { margin: 20px 0 16px; }
.focus-summary h3 { margin: 0 0 6px; font-size: 15px; font-weight: 400; color: var(--text-secondary); }
.focus-summary p { color: var(--text-secondary); font-size: 14px; margin: 0; }
.todo-title strong { font-weight: 500; }
.primary-task .todo-title strong { font-size: 18px; font-weight: 650; }
.todo-status { font-size: 13px; color: var(--text-secondary); font-weight: 400; }
.list-options, .todo-more { font-size: 13px; color: var(--text-secondary); }
.list-options summary { width: fit-content; padding: 4px 0; }

.todo-item:not(.primary-task) .todo-actions { font-size: 13px; }
.primary-reason { font-size: 14px; color: var(--text-secondary); max-width: 65ch; margin: 6px 0; }
.workbench-todos { border: 0; border-radius: 0; padding: 0; background: transparent; }
.business-task { display: flex; justify-content: space-between; align-items: center; gap: 24px; padding: 18px 0; border-bottom: 1px solid var(--border-light); }
.business-label { font-size: 13px; color: var(--text-secondary); }
.business-task h3 { margin: 4px 0; font-size: 16px; font-weight: 600; }
.business-task p { margin: 4px 0 0; font-size: 14px; color: var(--text-secondary); }
.business-task p.todo-error { color: var(--danger); }
.workbench-deferred, .workbench-settings { color: var(--text-secondary); font-size: 13px; margin-top: 10px; }
.workbench-todos .todo-item { padding: 16px; margin-top: 12px; background: var(--bg-hover); border: 0; border-radius: 8px; }
@media(max-width:600px) { .workbench-todos { padding: 0; } .business-task { align-items: flex-start; flex-direction: column; gap: 12px; } }
.workbench-more { color: var(--text-secondary); font-size: 13px; margin-top: 10px; }

.deadline-review { margin-top: 8px; padding: 7px 9px; border-left: 2px solid var(--border-color); font-size: 13px; }
.deadline-review > summary { cursor: pointer; font-weight: 600; color: var(--primary); }
.deadline-review > p { margin: 5px 0; color: var(--text-regular); line-height: 1.45; }
.deadline-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px 10px; }
.deadline-fields > label { display: grid; gap: 2px; min-width: 0; }
.deadline-fields input, .deadline-fields select { width: 100%; min-width: 0; font: inherit; padding: 4px 6px; }
.deadline-source { grid-column: 1 / -1; }
.deadline-check { display: flex; align-items: start; gap: 6px; padding: 7px 0; line-height: 1.4; }
.deadline-check input { margin-top: 2px; }
@media (max-width: 520px) { .deadline-fields { grid-template-columns: 1fr; } }
</style>
