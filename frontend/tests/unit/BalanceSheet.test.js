import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import BalanceSheet from '../../src/components/BalanceSheet.vue'
import financeApi from '../../src/api/finance'
import { useAccountStore } from '../../src/stores/account'

const routerPush = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))
vi.mock('../../src/api/finance', () => ({
  default: { getBalanceSheet: vi.fn(), getReconciliationSummary: vi.fn() },
}))

const summaryPayload = {
  check: 'reconciliation_summary',
  check_label: '核对结果',
  read_only: true,
  as_of: '2026-06-30',
  period: '2026-06',
  full_check: false,
  scope: '核对结果只用于说明、定位和阻断，不改报表原值；报表页、月结预览和助手读同一份。',
  checks: [
    {
      key: 'balance_sheet_equation',
      label: '资产负债表等式',
      state: 'balanced',
      state_label: '平衡',
      valid: true,
      identity: 'self_evident',
      independent: false,
      boundary: '资产负债表等式成立只证明同一总账的两种算法复算一致，标 self_evident，不计入独立验证，不代表账务无误；能否继续以业务核对、银行对账和月结结论为准。',
      note: '同上',
      route: '/financial-reports?tab=balance-sheet',
      route_label: '查看对应科目明细',
    },
    {
      key: 'business_reconciliation',
      label: '业务核对',
      state: 'differences_found',
      state_label: '有差异',
      states: ['differences_found', 'needs_review'],
      state_labels: ['有差异', '待核'],
      has_differences: true,
      has_pending: true,
      run: true,
      summary: { total: 2, differences: 1, pending: 1 },
      coverage: {
        sections: ['销售、采购、退货', '库存成本'],
        skipped: [{ section: 'inventory_cost', object: '库存明细剩余价值', reason: '未提供库存缓存快照（按截止日期核对时跳过当前缓存）' }],
        note: '核对只读，不改业务数据与报表原值。',
      },
      verification: {
        independent_items: 1,
        self_evident_items: 0,
        self_evident_counted_as_independent: false,
        note: '同源复算（self_evident）只证明复算一致，不计入独立验证；本次已核范围相符只表示已核范围内未发现差异，未覆盖范围见跳过原因。',
      },
      items: [{
        key: 'k1',
        status: 'difference',
        category: 'order_voucher_amount',
        category_label: '订单凭证金额',
        root_cause_label: '漏冲凭证',
        source_document: { kind: 'sale_order', kind_label: '销售单', id: 5, no: 'XS-5', route: '/sales-customers', route_label: '销售单 XS-5' },
        expected_value: '113.00',
        actual_value: '226.00',
        actual_display: '226.00',
        difference_direction_label: '多记',
        basis: '按原单明细与生效凭证核对',
        handling_entry: { entries: [{ label: '查看总账凭证', route: '/finance/books' }] },
      }],
      note: '有差异 1 项、待核 1 项；两类同时存在，均须逐项处理。',
      route: null,
      route_label: null,
    },
    {
      key: 'bank_reconciliation',
      label: '银行对账',
      state: 'not_started',
      state_label: '未对账',
      all_confirmed: false,
      blocking: false,
      note: '1 个银行账户本属期未建立调节表：银行对账未开始',
      route: '/bank-reconcile',
      route_label: '查看对应银行账户的调节表',
    },
    {
      key: 'month_end',
      label: '月结',
      state: 'blocked',
      state_label: '暂不能结账',
      period: '2026-06',
      can_close: false,
      blockers: [{ code: 'VALIDATION_ERROR', message: '存在未结转项目成本' }],
      note: '存在未结转项目成本',
      route: '/period-end-tax?tab=close',
      route_label: '查看差异，按原单处理后重新核对',
    },
  ],
  verification: { self_evident: ['balance_sheet_equation'], independent: ['business_reconciliation'], note: '自证不计入独立验证' },
  ai_instruction: '核对结果只用于说明、定位和阻断，不改报表原值。',
  sources: [],
}

const payload = {
  balanced: true,
  monetary_funds: 0,
  ending_bank: 0,
  accounts_receivable: 100,
  prepayments: 0,
  inventory: 226,
  total_current_assets: 326,
  fixed_assets_original: 0,
  accumulated_depreciation: 0,
  fixed_assets_net: 0,
  intangible_assets_original: 0,
  accumulated_amortization: 0,
  intangible_assets_net: 0,
  total_non_current_assets: 0,
  total_assets: 326,
  accounts_payable: 0,
  other_payable: 226,
  tax_payable: 0,
  total_current_liabilities: 226,
  long_term_borrowings: 0,
  total_non_current_liabilities: 0,
  total_liabilities: 226,
  paid_in_capital: 0,
  retained_earnings: 0,
  period_profit: 100,
  total_equity: 100,
  total_liabilities_and_equity: 326,
}

function render() {
  const pinia = createPinia()
  const store = useAccountStore(pinia)
  store.setAccounts([{ id: 1, name: '虚构账本' }])
  store.setCurrentAccount(1)
  return mount(BalanceSheet, {
    global: {
      plugins: [pinia],
      stubs: {
        'el-date-picker': true,
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert" v-bind="$attrs"><slot name="title" /><slot /></div>' },
        'el-empty': true,
      },
    },
  })
}

beforeEach(() => {
  routerPush.mockReset()
  financeApi.getBalanceSheet.mockReset().mockResolvedValue(payload)
  financeApi.getReconciliationSummary.mockReset().mockResolvedValue(summaryPayload)
})

describe('资产负债表', () => {
  it('未月结时本期利润单独成行，表内明细可加总到权益合计', async () => {
    const wrapper = render()
    await flushPromises()

    const rows = wrapper.findAll('.bs-row')
    const retained = rows.find(row => row.text().includes('未分配利润'))
    const profit = rows.find(row => row.text().includes('本期利润'))
    const equity = rows.find(row => row.text().includes('所有者权益合计'))

    expect(retained.text()).toContain('0.00')
    expect(profit.text()).toContain('100.00')
    expect(equity.text()).toContain('100.00')
    wrapper.unmount()
  })

  it('有流水无分录时，银行存款与货币资金显示待确认并给出下一步', async () => {
    financeApi.getBalanceSheet.mockResolvedValue({
      ...payload,
      _gaps: [{
        code: 'bank_ledger_missing',
        fields: ['ending_bank', 'monetary_funds'],
        message: '存在银行流水，但总账没有银行存款（1002）分录',
        next_action: '先初始化总账或补记银行存款凭证，再出报表',
      }],
    })
    const wrapper = render()
    await flushPromises()

    expect(wrapper.find('[data-testid="balance-sheet-gaps"]').exists()).toBe(true)
    const rows = wrapper.findAll('.bs-row')
    expect(rows.find(row => row.text().includes('其中：银行存款')).text()).toContain('待确认')
    expect(rows.find(row => row.text().includes('货币资金')).text()).toContain('待确认')
    wrapper.unmount()
  })

  it('等式提示改为有边界的说明，并展示共用核对结果四行', async () => {
    const wrapper = render()
    await flushPromises()

    const html = wrapper.html()
    expect(html).toContain('仅同源复算一致，不代表账务无误')
    expect(html).not.toContain('✓ 资产负债表平衡')

    const panel = wrapper.find('[data-testid="reconciliation-checks"]')
    expect(panel.exists()).toBe(true)
    const equation = wrapper.find('[data-testid="check-row-balance_sheet_equation"]')
    expect(equation.text()).toContain('平衡')
    expect(equation.text()).toContain('复算一致')
    expect(equation.text()).toContain('不计入独立验证')

    const business = wrapper.find('[data-testid="check-row-business_reconciliation"]')
    expect(business.text()).toContain('有差异、待核')
    expect(business.text()).toContain('覆盖范围：销售、采购、退货、库存成本')
    expect(wrapper.find('[data-testid="business-skip-reasons"]').text()).toContain('未提供库存缓存快照')
    expect(business.text()).toContain('不计入独立验证')
    expect(wrapper.find('[data-testid="business-items"]').text()).toContain('销售单 XS-5')
    expect(wrapper.find('[data-testid="business-items"]').text()).toContain('应有：113.00；实际：226.00')

    expect(wrapper.find('[data-testid="check-row-bank_reconciliation"]').text()).toContain('未对账')
    expect(wrapper.find('[data-testid="check-row-month_end"]').text()).toContain('暂不能结账')

    const links = wrapper.find('[data-testid="business-items"]').findAll('button')
    await links[0].trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/sales-customers')
    wrapper.unmount()
  })

  it('核对结果读取失败时明确提示不能当作核对通过', async () => {
    financeApi.getReconciliationSummary.mockRejectedValue(new Error('核对接口不可用'))
    const wrapper = render()
    await flushPromises()

    expect(wrapper.find('[data-testid="reconciliation-checks"]').exists()).toBe(false)
    const alert = wrapper.find('[data-testid="reconciliation-checks-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('不能当作核对通过')
    expect(wrapper.html()).toContain('核对接口不可用')
    wrapper.unmount()
  })
})
