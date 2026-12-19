<template>
  <section :class="['d-fact-box', { 'workbench-facts': props.workbench }]" data-testid="business-facts" aria-label="业务事实与状态" v-loading="loading">
    <div v-if="!props.workbench" class="card-header">
      <h2>业务状态</h2>
      <label>核对截至日期 <input type="date" v-model="asOf" aria-label="事实核对截至日期" @change="load" /></label>
      <el-button :disabled="loading || saving" @click="load">刷新事实</el-button>
    </div>

    <p v-if="error" role="alert" class="fact-error">{{ error }}；当前无法判断已确认与未确认事实。</p>
    <p v-else-if="loading" role="status">正在查询业务事实…</p>
    <template v-else>
      <template v-if="props.workbench">
        <div v-for="item in pendingFacts" :key="`${item.subject_type}:${item.subject_id}:${item.fact_kind}`" class="business-task" :data-fact-task="`${item.subject_type}:${item.subject_id}:${item.fact_kind}`">
          <div><span class="business-label">{{ factTaskCopy(item).label }}</span><h3>{{ factTaskCopy(item).title }}</h3><p>{{ factTaskCopy(item).description }}</p></div>
          <el-button :disabled="saving" @click="beginConfirmation(item)">去确认</el-button>
        </div>

      </template>
      <template v-else>
      <p v-if="!total">暂无已登记的业务事实（仅限本地已登记记录）。</p>
      <p v-if="total && !conflicts.length && !unconfirmed.length" class="fact-conclusion">已登记的状态均已确认</p>
      <p v-if="total && !visibleGroups.length" class="fact-empty">此状态下没有业务事实，请切换其他状态查看。</p>
      <details v-for="group in visibleGroups" :key="group.key" class="fact-group" :open="group.key !== 'confirmed' || selectedGroup === 'confirmed' ? '' : null">
        <summary>{{ group.key === 'conflict' ? '说法不一致，请先核对' : group.key === 'unconfirmed' ? '尚未核实' : '已确认记录' }}（{{ group.items.length }}）</summary>

        <article v-for="item in group.items" :key="`${item.subject_type}-${item.subject_id}-${item.fact_kind}`"
          class="fact-item" :data-fact-key="`${item.subject_type}:${item.subject_id}:${item.fact_kind}`">
          <div class="fact-title">
            <strong>{{ item.subject_name }}</strong>
            <span class="fact-kind">{{ item.fact_label }}</span>
            <strong class="fact-value" :class="{ 'fact-error': item.conflict }">{{ item.value }}</strong>
          </div>
          <details class="fact-evidence"><summary>{{ item.conflict ? '查看冲突双方依据' : '查看来源与依据' }}</summary>
          <p v-if="group.hint">{{ group.hint }}</p>
          <p>来源：{{ item.source_label }}<template v-if="item.updated_at"> · 更新时间 {{ formatDateTime(item.updated_at) }}</template></p>
          <p>{{ item.source_detail }}</p>
          <p v-if="item.basis && item.source !== 'derived'">推导依据：{{ item.basis }}</p>
          <div v-if="item.conflict">
            <p>人工记录：{{ item.recorded.value }}（{{ item.recorded.source_label }} · {{ formatDateTime(item.recorded.updated_at) }}）；{{ item.recorded.source_detail }}</p>
            <p>系统推导：{{ item.derived.value }}；{{ item.derived.basis }}</p>
            <p>请核对原件或重新登记人工状态；系统不会自动选用其中一方。</p>
          </div>
          </details>
        </article>
      </details>
      <details v-if="total" class="fact-options"><summary>查找记录</summary>
      <div class="status-filters" role="group" aria-label="筛选业务事实状态">
        <button type="button" :aria-pressed="selectedGroup === 'all'" @click="selectedGroup = 'all'">全部（{{ total }}）</button>
        <button v-for="group in groups" :key="group.key" type="button" :aria-pressed="selectedGroup === group.key" @click="selectedGroup = group.key">{{ group.title }}（{{ group.items.length }}）</button>
      </div>
      </details>
      </template>
    </template>
    <details v-if="!props.workbench" class="section-help"><summary>这些状态从哪里来？</summary><p>能从付款、还款或库存流水推导的状态优先按系统结果展示；人工记录必须写明来源和依据。冲突显示「待核对」，不自动合并，也不改账面金额。</p></details>
    <details class="workbench-more" :open="!props.workbench || editingFact ? '' : null"><summary v-if="props.workbench">查看已确认记录及其他操作</summary>
        <details v-if="props.workbench && confirmed.length" class="confirmed-records"><summary>已确认的业务记录 · {{ confirmed.length }} 项</summary><article v-for="item in confirmed" :key="`${item.subject_type}:${item.subject_id}:${item.fact_kind}`"><strong>{{ item.subject_name }}</strong> · {{ item.fact_label }}：{{ item.value }}<details><summary>查看依据</summary><p>{{ item.source_label }} · {{ item.source_detail }}</p><p v-if="item.updated_at">更新时间：{{ formatDateTime(item.updated_at) }}</p><p v-if="item.basis">{{ item.basis }}</p></details></article></details>
    <details class="fact-form-box" :open="editingFact ? '' : null">
      <summary>{{ editingFact ? '确认这条业务记录' : '登记领用或报销状态' }}</summary>
      <form class="fact-form" :class="{ 'fact-form-editing': editingFact }" @submit.prevent>
        <template v-if="editingFact">
          <header class="fact-record">
            <h3>{{ decisionTitle }}</h3>
            <dl>
              <div><dt>核对对象</dt><dd>{{ editingFact.subject_name }}</dd></div>
              <div><dt>当前记录</dt><dd>{{ editingFact.fact_label }}：{{ editingFact.value }}</dd></div>
            </dl>
          </header>
          <details class="fact-record-evidence">
            <summary>查看原始记录与依据</summary>
            <p>来源：{{ editingFact.source_label }}</p>
            <p v-if="editingFact.source_detail">依据：{{ editingFact.source_detail }}</p>
            <p v-if="editingFact.updated_at">更新时间：{{ formatDateTime(editingFact.updated_at) }}</p>
            <p v-if="editingFact.basis">系统依据：{{ editingFact.basis }}</p>
            <template v-if="editingFact.conflict">
              <p>人工记录：{{ editingFact.recorded.value }}</p>
              <p>人工依据：{{ editingFact.recorded.source_detail }}</p>
              <p v-if="editingFact.recorded.updated_at">人工记录时间：{{ formatDateTime(editingFact.recorded.updated_at) }}</p>
              <p>系统记录：{{ editingFact.derived.value }}</p>
              <p>系统依据：{{ editingFact.derived.basis }}</p>
            </template>
          </details>
        </template>
        <template v-else>
        <label>对象类型<select v-model="form.subjectType" aria-label="事实对象类型">
          <option value="product">商品/材料</option><option value="personal_advance">个人垫付</option>
        </select></label>
        <label>对象编号<input type="number" min="1" v-model.number="form.subjectId" aria-label="事实对象编号" /></label>
        <label>事实类型<select v-model="form.factKind" aria-label="事实类型">
          <option value="usage">领用状态</option><option value="reimbursement">报销状态</option>
        </select></label>
        </template>
        <p v-if="form.factKind === 'labor_engagement' && (enumsStore.isError || laborChoices.error)" role="alert">用工方式选项未能加载，请重新读取。<el-button @click="enumsStore.fetchEnums(true)">重新读取</el-button></p>
        <label>{{ editingFact ? '1. 选择实际状态' : '请确认实际状态' }}<select v-model="form.value" aria-label="事实状态值" ref="statusSelect">
          <option value="" disabled>请选择实际情况</option><option v-for="option in valueOptions" :key="option" :value="option">{{ form.factKind === 'labor_engagement' ? enumsStore.getLabel('labor_engagement', option) : option }}</option>
        </select></label>
        <label>{{ editingFact ? '依据来自哪里？' : '来源' }}<select v-model="form.sourceType" aria-label="事实来源">
          <option value="user_statement">用户口述</option><option value="screenshot">网页截图</option>
          <option value="system_query">系统查询</option><option value="file_recognition">文件识别</option>
        </select></label>
        <label class="fact-source-entry">{{ editingFact ? '2. 写下核对依据' : '你根据什么确认？' }}<input v-model="form.sourceDetail" aria-label="事实来源与依据" maxlength="2000"
          :placeholder="editingFact ? '例如：刚查过仓库，材料仍在原位' : '例如：查看领用记录后确认仍在库'" /></label>
        <label class="fact-confirm-choice"><input type="checkbox" v-model="form.confirmed" />{{ editingFact ? '3. 我已核对上面的情况' : '已核对确认（未勾选则列为未确认）' }}</label>
        <div v-if="editingFact" class="fact-effect">
          <p><strong>确认并保存：</strong>{{ decisionEffect }}</p>
          <p><strong>先不确认：</strong>退出，保留待核状态。</p>
        </div>
        <div class="fact-form-actions">
          <el-button v-if="editingFact" :disabled="saving" @click="closeConfirmation">先不确认</el-button>
          <el-button :type="editingFact ? 'primary' : 'default'" :loading="saving" :disabled="!canSave" @click="save">{{ editingFact ? '确认并保存' : '保存人工记录' }}</el-button>
        </div>
      </form>
    </details>
    <details v-if="props.workbench" class="workbench-settings"><summary>查看记录截至日期与来源说明</summary><label>核对截至日期<input type="date" v-model="asOf" aria-label="事实核对截至日期" @change="load" /></label><el-button :disabled="loading || saving" @click="load">刷新事实</el-button><p>只展示系统内已登记的状态；有冲突时保留两边依据，需核对后确认。</p></details>
    </details>
  </section>
</template>

<script setup>
import { computed, nextTick, reactive, ref, watchEffect } from 'vue'
import { getBusinessFacts, recordBusinessFact } from '../api/businessFacts'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useAccountStore } from '../stores/account'
import { handleError } from '../utils/errorHandler'
import { formatDateTime } from '../utils/format'
import { confirmProjectLabor } from '../api/projects'
import { factTaskCopy } from '../utils/workbenchPresentation'
import { useEnumsStore } from '../stores/enums'
import { today } from '../utils/date'

const emit = defineEmits(['state'])
const props = defineProps({ workbench: { type: Boolean, default: false } })
const enumsStore = useEnumsStore()
const editingFact = ref(null), editingAccount = ref('')
const decisionTitle = computed(() => {
  switch (editingFact.value?.fact_kind) {
    case 'usage': return '这件商品是否已被领用？'
    case 'reimbursement': return '这笔垫付款是否已报销？'
    case 'labor_engagement': return '这笔费用实际是什么用工方式？'
    default: return '这条记录的实际情况是什么？'
  }
})
const decisionEffect = computed(() => {
  switch (editingFact.value?.fact_kind) {
    case 'usage': return '只更新领用状态，不改库存数量。'
    case 'reimbursement': return '只保存报销状态，不登记付款。'
    case 'labor_engagement': return '保存用工性质，不自动结转，也不修改凭证。'
    default: return '只保存核实后的情况。'
  }
})
const store = useAccountStore()
const asOf = ref(today())
const selectedGroup = ref('all')
const confirmed = ref([]), unconfirmed = ref([]), conflicts = ref([]), total = ref(0)
const loading = ref(false), saving = ref(false), error = ref('')
const form = reactive({ subjectType: 'product', subjectId: null, factKind: 'usage', value: '在库',
  sourceType: 'user_statement', sourceDetail: '', confirmed: true })
const laborChoices = computed(() => {
  if (!enumsStore.loaded) return { options: [], error: false }
  try { return { options: enumsStore.domainOptions('labor_engagement_confirmed'), error: false } }
  catch { return { options: [], error: true } }
})
const valueOptions = computed(() => form.factKind === 'labor_engagement' ? laborChoices.value.options.map(option => option.value) : form.factKind === 'usage' ? ['在库', '已领用', '备用'] : ['未报销', '已报销'])
const pendingFacts = computed(() => [...conflicts.value, ...unconfirmed.value])
const statusSelect = ref(null)
const pendingFactKey = item => `${item.subject_type}:${item.subject_id}:${item.fact_kind}`
const firstPending = computed(() => {
  const item = pendingFacts.value[0]
  if (!item || loading.value || error.value) return null
  return { key: pendingFactKey(item), ...factTaskCopy(item) }
})
async function openPendingFact(key) {
  if (loading.value || error.value || saving.value) return
  const item = pendingFacts.value.find(row => pendingFactKey(row) === key)
  if (!item) return
  beginConfirmation(item)
  await nextTick()
  statusSelect.value?.focus()
}
defineExpose({ openPendingFact })

function beginConfirmation(item) {
  if (saving.value) return
  editingFact.value = item; editingAccount.value = store.currentAccountId
  Object.assign(form, { subjectType: item.subject_type, subjectId: item.subject_id, factKind: item.fact_kind, value: '', sourceType: 'user_statement', sourceDetail: '', confirmed: false })
  if (item.fact_kind === 'labor_engagement') enumsStore.fetchEnums(laborChoices.value.error)
}
function closeConfirmation() {
  editingFact.value = null; editingAccount.value = ''
  Object.assign(form, { subjectType: 'product', subjectId: null, factKind: 'usage', value: '在库', sourceType: 'user_statement', sourceDetail: '', confirmed: true })
}
const groups = computed(() => [
  { key: 'conflict', title: '待核对', hint: '人工记录与系统推导不一致；请核对原件后决定，不自动合并。', items: conflicts.value },
  { key: 'unconfirmed', title: '未确认', hint: '来源为口述或识别但尚未核对，不能当作已确认事实。', items: unconfirmed.value },
  { key: 'confirmed', title: '已确认', hint: '', items: confirmed.value },
])
const visibleGroups = computed(() => groups.value.filter(group => group.items.length && (selectedGroup.value === 'all' || selectedGroup.value === group.key)))
const canSave = computed(() => form.subjectId > 0 && form.sourceDetail.trim().length > 0 && valueOptions.value.includes(form.value) && (!editingFact.value || form.confirmed))
let sequence = 0

async function load() {
  const current = ++sequence
  if (editingFact.value && editingAccount.value !== store.currentAccountId) closeConfirmation()
  confirmed.value = []; unconfirmed.value = []; conflicts.value = []; total.value = 0; error.value = ''
  if (!store.currentAccountId) { loading.value = false; error.value = '请先选择账本'; return }
  loading.value = true
  try {
    const result = await getBusinessFacts(asOf.value)
    if (current !== sequence) return
    confirmed.value = result.confirmed || []
    unconfirmed.value = result.unconfirmed || []
    conflicts.value = result.conflicts || []
    total.value = result.total || 0
  } catch (e) {
    if (current === sequence) {
      handleError(e, { defaultMsg: '业务事实查询失败', feedback: 'silent' })
      error.value = '业务事实查询失败'
    }
  } finally { if (current === sequence) loading.value = false }
}

async function save() {
  if (editingFact.value && editingAccount.value !== store.currentAccountId) { closeConfirmation(); return }
  const account = store.currentAccountId, current = sequence
  saving.value = true
  try {
    if (editingFact.value && form.factKind === 'labor_engagement') {
      await confirmProjectLabor(form.subjectId, { labor_engagement: form.value, labor_evidence_source: form.sourceType, labor_evidence_detail: form.sourceDetail })
    } else await recordBusinessFact({ as_of: asOf.value, subject_type: form.subjectType, subject_id: form.subjectId,
      fact_kind: form.factKind, value: form.value, source_type: form.sourceType,
      source_detail: form.sourceDetail, confirmed: form.confirmed })
    if (account === store.currentAccountId && current === sequence) {
      if (editingFact.value) closeConfirmation()
      else form.sourceDetail = ''
      await load()
    }
  } catch (e) {
    if (account === store.currentAccountId && current === sequence) handleError(e, { defaultMsg: '保存业务事实失败' })
  } finally { saving.value = false }
}
useAccountAwareData(load)
watchEffect(() => emit('state', { loading: loading.value, error: !!error.value, count: pendingFacts.value.length, primary: firstPending.value }))
</script>

<style scoped>
.d-fact-box { background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 12px; padding: 24px; color: var(--text-primary); margin-bottom: 16px; }
.card-header, .fact-title { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
h2 { font-size: 16px; margin: 0; }
h3 { font-size: 14px; margin: 14px 0 6px; }
p { font-size: 14px; line-height: 1.8; margin: 8px 0; }
.fact-error { color: var(--danger); }
.fact-item { border-top: 1px solid var(--border-lighter); padding: 12px 0; overflow-wrap: anywhere; }
label { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 14px; margin: 8px 0; }
input, select { font: inherit; color: inherit; border: 1px solid var(--border-lighter); border-radius: 4px; padding: 6px; max-width: 100%; box-sizing: border-box; }
summary { cursor: pointer; padding: 8px 0; }
.card-header h2 { margin-right: auto; font-size: 18px; }
.section-description { color: var(--text-secondary); max-width: 75ch; margin: 14px 0 20px; }
.fact-group { margin-top: 24px; }
.fact-group h3 { font-size: 16px; }
.fact-group > p { color: var(--text-secondary); }
.fact-title strong { font-size: 15px; font-weight: 500; }
.fact-item p { max-width: 75ch; }
input, select { background: var(--bg-card); }
.fact-form-box { border-top: 1px solid var(--border-light); margin-top: 20px; padding-top: 8px; }
.fact-form { padding: 16px; border-radius: 8px; background: var(--bg-hover); }
@media (max-width: 600px) { .d-fact-box { padding: 18px 14px; } .card-header h2 { width: 100%; } }
.section-help { color: var(--text-secondary); font-size: 13px; margin-top: 8px; }
.status-filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0; }
.status-filters button { font: inherit; font-size: 14px; color: var(--text-regular); background: var(--bg-card); border: 1px solid var(--border-light); border-radius: 8px; padding: 8px 12px; cursor: pointer; }
.status-filters button[aria-pressed="true"] { background: var(--primary-light); color: var(--primary-dark); border-color: var(--primary); font-weight: 600; }
.status-filters button:hover { border-color: var(--primary); }
.fact-title { display: grid; grid-template-columns: minmax(0, 1fr) 110px minmax(90px, 160px); gap: 16px; }
.fact-title strong { font-size: 15px; font-weight: 500; }
.fact-kind { font-size: 14px; color: var(--text-secondary); }
.fact-title .fact-value { text-align: right; }
.fact-item { padding: 14px 0; }
.fact-evidence { font-size: 14px; color: var(--text-secondary); }
.fact-evidence summary { width: fit-content; padding: 6px 0 0; }
.fact-evidence[open] { margin-top: 10px; padding: 8px 16px; background: var(--bg-hover); border-radius: 8px; }
.fact-group { margin-top: 18px; }
.fact-group h3 { font-size: 14px; color: var(--text-secondary); margin-bottom: 8px; }
@media (max-width: 600px) { .fact-title { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 12px; } .fact-kind { grid-column: 1; grid-row: 2; } .fact-value { grid-column: 2; grid-row: 1 / 3; } }
.fact-conclusion { font-size: 18px; margin: 18px 0 8px; }
.fact-conclusion span { font-size: 13px; color: var(--text-secondary); }
.fact-options { font-size: 13px; color: var(--text-secondary); }
.fact-options summary { width: fit-content; padding: 4px 0; }
.fact-group > summary { font-size: 14px; font-weight: 500; color: var(--text-secondary); padding: 10px 0; }
.fact-group[open]:has(.fact-error) > summary { color: var(--text-primary); font-weight: 600; }
.fact-title .fact-value { font-weight: 500; }
.section-help { margin-top: 4px; }
.workbench-facts { border: 0; border-radius: 0; padding: 0; margin: 0; background: transparent; }
.business-task { display: flex; justify-content: space-between; align-items: center; gap: 24px; padding: 18px 0; border-bottom: 1px solid var(--border-light); }
.business-label { font-size: 13px; color: var(--text-secondary); }
.business-task h3 { margin: 4px 0; font-size: 16px; font-weight: 600; }
.business-task p { margin: 4px 0 0; font-size: 14px; color: var(--text-secondary); }
.confirmed-records, .workbench-settings { color: var(--text-secondary); font-size: 13px; margin-top: 10px; }
.confirmed-records article { padding: 12px 0; border-bottom: 1px solid var(--border-light); overflow-wrap: anywhere; }
.workbench-facts .fact-form-box { font-size: 13px; color: var(--text-secondary); margin-top: 10px; padding: 0; border: 0; }
@media(max-width:600px) { .workbench-facts { padding: 0; } .business-task { align-items: flex-start; flex-direction: column; gap: 12px; } }
.workbench-more { color: var(--text-secondary); font-size: 13px; margin-top: 10px; }
.workbench-more > summary { padding: 6px 0; }
.workbench-facts .fact-form-editing {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: var(--spacing-3) var(--spacing-4);
  max-inline-size: 740px;
  padding: var(--spacing-4);
  border: 1px solid var(--border-light);
  color: var(--text-primary);
  background: var(--bg-card);
}
.fact-form-editing :is(.fact-record, .fact-record-evidence, .fact-source-entry, .fact-confirm-choice, .fact-effect, .fact-form-actions) {
  grid-column: 1 / -1;
  min-inline-size: 0;
}
.fact-record h3 { color: var(--text-primary); font-size: 19px; line-height: 1.4; margin: 0 0 var(--spacing-3); }
.fact-record dl { margin: 0; }
.fact-record dl div {
  display: grid;
  grid-template-columns: minmax(80px, max-content) minmax(0, 1fr);
  gap: var(--spacing-2);
  padding-block: 5px;
  border-block-start: 1px solid var(--border-lighter);
  font-size: 15px;
  line-height: 1.5;
}
.fact-record dt { color: var(--text-secondary); }
.fact-record dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.fact-record-evidence { overflow-wrap: anywhere; color: var(--text-secondary); }
.fact-record-evidence p { margin-block: 4px; }
.fact-form-editing label:not(.fact-confirm-choice) { flex-direction: column; align-items: stretch; margin: 0; font-weight: 600; }
.fact-form-editing label:not(.fact-confirm-choice) :is(input, select) { inline-size: 100%; min-block-size: 36px; font-weight: 400; }
.fact-form-editing .fact-confirm-choice { margin: 0; flex-wrap: nowrap; align-items: baseline; }
.fact-form-editing .fact-confirm-choice input { flex: 0 0 auto; }
.fact-effect {
  padding: var(--spacing-2) var(--spacing-3);
  background: var(--primary-light);
  border-inline-start: 3px solid var(--primary);
  border-radius: var(--radius-sm);
}
.fact-effect p { margin: 0; line-height: 1.6; }
.fact-effect p + p { margin-block-start: 4px; }
.fact-form-editing .fact-form-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: var(--spacing-2); }
.fact-form-editing .fact-form-actions .el-button { margin: 0; min-block-size: 36px; }
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .workbench-facts .fact-form-editing { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
