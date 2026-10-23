import { describe, it, expect } from 'vitest'
import { keepHeaderClearItems } from '../../src/utils/orderFormReset'

// A2 连续录单："保存并新增"后表单只清明细行，保留客户/日期/税率等表头字段
describe('keepHeaderClearItems', () => {
  const filled = {
    id: null,
    customer_name: '老张',
    tax_rate: 0.01,
    business_date: '2026-08-01',
    invoice_no: '',
    invoice_type: 'ordinary',
    payment_status: 'unpaid',
    notes: '',
    total_price: 226,
    items: [
      { product_id: 1, quantity: 2, unit_price: 113 },
      { product_id: 2, quantity: 1, unit_price: 50 },
    ],
  }

  it('明细行重置为一行空白行，发票号码清空（连续录单防重号）', () => {
    const next = keepHeaderClearItems({ ...filled, invoice_no: 'INV-OUT-001' })
    expect(next.items).toEqual([{ product_id: null, quantity: 1, unit_price: 0 }])
    expect(next.total_price).toBeNull()
    expect(next.invoice_no).toBe('')
  })

  it('保留表头字段（客户/日期/税率/发票类型）', () => {
    const next = keepHeaderClearItems(filled)
    expect(next.customer_name).toBe('老张')
    expect(next.business_date).toBe('2026-08-01')
    expect(next.tax_rate).toBe(0.01)
    expect(next.invoice_type).toBe('ordinary')
  })

  it('不修改原对象', () => {
    keepHeaderClearItems(filled)
    expect(filled.items).toHaveLength(2)
    expect(filled.total_price).toBe(226)
  })
})
