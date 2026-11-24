import { computed, ref } from 'vue'
import financeApi from '../api/finance'
import ordersApi from '../api/orders'
import productsApi from '../api/products'
import invoicesApi from '../api/invoices'
import expensesApi from '../api/expenses'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from './readAdapters'
import { decodeList, decodeNumbers, decodePage } from './readResource'
import { getMonthRange, currentQuarter, monthStart, today } from '../utils/date'

/**
 * 看板取数（#169 / #174 / #338 / #355 / #368）
 *
 * 两个看板（工作台、财务总览）只说「我要本月的利润 / 库存 / 往来 / 税 / 现金流」，
 * 端点组合、响应键翻译、null 语义与错误归并都在这里，页面只负责摆放。
 * 列表型读取（库存预警、近期费用）走 ReadResource：页面消费 status/empty，
 * 失败不再被渲染成「暂无预警」或「暂无费用」。
 */

// 看板金额字段 → 申报口径利润表响应键。金额唯一取数入口是
// GET /api/financial-reports/income-statement（总账发生额），不再读订单/费用表求和。
// 本表由 tests/e2e/test_dashboard_filing_caliber.py 与该端点真实响应对照，改键名必须同步改这里。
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

// 看板库存字段 → /api/reports/overview 响应键。total_inventory_quantity 的改名只在这一处发生，
// 两个看板都从这里读 total_quantity，不允许页面各自再翻一次（#355）。
export const DASHBOARD_INVENTORY_FIELD_KEYS = {
  total_stock_value: 'total_stock_value',
  total_quantity: 'total_inventory_quantity',
  product_count: 'total_products',
  negative_stock_count: 'negative_stock_count'
}

// 看板税务字段 → 两个税务端点各自的响应键（月度增值税 + 季度所得税）。
export const DASHBOARD_TAX_FIELD_KEYS = {
  vat_payable: 'tax_payable',
  income_tax_payable: 'tax_amount'
}

/**
 * 单值字段解码：缺键报错（字段名漂移必须显形），null 保留为「缺证」。
 * 0 是真实值，与 null 严格分开——看板宁可显示「取数失败」也不显示假的 0.00。
 */
export function decodeMetricNumbers(raw, keys, label) {
  return decodeNumbers(raw, keys, { label })
}

export function readNumber(raw) {
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
}

const EMPTY_PROFIT_LOSS = {
  total_revenue: null, total_cost: null, gross_profit: null,
  total_expenses: null, net_profit: null, sale_count: null, period: ''
}
const EMPTY_INVENTORY = {
  total_stock_value: null, total_quantity: null, product_count: null,
  low_stock_count: null, negative_stock_count: null
}
const EMPTY_RECEIVABLE = { total_receivable: null, total_payable: null }
const EMPTY_TAX = { vat_payable: null, income_tax_payable: null, total_tax: null, period_label: '' }

/**
 * 两个看板共用的四项指标：利润、库存、往来、税。
 * 每个 load* 只置自己的错误位，取不到一律落 null（不折 0）。
 * 库存预警列表是独立资源：它失败只影响「预警项」，不牵连库存金额。
 */
function createBoardMetrics() {
  const accountStore = useAccountStore()
  const loading = ref(false)
  const profitLoss = ref({ ...EMPTY_PROFIT_LOSS })
  const inventory = ref({ ...EMPTY_INVENTORY })
  const receivable = ref({ ...EMPTY_RECEIVABLE })
  const tax = ref({ ...EMPTY_TAX })
  const errors = ref({ profit: false, inventory: false, receivable: false, tax: false })
  let requestGeneration = 0
  const beginRequest = () => ++requestGeneration
  const isCurrent = (request) => request === null || request === requestGeneration

  // 库存预警：成功且确实为空才是「无预警」；请求失败落 error，页面不得说「状况良好」
  const alerts = httpReadResource({
    request: () => productsApi.getAlerts(),
    decode: (raw) => decodeList(raw, { label: '库存预警' }),
    isEmpty: (list) => list.length === 0,
    key: () => accountStore.currentAccountId,
    label: '库存预警',
  })

  async function loadProfit(range = getMonthRange(), { withSaleCount = true, request = null } = {}) {
    const accountId = accountStore.currentAccountId
    errors.value.profit = false
    // 金额一律取申报口径利润表；销售笔数取销售订单计数（总账没有笔数，属业务统计而非金额口径），
    // 两条链分开取数、合并成一个错误态，避免后来人以为金额也来自订单。
    // 只有工作台显示笔数：财务总览不显示，就不替它发这一条请求。
    const [statement, salesPage] = await Promise.all([
      financeApi.getIncomeStatement(range.start, range.end).catch(() => null),
      withSaleCount
        ? ordersApi.getSales({ start_date: range.start, end_date: range.end, status: 'completed', page: 1, page_size: 1 }).catch(() => null)
        : Promise.resolve(null)
    ])
    if (!isCurrent(request) || accountStore.currentAccountId !== accountId) return
    const amounts = {}
    for (const [field, responseKey] of Object.entries(DASHBOARD_PROFIT_FIELD_KEYS)) {
      amounts[field] = readNumber(statement ? statement[responseKey] : null)
      if (amounts[field] === null) errors.value.profit = true
    }
    const saleCount = withSaleCount ? readNumber(salesPage ? salesPage.total : null) : null
    if (withSaleCount && saleCount === null) errors.value.profit = true
    profitLoss.value = {
      ...amounts,
      sale_count: saleCount,
      period: `${range.year}-${String(range.month).padStart(2, '0')}`
    }
  }

  async function loadInventory(request = null) {
    const accountId = accountStore.currentAccountId
    errors.value.inventory = false
    // 预警列表与概览并行；预警自己的成败由资源状态表达，不写进 inventory 错误位
    const [overview] = await Promise.all([
      financeApi.getOverview().catch(() => null),
      alerts.reload()
    ])
    if (!isCurrent(request) || accountStore.currentAccountId !== accountId) return
    // 预警项数取自预警列表：列表读取失败落 null，不拿空数组长度冒充「无预警」。
    const next = {}
    for (const [field, responseKey] of Object.entries(DASHBOARD_INVENTORY_FIELD_KEYS)) {
      next[field] = readNumber(overview ? overview[responseKey] : null)
    }
    next.low_stock_count = alerts.status.value === 'success' ? alerts.data.value.length : null
    inventory.value = next
    // 键缺失同金额口径（#169 同型防线）：显式置错误态，不静默吞掉响应契约漂移。
    for (const key of Object.keys(DASHBOARD_INVENTORY_FIELD_KEYS)) {
      if (next[key] === null) errors.value.inventory = true
    }
  }

  async function loadReceivable(request = null) {
    const accountId = accountStore.currentAccountId
    errors.value.receivable = false
    // 应收/应付只读总账余额，走资产负债表端点：1122 借方（未开票销售同样挂 1122，
    // 见 engine_journal._build_sale_order）与 2202 贷方。
    // 不再拉销售单/采购单列表在前端筛未结单求和 —— 订单含税合计不是总账口径，
    // 而且列表分页会静默截断（#174）。
    const balance = await financeApi.getBalanceSheet(today()).catch(() => null)
    if (!isCurrent(request) || accountStore.currentAccountId !== accountId) return
    const amounts = {}
    for (const [field, responseKey] of Object.entries(DASHBOARD_LEDGER_FIELD_KEYS)) {
      amounts[field] = readNumber(balance ? balance[responseKey] : null)
      if (amounts[field] === null) errors.value.receivable = true
    }
    receivable.value = amounts
  }

  async function loadTax(request = null) {
    const accountId = accountStore.currentAccountId
    errors.value.tax = false
    const range = getMonthRange()
    const quarter = currentQuarter()
    const [vatRes, incomeRes] = await Promise.all([
      invoicesApi.getTaxReportMonthly(range.year, range.month).catch(() => null),
      invoicesApi.getIncomeTaxReport(range.year, quarter).catch(() => null)
    ])
    if (!isCurrent(request) || accountStore.currentAccountId !== accountId) return
    const vat = readNumber(vatRes ? vatRes[DASHBOARD_TAX_FIELD_KEYS.vat_payable] : null)
    const incomeTax = readNumber(incomeRes ? incomeRes[DASHBOARD_TAX_FIELD_KEYS.income_tax_payable] : null)
    if (vat === null || incomeTax === null) errors.value.tax = true
    tax.value = {
      vat_payable: vat,
      income_tax_payable: incomeTax,
      // 两个税种属期不同（月度增值税 + 季度所得税），只有两者都取到时才给合计，
      // 缺一项就落 null —— 用 ?? 0 相加会把「没取到」显示成真实 0。
      total_tax: vat === null || incomeTax === null ? null : vat + incomeTax,
      period_label: `${range.year}年${quarter}季度`
    }
  }

  return {
    loading, profitLoss, inventory, receivable, tax, alerts, errors,
    loadProfit, loadInventory, loadReceivable, loadTax, beginRequest, isCurrent
  }
}

/** 工作台：四项指标 + 库存预警 + 收入趋势 */
export function useDashboardData() {
  const accountStore = useAccountStore()
  const metrics = createBoardMetrics()
  const trendData = ref([])
  const trendDays = ref(7)
  const trendError = ref(false)
  const errors = computed(() => ({ ...metrics.errors.value, trend: trendError.value }))
  // 页面只问「有没有任何一块取不到」，不必逐项列举错误位
  const loadErrors = computed(() => (
    Object.values(errors.value).some(Boolean) || metrics.alerts.status.value === 'error'
  ))

  async function loadTrend(days, request = null) {
    const accountId = accountStore.currentAccountId
    const d = days ?? trendDays.value
    trendError.value = false
    try {
      const data = await financeApi.getTrend({ days: d })
      if (!metrics.isCurrent(request) || accountStore.currentAccountId !== accountId) return
      trendData.value = data
    } catch (e) {
      if (!metrics.isCurrent(request) || accountStore.currentAccountId !== accountId) return
      trendError.value = true
      trendData.value = []
    }
  }

  async function loadAll() {
    const accountId = accountStore.currentAccountId
    const request = metrics.beginRequest()
    metrics.loading.value = true
    try {
      await Promise.all([
        metrics.loadProfit(undefined, { request }),
        metrics.loadInventory(request),
        metrics.loadReceivable(request),
        metrics.loadTax(request),
        loadTrend(undefined, request)
      ])
    } finally {
      if (metrics.isCurrent(request) && accountStore.currentAccountId === accountId) {
        metrics.loading.value = false
      }
    }
  }

  return {
    ...metrics,
    errors,
    loadErrors,
    trendData,
    trendDays,
    loadTrend,
    loadAll,
    reload: loadAll
  }
}

/** 财务总览：四项指标 + 资产负债摘要 + 现金流 + 近期费用 */
export function useFinancialOverview() {
  const accountStore = useAccountStore()
  const metrics = createBoardMetrics()
  const summary = ref(null)
  const cashFlow = ref(null)
  const sectionErrors = ref({ summary: false, cashFlow: false, expenses: false })
  const errors = computed(() => ({ ...metrics.errors.value, ...sectionErrors.value }))
  const loadErrors = computed(() => (
    Object.values(errors.value).some(Boolean) || metrics.alerts.status.value === 'error'
  ))
  const reportDate = ref(today())

  // 近期费用：失败与空必须分开——「费用数据读取失败」不能被渲染成「暂无费用记录」
  const expenses = httpReadResource({
    request: () => expensesApi.getExpenses({
      year: Number(reportDate.value.slice(0, 4)),
      limit: 100,
    }),
    decode: (raw) => decodePage(raw, { label: '近期费用' }),
    isEmpty: (page) => page.items.length === 0,
    key: () => `${accountStore.currentAccountId}|${reportDate.value.slice(0, 4)}`,
    label: '近期费用',
  })
  const expenseItems = computed(() => (expenses.status.value === 'success' ? expenses.data.value.items : []))

  // 资产负债表整块交给页面渲染（行名与口径由后端报表决定，前端不做二次翻译）；
  // 页面只问「这一块到了没有」，不关心它来自哪个端点的哪个子对象。
  const balanceSheet = computed(() => summary.value?.balance_sheet ?? null)
  const openingBalanceExists = computed(() => (
    summary.value ? Boolean(summary.value.opening_balance_exists) : null
  ))

  // 资产负债摘要与现金流整块交给页面渲染（行名与口径由后端报表决定），
  // 取数口只回答「这一块到了没有」，不逐键翻译响应。
  async function loadSummary(request = null) {
    const accountId = accountStore.currentAccountId
    sectionErrors.value.summary = false
    const summaryPayload = await financeApi.getFinancialSummary(reportDate.value).catch(() => null)
    if (!metrics.isCurrent(request) || accountStore.currentAccountId !== accountId) return
    if (!summaryPayload) sectionErrors.value.summary = true
    summary.value = summaryPayload
  }

  async function loadCashFlow(range, request = null) {
    const accountId = accountStore.currentAccountId
    sectionErrors.value.cashFlow = false
    const cashFlowPayload = await financeApi.getCashFlowStatement(range.start, range.end).catch(() => null)
    if (!metrics.isCurrent(request) || accountStore.currentAccountId !== accountId) return
    if (!cashFlowPayload) sectionErrors.value.cashFlow = true
    cashFlow.value = cashFlowPayload
  }

  async function loadExpenses(request = null) {
    const accountId = accountStore.currentAccountId
    sectionErrors.value.expenses = false
    await expenses.reload()
    if (!metrics.isCurrent(request) || accountStore.currentAccountId !== accountId) return
    if (expenses.status.value === 'error') sectionErrors.value.expenses = true
  }

  async function loadAll() {
    const accountId = accountStore.currentAccountId
    const request = metrics.beginRequest()
    const range = {
      start: monthStart(),
      end: reportDate.value,
      year: Number(reportDate.value.slice(0, 4)),
      month: Number(reportDate.value.slice(5, 7)),
    }
    metrics.loading.value = true
    try {
      await Promise.all([
        loadSummary(request),
        metrics.loadProfit(range, { withSaleCount: false, request }),
        loadCashFlow(range, request),
        metrics.loadInventory(request),
        metrics.loadTax(request),
        loadExpenses(request)
      ])
    } finally {
      if (metrics.isCurrent(request) && accountStore.currentAccountId === accountId) {
        metrics.loading.value = false
      }
    }
  }

  return {
    ...metrics,
    errors,
    loadErrors,
    summary,
    balanceSheet,
    openingBalanceExists,
    cashFlow,
    expenses,
    expenseItems,
    reportDate,
    loadSummary,
    loadCashFlow,
    loadExpenses,
    loadAll,
    reload: loadAll
  }
}
