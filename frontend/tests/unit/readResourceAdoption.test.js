/**
 * #368 全站收敛：读取失败不得渲染成「暂无数据」。
 *
 * 这批页面原先都是 `catch → 空数组/null` 加一个空态文案，读取失败时用户看到的是
 * 「暂无记录 / 暂无数据，请先设置期初余额」——把「没读到」说成了「确实没有」。
 *
 * 判据用两条互补的断言，避免被模板桩的渲染时序干扰：
 * 1. 资源的 status 必须是 error（状态机层面：失败没有被吞成成功）；
 * 2. 页面文本不得出现空态文案（渲染层面：用户看不到「暂无」）。
 * 空态只在「成功且确实为空」时才允许出现，同样用这两条反证。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import {fixtureLedger} from './ledgerScopeFixture'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(),
    getPersonalAdvanceTotals: vi.fn(),
    getUnallocatedRepayments: vi.fn(),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
  },
}))
vi.mock('../../src/api/finance', () => ({
  default: {
    getOpeningBalances: vi.fn(),
    getBalanceSheet: vi.fn(),
    getIncomeStatement: vi.fn(),
    getFinancialSummary: vi.fn(),
    getCashFlowStatement: vi.fn(),
    getCashFlowTransactions: vi.fn(),
  },
}))
vi.mock('../../src/api/fixedAssets', () => ({
  default: { getFixedAssets: vi.fn(), createFixedAsset: vi.fn(), updateFixedAsset: vi.fn() },
}))
vi.mock('../../src/api/personal', () => ({
  default: {
    getPersonalTransactions: vi.fn(),
    getPersonalSummary: vi.fn(),
    getPersonalCategorySummary: vi.fn(),
    getPersonalMonthlySummary: vi.fn(),
  },
}))
vi.mock('../../src/api/qualification', () => ({
  default: { listQualificationFacts: vi.fn(), resolveQualification: vi.fn() },
}))
vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn(), getRecurringPlans: vi.fn(), getRecurringGaps: vi.fn() },
}))
vi.mock('../../src/api/intake', () => ({
  default: { listIntakes: vi.fn() },
  INTAKE_CHANGED_EVENT: 'intake-changed',
}))
vi.mock('../../src/api/projects', () => ({
  default: { getProjects: vi.fn(), getCollectableAdvances: vi.fn() },
}))
vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() },
}))
vi.mock('../../src/api/bankReconcile', () => ({
  default: { getReconciliation: vi.fn() },
}))
vi.mock('../../src/api/receipts', () => ({ default: { getReceipts: vi.fn() } }))
vi.mock('../../src/api/payments', () => ({ default: { getPayments: vi.fn() } }))
vi.mock('../../src/api/orders', () => ({ default: { getSales: vi.fn(), getPurchases: vi.fn() } }))
vi.mock('../../src/api/partners', () => ({ default: { getCustomers: vi.fn() } }))
// 图表在 happy-dom 里没有 canvas：不 mock 会在渲染期抛 getContext
vi.mock('vue-echarts', () => ({ default: { name: 'VChart', template: '<div class="chart-stub" />' } }))
vi.mock('echarts/core', () => ({ use: vi.fn() }))
vi.mock('echarts/charts', () => ({ BarChart: {}, LineChart: {} }))
vi.mock('echarts/components', () => ({
  GridComponent: {}, TooltipComponent: {}, LegendComponent: {},
}))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))

import PersonalAdvances from '../../src/views/PersonalAdvances.vue'
import Personal from '../../src/views/Personal.vue'
import FixedAssetsTab from '../../src/components/FixedAssetsTab.vue'
import OpeningBalanceTab from '../../src/components/OpeningBalanceTab.vue'
import BalanceSheet from '../../src/components/BalanceSheet.vue'
import IncomeStatement from '../../src/components/IncomeStatement.vue'
import FinancialSummary from '../../src/components/FinancialSummary.vue'
import CashFlow from '../../src/views/CashFlow.vue'
import advancesApi from '../../src/api/personalAdvances'
import financeApi from '../../src/api/finance'
import fixedAssetsApi from '../../src/api/fixedAssets'
import personalApi from '../../src/api/personal'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const stubs = {
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  StatCards: true,
  ActionColumn: true,
  AccountingTip: true,
  ReportFieldDrill: true,
  ImageUpload: true,
  Plus: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-row': { template: '<div><slot /></div>' },
  'el-col': { template: '<div><slot /></div>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-pagination': true,
  'el-image': true,
  'el-upload': { template: '<div><slot /></div>' },
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio': { template: '<label><slot /></label>' },
  'el-radio-button': { template: '<label><slot /></label>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': true,
  'el-input-number': true,
  'el-date-picker': true,
  'el-button': { template: '<button><slot /></button>' },
  // 项目现成的表格桩：无数据时才渲染 #empty，有数据时逐行提供 row 作用域
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-empty': {
    props: ['description'],
    // 透传 attrs：data-testid 挂在 el-empty 上，桩丢掉它会让断言误判
    inheritAttrs: false,
    template: '<div class="el-empty" v-bind="$attrs">{{ description }}</div>',
  },
  'el-alert': {
    props: ['title'],
    inheritAttrs: false,
    template: '<div class="el-alert" v-bind="$attrs"><slot name="title" />{{ title }}<slot /></div>',
  },
  'el-tag': { template: '<span><slot /></span>' },
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
  'el-switch': true,
  'el-dropdown': { template: '<div><slot /></div>' },
  'el-dropdown-menu': { template: '<div><slot /></div>' },
  'el-dropdown-item': { template: '<div><slot /></div>' },
  vChart: { template: '<div />' },
}

async function mountPage(component, route = '/') {
  const pinia = createPinia()
  localStorage.clear();fixtureLedger(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push(route)
  const wrapper = mount(component, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

/** 取组件里的取数资源状态（各页面命名不同，逐个列出） */
function statusOf(wrapper, name) {
  return wrapper.vm.$.setupState[name]?.status?.value
}

const FAILURE = new Error('500 Internal Server Error')

beforeEach(() => {
  vi.clearAllMocks()
  advancesApi.getPersonalAdvanceTotals.mockResolvedValue({
    total_amount: 0, paid_amount: 0, remaining_amount: 0,
    pending_repayment_amount: 0, remaining_after_pending: 0,
  })
  advancesApi.getUnallocatedRepayments.mockResolvedValue([])
  // 个人页的图表 computed 会对返回值直接 .map：形状必须是数组，给 {} 会在渲染期抛
  // 「data.map is not a function」，把整个测试文件带成未处理异常
  personalApi.getPersonalSummary.mockResolvedValue({})
  personalApi.getPersonalCategorySummary.mockResolvedValue([])
  personalApi.getPersonalMonthlySummary.mockResolvedValue([])
})

describe('#368 列表页：读取失败落 error，页面不显示「暂无记录」', () => {
  it('个人垫付：失败时资源落 error，页面不出现「暂无垫付记录」', async () => {
    advancesApi.getPersonalAdvances.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(PersonalAdvances, '/personal-advances')
    expect(statusOf(wrapper, 'listResource')).toBe('error')
    // 强断言：错误分支必须真的渲染出来，否则「不出现空态」可能只是空态槽没渲染
    expect(wrapper.find('[data-testid="advances-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无垫付记录')
    wrapper.unmount()
  })

  it('个人垫付：成功且确实为空时才显示「暂无垫付记录」', async () => {
    advancesApi.getPersonalAdvances.mockResolvedValue({ items: [], total: 0 })
    const wrapper = await mountPage(PersonalAdvances, '/personal-advances')
    expect(statusOf(wrapper, 'listResource')).toBe('success')
    expect(wrapper.text()).toContain('暂无垫付记录')
    wrapper.unmount()
  })

  it('个人流水：失败时资源落 error，页面不出现「暂无个人流水记录」', async () => {
    personalApi.getPersonalTransactions.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(Personal, '/personal')
    expect(statusOf(wrapper, 'listResource')).toBe('error')
    expect(wrapper.find('[data-testid="personal-list-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无个人流水记录')
    wrapper.unmount()
  })

  it('固定资产：失败时资源落 error，页面不出现「暂无固定资产」', async () => {
    fixedAssetsApi.getFixedAssets.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(FixedAssetsTab)
    expect(statusOf(wrapper, 'listResource')).toBe('error')
    expect(wrapper.find('[data-testid="fixed-assets-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无固定资产')
    wrapper.unmount()
  })

  it('期初余额历史：失败时资源落 error，页面不出现「暂无历史记录」', async () => {
    financeApi.getOpeningBalances.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(OpeningBalanceTab)
    expect(statusOf(wrapper, 'historyResource')).toBe('error')
    expect(wrapper.find('[data-testid="opening-balance-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无历史记录')
    wrapper.unmount()
  })

  it('现金流水：失败时资源落 error，页面不出现「暂无流水记录」', async () => {
    financeApi.getCashFlowStatement.mockRejectedValue(FAILURE)
    financeApi.getCashFlowTransactions.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(CashFlow, '/cash-flows')
    expect(statusOf(wrapper, 'txResource')).toBe('error')
    expect(wrapper.find('[data-testid="cash-flow-tx-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无流水记录')
    wrapper.unmount()
  })

  it('现金流水：成功且确实为空时才显示「暂无流水记录」', async () => {
    const activity = { inflows: 0, outflows: 0, net: 0 }
    financeApi.getCashFlowStatement.mockResolvedValue({
      net_cash_flow: 0,
      beginning_cash_balance: 0,
      ending_cash_balance: 0,
      operating_activities: activity,
      investing_activities: activity,
      financing_activities: activity,
    })
    financeApi.getCashFlowTransactions.mockResolvedValue({ items: [], total: 0 })
    const wrapper = await mountPage(CashFlow, '/cash-flows')
    expect(statusOf(wrapper, 'txResource')).toBe('success')
    expect(wrapper.text()).toContain('暂无流水记录')
    wrapper.unmount()
  })
})

describe('#368 报表组件：读取失败落 error，页面不显示「暂无数据」', () => {
  it('资产负债表：失败时资源落 error，页面不出现「暂无数据，请先设置期初余额」', async () => {
    financeApi.getBalanceSheet.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(BalanceSheet)
    expect(statusOf(wrapper, 'sheetResource')).toBe('error')
    expect(wrapper.find('[data-testid="balance-sheet-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无数据，请先设置期初余额')
    wrapper.unmount()
  })

  it('利润表：失败时资源落 error，页面不出现「暂无数据，请先录入业务数据」', async () => {
    financeApi.getIncomeStatement.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(IncomeStatement)
    expect(statusOf(wrapper, 'sheetResource')).toBe('error')
    expect(wrapper.find('[data-testid="income-statement-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无数据，请先录入业务数据')
    wrapper.unmount()
  })

  it('财务汇总：失败时资源落 error，页面不出现「暂无数据，请先设置期初余额」', async () => {
    financeApi.getFinancialSummary.mockRejectedValue(FAILURE)
    const wrapper = await mountPage(FinancialSummary)
    expect(statusOf(wrapper, 'summaryResource')).toBe('error')
    expect(wrapper.find('[data-testid="financial-summary-error"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无数据，请先设置期初余额')
    wrapper.unmount()
  })
})

describe('#368 报表组件：响应缺契约键落 error，不折成空数据', () => {
  it('财务汇总缺 balance_sheet 时落 error', async () => {
    financeApi.getFinancialSummary.mockResolvedValue({ opening_balance_exists: true })
    const wrapper = await mountPage(FinancialSummary)
    expect(statusOf(wrapper, 'summaryResource')).toBe('error')
    wrapper.unmount()
  })

  it('资产负债表响应是空对象时落 error', async () => {
    financeApi.getBalanceSheet.mockResolvedValue({})
    const wrapper = await mountPage(BalanceSheet)
    expect(statusOf(wrapper, 'sheetResource')).toBe('error')
    wrapper.unmount()
  })

  it('列表响应缺 items 时落 error，不折成成功空列表', async () => {
    advancesApi.getPersonalAdvances.mockResolvedValue({ total: 3 })
    const wrapper = await mountPage(PersonalAdvances, '/personal-advances')
    expect(statusOf(wrapper, 'listResource')).toBe('error')
    expect(wrapper.text()).not.toContain('暂无垫付记录')
    wrapper.unmount()
  })
})
