import { describe, expect, it, vi } from 'vitest'

vi.mock('../../src/api/index', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}))

import {
  formVersionForPeriodStart, formVersionLabel, fromVatForm2027,
} from '../../src/api/taxDeclaration'

describe('申报表版本标注', () => {
  it('三态：新表 / 旧表 / 版本未记录', () => {
    expect(formVersionLabel('2027')).toBe('新表（2027 版）')
    expect(formVersionLabel('2026')).toBe('旧表（2026 版）')
    // 存量快照没记录过版本，不能断言是旧表
    expect(formVersionLabel(null)).toBe('版本未记录')
    expect(formVersionLabel(undefined)).toBe('版本未记录')
  })

  it('按属期起始日提示适用版本，边界精确到 2027-01-01', () => {
    expect(formVersionForPeriodStart('2026-12-31')).toBe('2026')
    expect(formVersionForPeriodStart('2027-01-01')).toBe('2027')
    expect(formVersionForPeriodStart('2026-10-01')).toBe('2026')
    expect(formVersionForPeriodStart(null)).toBeNull()
  })
})

describe('新表结构归一', () => {
  const form = {
    form_version: '2027',
    general: {
      values: { '0A00': 100000, '0B01': 13000 },
      gaps: [
        { row: '0B09', column: 'general', reason: '本账套无加计抵减业务事实' },
        { row: '0A00a', column: 'general', reason: '未采集销售渠道' },
      ],
    },
    immediate_refund: {
      values: {},
      gaps: [
        { row: '0B01', column: 'immediate_refund', reason: '无即征即退业务' },
      ],
    },
  }

  it('有数值的行次按金额渲染', () => {
    const out = fromVatForm2027(form)
    const row = out.rows.find(r => r.row === '0A00')
    expect(row.amount).toBe(100000)
    expect(row.gapReason).toBeNull()
  })

  it('缺口行次显示「不适用」而不是 0', () => {
    const out = fromVatForm2027(form)
    const gap = out.rows.find(r => r.row === '0B09')
    expect(gap).toBeDefined()
    // 核心：缺口绝不能是 0，0 会被读成「申报了 0 元」
    expect(gap.amount).toBeNull()
    expect(gap.amount).not.toBe(0)
    expect(gap.display).toBe('不适用')
    expect(gap.gapReason).toContain('加计抵减')
  })

  it('缺口都带原因，不出现无理由的空行', () => {
    const out = fromVatForm2027(form)
    for (const row of out.rows) {
      if (row.amount === null) {
        expect(row.gapReason, `${row.row} 缺口缺原因`).toBeTruthy()
      }
    }
  })

  it('只取一般项目列进主表行，即征即退缺口单列', () => {
    const out = fromVatForm2027(form)
    expect(out.rows.every(r => r.column === 'general')).toBe(true)
    expect(out.immediateRefundGaps).toHaveLength(1)
    expect(out.immediateRefundGaps[0].reason).toContain('即征即退')
  })

  it('同一行次既有数值又有缺口时以数值为准（防御后端重叠）', () => {
    const overlapping = {
      form_version: '2027',
      general: {
        values: { '0B01': 500 },
        gaps: [{ row: '0B01', column: 'general', reason: '不该出现' }],
      },
      immediate_refund: { values: {}, gaps: [] },
    }
    const out = fromVatForm2027(overlapping)
    const rows = out.rows.filter(r => r.row === '0B01')
    expect(rows).toHaveLength(1)
    expect(rows[0].amount).toBe(500)
  })

  it('无新表结构时返回 null', () => {
    expect(fromVatForm2027(null)).toBeNull()
    expect(fromVatForm2027(undefined)).toBeNull()
  })
})
