import { describe, expect, it } from 'vitest'
import {
  buildTraceParams, fillSourceText, reportTraceAmount, reportTraceTitle,
} from '../../src/utils/reportFill'

describe('报表页数字下钻工具', () => {
  it('点击报表单元格时带表名、行次、列和锚点', () => {
    const params = buildTraceParams('balance_sheet', { line_no: 4 }, 'end_amount',
      'quarterly:2026-07-01:2026-09-30')
    expect(params).toEqual({
      anchor_key: 'quarterly:2026-07-01:2026-09-30',
      statement: 'balance_sheet',
      line: 'BS-4',
      column: 'end_amount',
    })
  })

  it('抽屉标题显示表名、行次、列和期间', () => {
    const title = reportTraceTitle({
      statement: 'income_statement',
      line: { row: 1, label: '一、营业收入', code: 'IS-1' },
      column: 'period_amount',
      period: '2026-07-01~2026-09-30',
    })
    expect(title).toBe('利润表（会小企02表） · 第1行 一、营业收入 · 本期 · 2026-07-01~2026-09-30')
    expect(reportTraceTitle(null)).toBe('数字下钻')
  })

  it('照填清单无行级来源时提示下钻，不写成无来源或 0', () => {
    expect(fillSourceText({
      value_status: 'known', source_summary: '报表汇总，无逐笔来源', source_links: [],
    })).toBe('下钻查看逐笔来源')
    expect(fillSourceText({
      value_status: 'known', source_summary: '凭证收入（2026-09-10）',
      source_links: [{ source_type: 'account_move', source_id: 1 }],
    })).toBe('凭证收入（2026-09-10）')
    expect(fillSourceText({
      value_status: 'pending', source_summary: '待确认', source_links: [],
    })).toBe('待确认')
  })

  it('没有组成项时金额不显示成 0', () => {
    expect(reportTraceAmount({
      amount: '0.00', coverage_status: 'unknown', components: [],
    })).toBe('待确认')
    expect(reportTraceAmount({
      amount: '0.00', coverage_status: 'complete', components: [{ amount: '0.00' }],
    })).toBe('0.00')
    expect(reportTraceAmount(null)).toBe('待确认')
  })
})
