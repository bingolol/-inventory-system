import { ref } from 'vue'
import financeApi from '../api/finance'
import ordersApi from '../api/orders'
import productsApi from '../api/products'
import invoicesApi from '../api/invoices'
import { getMonthRange, currentQuarter, today } from '../utils/date'

// 看板金额字段 → 申报口径利润表响应键。金额唯一取数入口是
// GET /api/financial-reports/income-statement（总账发生额），不再读订单/费用表求和。
// 本表由 tests/e2e/test_看板申报口径取数.py 与该端点真实响应对照，改键名必须同步改这里，
// 否则漂移会被折算成 0（#169 的原始故障形态）。
export const DASHBOARD_PROFIT_FIELD_KEYS = {
  total_revenue: 'revenue',
  total_cost: 'cost_of_goods_sold',
  total_expenses: 'total_operating_expenses',
  gross_profit: 'gross_profit',
  net_profit: 'net_profit'
}

// 看板应收/应付字段 → 资产负债表响应键：
// accounts_receivable = 总账 1122 借方余额，accounts_payable = 总账 2202 贷方余额。
// 改键名必须同步 tests/e2e/test_看板总账往来取数.py 的对照表，漂移要显式失败而不是折算成 0。
export const DASHBOARD_LEDGER_FIELD_KEYS = {
  total_receivable: 'accounts_receivable',
  total_payable: 'accounts_payable'
}

function readNumber(raw) {
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
}

export function useDashboardData() {
  const loading = ref(false)
  const profitLoss = ref({ total_revenue: null, total_cost: null, gross_profit: null, total_expenses: null, net_profit: null, sale_count: null, period: '' })
  // 数值空态与金额同型落 null（#338）：null 表示没取到数（请求失败或响应缺键），
  // 渲染层显示「取数中…/取数失败」，不折算成 0 冒充真实数据。
  const inventory = ref({ total_stock_value: null, total_quantity: null, product_count: null, low_stock_count: null, negative_stock_count: null })
  const receivable = ref({ total_receivable: null, total_payable: null })
  const tax = ref({ vat_payable: 0, income_tax_payable: 0, total_tax: 0, period_label: '' })
  const trendData = ref([])
  const alerts = ref([])
  const trendDays = ref(7)
  const errors = ref({ profit: false, inventory: false, receivable: false, tax: false, trend: false })

  async function loadProfit() {
    const range = getMonthRange()
    errors.value.profit = false
    // 金额一律取申报口径利润表；销售笔数取销售订单计数（总账没有笔数，属业务统计而非金额口径），
    // 两条链分开取数、合并成一个错误态，避免后来人以为金额也来自订单。
    const [statement, salesPage] = await Promise.all([
      financeApi.getIncomeStatement(range.start, range.end).catch(() => null),
      ordersApi.getSales({ start_date: range.start, end_date: range.end, status: 'completed', page: 1, page_size: 1 }).catch(() => null)
    ])
    const amounts = {}
    for (const [field, responseKey] of Object.entries(DASHBOARD_PROFIT_FIELD_KEYS)) {
      amounts[field] = readNumber(statement ? statement[responseKey] : null)
      if (amounts[field] === null) errors.value.profit = true
    }
    const saleCount = readNumber(salesPage ? salesPage.total : null)
    if (saleCount === null) errors.value.profit = true
    profitLoss.value = {
      ...amounts,
      sale_count: saleCount,
      period: `${range.year}-${String(range.month).padStart(2, '0')}`
    }
  }

  async function loadInventory() {
    errors.value.inventory = false
    const [overview, alertList] = await Promise.all([
      financeApi.getOverview().catch(() => { errors.value.inventory = true; return null }),
      productsApi.getAlerts().catch(() => { errors.value.inventory = true; return null })
    ])
    alerts.value = Array.isArray(alertList) ? alertList : []
    // 预警项数取自预警列表：列表请求失败落 null，不拿空数组长度冒充「无预警」。
    inventory.value = {
      total_stock_value: readNumber(overview?.total_stock_value),
      total_quantity: readNumber(overview?.total_inventory_quantity),
      product_count: readNumber(overview?.total_products),
      low_stock_count: Array.isArray(alertList) ? alerts.value.length : null,
      negative_stock_count: readNumber(overview?.negative_stock_count)
    }
    // 键缺失同金额口径（#169 同型防线）：显式置错误态，不静默吞掉响应契约漂移。
    for (const key of ['total_stock_value', 'total_quantity', 'product_count', 'negative_stock_count']) {
      if (inventory.value[key] === null) errors.value.inventory = true
    }
  }

  async function loadReceivable() {
    errors.value.receivable = false
    // 应收/应付只读总账余额，走资产负债表端点：1122 借方（未开票销售同样挂 1122，
    // 见 engine_journal._build_sale_order）与 2202 贷方。
    // 不再拉销售单/采购单列表在前端筛未结单求和 —— 订单含税合计不是总账口径，
    // 而且列表分页会静默截断（#174）。
    const balance = await financeApi.getBalanceSheet(today()).catch(() => null)
    const amounts = {}
    for (const [field, responseKey] of Object.entries(DASHBOARD_LEDGER_FIELD_KEYS)) {
      amounts[field] = readNumber(balance ? balance[responseKey] : null)
      if (amounts[field] === null) errors.value.receivable = true
    }
    receivable.value = amounts
  }

  async function loadTax() {
    const range = getMonthRange()
    const year = range.year
    const month = range.month
    const quarter = currentQuarter()
    const [vatRes, incomeRes] = await Promise.all([
      invoicesApi.getTaxReportMonthly(year, month).catch(() => { errors.value.tax = true; return null }),
      invoicesApi.getIncomeTaxReport(year, quarter).catch(() => { errors.value.tax = true; return null })
    ])
    const vat = Number(vatRes?.tax_payable ?? 0)
    const incomeTax = Number(incomeRes?.tax_amount ?? 0)
    tax.value = {
      vat_payable: vat,
      income_tax_payable: incomeTax,
      total_tax: vat + incomeTax,
      period_label: `${year}年${quarter}季度`
    }
  }

  async function loadTrend(days) {
    const d = days ?? trendDays.value
    try {
      trendData.value = await financeApi.getTrend({ days: d })
    } catch (e) {
      errors.value.trend = true
      trendData.value = []
    }
  }

  async function loadAll() {
    if (loading.value) return
    loading.value = true
    await Promise.all([
      loadProfit(),
      loadInventory(),
      loadReceivable(),
      loadTax(),
      loadTrend()
    ])
    loading.value = false
  }

  function reload() {
    return loadAll()
  }

  return {
    loading,
    profitLoss,
    inventory,
    receivable,
    tax,
    alerts,
    trendData,
    trendDays,
    errors,
    loadAll,
    loadProfit,
    loadInventory,
    loadReceivable,
    loadTrend,
    reload
  }
}
