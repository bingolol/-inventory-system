import { describe, it, expect, vi } from 'vitest'
import { buildSaleInvoicePayload, buildPurchaseInvoicePayload } from '../../src/utils/saleInvoice'

// 口径：表单行单价 = 不含税单价（与 Product.sale_price_l3、后端 SaleItemCreate 一致）。
// 黄金参照：巧游真实发票——线切割维修 sale_price 495.05，1% 税率票面总额 500。
// 计算权已上收后端唯一真相源 utils/price.py（T3/#115）：口径真值由后端
// tests/unit/test_price.py 的黄金向量用 Decimal 锁定；本文件 mock 端点，
// 验证 payload 组装与行/整票两级分派正确。mock 按后端 HALF_UP 口径近似。
const halfUp2 = (v) => Math.round((v + Number.EPSILON) * 100) / 100

vi.mock('../../src/api/invoices', () => ({
  deriveAmounts: vi.fn(async (lines) => ({
    results: lines.map((line) => {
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
        if (line.mode === '含税合成') {
          const b = Number(line.amount_without_tax)
          const t = Number(line.tax_amount)
          return {
            amount_without_tax: b.toFixed(2),
            tax_amount: t.toFixed(2),
            amount_with_tax: halfUp2(b + t).toFixed(2),
          }
        }
        throw new Error(`mock 未实现的 mode: ${line.mode}`)
    }),
  })),
}))

describe('buildSaleInvoicePayload（不含税口径，计算权上收后端）', () => {
  const baseForm = {
    customer_name: '四川南山射钉紧固器材有限公司',
    invoice_no: 'INV-OUT-001',
    invoice_type: 'ordinary',
    tax_rate: 0.01,
    business_date: '2026-08-01',
    notes: '备注',
  }
  const accountName = '巧游电子'

  it('黄金用例：495.05 × 1% → 票面 500.00（复刻线切割维修真实发票）', async () => {
    const payload = await buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 40, quantity: 1, unit_price: 495.05 }],
    })

    expect(payload.direction).toBe('out')
    expect(payload.sale_order_action).toBe('auto_create')
    expect(payload.business_date).toBe('2026-08-01')
    expect(payload.counterparty_name).toBe('四川南山射钉紧固器材有限公司')
    expect(payload.buyer_name).toBe('四川南山射钉紧固器材有限公司')
    expect(payload.seller_name).toBe(accountName)

    expect(payload.amount_without_tax).toBe(495.05)
    expect(payload.tax_amount).toBeCloseTo(4.95, 2)
    expect(payload.amount_with_tax).toBeCloseTo(500.0, 2)

    expect(payload.items[0]).toEqual({
      product_id: 40,
      quantity: 1,
      unit_price: 495.05,
      tax_rate: 0.01,
      tax_amount: 4.95,
      amount_with_tax: 500,
    })
  })

  it('多行混合税率：逐行计税后聚合', async () => {
    const payload = await buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [
        { product_id: 40, quantity: 2, unit_price: 100, tax_rate: 0.13 },
        { product_id: 47, quantity: 1, unit_price: 20600, tax_rate: 0.06 },
      ],
    })
    // 不含税 = 200 + 20600；税额 = 26 + 1236；多税率整票摘要为空
    expect(payload.amount_without_tax).toBe(20800)
    expect(payload.tax_amount).toBe(1262)
    expect(payload.amount_with_tax).toBe(22062)
    expect(payload.tax_rate).toBeNull()
  })

  it('除不尽时按行四舍五入，税额闭合', async () => {
    const payload = await buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 1, quantity: 3, unit_price: 33.33 }],
    })
    // 行金额 99.99，行税 halfUp2(99.99×0.01)=1.00
    expect(payload.amount_without_tax).toBe(99.99)
    expect(payload.tax_amount).toBe(1.0)
    expect(payload.amount_with_tax).toBeCloseTo(100.99, 2)
    expect(payload.amount_with_tax - payload.amount_without_tax).toBeCloseTo(payload.tax_amount, 2)
  })

  it('表单税率缺省且行无税率时按 0 处理，不猜默认值', async () => {
    const payload = await buildSaleInvoicePayload({
      form: { ...baseForm, tax_rate: undefined },
      accountName,
      items: [{ product_id: 1, quantity: 1, unit_price: 10 }],
    })
    expect(payload.tax_rate).toBe(0)
    expect(payload.items[0].tax_rate).toBe(0)
    expect(payload.items[0].tax_amount).toBe(0)
    expect(payload.tax_amount).toBe(0)
    expect(payload.amount_with_tax).toBe(10)
  })
})

describe('buildPurchaseInvoicePayload（与销售同构）', () => {
  it('方向与采购动作正确', async () => {
    const payload = await buildPurchaseInvoicePayload({
      form: { invoice_no: 'INV-IN-001', invoice_type: 'special', tax_rate: 0.13, business_date: '2026-08-01', payment_method: 'company' },
      accountName: '巧游电子',
      supplierName: '供应商甲',
      items: [{ product_id: 1, quantity: 1, unit_price: 100 }],
    })
    expect(payload.direction).toBe('in')
    expect(payload.purchase_order_action).toBe('auto_create')
    expect(payload.business_date).toBe('2026-08-01')
    expect(payload.counterparty_name).toBe('供应商甲')
    expect(payload.payment_method).toBe('company')
    expect(payload.amount_with_tax).toBe(113)
  })
})

describe('6 位小数单价行恒等（H1 回归：单价不得截成 2 位）', () => {
  const form = { invoice_no: 'INV-6DEC', tax_rate: 0.01, business_date: '2026-11-11', payment_method: 'company' }

  it('单价 12.3456 全精度下发，后端重算行净额后行三件套仍平', async () => {
    const payload = await buildPurchaseInvoicePayload({
      form,
      accountName: '测试账本',
      supplierName: '供应商甲',
      items: [{ product_id: 7, quantity: 10, unit_price: 12.3456 }],
    })
    const line = payload.items[0]
    // 截断成 12.35 会造成行净额 123.50 + 税额 1.23 ≠ 含税 124.69（实测报告 H1）
    expect(line.unit_price).toBe(12.3456)
    // 后端按 数量×单价 重算：10 × 12.3456 = 123.456 → HALF_UP 123.46
    const netRecalc = halfUp2(10 * line.unit_price)
    expect(netRecalc).toBe(123.46)
    expect(netRecalc + Number(line.tax_amount)).toBeCloseTo(Number(line.amount_with_tax), 2)
    expect(Number(line.tax_amount)).toBeCloseTo(1.23, 2)
    expect(Number(line.amount_with_tax)).toBeCloseTo(124.69, 2)
  })

  it('整票三件套自洽', async () => {
    const payload = await buildSaleInvoicePayload({
      form: { ...form, customer_name: '客户乙' },
      accountName: '测试账本',
      items: [{ product_id: 7, quantity: 10, unit_price: 12.3456 }],
    })
    expect(payload.amount_without_tax).toBe(123.46)
    expect(payload.amount_without_tax + payload.tax_amount).toBeCloseTo(payload.amount_with_tax, 2)
  })
})
