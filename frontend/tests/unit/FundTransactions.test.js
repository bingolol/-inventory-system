import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import FundTransactions from '../../src/views/FundTransactions.vue'

vi.mock('../../src/api/payments', () => ({
  default: { getPayments: vi.fn(), createPayment: vi.fn(), reversePayment: vi.fn() }
}))
vi.mock('../../src/api/receipts', () => ({
  default: { getReceipts: vi.fn(), createReceipt: vi.fn(), reverseReceipt: vi.fn() }
}))
vi.mock('../../src/api/orders', () => ({
  default: { getPurchases: vi.fn(), getSales: vi.fn() }
}))
vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn() }
}))
vi.mock('../../src/api/partners', () => ({
  default: { getCustomers: vi.fn() }
}))
vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() }
}))
vi.mock('../../src/api/taxDeclaration', () => ({
  getDeclarationStatus: vi.fn()
}))

import paymentsApi from '../../src/api/payments'
import receiptsApi from '../../src/api/receipts'
import ordersApi from '../../src/api/orders'
import expensesApi from '../../src/api/expenses'
import bankAccountsApi from '../../src/api/bankAccounts'
import partnersApi from '../../src/api/partners'
import { useEnumsStore } from '../../src/stores/enums'
import { getDeclarationStatus } from '../../src/api/taxDeclaration'

const stubs = {
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  StatusTag: true,
  ActionColumn: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div class="dialog"><slot /><slot name="footer" /></div>' },
  'el-form': {
    template: '<form><slot /></form>',
    methods: { validate: () => Promise.resolve(true) }
  },
  'el-form-item': { template: '<div class="form-item"><slot /></div>' },
  'el-select': {
    name: 'SelectStub',
    props: ['modelValue', 'placeholder'],
    emits: ['update:modelValue', 'change'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value); $emit(\'change\', $event.target.value)"><slot /></select>'
  },
  'el-option': {
    props: ['label', 'value'],
    template: '<option :value="value">{{ label }}</option>'
  },
  'el-input': {
    name: 'InputStub',
    props: ['modelValue', 'placeholder', 'readonly'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" :placeholder="placeholder" :readonly="readonly" @input="$emit(\'update:modelValue\', $event.target.value)" />'
  },
  'el-button': { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
  'el-table': true,
  'el-table-column': true,
  'el-empty': true,
  'el-pagination': true,
  'el-tag': { template: '<span class="tag"><slot /></span>' },
  'el-alert': { props: ['title'], template: '<div class="alert">{{ title }}</div>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio': true,
  'el-date-picker': true
}

function fieldByLabel(wrapper, label) {
  return wrapper.findAll('.ff').find(field => field.text().includes(label))
}

async function openPaymentDialog() {
  const pinia = createPinia()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/fund-transactions', component: FundTransactions }]
  })
  await router.push('/fund-transactions?tab=payment')
  const wrapper = mount(FundTransactions, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text().includes('新增付款')).trigger('click')
  await flushPromises()
  return wrapper
}

async function chooseTaxAndPeriod(wrapper, period, taxType = 'vat') {
  await fieldByLabel(wrapper, '付款类型').find('select').setValue('tax')
  await flushPromises()

  if (taxType !== 'vat') {
    await fieldByLabel(wrapper, '缴款税种').find('select').setValue(taxType)
    await flushPromises()
  }

  await fieldByLabel(wrapper, '缴款属期').find('input').setValue(period)
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  paymentsApi.getPayments.mockResolvedValue({ items: [], total: 0 })
  paymentsApi.createPayment.mockResolvedValue({})
  ordersApi.getPurchases.mockResolvedValue({ items: [], total: 0 })
  ordersApi.getSales.mockResolvedValue({ items: [], total: 0 })
  expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })
  bankAccountsApi.getBankAccounts.mockResolvedValue({ items: [], total: 0 })
})

describe('资金流水缴税表单', () => {
  it('选税种和属期后自动带出应缴未缴额与借方科目', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'vat',
      period: '2026-Q3',
      status: '已申报未缴',
      declared_amount: '100.00',
      paid_amount: '0.00',
      remaining_amount: '100.00',
      snapshot_id: 1,
      debit_lines: [{
        account_code: '222103',
        account_name: '应交增值税-小规模',
        amount: '100.00'
      }],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3')

    expect(getDeclarationStatus).toHaveBeenLastCalledWith('2026-Q3', 'vat')
    expect(wrapper.text()).toContain('已申报未缴')
    expect(wrapper.find('.tax-remaining').text()).toContain('100.00')
    expect(wrapper.text()).toContain('222103 应交增值税-小规模')
    expect(Number(fieldByLabel(wrapper, '付款金额').find('input').element.value)).toBe(100)
    wrapper.unmount()
  })

  it('附加税自动带出三行借方', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'surcharge',
      period: '2026-Q3',
      status: '已申报未缴',
      declared_amount: '12.00',
      paid_amount: '0.00',
      remaining_amount: '12.00',
      snapshot_id: 2,
      debit_lines: [
        { account_code: '222110', account_name: '应交城市维护建设税', amount: '7.00' },
        { account_code: '222111', account_name: '应交教育费附加', amount: '3.00' },
        { account_code: '222112', account_name: '应交地方教育附加', amount: '2.00' }
      ],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3', 'surcharge')

    expect(getDeclarationStatus).toHaveBeenLastCalledWith('2026-Q3', 'surcharge')
    expect(wrapper.text()).toContain('222110 应交城市维护建设税')
    expect(wrapper.text()).toContain('222111 应交教育费附加')
    expect(wrapper.text()).toContain('222112 应交地方教育附加')
    expect(Number(fieldByLabel(wrapper, '付款金额').find('input').element.value)).toBe(12)
    wrapper.unmount()
  })

  it('月属期查询到季度快照后按快照属期提交', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'surcharge',
      period: '2026-Q3',
      status: '已申报未缴',
      declared_amount: '12.00',
      paid_amount: '0.00',
      remaining_amount: '12.00',
      snapshot_id: 3,
      debit_lines: [
        { account_code: '222110', account_name: '应交城市维护建设税', amount: '7.00' },
        { account_code: '222111', account_name: '应交教育费附加', amount: '3.00' },
        { account_code: '222112', account_name: '应交地方教育附加', amount: '2.00' }
      ],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-09', 'surcharge')
    await wrapper.findAll('button').find(button => button.text() === '保存').trigger('click')
    await flushPromises()

    expect(paymentsApi.createPayment).toHaveBeenCalledWith(expect.objectContaining({
      tax_type: 'surcharge',
      tax_period: '2026-Q3',
      amount: 12
    }))
    wrapper.unmount()
  })

  it('已有归属缴款时不自动填金额并提示先红冲', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'vat',
      period: '2026-Q3',
      status: '已申报未缴',
      declared_amount: '12.00',
      paid_amount: '2.00',
      remaining_amount: '10.00',
      snapshot_id: 4,
      debit_lines: [{
        account_code: '222103',
        account_name: '应交增值税-小规模',
        amount: '12.00'
      }],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3')

    expect(wrapper.text()).toContain('该属期已有归属缴款')
    expect(Number(fieldByLabel(wrapper, '付款金额').find('input').element.value)).toBe(0)
    wrapper.unmount()
  })

  it('已缴清时不自动填金额并提示无需重复缴款', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'vat',
      period: '2026-Q3',
      status: '已缴清',
      declared_amount: '12.00',
      paid_amount: '12.00',
      remaining_amount: '0.00',
      snapshot_id: 5,
      debit_lines: [{
        account_code: '222103',
        account_name: '应交增值税-小规模',
        amount: '12.00'
      }],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3')

    expect(wrapper.text()).toContain('该属期已缴清')
    expect(Number(fieldByLabel(wrapper, '付款金额').find('input').element.value)).toBe(0)
    wrapper.unmount()
  })

  it('未申报属期不自动填金额并提示先申报', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'vat',
      period: '2026-Q3',
      status: '未申报',
      declared_amount: null,
      paid_amount: '0.00',
      remaining_amount: null,
      snapshot_id: null,
      debit_lines: [],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3')

    expect(wrapper.text()).toContain('该属期还没有申报快照')
    expect(Number(fieldByLabel(wrapper, '付款金额').find('input').element.value)).toBe(0)
    wrapper.unmount()
  })

  it('个人垫付必须填写实际垫付人且不携带公司银行账户', async () => {
    getDeclarationStatus.mockResolvedValue([{
      tax_type: 'vat',
      period: '2026-Q3',
      status: '已申报未缴',
      declared_amount: '1.00',
      paid_amount: '0.00',
      remaining_amount: '1.00',
      snapshot_id: 6,
      debit_lines: [{
        account_code: '222103',
        account_name: '应交增值税-小规模',
        amount: '1.00'
      }],
      unattributed_payment_count: 0,
      unattributed_payment_amount: '0.00'
    }])

    const wrapper = await openPaymentDialog()
    await chooseTaxAndPeriod(wrapper, '2026-Q3')
    await fieldByLabel(wrapper, '结算方式').find('select').setValue('private_advance')
    await flushPromises()

    const advancerField = fieldByLabel(wrapper, '实际垫付人')
    expect(advancerField).toBeTruthy()
    await advancerField.find('input').setValue('虚构垫付人甲')
    await wrapper.findAll('button').find(button => button.text() === '保存').trigger('click')
    await flushPromises()

    expect(paymentsApi.createPayment).toHaveBeenCalledWith(expect.objectContaining({
      payment_method: 'private_advance',
      advancer_name: '虚构垫付人甲',
      bank_account_id: null,
    }))
    wrapper.unmount()
  })
})

describe('资金流水合计卡（#180）', () => {
  // StatCards 渲染出 label/value/subtitle，才能断言页面显示的是后端全量合计
  const StatCardsSpy = {
    props: ['items'],
    template: '<div class="stat-cards-spy"><span v-for="(it, i) in items" :key="i" class="card">{{ it.label }}={{ it.value }}/{{ it.subtitle }}</span></div>'
  }

  async function mountWithBackendSummary(summary) {
    const pinia = createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/fund-transactions', component: FundTransactions }]
    })
    await router.push('/fund-transactions')
    // 造「超过一页」：后端说共 21 笔，本页只回 3 行（每行 5.00，本页之和 15.00）
    receiptsApi.getReceipts.mockResolvedValue({
      total: 21,
      items: [{ id: 1, amount: '5.00' }, { id: 2, amount: '5.00' }, { id: 3, amount: '5.00' }],
      summary
    })
    const wrapper = mount(FundTransactions, {
      global: { plugins: [pinia, router], stubs: { ...stubs, StatCards: StatCardsSpy }, directives: { loading: {} } }
    })
    await flushPromises()
    return wrapper.find('.stat-cards-spy').text()
  }

  it('本月/合计卡显示后端 summary，不是本页 15.00 之和', async () => {
    const text = await mountWithBackendSummary({ amount_total: '9999.00', month_total: '8888.00' })
    expect(text).toContain('本月收款=8,888.00')
    expect(text).toContain('收款合计=9,999.00')
    expect(text).not.toContain('=15.00')
    // 记录数取后端 total，不是已加载行数
    expect(text).toContain('记录数=21 笔')
  })

  it('后端没给 summary 时显示占位符，绝不回退成本页之和', async () => {
    const text = await mountWithBackendSummary(undefined)
    expect(text).toContain('本月收款=—')
    expect(text).toContain('收款合计=—')
    expect(text).not.toContain('15.00')
  })
})

describe('收款参考的待收集合（#179 续收）', () => {
  // 待收子集（未收款 + 部分收款）由 /api/enums 下发；前端不抄 ['unpaid','partial'] 字面量。
  const ENUM_PAYLOAD = {
    values: {
      payment_status: ['paid', 'unpaid', 'pending', 'partial'],
      pending_receipt_payment_status: ['unpaid', 'partial']
    },
    labels: {
      payment_status: { paid: '已支付', unpaid: '未支付', pending: '待确认', partial: '部分支付' }
    }
  }

  async function openReceiptDialog() {
    const pinia = createPinia()
    const enumsStore = useEnumsStore(pinia)
    enumsStore.enums = ENUM_PAYLOAD
    enumsStore.status = 'success'
    enumsStore.loadedAccountId = ''
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/fund-transactions', component: FundTransactions }]
    })
    await router.push('/fund-transactions')
    const wrapper = mount(FundTransactions, {
      global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
    })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text().includes('新增收款')).trigger('click')
    await flushPromises()
    return wrapper
  }

  beforeEach(() => {
    partnersApi.getCustomers.mockResolvedValue({ items: [{ id: 7, name: '虚构待收客户甲' }] })
    ordersApi.getSales.mockResolvedValue({
      items: [
        { id: 11, order_no: 'SO-PARTIAL', total_price: '2345.67', payment_status: 'partial' },
        { id: 12, order_no: 'SO-PAID', total_price: '2345.67', payment_status: 'paid' },
        { id: 13, order_no: 'SO-UNPAID', total_price: '88.00', payment_status: 'unpaid' }
      ]
    })
  })

  it('按客户筛时把待收子集传给后端，部分收款的单仍在收款参考里', async () => {
    const wrapper = await openReceiptDialog()
    await fieldByLabel(wrapper, '客户（筛选）').find('select').setValue('虚构待收客户甲')
    await flushPromises()

    expect(ordersApi.getSales).toHaveBeenLastCalledWith(expect.objectContaining({
      customer_name: '虚构待收客户甲',
      payment_status: 'unpaid,partial'
    }))

    const related = fieldByLabel(wrapper, '关联单据').text()
    expect(related).toContain('SO-PARTIAL')
    expect(related).toContain('SO-UNPAID')
    expect(related).not.toContain('SO-PAID')
    wrapper.unmount()
  })

  it('收款参考显示枚举中文标签，不显示 partial 这类英文内部标识', async () => {
    const wrapper = await openReceiptDialog()
    await fieldByLabel(wrapper, '客户（筛选）').find('select').setValue('虚构待收客户甲')
    await flushPromises()

    const related = fieldByLabel(wrapper, '关联单据').text()
    expect(related).toContain('部分支付')
    expect(related).toContain('未支付')
    expect(related).not.toContain('partial')
    expect(related).not.toContain('unpaid')
    wrapper.unmount()
  })
})

describe('资金流水参考数据加载提示（#433）', () => {
  it('关联单据请求被取消时不提示失败', async () => {
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    ordersApi.getPurchases.mockRejectedValue({ code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: {} })
    const wrapper = await openPaymentDialog()
    expect(errorSpy).not.toHaveBeenCalled()
    expect(warningSpy).not.toHaveBeenCalled()
    errorSpy.mockRestore()
    warningSpy.mockRestore()
    wrapper.unmount()
  })

  it('关联单据真的加载失败时经统一错误处理提示一次', async () => {
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    ordersApi.getPurchases.mockRejectedValue({ config: { url: '/api/purchases' }, message: 'Network Error' })
    const wrapper = await openPaymentDialog()
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy).toHaveBeenCalledWith('网络连接失败，请检查网络')
    errorSpy.mockRestore()
    wrapper.unmount()
  })
})
