import { describe, it, expect, vi, beforeEach } from 'vitest'
import financeApi from '../../src/api/finance'
import ordersApi from '../../src/api/orders'
import { useDashboardData } from '../../src/composables/useDashboardData'

vi.mock('../../src/api/finance', () => ({
  default: { getBalanceSheet: vi.fn() }
}))
vi.mock('../../src/api/orders', () => ({
  default: { getSales: vi.fn(), getPurchases: vi.fn() }
}))
vi.mock('../../src/api/products', () => ({ default: { getAlerts: vi.fn() } }))
vi.mock('../../src/api/expenses', () => ({ default: { getExpenses: vi.fn() } }))
vi.mock('../../src/api/invoices', () => ({
  default: { getTaxReportMonthly: vi.fn(), getIncomeTaxReport: vi.fn() }
}))

beforeEach(() => {
  vi.clearAllMocks()
})

describe('看板应付余额', () => {
  it('使用总账剩余应付，不按部分付款订单的整单金额高估', async () => {
    ordersApi.getSales.mockResolvedValue({ items: [] })
    ordersApi.getPurchases.mockResolvedValue({
      items: [
        { payment_status: 'partial', supplier_name: '虚构供应商甲', total_price: 100 },
        { payment_status: 'unpaid', supplier_name: '虚构供应商甲', total_price: 100 },
        { payment_status: 'paid', supplier_name: '虚构供应商乙', total_price: 100 }
      ]
    })
    financeApi.getBalanceSheet.mockResolvedValue({ accounts_payable: 140 })

    const { receivable, loadReceivable } = useDashboardData()
    await loadReceivable()

    expect(financeApi.getBalanceSheet).toHaveBeenCalledTimes(1)
    expect(receivable.value.total_payable).toBe(140)
    expect(receivable.value.unpaid_supplier_count).toBe(1)
  })
})
