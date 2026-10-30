import { describe, it, expect } from 'vitest'
import { buildSaleInvoicePayload } from '../../src/utils/saleInvoice'

// 口径：表单行单价 = 不含税单价（与 Product.sale_price_l3、后端 SaleItemCreate 一致）。
// 黄金参照：巧游真实发票——线切割维修 sale_price 495.05，1% 税率票面总额 500。
describe('buildSaleInvoicePayload（不含税口径）', () => {
  const baseForm = {
    customer_name: '四川南山射钉紧固器材有限公司',
    invoice_no: 'INV-OUT-001',
    invoice_type: 'ordinary',
    tax_rate: 0.01,
    business_date: '2026-08-01',
    notes: '备注',
  }
  const accountName = '巧游电子'

  it('黄金用例：495.05 × 1% → 票面 500.00（复刻线切割维修真实发票）', () => {
    const payload = buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 40, quantity: 1, unit_price: 495.05 }],
    })

    expect(payload.direction).toBe('out')
    expect(payload.sale_order_action).toBe('auto_create')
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

  it('多行混合税率：逐行计税后聚合', () => {
    const payload = buildSaleInvoicePayload({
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

  it('除不尽时按行四舍五入，税额闭合', () => {
    const payload = buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 1, quantity: 3, unit_price: 33.33 }],
    })
    // 行金额 99.99，行税 round2(99.99×0.01)=1.00
    expect(payload.amount_without_tax).toBe(99.99)
    expect(payload.tax_amount).toBe(1.0)
    expect(payload.amount_with_tax).toBeCloseTo(100.99, 2)
    expect(payload.amount_with_tax - payload.amount_without_tax).toBeCloseTo(payload.tax_amount, 2)
  })

  it('表单税率缺省且行无税率时按 0 处理，不猜默认值', () => {
    const payload = buildSaleInvoicePayload({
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
