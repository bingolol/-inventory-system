<template>
  <div class="warning-workbench" data-testid="report-warning-workbench">
    <div class="wb-head">
      <div>
        <strong>警告工作台</strong>
        <span class="wb-help">页面允许继续不等于数据正确；导入后分类一律“待确认”，必须由你记录决定后才生效。</span>
      </div>
      <el-button type="primary" :disabled="!report" @click="openImport">导入税务网页警告</el-button>
    </div>

    <div class="filter-bar wb-filters">
      <el-select v-model="statusFilter" aria-label="警告状态" class="wb-status-select">
        <el-option label="全部状态" value="" />
        <el-option v-for="(label, key) in STATUS_LABELS" :key="key" :label="label" :value="key" />
      </el-select>
      <el-select v-model="categoryFilter" aria-label="警告分类" class="wb-category-select">
        <el-option label="全部分类" value="" />
        <el-option label="待确认" value="pending_confirm" />
        <el-option label="必须修正" value="must_fix" />
        <el-option label="需核实" value="verify" />
        <el-option label="可解释后继续" value="explainable" />
      </el-select>
      <el-input v-model="keyword" placeholder="搜索项目、行次或原文" clearable class="wb-keyword" />
      <span class="wb-count">共 {{ filteredWarnings.length }} 条</span>
    </div>

    <el-empty v-if="!warnings.length" description="当前属期还没有导入警告" />
    <el-table v-else :data="filteredWarnings" border size="small" empty-text="没有符合筛选条件的警告">
      <el-table-column label="状态" min-width="90" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="STATUS_TYPES[row.status] || 'info'">
            {{ STATUS_LABELS[row.status] || row.status }}
          </span>
        </template>
      </el-table-column>
      <el-table-column label="分类" min-width="170" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="CATEGORY_TYPES[row.category] || 'info'">
            {{ CATEGORY_LABELS[row.category] || row.category }}
          </span>
          <el-tooltip v-if="suggestionLabel(row)" :content="row.suggestion_reason || '系统建议，需你确认'">
            <span class="status-badge warning wb-suggestion">{{ suggestionLabel(row) }}</span>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column label="定位" min-width="190">
        <template #default="{ row }">
          <div>{{ row.row_code }} · {{ row.field_label || row.row_code }}</div>
          <small class="wb-muted">
            <template v-if="row.check_code">
              <span :title="row.check_code">{{ checkLabel(row.check_code) }}</span> ·
            </template>
            {{ COLUMN_LABELS[row.column_code] || row.column_code }} · {{ row.unit }} ·
            {{ row.period_start }} 至 {{ row.period_end }}
          </small>
        </template>
      </el-table-column>
      <el-table-column label="页面值 / 期望值" min-width="180" align="right">
        <template #default="{ row }">
          <div class="money">{{ displayAmount(row.current_value) }}</div>
          <small class="wb-muted">期望 {{ displayAmount(row.expected_value) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="原文" min-width="220" show-overflow-tooltip>
        <template #default="{ row }">{{ row.source_text || '—' }}</template>
      </el-table-column>
      <el-table-column label="来源" min-width="150">
        <template #default="{ row }">
          <div>{{ SOURCE_LABELS[row.source] || row.source }}</div>
          <a v-if="row.source_url" :href="row.source_url" target="_blank" rel="noopener">查看来源</a>
          <small v-if="row.source_date" class="wb-muted">{{ row.source_date }}</small>
        </template>
      </el-table-column>
      <el-table-column label="最近决定" min-width="160" show-overflow-tooltip>
        <template #default="{ row }">
          <template v-if="row.decision">
            {{ DECISION_LABELS[row.decision.decision] || row.decision.decision }}
            <span class="wb-muted">#{{ row.decision_revision }}</span>
            <div class="wb-muted">{{ row.decision.reason }}</div>
          </template>
          <span v-else>—</span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="210" fixed="right">
        <template #default="{ row }">
          <el-button link type="primary" size="small" @click="openDecision(row)">记录决定</el-button>
          <el-button link type="primary" size="small" @click="openDraft(row)">生成说明</el-button>
          <el-button link size="small" @click="$emit('open-trace', traceParams(row), null)">下钻</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="importVisible" title="导入税务网页警告" width="1000px" destroy-on-close>
      <FlowGuidance data-testid="warning-import-next" :title="translated ? '核对识别结果后才确认导入' : '先粘贴原警告并解析'">
        识别不到的字段保留缺口；导入的是待办警告，不提交税务，也不写报表数字。
      </FlowGuidance>
      <p class="wb-help">粘贴税务网页的校验提示。系统按项目名和数字列解析；识别不了的行会单独列出，不猜行次、不自动判定分类。</p>
      <el-form label-position="top">
        <div class="wb-form-row">
          <el-form-item label="来源">
            <el-select v-model="importForm.source" class="wb-source-select">
              <el-option v-for="(label, key) in SOURCE_LABELS" :key="key" :label="label" :value="key" />
            </el-select>
          </el-form-item>
          <el-form-item label="查阅日期">
            <el-date-picker v-model="importForm.source_date" type="date" value-format="YYYY-MM-DD"
              placeholder="外部页面查阅日期" />
          </el-form-item>
          <el-form-item label="单位">
            <el-select v-model="importForm.unit" class="wb-unit-select">
              <el-option label="元" value="元" />
              <el-option label="万元" value="万元" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="来源链接（可选，保存为证据）">
          <el-input v-model="importForm.source_url" maxlength="1000" placeholder="税务网页地址" />
        </el-form-item>
        <el-form-item label="粘贴原文">
          <el-input v-model="importForm.raw_text" type="textarea" :rows="8" maxlength="20000"
            placeholder="示例：&#10;项目&#9;本年累计&#9;本期&#9;上期累计&#9;结果&#10;营业收入&#9;34011.03&#9;2123.89&#9;7128.72&#9;不相等" />
        </el-form-item>
      </el-form>
      <div class="wb-actions">
        <el-button type="primary" :loading="translating" :disabled="!canParseImport"
          @click="parseImport">解析预览</el-button>
        <span v-if="translated" class="wb-help">
          识别 {{ translated.summary.matched }} 条，未识别 {{ translated.summary.unmatched }} 条
        </span>
      </div>
      <el-alert v-if="importError" :title="importError" type="error" :closable="false" class="wb-alert" />

      <div v-if="translated" class="wb-preview">
        <el-table :data="editItems" border size="small" empty-text="没有可导入的警告">
          <el-table-column label="报表行次" min-width="250">
            <template #default="{ row }">
              <el-select v-model="row.row_code" filterable placeholder="选择报表行"
                @change="applyRowOption(row)">
                <el-option v-for="option in rowOptions" :key="option.value"
                  :label="option.label" :value="option.value" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="列名" min-width="130">
            <template #default="{ row }">
              <el-select v-model="row.column_code">
                <el-option v-for="column in COLUMN_OPTIONS" :key="column.value"
                  :label="column.label" :value="column.value" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="当前值" min-width="120">
            <template #default="{ row }">
              <el-input v-model="row.current_value" inputmode="decimal" placeholder="未知留空" />
            </template>
          </el-table-column>
          <el-table-column label="期望值" min-width="120">
            <template #default="{ row }">
              <el-input v-model="row.expected_value" inputmode="decimal" placeholder="未知留空" />
            </template>
          </el-table-column>
          <el-table-column label="单位" min-width="90">
            <template #default="{ row }">
              <el-select v-model="row.unit">
                <el-option label="元" value="元" />
                <el-option label="万元" value="万元" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="原文" min-width="200">
            <template #default="{ row }"><el-input v-model="row.source_text" /></template>
          </el-table-column>
          <el-table-column label="建议" min-width="120" align="center">
            <template #default="{ row }">
              <span class="status-badge warning">
                {{ DECISION_LABELS[row.suggested_category] || '需核实' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="70">
            <template #default="{ $index }">
              <el-button link type="danger" @click="removeItem($index)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="translated.unmatched.length" class="wb-unmatched">
          <strong>以下行未识别，请核对后手工添加：</strong>
          <ul>
            <li v-for="line in translated.unmatched" :key="line.index">
              {{ line.raw }}（{{ line.reason }}）
            </li>
          </ul>
        </div>
        <el-button size="small" @click="addBlankItem">手工添加一条</el-button>
      </div>

      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" :disabled="!canConfirmImport"
          @click="confirmImport">确认导入</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="decisionVisible" title="记录警告处理决定" width="620px" destroy-on-close>
      <FlowGuidance data-testid="warning-decision-next" title="先核来源差异，再记录决定" check>
        选择决定后写清原因；即使保存也不修改本期金额。缺依据不要为了通过预检直接豁免。
      </FlowGuidance>
      <p v-if="decisionWarning" class="wb-warning-summary">
        {{ decisionWarning.row_code }} · {{ decisionWarning.field_label }}
        <small>{{ COLUMN_LABELS[decisionWarning.column_code] || decisionWarning.column_code }} ·
          {{ decisionWarning.unit }}</small>
      </p>
      <el-form label-position="top">
        <el-form-item label="处理决定">
          <el-radio-group v-model="decisionForm.decision">
            <el-radio-button v-for="(label, value) in DECISION_LABELS" :key="value" :value="value">
              {{ label }}
            </el-radio-button>
          </el-radio-group>
        </el-form-item>        <el-form-item label="原因（必填）">
          <el-input v-model="decisionForm.reason" type="textarea" :rows="3" maxlength="2000"
            show-word-limit placeholder="说明核对结果、依据或为什么暂不修改" />
        </el-form-item>
        <el-form-item label="证据说明（可选）">
          <el-input v-model="decisionForm.evidence_note" maxlength="2000"
            placeholder="例如：外部页面截图、用户口述、凭证编号" />
        </el-form-item>
        <el-form-item label="规则编号（可选，逗号分隔）">
          <el-input v-model="decisionForm.rule_ids" placeholder="规则待补充时留空" />
        </el-form-item>
      </el-form>
      <p class="wb-help">
        决定只记录处理意见，不修改本期发生额、不提交税务。当前期望版本：
        {{ decisionWarning?.decision_revision || 0 }}。
      </p>
      <template #footer>
        <el-button @click="decisionVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingDecision" :disabled="!decisionForm.decision || !decisionForm.reason.trim()"
          @click="submitDecision">保存决定</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="draftVisible" title="生成说明草稿" width="760px" destroy-on-close>
      <FlowGuidance title="先审阅并修改说明，再保存为草稿">
        生成和复制都不表示已提交；保存后进「说明草稿」复核和确认。
      </FlowGuidance>
      <el-form label-position="top">
        <el-form-item label="标题">
          <el-input v-model="draftForm.title" maxlength="200" show-word-limit />
        </el-form-item>
        <el-form-item label="说明正文（可编辑；复制使用纯文本）">
          <el-input v-model="draftForm.body_plain" type="textarea" :rows="15" maxlength="20000" />
        </el-form-item>
      </el-form>
      <p class="wb-help">
        保存后状态是草稿；确认后不可修改，只能新增修订。说明草稿不改账，也不代表税务页面已接受。
      </p>
      <template #footer>
        <el-button @click="copyDraft">复制正文</el-button>
        <el-button @click="draftVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingDraft"
          :disabled="!canSaveDraft" @click="saveDraft">
          保存草稿
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { computed, reactive, ref, shallowRef, watch, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import {
  createReportExplanation, decideReportWarning,
  importReportWarnings, previewReportExplanation, translateReportWarnings,
} from '../api/reportFill'
import { handleError } from '../utils/errorHandler'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, DecodeError } from '../composables/readResource'
import { createLedgerScope } from '../utils/ledgerScope'
import {
  CATEGORY_LABELS, CATEGORY_TYPES, COLUMN_LABELS, COLUMN_OPTIONS, DECISION_LABELS,
  SOURCE_LABELS, STATUS_LABELS, STATUS_TYPES, buildRowOptions, checkLabel, copyText,
  decisionPayload, displayAmount, plainToMarkdown, suggestionLabel, warningImportPayload,
} from '../utils/reportFill'

const props = defineProps({
  warnings: { type: Array, default: () => [] },
  report: { type: Object, default: null },
  anchorKey: { type: String, default: '' },
})
const emit = defineEmits(['changed', 'open-trace'])

const statusFilter = ref('')
const categoryFilter = ref('')
const keyword = ref('')

const importVisible = ref(false)
const translating = ref(false)
const importing = ref(false)
const translated = ref(null)
const editItems = ref([])
const importError = ref('')
const importForm = reactive({
  source: 'external_tax_page', source_url: '', source_date: '', unit: '元', raw_text: '',
})
const authority = createLedgerScope()
let alive = true, activeParse = null
const parsedBinding = shallowRef(null)
function importInput() {
  return {
    report_type: props.report?.report_type,
    period_start: props.report?.period_start,
    period_end: props.report?.period_end,
    anchor_key: props.anchorKey,
    source: importForm.source,
    source_url: importForm.source_url,
    source_date: importForm.source_date,
    unit: importForm.unit,
    raw_text: importForm.raw_text,
  }
}
const targetKey = () => JSON.stringify([props.report?.report_type, props.report?.period_start,
  props.report?.period_end, props.anchorKey, props.report?.prepared_fingerprint])
const importKey = () => JSON.stringify([targetKey(), importInput()])
const currentImport = binding => alive && binding && importVisible.value &&
  authority.same(binding.scope) && props.report === binding.report && importKey() === binding.key
const translation = httpReadResource({
  // Translation is read-only; the captured input (not a later form) goes to
  // the exact authorized ledger and report.
  request: scope => translateReportWarnings(activeParse.input, scope),
  key: importKey,
  decode: raw => {
    const result=decodeFields(raw,{items:'array',unmatched:'array',summary:'object'},{label:'警告解析'})
    const summary=decodeFields(result.summary,{matched:'number',unmatched:'number'},{label:'警告解析汇总'})
    if (summary.matched !== result.items.length || summary.unmatched !== result.unmatched.length) {
      throw new DecodeError('警告解析的行数和汇总不一致，请重新解析')
    }
    return result
  },
  label: '警告解析',
})
function invalidateImportPreview() {
  activeParse=null
  translation.invalidate()
  parsedBinding.value=null
  translated.value=null
  editItems.value=[]
  translating.value=false
  importError.value=''
}
// Any changed raw evidence, source, report snapshot or ledger invalidates the
// accepted preview immediately. Editing individual reviewed rows is not a
// change to the input evidence and may still be confirmed.
watch([importVisible,()=>props.report,importKey,authority.key],invalidateImportPreview,{flush:'sync'})
onBeforeUnmount(()=>{alive=false;invalidateImportPreview()})
const canParseImport = computed(()=> importVisible.value && !!props.report &&
  authority.capture().verified && !!importForm.raw_text?.trim() && !translating.value && !importing.value)
const canConfirmImport = computed(()=> !!currentImport(parsedBinding.value) &&
  authority.capture().writable && !translating.value && !importing.value && editItems.value.length>0)

const decisionVisible = ref(false)
const decisionWarning = ref(null)
const savingDecision = ref(false)
const decisionForm = reactive({ decision: '', reason: '', evidence_note: '', rule_ids: '' })

const draftVisible = ref(false)
const draftWarning = ref(null)
const draftPreview = ref(null)
const draftOriginalPlain = ref('')
const savingDraft = ref(false)
const draftForm = reactive({ title: '', body_plain: '' })
const draftBinding = shallowRef(null)
let requestingDraft = null
const currentDraft = binding => alive && !!binding && binding === requestingDraft &&
  authority.same(binding.scope) && binding.target === targetKey() &&
  binding.report === props.report && binding.warnings === props.warnings &&
  props.warnings.some(row=>row.id===binding.warningId && row.fingerprint===binding.warningFingerprint)
const canSaveDraft = computed(()=> draftVisible.value && currentDraft(draftBinding.value) &&
  draftBinding.value.scope.writable && !!draftPreview.value && !savingDraft.value &&
  !!draftForm.title.trim() && !!draftForm.body_plain.trim())
function invalidateDraft() {
  requestingDraft=null
  draftBinding.value=null
  draftWarning.value=null
  draftPreview.value=null
  draftOriginalPlain.value=''
  draftForm.title=''
  draftForm.body_plain=''
  draftVisible.value=false
}
watch([authority.key,targetKey,()=>props.report,()=>props.warnings],invalidateDraft,{flush:'sync'})
watch(draftVisible, visible=>{if(!visible)invalidateDraft()},{flush:'sync'})


const rowOptions = computed(() => buildRowOptions(props.report))
const filteredWarnings = computed(() => (props.warnings || []).filter(warning => {
  if (statusFilter.value && warning.status !== statusFilter.value) return false
  if (categoryFilter.value && warning.category !== categoryFilter.value) return false
  const term = keyword.value.trim()
  if (term && !`${warning.field_label} ${warning.row_code} ${warning.source_text} ${warning.source_url}`
    .includes(term)) return false
  return true
}))

function traceParams(warning) {
  return {
    statement: warning.row_code.startsWith('IS-') ? 'income_statement'
      : warning.row_code.startsWith('CF-') ? 'cash_flow_statement' : 'balance_sheet',
    line: warning.row_code,
    column: warning.column_code,
    version_id: warning.version_id,
    anchor_key: warning.anchor_key,
    warning_id: warning.id,
  }
}

function openImport() {
  invalidateImportPreview()
  Object.assign(importForm, {
    source: 'external_tax_page', source_url: '', source_date: '', unit: '元', raw_text: '',
  })
  importVisible.value = true
}

async function parseImport() {
  if (!canParseImport.value) return
  invalidateImportPreview()
  const binding = {scope:authority.capture(), report:props.report,
    target:targetKey(), key:importKey(), input:importInput()}
  activeParse=binding
  translating.value = true
  try {
    const accepted=await translation.reload()
    if (activeParse !== binding || !currentImport(binding)) return
    if (!accepted) {
      importError.value=translation.errorMessage.value || '解析警告失败，请检查粘贴内容'
      return
    }
    translated.value=translation.data.value
    editItems.value=translated.value.items.map(item => ({ ...item }))
    parsedBinding.value=binding
  } finally {
    if (activeParse === binding) {
      activeParse=null
      translating.value=false
    }
  }
}

function applyRowOption(item) {
  const option = rowOptions.value.find(entry => entry.value === item.row_code)
  if (option) item.field_label = option.name
}

function addBlankItem() {
  if (!currentImport(parsedBinding.value) || importing.value) return
  editItems.value.push({
    row_code: '', column_code: 'period_amount', field_label: '',
    current_value: '', expected_value: '', unit: importForm.unit, source_text: '',
    suggested_category: 'verify',
  })
}

function removeItem(index) {
  editItems.value.splice(index, 1)
}

async function confirmImport() {
  if (!canConfirmImport.value) return
  const binding=parsedBinding.value
  const payload = warningImportPayload(editItems.value, binding.input)
  importing.value = true
  importError.value = ''
  try {
    const result = await importReportWarnings(payload,binding.scope.api)
    if (!currentImport(binding) || parsedBinding.value !== binding) {
      // The original request may already have committed. Never mark a new
      // source/period as imported or close its dialogue from this response.
      if (alive && authority.same(binding.scope)) {
        if (targetKey() === binding.target && (result.created?.length || result.duplicates?.length)) emit('changed')
        ElMessage.warning('原次导入结果请在原属期核对；当前内容须重新解析，不要重复导入。')
      }
      return
    }
    const parts = [`新建 ${result.created.length} 条`, `重复 ${result.duplicates.length} 条`]
    if (result.invalid.length) parts.push(`未导入 ${result.invalid.length} 条`)
    if (result.invalid.length) {
      importError.value = result.invalid
        .map(item => `第${item.index + 1}条：${item.reason}`).join('；')
      if (result.created.length || result.duplicates.length) {
        importVisible.value = false
        emit('changed')
        ElMessage.warning(`${parts.join('，')}；请修正未导入的行后重新导入`)
      }
      return
    }
    ElMessage.success(parts.join('，'))
    importVisible.value = false
    emit('changed')
  } catch (error) {
    if (currentImport(binding) && parsedBinding.value === binding)
      importError.value = handleError(error, { defaultMsg: '导入警告失败' }).message
    else if (alive && authority.same(binding.scope))
      ElMessage.warning('原次导入结果待核，请回原属期确认，不要重复导入。')
  } finally {
    if (alive) importing.value = false
  }
}

function openDecision(warning) {
  decisionWarning.value = warning
  const previous = warning.decision || {}
  decisionForm.decision = ['must_fix', 'verify', 'explainable', 'resolve', 'waive']
    .includes(previous.decision) ? previous.decision : 'verify'
  decisionForm.reason = previous.reason || ''
  decisionForm.rule_ids = (previous.rule_ids || []).join(', ')
  decisionForm.evidence_note = ''
  decisionVisible.value = true
}

async function submitDecision() {
  if (!decisionWarning.value || !decisionForm.decision || !decisionForm.reason.trim()) return
  savingDecision.value = true
  try {
    await decideReportWarning(decisionWarning.value.id,
      decisionPayload(decisionWarning.value, decisionForm))
    ElMessage.success('决定已记录；分类以你确认的为准，未改账务')
    decisionVisible.value = false
    emit('changed')
  } catch (error) {
    const info = handleError(error, { defaultMsg: '保存警告决定失败' })
    if (info.code === 'TODO_STALE') emit('changed')
  } finally {
    savingDecision.value = false
  }
}

async function openDraft(warning) {
  if(savingDraft.value)return
  invalidateDraft()
  const scope=authority.capture()
  if(!scope.verified || !props.warnings.some(row=>row.id===warning.id))return
  const binding={scope,target:targetKey(),report:props.report,warnings:props.warnings,warningId:warning.id,warningFingerprint:warning.fingerprint}
  requestingDraft=binding
  draftWarning.value=warning
  try {
    const raw = await previewReportExplanation({ warning_id: binding.warningId },scope.api)
    if(!currentDraft(binding))return
    const preview=decodeFields(raw,{title:'string',body_plain:'string',body_markdown:'string',
      target_key:'string',rule_ids:'array',source_refs:'array'},{label:'说明草稿预览'})
    draftBinding.value=binding
    draftPreview.value=preview
    draftOriginalPlain.value=preview.body_plain
    draftForm.title=preview.title
    draftForm.body_plain=preview.body_plain
    draftVisible.value=true
  } catch (error) {
    if(currentDraft(binding))handleError(error, { defaultMsg: '生成说明草稿失败' })
  }
}

async function saveDraft() {
  if(!canSaveDraft.value)return
  const binding=draftBinding.value
  savingDraft.value = true
  try {
    await createReportExplanation({
      target_key: draftPreview.value.target_key,
      title: draftForm.title,
      body_markdown: draftForm.body_plain === draftOriginalPlain.value
        ? draftPreview.value.body_markdown : plainToMarkdown(draftForm.body_plain),
      body_plain: draftForm.body_plain,
      warning_id: binding.warningId,
      rule_ids: draftPreview.value.rule_ids,
      source_refs: draftPreview.value.source_refs,
    },binding.scope.api)
    if(!currentDraft(binding))return
    ElMessage.success('说明草稿已保存（未确认）；请到“说明草稿”页确认')
    draftVisible.value = false
    emit('changed')
  } catch (error) {
    if(currentDraft(binding))handleError(error, { defaultMsg: '保存说明草稿失败' })
  } finally {
    savingDraft.value = false
  }
}

async function copyDraft() {
  if(!draftVisible.value || !currentDraft(draftBinding.value))return
  const binding=draftBinding.value
  try {
    await copyText(draftForm.body_plain)
    if(currentDraft(binding))ElMessage.success('已复制说明正文')
  } catch (error) {
    if(currentDraft(binding))handleError(error, { defaultMsg: '复制失败' })
  }
}
</script>

<style scoped>
.warning-workbench { padding: 4px 0; }
.wb-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 12px; }
.wb-help { color: var(--text-placeholder); font-size: 12px; line-height: 1.6; margin-left: 8px; }
.wb-filters { margin: 8px 0 12px; }
.wb-status-select { width: 130px; }
.wb-category-select { width: 140px; }
.wb-keyword { width: 220px; }
.wb-source-select { width: 150px; }
.wb-unit-select { width: 100px; }
.wb-count { color: var(--text-placeholder); font-size: 12px; margin-left: auto; }
.wb-muted { color: var(--text-placeholder); font-size: 12px; }
.wb-suggestion { margin-left: 4px; }
.wb-form-row { display: flex; flex-wrap: wrap; gap: 12px; }
.wb-actions { display: flex; gap: 12px; align-items: center; margin: 8px 0; }
.wb-alert { margin: 8px 0; }
.wb-preview { margin-top: 12px; }
.wb-unmatched { margin: 10px 0; padding: 8px 12px; border-radius: 6px; background: var(--el-color-danger-light-9); }
.wb-unmatched ul { margin: 6px 0 0; padding-left: 20px; }
.wb-warning-summary { margin: 0 0 12px; font-weight: 600; }
.wb-warning-summary small { color: var(--text-placeholder); font-weight: 400; }
</style>
