import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'

vi.mock('../../src/api/taxDeclaration', () => ({
  default: {},
  getPaymentRegistrations: vi.fn(),
  getPaymentDifferences: vi.fn(async () => ({ rows: [], counts: {}, notes: [] })),
  createPaymentRegistration: vi.fn(),
  correctPaymentRegistration: vi.fn(),
}))

import TaxPaymentRegister from '../../src/views/TaxPaymentRegister.vue'
import { registrationFieldLabel, registrationStatusLabel, taxTypeLabel } from '../../src/utils/taxPayment'
import {
  getPaymentRegistrations, createPaymentRegistration, correctPaymentRegistration,
} from '../../src/api/taxDeclaration'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const stubs = {
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div><span>{{ label }}</span><slot /></div>' },
  TaxPaymentDifferenceBlock: { emits: ['loaded'], template: '<div class="stub-diff" />' },
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div class="stub-dialog"><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-select': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><slot /></select>',
  },
  'el-option': { props: ['label', 'value'], template: '<option :value="value">{{ label }}</option>' },
  'el-input': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-input-number': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value === \'\' ? null : Number($event.target.value))" />',
  },
  'el-date-picker': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-tag': { template: '<span class="stub-tag"><slot /></span>' },
}

const REGISTRATIONS = [
  {
    id: 7, tax_type: 'income_tax', tax_period: '2025', amount_l1: '87.76',
    declared_amount_l1: null, tax_office_query_date_l1: '2026-05-20',
    personal_payment_date_l1: '2026-05-19', payer_name_l1: '陈洪亮',
    unverified_fields: ['declared_amount_l1'], verification_status: 'pending',
    status: 'registered', payment_id: null,
  },
  {
    id: 6, tax_type: 'vat', tax_period: '2026-06', amount_l1: '30.00',
    declared_amount_l1: '30.00', tax_office_query_date_l1: null,
    personal_payment_date_l1: null, payer_name_l1: null,
    unverified_fields: [], verification_status: 'verified',
    status: 'converted', payment_id: 12,
  },
]

async function mountView() {
  const wrapper = mount(TaxPaymentRegister, {
    global: { plugins: [createPinia()], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  getPaymentRegistrations.mockResolvedValue(REGISTRATIONS)
})

describe('缴款登记文案工具', () => {
  it('税种、待核字段与状态映射', () => {
    expect(taxTypeLabel('income_tax')).toBe('企业所得税')
    expect(taxTypeLabel('unknown_x')).toBe('unknown_x')
    expect(registrationFieldLabel('declared_amount_l1')).toBe('申报口径金额')
    expect(registrationStatusLabel('converted')).toBe('已转付款')
    expect(registrationStatusLabel('registered')).toBe('已登记')
  })
})

describe('税务缴款登记页', () => {
  it('登记列表展示金额、双日期与待核字段；转付款行标已转付款', async () => {
    const wrapper = await mountView()
    const text = wrapper.text()
    expect(text).toContain('2025')
    expect(text).toContain('87.76')
    expect(text).toContain('陈洪亮')
    expect(text).toContain('2026-05-20')
    expect(text).toContain('2026-05-19')
    expect(text).toContain('申报口径金额')  // 待核字段映射成中文
    expect(text).toContain('已转付款')
    expect(text).toContain('已登记')
    wrapper.unmount()
  })

  it('登记缴款：税种下拉含四个税种，提交载荷含属期与金额', async () => {
    createPaymentRegistration.mockResolvedValue({})
    const wrapper = await mountView()
    const createButton = wrapper.findAll('button').find(button => button.text().includes('登记缴款'))
    expect(createButton).toBeTruthy()
    await createButton.trigger('click')
    await nextTick()

    const options = wrapper.findAll('option').map(option => option.text())
    expect(options).toEqual(['增值税', '附加税', '企业所得税', '个人所得税'])

    const numberInputs = wrapper.findAll('input[type="number"]')
    await numberInputs[0].setValue('87.76')          // 实缴金额
    await numberInputs[1].setValue('87.84')          // 申报口径金额
    const periodInput = wrapper.findAll('input').find(input => input.attributes('type') !== 'number')
    await periodInput.setValue('2025')

    const confirmButton = wrapper.findAll('button').find(button => button.text().includes('确认登记'))
    await confirmButton.trigger('click')
    await flushPromises()

    expect(createPaymentRegistration).toHaveBeenCalledTimes(1)
    const payload = createPaymentRegistration.mock.calls[0][0]
    expect(payload.tax_period).toBe('2025')
    expect(payload.amount_l1).toBe(87.76)
    expect(payload.declared_amount_l1).toBe(87.84)
    expect(payload.tax_type).toBe('income_tax')
    wrapper.unmount()
  })

  it('核实订正：只传待核范围字段，不改税种/属期/金额', async () => {
    correctPaymentRegistration.mockResolvedValue({})
    const wrapper = await mountView()
    const correctButton = wrapper.findAll('button').find(button => button.text().includes('核实订正'))
    expect(correctButton).toBeTruthy()
    await correctButton.trigger('click')
    await nextTick()

    const numberInputs = wrapper.findAll('input[type="number"]')
    await numberInputs[1].setValue('87.84')          // 补录申报口径金额
    const confirmButton = wrapper.findAll('button').find(button => button.text().includes('确认订正'))
    await confirmButton.trigger('click')
    await flushPromises()

    expect(correctPaymentRegistration).toHaveBeenCalledTimes(1)
    const [id, changes] = correctPaymentRegistration.mock.calls[0]
    expect(id).toBe(7)
    expect(changes.declared_amount_l1).toBe(87.84)
    expect(Object.keys(changes)).not.toContain('amount_l1')
    expect(Object.keys(changes)).not.toContain('tax_period')
    expect(Object.keys(changes)).not.toContain('tax_type')
    wrapper.unmount()
  })
})
