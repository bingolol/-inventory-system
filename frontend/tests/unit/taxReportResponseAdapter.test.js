import { describe, expect, it, vi } from 'vitest'

vi.mock('../../src/api/index', () => ({ default: { get: vi.fn() } }))
import { fromTaxReport } from '../../src/api/invoices'

describe('增值税月/季报真实金额与依据说明契约', () => {
  it.each([{month: 6}, {quarter: 2}])('保留真实应缴和文字依据，不新增无来源别名 %o', period => {
    const source = {
      year: 2026, ...period, output_tax_l1: '3.00', input_tax_l1: '0.00',
      tax_payable: '0.00', tax_payable_basis: '按实际申报周期测算',
    }
    const result = fromTaxReport(source)
    expect(result.output_tax).toBe(3)
    expect(result.input_tax).toBe(0)
    expect(result.tax_payable).toBe('0.00')
    expect(result.tax_payable_basis).toBe('按实际申报周期测算')
    expect(result).not.toHaveProperty('vat_payable_basis')
    expect(source).not.toHaveProperty('output_tax')
  })

  it('缺证不填零，不读取申报快照专属旧字段', () => {
    const result = fromTaxReport({vat_payable_l1: '999'})
    expect(result.output_tax).toBeNull()
    expect(result.input_tax).toBeNull()
    expect(result).not.toHaveProperty('tax_payable')
    expect(result).not.toHaveProperty('tax_payable_basis')
    expect(result).not.toHaveProperty('vat_payable_basis')
    expect(fromTaxReport(null)).toBeNull()
  })
})
