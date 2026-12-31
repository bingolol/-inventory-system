import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import ElementPlus from 'element-plus'
import invoicesApi from '../../src/api/invoices'
import VATReportSection from '../../src/components/VATReportSection.vue'
import IncomeTaxReportSection from '../../src/components/IncomeTaxReportSection.vue'

vi.mock('../../src/api/invoices', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    default: { getTaxReportMonthly: vi.fn(), getTaxReport: vi.fn(), getIncomeTaxReport: vi.fn() },
  }
})

describe('引导进入税务报表', () => {
  it('带入月份，显示报表返回的实际查询期间和进销项税额', async () => {
    invoicesApi.getTaxReportMonthly.mockResolvedValue({
      taxpayer_type: 'general', period_start: '2026-09-01', period_end: '2026-09-30',
      output_tax_l1: '130', input_tax_l1: '65', tax_payable: '65', invoice_list: [],
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=tax&guidePeriod=2026-09')
    const wrapper = mount(VATReportSection, { global: { plugins: [createLedgerPinia(), router, ElementPlus] } })
    await flushPromises()
    expect(invoicesApi.getTaxReportMonthly).toHaveBeenCalledWith(2026, 9)
    expect(wrapper.get('.vat-period').text()).toBe('已查询：2026-09-01 ~ 2026-09-30')
    expect(wrapper.text()).toContain('130.00')
    expect(wrapper.text()).toContain('65.00')
    wrapper.unmount()
  })

  it('所得税参考报表带入对应季度，并明确金额只是未纳税调整的估算', async () => {
    invoicesApi.getIncomeTaxReport.mockResolvedValue({ total_revenue_l1: '1000', total_cost: '500', operating_expenses: '200', gross_profit: '500', taxable_income: '300', tax_rate: '0.25', tax_amount: '75' })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=tax&report=income-tax&guidePeriod=2025-09')
    const wrapper = mount(IncomeTaxReportSection, { global: { plugins: [createLedgerPinia(), router, ElementPlus] } })
    await flushPromises()
    expect(invoicesApi.getIncomeTaxReport).toHaveBeenCalledWith(2025, 3)
    expect(wrapper.text()).toContain('1,000.00')
    expect(wrapper.text()).toContain('未做纳税调整')
    wrapper.unmount()
  })
})

vi.mock('../../src/api/accounts', () => ({
  default: { getTaxpayerIdentities: vi.fn().mockResolvedValue([
    { effective_date: '2025-01-01', superseded_by_id: null },
  ]) },
}))
