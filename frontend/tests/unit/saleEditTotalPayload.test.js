import { describe, it, expect } from 'vitest'
import { buildOrderPayload } from '../../src/constants/terminology'

// 销售单编辑：「自定义金额」留空/清空时不得把总额发给后端，否则会被当成锁定值反算单价。

const items = [{ product_id: 1, quantity: 12, unit_price: 100, tax_rate: 0.13 }]
const form = { has_invoice: true, notes: '', payment_status: 'unpaid' }

it('采购草稿只提交允许修改的字段，税率保留在明细行', () => {
  const payload = buildOrderPayload({
    orderType: 'purchase', includeDate: false, partnerId: 2, items,
    form: { ...form, tax_rate: 0.03, payment_method: 'company' },
  })
  expect(payload).toEqual({ supplier_id: 2, payment_method: 'company', notes: '', items })
})

describe('销售单编辑的自定义金额', () => {
  it('未填写自定义金额：请求体不含 total_price（自动计算）', () => {
    const payload = buildOrderPayload({
      orderType: 'sale',
      form: { ...form, total_price: null },
      items,
      partnerId: 1,
    })
    expect(JSON.parse(JSON.stringify(payload))).not.toHaveProperty('total_price')
  })

  it('显式填写自定义金额：请求体带上总额（锁定模式）', () => {
    const payload = buildOrderPayload({
      orderType: 'sale',
      form: { ...form, total_price: 1130 },
      items,
      partnerId: 1,
    })
    expect(payload.total_price).toBe(1130)
  })
})
