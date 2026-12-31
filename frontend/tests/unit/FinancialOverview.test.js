import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import FinancialOverview from '../../src/views/FinancialOverview.vue'

vi.mock('../../src/api/finance', () => ({
  default: {
    getFinancialSummary: vi.fn(),
    getIncomeStatement: vi.fn(),
    getCashFlowStatement: vi.fn(),
    getOverview: vi.fn()
  }
}))
vi.mock('../../src/api/products', () => ({
  default: { getAlerts: vi.fn() }
}))
vi.mock('../../src/api/invoices', () => ({
  default: { getTaxReportMonthly: vi.fn(), getIncomeTaxReport: vi.fn() }
}))
vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn() }
}))

import financeApi from '../../src/api/finance'
import productsApi from '../../src/api/products'
import invoicesApi from '../../src/api/invoices'
import expensesApi from '../../src/api/expenses'

const stubs = {
  KpiCard: {
    props: ['value'],
    template: '<div class="kpi-card">{{ value }}<slot /><slot name="default" /></div>'
  },
  'el-alert': { template: '<div><slot name="title" /></div>' },
  'el-empty': { props: ['description'], template: '<div class="el-empty-stub">{{ description }}<slot /></div>' },
  'el-button': { template: '<button><slot /></button>' }
}

async function mountOverview() {
  const pinia = createLedgerPinia()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/financial-overview', component: FinancialOverview }]
  })
  await router.push('/financial-overview')
  const wrapper = mount(FinancialOverview, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
  await flushPromises()
  return wrapper
}

// 不 flush：用来观察「请求还没回来」那一刻页面上写的是什么
function mountOverviewWithoutFlush() {
  const pinia = createLedgerPinia()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/financial-overview', component: FinancialOverview }]
  })
  router.push('/financial-overview')
  return mount(FinancialOverview, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  financeApi.getFinancialSummary.mockResolvedValue({
    balance_sheet: {
      total_assets: 1000, total_liabilities: 400, total_equity: 600,
      total_current_assets: 800, monetary_funds: 100, accounts_receivable: 200,
      inventory: 300, accounts_payable: 400, other_payable: 0,
      tax_payable: 0, paid_in_capital: 600, retained_earnings: 0
    },
    opening_balance_exists: true
  })
  financeApi.getIncomeStatement.mockResolvedValue({
    revenue: 500, cost_of_goods_sold: 300, gross_profit: 200,
    total_operating_expenses: 100, net_profit: 100,
  })
  financeApi.getCashFlowStatement.mockResolvedValue({ net_cash_flow: 50 })
  financeApi.getOverview.mockResolvedValue({
    total_stock_value: 300, total_inventory_quantity: 5,
    total_products: 1, negative_stock_count: 0,
  })
  productsApi.getAlerts.mockResolvedValue([])
  invoicesApi.getTaxReportMonthly.mockResolvedValue({ tax_payable: 0 })
  invoicesApi.getIncomeTaxReport.mockResolvedValue({ tax_amount: 0 })
  expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })
})

describe('财务总览取数失败', () => {
  it('金额接口失败时显示取数失败，不把失败伪装成 0.00', async () => {
    financeApi.getFinancialSummary.mockRejectedValue(new Error('summary 不可用'))
    financeApi.getIncomeStatement.mockRejectedValue(new Error('income 不可用'))
    financeApi.getCashFlowStatement.mockRejectedValue(new Error('cashflow 不可用'))
    financeApi.getOverview.mockRejectedValue(new Error('overview 不可用'))
    invoicesApi.getTaxReportMonthly.mockRejectedValue(new Error('vat 不可用'))
    invoicesApi.getIncomeTaxReport.mockRejectedValue(new Error('income tax 不可用'))
    const wrapper = await mountOverview()

    expect(wrapper.text()).toContain('取数失败')
    expect(wrapper.text()).not.toContain('0.00')
    expect(wrapper.find('[data-field="accounts_receivable"]').exists()).toBe(true)
    expect(wrapper.find('[data-field="net_profit"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('数据还没回来时显示取数中，不提前宣称取数失败', async () => {
    // 挂起摘要请求：此时页面已经渲染出卡片，但金额一个都还没到。
    // 这段窗口里说「取数失败」等于宣称一个尚未发生的错误，用户看到会以为系统坏了。
    let release
    const pending = new Promise(resolve => { release = resolve })
    financeApi.getFinancialSummary.mockReturnValue(pending)
    // 其余请求正常返回：loading 由整个 Promise.all 收尾，全挂起就永远看不到落定态
    const wrapper = mountOverviewWithoutFlush()
    await wrapper.vm.$nextTick()

    const kpi = wrapper.find('[data-field="accounts_receivable"]')
    expect(kpi.exists()).toBe(true)
    expect(kpi.text()).toBe('取数中…')
    expect(wrapper.text()).not.toContain('取数失败')

    // 摘要到达后换成金额，占位文案必须消失
    release({
      balance_sheet: { accounts_receivable: 200, total_assets: 1000, total_liabilities: 0, total_equity: 1000 },
      opening_balance_exists: true
    })
    await flushPromises()
    expect(wrapper.find('[data-field="accounts_receivable"]').text()).toBe('200.00')
    wrapper.unmount()
  })
})

describe('财务总览近期费用', () => {
  it('无费用时显示明确空状态，不显示空白表格', async () => {
    const wrapper = await mountOverview()

    const empty = wrapper.find('[data-testid="recent-expenses-empty"]')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('暂无费用记录')
    expect(wrapper.find('.fo-tbl').exists()).toBe(false)
    wrapper.unmount()
  })

  it('有费用时保留原表格与金额格式，不显示空状态', async () => {
    expensesApi.getExpenses.mockResolvedValue({
      total: 1,
      items: [{ id: 1, expense_date: '2026-10-02', category: '房租', amount: '1234.5', description: '办公室租金' }]
    })
    const wrapper = await mountOverview()

    expect(wrapper.find('[data-testid="recent-expenses-empty"]').exists()).toBe(false)
    const table = wrapper.find('.fo-tbl')
    expect(table.exists()).toBe(true)
    const dataRows = table.findAll('tr').filter(row => row.find('td').exists())
    expect(dataRows).toHaveLength(1)
    expect(dataRows[0].findAll('td')).toHaveLength(4)
    expect(dataRows[0].findAll('td')[2].text()).toBe('-1,234.50')
    wrapper.unmount()
  })

  it('费用接口失败时显示读取失败，不把失败当成没有费用', async () => {
    expensesApi.getExpenses.mockRejectedValue(new Error('费用接口不可用'))
    const wrapper = await mountOverview()

    expect(wrapper.text()).toContain('部分数据加载失败')
    const error = wrapper.find('[data-testid="recent-expenses-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('费用数据读取失败，不能当作没有费用')
    expect(wrapper.find('[data-testid="recent-expenses-empty"]').exists()).toBe(false)
    expect(wrapper.find('.fo-tbl').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('暂无费用记录')
    wrapper.unmount()
  })

  it('局部重试成功后总错误提示也消失', async () => {
    expensesApi.getExpenses
      .mockRejectedValueOnce(new Error('费用接口不可用'))
      .mockResolvedValueOnce({
        total: 1,
        items: [{ id: 1, expense_date: '2026-10-02', category: '房租', amount: '1234.5', description: '办公室租金' }],
      })
    const wrapper = await mountOverview()
    expect(wrapper.text()).toContain('部分数据加载失败')

    await wrapper.find('[data-testid="recent-expenses-error"] button').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="recent-expenses-error"]').exists()).toBe(false)
    expect(wrapper.find('.fo-tbl').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('部分数据加载失败')
    wrapper.unmount()
  })
})
