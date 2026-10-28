import { formatMoney } from './format'

export const STATEMENT_LABELS = {
  balance_sheet: '资产负债表（会小企01表）',
  income_statement: '利润表（会小企02表）',
  cash_flow_statement: '现金流量表（会小企03表）',
}
export const PREFIX = { balance_sheet: 'BS', income_statement: 'IS', cash_flow_statement: 'CF' }
export const COLUMN_LABELS = {
  end_amount: '期末', start_amount: '年初',
  period_amount: '本期', cumulative_amount: '本年累计', prior_amount: '上年',
}
export const COLUMN_OPTIONS = [
  { value: 'period_amount', label: '本期' },
  { value: 'cumulative_amount', label: '本年累计' },
  { value: 'prior_amount', label: '上年' },
  { value: 'end_amount', label: '期末' },
  { value: 'start_amount', label: '年初' },
]
export const DECISION_LABELS = {
  must_fix: '必须修正', verify: '需核实', explainable: '可解释后继续',
  resolve: '已解决', waive: '豁免',
}
export const CATEGORY_LABELS = { pending_confirm: '待确认', ...DECISION_LABELS }
export const CATEGORY_TYPES = {
  pending_confirm: 'info', must_fix: 'danger', verify: 'warning',
  explainable: 'success', resolve: 'success', waive: 'info',
}
export const STATUS_LABELS = { open: '未处理', decided: '已决定', resolved: '已解决', waived: '已豁免' }
export const STATUS_TYPES = { open: 'danger', decided: 'warning', resolved: 'success', waived: 'info' }
export const EXPLANATION_STATUS_LABELS = { draft: '草稿', confirmed: '已确认', archived: '已归档' }
export const EXPLANATION_STATUS_TYPES = { draft: 'warning', confirmed: 'success', archived: 'info' }
export const SOURCE_LABELS = {
  external_tax_page: '税务网页', internal_check: '内部校验', user_note: '用户备注',
}
const TSV_HEADERS = ['表名', '属期', '行次', '项目', '列名', '单位', '建议值', '来源', '旧值', '新值', '理由']

export function displayAmount(value) {
  return value === null || value === undefined || value === '' ? '待确认' : formatMoney(value)
}

export function oldToNew(row, hasCompare) {
  if (!hasCompare) return '—'
  return `${displayAmount(row.old_value)} → ${displayAmount(row.suggested_value)}`
}

export function buildRowOptions(report) {
  if (!report) return []
  const options = []
  for (const statement of Object.keys(STATEMENT_LABELS)) {
    for (const row of report[statement] || []) {
      options.push({
        value: `${PREFIX[statement]}-${row.line_no}`,
        label: `${STATEMENT_LABELS[statement]} 第${row.line_no}行 ${row.name}`,
        statement,
        line_no: row.line_no,
        name: row.name,
      })
    }
  }
  return options
}

export function buildTraceParams(statement, row, column, anchorKey) {
  return {
    anchor_key: anchorKey,
    statement,
    line: `${PREFIX[statement]}-${row.line_no}`,
    column,
  }
}

export function reportTraceTitle(trace) {
  if (!trace) return '数字下钻'
  const line = trace.line || {}
  const rowPart = line.row === null || line.row === undefined ? '' : `第${line.row}行 `
  return [
    trace.statement_label || STATEMENT_LABELS[trace.statement] || '',
    `${rowPart}${line.label || line.code || ''}`.trim(),
    COLUMN_LABELS[trace.column] || trace.column || '',
    trace.period || '',
  ].filter(Boolean).join(' · ')
}

export function fillSourceText(row) {
  if (!row) return '待确认'
  if (row.value_status === 'known' && !(row.source_links || []).length) {
    return '下钻查看逐笔来源'
  }
  return row.source_summary || '待确认'
}

export function reportTraceAmount(trace) {
  if (!trace) return '待确认'
  if (trace.coverage_status === 'unknown' && !(trace.components || []).length) {
    return '待确认'
  }
  return displayAmount(trace.amount)
}

export function filterFillRows(rows, { statement = '', status = '', keyword = '' } = {}) {
  const term = String(keyword || '').trim()
  return (rows || []).filter(row => {
    if (statement && row.statement !== statement) return false
    if (status === 'changed' && !row.changed) return false
    if (status === 'pending' && !row.pending) return false
    if (status === 'warning' && !row.has_warning) return false
    if (term && !`${row.name} ${row.line_code} ${row.column_label}`.includes(term)) return false
    return true
  })
}

function tsvCell(value) {
  return String(value ?? '').replace(/[\t\r\n]+/g, ' ')
}

export function fillRowsToTsv(rows, report) {
  const period = `${report.period_start} 至 ${report.period_end}`
  const lines = [TSV_HEADERS.join('\t')]
  for (const row of rows || []) {
    lines.push([
      row.statement_label, period, row.line_no, row.name, row.column_label,
      row.unit, row.suggested_value ?? '待确认', fillSourceText(row),
      row.old_value ?? '', row.suggested_value ?? '待确认', row.reason,
    ].map(tsvCell).join('\t'))
  }
  return lines.join('\n')
}

export async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text)
    return
  }
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  area.style.position = 'fixed'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  document.execCommand('copy')
  document.body.removeChild(area)
}

export function warningImportPayload(items, meta) {
  return {
    source: meta.source || 'external_tax_page',
    report_type: meta.report_type,
    period_start: meta.period_start,
    period_end: meta.period_end,
    ...(meta.version_id ? { version_id: meta.version_id } : {}),
    anchor_key: meta.anchor_key,
    source_url: meta.source_url || '',
    source_date: meta.source_date || '',
    items: (items || []).filter(item => item.row_code).map(item => ({
      row_code: item.row_code,
      column_code: item.column_code || 'period_amount',
      field_label: item.field_label || '',
      current_value: item.current_value === '' ? null : item.current_value,
      expected_value: item.expected_value === '' ? null : item.expected_value,
      unit: item.unit || '元',
      source_text: item.source_text || '',
      category: 'pending_confirm',
    })),
  }
}

export function decisionPayload(warning, form) {
  const ruleIds = String(form.rule_ids || '')
    .split(/[,，\s]+/).map(value => value.trim()).filter(Boolean)
  const evidence = String(form.evidence_note || '').trim()
  return {
    warning_id: warning.id,
    expected_revision: warning.decision_revision || 0,
    expected_fingerprint: warning.fingerprint,
    decision: form.decision,
    reason: String(form.reason || '').trim(),
    evidence_refs: evidence ? [{
      source_type: 'user_statement', role: 'evidence',
      verification: 'user_stated', note: evidence,
    }] : [],
    rule_ids: ruleIds,
  }
}

export function plainToMarkdown(text) {
  const lines = String(text || '').split('\n').map(line => {
    const trimmed = line.trimEnd()
    return trimmed ? `${trimmed}  ` : ''
  })
  while (lines.length && !lines[lines.length - 1]) lines.pop()
  const markdown = lines.join('\n')
  return markdown.endsWith('  ') ? markdown.slice(0, -2) : markdown
}

export function suggestionLabel(warning) {
  if (!warning || warning.category !== 'pending_confirm') return ''
  if (!warning.suggested_category || warning.suggested_category === 'pending_confirm') return ''
  return `建议${DECISION_LABELS[warning.suggested_category] || warning.suggested_category}`
}
