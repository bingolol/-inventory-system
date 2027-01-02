<template>
  <el-dialog v-model="visible" title="期间资格资料（小型微利）" :width="desktopVisuals ? 'min(1180px, calc(100vw - 48px))' : '980px'" top="4vh" @open="onOpen">
    <FlowGuidance title="先选事实所属期和表单口径，再核对应原件" check>
      年度与季度事实分别记录；不拿账本设置中的当前参考值补历史数据。
    </FlowGuidance>
    <p class="qual-intro">按所属期登记小型微利资格资料（申报表原值），资格判定按「所属期 + 口径」取数；
    这里的人数/资产是期间事实，与账本设置里的参考值互不替代。缺项保持待核，系统不用 0 顶替。</p>

    <!-- 当前适用资格状态：调共用取数入口，前端不再自己判 -->
    <div class="qual-status" v-loading="statusLoading">
      <template v-if="assessment">
        <div class="qual-status-head">
          <span class="qual-status-label">当前适用资格（{{ assessment.ref_date }}）</span>
          <el-tag :type="statusTagType" effect="dark">{{ statusLabel }}</el-tag>
          <el-tag v-if="assessment.caliber" type="info">{{ caliberLabel(assessment.caliber) }}口径</el-tag>
        </div>
        <el-alert v-if="assessment.reject_reason" :title="assessment.reject_reason" type="error" :closable="false" show-icon class="qual-alert" />
        <el-alert v-for="(note, i) in assessment.conflict_notes" :key="'c' + i" :title="note" type="warning" :closable="false" show-icon class="qual-alert" />
        <el-alert v-if="assessment.missing_fields.length" :title="`待核字段：${assessment.missing_fields.join('、')}`" type="warning" :closable="false" show-icon class="qual-alert" />
        <div class="qual-status-grid">
          <div><span class="k">从业人数</span><span class="v">{{ assessment.employee_count ?? '待核' }}</span></div>
          <div><span class="k">资产总额（元）</span><span class="v">{{ assessment.total_assets ?? '待核' }}</span></div>
          <div><span class="k">行业</span><span class="v">{{ industryText(assessment.industry_restricted) }}</span></div>
          <div><span class="k">原表已申报小微</span><span class="v">{{ declaredText(assessment.small_micro_declared) }}</span></div>
        </div>
        <div class="qual-sources" v-if="assessment.sources.length">
          <span class="k">依据</span>
          <span class="v">{{ assessment.sources.map(s => `${periodText(s)}（${s.source_file || '未填来源'}${s.source_location ? ' ' + s.source_location : ''}）`).join('；') }}</span>
        </div>
      </template>
      <el-alert v-else-if="assessmentResource.status.value === 'error'"
                title="资格状态读取失败，当前适用资格待核" type="error" :closable="false" show-icon />
      <span v-else>当前适用资格待核</span>
    </div>

    <div class="qual-actions">
      <el-button type="primary" size="small" @click="openCreate">新增事实行</el-button>
      <el-button size="small" @click="loadAll">刷新</el-button>
    </div>

    <el-table v-loading="loading" :data="rows" stripe size="small" aria-label="所属期资格事实行">
      <template #empty>
        <!-- 读取失败不得显示「还没有期间资格资料」 -->
        <el-empty v-if="factsResource.status.value === 'error'" data-testid="qualification-error"
                  description="期间资格资料读取失败，不能当作没有登记" :image-size="60">
          <el-button size="small" @click="loadAll">重新加载</el-button>
        </el-empty>
        <el-empty v-else-if="factsResource.status.value === 'loading'" description="取数中…" :image-size="60" />
        <el-empty v-else description="还没有期间资格资料。可按年度表/季度预缴表逐期登记。" :image-size="60" />
      </template>
      <el-table-column label="所属期" min-width="96"><template #default="{ row }">{{ periodText(row) }}</template></el-table-column>
      <el-table-column label="口径" min-width="92"><template #default="{ row }">{{ caliberLabel(row.caliber) }}</template></el-table-column>
      <el-table-column label="人数" min-width="64" align="right"><template #default="{ row }">{{ row.employee_count ?? '待核' }}</template></el-table-column>
      <el-table-column label="资产（元）" min-width="96" align="right"><template #default="{ row }">{{ row.total_assets_yuan ?? '待核' }}</template></el-table-column>
      <el-table-column label="原表表述" min-width="92"><template #default="{ row }">{{ row.asset_input_text || '—' }}</template></el-table-column>
      <el-table-column label="行业" min-width="88"><template #default="{ row }">{{ industryText(row.industry_restricted) }}</template></el-table-column>
      <el-table-column label="小微勾选" min-width="80"><template #default="{ row }">{{ declaredText(row.small_micro_declared) }}</template></el-table-column>
      <el-table-column label="来源" min-width="170"><template #default="{ row }">{{ row.source_file || '未填' }}{{ row.source_location ? `（${row.source_location}）` : '' }}</template></el-table-column>
      <el-table-column label="核实状态" min-width="92" align="center">
        <template #default="{ row }"><el-tag size="small" :type="verifyTagType(row.verify_status)">{{ verifyLabel(row.verify_status) }}</el-tag></template>
      </el-table-column>
      <el-table-column label="备注" min-width="120" show-overflow-tooltip><template #default="{ row }">{{ row.verify_note || '—' }}</template></el-table-column>
      <el-table-column label="操作" width="100" align="center">
        <template #default="{ row }">
          <el-button link type="primary" size="small" @click="openEdit(row)">编辑</el-button>
          <el-button link type="danger" size="small" @click="remove(row)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- 新增/编辑表单 -->
    <el-dialog v-model="formVisible" :title="form.fact_id ? '编辑资格事实行' : '新增资格事实行'" width="640px" append-to-body>
      <FlowGuidance data-testid="qualification-fact-next" title="从原表抄这期实际数值和单位" check>
        人数、资产金额或单位不明确时保持待核；不要用零代替缺项，来源位置按原件填写。
      </FlowGuidance>
      <el-form label-width="108px">
        <el-form-item label="口径" required>
          <el-radio-group v-model="form.caliber">
            <el-radio v-for="option in caliberOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="年度" required>
          <el-input-number v-model="form.year" :min="1990" :max="2999" :step="1" controls-position="right" />
        </el-form-item>
        <el-form-item label="季度" v-if="form.caliber === 'prepayment'" required>
          <el-select v-model="form.quarter" style="width: 120px">
            <el-option v-for="q in [1, 2, 3, 4]" :key="q" :label="`Q${q}`" :value="q" />
          </el-select>
        </el-form-item>
        <el-form-item label="从业人数">
          <el-input-number v-model="form.employee_count" :min="0" :step="1" controls-position="right" placeholder="人（含劳务派遣），未填保持待核" />
        </el-form-item>
        <el-form-item label="资产总额">
          <div class="asset-pair">
            <el-input v-model="form.asset_input_value" placeholder="按原表数值，如 0.18" style="width: 180px" />
            <el-select v-model="form.asset_input_unit" placeholder="单位" style="width: 96px">
              <el-option v-for="u in unitOptions" :key="u" :label="u" :value="u" />
            </el-select>
            <span class="asset-hint">值与单位必须同时填写；万元自动换算成元，原表述原样保留</span>
          </div>
        </el-form-item>
        <el-form-item label="原表表述">
          <el-input v-model="form.asset_input_text" maxlength="50" placeholder="不填时按 数值+单位 组装，如 0.18万元" style="width: 260px" />
        </el-form-item>
        <el-form-item label="行业限制禁止">
          <el-radio-group v-model="form.industry_restricted">
            <el-radio :value="false">非限制禁止</el-radio>
            <el-radio :value="true">限制禁止</el-radio>
            <el-radio :value="null">未核实</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="行业判定来源">
          <el-input v-model="form.industry_source" maxlength="200" placeholder="如：A000000 第3页" style="width: 260px" />
        </el-form-item>
        <el-form-item label="原表已申报小微">
          <el-radio-group v-model="form.small_micro_declared">
            <el-radio :value="true">是</el-radio>
            <el-radio :value="false">否</el-radio>
            <el-radio :value="null">未填</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="来源文件">
          <el-input v-model="form.source_file" maxlength="200" placeholder="如：2025年度企业所得税年度申报表" />
        </el-form-item>
        <el-form-item label="来源位置">
          <el-input v-model="form.source_location" maxlength="200" placeholder="如：A000000 第3页" style="width: 260px" />
        </el-form-item>
        <el-form-item label="核实状态" required>
          <el-radio-group v-model="form.verify_status">
            <el-radio v-for="option in statusOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="核实说明">
          <el-input v-model="form.verify_note" type="textarea" :rows="2" placeholder="如：Q4 表与年度表冲突；人工核实行业受限" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="formVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </el-dialog>
</template>

<script setup>
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import FlowGuidance from './FlowGuidance.vue'
import { computed, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import qualificationApi from '../api/qualification'
import { createLedgerScope } from '../utils/ledgerScope'
import { useEnumsStore } from '../stores/enums'
import { httpReadResource } from '../composables/readAdapters'
import { decodeList, decodeFields, DecodeError } from '../composables/readResource'
import { today, currentQuarter } from '../utils/date'
import { handleError } from '../utils/errorHandler'

const authority = createLedgerScope()
const accountStore = authority.account
const enumsStore = useEnumsStore()

const desktopVisuals = useDesktopVisuals()
const visible = ref(false)
const saving = ref(false)

// 期间资格事实行：读取走取数资源，失败与空严格分开
const factsResource = httpReadResource({
  request: () => qualificationApi.listQualificationFacts(Number(accountStore.currentAccountId)),
  decode: (raw) => decodeList(raw, { label: '期间资格资料' }),
  isEmpty: (list) => list.length === 0,
  key: () => accountStore.currentAccountId,
  label: '期间资格资料',
})
const rows = computed(() => (factsResource.status.value === 'success' ? factsResource.data.value : []))
const loading = computed(() => factsResource.status.value === 'loading')

// 仅校验共用资格接口的实际事实形状，资格与阈值仍由后端唯一 resolver 判定。
function decodeAssessment(raw) {
  const result=decodeFields(raw,{status:'string',ref_date:'string',caliber:'string',reject_reason:'string',
    missing_fields:'array',conflict_notes:'array',sources:'array'},{label:'当前适用资格'})
  const nullable=(source,key,valid)=>{
    if(!(key in source)||(source[key]!==null&&!valid(source[key])))throw new DecodeError('资格事实字段待核：'+key)
  }
  nullable(raw,'employee_count',Number.isInteger)
  nullable(raw,'total_assets',v=>typeof v==='string'&&v.trim()!==''&&Number.isFinite(Number(v)))
  nullable(raw,'industry_restricted',v=>typeof v==='boolean')
  nullable(raw,'small_micro_declared',v=>typeof v==='boolean')
  if(!result.missing_fields.every(v=>typeof v==='string')||!result.conflict_notes.every(v=>typeof v==='string'))
    throw new DecodeError('资格缺项及冲突依据格式待核')
  for(const source of result.sources){
    decodeFields(source,{fact_id:'number',caliber:'string',year:'number',verify_status:'string'},{label:'资格来源'})
    nullable(source,'quarter',v=>Number.isInteger(v)&&v>=1&&v<=4)
    nullable(source,'source_file',v=>typeof v==='string')
    nullable(source,'source_location',v=>typeof v==='string')
    if(!Number.isInteger(source.fact_id)||source.fact_id<=0||source.year!==Number(result.ref_date.slice(0,4))||source.caliber!==result.caliber||
      (source.caliber==='annual'?source.quarter!==null:source.quarter!==currentQuarter()))
      throw new DecodeError('资格来源所属期或口径待核')
  }
  if(result.status==='qualified'&&(raw.employee_count===null||raw.total_assets===null||raw.industry_restricted===null||!result.sources.length))
    throw new DecodeError('符合资格的原始事实不完整，当前状态待核')
  return raw
}

// 当前资格与事实清单是独立的真实读源；两者共用已有取数状态机、账本代际与迟到响应防护。
const assessmentResource = httpReadResource({
  request: async () => {
    const refDate = today()
    const raw = await qualificationApi.resolveQualification(Number(accountStore.currentAccountId), refDate)
    if (raw?.ref_date !== refDate || today() !== refDate) {
      throw new DecodeError('资格状态与当前业务日期不一致，请重新读取')
    }
    return raw
  },
  decode: decodeAssessment,
  key: () => accountStore.currentAccountId,
  label: '当前适用资格',
})
const assessment = computed(() => assessmentResource.status.value === 'success' ? assessmentResource.data.value : null)
const statusLoading = computed(() => assessmentResource.status.value === 'loading')
let loadSeq = 0

// 口径/核实状态/单位取 /api/enums（唯一出处 backend/enums.py），不在页面抄值集
const caliberOptions = computed(() => (enumsStore.enums?.values?.qualification_caliber || [])
  .map(v => ({ label: enumsStore.getLabel('qualification_caliber', v), value: v })))
const statusOptions = computed(() => (enumsStore.enums?.values?.qualification_status || [])
  .map(v => ({ label: enumsStore.getLabel('qualification_status', v), value: v })))
const unitOptions = computed(() => enumsStore.enums?.values?.asset_input_units || ['元', '万元'])

const blank = () => ({
  fact_id: null, caliber: 'prepayment', year: new Date().getFullYear(), quarter: 1,
  employee_count: null, asset_input_value: '', asset_input_unit: '', asset_input_text: '',
  industry_restricted: null, industry_source: '', small_micro_declared: null,
  source_file: '', source_location: '', verify_status: 'pending_review', verify_note: '',
})
const form = reactive(blank())
const formVisible = ref(false)

const statusLabel = computed(() => {
  if (!assessment.value) return ''
  return enumsStore.getLabel('qualification_status', assessment.value.status)
})
// 状态→颜色不用对象字面量抄枚举键（G-33）；键取值仍经 /api/enums 的标签链路
function tagTypeFor(status) {
  if (status === 'qualified') return 'success'
  if (status === 'disqualified') return 'danger'
  return 'warning'
}
const statusTagType = computed(() => tagTypeFor(assessment.value?.status))
const verifyLabel = (v) => enumsStore.getLabel('qualification_status', v)
const verifyTagType = (v) => tagTypeFor(v)
const caliberLabel = (v) => enumsStore.getLabel('qualification_caliber', v)
const industryText = (v) => (v === true ? '限制禁止' : v === false ? '非限制禁止' : '未核实')
const declaredText = (v) => (v === true ? '是' : v === false ? '否' : '未填')
const periodText = (row) => (row.quarter === null || row.quarter === undefined ? `${row.year} 年度` : `${row.year} Q${row.quarter}`)

const open = () => { visible.value = true }
defineExpose({ open })

function onOpen() {
  loadAll()
}

async function loadAll() {
  const scope = authority.capture(), seq = ++loadSeq
  if (!scope.verified) {
    factsResource.invalidate()
    assessmentResource.invalidate()
    return
  }
  // Start both reads under the same captured scope; no later read may use a
  // different account after waiting for the first one.
  await Promise.all([factsResource.reload(), assessmentResource.reload()])
  if (seq !== loadSeq || !authority.same(scope)) return
  if (factsResource.status.value === 'error') {
    handleError(factsResource.error.value, { defaultMsg: '期间资格资料加载失败' })
  }
  if (assessmentResource.status.value === 'error') {
    handleError(assessmentResource.error.value, { defaultMsg: '当前适用资格加载失败' })
  }
}

function openCreate() {
  Object.assign(form, blank())
  formVisible.value = true
}

function openEdit(row) {
  Object.assign(form, blank(), {
    fact_id: row.id,
    caliber: row.caliber,
    year: row.year,
    quarter: row.quarter,
    employee_count: row.employee_count,
    // 原录入值从原表表述还原（真相源），不按落库元值反向推算
    asset_input_value: parseInputValue(row),
    asset_input_unit: row.asset_input_unit || '',
    asset_input_text: row.asset_input_text || '',
    industry_restricted: row.industry_restricted,
    industry_source: row.industry_source || '',
    small_micro_declared: row.small_micro_declared,
    source_file: row.source_file || '',
    source_location: row.source_location || '',
    verify_status: row.verify_status,
    verify_note: row.verify_note || '',
  })
  formVisible.value = true
}

function parseInputValue(row) {
  if (!row.asset_input_text || !row.asset_input_unit) return ''
  const text = String(row.asset_input_text).trim()
  const unit = String(row.asset_input_unit)
  if (text.endsWith(unit)) {
    const value = text.slice(0, -unit.length).trim()
    if (value && !Number.isNaN(Number(value))) return value
  }
  return ''
}

async function save() {
  if (!form.caliber) { ElMessage.warning('请选择口径'); return }
  if (form.caliber === 'prepayment' && !form.quarter) { ElMessage.warning('季度预缴口径必须选择季度'); return }
  const hasValue = form.asset_input_value !== '' && form.asset_input_value !== null && form.asset_input_value !== undefined
  const hasUnit = Boolean(form.asset_input_unit)
  if (hasValue !== hasUnit) { ElMessage.warning('资产总额的值与单位必须同时填写（元/万元）'); return }
  saving.value = true
  const accountId = Number(accountStore.currentAccountId)
  const payload = {
    caliber: form.caliber,
    year: form.year,
    quarter: form.caliber === 'annual' ? null : form.quarter,
    employee_count: form.employee_count,
    asset_input_value: hasValue ? form.asset_input_value : null,
    asset_input_unit: hasUnit ? form.asset_input_unit : null,
    asset_input_text: form.asset_input_text || null,
    industry_restricted: form.industry_restricted,
    industry_source: form.industry_source || null,
    small_micro_declared: form.small_micro_declared,
    source_file: form.source_file || null,
    source_location: form.source_location || null,
    verify_status: form.verify_status,
    verify_note: form.verify_note || null,
  }
  try {
    if (form.fact_id) {
      await qualificationApi.updateQualificationFact(accountId, form.fact_id, payload)
      ElMessage.success('资格事实行已更新')
    } else {
      await qualificationApi.createQualificationFact(accountId, payload)
      ElMessage.success('资格事实行已新增')
    }
    formVisible.value = false
    await loadAll()
  } catch (e) {
    handleError(e, { defaultMsg: '保存失败' })
  } finally {
    saving.value = false
  }
}

async function remove(row) {
  try {
    await ElMessageBox.confirm(
      [
        `所属期：${periodText(row)}（${caliberLabel(row.caliber)}）`,
        `来源：${[row.source_file, row.source_location].filter(Boolean).join(' · ') || '未登记'}`,
        '仅删除账本里的这条资格资料，不删除原文件或凭证。',
        '该期间的资格依据可能需重新核对。',
      ].join('\n'),
      '删除这条期间资格资料？', { type: 'warning', confirmButtonText: '删除此条', cancelButtonText: '保留资料' })
  } catch {
    return
  }
  try {
    await qualificationApi.deleteQualificationFact(Number(accountStore.currentAccountId), row.id)
    ElMessage.success('已删除')
    await loadAll()
  } catch (e) {
    handleError(e, { defaultMsg: '删除失败' })
  }
}
</script>

<style scoped>
.qual-intro { font-size: 12px; color: var(--text-secondary, #909399); line-height: 1.6; margin: 0 0 12px; }
.qual-status { border: 1px solid var(--border-light, #e4e7ed); border-radius: 6px; padding: 12px; margin-bottom: 12px; min-height: 48px; }
.qual-status-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.qual-status-label { font-weight: 600; }
.qual-alert { margin-bottom: 6px; }
.qual-status-grid { display: flex; flex-wrap: wrap; gap: 6px 28px; font-size: 13px; }
.qual-status-grid .k, .qual-sources .k { color: var(--text-secondary, #909399); margin-right: 6px; }
.qual-sources { margin-top: 6px; font-size: 12px; }
.qual-actions { display: flex; gap: 8px; margin-bottom: 8px; }
.asset-pair { display: flex; align-items: center; gap: 8px; }
.asset-hint { font-size: 12px; color: var(--text-placeholder, #a8abb2); }
</style>
