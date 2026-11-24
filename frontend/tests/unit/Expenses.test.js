import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import Expenses from '../../src/views/Expenses.vue'

vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn(), createExpense: vi.fn(), updateExpense: vi.fn(), reverseExpense: vi.fn() }
}))
vi.mock('../../src/api/payments', () => ({
  default: { createPayment: vi.fn() }
}))
vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() }
}))
vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  return { default: { getEnums }, getEnums }
})

import expensesApi from '../../src/api/expenses'
import commonApi from '../../src/api/common'

// 简易表格桩：把行的默认插槽真正渲染出来，才能断言付款状态单元格的中文文案
const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /><slot name="empty" v-if="!data.length" /></div>'
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label', 'prop'],
  template: '<div class="el-table-column-stub" :data-label="label"><span v-for="row in tableData()" :key="row.id" class="cell"><slot :row="row">{{ row[prop] }}</slot></span></div>'
}

const stubs = {
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /><slot name="extra-actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  ActionColumn: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true
}

function createWrapper() {
  const pinia = createPinia()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/expense-outlay', component: Expenses }]
  })
  return { pinia, router }
}

async function mountExpenses() {
  const { pinia, router } = createWrapper()
  await router.push('/expense-outlay')
  return mount(Expenses, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
}

function paymentStatusCell(wrapper) {
  return wrapper.findAll('.el-table-column-stub')
    .find(column => column.attributes('data-label') === '付款状态')
}

const expense = payment_status => ({
  id: 1,
  expense_date: '2026-10-01',
  category: '房租',
  functional_category: '管理费用',
  amount: '100.00',
  payment_status,
  description: '深链样例'
})

beforeEach(() => {
  vi.clearAllMocks()
  expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })
  commonApi.getEnums.mockResolvedValue({
    values: { payment_status: ['paid', 'unpaid'] },
    labels: { payment_status: { paid: '已支付', unpaid: '未支付' } }
  })
})

describe('费用页冲红状态', () => {
  it('已冲红费用行显示已冲红标记，与筛选合计口径一致', async () => {
    expensesApi.getExpenses.mockResolvedValue({
      total: 1,
      items: [{ ...expense('unpaid'), is_reversed: true }]
    })
    const wrapper = await mountExpenses()
    await flushPromises()

    const statusCell = wrapper.findAll('.el-table-column-stub')
      .find(column => column.attributes('data-label') === '状态')
    expect(statusCell?.text()).toContain('已冲红')
    wrapper.unmount()
  })
})

describe('费用页付款状态', () => {
  it('直接打开页面就加载枚举并把未支付显示为中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('unpaid')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(commonApi.getEnums).toHaveBeenCalled()
    expect(paymentStatusCell(wrapper)?.text()).toContain('未支付')
    expect(wrapper.text()).not.toContain('unpaid')
    wrapper.unmount()
  })

  it('直接打开页面把已支付显示为中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('paid')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('已支付')
    expect(wrapper.text()).not.toMatch(/\bpaid\b/)
    wrapper.unmount()
  })

  it('直接打开页面把部分支付显示为中文', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: { payment_status: ['paid', 'partial', 'unpaid'] },
      labels: { payment_status: { paid: '已支付', partial: '部分支付', unpaid: '未支付' } }
    })
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('partial')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('部分支付')
    expect(wrapper.text()).not.toMatch(/\bpartial\b/)
    wrapper.unmount()
  })

  it('枚举未返回时不显示 unpaid，返回后再显示中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('unpaid')] })
    const pendingEnums = {}
    commonApi.getEnums.mockReturnValue(new Promise(resolve => { pendingEnums.resolve = resolve }))
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toBe('-')
    expect(wrapper.text()).not.toContain('unpaid')

    pendingEnums.resolve({
      values: { payment_status: ['paid', 'unpaid'] },
      labels: { payment_status: { paid: '已支付', unpaid: '未支付' } }
    })
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('未支付')
    wrapper.unmount()
  })
})
