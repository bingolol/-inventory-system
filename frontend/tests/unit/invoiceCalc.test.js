import { beforeEach, describe, it, expect, vi } from 'vitest'
import { deriveAmounts } from '../../src/api/invoices'
import { calculateInvoiceAmounts } from '../../src/utils/invoiceCalc'

// 计算权在后端唯一真相源 utils/price.py（T3/#115）：口径真值由后端
// tests/unit/test_price.py 的 Decimal 用例锁定；本文件 mock 端点，
// 验证分派正确与零值防御，mock 替身按后端 HALF_UP 口径近似实现。
const halfUp2 = (v) => Math.round((v + Number.EPSILON) * 100) / 100

vi.mock('../../src/api/invoices', () => ({
  deriveAmounts: vi.fn(async (lines) => ({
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
  })),
}))

describe('calculateInvoiceAmounts（计算权上收后端）', () => {
  beforeEach(() => vi.clearAllMocks())

  it.each([
    [113, 999, '价税合计', { mode: '价税合计', amount_with_tax: 113, tax_rate: 0.13 }],
    [999, 100, '不含税金额', { mode: '不含税金额', amount_without_tax: 100, tax_rate: 0.13 }],
  ])('所选口径只发送一次实际单行请求且保留三金额', async (gross, net, mode, expected) => {
    expect(await calculateInvoiceAmounts(gross, net, 0.13, mode)).toEqual({
      amount_without_tax: 100, tax_amount: 13, amount_with_tax: 113,
    })
    expect(deriveAmounts).toHaveBeenCalledTimes(1)
    expect(deriveAmounts).toHaveBeenCalledWith([expected])
  })

  it.each([
    [0, 999, '价税合计'], [-1, 999, '价税合计'], ['bad', 999, '价税合计'],
    [999, 0, '不含税金额'], [999, -1, '不含税金额'], [999, NaN, '不含税金额'],
    [113, 100, 'invalid'],
  ])('无效所选口径不借另一分支金额也不请求后端', async (gross, net, mode) => {
    expect(await calculateInvoiceAmounts(gross, net, 0.13, mode)).toEqual({
      amount_without_tax: 0, tax_amount: 0, amount_with_tax: 0,
    })
    expect(deriveAmounts).not.toHaveBeenCalled()
  })

  it('后端失败不伪造零值或本地金额', async () => {
    deriveAmounts.mockRejectedValueOnce(new Error('实际服务不可用'))
    await expect(calculateInvoiceAmounts(113, 0, 0.13, '价税合计')).rejects.toThrow('实际服务不可用')
    expect(deriveAmounts).toHaveBeenCalledTimes(1)
  })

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
