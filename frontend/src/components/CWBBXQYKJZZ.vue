<template>
  <div data-testid="cwbb-report">
    <FlowGuidance title="先核所属期与三张表，再拿文件">
      看单行金额的来源用表格视图；对照税务表样用模板预览。能导出只表示通过本系统检查，不表示已经申报。
    </FlowGuidance>
    <div class="cwbb-toolbar">
      <el-radio-group v-model="reportType" aria-label="报表类型">
        <el-radio-button value="monthly">月报</el-radio-button>
        <el-radio-button value="quarterly">季报</el-radio-button>
        <el-radio-button value="annual">年报</el-radio-button>
      </el-radio-group>
      <label for="cwbb-report-date">报表日期</label>
      <el-date-picker id="cwbb-report-date" v-model="reportDate" type="date" placeholder="选择日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" />
      <el-button type="primary" @click="loadData" :loading="loading">查询</el-button>
      <el-radio-group v-model="viewMode" size="small" class="cwbb-view-mode" aria-label="报表显示方式">
        <el-radio-button value="template">模板预览</el-radio-button>
        <el-radio-button value="table">表格视图</el-radio-button>
      </el-radio-group>
    </div>

    <div class="cwbb-template-controls">
      <input ref="templateInput" type="file" accept=".xls" hidden @change="selectTemplate" />
      <el-button @click="templateInput?.click()">选择税务模板</el-button>
      <span aria-live="polite">{{ templateFile?.name || '尚未选择.xls模板' }}</span>
      <el-button @click="previewTemplate" :loading="previewing" :disabled="!data || !templateFile || loading">模板预检</el-button>
      <el-button type="success" @click="exportXls" :loading="exporting" :disabled="!templatePreview?.ready">导出已核对文件</el-button>
    </div>
    <p class="cwbb-help">金额单位：元。导出不等于报送成功；选择模板后先预检，下载前程序会回读核对填入的金额。更改期间、模板或账本后须重新预检。表格视图中的金额可点击下钻逐笔来源，零金额行也可打开查看。</p>
    <p v-if="loadError" role="alert" class="cwbb-error">{{ loadError }}</p>
    <p v-else-if="loading" role="status" class="cwbb-help">正在读取所选期间的三张报表。</p>
    <div v-if="templatePreview" data-testid="template-preview" class="cwbb-precheck" role="status">
      模板结构已识别：{{ templatePreview.template.filename }}，共{{ templatePreview.template.sheets.length }}张表。
      {{ templatePreview.ready ? '当前报表预检通过，可以导出。' : '报表仍有未处理警告或待确认项目，暂不能导出。' }}
    </div>
    <div v-if="templatePreview?.gate?.blockers?.length" data-testid="template-gate-blockers"
      class="cwbb-precheck cwbb-gate-blockers">
      <strong>导出已阻断：</strong>下列警告需要先在「报表填报 → 警告工作台」记录决定；
      可解释差异还需已确认说明草稿，已解决/豁免必须写理由。处理完重新预检后才能导出。
      <ul>
        <li v-for="(blocker, index) in templatePreview.gate.blockers"
          :key="`${blocker.kind}-${blocker.warning_id || blocker.code || 'issue'}-${index}`">
          [{{ blocker.kind === 'warning' ? '警告' : '报表预检' }}]
          {{ blocker.code || blocker.check_code || blocker.row_code }}
          {{ blocker.message }}
        </li>
      </ul>
    </div>
    <div v-if="data?.precheck?.issues.length" class="cwbb-precheck">
      <strong>以下项目需要核对：</strong>
      <ul><li v-for="issue in data.precheck.issues" :key="issue.code + issue.item">{{ issue.message }}</li></ul>
    </div>
    <p v-if="data && !data.taxpayer_id" class="cwbb-help">纳税人识别号尚未填写，报送前需补充并核对表头；当前导出不会猜填。</p>
    <div v-if="reconcileSummary" data-testid="reconcile-summary" class="cwbb-precheck cwbb-reconcile" role="status">
      <strong>底层取数对账（不等于模板全行核对）：</strong>
      <span v-for="entry in reconcileSummary" :key="entry.key" class="cwbb-reconcile-item" :class="`cwbb-reconcile-${entry.tone}`">
        {{ entry.label }} {{ entry.text }}
        <small v-for="reason in entry.reasons" :key="reason">（{{ reason }}）</small>
      </span>
    </div>
    <ReportVersionPanel :report-type="reportType" :date="reportDate || ''" :fingerprint="data?.prepared_fingerprint || ''" />

    <div v-if="data" class="cwbb-body">
      <div v-if="viewMode === 'table' && activeSheet !== 'bs'" class="cwbb-header">
        <div><strong>纳税人识别号：</strong>{{ data.taxpayer_id || '-' }}</div>
        <div><strong>纳税人名称：</strong>{{ data.taxpayer_name || '-' }}</div>
        <div><strong>所属期：</strong>{{ data.period_start }} 至 {{ data.period_end }}</div>
      </div>

      <el-tabs v-model="activeSheet">
        <el-tab-pane label="资产负债表（会小企01表）" name="bs">
          <TaxTemplatePreview v-if="viewMode === 'template'" :data="data" sheet="bs" />
          <SmallBusinessBalanceSheet v-else :data="data" :report-amount="reportAmount" :trace-aria="traceAria"
            @trace="(row, column) => openTrace('balance_sheet', row, column)" />
        </el-tab-pane>

        <el-tab-pane label="利润表（会小企02表）" name="is">
          <TaxTemplatePreview v-if="viewMode === 'template'" :data="data" sheet="is" />
          <el-table v-else :data="data.income_statement" size="small" border class="cwbb-table">
            <el-table-column prop="line_no" label="行次" width="60" align="center" />
            <el-table-column prop="name" label="项目" />
            <el-table-column v-if="reportType !== 'annual'" prop="period_amount" :label="periodLabel" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('income_statement', row, 'period_amount')"
                  @click="openTrace('income_statement', row, 'period_amount')">{{ reportAmount(row.period_amount, row.period_status) }}</button>
              </template>
            </el-table-column>
            <el-table-column prop="cumulative_amount" label="本年累计金额" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('income_statement', row, 'cumulative_amount')"
                  @click="openTrace('income_statement', row, 'cumulative_amount')">{{ reportAmount(row.cumulative_amount, row.cumulative_status) }}</button>
              </template>
            </el-table-column>
            <el-table-column v-if="reportType === 'annual'" prop="prior_amount" :label="priorLabel" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('income_statement', row, 'prior_amount')"
                  @click="openTrace('income_statement', row, 'prior_amount')">{{ reportAmount(row.prior_amount, row.prior_status) }}</button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <el-tab-pane label="现金流量表（会小企03表）" name="cf">
          <TaxTemplatePreview v-if="viewMode === 'template'" :data="data" sheet="cf" />
          <el-table v-else :data="data.cash_flow_statement" size="small" border class="cwbb-table">
            <el-table-column prop="line_no" label="行次" width="60" align="center" />
            <el-table-column prop="name" label="项目" />
            <el-table-column v-if="reportType !== 'annual'" prop="period_amount" :label="periodLabel" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('cash_flow_statement', row, 'period_amount')"
                  @click="openTrace('cash_flow_statement', row, 'period_amount')">{{ reportAmount(row.period_amount, row.period_status) }}</button>
              </template>
            </el-table-column>
            <el-table-column prop="cumulative_amount" label="本年累计金额" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('cash_flow_statement', row, 'cumulative_amount')"
                  @click="openTrace('cash_flow_statement', row, 'cumulative_amount')">{{ reportAmount(row.cumulative_amount, row.cumulative_status) }}</button>
              </template>
            </el-table-column>
            <el-table-column v-if="reportType === 'annual'" prop="prior_amount" :label="priorLabel" align="right">
              <template #default="{ row }">
                <button type="button" class="cwbb-amount-link"
                  :aria-label="traceAria('cash_flow_statement', row, 'prior_amount')"
                  @click="openTrace('cash_flow_statement', row, 'prior_amount')">{{ reportAmount(row.prior_amount, row.prior_status) }}</button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </div>

    <div v-else-if="!loading && !loadError" style="padding:40px 0;">
      <el-empty description="暂无数据，请选择报表类型和日期后查询" />
    </div>

    <ReportTraceDrawer v-model="traceVisible" :params="traceParams" />
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import financeApi from '../api/finance'
import exportApi, { downloadBlob } from '../api/export'
import { formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import TaxTemplatePreview from './TaxTemplatePreview.vue'
import ReportVersionPanel from './ReportVersionPanel.vue'
import ReportTraceDrawer from './ReportTraceDrawer.vue'
import SmallBusinessBalanceSheet from './SmallBusinessBalanceSheet.vue'
import { buildTraceParams, COLUMN_LABELS } from '../utils/reportFill'
import { reconcileStatementStatus, reconcileText, reconcileTone } from '../utils/reportStatus'
import {createLedgerScope} from '../utils/ledgerScope'
import { today, periodRange } from '../utils/date'

const props = defineProps({ date: { type: String, default: () => today() } })

const loading = ref(false)
const exporting = ref(false)
const previewing = ref(false)
const templateInput = ref(null)
const templateFile = ref(null)
const templatePreview = ref(null)
const loadError = ref('')
const data = ref(null)
const reportType = ref('monthly')
const reportDate = ref(props.date)
const activeSheet = ref('bs')
// 默认落在表格视图：逐格下钻按钮（traceAria/openTrace）只在表格视图渲染，
// 模板预览用工具栏的显示方式切换进入。
const viewMode = ref('table') // 'table' | 'template'
const traceVisible = ref(false)
const traceParams = ref(null)

const periodLabel = computed(() => reportType.value === 'monthly' ? '本期金额' : '本季度金额')
const priorLabel = computed(() => reportType.value === 'annual' ? '上年金额' : '上年同期金额')
// 第四态（#248）：not_applicable 是「本账套没有这个事实」，显示 — 不是 0.00；
// 待确认仍是金额未知。两态在后端都以 null 金额承载，靠行状态区分。
const reportAmount = (value, status) => {
  if (status === 'not_applicable') return '—'
  return value == null ? '待确认' : formatMoney(value)
}

const RECONCILE_STATEMENTS = [
  ['balance_sheet', '资产负债表', ['end','start']],
  ['income_statement', '利润表', ['period','cumulative','prior']],
  ['cash_flow_statement', '现金流量表', ['period','cumulative','prior']],
]

const reconcileSummary = computed(() => {
  const recon = data.value?._reconciliation
  if (!data.value) return null
  return RECONCILE_STATEMENTS.map(([key, label, windowNames]) => {
    // An incomplete receipt can never make every window independently verified.
    const windows = windowNames.map(name => recon?.[key]?.[name])
    const status = reconcileStatementStatus(windows)
    const reasons = [...new Set(windows.map(result => result?.unverified_reason).filter(Boolean))]
    return { key, label, status, text: reconcileText(status), tone: reconcileTone(status), reasons }
  })
})
const traceAnchor = computed(() => data.value
  ? `${data.value.report_type}:${data.value.period_start}:${data.value.period_end}` : '')
let requestVersion = 0
const authority=createLedgerScope()
let templateScope=null
watch(authority.key,()=>{invalidate();templateScope=null;templateFile.value=null;data.value=null},{flush:'sync'})

function traceAria(statement, row, column) {
  return `下钻 ${row.name} 第${row.line_no}行 ${COLUMN_LABELS[column] || column}`
}

function openTrace(statement, row, column) {
  if (!data.value || !traceAnchor.value) return
  traceParams.value = buildTraceParams(statement, row, column, traceAnchor.value)
  traceVisible.value = true
}

function invalidate() {
  requestVersion++
  templatePreview.value = null
  templateScope=null
  loadError.value = ''
  loading.value = false
  previewing.value = false
  exporting.value = false
  traceVisible.value = false
  traceParams.value = null
}

watch(() => props.date, (v) => { reportDate.value = v })
watch([reportType, reportDate], () => { loadData() }, { flush: 'sync' })
onBeforeUnmount(invalidate)

// Every report read must describe the exact authorized account and calendar
// period requested. Reuse month boundaries; quarter/year bounds merely select
// the first and last calendar month (the server still computes amounts).
function assertReportSelection(report,scope,type,date){
  const [year,month]=date.split('-')
  const m=Number(month)
  const first=type==='annual'?1:type==='quarterly'?Math.floor((m-1)/3)*3+1:m
  const last=type==='annual'?12:type==='quarterly'?first+2:first
  const start=periodRange(`${year}-${first}`).start,end=periodRange(`${year}-${last}`).end
  if(report?.account_id!==Number(scope.api._boundAccountId)||report.report_type!==type||
    report.period_start!==start||report.period_end!==end){
    throw new Error('报表回读账本或所属期与当前选择不一致，请重新查询')
  }
}

const loadData = async () => {
  invalidate()
  const version = requestVersion,scope=authority.capture()
  data.value = null
  if (!scope.verified||!reportDate.value) {
    loadError.value = '请先选择报表日期。'
    return
  }
  loading.value = true
  try {
    const type=reportType.value,date=reportDate.value
    const result = await financeApi.getCWBBXQYKJZZ(type,date,{reconcile:true},scope.api)
    if(version!==requestVersion||!authority.same(scope))return
    assertReportSelection(result,scope,type,date)
    data.value=result
  } catch (e) {
    if (version !== requestVersion) return
    loadError.value = '报表读取失败，尚未得到可用结果，请检查日期和连接后重新查询。'
    handleError(e, { defaultMsg: '加载财务报表失败' })
    data.value = null
  } finally {
    if (version === requestVersion) loading.value = false
  }
}

const selectTemplate = event => {
  templateFile.value = event.target.files?.[0] || null
  loadData()
}

const previewTemplate = async () => {
  if (!templateFile.value || !data.value || previewing.value) return
  invalidate()
  const version = requestVersion,scope=authority.capture()
  if(!scope.verified)return
  previewing.value = true
  try {
    const type=reportType.value,date=reportDate.value,file=templateFile.value
    const result = await exportApi.previewCWBBTemplate(type,date,file,scope.api)
    if(version!==requestVersion||!authority.same(scope)||file!==templateFile.value)return
    assertReportSelection(result?.report,scope,type,date)
    templateScope=scope;templatePreview.value = result
    data.value = result.report
  } catch (e) {
    if (version !== requestVersion) return
    loadError.value = handleError(e, { defaultMsg: '模板预检失败' }).message
  } finally { if (version === requestVersion) previewing.value = false }
}

const exportXls = async () => {
  if (!templatePreview.value?.ready || exporting.value||!authority.same(templateScope)) return
  const version = requestVersion,scope=templateScope
  const type = reportType.value
  const date = reportDate.value
  exporting.value = true
  try {
    const response = await exportApi.exportCWBBXQYKJZZ(type, date, templateFile.value, templatePreview.value.fingerprint,scope.api)
    if (version !== requestVersion||!authority.same(scope)) return
    downloadBlob(response.data, `财务报表_${type}_${date}.xls`, 'excel', response.headers['content-disposition'])
    ElMessage.success('文件已导出并回读核对，尚未报送')
  } catch (e) {
    if (version !== requestVersion) return
    templatePreview.value = null
    loadError.value = '导出失败，本次没有交付文件。请重新预检并核对提示。'
    handleError(e, { defaultMsg: '导出失败' })
  } finally {
    if (version === requestVersion) exporting.value = false
  }
}

useAccountAwareData(() => {
  templateFile.value = null
  if (templateInput.value) templateInput.value.value = ''
  loadData()
})
</script>

<style scoped>
.cwbb-toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
.cwbb-view-mode { margin-left: auto; }
.cwbb-template-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.cwbb-help { color: var(--text-regular); line-height: 1.6; }
.cwbb-precheck { border: 1px solid var(--border-color); padding: 12px; margin: 12px 0; border-radius: 8px; line-height: 1.6; }
.cwbb-reconcile { display: flex; flex-wrap: wrap; gap: 16px; align-items: baseline; }
.cwbb-reconcile-success { color: var(--el-color-success); }
.cwbb-reconcile-info { color: var(--text-regular); }
.cwbb-reconcile-warning { color: var(--el-color-warning); }
.cwbb-reconcile-danger { color: var(--el-color-danger); }
.cwbb-gate-blockers { border-color: var(--danger); }
.cwbb-gate-blockers ul { margin: 6px 0 0; padding-left: 20px; }
.cwbb-error { color: var(--danger); }
.cwbb-header { display: flex; gap: 24px; margin-bottom: 16px; padding: 12px; background: var(--fill-lighter); border-radius: 4px; font-size: 13px; color: var(--text-regular); }
.cwbb-header strong { color: var(--text-primary); }
.cwbb-body { animation: cwbb-in 0.3s ease; }
@keyframes cwbb-in { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
.cwbb-table { width: 100%; }
.cwbb-amount-link {
  border: 0; background: none; padding: 0; font: inherit; color: var(--el-color-primary);
  cursor: pointer; text-decoration: underline dotted; font-variant-numeric: tabular-nums;
}
.cwbb-amount-link:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 2px; border-radius: 2px; }
.cwbb-amount-link:hover { text-decoration: underline; }
@media (prefers-reduced-motion: reduce) { .cwbb-body { animation: none; } }
</style>
