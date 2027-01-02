import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import { createLedgerPinia } from '../support/ledger-pinia'

vi.mock('../../src/api/invoices', () => ({
  default: { taxCheck: vi.fn() },
}))

vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn()}}))
import invoicesApi from '../../src/api/invoices'
import commonApi from '../../src/api/common'
import TaxReport from '../../src/views/TaxReport.vue'

const stubs = {
  AccountingTip: true,
  VATReportSection: true,
  IncomeTaxReportSection: true,
  FlowGuidance: true,
  FormGroup: { template: '<div><slot /></div>' },
  'el-card': { template: '<div><slot name="header" /><slot /></div>' },
  'el-tabs': { template: '<div><slot /></div>' },
  'el-tab-pane': { template: '<div><slot /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-date-picker': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
}

async function mountTaxReport(pinia = createLedgerPinia()) {
  setActivePinia(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push('/tax-report')
  const wrapper = mount(TaxReport, { global: { plugins: [pinia, router], stubs } })
  await flushPromises()
  return wrapper
}

const invoiceEnums={values:{invoice_direction:['in','out'],invoice_type:['ordinary','special']},labels:{}}
beforeEach(() => {
  vi.clearAllMocks()
  commonApi.getEnums.mockResolvedValue(invoiceEnums)
})

describe('税务核对错误提示（#433）', () => {
  it('核对请求被取消时不写错误状态也不弹错误提示', async () => {
    invoicesApi.taxCheck.mockRejectedValue({ code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: {} })
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const wrapper = await mountTaxReport()
    const state = wrapper.vm.$.setupState
    await state.handleTaxCheck()
    await flushPromises()
    expect(errorSpy).not.toHaveBeenCalled()
    expect(warningSpy).not.toHaveBeenCalled()
    expect(state.taxCheckError).toBe('')
    expect(state.taxChecking).toBe(false)
    errorSpy.mockRestore()
    warningSpy.mockRestore()
    wrapper.unmount()
  })

  it('核对业务失败时经统一错误解析：只弹一次并使用后端消息', async () => {
    invoicesApi.taxCheck.mockRejectedValue({
      response: {
        status: 422,
        data: {
          error: {
            code: 'VALIDATION_ERROR',
            message: '核对参数不正确',
            action: 'none',
            action_data: {},
            data: { fields: ['period'] },
            ai_instruction: '',
          },
        },
      },
    })
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const wrapper = await mountTaxReport()
    const state = wrapper.vm.$.setupState
    await state.handleTaxCheck()
    await flushPromises()
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy).toHaveBeenCalledWith('核对参数不正确')
    expect(state.taxCheckError).toContain('期间')
    errorSpy.mockRestore()
    wrapper.unmount()
  })
})

const detail={key:'sales',name:'销售额',book:10,declared:10,diff:0,book_exact:'10.00',
  declared_exact:'10.00',diff_exact:'0.00',passed:true,status:'ok',reason:'已核对',basis:'发票原件',
  period_start:'2026-05-01',period_end:'2026-05-31',taxpayer_type:'general'}
const invoiceLine={direction:'out',invoice_no:'SYNTH-TAX',issue_date:'2026-05-10',invoice_type:'ordinary',
  taxpayer_type:'general',amount_without_tax_exact:'10.00',tax_amount_exact:'1.30'}
const segment={period:'2026-05',taxpayer_type:'general',is_quarter:false,
  invoice_period_start:'2026-05-01',invoice_period_end:'2026-05-31',
  book_period_start:'2026-05-01',book_period_end:'2026-05-31',checks:[detail],invoice_lines:[invoiceLine]}
const actualCheck={period:'2026-05',period_start:'2026-05-01',period_end:'2026-05-31',
  declared_source:'manual',segments:[segment],checks:[detail],invoice_lines:[invoiceLine],all_passed:true,warnings:[],
  income_tax_summary:{system_estimated_tax_payable:null,declared_tax_payable:null,declared_prepaid_cumulative:null,
    declared_tax_supplement:null,paid_amount:'0.00',diff_system_vs_declared:null,diff_declared_vs_paid:null},
  declaration_status:[]}
const missingField=(row,key)=>Object.fromEntries(Object.entries(row).filter(([field])=>field!==key))
describe('税务响应契约：核对结果是实际本期比较而非请求成功',()=>{
  it('实际一致本期核对显示成功',async()=>{
    invoicesApi.taxCheck.mockResolvedValue(actualCheck)
    const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
    const w=await mountTaxReport(createLedgerPinia())
    try{
      const state=w.vm.$.setupState
      state.taxCheckForm.period='2026-05'
      await state.handleTaxCheck()
      expect(state.taxCheckResult.period).toBe('2026-05')
      expect(success).toHaveBeenCalledWith('所列金额全部匹配')
    }finally{success.mockRestore();w.unmount()}
  })
  it.each([
    ['错误布尔状态',{...actualCheck,all_passed:'false'}],
    ['不同核对月',{...actualCheck,period:'2026-06'}],
    ['精确金额字段缺失',{...actualCheck,checks:[missingField(detail,'book_exact')],
      segments:[{...segment,checks:[missingField(detail,'book_exact')]}]}],
    ['明细与成功矛盾',{...actualCheck,checks:[{...detail,status:'mismatch',passed:false,declared_exact:'11.00',diff_exact:'1.00'}],
      segments:[{...segment,checks:[{...detail,status:'mismatch',passed:false,declared_exact:'11.00',diff_exact:'1.00'}]}]}],
    ...['period','period_start','period_end','all_passed','checks','invoice_lines','segments','warnings']
      .map(key=>['缺核对字段 '+key,missingField(actualCheck,key)]),
    ...['key','name','period_start','period_end','taxpayer_type','declared_exact','diff_exact','passed','status','reason','basis']
      .map(key=>['缺核对明细字段 '+key,{...actualCheck,checks:[missingField(detail,key)],segments:[{...segment,checks:[missingField(detail,key)]}]}]),
    ...['period','taxpayer_type','invoice_period_start','invoice_period_end','book_period_start','book_period_end','checks','invoice_lines']
      .map(key=>['缺身份段字段 '+key,{...actualCheck,segments:[missingField(segment,key)]}]),
    ...Object.keys(invoiceLine).map(key=>['缺发票字段 '+key,{...actualCheck,invoice_lines:[missingField(invoiceLine,key)],
      segments:[{...segment,invoice_lines:[missingField(invoiceLine,key)]}]}]),
  ])('%s不能当成成功核对结果',async(_label,answer)=>{
    invoicesApi.taxCheck.mockResolvedValue(answer)
    const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
    const w=await mountTaxReport(createLedgerPinia())
    try{
      const state=w.vm.$.setupState
      state.taxCheckForm.period='2026-05'
      await state.handleTaxCheck()
      expect(state.taxCheckResult).toBeNull()
      expect(state.taxCheckError).toContain('尚未得到有效结果')
      expect(success).not.toHaveBeenCalled()
    }finally{success.mockRestore();w.unmount()}
  })
})

it.each([
  ['缺方向域',{values:{invoice_type:invoiceEnums.values.invoice_type},labels:{}}],
  ['空类型域',{...invoiceEnums,values:{...invoiceEnums.values,invoice_type:[]}}],
  ['真实方向域不含回执值',{...invoiceEnums,values:{...invoiceEnums.values,invoice_direction:['in']}}],
  ['真实类型域不含回执值',{...invoiceEnums,values:{...invoiceEnums.values,invoice_type:['special']}}],
])('核对真实枚举%s时，不认作核对成功',async(_label,source)=>{
  commonApi.getEnums.mockResolvedValue(source)
  invoicesApi.taxCheck.mockResolvedValue(actualCheck)
  const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
  const w=await mountTaxReport(createLedgerPinia())
  try{
    const state=w.vm.$.setupState
    state.taxCheckForm.period='2026-05'
    await state.handleTaxCheck()
    expect(state.taxCheckResult).toBeNull()
    expect(state.taxCheckError).toContain('尚未得到有效结果')
    expect(success).not.toHaveBeenCalled()
  }finally{success.mockRestore();w.unmount()}
})
