import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * #355：两个看板共用同一套取数与同一份键名映射
 *
 * 故障形态（改动前）：`useDashboardData` 只服务工作台，财务总览在自己的
 * `loadAll` 里把同一批端点手写一遍，`total_inventory_quantity → total_quantity`
 * 的改名因此写了两份。后端改键名时改一处漏一处，漏的那处只会静默显示「取数失败」，
 * 不会红。
 *
 * 这里锁两件事：
 * 1. 同一份后端响应下，两个看板对同一指标渲染出同一个值（键名翻译只有一处）；
 * 2. 财务总览不再持有端点列表（它只摆放，取数归 composable）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import fs from 'node:fs'
import path from 'node:path'
import Dashboard from '../../src/views/Dashboard.vue'
import FinancialOverview from '../../src/views/FinancialOverview.vue'
import { DASHBOARD_INVENTORY_FIELD_KEYS } from '../../src/composables/useDashboardData'

vi.mock('../../src/api/finance', () => ({
  default: {
    getOverview: vi.fn(), getTrend: vi.fn(), getIncomeStatement: vi.fn(),
    getBalanceSheet: vi.fn(), getFinancialSummary: vi.fn(), getCashFlowStatement: vi.fn()
  }
}))
vi.mock('../../src/api/orders', () => ({ default: { getSales: vi.fn() } }))
vi.mock('../../src/api/products', () => ({ default: { getAlerts: vi.fn() } }))
vi.mock('../../src/api/invoices', () => ({
  default: { getTaxReportMonthly: vi.fn(), getIncomeTaxReport: vi.fn() }
}))
vi.mock('../../src/api/expenses', () => ({ default: { getExpenses: vi.fn() } }))
vi.mock('../../src/api/businessFacts', () => ({
  getBusinessFacts: vi.fn(), recordBusinessFact: vi.fn()
}))
vi.mock('echarts/core', () => ({ use: vi.fn() }))
vi.mock('echarts/charts', () => ({ LineChart: {} }))
vi.mock('echarts/components', () => ({ GridComponent: {}, TooltipComponent: {}, LegendComponent: {} }))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))
vi.mock('vue-echarts', () => ({ default: { template: '<div class="chart-stub" />' } }))

import financeApi from '../../src/api/finance'
import ordersApi from '../../src/api/orders'
import productsApi from '../../src/api/products'
import invoicesApi from '../../src/api/invoices'
import expensesApi from '../../src/api/expenses'
import { getBusinessFacts } from '../../src/api/businessFacts'

// 同一份后端响应：库存总量在概览里叫 total_inventory_quantity，两个看板都必须显示 89 件
const OVERVIEW = {
  total_stock_value: 12345.5,
  total_inventory_quantity: 89,
  total_products: 12,
  negative_stock_count: 2
}
const INVENTORY_QUANTITY = String(OVERVIEW[DASHBOARD_INVENTORY_FIELD_KEYS.total_quantity])

const stubs = {
  KpiCard: {
    props: ['value'],
    template: '<div class="kpi-card">{{ value }}<slot /><slot name="default" /></div>'
  },
  'el-alert': { template: '<div><slot name="title" /></div>' },
  'el-empty': { props: ['description'], template: '<div class="el-empty-stub">{{ description }}</div>' },
  'el-button': { template: '<button><slot /></button>' },
  DashboardTodo: { template: '<div />' },
  DashboardFacts: { template: '<div />' }
}

function routerFor(route) {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: Dashboard },
      { path: '/financial-overview', component: FinancialOverview },
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } }
    ]
  })
}

async function mountView(component, route) {
  const pinia = createLedgerPinia()
  const router = routerFor(route)
  await router.push(route)
  const wrapper = mount(component, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  financeApi.getOverview.mockResolvedValue(OVERVIEW)
  financeApi.getTrend.mockResolvedValue([])
  financeApi.getIncomeStatement.mockResolvedValue({ revenue: 500, net_profit: 100 })
  financeApi.getBalanceSheet.mockResolvedValue({ accounts_receivable: 220, accounts_payable: 140 })
  financeApi.getFinancialSummary.mockResolvedValue({
    balance_sheet: { total_assets: 1000, total_liabilities: 400, total_equity: 600, total_current_assets: 800 },
    opening_balance_exists: true
  })
  financeApi.getCashFlowStatement.mockResolvedValue({ net_cash_flow: 50 })
  ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })
  productsApi.getAlerts.mockResolvedValue([])
  invoicesApi.getTaxReportMonthly.mockResolvedValue({ tax_payable: 30 })
  invoicesApi.getIncomeTaxReport.mockResolvedValue({ tax_amount: 20 })
  expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })
  getBusinessFacts.mockResolvedValue({ confirmed: [], unconfirmed: [], conflicts: [], total: 0 })
})

describe('#355 两个看板对同一指标给出一致的显示', () => {
  it('库存总量：同一份概览响应，工作台与财务总览显示同一个值', async () => {
    const dashboard = await mountView(Dashboard, '/')
    const overview = await mountView(FinancialOverview, '/financial-overview')

    expect(dashboard.text()).toContain(`${INVENTORY_QUANTITY} 件`)
    expect(overview.text()).toContain(`${INVENTORY_QUANTITY} 件`)
    dashboard.unmount()
    overview.unmount()
  })

  it('库存资金：两个看板显示同一金额', async () => {
    const dashboard = await mountView(Dashboard, '/')
    const overview = await mountView(FinancialOverview, '/financial-overview')

    expect(dashboard.text()).toContain('12,345.50')
    expect(overview.text()).toContain('12,345.50')
    dashboard.unmount()
    overview.unmount()
  })

  it('库存键名漂移：两个看板同时转为取数失败，不一边显示 0 一边显示失败', async () => {
    // 后端把 total_inventory_quantity 改名：翻译表没跟着改，两边必须同型失败
    financeApi.getOverview.mockResolvedValue({ ...OVERVIEW, total_inventory_quantity: undefined })
    const dashboard = await mountView(Dashboard, '/')
    const overview = await mountView(FinancialOverview, '/financial-overview')

    expect(dashboard.text()).toContain('取数失败')
    expect(overview.text()).toContain('取数失败')
    expect(dashboard.text()).not.toContain('0 件')
    expect(overview.text()).not.toContain('0 件')
    dashboard.unmount()
    overview.unmount()
  })
})

describe('#368 预警读取失败不得宣称库存状况良好', () => {
  it('工作台：预警请求失败时给错误条与重试，不显示「暂无预警，库存状况良好」', async () => {
    productsApi.getAlerts.mockRejectedValue(new Error('500 Internal Server Error'))
    const dashboard = await mountView(Dashboard, '/')

    expect(dashboard.find('[data-testid="alerts-error"]').exists()).toBe(true)
    expect(dashboard.find('[data-testid="alerts-empty"]').exists()).toBe(false)
    expect(dashboard.text()).not.toContain('暂无预警，库存状况良好')
    dashboard.unmount()
  })

  it('工作台：预警确实为空时才显示「暂无预警，库存状况良好」，且不显示错误条', async () => {
    productsApi.getAlerts.mockResolvedValue([])
    const dashboard = await mountView(Dashboard, '/')

    expect(dashboard.find('[data-testid="alerts-empty"]').exists()).toBe(true)
    expect(dashboard.text()).toContain('暂无预警，库存状况良好')
    expect(dashboard.find('[data-testid="alerts-error"]').exists()).toBe(false)
    dashboard.unmount()
  })

  it('工作台：预警失败后重试成功，错误条消失并换成列表', async () => {
    productsApi.getAlerts
      .mockRejectedValueOnce(new Error('500 Internal Server Error'))
      .mockResolvedValueOnce([{ product_id: 1, product_name: '虚构商品', product_sku: 'SKU-1', quantity: -2 }])
    const dashboard = await mountView(Dashboard, '/')
    const errorBox = dashboard.find('[data-testid="alerts-error"]')
    expect(errorBox.exists()).toBe(true)

    await errorBox.find('button').trigger('click')
    await flushPromises()

    expect(dashboard.find('[data-testid="alerts-error"]').exists()).toBe(false)
    expect(dashboard.text()).toContain('虚构商品')
    dashboard.unmount()
  })

  it('财务总览：预警失败时显示「预警数取数失败」，不显示「0 项预警」', async () => {
    productsApi.getAlerts.mockRejectedValue(new Error('500 Internal Server Error'))
    const overview = await mountView(FinancialOverview, '/financial-overview')

    expect(overview.text()).toContain('预警数取数失败')
    expect(overview.text()).not.toContain('0 项预警')
    overview.unmount()
  })
})

describe('#355 财务总览不再持有端点列表', () => {
  it('页面源码里没有 api 模块调用，取数只在 composable 里', () => {
    const source = fs.readFileSync(
      path.resolve(__dirname, '../../src/views/FinancialOverview.vue'),
      'utf-8'
    )
    for (const call of ['financeApi.', 'productsApi.', 'invoicesApi.', 'expensesApi.']) {
      expect(source).not.toContain(call)
    }
    expect(source).toContain('useFinancialOverview')
  })

  it('total_inventory_quantity 的改名只在前端一处出现', () => {
    const srcDir = path.resolve(__dirname, '../../src')
    const hits = []
    const walk = (dir) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name)
        if (entry.isDirectory()) walk(full)
        else if (/\.(js|vue)$/.test(entry.name)) {
          // 只数代码行：注释里提到旧键名不算第二处翻译
          const code = fs.readFileSync(full, 'utf-8')
            .split('\n')
            .filter(line => !line.trim().startsWith('//'))
            .join('\n')
          const count = (code.match(/total_inventory_quantity/g) || []).length
          if (count) hits.push([path.relative(srcDir, full).split(path.sep).join('/'), count])
        }
      }
    }
    walk(srcDir)
    expect(hits).toEqual([['composables/useDashboardData.js', 1]])
  })
})
