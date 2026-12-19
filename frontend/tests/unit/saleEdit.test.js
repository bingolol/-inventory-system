import { describe, it, expect } from 'vitest'
import { useOrderForm } from '../../src/composables/useOrderForm'
import { saleEditPatch, saleLinesLocked } from '../../src/utils/saleEdit'

const sale = {
  id: 17, status: 'completed', has_invoice: false, source_type: 'no_invoice',
  notes: '送货', image_url: '', customer_name: '门店',
  items: [{ product_id: 8, quantity: 1, unit_price: '223.76', gross_unit_price: '226', tax_rate: '0.01' }]
}

function edit(row = sale) {
  const state = useOrderForm({ orderType: 'sale', autoFillPrice: true })
  state.setEditForm(row, { notes: row.notes, image_url: '', customer_name: row.customer_name })
  return state
}

describe('销售单明细编辑', () => {
  it('改数量只传含税单价、商品和数量，不回传旧收款状态或总额', () => {
    const state = edit()
    const form = state.editForm.value
    form.items[0].quantity = 5
    expect(state.editOrderTotal.value).toBe(1130)
    expect(saleEditPatch(form)).toEqual({ items: [{ product_id: 8, quantity: 5, gross_unit_price: 226 }] })
  })
  it('换商品后必须填成交价，清空列表不能作废', () => {
    const state = edit()
    const form = state.editForm.value
    form.items[0].product_id = 9
    state.onEditItemProductChange(0)
    expect(form.items[0].gross_unit_price).toBeNull()
    expect(() => saleEditPatch(form)).toThrow(/含税/)
    form.items = []
    expect(() => saleEditPatch(form)).toThrow(/作废/)
  })
  it('缺含税价不反推，单独改备注不重记', () => {
    const state = edit({ ...sale, items: [{ ...sale.items[0], gross_unit_price: null }] })
    const form = state.editForm.value
    expect(state.editOrderTotal.value).toBeNull()
    form.notes = '签收'
    expect(saleEditPatch(form)).toEqual({ notes: '签收' })
  })
  it.each([{has_invoice: true}, {source_type: null}, {source_type: 'invoice'}])('锁单只提交变化的附件 %o', flags => {
    const form = edit({ ...sale, ...flags }).editForm.value
    expect(saleLinesLocked(form)).toBeTruthy()
    form.image_url = 'a.jpg'
    expect(saleEditPatch(form)).toEqual({ image_url: 'a.jpg' })
  })
})
