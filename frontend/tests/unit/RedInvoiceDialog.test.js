import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'

const api = vi.hoisted(() => ({
  getInvoices: vi.fn(),
  getInvoice: vi.fn(),
  quickCreateInvoice: vi.fn(),
  reverseInvoice: vi.fn(),
}))
vi.mock('../../src/api/invoices', () => ({ default: api }))

import RedInvoiceDialog from '../../src/components/invoices/RedInvoiceDialog.vue'

beforeEach(() => {
  vi.clearAllMocks()
})

function createWrapper() {
  return mount(RedInvoiceDialog, {
    props: { modelValue: true, invoice: null },
    global: {
      stubs: {
        'el-dialog': { template: '<div><slot /><slot name="footer" /></div>', props: ['modelValue'] },
        'el-form': true,
        'el-form-item': true,
        'el-select': { template: '<select><slot /></select>' },
        'el-option': true,
        'el-input': { template: '<input />' },
        'el-date-picker': true,
        'el-alert': { template: '<div><slot /></div>' },
        'el-table': true,
        'el-table-column': true,
        'el-checkbox': true,
        'el-button': { template: '<button><slot /></button>' },
      },
    },
  })
}

const detail = {
  id: 1,
  invoice_no: 'BLUE-1',
  direction: 'out',
  invoice_type: 'ordinary',
  counterparty_name: '客户甲',
  seller_name: '本账本',
  buyer_name: '客户甲',
  red_applied_with_tax: 0,
  remaining_with_tax: 339,
  red_pending_count: 0,
  items: [
    {
      id: 11, product_id: 7, product_name: '同商品A', quantity: 3,
      unit_price: 100, tax_rate: 0.13, total_price: 300, tax_amount: 39,
      amount_with_tax: 339, remaining_quantity: 1,
      remaining_without_tax: 100, remaining_tax: 13, remaining_with_tax: 113,
    },
    {
      id: 12, product_id: 7, product_name: '同商品A', quantity: 2,
      unit_price: 100, tax_rate: 0.13, total_price: 200, tax_amount: 26,
      amount_with_tax: 226, remaining_quantity: 2,
      remaining_without_tax: 200, remaining_tax: 26, remaining_with_tax: 226,
    },
  ],
}

describe('RedInvoiceDialog', () => {
  it('同商品多行展示为独立原行，红冲行使用具体原行ID', async () => {
    api.getInvoice.mockResolvedValue(detail)
    const wrapper = createWrapper()
    await wrapper.vm.loadOriginal(1)
    expect(wrapper.vm.lineRows).toHaveLength(2)
    expect(wrapper.vm.lineRows.map(row => row.original_invoice_item_id)).toEqual([11, 12])
    expect(wrapper.vm.lineRows[0].product_name).toBe('同商品A')

    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-1'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.form.change_type = 'return'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    const payload = wrapper.vm.buildPayload()
    expect(payload.items).toHaveLength(1)
    expect(payload.items[0].original_invoice_item_id).toBe(11)
    expect(payload.items[0].quantity).toBe(1)
    expect(payload.items[0].amount_without_tax).toBe('-100.00')
    expect(payload.items[0].amount_with_tax).toBe('-113.00')
  })

  it('折让行数量为 0，采购折让净额提示待处理', async () => {
    api.getInvoice.mockResolvedValue({ ...detail, direction: 'in' })
    const wrapper = createWrapper()
    await wrapper.vm.loadOriginal(1)
    wrapper.vm.form.change_type = 'allowance'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    expect(wrapper.vm.lineRows[0].quantity).toBe(0)
    expect(wrapper.vm.lineWarning).toContain('采购折让')
    expect(wrapper.vm.lineWarning).toContain('不会自动入账')
  })

  it('保存时把票面税额和原行ID一起提交', async () => {
    api.getInvoice.mockResolvedValue(detail)
    api.quickCreateInvoice.mockResolvedValue({ data: { id: 99, review_status: 'confirmed' } })
    const wrapper = createWrapper()
    await wrapper.vm.loadOriginal(1)
    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-2'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    await wrapper.vm.save(false)
    expect(api.quickCreateInvoice).toHaveBeenCalled()
    const payload = api.quickCreateInvoice.mock.calls[0][0]
    expect(payload.is_normal_invoice).toBe(false)
    expect(payload.related_original_invoice_id).toBe(1)
    expect(payload.items[0].original_invoice_item_id).toBe(11)
    expect(payload.items[0].tax_amount).toBe('-13.00')
  })
})
