import { describe, expect, it } from 'vitest'
import {
  buildRowOptions, decisionPayload, displayAmount, fillRowsToTsv, filterFillRows,
  oldToNew, plainToMarkdown, suggestionLabel, warningImportPayload,
} from '../../src/utils/reportFill'

const report = {
  period_start: '2026-07-01',
  period_end: '2026-09-30',
  balance_sheet: [{ line_no: 4, name: '应收账款' }],
  income_statement: [{ line_no: 1, name: '一、营业收入' }],
  cash_flow_statement: [{ line_no: 1, name: '销售产成品、商品、提供劳务收到的现金' }],
}

const rows = [
  {
    statement: 'income_statement', statement_label: '利润表（会小企02表）', line_no: 1,
    line_code: 'IS-1', name: '一、营业收入', column: 'period_amount', column_label: '本期',
    unit: '元', suggested_value: '1000.00', value_status: 'known', old_value: '900.00',
    difference: '100.00', changed: true, source_summary: '凭证收入（2026-09-10）',
    reason: '较版本1：900.00 → 1000.00', has_warning: false, pending: false,
  },
  {
    statement: 'income_statement', statement_label: '利润表（会小企02表）', line_no: 15,
    line_code: 'IS-15', name: '其中：开办费', column: 'period_amount', column_label: '本期',
    unit: '元', suggested_value: null, value_status: 'pending', old_value: null,
    difference: null, changed: false, source_summary: '待确认',
    reason: '待确认：金额未知', has_warning: true, pending: true,
  },
]

describe('照填清单工具', () => {
  it('复制为 TSV 时包含表头并清理制表符和换行', () => {
    const dirty = [{ ...rows[0], name: '营业收入\t含换行\n项目', reason: '理由\r\n第二行' }]
    const tsv = fillRowsToTsv(dirty, report)
    const lines = tsv.split('\n')
    expect(lines[0]).toBe('表名\t属期\t行次\t项目\t列名\t单位\t建议值\t来源\t旧值\t新值\t理由')
    expect(lines[1]).toContain('2026-07-01 至 2026-09-30')
    expect(lines[1]).toContain('营业收入 含换行 项目')
    expect(lines[1]).toContain('理由 第二行')
    expect(lines[1].split('\t')).toHaveLength(11)
  })

  it('待确认值不显示为 0', () => {
    expect(displayAmount(null)).toBe('待确认')
    expect(displayAmount('')).toBe('待确认')
    expect(displayAmount('1000')).toBe('1,000.00')
    expect(oldToNew(rows[1], true)).toBe('待确认 → 待确认')
    expect(oldToNew(rows[0], false)).toBe('—')
  })

  it('按报表、状态和关键词筛选', () => {
    expect(filterFillRows(rows, { statement: 'income_statement' })).toHaveLength(2)
    expect(filterFillRows(rows, { statement: 'balance_sheet' })).toHaveLength(0)
    expect(filterFillRows(rows, { status: 'changed' })).toHaveLength(1)
    expect(filterFillRows(rows, { status: 'pending' })[0].line_code).toBe('IS-15')
    expect(filterFillRows(rows, { status: 'warning' })[0].line_code).toBe('IS-15')
    expect(filterFillRows(rows, { keyword: 'IS-1' })[0].line_code).toBe('IS-1')
    expect(filterFillRows(rows, { keyword: '开办费' })[0].line_code).toBe('IS-15')
  })

  it('报表行选项带前缀且覆盖三张表', () => {
    const options = buildRowOptions(report)
    expect(options.map(option => option.value)).toEqual(['BS-4', 'IS-1', 'CF-1'])
    expect(options[1].label).toContain('第1行')
    expect(options[1].name).toBe('一、营业收入')
  })

  it('导入载荷强制待确认、空值保持未知', () => {
    const payload = warningImportPayload([
      { row_code: 'IS-1', column_code: 'cumulative_amount', field_label: '营业收入',
        current_value: '1000', expected_value: '', unit: '元', source_text: '原文',
        category: 'must_fix', suggested_category: 'must_fix' },
      { row_code: '', column_code: 'period_amount', current_value: '1' },
    ], {
      source: 'external_tax_page', report_type: 'quarterly',
      period_start: '2026-07-01', period_end: '2026-09-30',
      anchor_key: 'quarterly:2026-07-01:2026-09-30', source_url: 'https://example.invalid',
      source_date: '2026-10-27',
    })
    expect(payload.items).toHaveLength(1)
    expect(payload.items[0].category).toBe('pending_confirm')
    expect(payload.items[0].expected_value).toBeNull()
    expect(payload.anchor_key).toBe('quarterly:2026-07-01:2026-09-30')
    expect(payload.source_url).toBe('https://example.invalid')
  })

  it('决定载荷携带指纹、版本、证据和规则编号', () => {
    const warning = {
      id: 7, fingerprint: 'a'.repeat(64), decision_revision: 2,
    }
    const payload = decisionPayload(warning, {
      decision: 'verify', reason: '核对上期来源',
      evidence_note: '外部截图', rule_ids: 'RULE-1, RULE-2',
    })
    expect(payload).toMatchObject({
      warning_id: 7, expected_revision: 2, expected_fingerprint: 'a'.repeat(64),
      decision: 'verify', reason: '核对上期来源', rule_ids: ['RULE-1', 'RULE-2'],
    })
    expect(payload.evidence_refs[0]).toMatchObject({
      source_type: 'user_statement', verification: 'user_stated', note: '外部截图',
    })
  })

  it('纯文本转正文格式保留逐行内容', () => {
    expect(plainToMarkdown('第一行\n第二行\n\n第三行')).toBe('第一行  \n第二行  \n\n第三行')
  })

  it('只有未确认警告显示系统建议', () => {
    expect(suggestionLabel({ category: 'pending_confirm', suggested_category: 'verify' }))
      .toBe('建议需核实')
    expect(suggestionLabel({ category: 'verify', suggested_category: 'verify' })).toBe('')
    expect(suggestionLabel({ category: 'pending_confirm', suggested_category: '' })).toBe('')
  })
})
