import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import InvoiceFormDialog from '../../src/components/invoices/InvoiceFormDialog.vue'
import { deriveAmounts } from '../../src/api/invoices'

// 计算权上收后端（T3/#115）：mock 推导端点，按 HALF_UP 近似
vi.mock('../../src/api/invoices', () => ({
  deriveAmounts: vi.fn(async (lines) => ({
    results: lines.map((line) => {
        if (line.mode === '票面税额') {
          const gross = Number(line.amount_with_tax)
          const tax = Number(line.tax_amount)
          return {
            amount_without_tax: (gross - tax).toFixed(2),
            tax_amount: tax.toFixed(2),
            amount_with_tax: gross.toFixed(2),
          }
        }
        if (line.mode === '含税合成') {
          const net = Number(line.amount_without_tax)
          const tax = Number(line.tax_amount)
          return {
            amount_without_tax: net.toFixed(2),
            tax_amount: tax.toFixed(2),
            amount_with_tax: (net + tax).toFixed(2),
          }
        }
        const a = Number(line.amount_with_tax)
        const r = Number(line.tax_rate)
        const without = Math.round((a / (1 + r)) * 100) / 100
        return {
          amount_without_tax: without.toFixed(2),
          tax_amount: (a - without).toFixed(2),
          amount_with_tax: a.toFixed(2),
        }
    }),
  })),
}))

beforeEach(() => {
  setActivePinia(createLedgerPinia())
})

function createWrapper(props = {}) {
  return mount(InvoiceFormDialog, {
    props: {
      modelValue: true,
      invoice: null,
      ...props
    },
    global: {
      stubs: {
        'el-dialog': {
          template: '<div><slot /><slot name="footer" /></div>',
          props: ['modelValue']
        },
        'el-form': true,
        'el-form-item': true,
        'el-input': { template: '<input />' },
        'el-select': { template: '<select><slot /></select>' },
        'el-option': true,
        'el-radio-group': true,
        'el-radio': true,
        'el-date-picker': true,
        'el-upload': true,
        'el-button': { template: '<button @click="$emit(\'click\')"><slot /></button>' },
        'el-icon': true,
        ImageUpload: true
      }
    }
  })
}

describe('InvoiceFormDialog', () => {
  it('新增模式标题为“新增发票”', () => {
    const wrapper = createWrapper()
    expect(wrapper.vm.isEdit).toBe(false)
  })

  it('编辑模式识别 invoice 存在', () => {
    const wrapper = createWrapper({ invoice: { id: 1, invoice_no: 'A' } })
    expect(wrapper.vm.isEdit).toBe(true)
  })

  it('新增模式整票税率默认为空，多税率可直接留空', () => {
    const wrapper = createWrapper()
    expect(wrapper.vm.invoiceForm.tax_rate).toBeNull()
    expect(wrapper.vm.isMultiRate).toBe(true)
  })

  it('编辑多税率发票时保留空税率，不回落为 0', () => {
    const wrapper = createWrapper({
      invoice: {
        id: 1,
        invoice_no: 'A',
        direction: 'out',
        invoice_type: 'ordinary',
        tax_rate: null,
        amount_without_tax: '200',
        tax_amount: '19',
        amount_with_tax: '219',
        counterparty_name: 'B',
        issue_date: '2026-07-01',
        certification_status: 'n_a'
      }
    })
    expect(wrapper.vm.invoiceForm.tax_rate).toBeNull()
    expect(wrapper.vm.isMultiRate).toBe(true)
  })

  it('编辑时把字符串税率转为 Number', () => {
    const wrapper = createWrapper({
      invoice: {
        id: 1,
        invoice_no: 'A',
        direction: 'out',
        invoice_type: 'ordinary',
        tax_rate: '0.13',
        amount_without_tax: '100',
        tax_amount: '13',
        amount_with_tax: '113',
        counterparty_name: 'B',
        issue_date: '2026-07-01',
        certification_status: 'n_a'
      }
    })
    expect(wrapper.vm.invoiceForm.tax_rate).toBe(0.13)
    expect(wrapper.vm.invoiceForm.amount_without_tax).toBe(100)
  })

  it('关闭时触发 update:modelValue(false)', async () => {
    const wrapper = createWrapper()
    wrapper.vm.close()
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('update:modelValue')).toBeTruthy()
    expect(wrapper.emitted('update:modelValue')[0]).toEqual([false])
  })

  it('新增试算单税率票面金额，编辑入口拒绝代为新建', async () => {
    const wrapper = createWrapper()
    wrapper.vm.invoiceForm.amount_with_tax = 113
    wrapper.vm.invoiceForm.tax_rate = 0.13
    await wrapper.vm.save()
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('submit')).toBeFalsy()
    const payload = await wrapper.vm.buildPayload()
    expect(payload.amount_with_tax).toBe(113)
    expect(payload.tax_rate).toBe(0.13)
    expect(payload.amount_without_tax).toBe(100)
    expect(payload.tax_amount).toBe(13)
  })

  it('新增试算多税率整票金额，保留空税率并拒绝从编辑入口提交', async () => {
    const wrapper = createWrapper()
    wrapper.vm.invoiceForm.amount_with_tax = 219
    wrapper.vm.invoiceForm.tax_rate = null
    wrapper.vm.invoiceForm.tax_amount = 19
    await wrapper.vm.save()
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('submit')).toBeFalsy()
    const payload = await wrapper.vm.buildPayload()
    expect(payload.amount_with_tax).toBe(219)
    expect(payload.tax_amount).toBe(19)
    expect(payload.amount_without_tax).toBe(200)
    expect(payload.tax_rate).toBeNull()
  })

  it('多税率新增缺少整票税额时不提交', async () => {
    const wrapper = createWrapper()
    wrapper.vm.invoiceForm.amount_with_tax = 219
    wrapper.vm.invoiceForm.tax_rate = null
    wrapper.vm.invoiceForm.tax_amount = null
    expect(await wrapper.vm.buildPayload()).toBeNull()
    await wrapper.vm.save()
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('submit')).toBeFalsy()
  })

  it('编辑清空税率时 payload 发送 null', async () => {
    const wrapper = createWrapper({
      invoice: {
        id: 1,
        invoice_no: 'A',
        direction: 'out',
        invoice_type: 'ordinary',
        tax_rate: '0.13',
        amount_without_tax: '100',
        tax_amount: '13',
        amount_with_tax: '113',
        counterparty_name: 'B',
        issue_date: '2026-07-01',
        certification_status: 'n_a'
      }
    })
    wrapper.vm.invoiceForm.tax_rate = null
    await wrapper.vm.save()
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('submit')).toBeTruthy()
    expect(wrapper.emitted('submit')[0][0].payload.tax_rate).toBeNull()
  })
})


describe('多税率金额推导的真实响应形状',()=>{
  it('只读取后端实际results且必须是完整明确金额，不接收旧data信封或缺值',async()=>{
    const wrapper=createWrapper()
    const form={amount_with_tax:113,tax_amount:13}
    const line={amount_without_tax:'100.00',tax_amount:'13.00',amount_with_tax:'113.00'}
    deriveAmounts.mockResolvedValueOnce({results:[line]})
    expect(await wrapper.vm.calculateMultiRateAmounts(form,'价税合计')).toEqual({amount_without_tax:100,tax_amount:13,amount_with_tax:113})
    for(const bad of [{data:{results:[line]}},{results:[{...line,tax_amount:null}]},{results:[{...line,tax_amount:''}]},{results:[line,line]}]){
      deriveAmounts.mockResolvedValueOnce(bad)
      expect(await wrapper.vm.calculateMultiRateAmounts(form,'价税合计')).toBeNull()
    }
    wrapper.unmount()
  })
})
