import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import {fixtureLedger} from './ledgerScopeFixture'
vi.mock('vue-router',()=>({useRouter:()=>({push:vi.fn()})}))

// 月结详情的 ElMessage 第二参数曾被误传为 6000（EP 2.9 第二参数是 appContext），
// 会抛 TypeError 被错误映射成网络失败。这里锁死调用形状：只传 options 对象。

const messageMock = vi.hoisted(() => Object.assign(vi.fn(), {
  success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn(),
}))

vi.mock('element-plus', () => ({
  ElMessage: messageMock,
  ElMessageBox: { confirm: vi.fn().mockResolvedValue('confirm') },
}))

vi.mock('../../src/api/finance', () => ({
  default: {monthClose:vi.fn(),monthClosePreview:vi.fn()},
}))

import financeApi from '../../src/api/finance'
import {ElMessageBox} from 'element-plus'

function actualPreview(period,overrides={}){
  return {period,account_id:11,readonly:true,can_close:true,blockers:[],
    closed_state:{period,closed:false,label:'未月结',note:'',source:'合成真实期间状态'},
    qualification:{note:''},unclosed_projects:null,
    force_review:{period,can_force:false,account_period_id:null,original_move_ids:[],original_moves:[],reason:'未月结'},
    bank_reconciliation:{state:'not_started',all_confirmed:false,blocking:false,items:[],note:''},
    pending_items:{items:[],total:0,by_source:{},amount_unknown_count:0,coverage_gaps:[],note:''},
    reconciliation:{period,read_only:true,checks:[]},...overrides,
  }
}
function actualReceipt(period,overrides={}){
  return {status:'ok',period,closed_state:{period,closed:true,label:'已月结',note:''},period_close:{period,status:'ok'},
    account_period_id:3,curr_vat:100,target_income_tax:20,depreciation_count:3,income_tax_note:'',income_tax_unconfirmed:false,...overrides}
}
const project={items:[{project_id:7,project_name:'真实合成项目',entry_count:2,unclosed_amount:2087}],
  total_unclosed:2087,production_cost_balance:2087,warnings:['实际成本留存']}
function projectPreview(period,more=[]){
  return actualPreview(period,{can_close:false,blockers:[{code:'MONTH_END_CONFIRM_REQUIRED',message:'待确认未结转成本'},...more],unclosed_projects:project})
}
function projectError(period){
  return {response:{status:409,data:{error:{code:'MONTH_END_CONFIRM_REQUIRED',action:'user_confirm',message:'待确认项目成本',
    data:{period,require_confirm:true,unclosed_projects:project}}}}}
}

beforeEach(() => {
  localStorage.clear();fixtureLedger()
  vi.resetAllMocks()
  ElMessageBox.confirm.mockResolvedValue('confirm')
  financeApi.monthClose.mockImplementation(async period=>actualReceipt(period))
  financeApi.monthClosePreview.mockImplementation(async period=>actualPreview(period))
})

async function mountPage(){
  const MonthClose = (await import('../../src/views/MonthClose.vue')).default
  return mount(MonthClose, {
      global: {
        stubs: {
          'el-card': { template: '<div><slot name="header" /><slot /></div>' },
          'el-date-picker': true,
          'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
          'el-collapse': { template: '<div><slot /></div>' },
          'el-collapse-item': { template: '<div><slot /></div>' },
          PageHeader: { template: '<div><slot name="actions" /></div>' },
          StatCards: true,
        },
      },
    })

}

describe('月结详情提示', () => {
  it('成功提示调用形状为 options 对象，不再把 6000 当第二参数', async () => {
    const wrapper=await mountPage()
    await flushPromises()
    await wrapper.vm.handleMonthClose(false)
    await flushPromises()
    await flushPromises()

    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
    expect(messageMock.info).not.toHaveBeenCalled()
    expect(messageMock.error).not.toHaveBeenCalled()

    // 详情提示只调一次，且只有一个参数（options）
    expect(messageMock).toHaveBeenCalledTimes(1)
    const call = messageMock.mock.calls[0]
    expect(call).toHaveLength(1)
    expect(call[0]).toMatchObject({ type: 'info', duration: 6000 })
    expect(call[0].message).toContain('月结详情')

    wrapper.unmount()
  })
})


describe('月结真实项目确认入口与当前回执',()=>{
  it('只有可确认项目阻断时允许首次提示；真实第二次只改变确认位',async()=>{
    financeApi.monthClosePreview.mockImplementation(async period=>projectPreview(period))
    financeApi.monthClose.mockImplementationOnce(async period=>{throw projectError(period)})
      .mockImplementationOnce(async period=>{
        financeApi.monthClosePreview.mockImplementation(async requested=>({...projectPreview(requested),
          closed_state:{period:requested,closed:true,label:'已月结',note:'真实关闭'}}))
        return actualReceipt(period)
      })
    const wrapper=await mountPage()
    try{
      await flushPromises()
      expect(wrapper.vm.ordinaryAllowed).toBe(true)
      await wrapper.vm.handleMonthClose(false)
      expect(financeApi.monthClose).toHaveBeenCalledTimes(2)
      const [first,second]=financeApi.monthClose.mock.calls
      expect(first[0]).toBe(second[0])
      expect(first[1].requireConfirm).toBe(true)
      expect(second[1]).toEqual({...first[1],requireConfirm:false})
      expect(first[1].scope._boundLedgerUid).toBe('a'.repeat(32))
      expect(ElMessageBox.confirm).toHaveBeenCalledTimes(2)
      expect(messageMock.success).toHaveBeenCalledTimes(1)
      expect(wrapper.vm.lastResult.period).toBe(first[0])
    }finally{wrapper.unmount()}
  })
  it('项目确认和硬阻断同时存在，当前页不得发送首个POST',async()=>{
    financeApi.monthClosePreview.mockImplementation(async period=>projectPreview(period,[
      {code:'INCOME_TAX_QUALIFICATION_PENDING',message:'实际资格待核'},
    ]))
    const wrapper=await mountPage()
    try{
      await flushPromises()
      expect(wrapper.vm.ordinaryAllowed).toBe(false)
      await wrapper.vm.handleMonthClose(false)
      expect(financeApi.monthClose).not.toHaveBeenCalled()
      expect(ElMessageBox.confirm).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('200执行回执属期错，不得将其税额与折旧显示成本期，不自动重做',async()=>{
    financeApi.monthClose.mockImplementationOnce(async()=>actualReceipt('1999-12'))
    const wrapper=await mountPage()
    try{
      await flushPromises()
      await wrapper.vm.handleMonthClose(false)
      expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
      expect(wrapper.vm.lastResult).toBeNull()
      expect(messageMock.success).not.toHaveBeenCalled()
      expect(messageMock).not.toHaveBeenCalled()
      expect(financeApi.monthClosePreview.mock.calls.length).toBeGreaterThan(1)
    }finally{wrapper.unmount()}
  })
})
