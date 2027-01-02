<template>
  <section data-testid="report-evidence" class="report-evidence">
    <h4>本版本的外部资料与结果</h4>
    <div data-testid="status-chain" class="report-status-chain">
      <div v-for="item in statusChain" :key="item.key" class="report-status-item" :data-testid="`status-${item.key}`">
        <span class="report-status-name">{{ item.label }}</span>
        <span class="status-badge" :class="chainTone(item)">{{ chainItemText(item) }}</span>
        <span v-if="chainItemDetail(item, enumsStore.enums)" class="report-status-detail">{{ chainItemDetail(item, enumsStore.enums) }}</span>
      </div>
    </div>
    <p data-testid="external-status-text" class="report-status-summary">{{ version.external_status_text }}</p>
    <p class="report-status-note">{{ version.posting_note }}</p>
    <p class="report-status-note">{{ version.archive_note }}</p>
    <p data-testid="financial-submission-state">财务报表报送：<span class="status-badge info">{{ statusText[version.submission_status] }}</span></p>
    <p>企业所得税报送：<span class="status-badge info">{{ statusText[version.income_tax_submission_status] }}</span></p>
    <p data-testid="payment-state">缴款凭证：<span class="status-badge info">{{ statusText[version.payment_status] }}</span></p>
    <p>{{ version.payment_note }}</p>
    <p v-if="!version.evidence.length">尚无外部报送或缴款证明。请选择原件，或记录你已完成的报送事项。</p>
    <p v-if="version.confirmed_income_tax_paid !== null">本版本已核对所得税缴款合计：<span class="money">{{ version.confirmed_income_tax_paid }}</span> 元。</p>
    <p v-if="error" role="alert" class="report-evidence-error">{{ error }}</p>
    <div class="report-evidence-controls">
      <label>资料类型<select v-model="kind" aria-label="资料类型" :disabled="busy"><option value="historical_report">历史报表</option><option value="submission_receipt">报送回执</option><option value="payment_receipt">缴款凭证</option></select></label>
      <label>选择外部原件<input type="file" accept=".pdf,.xls" aria-label="选择外部原件" :disabled="busy" @change="file = $event.target.files[0] || null"></label>
      <el-button :disabled="!file || busy" :loading="busy" @click="upload">保存原件</el-button>
    </div>
    <p>本机读取文字PDF或.xls（最大8MB）；扫描件可下载原件后手动核对。上传和导出均不代表报送或缴款成功。</p>
    <el-table v-if="version.evidence.length" :data="version.evidence" border size="small">
      <el-table-column prop="filename" label="原件／保存文件" min-width="200" />
      <el-table-column label="类型／核对" min-width="180"><template #default="{ row }">{{ kindNames[row.kind] }} · {{ row.revision ? `已核对${row.revision}版` : row.kind === 'user_declaration' ? '仅用户声明' : row.kind === 'export_file' ? '文件已回读' : row.kind === 'archive_record' ? '人工登记' : '待核对' }}</template></el-table-column>
      <el-table-column label="操作" width="190"><template #default="{ row }"><el-button link :disabled="busy" @click="download(row)">下载原件</el-button><el-button v-if="reviewable(row)" link type="primary" :disabled="busy" @click="selectedId = row.id">{{ row.revision ? '查看／更正' : '核对' }}</el-button></template></el-table-column>
    </el-table>
    <ReportEvidenceReview v-if="selected" :key="`${selected.id}:${selected.revision}`" :evidence="selected" :version="version" :busy="busy" @review="review" @invalid="error = $event" />
    <ReportEvidenceComparisons :version="version" />
    <details class="report-evidence-declaration">
      <summary>记录用户报送声明（尚无成功回执）</summary>
      <form @submit.prevent="declare">
        <FormField label="报送事项"><select v-model="declaration.submission_kind" aria-label="声明报送事项" :disabled="busy" required><option value="financial_report">财务报表</option><option value="income_tax">企业所得税</option></select></FormField>
        <FormField label="实际报送日期"><input v-model="declaration.submitted_on" type="date" aria-label="声明报送日期" :disabled="busy" required></FormField>
        <FormField label="声明说明"><el-input v-model="declaration.note" type="textarea" aria-label="声明说明" :disabled="busy" required maxlength="2000" /></FormField>
        <el-button native-type="submit" :disabled="busy" :loading="busy">记录报送声明</el-button>
      </form>
    </details>
    <details class="report-evidence-archive">
      <summary>记录归档（存储位置、日期、核对结果）</summary>
      <form @submit.prevent="archive">
        <FormField label="存储位置"><el-input v-model="archiveForm.storage_location" aria-label="归档存储位置" :disabled="busy" required maxlength="500" /></FormField>
        <FormField label="归档日期"><input v-model="archiveForm.archived_on" type="date" aria-label="归档日期" :disabled="busy" required></FormField>
        <FormField label="核对结果"><select v-model="archiveForm.verification_result" aria-label="归档核对结果" :disabled="busy" required><option value="" disabled>请选择核对结果</option><option value="matched">与版本文件一致</option><option value="mismatch">有差异</option></select></FormField>
        <FormField label="归档说明"><el-input v-model="archiveForm.note" type="textarea" aria-label="归档说明" :disabled="busy" maxlength="2000" /></FormField>
        <el-button native-type="submit" :disabled="busy" :loading="busy">保存归档记录</el-button>
      </form>
      <ul v-if="version.archive_records?.length" data-testid="archive-records">
        <li v-for="record in version.archive_records" :key="record.evidence_id">{{ record.archived_on }} · {{ record.storage_location }} · {{ record.verification_result === 'matched' ? '与版本文件一致' : '有差异' }}<span v-if="record.note">：{{ record.note }}</span></li>
      </ul>
      <p>归档只登记外部存储事实，不改变申报、缴款或入账状态。</p>
    </details>
    <div class="report-evidence-export">
      <h4>导出本固定版本</h4>
      <p>先选择税务.xls模板并预检，文件回读核对后保存到本版本。{{ version.stale ? '本版本已过期，请核对变化后另存新版本再导出。' : '导出不等于报送成功。' }}</p>
      <label>固定版本导出模板<input type="file" accept=".xls" aria-label="固定版本导出模板" :disabled="busy || version.stale" @change="chooseTemplate"></label>
      <el-button :disabled="busy || !template || version.stale" @click="previewExport">固定版本模板预检</el-button>
      <p v-if="preview">{{ preview.ready ? '模板已识别，可以导出。' : '预检尚未通过，暂不能导出。' }}</p>
      <ul v-if="preview?.report?.precheck?.issues?.length"><li v-for="(issue, index) in preview.report.precheck.issues" :key="index">{{ issue.message || issue.reason || issue }}</li></ul>
      <el-button :disabled="busy || !preview?.ready || version.stale" @click="exportSaved">导出并保存版本文件</el-button>
    </div>
  </section>
</template>
<script setup>
import { ref, reactive, computed, watch,onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import FormField from './FormField.vue'
import ReportEvidenceReview from './ReportEvidenceReview.vue'
import ReportEvidenceComparisons from './ReportEvidenceComparisons.vue'
import { attachReportEvidence, reviewReportEvidence, declareReportSubmission, recordReportArchive, downloadReportEvidence, previewVersionExport, exportVersion } from '../api/reportVersions'
import { downloadBlob } from '../api/export'
import { handleError } from '../utils/errorHandler'
import { chainItemDetail, chainItemText, chainTone } from '../utils/reportStatus'
import {createLedgerScope} from '../utils/ledgerScope'
import { useEnumsStore } from '../stores/enums'
const enumsStore = useEnumsStore()
const props = defineProps({ version: { type: Object, required: true } })
const emit = defineEmits(['changed'])
const busy = ref(false), error = ref(''), kind = ref('historical_report'), file = ref(null), selectedId = ref(null)
const template = ref(null), preview = ref(null)
const declaration = reactive({ submission_kind: 'financial_report', submitted_on: '', note: '' })
const archiveForm = reactive({ storage_location: '', archived_on: '', verification_result: '', note: '' })
const selected = computed(() => props.version.evidence.find(row => row.id === selectedId.value))
const statusChain = computed(() => props.version.status_chain || [])
let alive=true
const authority=createLedgerScope(),mountedScope=authority.capture()
const valid=(id)=>alive&&mountedScope.verified&&authority.same(mountedScope)&&props.version.id===id
let previewVersion=null, previewEpoch=0
watch([authority.key,()=>props.version.id],()=>{previewEpoch++;file.value=null;template.value=null;preview.value=null;previewVersion=null;selectedId.value=null},{flush:'sync'})
onBeforeUnmount(() => { alive = false })
const statusText = { no_evidence: '暂无凭证', documents_only: '仅有资料待核对', user_declared: '用户声明已报送，待回执核实', receipt_confirmed: '成功回执已核对', receipt_failed: '失败回执已核对', receipt_conflict: '同日回执结果冲突，须核对实际报送次序', payment_proof_confirmed: '已有缴款证明，须核对是否缴清', payment_failed: '缴款失败凭证已核对' }
const kindNames = { historical_report: '历史报表', submission_receipt: '报送回执', payment_receipt: '缴款凭证', user_declaration: '用户报送声明', export_file: '导出文件', archive_record: '归档记录' }
const reviewable = row => ['historical_report', 'submission_receipt', 'payment_receipt'].includes(row.kind)
async function run(action,write=true) {
  const id=props.version.id
  if (busy.value||!valid(id)||(write&&!mountedScope.writable)) return
  busy.value = true; error.value = ''
  try { await action(id,mountedScope.api) } catch (e) {
    if (valid(id)) error.value = handleError(e, { defaultMsg: '资料处理失败，请核对输入后重试' }).message
  } finally { if (alive) busy.value = false }
}
const upload = () => run(async (id,scope) => {
  const result = await attachReportEvidence(id,kind.value,file.value,scope)
  if (valid(id)) { selectedId.value = result.id; emit('changed'); ElMessage.success('原件已保存，外部结果仍需核对') }
})
const review = data => run(async (id,scope) => {
  await reviewReportEvidence(data,scope)
  if (valid(id)) { emit('changed'); ElMessage.success('已追加核对记录，保留旧记录') }
})
const declare = () => run(async (id,scope) => {
  await declareReportSubmission({version_id:id,...declaration},scope)
  if (valid(id)) { emit('changed'); ElMessage.success('已记录用户声明，尚无成功回执证明') }
})
const archive = () => run(async (id,scope) => {
  await recordReportArchive(id,{...archiveForm},scope)
  if (valid(id)) { emit('changed'); ElMessage.success('已登记归档证据，不改变申报或缴款状态') }
})
const download = row => run(async (id,scope) => {
  const result = await downloadReportEvidence(id,row.id,scope)
  if (valid(id)) downloadBlob(result.data, row.filename, '', result.headers['content-disposition'])
},false)
function chooseTemplate(event) { previewEpoch++;template.value = event.target.files[0] || null; preview.value = null;previewVersion=null }
const previewExport = () => run(async (id,scope) => {
  const epoch=++previewEpoch, selectedTemplate=template.value
  previewVersion=null
  preview.value=null
  let result
  try{result=await previewVersionExport(id,selectedTemplate,scope)}
  catch(error){if(valid(id)&&epoch===previewEpoch&&selectedTemplate===template.value)throw error;return}
  if(!valid(id)||epoch!==previewEpoch||selectedTemplate!==template.value)return
  if(result?.version_id!==id || result.report?.account_id!==Number(scope._boundAccountId))
    throw new Error('模板预检返回的版本或账本与所选固定版本不一致，请重新预检')
  if(typeof result.ready!=='boolean'||typeof result.fingerprint!=='string'||!result.fingerprint.trim()||
      !Array.isArray(result.report?.precheck?.issues))
    throw new Error('模板预检响应缺少已核实的结果、指纹或问题列表，请重新预检')
  previewVersion=id
  preview.value=result
},false)
const exportSaved = () => {
  // An unavailable preview must not clear the specific discrepancy message.
  if(previewVersion!==props.version.id||!preview.value?.ready)return
  return run(async (id,scope) => {
    if(previewVersion!==id||!preview.value?.ready)return
    const result = await exportVersion(id,template.value,preview.value.fingerprint,scope)
    if (valid(id)) { downloadBlob(result.data, `财务报表_版本${props.version.id}.xls`, '', result.headers['content-disposition']); emit('changed'); ElMessage.success('文件已回读并关联本版本，尚未报送') }
  })
}
</script>
<style scoped>
.report-evidence { margin-top: 20px; border-top: 1px solid var(--border-color); padding-top: 12px; min-width: 0; }
.report-evidence p { color: var(--text-regular); line-height: 1.6; }
.report-status-chain { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; margin: 10px 0; }
.report-status-item { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; padding: 8px 10px; border: 1px solid var(--border-color); border-radius: 6px; }
.report-status-name { font-weight: 600; }
.report-status-detail { color: var(--text-secondary); font-size: 13px; }
.report-status-summary { font-weight: 600; }
.report-status-note { color: var(--text-secondary); }
.report-evidence-controls { display: flex; flex-wrap: wrap; gap: 12px; align-items: end; margin: 12px 0; }
.report-evidence-controls label { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.report-evidence input, .report-evidence select { max-width: 100%; padding: 7px; color: var(--text-primary); background: var(--bg-card, white); font: inherit; border: 1px solid var(--border-color, #c0c4cc); border-radius: 4px; }
.report-evidence .report-evidence-error { color: var(--danger); }
.report-evidence-declaration { margin: 16px 0; }
.report-evidence summary { cursor: pointer; padding: 8px 0; }
.report-evidence-export { margin-top: 16px; }
</style>
