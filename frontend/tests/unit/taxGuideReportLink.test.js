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
    invoicesApi.getIncomeTaxReport.mockResolvedValue(actualIncome)
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=tax&report=income-tax&guidePeriod=2025-09')
    const wrapper = mount(IncomeTaxReportSection, { global: { plugins: [createLedgerPinia(), router, ElementPlus] } })
    await flushPromises()
    expect(invoicesApi.getIncomeTaxReport).toHaveBeenCalledWith(2025,3,expect.objectContaining({_boundAccountId:'1',_boundLedgerRevision:1}))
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

const actualIncome={year:2025,quarter:3,account_id:1,total_revenue_l1:'1000.00',total_cost:'500.00',
  operating_expenses:'200.00',gross_profit:'500.00',taxable_income:'300.00',tax_rate:'0.25',tax_amount:'75.00',
  reduction_amount:'0.00',reduction_item:'',small_micro_unconfirmed:false,small_micro_missing:''}
const omit=(row,key)=>Object.fromEntries(Object.entries(row).filter(([field])=>field!==key))
async function incomePage(answer){
  invoicesApi.getIncomeTaxReport.mockResolvedValue(answer)
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/:pathMatch(.*)*',component:{template:'<div />'}}]})
  await router.push('/period-end-tax?tab=tax&report=income-tax&guidePeriod=2025-09')
  const w=mount(IncomeTaxReportSection,{global:{plugins:[createLedgerPinia(),router,ElementPlus]}})
  await flushPromises()
  return w
}
describe('税务响应契约：所得税估算来源完整',()=>{
  it('有真实明确零额和本账实际期间可展示',async()=>{
    const w=await incomePage({...actualIncome,tax_amount:'0.00',total_cost:'0.00'})
    try{
      expect(w.get('.it-period').text()).toBe('已查询 2025 年第 3 季度')
      expect(w.text()).toContain('0.00')
      expect(w.find('[data-testid="income-tax-report-error"]').exists()).toBe(false)
    }finally{w.unmount()}
  })
  it.each([
    ['其他属期',{...actualIncome,quarter:4}],
    ['其他账套',{...actualIncome,account_id:2}],
    ['营业成本缺字段',omit(actualIncome,'total_cost')],
    ['原始营业收入缺字段',omit(actualIncome,'total_revenue_l1')],
    ['布尔伪税额',{...actualIncome,tax_amount:true}],
    ...['year','quarter','account_id','operating_expenses','gross_profit','taxable_income','tax_rate',
      'tax_amount','reduction_amount','reduction_item','small_micro_unconfirmed','small_micro_missing']
      .map(key=>['缺真实字段 '+key,omit(actualIncome,key)]),
  ])('%s不能显示为已经查询的零额或正确期间',async(_label,answer)=>{
    const w=await incomePage(answer)
    try{
      expect(w.find('.it-page').exists()).toBe(false)
      expect(w.find('[data-testid="income-tax-report-error"]').exists()).toBe(true)
    }finally{w.unmount()}
  })
})
