<template>
  <form data-testid="evidence-review" class="evidence-review" novalidate @submit.prevent="save">
    <header class="evidence-review-heading">
      <h4>核对这份外部原件</h4>
      <p><strong>原件：</strong>{{ evidence.filename }}</p>
      <p>{{ evidence.extraction_note }}</p>
    </header>
    <details v-if="evidence.extracted_text"><summary>查看本机提取的原件文字</summary><pre class="evidence-review-text">{{ evidence.extracted_text }}</pre></details>
    <p v-if="evidence.review?.identity_warning" role="status">{{ evidence.review.identity_warning }}</p>
    <FormGroup title="原件主体与所属期"><fieldset :disabled="busy">
      <legend>原件主体与所属期</legend>
      <FormField label="纳税人名称"><el-input v-model="form.taxpayer_name" aria-label="原件纳税人名称" required maxlength="200" /></FormField>
      <FormField label="纳税人识别号"><el-input v-model="form.taxpayer_id" aria-label="原件纳税人识别号" :required="!!version.snapshot.taxpayer_id" maxlength="50" /></FormField>
      <p>请照原件填写，须与版本{{ version.id }}（{{ version.snapshot.taxpayer_name }}，{{ version.period_start }}至{{ version.period_end }}）一致。</p>
      <FormField label="所属期起"><input v-model="form.period_start" type="date" aria-label="原件所属期起" required></FormField>
      <FormField label="所属期止"><input v-model="form.period_end" type="date" aria-label="原件所属期止" required></FormField>
    </fieldset></FormGroup>
    <FormGroup v-if="evidence.kind === 'historical_report'" title="历史报表金额"><fieldset :disabled="busy">
      <legend>历史报表金额（保留原件单位）</legend>
      <p>采用候选仅填入草稿。保存前请逐项核对；缺失金额留空，不填0。</p>
      <el-button v-if="evidence.candidates.length" :disabled="busy" @click="adopt">采用候选到草稿</el-button>
      <div v-for="(row, index) in form.values" :key="index" class="evidence-review-row">
        <label>报表<select v-model="row.statement" :aria-label="`金额${index + 1}报表`" @change="row.line_no = ''; row.column = ''" required><option value="">请选择</option><option v-for="(label, key) in statements" :key="key" :value="key">{{ label }}</option></select></label>
        <label>行次<select v-model="row.line_no" :aria-label="`金额${index + 1}行次`" required><option value="">请选择</option><option v-for="line in version.snapshot[row.statement] || []" :key="line.line_no" :value="line.line_no">{{ line.line_no }} {{ line.name }}</option></select></label>
        <label>金额列<select v-model="row.column" :aria-label="`金额${index + 1}列`" required><option value="">请选择</option><option v-for="key in columns(row.statement)" :key="key" :value="key">{{ columnNames[key] }}</option></select></label>
        <label>原件金额<input v-model="row.amount" inputmode="decimal" :aria-label="`金额${index + 1}数值`" required></label>
        <label>单位<select v-model="row.unit" :aria-label="`金额${index + 1}单位`" required><option value="">请选择</option><option>元</option><option>万元</option></select></label>
        <label>原件位置<input v-model="row.source" :aria-label="`金额${index + 1}来源`" required maxlength="200"></label>
        <el-button link @click="form.values.splice(index, 1)">移除此行</el-button>
      </div>
      <el-button :disabled="busy" @click="form.values.push(emptyValue())">补录金额行</el-button>
      <details>
        <summary>核对各季资产和所得税金额</summary>
        <p>按原件分别录入各季期初与期末资产，保留原单位。</p>
        <p>缺少季度时保持待核实，不用零补。计算口径：各季（期初＋期末）之和 ÷ 季度数 ÷ 2。</p>
        <div v-for="(row, index) in form.asset_quarters" :key="index" class="evidence-review-row">
          <label>季度<select v-model.number="row.quarter" required><option value="">请选择</option><option v-for="q in [1, 2, 3, 4]" :key="q" :value="q">第{{ q }}季度</option></select></label>
          <label>期初资产<input v-model="row.opening_amount" inputmode="decimal" required></label>
          <label>期末资产<input v-model="row.closing_amount" inputmode="decimal" required></label>
          <label>单位<select v-model="row.unit" required><option value="">请选择</option><option>元</option><option>万元</option></select></label>
          <label>原件位置<input v-model="row.source" required maxlength="200"></label>
          <el-button link @click="form.asset_quarters.splice(index, 1)">移除季度</el-button>
        </div>
        <el-button :disabled="busy || form.asset_quarters.length >= 4" @click="form.asset_quarters.push({ quarter: '', opening_amount: '', closing_amount: '', unit: '', source: '' })">补录季度资产</el-button>
        <label class="evidence-review-toggle"><input v-model="includeTax" type="checkbox">核对所得税四类金额</label>
        <div v-if="includeTax" class="evidence-review-row">
          <label v-for="(label, key) in taxNames" :key="key">{{ label }}<input v-model="tax[key]" inputmode="decimal"></label>
          <label>单位<select v-model="tax.unit" required><option value="">请选择</option><option>元</option><option>万元</option></select></label>
          <label>原件位置<input v-model="tax.source" required maxlength="200"></label>
        </div>
      </details>
    </fieldset></FormGroup>
    <FormGroup v-else title="外部凭证实际结果"><fieldset :disabled="busy">
      <legend>外部凭证实际结果</legend>
      <FormField label="凭证编号"><el-input v-model="form.receipt_no" aria-label="凭证编号" required maxlength="100" /></FormField>
      <FormField label="实际日期"><input v-model="form.occurred_on" type="date" aria-label="凭证实际日期" required></FormField>
      <FormField label="结果"><select v-model="form.outcome" aria-label="凭证结果" required><option value="">请选择</option><option value="success">成功</option><option value="failure">失败</option></select></FormField>
      <FormField v-if="evidence.kind === 'submission_receipt'" label="报送事项"><select v-model="form.submission_kind" aria-label="回执报送事项" required><option value="">请选择</option><option value="financial_report">财务报表</option><option value="income_tax">企业所得税</option></select></FormField>
      <template v-else>
        <FormField label="缴款税种"><select v-model="form.tax_kind" aria-label="缴款税种" required><option value="">请选择</option><option value="income_tax">企业所得税</option><option value="vat">增值税</option><option value="surcharge">附加税费</option><option value="other">其他</option></select></FormField>
        <FormField label="凭证金额"><el-input v-model="form.amount" inputmode="decimal" aria-label="凭证金额" required /></FormField>
        <FormField label="金额单位"><select v-model="form.amount_unit" aria-label="凭证金额单位" required><option value="">请选择</option><option>元</option><option>万元</option></select></FormField>
      </template>
    </fieldset></FormGroup>
    <FormField label="核对说明"><el-input v-model="form.note" aria-label="核对说明" type="textarea" required maxlength="2000" /></FormField>
    <el-button native-type="submit" type="primary" :loading="busy" :disabled="busy">保存核对记录</el-button>
    <p>当前核对第{{ evidence.revision }}版；更正将追加新版，原件与旧核对记录继续保留。</p>
    <details v-if="evidence.reviews.length" class="evidence-review-history">
      <summary>查看历次核对记录</summary>
      <article v-for="entry in evidence.reviews" :key="entry.revision">
        <p><strong>第{{ entry.revision }}版</strong> · {{ formatDateTime(entry.created_at) }}</p>
        <p>核对说明：{{ entry.payload.note }}</p>
        <pre class="evidence-review-text">{{ describeReview(entry.payload) }}</pre>
      </article>
    </details>
  </form>
</template>

<script setup>
import { reactive, ref } from 'vue'
import FormField from './FormField.vue'
import FormGroup from './FormGroup.vue'
import { formatDateTime } from '../utils/format'
const props = defineProps({ evidence: { type: Object, required: true }, version: { type: Object, required: true }, busy: Boolean })
const emit = defineEmits(['review', 'invalid'])
const statements = { balance_sheet: '资产负债表', income_statement: '利润表', cash_flow_statement: '现金流量表' }
const columnNames = { end_amount: '期末', start_amount: '年初', period_amount: '本期', cumulative_amount: '本年累计', prior_amount: '上年' }
const taxNames = { accrual_cumulative: '所得税费用本年累计', prepaid_cumulative: '本年累计预缴', due_current: '本期应补（退）', paid_current: '本期实际缴款' }
const emptyValue = () => ({ statement: '', line_no: '', column: '', amount: '', unit: '', source: '' })
const original = props.evidence.review
const form = reactive({ taxpayer_name: '', taxpayer_id: '', period_start: '', period_end: '', note: '', values: [], asset_quarters: [],
  receipt_no: '', occurred_on: '', outcome: '', submission_kind: '', tax_kind: '', amount: '', amount_unit: '',
  ...(original ? JSON.parse(JSON.stringify(original)) : {}) })
const includeTax = ref(!!original?.tax_metrics)
const tax = reactive(original?.tax_metrics ? JSON.parse(JSON.stringify(original.tax_metrics)) : { accrual_cumulative: '', prepaid_cumulative: '', due_current: '', paid_current: '', unit: '', source: '' })
const columns = statement => statement === 'balance_sheet' ? ['end_amount', 'start_amount'] : props.version.report_type === 'annual' ? ['cumulative_amount', 'prior_amount'] : ['period_amount', 'cumulative_amount']
function adopt() {
  form.values = props.evidence.candidates.flatMap(row => Object.entries(row.values).map(([column, amount]) => ({ statement: row.statement, line_no: row.line_no, column, amount, unit: row.unit || '', source: row.source })))
}
function save(event) {
  const missing = [...event.target.querySelectorAll('input, select, textarea')].find(field => !field.checkValidity())
  if (missing) {
    const label = missing.getAttribute('aria-label') || missing.closest('label')?.firstChild?.textContent || '原件字段'
    emit('invalid', `请核对${label}：必填项不能为空，日期须有效。`)
    const disclosure = missing.closest('details')
    if (disclosure) disclosure.open = true
    missing.focus()
    return
  }
  const data = { version_id: props.version.id, evidence_id: props.evidence.id, expected_revision: props.evidence.revision,
    taxpayer_name: form.taxpayer_name, period_start: form.period_start, period_end: form.period_end, note: form.note }
  if (form.taxpayer_id) data.taxpayer_id = form.taxpayer_id
  if (props.evidence.kind === 'historical_report') {
    data.values = form.values.map(row => ({ ...row, line_no: Number(row.line_no) }))
    data.asset_quarters = form.asset_quarters.map(row => ({ ...row }))
    if (includeTax.value) data.tax_metrics = Object.fromEntries(Object.entries(tax).map(([key, value]) => [key, value === '' ? null : value]))
  } else {
    Object.assign(data, { receipt_no: form.receipt_no, occurred_on: form.occurred_on, outcome: form.outcome })
    if (props.evidence.kind === 'submission_receipt') data.submission_kind = form.submission_kind
    else Object.assign(data, { tax_kind: form.tax_kind, amount: form.amount, amount_unit: form.amount_unit })
  }
  emit('review', data)
}
function describeReview(facts) {
  const lines = [`主体：${facts.taxpayer_name}；税号：${facts.taxpayer_id || '未填写'}；所属期：${facts.period_start}至${facts.period_end}`]
  for (const row of facts.values || []) lines.push(`${statements[row.statement]} 第${row.line_no}行 ${columnNames[row.column]}：${row.amount}${row.unit}；${row.source}`)
  for (const row of facts.asset_quarters || []) lines.push(`第${row.quarter}季：期初${row.opening_amount}，期末${row.closing_amount}${row.unit}；${row.source}`)
  if (facts.tax_metrics) for (const [key, label] of Object.entries(taxNames)) lines.push(`${label}：${facts.tax_metrics[key] ?? '待核实'}${facts.tax_metrics.unit}；${facts.tax_metrics.source}`)
  if (facts.receipt_no) lines.push(`凭证${facts.receipt_no}；实际日期${facts.occurred_on}；${facts.outcome === 'success' ? '成功' : '失败'}；${facts.amount ? facts.amount + facts.amount_unit : '报送回执'}`)
  return lines.join('\n')
}
</script>

<style scoped>
.evidence-review fieldset { margin: 12px 0; padding: 12px; border: 1px solid var(--border-color); min-width: 0; }
.evidence-review legend { font-weight: 600; }
.evidence-review p { color: var(--text-regular); line-height: 1.6; }
.evidence-review input, .evidence-review select { max-width: 100%; padding: 7px; color: var(--text-primary); background: var(--bg-card, white); border: 1px solid var(--border-color, #c0c4cc); border-radius: 4px; font: inherit; }
.evidence-review-row { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; padding: 12px 0; }
.evidence-review-row label { display: flex; flex-direction: column; gap: 4px; flex: 1 1 130px; min-width: 0; }
.evidence-review-row input, .evidence-review-row select { width: 100%; box-sizing: border-box; }
.evidence-review-text { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 280px; overflow: auto; color: var(--text-primary); }
.evidence-review-toggle { display: block; margin: 12px 0; }
.evidence-review summary { cursor: pointer; padding: 8px 0; }
.evidence-review-heading { overflow-wrap: anywhere; }
.evidence-review-heading h4 { margin: var(--spacing-2) 0; font-size: 16px; }
.evidence-review-heading p { margin: var(--spacing-1) 0; }
.evidence-review-history article { padding-block-start: var(--spacing-2); border-block-start: 1px solid var(--border-lighter); overflow-wrap: anywhere; }
.evidence-review-history article p { margin-block: var(--spacing-1); }
</style>
