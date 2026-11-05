import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import BalanceSheet from '../../src/components/BalanceSheet.vue'
import IncomeStatement from '../../src/components/IncomeStatement.vue'
import ReportFieldDrill from '../../src/components/ReportFieldDrill.vue'
import financeApi from '../../src/api/finance'
import commonApi from '../../src/api/common'
import { useAccountStore } from '../../src/stores/account'

vi.mock('../../src/api/finance', () => ({
  default: { getBalanceSheet: vi.fn(), getIncomeStatement: vi.fn() },
}))
vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

// trace=true 的真实形状（2026-11-05 探针实测，#266 金额列后端补齐）：金额键为
// {value, contributions} 嵌套，contributions 每条含 aml/move 元数据 + 单条净贡献 amount。
const cashContribution = {
  aml_id: 3, move_id: 2, move_name: 'GEN-2026-0002', move_date: '2026-08-05',
  source_model: 'cash_flow', source_id: 1, amount: 5000,
}
const expenseContribution = {
  aml_id: 1, move_id: 1, move_name: 'GEN-2026-0001', move_date: '2026-08-05',
  source_model: 'expense', source_id: 1, amount: 3000,
}

const bsTracePayload = {
  balanced: true,
  monetary_funds: { value: 5000, contributions: [cashContribution] },
  accounts_receivable: 0, // 标量形状（嵌套与否以实际响应为准，两种都要能渲染）
  prepayments: { value: 0, contributions: [] },
  inventory: { value: 0, contributions: [] },
  total_current_assets: { value: 5000, contributions: [cashContribution] },
  fixed_assets_original: { value: 0, contributions: [] },
  accumulated_depreciation: { value: 0, contributions: [] },
  fixed_assets_net: { value: 0, contributions: [] },
  intangible_assets_original: { value: 0, contributions: [] },
  accumulated_amortization: { value: 0, contributions: [] },
  intangible_assets_net: { value: 0, contributions: [] },
  total_non_current_assets: { value: 0, contributions: [] },
  total_assets: { value: 5000, contributions: [expenseContribution, cashContribution] },
  accounts_payable: { value: 3000, contributions: [expenseContribution] },
  other_payable: { value: 0, contributions: [] },
  tax_payable: { value: 0, contributions: [] },
  total_current_liabilities: { value: 3000, contributions: [expenseContribution] },
  long_term_borrowings: { value: 0, contributions: [] },
  total_non_current_liabilities: { value: 0, contributions: [] },
  total_liabilities: { value: 3000, contributions: [expenseContribution] },
  paid_in_capital: { value: 0, contributions: [] },
  retained_earnings: { value: 0, contributions: [] },
  period_profit: { value: 2000, contributions: [] },
  total_equity: { value: 2000, contributions: [] },
  total_liabilities_and_equity: { value: 5000, contributions: [expenseContribution, cashContribution] },
}

const isTracePayload = {
  revenue: { value: 5000, contributions: [cashContribution] },
  cost_of_goods_sold: { value: 0, contributions: [] },
  selling_expenses: { value: 0, contributions: [] },
  administrative_expenses: { value: 3000, contributions: [expenseContribution] },
  financial_expenses: { value: 0, contributions: [] },
  tax_surcharges: { value: 0, contributions: [] },
  non_operating_income: { value: 0, contributions: [] },
  non_operating_expense: { value: 0, contributions: [] },
  income_tax_expense: { value: 0, contributions: [] },
  gross_profit: { value: 5000, contributions: [cashContribution] },
  total_operating_expenses: { value: 3000, contributions: [expenseContribution] },
  operating_profit: { value: 2000, contributions: [expenseContribution, cashContribution] },
  gross_profit_total: { value: 2000, contributions: [] },
  net_profit: { value: 2000, contributions: [] },
}

function findRow(wrapper, label) {
  return wrapper.findAll('.bs-row').find(row => row.text().includes(label))
}

describe('报表行下钻（#266）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    commonApi.getEnums.mockResolvedValue({
      values: {}, labels: { source_ref_types: { cash_flow: '现金流水' } },
    })
  })

  describe('资产负债表', () => {
    function renderBalanceSheet() {
      const pinia = createPinia()
      const store = useAccountStore(pinia)
      store.setAccounts([{ id: 1, name: '虚构账本' }])
      store.setCurrentAccount(1)
      return mount(BalanceSheet, {
        global: {
          plugins: [pinia],
          stubs: { 'el-date-picker': true, 'el-button': true, 'el-alert': true, 'el-empty': true },
        },
      })
    }

    beforeEach(() => {
      financeApi.getBalanceSheet.mockReset().mockResolvedValue(bsTracePayload)
    })

    it('请求带 trace=true，有组成项的行渲染为按钮，展开后列出凭证行', async () => {
      const wrapper = renderBalanceSheet()
      await flushPromises()
      expect(financeApi.getBalanceSheet).toHaveBeenCalledWith(
        expect.any(String), { trace: true })

      const fundsRow = findRow(wrapper, '货币资金')
      expect(fundsRow.element.tagName).toBe('BUTTON')
      expect(fundsRow.attributes('aria-expanded')).toBe('false')

      await fundsRow.trigger('click')
      await flushPromises()
      const panel = wrapper.find('[data-testid="report-field-drill"]')
      expect(panel.exists()).toBe(true)
      expect(panel.text()).toContain('现金流水 · GEN-2026-0002 · 2026-08-05 · 5,000.00')
      expect(panel.text()).toContain('净贡献')
      expect(findRow(wrapper, '货币资金').attributes('aria-expanded')).toBe('true')

      await findRow(wrapper, '货币资金').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="report-field-drill"]').exists()).toBe(false)
      wrapper.unmount()
    })

    it('无组成项的行保持静态文本不可点（标量与空嵌套两种形状）', async () => {
      const wrapper = renderBalanceSheet()
      await flushPromises()

      // 标量形状且无 contributions
      const receivableRow = findRow(wrapper, '应收账款')
      expect(receivableRow.element.tagName).toBe('DIV')
      // 嵌套形状但 contributions 为空
      const prepaidRow = findRow(wrapper, '预付账款')
      expect(prepaidRow.element.tagName).toBe('DIV')

      // 没有点击入口时不应出现任何展开面板
      expect(wrapper.find('[data-testid="report-field-drill"]').exists()).toBe(false)
      wrapper.unmount()
    })

    it('合计行不可下钻', async () => {
      const wrapper = renderBalanceSheet()
      await flushPromises()
      expect(findRow(wrapper, '资产总计').element.tagName).toBe('DIV')
      expect(findRow(wrapper, '所有者权益合计').element.tagName).toBe('DIV')
      wrapper.unmount()
    })
  })

  describe('利润表', () => {
    function renderIncomeStatement() {
      const pinia = createPinia()
      const store = useAccountStore(pinia)
      store.setAccounts([{ id: 1, name: '虚构账本' }])
      store.setCurrentAccount(1)
      return mount(IncomeStatement, {
        props: { startDate: '2026-08-01', endDate: '2026-08-31' },
        global: {
          plugins: [pinia],
          stubs: { 'el-date-picker': true, 'el-button': true, 'el-alert': true, 'el-empty': true },
        },
      })
    }

    beforeEach(() => {
      financeApi.getIncomeStatement.mockReset().mockResolvedValue(isTracePayload)
    })

    it('请求带 trace=true，营业收入卡片可点开组成项', async () => {
      const wrapper = renderIncomeStatement()
      await flushPromises()
      expect(financeApi.getIncomeStatement).toHaveBeenCalledWith(
        '2026-08-01', '2026-08-31', { trace: true })

      const revenueButton = wrapper.find('button[aria-label="展开 营业收入 的组成项"]')
      expect(revenueButton.exists()).toBe(true)
      expect(revenueButton.text()).toContain('5,000.00')

      await revenueButton.trigger('click')
      await flushPromises()
      const panel = wrapper.find('[data-testid="report-field-drill"]')
      expect(panel.exists()).toBe(true)
      expect(panel.text()).toContain('现金流水 · GEN-2026-0002 · 2026-08-05 · 5,000.00')
      wrapper.unmount()
    })

    it('费用明细无组成项时不可点，有组成项时整项可点开', async () => {
      const wrapper = renderIncomeStatement()
      await flushPromises()

      // 销售费用 0 且无组成项 → 静态 div
      const sellingCell = wrapper.findAll('.is-bd-item').find(node => node.text().includes('销售费用'))
      expect(sellingCell.element.tagName).toBe('DIV')

      // 管理费用有组成项 → button，点击展开
      const adminButton = wrapper.find('button[aria-label="展开 管理费用 的组成项"]')
      expect(adminButton.exists()).toBe(true)
      await adminButton.trigger('click')
      await flushPromises()
      const panel = wrapper.find('[data-testid="report-field-drill"]')
      expect(panel.text()).toContain('GEN-2026-0001')
      // 报表值仍在（3000 → 3,000.00）
      expect(adminButton.text()).toContain('3,000.00')
      wrapper.unmount()
    })
  })
})

describe('ReportFieldDrill 组件（#266）', () => {
  function mountDrill(contributions) {
    return mount(ReportFieldDrill, {
      props: { fieldLabel: '货币资金', contributions },
      global: { plugins: [createPinia()] },
    })
  }

  it('无 contributions 时渲染明确空态，不渲染列表', async () => {
    commonApi.getEnums.mockResolvedValue({ values: {}, labels: { source_ref_types: {} } })
    const wrapper = mountDrill([])
    await flushPromises()
    const panel = wrapper.find('[data-testid="report-field-drill"]')
    expect(panel.text()).toContain('没有逐笔组成项')
    expect(wrapper.find('.rfd-list').exists()).toBe(false)
    wrapper.unmount()
  })

  it('只有 source_type 的交易型组成项：类型走枚举标签，单号/日期/金额落显式缺口不猜', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: {}, labels: { source_ref_types: { bank_entry: '银行流水' } },
    })
    const wrapper = mountDrill([{ source_type: 'bank_entry', source_id: 7 }])
    await flushPromises()
    expect(wrapper.find('ul.rfd-list').text())
      .toContain('银行流水 · 无可读单号（需回查原表） · 日期待补 · 金额待回查')
    wrapper.unmount()
  })

  it('amount=null 的组成项金额落显式缺口，有金额的照常显示', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: {}, labels: { source_ref_types: { expense: '费用单' } },
    })
    const wrapper = mountDrill([
      { aml_id: 9, move_name: 'GEN-2026-0009', move_date: '2026-08-09', source_model: 'expense', source_id: 2, amount: null },
      { aml_id: 10, move_name: 'GEN-2026-0010', move_date: '2026-08-10', source_model: 'expense', source_id: 3, amount: -120.5 },
    ])
    await flushPromises()
    const list = wrapper.find('ul.rfd-list').text()
    expect(list).toContain('费用单 · GEN-2026-0009 · 2026-08-09 · 金额待回查')
    expect(list).toContain('费用单 · GEN-2026-0010 · 2026-08-10 · -120.50')
    wrapper.unmount()
  })
})
