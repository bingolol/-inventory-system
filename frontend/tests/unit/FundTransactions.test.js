import { testBinding } from '../support/ledger-pinia'
import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import FundTransactions from '../../src/views/FundTransactions.vue'

vi.mock('../../src/api/payments', () => ({
  default: { getPayments: vi.fn(), getPayment: vi.fn(), createPayment: vi.fn(), reversePayment: vi.fn() }
}))
vi.mock('../../src/api/receipts', () => ({
  default: { getReceipts: vi.fn(), getReceipt: vi.fn(), createReceipt: vi.fn(), reverseReceipt: vi.fn() }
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
import { useAccountStore } from '../../src/stores/account'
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
    methods: {
      emitChoice(event) {
        const selected = event.target.selectedOptions[0]
        const value = selected && '_value' in selected ? selected._value : event.target.value
        this.$emit('update:modelValue', value)
        this.$emit('change', value)
      }
    },
    template: '<select :value="modelValue" @change="emitChoice"><slot /></select>'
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

function selectedLedgerPinia() {
  const pinia = createLedgerPinia()
  const accountStore = useAccountStore(pinia)
  setTestAccounts(accountStore, [{ id: 1, name: '虚构测试账本' }])
  accountStore.setCurrentAccount(1)
  return pinia
}

async function openPaymentDialog() {
  const pinia = selectedLedgerPinia()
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
  localStorage.removeItem('currentAccountId')
  vi.clearAllMocks()
  receiptsApi.getReceipts.mockResolvedValue({ items: [], total: 0 })
  partnersApi.getCustomers.mockResolvedValue({ items: [], total: 0 })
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
    }), testBinding)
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
    }), testBinding)
    wrapper.unmount()
  })
})

describe('资金流水合计卡（#180）', () => {
  // StatCards 渲染出 label/value/subtitle，才能断言页面显示的是后端全量合计
  const StatCardsSpy = {
    props: ['items'],
    template: '<div class="stat-cards-spy"><span v-for="(it, i) in items" :key="i" class="card">{{ it.label }}={{ it.value }}/{{ it.subtitle }}</span></div>'
  }

  async function mountWithBackendSummary(summary, { selected = true, empty = false } = {}) {
    const pinia = selected ? selectedLedgerPinia() : createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/fund-transactions', component: FundTransactions }]
    })
    await router.push('/fund-transactions')
    // 21 笔实收共 59 元；第 1 页 20 条共 58 元，其中若有 7 元属前月，则本月 52 元。
    receiptsApi.getReceipts.mockResolvedValue({
      total: empty ? 0 : 21,
      items: empty ? [] : [
        { id: 1, amount: '25.00' }, { id: 2, amount: '15.00' },
        ...Array.from({ length: 18 }, (_, i) => ({ id: i + 3, amount: '1.00' }))
      ],
      summary
    })
    const wrapper = mount(FundTransactions, {
      global: { plugins: [pinia, router], stubs: { ...stubs, StatCards: StatCardsSpy }, directives: { loading: {} } }
    })
    await flushPromises()
    const text = wrapper.find('.stat-cards-spy').text()
    wrapper.unmount()
    return text
  }

  it('本月/合计卡显示后端 summary，不是本页 58.00 之和', async () => {
    const text = await mountWithBackendSummary({ amount_total: '59.00', month_total: '52.00' })
    expect(receiptsApi.getReceipts).toHaveBeenCalledWith({ page: 1, page_size: 20 })
    expect(text).toContain('本月收款=52.00')
    expect(text).toContain('收款合计=59.00')
    expect(text).not.toContain('=58.00')
    // 记录数取后端 total，不是已加载行数
    expect(text).toContain('记录数=21 笔')
  })

  it('后端没给 summary 时显示占位符，绝不回退成本页之和', async () => {
    const text = await mountWithBackendSummary(undefined)
    expect(receiptsApi.getReceipts).toHaveBeenCalledWith({ page: 1, page_size: 20 })
    expect(text).toContain('本月收款=—')
    expect(text).toContain('收款合计=—')
    expect(text).not.toContain('58.00')
    expect(text).toContain('记录数=21 笔')
  })

  it('已读取的零金额是有效金额，不当作缺值', async () => {
    const text = await mountWithBackendSummary({ amount_total: '0.00', month_total: '0.00' }, { empty: true })
    expect(receiptsApi.getReceipts).toHaveBeenCalledWith({ page: 1, page_size: 20 })
    expect(text).toContain('本月收款=0.00')
    expect(text).toContain('收款合计=0.00')
    expect(text).toContain('记录数=0 笔')
  })

  it('尚未选择账本时不读取其他账本的合计', async () => {
    const text = await mountWithBackendSummary({ amount_total: '59.00', month_total: '52.00' }, { selected: false })
    expect(receiptsApi.getReceipts).not.toHaveBeenCalled()
    expect(text).toContain('本月收款=—')
    expect(text).toContain('收款合计=—')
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
    const pinia = selectedLedgerPinia()
    const enumsStore = useEnumsStore(pinia)
    enumsStore.enums = ENUM_PAYLOAD
    enumsStore.status = 'success'
    enumsStore.loadedAccountId = useAccountStore(pinia).currentAccountId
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

  const customerName = '虚构待收客户甲'
  const customers = [{ id: 7, name: customerName }, { id: 8, name: customerName }]
  const sales = [
    { id: 11, order_no: 'SO-PARTIAL', customer_id: 7, customer_name: customerName,
      total_price: '90.00', remaining_receivable: '65.00', status: 'completed', payment_status: 'partial' },
    { id: 12, order_no: 'SO-PAID', customer_id: 7, customer_name: customerName,
      total_price: '15.00', remaining_receivable: '0.00', status: 'completed', payment_status: 'paid' },
    { id: 13, order_no: 'SO-UNPAID', customer_id: 7, customer_name: customerName,
      total_price: '60.00', remaining_receivable: '60.00', status: 'completed', payment_status: 'unpaid' },
    { id: 14, order_no: 'SO-ANOTHER', customer_id: 8, customer_name: customerName,
      total_price: '40.00', remaining_receivable: '40.00', status: 'completed', payment_status: 'unpaid' }
  ]

  beforeEach(() => {
    partnersApi.getCustomers.mockResolvedValue({ items: customers, total: customers.length })
    ordersApi.getSales.mockImplementation(async ({ customer_id, payment_status, status, page, page_size }) => {
      const requested = sales.filter(row =>
        (!payment_status || payment_status.split(',').includes(row.payment_status)) &&
        (!status || row.status === status) &&
        (customer_id == null || row.customer_id === customer_id))
      return { items: requested.slice((page - 1) * page_size, page * page_size), total: requested.length }
    })
  })

  it('按客户编号筛选待收单，排除已收和同名的另一客户', async () => {
    const wrapper = await openReceiptDialog()
    const customerField = fieldByLabel(wrapper, '客户（筛选）').find('select')
    expect(customerField.text()).toContain(`${customerName}（#7）`)
    expect(customerField.text()).toContain(`${customerName}（#8）`)
    expect(fieldByLabel(wrapper, '关联单据').text()).toContain('SO-ANOTHER')
    await customerField.setValue('7')
    await flushPromises()

    expect(ordersApi.getSales).toHaveBeenLastCalledWith({
      customer_id: 7, status: 'completed', payment_status: 'unpaid,partial',
      include_receivable: true, page: 1, page_size: 100
    })
    const related = fieldByLabel(wrapper, '关联单据').text()
    expect(related).toContain('SO-PARTIAL')
    expect(related).toContain('SO-UNPAID')
    expect(related).not.toContain('SO-PAID')
    expect(related).not.toContain('SO-ANOTHER')
    wrapper.unmount()
  })

  it('收款参考显示原单、实际未收余额与枚举中文标签', async () => {
    const wrapper = await openReceiptDialog()
    await fieldByLabel(wrapper, '客户（筛选）').find('select').setValue('7')
    await flushPromises()

    const options = fieldByLabel(wrapper, '关联单据').findAll('option').map(el => el.text())
    expect(options).toHaveLength(2)
    expect(options.find(text => text.includes('SO-PARTIAL'))).toContain('原单 ¥90.00 · 剩余 ¥65.00（部分支付）')
    expect(options.find(text => text.includes('SO-UNPAID'))).toContain('原单 ¥60.00 · 剩余 ¥60.00（未支付）')
    expect(options.join(' ')).not.toMatch(/\b(?:unpaid|partial)\b/)
    wrapper.unmount()
  })

  it('后端若误返回已收或其他客户，收款选项仍须只取当前客户未收单', async () => {
    const wrapper = await openReceiptDialog()
    // 显式异常响应模拟：分页形状合法，但包含不符合本次查找条件的记录。
    ordersApi.getSales.mockResolvedValueOnce({ items: sales, total: sales.length })
    await fieldByLabel(wrapper, '客户（筛选）').find('select').setValue('7')
    await flushPromises()
    const options = fieldByLabel(wrapper, '关联单据').findAll('option').map(el => el.text())
    expect(options).toHaveLength(2)
    expect(options.join(' ')).toContain('SO-PARTIAL')
    expect(options.join(' ')).toContain('SO-UNPAID')
    expect(options.join(' ')).not.toContain('SO-PAID')
    expect(options.join(' ')).not.toContain('SO-ANOTHER')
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

// 两张真实资金表独立编号：同一个数值ID绝不能代替收/付款类型。
const FOCUS_RECEIPT = { id: 1, account_id: 1, receipt_type: 'sale',
  receipt_date: '2026-06-20T00:00:00', amount: '51.00', description: '真实收款原单' }
const FOCUS_PAYMENT = { id: 1, account_id: 1, payment_type: 'purchase',
  payment_date: '2026-06-12T00:00:00', amount: '43.00', description: '真实付款原单' }

async function mountFundFocus(kind, wire) {
  const pinia = selectedLedgerPinia()
  const router = createRouter({ history: createMemoryHistory(),
    routes: [{ path: '/fund-transactions', component: FundTransactions }] })
  const api = kind === 'receipt' ? receiptsApi.getReceipt : paymentsApi.getPayment
  api.mockResolvedValueOnce(wire)
  await router.push({ path: '/fund-transactions', query: {
    tab: kind, source_id: '1', source_account: '1', source_instance: testBinding._boundInstanceId,
    source_ledger: testBinding._boundLedgerUid, source_session: String(testBinding._boundAuthSession),
  } })
  const wrapper = mount(FundTransactions, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return { wrapper, card: () => wrapper.get('[data-testid="fund-source-focus"]').text(), api }
}

describe('资金原单专属类型和完整读回', () => {
  const cases = [
    { kind: 'receipt', right: FOCUS_RECEIPT, wrong: FOCUS_PAYMENT, date: 'receipt_date', label: '原收款单' },
    { kind: 'payment', right: FOCUS_PAYMENT, wrong: FOCUS_RECEIPT, date: 'payment_date', label: '原付款单' },
  ]
  it.each(cases)('$kind 合法同账原件的日期、金额和摘要都真实显示', async ({kind, right, date, label}) => {
    const {wrapper,card,api} = await mountFundFocus(kind,right)
    try {
      expect(card()).toContain(label)
      expect(card()).toContain(right[date].slice(0,10))
      expect(card()).toContain(right.amount)
      expect(card()).toContain(right.description)
      expect(card()).not.toContain('原单读取失败')
      expect(api).toHaveBeenCalledTimes(1)
      expect(api).toHaveBeenCalledWith(1, testBinding)
    } finally { wrapper.unmount() }
  })
  it.each(cases)('$kind 同号同账的另一资金类型绝不能冒充原单', async ({kind,wrong}) => {
    const {wrapper,card} = await mountFundFocus(kind,wrong)
    try {
      expect(card()).toContain('原单读取失败')
      expect(card()).not.toContain(wrong.description)
      expect(card()).not.toContain(wrong.amount)
      expect(card()).not.toContain('已按当前账套、原单编号读取记录')
    } finally { wrapper.unmount() }
  })
  const badCases=cases.flatMap(({kind,right,date}) => [
    {kind, name:'缺少专属日期', wire:Object.fromEntries(Object.entries(right).filter(([key])=>key!==date))},
    {kind, name:'缺金额', wire:Object.fromEntries(Object.entries(right).filter(([key])=>key!=='amount'))},
    {kind, name:'空金额', wire:{...right,amount:null}},
    {kind, name:'错日期格式', wire:{...right,[date]:'not-a-date'}},
    {kind, name:'缺资金类型', wire:Object.fromEntries(Object.entries(right).filter(([key])=>key!==kind+'_type'))},
    {kind, name:'混入另一资金类型', wire:{...right,[kind==='receipt'?'payment_type':'receipt_type']:'wrong'}},
    {kind, name:'非数金额', wire:{...right,amount:'坏金额'}},
    {kind, name:'缺摘要', wire:Object.fromEntries(Object.entries(right).filter(([key])=>key!=='description'))},
    {kind, name:'错原件ID', wire:{...right,id:2}},
    {kind, name:'异账', wire:{...right,account_id:2}},
  ])
  it.each(badCases)('$kind $name 不发布为已核实的原单', async ({kind,wire}) => {
    const {wrapper,card} = await mountFundFocus(kind,wire)
    try {
      expect(card()).toContain('原单读取失败')
      expect(card()).not.toContain('已按当前账套、原单编号读取记录')
    } finally { wrapper.unmount() }
  })
})

describe('收款提交原次回执',()=>{
  const payload={receipt_type:'sale',related_entity_type:'sale_order',related_entity_id:7,
    receipt_method:'company',bank_account_id:4,receipt_date:'2026-06-20',amount:'50.00',
    idempotency_key:'fund-transactions.receipt-intent.v1:one',description:'销售收款'}
  const receipt={...payload,id:5,account_id:1,idempotency_key:'key:'+payload.idempotency_key,receipt_date:'2026-06-20T00:00:00'}
  const response={success:true,entity_type:'receipt',entity_id:5,data:receipt}
  it.each([
    ['失败回执',{...response,success:false}],
    ['错误原单',{...response,entity_id:6}],
    ['其他账本',{...response,data:{...receipt,account_id:2}}],
    ['错误金额',{...response,data:{...receipt,amount:'49.00'}}],
    ['错误日期',{...response,data:{...receipt,receipt_date:'2026-06-21T00:00:00'}}],
    ['其他订单',{...response,data:{...receipt,related_entity_id:8}}],
    ['不同幂等键',{...response,data:{...receipt,idempotency_key:'other'}}],
  ])('拒绝%s且保留原次待核',async(_name,bad)=>{
    const pinia=selectedLedgerPinia(),router=createRouter({history:createMemoryHistory(),
      routes:[{path:'/fund-transactions',component:FundTransactions}]})
    await router.push('/fund-transactions?tab=receipt')
    const wrapper=mount(FundTransactions,{global:{plugins:[pinia,router],stubs,directives:{loading:{}}}})
    try{
      await flushPromises()
      const state=wrapper.vm.$.setupState
      state.mode='receipt';state.openCreateDialog()
      await flushPromises()
      const key=state.receiptRequestId
      const input={...payload,idempotency_key:key}
      const returned={...bad,data:{...bad.data,
        idempotency_key:bad.data.idempotency_key===receipt.idempotency_key?'key:'+key:bad.data.idempotency_key}}
      receiptsApi.createReceipt.mockResolvedValueOnce(returned)
      await expect(state.createFundRecord(input,{_boundAccountId:'1'})).rejects.toThrow('回执待核')
      expect(state.uncertainReceipt).toEqual(input)
    }finally{wrapper.unmount()}
  })
  it('同账同原次的真实形状可以返回',async()=>{
    const pinia=selectedLedgerPinia(),router=createRouter({history:createMemoryHistory(),
      routes:[{path:'/fund-transactions',component:FundTransactions}]})
    await router.push('/fund-transactions?tab=receipt')
    const wrapper=mount(FundTransactions,{global:{plugins:[pinia,router],stubs,directives:{loading:{}}}})
    try{
      await flushPromises()
      receiptsApi.createReceipt.mockResolvedValueOnce(response)
      await expect(wrapper.vm.$.setupState.createFundRecord(payload,{_boundAccountId:'1'})).resolves.toEqual(response)
    }finally{wrapper.unmount()}
  })
})
