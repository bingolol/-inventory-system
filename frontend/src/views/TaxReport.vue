<template>
  <div class="tax-report-container">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">税务报表</span>
          <el-button size="small" type="primary" @click="showTaxCheckDialog">税务核对</el-button>
        </div>
      </template>

      <AccountingTip page="tax" />

      <el-tabs v-model="activeTab" @tab-change="handleTabChange">
        <el-tab-pane label="增值税报表" name="vat">
          <VATReportSection />
        </el-tab-pane>
        <el-tab-pane label="企业所得税" name="income-tax">
          <IncomeTaxReportSection />
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-dialog v-model="taxCheckDialogVisible" title="税务核对" width="960px" class="tax-check-dialog">
      <FlowGuidance data-testid="tax-check-next" title="先确认期间，再填与外部报表同口径的数">
        打开时是系统建议，不是外部凭据；没有凭据先留空。核对结果不等于完成申报或缴款。
      </FlowGuidance>
      <p class="check-help">填写外部报表中相同口径的金额（元）。打开时会按系统账面值预填为建议，请对照外部报表逐项修改；清空表示该项未知，也可清空后先核对来源和期间再补充。</p>
      <p class="check-help">发票汇总按纳税人类型取当月或当季；账面费用、利润取所选月份。所得税费用不是累计所得税、已预缴税额或本期应补税额。</p>
      <el-form :model="taxCheckForm" label-position="top" class="tax-check-form" @submit.prevent="handleTaxCheck">
        <el-form-item label="期间">
          <el-date-picker v-model="taxCheckForm.period" type="month" value-format="YYYY-MM" placeholder="选择核对月份" />
        </el-form-item>
        <FormGroup v-for="group in amountGroups" :key="group.title" :title="group.title" :color="group.color">
          <div class="check-group-fields">
            <el-form-item v-for="field in group.fields" :key="field.key" :label="field.label">
              <el-input v-model="taxCheckForm[field.key]" inputmode="decimal" placeholder="未知留空" clearable />
            </el-form-item>
          </div>
        </FormGroup>
      </el-form>
      <p v-if="taxCheckError" class="check-error" role="alert">{{ taxCheckError }}</p>
      <div v-if="taxCheckResult" data-testid="tax-check-results" aria-live="polite">
        <p class="check-summary">{{ taxCheckResult.all_passed ? '所列金额全部匹配' : '核对未全部通过：请查看不匹配或缺失项' }}</p>
        <p class="check-help">差额＝外部金额－系统金额。匹配仅说明所列口径金额一致，不代表申报或缴款已经完成。</p>
        <p v-if="taxCheckResult.warnings?.length" class="check-warnings" role="alert">
          <span v-for="(warning, index) in taxCheckResult.warnings" :key="'w' + index">⚠ {{ warning }}</span>
        </p>
        <!-- 切换月按身份段逐段核对；每段各自一组结果，发票侧与账面侧同用该段窗口 -->
        <div v-for="segment in (taxCheckResult.segments?.length ? taxCheckResult.segments : [legacySegment])" :key="segment.period" class="check-segment">
          <p class="segment-title">
            {{ taxpayerLabel(segment.taxpayer_type) }} · 属期 {{ segment.period }}
            <small v-if="segment.invoice_period_start">发票 {{ segment.invoice_period_start }} 至 {{ segment.invoice_period_end }}；账面 {{ segment.book_period_start }} 至 {{ segment.book_period_end }}</small>
          </p>
          <div class="check-table-scroll" tabindex="0" role="region" aria-label="税务核对明细，可横向滚动">
            <table class="check-table">
              <caption>核对明细（单位：元）</caption>
              <thead><tr><th scope="col">项目及期间</th><th scope="col">系统金额</th><th scope="col">外部金额</th><th scope="col">差额</th><th scope="col">状态</th><th scope="col">原因与取数口径</th></tr></thead>
              <tbody>
                <tr v-for="detail in segment.checks" :key="detail.key">
                  <th scope="row">{{ detail.name }}<small>{{ detail.period_start }} 至 {{ detail.period_end }}</small></th>
                  <td class="amount">{{ formatAmount(detail.book_exact) }}</td>
                  <td class="amount">{{ formatAmount(detail.declared_exact) }}</td>
                  <td class="amount">{{ formatAmount(detail.diff_exact) }}</td>
                  <td><span class="status-badge" :class="statusTypes[detail.status]">{{ statusLabels[detail.status] }}</span></td>
                  <td>{{ detail.reason }}<small>{{ detail.basis }}</small></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="segment.invoice_lines?.length" class="check-table-scroll" tabindex="0" role="region" aria-label="发票明细，可横向滚动">
            <table class="check-table">
              <caption>发票明细（单位：元；销项全部、进项仅已认证专票，与汇总口径一致）</caption>
              <thead><tr><th scope="col">方向</th><th scope="col">发票号码</th><th scope="col">开票日期</th><th scope="col">类型</th><th scope="col">不含税金额</th><th scope="col">税额</th></tr></thead>
              <tbody>
                <tr v-for="line in segment.invoice_lines" :key="line.direction + line.invoice_no + line.issue_date">
                  <th scope="row">{{ line.direction === 'out' ? '销项' : '进项' }}</th>
                  <td>{{ line.invoice_no || '—' }}</td>
                  <td>{{ line.issue_date }}</td>
                  <td>{{ line.invoice_type === 'special' ? '专票' : '普票' }}</td>
                  <td class="amount">{{ formatAmount(line.amount_without_tax_exact) }}</td>
                  <td class="amount">{{ formatAmount(line.tax_amount_exact) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
      <template #footer><el-button @click="taxCheckDialogVisible=false">关闭</el-button><el-button type="primary" @click="handleTaxCheck" :loading="taxChecking">核对</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import invoicesApi from '../api/invoices'
import VATReportSection from '../components/VATReportSection.vue'
import IncomeTaxReportSection from '../components/IncomeTaxReportSection.vue'
import AccountingTip from '../components/AccountingTip.vue'
import FormGroup from '../components/FormGroup.vue'
import { createLedgerScope } from '../utils/ledgerScope'
import { useEnumsStore } from '../stores/enums'
import { readTaxCheckResult } from '../utils/taxReadFacts'
import { handleError } from '../utils/errorHandler'
import { currentMonth } from '../utils/date'

const route = useRoute()
const activeTab = ref(route.query.report === 'income-tax' ? 'income-tax' : 'vat')
watch(() => route.query.report, value => { activeTab.value = value === 'income-tax' ? 'income-tax' : 'vat' })
const taxCheckDialogVisible = ref(false)
const taxChecking = ref(false)
// 字段名就是 /api/tax/check 的查询参数名（后端 TaxCheckInput 的 extra='forbid'，
// 改一个名字后端直接 422）。这里不是读侧翻译：页面填什么就原样发什么，
// 与「后端响应里的 _l1 字段由 api 层翻成业务名」是两回事。
const amountFields = [
  { key: 'sales', label: '销售额' }, { key: 'output_vat', label: '销项税额' },
  { key: 'input_vat', label: '进项税额' }, { key: 'unpaid_vat', label: '未交增值税余额' },
  { key: 'income_tax', label: '所得税费用' }, { key: 'vat_payable_l1', label: '附加税计税依据' },
  { key: 'surcharge', label: '税金及附加' }, { key: 'gross_profit', label: '利润总额' },
]
const amountGroups = [
  { title: '发票金额', color: 'primary', fields: amountFields.slice(0, 3) },
  { title: '账面余额与本月损益', color: 'success', fields: amountFields.slice(3) },
]
const taxCheckFieldLabels = { period: '期间', ...Object.fromEntries(amountFields.map(field => [field.key, field.label])) }
const emptyForm = () => ({ period: currentMonth(), ...Object.fromEntries(amountFields.map(field => [field.key, ''])) })
const taxCheckForm = ref(emptyForm())
const taxCheckResult = ref(null)
const taxCheckError = ref('')
const statusLabels = { ok: '匹配', mismatch: '不匹配', no_data: '数据缺失' }
const statusTypes = { ok: 'success', mismatch: 'danger', no_data: 'warning' }
const formatAmount = value => value == null ? '—' : value
const taxpayerLabels = { general: '一般纳税人', small_scale: '小规模纳税人' }
const taxpayerLabel = type => taxpayerLabels[type] || type || '身份段'
// 兼容旧结构（无 segments 时）：把顶层 checks/invoice_lines 归成单段渲染
const legacySegment = computed(() => ({
  period: taxCheckResult.value?.period || '',
  taxpayer_type: '',
  checks: taxCheckResult.value?.checks || [],
  invoice_lines: taxCheckResult.value?.invoice_lines || [],
}))
const authority=createLedgerScope(),enumsStore=useEnumsStore()
let requestVersion = 0
const invalidateCheck = () => {
  requestVersion++
  taxCheckResult.value = null
  taxCheckError.value = ''
  taxChecking.value = false
}
watch(taxCheckForm, invalidateCheck, { deep: true, flush: 'sync' })
watch(authority.key, () => {
  invalidateCheck()
  taxCheckForm.value = emptyForm()
  taxCheckDialogVisible.value = false
}, { flush: 'sync' })
watch(taxCheckDialogVisible, visible => { if (!visible) invalidateCheck() }, { flush: 'sync' })
onBeforeUnmount(invalidateCheck)

const handleTabChange = (tab) => {
  activeTab.value = tab
}

const showTaxCheckDialog = async () => {
  invalidateCheck()
  taxCheckDialogVisible.value = true
  // 预填账面值作建议：可修改，清空表示未知；只填空栏，不覆盖手填值
  if (!taxCheckForm.value.period) return
  const version=requestVersion,scope=authority.capture(),period=taxCheckForm.value.period
  if(!scope.verified)return
  try {
    await enumsStore.fetchEnums()
    if(version!==requestVersion||!authority.same(scope)||!enumsStore.loaded)return
    const result=await invoicesApi.taxCheck({period},scope.api)
    if(version!==requestVersion||!authority.same(scope))return
    const actual=readTaxCheckResult(result,period,enumsStore.enums)
    for (const detail of actual.checks) {
      if (detail.book_exact != null && !String(taxCheckForm.value[detail.key] ?? '').trim()) {
        taxCheckForm.value[detail.key] = detail.book_exact
      }
    }
    ElMessage.info('金额栏已预填系统账面值作为建议，请对照外部申报表修改；清空表示未知。')
  } catch { /* 预填失败不阻塞手动填写 */ }
}

const handleTaxCheck = async () => {
  if (taxChecking.value) return
  invalidateCheck()
  if (!taxCheckForm.value.period) {
    taxCheckError.value = '请先选择核对月份。'
    return
  }
  const version=requestVersion,scope=authority.capture()
  if(!scope.verified){taxCheckError.value='账套身份待核，不能核对。';return}
  const params = Object.fromEntries(Object.entries(taxCheckForm.value)
    .filter(([, value]) => value != null && String(value).trim() !== '')
    .map(([key, value]) => [key, String(value).trim()]))
  taxChecking.value = true
  try {
    await enumsStore.fetchEnums()
    if(version!==requestVersion||!authority.same(scope))return
    if(!enumsStore.loaded)throw new Error('发票枚举尚未核实')
    const r=await invoicesApi.taxCheck(params,scope.api)
    if(version!==requestVersion||!authority.same(scope))return
    const actual=readTaxCheckResult(r,params.period,enumsStore.enums)
    taxCheckResult.value=actual
    if(actual.all_passed===true){
      ElMessage.success('所列金额全部匹配')
    } else {
      ElMessage.warning('存在不匹配或缺失项，请查看核对明细')
    }
  } catch (e) {
    if(version!==requestVersion||!authority.same(scope))return
    const info = handleError(e, { defaultMsg: '税务核对失败', feedback: 'silent' })
    if (info.cancelled) return
    const fields = Array.isArray(info.data?.fields) ? info.data.fields : []
    const known = fields.filter(key => taxCheckFieldLabels[key])
    const unknown = fields.filter(key => !taxCheckFieldLabels[key])
    if (unknown.length) {
      taxCheckError.value = `本次核对失败：存在未定义字段（${unknown.join('、')}），请删除后重新核对。`
    } else if (known.length) {
      taxCheckError.value = `本次核对失败：${known.map(key => taxCheckFieldLabels[key]).join('、')} 的格式或取值不正确，请修正后重新核对。`
    } else {
      taxCheckError.value = '本次核对失败，尚未得到有效结果。请检查月份、金额及连接后重新核对。'
    }
    ElMessage.error(info.message || '税务核对失败')
  } finally { if (version === requestVersion) taxChecking.value = false }
}
</script>

<style scoped>
.tax-report-container { padding: 0; }
.check-group-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0 16px; }
.tax-check-form :deep(.el-date-editor) { width: 100%; }
.check-help { color: var(--el-text-color-regular); line-height: 1.6; margin: 0 0 12px; }
.check-summary { font-weight: 600; }
.check-error { color: var(--el-color-danger-dark-2); }
.check-table-scroll { overflow-x: auto; }
.check-table { width: 100%; min-width: 800px; border-collapse: collapse; font-size: 13px; }
.check-table caption { text-align: left; margin-bottom: 8px; }
.check-table th, .check-table td { padding: 10px 8px; border-bottom: 1px solid var(--el-border-color); text-align: left; vertical-align: top; }
.check-table thead { background: var(--el-fill-color-light); }
.check-table thead th:nth-child(n+2):nth-child(-n+4) { min-width: 72px; white-space: nowrap; }
.check-table th[scope=row] { font-weight: 500; min-width: 160px; }
.check-table small { display: block; margin-top: 4px; line-height: 1.5; font-size: 12px; color: var(--el-text-color-regular); }
.check-table .amount { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
@media (max-width: 700px) { .check-group-fields { grid-template-columns: 1fr; } }
:global(.tax-check-dialog) { max-width: calc(100vw - 32px); }
:global(.tax-check-dialog.el-dialog) { display: flex; flex-direction: column; max-height: calc(100dvh - 48px); margin: 24px auto; }
:global(.tax-check-dialog .el-dialog__body) { overflow-y: auto; min-height: 0; }
:global(.tax-check-dialog .el-input__inner::placeholder) { color: var(--el-text-color-regular); }
</style>
