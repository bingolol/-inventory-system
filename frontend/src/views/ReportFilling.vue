<template>
  <div class="report-filling-container">
    <div v-if="route.query.from === 'guide'" class="from-guide">
      <el-button link type="primary" @click="$router.back()">← 返回办税引导</el-button>
      <span>所属期 {{ route.query.guidePeriod || '未带' }}</span>
    </div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">报表填报</span>
          <div class="card-header-actions filling-controls">
            <el-radio-group v-model="reportType" size="small" aria-label="报表类型">
              <el-radio-button value="monthly">月报</el-radio-button>
              <el-radio-button value="quarterly">季报</el-radio-button>
              <el-radio-button value="annual">年报</el-radio-button>
            </el-radio-group>
            <el-date-picker v-model="reportDate" type="date" placeholder="报表日期" aria-label="报表日期"
              format="YYYY-MM-DD" value-format="YYYY-MM-DD" class="filling-date" />
            <el-button type="primary" :loading="loading" @click="loadAll">查询</el-button>
          </div>
        </div>
      </template>

      <p class="filling-help">
        金额单位：元。照填清单只读账面、已保存版本和警告；旧值对照使用已保存版本，需要时先在
        「资产负债表/利润表 → 小企业会计准则报表」保存版本。保存说明或处理决定不改账，也不代表已申报或已缴款。
      </p>
      <p v-if="error" role="alert" class="filling-error">{{ error }}</p>
      <p v-else-if="loading && !fill" role="status" class="filling-help">正在读取当前账本及所选期间，不显示上次结果。</p>
      <p v-if="report && fill" data-testid="filling-applied-period" class="page-action-hint">
        当前结果期间：{{ report.period_start }} 至 {{ report.period_end }}
      </p>

      <el-tabs v-if="report && fill" v-model="activeTab">
        <el-tab-pane label="照填清单" name="fill">
          <ReportFillList :fill="fill" :versions="periodVersions" :compare-choice="compareChoice"
            :loading="loading" @update:compare-choice="onCompareChange" @open-trace="openTrace" />
        </el-tab-pane>
        <el-tab-pane :label="`警告工作台（${warnings.length}）`" name="warnings">
          <ReportWarningWorkbench :warnings="warnings" :report="report" :anchor-key="anchorKey"
            @changed="reloadContracts" @open-trace="openTrace" />
        </el-tab-pane>
        <el-tab-pane :label="`说明草稿（${explanations.length}）`" name="explanations">
          <ReportExplanationPanel :explanations="explanations" :warnings="warnings"
            @changed="reloadContracts" />
        </el-tab-pane>
        <el-tab-pane :label="`预检（${unresolvedCount}）`" name="precheck">
          <ReportPrecheckPanel :precheck="precheck" :loading="precheckLoading"
            @refresh="refreshPrecheck" />
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <ReportTraceDrawer v-model="traceVisible" :params="traceParams" @saved="reloadContracts" />
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import financeApi from '../api/finance'
import {
  getReportFillList, getReportPrecheck, listReportExplanations, listReportWarnings,
  refreshReportPrecheck,
} from '../api/reportFill'
import { listReportVersions } from '../api/reportVersions'
import ReportExplanationPanel from '../components/ReportExplanationPanel.vue'
import ReportFillList from '../components/ReportFillList.vue'
import ReportPrecheckPanel from '../components/ReportPrecheckPanel.vue'
import ReportTraceDrawer from '../components/ReportTraceDrawer.vue'
import ReportWarningWorkbench from '../components/ReportWarningWorkbench.vue'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { today } from '../utils/date'
import { handleError } from '../utils/errorHandler'

const route = useRoute()
const reportType = ref('quarterly')
const reportDate = ref(today())
const activeTab = ref('fill')
const report = ref(null)
const versions = ref([])
const fill = ref(null)
const warnings = ref([])
const explanations = ref([])
const precheck = ref(null)
const precheckLoading = ref(false)
const compareChoice = ref('auto')
const loading = ref(false)
const error = ref('')
const traceVisible = ref(false)
const traceParams = ref(null)
let epoch = 0

const anchorKey = computed(() => report.value
  ? `${report.value.report_type}:${report.value.period_start}:${report.value.period_end}` : '')
const periodVersions = computed(() => (versions.value || []).filter(version => report.value
  && version.report_type === report.value.report_type
  && version.period_start === report.value.period_start
  && version.period_end === report.value.period_end))
const unresolvedCount = computed(() => {
  const counts = precheck.value && precheck.value.counts
  if (!counts) return 0
  return (counts.pending || 0) + (counts.must_fix || 0) + (counts.explainable || 0)
})

function fillParams() {
  const params = { anchor_key: anchorKey.value }
  if (compareChoice.value !== 'auto') params.compare_version_id = Number(compareChoice.value)
  return params
}

async function loadContracts(token = epoch) {
  if (!report.value) return
  const params = { anchor_key: anchorKey.value }
  const [fillResult, warningResult, explanationResult, precheckResult] = await Promise.all([
    getReportFillList(fillParams()),
    listReportWarnings(params),
    listReportExplanations(params),
    getReportPrecheck(params),
  ])
  if (token !== epoch) return
  fill.value = fillResult
  warnings.value = warningResult.items || []
  explanations.value = explanationResult.items || []
  precheck.value = precheckResult
}

async function loadAll() {
  const token = ++epoch
  report.value = null
  fill.value = null
  versions.value = []
  warnings.value = []
  explanations.value = []
  precheck.value = null
  traceVisible.value = false
  traceParams.value = null
  precheckLoading.value = false
  loading.value = Boolean(reportDate.value)
  error.value = reportDate.value ? '' : '请先选择报表日期。'
  if (!reportDate.value) return
  try {
    const [reportResult, versionResult] = await Promise.all([
      financeApi.getCWBBXQYKJZZ(reportType.value, reportDate.value),
      listReportVersions(),
    ])
    if (token !== epoch) return
    report.value = reportResult
    versions.value = versionResult.items || []
    await loadContracts(token)
  } catch (err) {
    if (token === epoch) error.value = handleError(err, { defaultMsg: '读取报表失败，请重试' }).message
  } finally {
    if (token === epoch) loading.value = false
  }
}

async function reloadContracts() {
  const token = ++epoch
  loading.value = true
  error.value = ''
  try {
    await loadContracts(token)
  } catch (err) {
    if (token === epoch) error.value = handleError(err, { defaultMsg: '刷新警告或说明失败' }).message
  } finally {
    if (token === epoch) loading.value = false
  }
}

async function onCompareChange(value) {
  compareChoice.value = value
  if (!report.value) return
  const token = ++epoch
  loading.value = true
  error.value = ''
  try {
    const result = await getReportFillList(fillParams())
    if (token === epoch) fill.value = result
  } catch (err) {
    if (token === epoch) error.value = handleError(err, { defaultMsg: '读取对照版本失败' }).message
  } finally {
    if (token === epoch) loading.value = false
  }
}

async function refreshPrecheck() {
  if (!report.value) return
  const token = ++epoch
  precheckLoading.value = true
  error.value = ''
  try {
    await refreshReportPrecheck({ anchor_key: anchorKey.value })
    if (token !== epoch) return
    await loadContracts(token)
  } catch (err) {
    if (token === epoch) error.value = handleError(err, { defaultMsg: '刷新预检失败' }).message
  } finally {
    if (token === epoch) precheckLoading.value = false
  }
}

function openTrace(params) {
  traceParams.value = params
  traceVisible.value = true
}

watch(reportType, () => { compareChoice.value = 'auto'; loadAll() })
watch(reportDate, () => { compareChoice.value = 'auto'; loadAll() })

useAccountAwareData(() => {
  compareChoice.value = 'auto'
  loadAll()
})

onBeforeUnmount(() => { epoch++ })
</script>

<style scoped>
.report-filling-container { padding: 0; }
.from-guide { display: flex; align-items: center; gap: 8px; margin: 0 0 10px; color: var(--text-regular); font-size: 13px; }
.filling-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.filling-date { width: 150px; }
.filling-help { color: var(--text-regular); line-height: 1.6; margin: 0 0 10px; }
.filling-error { color: var(--danger); }
</style>
