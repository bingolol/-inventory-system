import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import BalanceSheet from '../../src/components/BalanceSheet.vue'
import financeApi from '../../src/api/finance'
import { useAccountStore } from '../../src/stores/account'

vi.mock('../../src/api/finance', () => ({ default: { getBalanceSheet: vi.fn() } }))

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
      stubs: { 'el-date-picker': true, 'el-button': true, 'el-alert': true, 'el-empty': true },
    },
  })
}

beforeEach(() => {
  financeApi.getBalanceSheet.mockReset().mockResolvedValue(payload)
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
})
