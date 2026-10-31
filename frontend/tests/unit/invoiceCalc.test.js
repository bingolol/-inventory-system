import { describe, it, expect, vi } from 'vitest'
import { calculateInvoiceAmounts } from '../../src/utils/invoiceCalc'

// 计算权在后端唯一真相源 utils/price.py（T3/#115）：口径真值由后端
// tests/unit/test_price.py 的 Decimal 用例锁定；本文件 mock 端点，
// 验证分派正确与零值防御，mock 替身按后端 HALF_UP 口径近似实现。
const halfUp2 = (v) => Math.round((v + Number.EPSILON) * 100) / 100

vi.mock('../../src/api/invoices', () => ({
  deriveAmounts: vi.fn(async (lines) => ({
    data: {
      results: lines.map((line) => {
        if (line.mode === '价税合计') {
          const a = Number(line.amount_with_tax)
          const r = Number(line.tax_rate)
          const without = halfUp2(a / (1 + r))
          const tax = halfUp2(a - without)
          return {
            amount_without_tax: without.toFixed(2),
            tax_amount: tax.toFixed(2),
            amount_with_tax: a.toFixed(2),
          }
        }
        if (line.mode === '不含税金额') {
          const b = Number(line.amount_without_tax)
          const r = Number(line.tax_rate)
          const tax = halfUp2(b * r)
          return {
            amount_without_tax: b.toFixed(2),
            tax_amount: tax.toFixed(2),
            amount_with_tax: halfUp2(b + tax).toFixed(2),
          }
        }
        throw new Error(`mock 未实现的 mode: ${line.mode}`)
      }),
    },
  })),
}))

describe('calculateInvoiceAmounts（计算权上收后端）', () => {
  describe('价税合计 mode', () => {
    it('正常计算价税合计 → 不含税金额和税额', async () => {
      const r = await calculateInvoiceAmounts(10100, 0, 0.01, '价税合计')
      expect(r.amount_without_tax).toBe(10000)
      expect(r.tax_amount).toBe(100)
      expect(r.amount_with_tax).toBe(10100)
    })

    it('handle NaN input → return zeros', async () => {
      const r = await calculateInvoiceAmounts(NaN, 0, 0.01, '价税合计')
      expect(r.amount_without_tax).toBe(0)
      expect(r.tax_amount).toBe(0)
      expect(r.amount_with_tax).toBe(0)
    })

    it('handle undefined input → return zeros', async () => {
      const r = await calculateInvoiceAmounts(undefined, 0, 0.01, '价税合计')
      expect(r.amount_without_tax).toBe(0)
    })

    it('handle null input → return zeros', async () => {
      const r = await calculateInvoiceAmounts(null, 0, 0.01, '价税合计')
      expect(r.amount_without_tax).toBe(0)
    })

    it('handle empty string → return zeros', async () => {
      const r = await calculateInvoiceAmounts('', 0, 0.01, '价税合计')
      expect(r.amount_without_tax).toBe(0)
    })

    it('handle NaN taxRate → treated as 0% tax', async () => {
      const r = await calculateInvoiceAmounts(10100, 0, NaN, '价税合计')
      expect(r.amount_without_tax).toBe(10100)
      expect(r.tax_amount).toBe(0)
      expect(r.amount_with_tax).toBe(10100)
    })
  })

  describe('不含税金额 mode', () => {
    it('正常计算不含税金额 → 税额和价税合计', async () => {
      const r = await calculateInvoiceAmounts(0, 10000, 0.01, '不含税金额')
      expect(r.amount_without_tax).toBe(10000)
      expect(r.tax_amount).toBe(100)
      expect(r.amount_with_tax).toBe(10100)
    })

    it('handle NaN input → return zeros', async () => {
      const r = await calculateInvoiceAmounts(0, NaN, 0.01, '不含税金额')
      expect(r.amount_without_tax).toBe(0)
      expect(r.tax_amount).toBe(0)
      expect(r.amount_with_tax).toBe(0)
    })
  })

  it('handle invalid mode → return zeros', async () => {
    const r = await calculateInvoiceAmounts(100, 0, 0.01, 'invalid')
    expect(r.amount_without_tax).toBe(0)
    expect(r.tax_amount).toBe(0)
    expect(r.amount_with_tax).toBe(0)
  })

  it('rounds to 2 decimal places', async () => {
    const r = await calculateInvoiceAmounts(101.1, 0, 0.03, '价税合计')
    expect(r.amount_without_tax).toBe(98.16)
    expect(r.tax_amount).toBe(2.94)
    expect(r.amount_with_tax).toBe(101.1)
  })
})
