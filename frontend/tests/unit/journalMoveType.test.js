import { describe, expect, it } from 'vitest'
import { journalMoveTypeLabel, journalMoveTypeOptions } from '../../src/utils/journalMoveType'

describe('凭证种类展示', () => {
  it('列表、明细与筛选共用名称，每个选项保留服务端类型值', () => {
    expect(journalMoveTypeOptions[0]).toEqual({ value: '', label: '全部' })
    for (const { value, label } of journalMoveTypeOptions.slice(1)) {
      expect(journalMoveTypeLabel(value)).toBe(label)
    }
    expect(journalMoveTypeLabel('personal_advance_repayment')).toBe('个人垫付还款')
    expect(journalMoveTypeLabel('manual')).toBe('手工或调整凭证')
    expect(journalMoveTypeLabel('tax_income_prior_year_close_reversal')).toBe('以前年度损益结转冲回')
  })

  it('明确区分空值和未知值，不猜种类、保留未知原码', () => {
    expect(journalMoveTypeLabel(null)).toBe('—')
    expect(journalMoveTypeLabel('')).toBe('—')
    expect(journalMoveTypeLabel('future_voucher_code')).toBe('未识别类型（future_voucher_code）')
    expect(journalMoveTypeLabel('constructor')).toBe('未识别类型（constructor）')
  })
})
