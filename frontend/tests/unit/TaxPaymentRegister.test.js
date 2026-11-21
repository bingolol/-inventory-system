import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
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
    date_relation_status: 'pending', date_relation_note: null,
    status: 'registered', payment_id: null,
  },
  {
    id: 6, tax_type: 'vat', tax_period: '2026-06', amount_l1: '30.00',
    declared_amount_l1: '30.00', tax_office_query_date_l1: null,
    personal_payment_date_l1: null, payer_name_l1: null,
    unverified_fields: [], verification_status: 'verified',
    date_relation_status: 'incomplete', date_relation_note: null,
    status: 'converted', payment_id: 12,
  },
  {
    // #292 真实样例形状：字段齐全（已核实）但双日期不同未确认，仍标日期关系待核
    id: 5, tax_type: 'income_tax', tax_period: '2026-Q3', amount_l1: '375.42',
    declared_amount_l1: '375.42', tax_office_query_date_l1: '2026-10-23',
    personal_payment_date_l1: '2026-10-26', payer_name_l1: '陈洪亮',
    source_evidence: '电子税务局缴款回执', declared_source_evidence: '',
    declared_date: '2026-10-20',
    unverified_fields: [], verification_status: 'verified',
    date_relation_status: 'pending', date_relation_note: null,
    status: 'registered', payment_id: null,
  },
  {
    id: 4, tax_type: 'income_tax', tax_period: '2026-Q2', amount_l1: '100.00',
    declared_amount_l1: '100.00', tax_office_query_date_l1: '2026-07-15',
    personal_payment_date_l1: '2026-07-14', payer_name_l1: '陈洪亮',
    unverified_fields: [], verification_status: 'verified',
    date_relation_status: 'confirmed', date_relation_note: '两个日期各自真实',
    status: 'registered', payment_id: null,
  },
]

let currentRouter

async function mountView(path = '/tax-payment-register') {
  currentRouter = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
  await currentRouter.push(path)
  await currentRouter.isReady()
  const wrapper = mount(TaxPaymentRegister, {
    global: { plugins: [createPinia(), currentRouter], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  // 模拟后端 /tax/payment-registrations 的 tax_period 属期过滤（GET 参数语义）
  getPaymentRegistrations.mockImplementation(params => Promise.resolve(
    params?.tax_period
      ? REGISTRATIONS.filter(row => row.tax_period === params.tax_period)
      : REGISTRATIONS))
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

  it('字段齐全但双日期不同未确认：「已核实」与「日期关系待核」同时可见（#292）', async () => {
    const wrapper = await mountView()
    const text = wrapper.text()
    expect(text).toContain('375.42')
    expect(text).toContain('2026-10-23')
    expect(text).toContain('2026-10-26')
    expect(text).toContain('已核实')
    expect(text).toContain('日期关系待核')
    expect(text).toContain('日期关系已确认')
    wrapper.unmount()
  })

  it('核实订正：日期关系确认说明随载荷提交，空字段不发 null（后端拒绝显式清空）', async () => {
    correctPaymentRegistration.mockResolvedValue({})
    const wrapper = await mountView()
    // 第三行（id 5）是字段齐全但日期关系待核的 375.42 样例
    const correctButtons = wrapper.findAll('button').filter(button => button.text().includes('核实订正'))
    await correctButtons[2].trigger('click')
    await nextTick()

    const textInputs = wrapper.findAll('input').filter(input => input.attributes('type') !== 'number')
    await textInputs[textInputs.length - 1].setValue('已核对银行流水与税务回执，两个日期各自真实')
    const confirmButton = wrapper.findAll('button').find(button => button.text().includes('确认订正'))
    await confirmButton.trigger('click')
    await flushPromises()

    expect(correctPaymentRegistration).toHaveBeenCalledTimes(1)
    const [id, changes] = correctPaymentRegistration.mock.calls[0]
    expect(id).toBe(5)
    expect(changes.date_relation_note).toBe('已核对银行流水与税务回执，两个日期各自真实')
    expect(Object.values(changes).every(value => value !== null)).toBe(true)
    expect(Object.keys(changes)).not.toContain('declared_source_evidence')
    wrapper.unmount()
  })
})

describe('缴款登记页期间筛选（T2.4 链接参数）', () => {
  it('?period= 进入期间筛选，按属期调后端过滤，只显示该属期登记行', async () => {
    const wrapper = await mountView('/tax-payment-register?period=2025')
    expect(getPaymentRegistrations).toHaveBeenCalledWith({ tax_period: '2025' })
    const text = wrapper.text()
    expect(text).toContain('已按税款所属期「2025」过滤')
    expect(text).toContain('87.76')        // id 7，属期 2025
    expect(text).not.toContain('375.42')   // 2026-Q3 行被过滤
    wrapper.unmount()
  })

  it('无 period 参数时不过滤，全部属期可见且不显示过滤提示', async () => {
    const wrapper = await mountView()
    expect(getPaymentRegistrations).toHaveBeenCalledWith({})
    const text = wrapper.text()
    expect(text).toContain('375.42')
    expect(text).not.toContain('已按税款所属期')
    wrapper.unmount()
  })

  it('路由 query.period 变化跟随重新过滤；点「清除过滤」恢复全部', async () => {
    const wrapper = await mountView('/tax-payment-register?period=2025')
    expect(getPaymentRegistrations).toHaveBeenCalledWith({ tax_period: '2025' })

    await currentRouter.push('/tax-payment-register?period=2026-Q3')
    await flushPromises()
    expect(getPaymentRegistrations).toHaveBeenLastCalledWith({ tax_period: '2026-Q3' })
    expect(wrapper.text()).toContain('375.42')     // id 5 属期 2026-Q3
    expect(wrapper.text()).not.toContain('87.76')  // 2025 行被过滤

    const clearButton = wrapper.findAll('button').find(button => button.text().includes('清除过滤'))
    await clearButton.trigger('click')
    await flushPromises()
    expect(getPaymentRegistrations).toHaveBeenLastCalledWith({})
    expect(wrapper.text()).toContain('87.76')
    expect(wrapper.find('[data-testid="register-period-filter"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
