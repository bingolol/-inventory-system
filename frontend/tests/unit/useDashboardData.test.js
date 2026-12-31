import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia } from 'pinia'
import financeApi from '../../src/api/finance'
import ordersApi from '../../src/api/orders'
import productsApi from '../../src/api/products'
import expensesApi from '../../src/api/expenses'
import invoicesApi from '../../src/api/invoices'
import {
  useDashboardData, useFinancialOverview, DASHBOARD_PROFIT_FIELD_KEYS,
} from '../../src/composables/useDashboardData'
import { getMonthRange } from '../../src/utils/date'
import { useAccountStore } from '../../src/stores/account'

vi.mock('../../src/api/finance', () => ({
  default: {
    getBalanceSheet: vi.fn(), getIncomeStatement: vi.fn(), getProfitReport: vi.fn(),
    getOverview: vi.fn(), getTrend: vi.fn(),
    getFinancialSummary: vi.fn(), getCashFlowStatement: vi.fn()
  }
}))
vi.mock('../../src/api/orders', () => ({ default: { getSales: vi.fn(), getPurchases: vi.fn() } }))
vi.mock('../../src/api/products', () => ({ default: { getAlerts: vi.fn() } }))
vi.mock('../../src/api/expenses', () => ({ default: { getExpenses: vi.fn() } }))
vi.mock('../../src/api/invoices', () => ({
  default: { getTaxReportMonthly: vi.fn(), getIncomeTaxReport: vi.fn() }
}))

beforeEach(() => {
  // 取数资源按账本作废旧一代请求，构造它需要 active pinia
  setActivePinia(createLedgerPinia())
  useAccountStore().setCurrentAccount('1')
  vi.clearAllMocks()
})

// 故意让 gross_profit ≠ revenue − cost、net_profit ≠ revenue − cost − 费用合计：
// 前端只要还自己加减，取到的就不是这两个数（#169 的原始故障形态）
const STATEMENT = {
  revenue: 1000,
  cost_of_goods_sold: 600,
  gross_profit: 380,
  selling_expenses: 50,
  administrative_expenses: 100,
  financial_expenses: 10,
  tax_surcharges: 20,
  total_operating_expenses: 180,
  operating_profit: 200,
  non_operating_income: 0,
  non_operating_expense: 5,
  gross_profit_total: 195,
  income_tax_expense: 40,
  net_profit: 155
}

describe('看板金额取申报口径', () => {
  it('五个金额字段逐项等于利润表响应值，不由前端加减得出', async () => {
    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const { profitLoss, errors, loadProfit } = useDashboardData()
    await loadProfit()

    for (const [field, responseKey] of Object.entries(DASHBOARD_PROFIT_FIELD_KEYS)) {
      expect(profitLoss.value[field]).toBe(STATEMENT[responseKey])
    }
    expect(profitLoss.value.gross_profit).toBe(380)
    expect(profitLoss.value.net_profit).toBe(155)
    expect(profitLoss.value.total_expenses).toBe(180)
    expect(errors.value.profit).toBe(false)
  })

  it('费用不再由前端按月份 filter + reduce 求和', async () => {
    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const { loadProfit } = useDashboardData()
    await loadProfit()

    expect(expensesApi.getExpenses).not.toHaveBeenCalled()
  })

  it('销售笔数取销售订单计数，且看板不再调用业务利润接口', async () => {
    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const range = getMonthRange()
    const { profitLoss, loadProfit } = useDashboardData()
    await loadProfit()

    expect(profitLoss.value.sale_count).toBe(7)
    expect(ordersApi.getSales).toHaveBeenCalledWith(
      expect.objectContaining({ start_date: range.start, end_date: range.end, status: 'completed' })
    )
    expect(financeApi.getProfitReport).not.toHaveBeenCalled()
  })

  it('利润表入参用看板月份的起止日，不塞年度或季度累计', async () => {
    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    ordersApi.getSales.mockResolvedValue({ total: 0, items: [] })

    const range = getMonthRange()
    const { profitLoss, loadProfit } = useDashboardData()
    await loadProfit()

    expect(financeApi.getIncomeStatement).toHaveBeenCalledWith(range.start, range.end)
    expect(profitLoss.value.period).toBe(`${range.year}-${String(range.month).padStart(2, '0')}`)
  })
})

describe('看板取数失败不得显示 0', () => {
  it('利润表请求失败时金额全为 null 并置错误态', async () => {
    financeApi.getIncomeStatement.mockRejectedValue(new Error('500 Internal Server Error'))
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const { profitLoss, errors, loadProfit } = useDashboardData()
    await loadProfit()

    for (const field of Object.keys(DASHBOARD_PROFIT_FIELD_KEYS)) {
      expect(profitLoss.value[field]).toBeNull()
    }
    expect(profitLoss.value.sale_count).toBe(7)
    expect(errors.value.profit).toBe(true)
  })

  it('响应缺键同样置错误态，不静默折算成 0（字段名漂移防线）', async () => {
    const drifted = { ...STATEMENT }
    delete drifted.revenue
    financeApi.getIncomeStatement.mockResolvedValue(drifted)
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const { profitLoss, errors, loadProfit } = useDashboardData()
    await loadProfit()

    expect(profitLoss.value.total_revenue).toBeNull()
    expect(profitLoss.value.total_cost).toBe(600)
    expect(errors.value.profit).toBe(true)
  })

  it('重试成功后错误态清除', async () => {
    financeApi.getIncomeStatement.mockRejectedValueOnce(new Error('500'))
    ordersApi.getSales.mockResolvedValue({ total: 7, items: [] })

    const { profitLoss, errors, loadProfit } = useDashboardData()
    await loadProfit()
    expect(errors.value.profit).toBe(true)

    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    await loadProfit()

    expect(errors.value.profit).toBe(false)
    expect(profitLoss.value.net_profit).toBe(155)
  })
})

describe('看板库存概览取数失败不得显示 0（#338）', () => {
  const OVERVIEW = { total_stock_value: 12345.5, total_inventory_quantity: 89, total_products: 12, negative_stock_count: 2 }

  it('成功时逐项等于概览响应值，预警项取预警列表长度', async () => {
    financeApi.getOverview.mockResolvedValue(OVERVIEW)
    productsApi.getAlerts.mockResolvedValue([{ product_id: 1 }, { product_id: 2 }])

    const { inventory, alerts, errors, loadInventory } = useDashboardData()
    await loadInventory()

    expect(inventory.value.total_stock_value).toBe(12345.5)
    expect(inventory.value.total_quantity).toBe(89)
    expect(inventory.value.product_count).toBe(12)
    expect(inventory.value.low_stock_count).toBe(2)
    expect(inventory.value.negative_stock_count).toBe(2)
    expect(alerts.status.value).toBe('success')
    expect(alerts.data.value).toHaveLength(2)
    expect(alerts.empty.value).toBe(false)
    expect(errors.value.inventory).toBe(false)
  })

  it('概览请求失败时数值全为 null 并置错误态，不折算成 0', async () => {
    financeApi.getOverview.mockRejectedValue(new Error('500 Internal Server Error'))
    productsApi.getAlerts.mockResolvedValue([])

    const { inventory, errors, loadInventory } = useDashboardData()
    await loadInventory()

    expect(inventory.value.total_stock_value).toBeNull()
    expect(inventory.value.total_quantity).toBeNull()
    expect(inventory.value.product_count).toBeNull()
    expect(inventory.value.negative_stock_count).toBeNull()
    // 预警列表自身请求成功，预警项仍是真实计数（0 是真实值，不是兜底）
    expect(inventory.value.low_stock_count).toBe(0)
    expect(errors.value.inventory).toBe(true)
  })

  it('概览响应缺键同样置错误态，不静默折算成 0（字段名漂移防线）', async () => {
    financeApi.getOverview.mockResolvedValue({ total_stock_value: 12345.5, total_inventory_quantity: 89 })
    productsApi.getAlerts.mockResolvedValue([])

    const { inventory, errors, loadInventory } = useDashboardData()
    await loadInventory()

    expect(inventory.value.total_stock_value).toBe(12345.5)
    expect(inventory.value.product_count).toBeNull()
    expect(errors.value.inventory).toBe(true)
  })

  it('预警列表请求失败时预警项为 null，且资源落 error（不拿空数组长度冒充「无预警」）', async () => {
    financeApi.getOverview.mockResolvedValue(OVERVIEW)
    productsApi.getAlerts.mockRejectedValue(new Error('500 Internal Server Error'))

    const { inventory, alerts, errors, loadErrors, loadInventory } = useDashboardData()
    await loadInventory()

    expect(inventory.value.low_stock_count).toBeNull()
    // 失败不是空：data 不发布、empty 不成立，页面据此显示错误条而不是「状况良好」
    expect(alerts.status.value).toBe('error')
    expect(alerts.data.value).toBeNull()
    expect(alerts.empty.value).toBe(false)
    // 概览本身成功，所以库存金额错误位为 false；预警失败由资源状态与总错误位表达
    expect(errors.value.inventory).toBe(false)
    expect(loadErrors.value).toBe(true)
  })

  it('重试成功后错误态清除', async () => {
    financeApi.getOverview.mockRejectedValueOnce(new Error('500 Internal Server Error'))
    productsApi.getAlerts.mockResolvedValue([])

    const { inventory, errors, loadInventory } = useDashboardData()
    await loadInventory()
    expect(errors.value.inventory).toBe(true)

    financeApi.getOverview.mockResolvedValue(OVERVIEW)
    await loadInventory()

    expect(errors.value.inventory).toBe(false)
    expect(inventory.value.product_count).toBe(12)
  })
})

describe('看板账本切换 latest-wins', () => {
  it('旧账本请求在途时切新账本，新账本仍立即取数且旧响应不覆盖', async () => {
    const accountStore = useAccountStore()
    let releaseOld
    const oldStatement = new Promise(resolve => { releaseOld = resolve })
    financeApi.getIncomeStatement.mockImplementation(() => (
      accountStore.currentAccountId === '1'
        ? oldStatement
        : Promise.resolve({ ...STATEMENT, net_profit: 999 })
    ))
    ordersApi.getSales.mockResolvedValue({ total: 0, items: [] })
    financeApi.getOverview.mockResolvedValue({
      total_stock_value: 1, total_inventory_quantity: 1, total_products: 1, negative_stock_count: 0,
    })
    productsApi.getAlerts.mockResolvedValue([])
    financeApi.getBalanceSheet.mockResolvedValue({ accounts_receivable: 0, accounts_payable: 0 })
    invoicesApi.getTaxReportMonthly.mockResolvedValue({ tax_payable: 0 })
    invoicesApi.getIncomeTaxReport.mockResolvedValue({ tax_amount: 0 })
    financeApi.getTrend.mockResolvedValue([])

    const board = useDashboardData()
    const firstLoad = board.loadAll()
    accountStore.setCurrentAccount('2')
    await board.loadAll()

    expect(financeApi.getIncomeStatement).toHaveBeenCalledTimes(2)
    expect(board.profitLoss.value.net_profit).toBe(999)

    releaseOld(STATEMENT)
    await firstLoad
    expect(board.profitLoss.value.net_profit).toBe(999)
  })

  it('财务总览切账本时新请求不被旧 loading 守卫跳过', async () => {
    const accountStore = useAccountStore()
    let releaseOld
    const oldSummary = new Promise(resolve => { releaseOld = resolve })
    financeApi.getFinancialSummary.mockImplementation(() => (
      accountStore.currentAccountId === '1'
        ? oldSummary
        : Promise.resolve({ balance_sheet: { accounts_receivable: 999 }, opening_balance_exists: true })
    ))
    financeApi.getIncomeStatement.mockResolvedValue(STATEMENT)
    financeApi.getCashFlowStatement.mockResolvedValue({ net_cash_flow: 0 })
    financeApi.getOverview.mockResolvedValue({
      total_stock_value: 1, total_inventory_quantity: 1, total_products: 1, negative_stock_count: 0,
    })
    productsApi.getAlerts.mockResolvedValue([])
    invoicesApi.getTaxReportMonthly.mockResolvedValue({ tax_payable: 0 })
    invoicesApi.getIncomeTaxReport.mockResolvedValue({ tax_amount: 0 })
    expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })

    const board = useFinancialOverview()
    const firstLoad = board.loadAll()
    accountStore.setCurrentAccount('2')
    await board.loadAll()

    expect(financeApi.getFinancialSummary).toHaveBeenCalledTimes(2)
    expect(board.balanceSheet.value.accounts_receivable).toBe(999)

    releaseOld({ balance_sheet: { accounts_receivable: 111 }, opening_balance_exists: true })
    await firstLoad
    expect(board.balanceSheet.value.accounts_receivable).toBe(999)
  })
})

describe('看板应付余额', () => {
  it('应收/应付只读资产负债表响应字段，不再前端聚合订单列表（#174 当前契约）', async () => {
    financeApi.getBalanceSheet.mockResolvedValue({ accounts_receivable: 220, accounts_payable: 140 })

    const { receivable, errors, loadReceivable } = useDashboardData()
    await loadReceivable()

    // 两个余额逐项等于资产负债表响应键（1122 借方 / 2202 贷方），不是前端筛订单算出来的
    expect(financeApi.getBalanceSheet).toHaveBeenCalledTimes(1)
    expect(receivable.value.total_receivable).toBe(220)
    expect(receivable.value.total_payable).toBe(140)
    expect(errors.value.receivable).toBe(false)

    // 家数聚合是 #174 主动删除的旧契约字段：断键不存在，防止回流
    // （tests/e2e/test_看板总账往来取数.py 同样封锁这两个键）
    expect(receivable.value).not.toHaveProperty('unpaid_supplier_count')
    expect(receivable.value).not.toHaveProperty('unpaid_customer_count')

    // 取数形态：订单列表调用已撤掉，再调用就退回被 e2e 禁止的前端聚合
    expect(ordersApi.getPurchases).not.toHaveBeenCalled()
    expect(ordersApi.getSales).not.toHaveBeenCalled()
  })
})
