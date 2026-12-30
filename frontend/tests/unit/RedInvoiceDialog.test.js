import { describe, it, expect, vi, beforeEach } from 'vitest'
import {fixtureLedger} from './ledgerScopeFixture'
import {ElMessageBox} from 'element-plus'
import { mount,flushPromises } from '@vue/test-utils'

const api = vi.hoisted(() => ({
  getInvoices: vi.fn(),
  getInvoice: vi.fn(),
  quickCreateInvoice: vi.fn(),
  reverseInvoice: vi.fn(),
}))
vi.mock('../../src/api/invoices', () => ({ default: api }))

import RedInvoiceDialog from '../../src/components/invoices/RedInvoiceDialog.vue'

beforeEach(() => {
  vi.clearAllMocks();localStorage.clear();api.getInvoices.mockResolvedValue({items:[],total:0})
})

async function createWrapper() {
  const {pinia}=fixtureLedger()
  const w=mount(RedInvoiceDialog, {
    props: { modelValue: true, invoice: null },
    global: {
      plugins:[pinia],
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
        'el-input-number':true,FlowGuidance:true,
      },
    },
  })
  await flushPromises();return w
}

const detail = {
  id: 1,
  is_red_invoice:false,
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
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
    await wrapper.vm.loadOriginal(1)
    expect(wrapper.vm.lineRows).toHaveLength(2)
    expect(wrapper.vm.lineRows.map(row => row.original_invoice_item_id)).toEqual([11, 12])
    expect(wrapper.vm.lineRows[0].product_name).toBe('同商品A')

    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-1'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.form.change_type = 'return'
    wrapper.vm.form.reason='实际合成原票依据'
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
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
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
    const red={id:99,is_red_invoice:true,related_original_invoice_id:1,direction:'out',invoice_no:'RED-2',issue_date:'2026-06-20',booked_date:null,review_status:'confirmed',items:[]}
    api.quickCreateInvoice.mockResolvedValue({entity_type:'invoice',entity_id:99,data:red})
    api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:detail))
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
    await wrapper.vm.loadOriginal(1)
    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-2'
    wrapper.vm.form.change_type='return';wrapper.vm.form.reason='实际红票依据'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    try{await wrapper.vm.save()}finally{confirm.mockRestore()}
    expect(api.quickCreateInvoice).toHaveBeenCalled()
    const payload = api.quickCreateInvoice.mock.calls[0][0]
    expect(payload.is_red_invoice).toBe(true)
    expect(payload.related_original_invoice_id).toBe(1)
    expect(payload.items[0].original_invoice_item_id).toBe(11)
    expect(payload.items[0].tax_amount).toBe('-13.00')
    expect(api.reverseInvoice).not.toHaveBeenCalled()
    expect(wrapper.vm.registered.id).toBe(99)
    wrapper.vm.reverseReason='核实实际冲红依据'
    const confirmReverse=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    try{api.reverseInvoice.mockResolvedValue({data:{red_invoice_id:99,original_invoice_id:1}});api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?{...red,booked_date:'2026-06-20'}:detail));await wrapper.vm.reverseRegistered()}finally{confirmReverse.mockRestore()}
    expect(api.reverseInvoice).toHaveBeenCalledWith(1,99,'核实实际冲红依据',expect.objectContaining({_boundLedgerGrant:'workspace_admin'}))
  })
})
