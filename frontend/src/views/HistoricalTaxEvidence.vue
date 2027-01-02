<template>
  <section class="tax-evidence" aria-label="历史税务证据">
    <p>记录已取得的历史申报和缴款资料，供以后核对。保存只留存证据，不会生成凭证、改变申报状态或向税务局提交。</p>
    <div class="actions">
      <el-button type="primary" @click="newRecord">添加证据</el-button>
      <el-button @click="load">刷新</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-form v-if="editing" ref="formRef" :model="form" :rules="rules" class="evidence-form" @submit.prevent="save">
      <h3>{{ form.supersedes_id ? `更正记录 ${form.supersedes_id}` : '添加历史税务证据' }}</h3>
      <FlowGuidance data-testid="historical-evidence-next" :title="form.supersedes_id ? '在原记录旁留下更正依据' : '先找到可回查的原始资料'">
        所属期、页面日期和付款人陈述分别保留。金额或日期不清楚时，可按表单规则留空待核，不猜填。
      </FlowGuidance>
      <p v-if="form.supersedes_id">更正会保留原记录及原因，不能覆盖或删除原资料。</p>
      <FormGroup title="资料信息" color="primary">
        <div class="fields">
          <FormField label="记录类型" label-width="96px" prop="record_type">
            <el-select v-model="form.record_type" aria-label="记录类型"><el-option label="缴款记录" value="payment" /><el-option label="申报记录" value="declaration" /></el-select>
          </FormField>
          <FormField label="税种或费用名称" label-width="96px" prop="tax_name"><el-input v-model="form.tax_name" maxlength="100" aria-label="税种或费用名称" /></FormField>
          <FormField label="款项性质" label-width="96px">
            <el-select v-model="form.payment_nature" aria-label="款项性质"><el-option label="待核" value="unknown" /><el-option label="正税" value="tax" /><el-option label="滞纳金" value="late_fee" /><el-option label="其他" value="other" /></el-select>
          </FormField>
          <FormField label="所属期开始" label-width="96px"><el-date-picker v-model="form.period_start" type="date" value-format="YYYY-MM-DD" aria-label="所属期开始" /></FormField>
          <FormField label="所属期结束" label-width="96px" prop="period_end"><el-date-picker v-model="form.period_end" type="date" value-format="YYYY-MM-DD" aria-label="所属期结束" /></FormField>
          <FormField label="原始金额（元）" label-width="96px" prop="amount"><el-input v-model="form.amount" placeholder="不清楚可留空" aria-label="原始金额" /></FormField>
          <FormField label="页面所示日期" label-width="96px"><el-date-picker v-model="form.reported_date" type="date" value-format="YYYY-MM-DD" aria-label="页面所示日期" /></FormField>
          <FormField label="付款人所述日期" label-width="96px"><el-date-picker v-model="form.payer_date" type="date" value-format="YYYY-MM-DD" aria-label="付款人所述日期" /></FormField>
          <FormField label="付款人" label-width="96px"><el-input v-model="form.payer_name" placeholder="不清楚可留空" aria-label="付款人" /></FormField>
          <FormField label="付款人依据" label-width="96px" prop="payer_basis"><el-input v-model="form.payer_basis" placeholder="如：本人说明，凭证待核" aria-label="付款人依据" /></FormField>
        </div>
      </FormGroup>
      <FormGroup title="来源与核对" color="info">
        <div class="fields">
          <FormField label="原始资料位置" label-width="96px" prop="source_reference"><el-input v-model="form.source_reference" maxlength="2000" placeholder="文件名或截图名称" aria-label="原始资料位置" /></FormField>
          <FormField label="资料中的位置" label-width="96px" prop="source_position"><el-input v-model="form.source_position" maxlength="500" placeholder="如：第 1 页第 3 行" aria-label="资料中的位置" /></FormField>
          <FormField label="核对状态" label-width="96px">
            <el-select v-model="form.verification_status" aria-label="核对状态"><el-option label="待核" value="pending" /><el-option label="已核对" value="verified" /></el-select>
          </FormField>
        </div>
        <FormField :label="form.supersedes_id ? '更正原因' : '说明或存在的差异'" label-width="96px" prop="notes"><el-input v-model="form.notes" type="textarea" :rows="2" aria-label="说明或更正原因" /></FormField>
      </FormGroup>
      <el-alert v-if="formError" :title="formError" type="error" :closable="false" />
      <div class="form-actions">
        <el-button type="primary" native-type="submit" :loading="saving">保存证据</el-button>
        <el-button @click="cancelEdit">取消</el-button>
      </div>
    </el-form>
    <el-table v-else-if="!error" v-loading="loading" :data="rows" stripe aria-label="历史税务证据列表">
      <template #empty><el-empty description="暂无历史税务证据，可先添加申报或缴款资料。" /></template>
      <el-table-column label="类型" min-width="80"><template #default="{ row }">{{ row.record_type === 'payment' ? '缴款' : '申报' }}</template></el-table-column>
      <el-table-column prop="tax_name" label="税种或费用" min-width="130" />
      <el-table-column label="款项性质" min-width="90"><template #default="{ row }">{{ paymentNatureLabels[row.payment_nature] || '待核' }}</template></el-table-column>
      <el-table-column label="所属期" min-width="190"><template #default="{ row }">{{ row.period_start ? `${formatDate(row.period_start)} 至 ${formatDate(row.period_end)}` : '待核' }}</template></el-table-column>
      <el-table-column label="金额" min-width="110" align="right"><template #default="{ row }"><span class="money">{{ row.amount === null || row.amount === undefined || row.amount === '' ? '待核' : `¥${formatMoney(row.amount)}` }}</span></template></el-table-column>
      <el-table-column label="页面日期 / 付款人所述" min-width="190"><template #default="{ row }">{{ row.reported_date ? formatDate(row.reported_date) : '待核' }} / {{ row.payer_date ? formatDate(row.payer_date) : '待核' }}</template></el-table-column>
      <el-table-column label="来源及依据" min-width="220"><template #default="{ row }"><div>{{ row.source_reference }}{{ row.source_position ? `（${row.source_position}）` : '' }}</div><div>{{ row.payer_name || '付款人待核' }}{{ row.payer_basis ? `：${row.payer_basis}` : '' }}</div><div v-if="row.notes">{{ row.notes }}</div></template></el-table-column>
      <el-table-column label="状态" min-width="110" align="center"><template #default="{ row }">{{ row.verification_status === 'verified' ? '已核对' : '待核' }}<span v-if="row.supersedes_id">（更正）</span></template></el-table-column>
      <el-table-column label="操作" width="90" align="center"><template #default="{ row }"><el-button link type="primary" @click="correct(row)">更正</el-button></template></el-table-column>
    </el-table>
    <div v-if="!editing && !error && total > pageSize" class="pagination-bar">
      <el-pagination v-model:current-page="page" v-model:page-size="pageSize" :total="total" :page-sizes="[20, 50, 100]" layout="total, sizes, prev, pager, next" @current-change="onCurrentChange" @size-change="onSizeChange" />
    </div>
  </section>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { nextTick, reactive, ref, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import taxEvidenceApi from '../api/historicalTaxEvidence'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { usePagination } from '../composables/usePagination'
import { createLedgerScope } from '../utils/ledgerScope'
import { readHistoricalTaxEvidencePage } from '../utils/taxReadFacts'
import { formatDate, formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'

const authority=createLedgerScope()
const rows = ref([])
const editing = ref(false), saving = ref(false), loading = ref(false), error = ref(''), formError = ref('')
const formRef = ref(null)
let generation = 0, alive=true, draftScope=null, listedScope=null
onBeforeUnmount(()=>{alive=false;generation++})
const same=scope=>alive&&authority.same(scope)
const paymentNatureLabels = { tax: '正税', late_fee: '滞纳金', other: '其他', unknown: '待核' }
const blank = () => ({ record_type: 'payment', tax_name: '', payment_nature: 'unknown', period_start: '', period_end: '', amount: '', reported_date: '', payer_date: '', payer_name: '', payer_basis: '', source_reference: '', source_position: '', verification_status: 'pending', notes: '', supersedes_id: null })
const form = reactive(blank())
const rules = {
  record_type: [{ required: true, message: '请选择记录类型', trigger: 'change' }],
  tax_name: [{ required: true, whitespace: true, message: '请填写税种或费用名称', trigger: 'blur' }],
  source_reference: [{ required: true, whitespace: true, message: '请填写原始资料位置', trigger: 'blur' }],
  source_position: [{ required: true, whitespace: true, message: '请填写资料中的位置', trigger: 'blur' }],
  amount: [{ validator: (rule, value, callback) => {
    if (value === '' || value === null || value === undefined) return callback()
    if (!/^-?\d+(\.\d{1,2})?$/.test(String(value).trim())) return callback(new Error('金额请填写数字，最多两位小数'))
    callback()
  }, trigger: 'blur' }],
  period_end: [{ validator: (rule, value, callback) => {
    if (Boolean(form.period_start) !== Boolean(value)) return callback(new Error('所属期起止日期请同时填写；不清楚可都留空'))
    if (form.period_start && value < form.period_start) return callback(new Error('所属期结束日期不得早于开始日期'))
    callback()
  }, trigger: 'change' }],
  payer_basis: [{ validator: (rule, value, callback) => {
    if (form.payer_name && !String(value || '').trim()) return callback(new Error('请填写付款人依据'))
    callback()
  }, trigger: 'blur' }],
  notes: [{ validator: (rule, value, callback) => {
    if (form.supersedes_id && !String(value || '').trim()) return callback(new Error('请填写更正原因'))
    callback()
  }, trigger: 'blur' }],
}
const { page, pageSize, total, onCurrentChange, onSizeChange, resetPage, setTotal } = usePagination({ defaultPageSize: 50, onPageChange: load })

function newRecord() {
  const scope=authority.capture()
  if(!scope.verified||!scope.writable)return
  draftScope=scope
  Object.assign(form, blank())
  formError.value = ''
  editing.value = true
  nextTick(() => formRef.value?.clearValidate())
}

function cancelEdit() {
  draftScope=null
  editing.value = false
  formError.value = ''
}

function correct(row) {
  if(!same(listedScope)||!listedScope.writable||!rows.value.includes(row))return
  draftScope=listedScope
  const next = blank()
  for (const key of Object.keys(next)) if (key in row && key !== 'supersedes_id') next[key] = row[key] ?? ''
  Object.assign(form, next, { notes: '', supersedes_id: row.id })
  formError.value = ''
  editing.value = true
  nextTick(() => formRef.value?.clearValidate())
}

async function load() {
  const scope=authority.capture(),run=++generation,limit=pageSize.value,skip=(page.value-1)*limit
  rows.value = []; setTotal(0); listedScope=null; error.value = ''; loading.value = true
  if(!scope.verified){error.value='证据记录读取失败：账套身份待核。';loading.value=false;return}
  try {
    const result=await taxEvidenceApi.getHistoricalTaxEvidence({skip,limit},scope.api)
    if(run===generation&&same(scope)){
      const page=readHistoricalTaxEvidencePage(result,scope.api._boundAccountId,skip,limit)
      rows.value=page.items;setTotal(page.total);listedScope=scope
    }
  } catch (e) {
    if(run===generation&&same(scope)){
      handleError(e,{defaultMsg:'证据记录读取失败，请检查连接后重试。',feedback:'silent'})
      error.value='证据记录读取失败，请检查连接后重试。'
    }
  } finally { if(run===generation&&same(scope))loading.value=false }
}

async function save() {
  formError.value = ''
  const scope=draftScope
  if(!same(scope)||!scope.writable){formError.value='请先核实本账套和授权';return}
  const payload={...form}
  try { await formRef.value.validate() } catch { return }
  if(!same(scope)||draftScope!==scope||JSON.stringify(form)!==JSON.stringify(payload))return
  for (const key of ['period_start', 'period_end', 'amount', 'reported_date', 'payer_date', 'payer_name']) if (payload[key] === '') payload[key] = null
  saving.value = true
  try {
    await taxEvidenceApi.recordHistoricalTaxEvidence(payload,scope.api)
    if (same(scope)) {
      editing.value = false
      ElMessage.success('证据已保存')
      resetPage()
      await load()
    }
  } catch (e) {
    const info = handleError(e, { defaultMsg: '保存失败，请核对资料后重试。', feedback: 'silent' })
    if (same(scope)) formError.value = info.data?.details || info.message || '保存失败，请核对资料后重试。'
  } finally { saving.value = false }
}

useAccountAwareData(() => {
  draftScope=null;listedScope=null
  editing.value = false
  Object.assign(form, blank())
  resetPage()
  load()
})
</script>

<style scoped>
.tax-evidence > p { max-width: 75ch; line-height: 1.6; }
.actions { display: flex; gap: 8px; margin: 16px 0; }
.evidence-form { margin: 16px 0 24px; }
.evidence-form h3 { margin-top: 0; }
.fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 0 16px; }
.fields :deep(.el-select), .fields :deep(.el-date-editor) { width: 100%; }
.form-actions { display: flex; gap: 8px; margin-top: 16px; }
.pagination-bar { display: flex; justify-content: flex-end; margin-top: 16px; }
</style>
