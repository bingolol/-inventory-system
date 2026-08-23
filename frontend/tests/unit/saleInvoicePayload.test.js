import { describe, it, expect } from 'vitest'
import { buildSaleInvoicePayload } from '../../src/utils/saleInvoice'

// 对齐后端 InvoiceQuickCreate（POST /api/invoices/quick）：
// - items[].unit_price 为不含税单价（6 位小数）
// - tax_amount 为外部输入，前端按价税分离一次算出（BR-27 允许边界侧 split 一次）
// - 销项必填 sale_order_action='auto_create'
describe('buildSaleInvoicePayload', () => {
  const baseForm = {
    customer_name: '老张',
    invoice_no: 'INV-OUT-001',
    invoice_type: 'ordinary',
    tax_rate: 0.13,
    business_date: '2026-08-01',
    notes: '备注',
  }
  const accountName = '测试账本公司'

  it('单行整数价格：正确价税分离并生成不含税行单价', () => {
    const payload = buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 1, quantity: 2, unit_price: 113 }],
    })

    expect(payload.direction).toBe('out')
    expect(payload.sale_order_action).toBe('auto_create')
    expect(payload.counterparty_name).toBe('老张')
    expect(payload.buyer_name).toBe('老张')
    expect(payload.seller_name).toBe(accountName)
    expect(payload.issue_date).toBe('2026-08-01')
    expect(payload.invoice_no).toBe('INV-OUT-001')

    expect(payload.amount_with_tax).toBe(226.0)
    expect(payload.amount_without_tax).toBe(200.0)
    expect(payload.tax_amount).toBeCloseTo(26.0, 2)

    expect(payload.items).toHaveLength(1)
    expect(payload.items[0]).toEqual({
      product_id: 1,
      quantity: 2,
      unit_price: 100, // 不含税
      tax_rate: 0.13,
    })
  })

  it('除不尽时：按行两位小数聚合，税额 = 含税 - 不含税 恒等闭合', () => {
    const payload = buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [{ product_id: 1, quantity: 3, unit_price: 33.33 }],
    })
    // 行含税 99.99；行不含税 = 3 × round6(33.33/1.01) = 3 × 33.000000 ≈ 99.00
    expect(payload.amount_with_tax).toBeCloseTo(99.99, 2)
    expect(payload.amount_with_tax - payload.amount_without_tax).toBeCloseTo(payload.tax_amount, 2)
    expect(payload.amount_without_tax).toBeGreaterThan(0)
    expect(payload.amount_without_tax).toBeLessThan(payload.amount_with_tax)
  })

  it('多行混合税率：逐行各自分离', () => {
    const payload = buildSaleInvoicePayload({
      form: baseForm,
      accountName,
      items: [
        { product_id: 1, quantity: 1, unit_price: 113, tax_rate: 0.13 },
        { product_id: 2, quantity: 1, unit_price: 101, tax_rate: 0.01 },
      ],
    })
    // 行1不含税100 + 行2不含税100 = 200
    expect(payload.amount_without_tax).toBeCloseTo(200.0, 2)
    expect(payload.amount_with_tax).toBeCloseTo(214.0, 2)
    expect(payload.tax_amount).toBeCloseTo(14.0, 2)
    expect(payload.items[0].unit_price).toBe(100)
    expect(payload.items[1].tax_rate).toBe(0.01)
  })

  it('表单税率缺省到行税率', () => {
    const payload = buildSaleInvoicePayload({
      form: { ...baseForm, tax_rate: undefined },
      accountName,
      items: [{ product_id: 1, quantity: 1, unit_price: 10 }],
    })
    expect(payload.items[0].tax_rate).toBe(0) // 无税率按 0 处理，不猜默认值
  })
})
