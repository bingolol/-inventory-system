import { formatMoney } from './format'

export const STATEMENT_LABELS = {
  balance_sheet: '资产负债表（会小企01表）',
  income_statement: '利润表（会小企02表）',
  cash_flow_statement: '现金流量表（会小企03表）',
}
export const SHORT_STATEMENT_LABELS = {
  balance_sheet: '资产负债表', income_statement: '利润表', cash_flow_statement: '现金流量表',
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
// 状态值及中文名由 /api/enums 提供；这里只负责界面颜色。
export function explanationStatusType(status) {
  switch (status) {
    case 'draft': return 'warning'
    case 'confirmed': return 'success'
    default: return 'info'
  }
}
export const SOURCE_LABELS = {
  external_tax_page: '税务网页', internal_check: '内部校验', user_note: '用户备注',
}
export const CHECK_LABELS = {
  cumulative_bridge: '累计衔接',
  unallocated_profit_bridge: '未分配利润跨表',
  opening_balance_check: '年初余额衔接',
  inventory_classification_missing: '存货分类',
  expense_detail_classification_missing: '费用明细分类',
  financial_classification_missing: '财务费用分类',
  income_detail_classification_missing: '营业外明细分类',
  cash_flow_unbalanced: '现金流不平',
  cash_flow_classification_missing: '现金流分类',
  balance_sheet_unbalanced: '资产负债表不平',
  ledger_missing: '账簿缺失',
  missing_depreciation: '折旧缺期',
  suspicious_source: '疑似测试库存来源',
}

export function checkLabel(code) {
  return CHECK_LABELS[code] || '内部校验'
}

export function formatTargetKey(targetKey) {
  const text = String(targetKey || '')
  const [statement, ...rest] = text.split(':')
  if (!rest.length) return text
  return `${SHORT_STATEMENT_LABELS[statement] || statement} · ${rest.join(':')}`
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
  const synthetic = Boolean(trace.synthetic_warning)
  const statementPart = synthetic
    ? '内部校验'
    : (trace.statement_label || STATEMENT_LABELS[trace.statement] || '')
  const rowPart = line.row ? `第${line.row}行 ` : ''
  return [
    statementPart,
    `${rowPart}${line.label || line.code || ''}`.trim(),
    COLUMN_LABELS[trace.column] || trace.column || '',
    trace.period || '',
  ].filter(Boolean).join(' · ')
}

export function fillSourceText(row) {
  if (!row) return '待确认'
  if (row.value_status === 'known' && !(row.source_links || []).length) {
    return row.source_summary || '报表汇总，无逐笔来源'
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

// 税种标签唯一出处 /api/enums，两个域分开取：
// - knowledge_tax_type：知识规则目标（target_key 为 cit）
// - payment_tax_type：缴款/申报应缴（tax_type 为 income_tax）
// 两域取值不同，不能共用一张表——共用会让其中一边静默落到「其他」。
export function knowledgeTaxTypeLabel(taxType, enums) {
  return enums?.labels?.knowledge_tax_type?.[taxType] || taxType
}

export function paymentTaxTypeLabel(taxType, enums) {
  return enums?.labels?.payment_tax_type?.[taxType] || taxType
}
const RULE_WHY_MARKERS = ['为什么', '列示', '填列', '计入', '归入']

// 来源类型的取值与中文名都来自 /api/enums 的 source_ref_types（唯一入口在
// backend/enums.py 的 SOURCE_REF_TYPE_VALUES / SOURCE_REF_TYPE_LABELS）。
// 界面不写第二份映射：枚举未下发时只显示中性的「来源」，不显示后端没有的说法。
export function sourceRefLabel(sourceType, enums) {
  return enums?.labels?.source_ref_types?.[sourceType] || '来源'
}

// 单据级来源显示（#237）：优先后端回查到的可读单号，其次来源自带的可读名称，
// 两者都没有就落显式缺口——绝不显示数据库主键。
export const SOURCE_REF_GAP_TEXT = '无可读单号（需回查原表）'

export function sourceRefDisplay(ref) {
  const readable = String(ref?.display_ref || '').trim()
  if (readable) return { text: readable, gap: false }
  const note = String(ref?.note || '').replace(/[\r\n]+/g, ' ').trim()
  if (note) return { text: note, gap: false }
  return { text: SOURCE_REF_GAP_TEXT, gap: true }
}

// 发票清单只呈现这五项决定性的票面事实；列名与取值在这里定一次，页面不再增删列。
export const INVOICE_TRACE_COLUMNS = [
  { key: 'counterparty_name', label: '抬头（开给谁）' },
  { key: 'item_note', label: '发票内容' },
  { key: 'amount', label: '金额' },
  { key: 'invoice_type_label', label: '专票/普票' },
  { key: 'issue_date', label: '开票日期' },
]

// 第一列的叫法随票据方向变：销项问「开给谁」，进项的对方是销售方。
// 方向取后端 counterparty_role，role 本身不另起一列，英文取值也不显示在界面上。
const INVOICE_COUNTERPARTY_LABELS = {
  buyer: '抬头（开给谁）',
  seller: '对方（销售方）',
}

export function invoiceTraceRows(trace, enums = null) {
  const rows = []
  const seen = new Set()
  for (const component of trace?.components || []) {
    for (const source of component.sources || []) {
      if (source.source_type !== 'invoice') continue
      const id = String(source.source_id ?? '')
      if (id && seen.has(id)) continue
      if (id) seen.add(id)
      rows.push({
        counterpartyRole: source.counterparty_role || '',
        counterparty_name: source.counterparty_name || '抬头待补',
        item_note: source.note || source.first_item_name || '内容待补',
        // 金额直接取后端票面字段，前端不做任何加总
        amount: source.amount ?? null,
        invoice_type_label: enums?.labels?.invoice_type?.[source.invoice_type] || '票种待补',
        issue_date: source.issue_date || source.period || '日期待补',
      })
    }
  }
  return rows
}

// 按方向分组出表：每组仍是同一套五列，只有第一列列名随方向换。
export function invoiceTraceGroups(trace, enums = null) {
  const groups = []
  for (const row of invoiceTraceRows(trace, enums)) {
    let group = groups.find(item => item.role === row.counterpartyRole)
    if (!group) {
      group = { role: row.counterpartyRole, rows: [] }
      groups.push(group)
    }
    group.rows.push(row)
  }
  return groups.map(group => ({
    rows: group.rows.map(({ counterpartyRole, ...fields }) => fields),
    columns: INVOICE_TRACE_COLUMNS.map((column, index) => (index === 0
      ? { ...column, label: INVOICE_COUNTERPARTY_LABELS[group.role] || column.label }
      : column)),
  }))
}

export function traceSourceSummary(trace, enums = null) {
  if (trace?.source_summary) return trace.source_summary
  const links = trace?.source_links || []
  if (links.length) {
    const first = links[0]
    const note = String(first.note || sourceRefLabel(first.source_type, enums))
      .replace(/[\r\n]+/g, ' ')
    return `行级来源：${note}${links.length > 1 ? ` 等 ${links.length} 条` : ''}`
  }
  const components = trace?.components || []
  if (!components.length) return '无逐笔来源'
  const first = components[0]
  const source = (first.sources || [])[0]
  const note = source
    ? String(source.note || sourceRefLabel(source.source_type, enums))
      .replace(/[\r\n]+/g, ' ')
    : ''
  const suffix = components.length > 1 ? ` 等 ${components.length} 项` : ''
  return `${first.label || '组成项'} ${first.amount}${note ? `（${note}）` : ''}${suffix}`
}

export function unexplainedBalanceText(trace) {
  const value = trace?.unexplained_balance
  if (value === null || value === undefined) return '待确认（金额未知，不当作 0）'
  if (String(value) === '0' || String(value) === '0.00') {
    // 后端的 coverage_status/status 表示是否真正取得组成项；数值为零不代表来源已核实。
    const coverage = trace?.coverage_status
    const status = trace?.status
    const complete = (coverage === 'complete' || (coverage === undefined && status === 'complete'))
      && (status === undefined || status === 'complete')
    if (!complete || !Array.isArray(trace?.components) || !trace.components.length) {
      return `${value} 元（来源未知，不能视为已解释）`
    }
    return `${value} 元（全部已解释）`
  }
  return `${value} 元（单列，不并入组成项合计）`
}

function moneyOrPending(value) {
  return value === null || value === undefined || value === '' ? '待确认' : `${value} 元`
}

export function traceComparisonSummary(trace) {
  const comparison = trace?.comparison
  if (!comparison) return '变化解释待补充'
  if (comparison.available === false) return comparison.reason || '变化解释待补充'
  const current = comparison.current_label || '本期'
  const prior = comparison.prior_label || '上期'
  if (comparison.change_amount === null || comparison.change_amount === undefined) {
    return `${current}与${prior}金额未知，不当作 0；变化归因待补充`
  }
  const raw = String(comparison.change_amount)
  const direction = { increase: '增加', decrease: '减少', unchanged: '持平' }[
    comparison.change_direction] || '变化'
  const changeText = direction === '持平'
    ? `${current}与${prior}持平`
    : `${current}比${prior}${direction} ${raw.startsWith('-') ? raw.slice(1) : raw} 元`
  const suffix = comparison.prior_source_label
    ? `（${prior}来源：${comparison.prior_source_label}）` : ''
  const attribution = comparison.attribution_status === 'pending'
    ? '；变化归因待补充'
    : (comparison.component_changes || []).length
      ? `；组成项变化 ${comparison.component_changes.length} 项` : ''
  return `${changeText}${suffix}${attribution}`
}

export function traceComparisonLines(trace) {
  const comparison = trace?.comparison
  if (!comparison) return ['- 变化解释待补充']
  if (comparison.available === false) {
    return [`- ${comparison.reason || '变化解释待补充'}`]
  }
  const current = comparison.current_label || '本期'
  const prior = comparison.prior_label || '上期'
  const lines = [
    `- 对比口径：${comparison.basis_label || '对比'}；${current} ${moneyOrPending(comparison.current_amount)}，`
      + `${prior} ${moneyOrPending(comparison.prior_amount)}，变化 ${moneyOrPending(comparison.change_amount)}`,
  ]
  if (comparison.prior_source_label) {
    lines.push(`- ${prior}来源：${comparison.prior_source_label}`
      + `${comparison.prior_period ? `（${comparison.prior_period}）` : ''}`)
  }
  for (const item of comparison.component_changes || []) {
    lines.push(`- 组成项变化：${item.label || item.account_code || '未命名'}`
      + ` ${moneyOrPending(item.prior_amount)} → ${moneyOrPending(item.current_amount)}`
      + `（变化 ${moneyOrPending(item.change_amount)}）`)
  }
  if (comparison.unexplained_change !== null && comparison.unexplained_change !== undefined) {
    lines.push(`- 未解释变化：${comparison.unexplained_change} 元（单列，不自动凑平）`)
  }
  lines.push(`- 归因：${comparison.attribution_note || '变化归因待补充'}`)
  for (const item of comparison.historical || []) {
    lines.push(`- 历史报表原件 #${item.evidence_id ?? '—'}：external ${moneyOrPending(item.external_amount)}`
      + ` / saved ${moneyOrPending(item.saved_amount)} / current ${moneyOrPending(item.current_amount)}`
      + `，差额 ${moneyOrPending(item.difference)}（历史衔接差异，不进入本期利润）`)
  }
  if (comparison.historical_note) lines.push(`- ${comparison.historical_note}`)
  return lines
}

export function traceRuleIds(trace) {
  const ids = []
  for (const rule of trace?.rules || []) {
    const id = rule?.id
    if (!id || id === 'RULE-PENDING' || id === 'RULE-CONFLICT' || ['missing','conflict'].includes(rule.status)) continue
    if (!ids.includes(id)) ids.push(id)
  }
  return ids
}

export function extractRuleWhy(body) {
  const text = String(body || '').trim()
  if (!text) return ''
  const sentences = text.split(/[\n。；;]+/).map(part => part.trim()).filter(Boolean)
  const matched = sentences.filter(sentence =>
    RULE_WHY_MARKERS.some(marker => sentence.includes(marker)))
  return matched.length ? `${matched.join('；')}。` : ''
}

export function ruleImpactText(links, enums) {
  if (!Array.isArray(links) || !links.length) return '规则未关联目标，无法推导填错影响'
  const parts = []
  for (const link of links) {
    const key = String(link?.target_key ?? '')
    if (link?.target_type === 'report_line') {
      const [statement, line] = key.split(':')
      parts.push(`${SHORT_STATEMENT_LABELS[statement] || statement}第${line}行`)
    } else if (link?.target_type === 'account') {
      parts.push(`科目 ${key}`)
    } else if (link?.target_type === 'tax_type') {
      parts.push(`税种 ${knowledgeTaxTypeLabel(key, enums)}`)
    } else if (link?.target_type === 'business_scene') {
      parts.push(`业务场景 ${key}`)
    } else if (link?.target_type) {
      parts.push(`${link.target_type} ${key}`)
    }
  }
  return parts.length ? `影响 ${parts.join('、')}` : '规则未关联目标，无法推导填错影响'
}

export function componentTaxText(component, trace) {
  const ids = component?.tax_rule_ids || []
  if (ids.length) return `已引用税种规则：${ids.join('、')}（口径见规则正文）`
  const lineIds = trace?.tax_rule_ids || []
  if (lineIds.length) return `本行税种规则：${lineIds.join('、')}（口径见规则正文）`
  return '口径待核实（未找到税种规则，不推定抵扣或申报口径）'
}

export function ruleGapText(rule, detail) {
  return detail?.gap_reason || rule?.gap_reason || '知识库没有该规则/报表行的生效规则'
}

function briefNote(value, max = 2000) {
  const text = String(value ?? '').replace(/[\r\n]+/g, ' ').trim()
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

export function collectTraceSourceRefs(trace, limit = 50, enums = null) {
  const refs = []
  const seen = new Set()
  const push = ref => {
    const key = `${ref.source_type}|${ref.source_id ?? ''}|${ref.note ?? ''}`
    if (seen.has(key)) return
    seen.add(key)
    refs.push(ref)
  }
  for (const link of trace?.source_links || []) {
    push({
      source_type: link.source_type,
      source_id: link.source_id ?? null,
      role: 'evidence',
      amount: link.amount ?? null,
      period: link.period ?? null,
      as_of: link.as_of ?? null,
      verification: link.verification || 'unverified',
      note: briefNote(link.note || '报表行级来源'),
    })
  }
  for (const component of trace?.components || []) {
    const prefix = component.label ? `${component.label}：` : ''
    for (const source of component.sources || []) {
      push({
        source_type: source.source_type,
        source_id: source.source_id ?? null,
        role: 'evidence',
        amount: source.amount ?? null,
        period: source.period ?? null,
        as_of: null,
        verification: source.verification || 'unverified',
        note: briefNote(`${prefix}${source.note || sourceRefLabel(source.source_type, enums)}`),
      })
    }
  }
  if (trace?.version_id) {
    push({
      source_type: 'report_version', source_id: String(trace.version_id),
      role: 'baseline', verification: 'system_query', note: '固定报表版本',
    })
  }
  return { refs: refs.slice(0, limit), truncated: refs.length > limit }
}

export function buildTraceDraftPayload(trace, options = {}) {
  if (!trace?.statement || !trace?.line?.code) {
    throw new Error('缺少报表行定位，无法生成说明草稿')
  }
  const limit = Number.isInteger(options.sourceLimit) ? options.sourceLimit : 50
  const synthetic = Boolean(trace.synthetic_warning)
  const statementLabel = synthetic
    ? '内部校验'
    : (trace.statement_label || STATEMENT_LABELS[trace.statement] || trace.statement)
  const line = trace.line
  const rowPart = line.row ? `第${line.row}行` : ''
  const columnLabel = COLUMN_LABELS[trace.column] || trace.column || ''
  const position = synthetic
    ? `${statementLabel} · ${line.label || line.code}（${columnLabel}）`
    : `${statementLabel}${rowPart}${line.label || line.code}（${columnLabel}）`
  const { refs, truncated } = collectTraceSourceRefs(trace, limit, options.enums)
  const warningId = (trace.warnings || []).length === 1 ? trace.warnings[0].id : undefined
  const ruleIds = traceRuleIds(trace)
  const amountText = trace.amount === null || trace.amount === undefined ? '待确认' : `${trace.amount} 元`
  const unresolved = unexplainedBalanceText(trace)
  const componentLines = (trace.components || []).map(item => {
    const source = (item.sources || [])[0]
    const sourceText = source
      ? `；${source.note || sourceRefLabel(source.source_type, options.enums)}${source.period ? `（${source.period}）` : ''}`
      : ''
    return `- ${item.label} ${item.amount}${item.period ? `（${item.period}）` : ''}${sourceText}`
  })
  if (!componentLines.length) componentLines.push('- 无逐笔组成项（不能当作 0）')
  const unknownLines = (trace.unknowns || []).map(item =>
    `- ${item.item || item.code}：${item.message}${item.amount ? `（${item.amount} 元）` : ''}`)
  const pendingRule = (trace.rules || []).find(rule => rule.id === 'RULE-PENDING' || rule.id === 'RULE-CONFLICT')
  const ruleLine = ruleIds.length ? ruleIds.join('、')
    : `规则待补充：${pendingRule?.gap_reason || '知识库没有该报表行的生效规则'}`
  const sourceSummary = traceSourceSummary(trace, options.enums)
  const comparisonLines = traceComparisonLines(trace)
  const plainLines = [
    `数字解释：${position}`,
    `涉及期间：${trace.period || '待确认'}`,
    `报表金额：${amountText}`,
    `未解释余额：${unresolved}`,
    `来源摘要：${sourceSummary}`,
    '组成项：', ...componentLines,
    '未知或未解释项：', ...(unknownLines.length ? unknownLines : ['- 无']),
    '变化解释：', ...comparisonLines,
    `规则依据：${ruleLine}`,
    `定位：${synthetic ? `内部校验 / ${line.code}` : `${trace.anchor_key || '待确认'} / ${trace.statement}:${line.code}`}`,
    ...(truncated ? [`来源较多，草稿只保留前 ${limit} 条；完整来源在数字下钻查看。`] : []),
    '处理口径：未解释余额单列，未知不当作 0；本说明不改账，确认不代表税务页面已接受。',
  ]
  const markdownLines = [
    '### 数字解释',
    `- 定位：${position}`,
    `- 涉及期间：${trace.period || '待确认'}`,
    `- 报表金额：${amountText}`,
    `- 未解释余额：${unresolved}`,
    `- 来源摘要：${sourceSummary}`, '',
    '### 组成项', ...componentLines, '',
    '### 未知或未解释项', ...(unknownLines.length ? unknownLines : ['- 无']), '',
    '### 变化解释', ...comparisonLines, '',
    '### 规则依据', `- ${ruleLine}`, '',
    ...(truncated ? [`> 来源较多，草稿只保留前 ${limit} 条；完整来源在数字下钻查看。`, ''] : []),
    '### 处理口径', '- 未解释余额单列，未知不当作 0；本说明不改账，确认不代表税务页面已接受。',
  ]
  return {
    target_key: `${trace.statement}:${line.code}`,
    title: (synthetic
      ? `${line.label || line.code}（${columnLabel}）数字解释`
      : `${statementLabel}${rowPart}${line.label || line.code}（${columnLabel}）数字解释`).slice(0, 200),
    body_plain: plainLines.join('\n'),
    body_markdown: markdownLines.join('\n'),
    rule_ids: ruleIds,
    source_refs: refs,
    ...(warningId ? { warning_id: warningId } : {}),
    ...(trace.anchor_key ? { anchor_key: trace.anchor_key } : {}),
    ...(trace.version_id ? { version_id: trace.version_id } : {}),
  }
}
