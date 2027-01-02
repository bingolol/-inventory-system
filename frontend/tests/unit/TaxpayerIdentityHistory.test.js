import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import commonApi from '../../src/api/common'
import api from '../../src/api/accounts'
import Component from '../../src/components/TaxpayerIdentityHistory.vue'
import {elTableStub,elTableColumnStub} from '../support/elTableStub'
vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn()}}))
vi.mock('../../src/api/accounts',()=>({default:{
  getTaxpayerIdentities:vi.fn(),updateAccount:vi.fn(),confirmTaxpayerIdentity:vi.fn(),correctTaxpayerIdentity:vi.fn(),
}}))
const old={id:8,taxpayer_type:'small_scale',effective_date:'2025-02-01',effective_period:'2025-02',
  basis:'已确认原通知',confirmation_status:'confirmed',confirmed_at:'2025-02-01T00:00:00',is_initial:true,superseded_by_id:null}
const account={id:11,name:'假账',ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin',taxpayer_type:'small_scale'}
const stubs={'el-dialog':{template:'<div><slot/></div>'},'el-alert':{props:['title'],template:'<div>{{title}}</div>'},
  'el-button':{props:['disabled'],template:'<button :disabled="disabled"><slot/></button>'},'el-table':elTableStub,'el-table-column':elTableColumnStub,
  'el-empty':{props:['description'],template:'<div>{{description}}</div>'},'el-form':{template:'<form><slot/></form>'},'el-form-item':{template:'<div><slot/></div>'},
  'el-date-picker':true,'el-radio-group':{template:'<div><slot/></div>'},'el-radio':true,'el-input':true}
async function page(role='admin'){
  const pinia=createPinia();setActivePinia(pinia)
  const store=useAccountStore();store.setAccounts([account]);store.setCurrentAccount(11)
  const auth=useAuthStore();auth.role=role
  const w=mount(Component,{global:{plugins:[pinia],stubs,directives:{loading:{}}}})
  await flushPromises();return{w,store,auth}
}
const identityEnums={values:{account_setup_taxpayer_type:['small_scale','general'],
  taxpayer_identity_confirmation_status:['unconfirmed','confirmed']},
  labels:{taxpayer_type:{small_scale:'小规模纳税人',general:'一般纳税人'}}}
beforeEach(()=>{
  localStorage.clear();vi.resetAllMocks();api.getTaxpayerIdentities.mockResolvedValue([old])
  commonApi.getEnums.mockResolvedValue(identityEnums)
})
describe('纳税身份真实依据确认',()=>{
  it('管理员新变更必须显式选择事实并再次确认，核实实际原单后提示成功',async()=>{
    const {w}=await page()
    w.vm.edit('change');await w.vm.$nextTick()
    expect(w.vm.ready).toBeFalsy()
    expect(api.updateAccount).not.toHaveBeenCalled()
    w.vm.draft.taxpayer_type='general';w.vm.draft.effective_date='2026-01-01';w.vm.draft.basis='主管机关实际通知'
    expect(w.vm.ready).toBe(true)
    await w.vm.submit();expect(api.updateAccount).not.toHaveBeenCalled()
    w.vm.reviewing=true
    api.getTaxpayerIdentities.mockResolvedValue([old,{...old,id:9,taxpayer_type:'general',effective_date:'2026-01-01',effective_period:'2026-01',
      basis:'主管机关实际通知',confirmation_status:'confirmed',is_initial:false}])
    await w.vm.submit()
    expect(api.updateAccount).toHaveBeenCalledWith('11',{name:'假账',taxpayer_type:'general',effective_date:'2026-01-01',basis:'主管机关实际通知'},account.ledger_uid,expect.objectContaining({_boundLedgerRevision:1}))
    expect(w.vm.notice).toContain('已重新读取并核实')
    expect(w.emitted('changed')).toHaveLength(1)
    w.unmount()
  })
  it('旧推断不能直接确认；新真实依据产生新已确认版本，保留旧待核原文',async()=>{
    const pending={...old,confirmation_status:'unconfirmed',confirmed_at:null,basis:'变更前身份推断'}
    api.getTaxpayerIdentities.mockResolvedValue([pending])
    const {w}=await page()
    w.vm.edit('confirm',pending);await w.vm.$nextTick()
    expect(w.vm.ready).toBeFalsy();expect(w.vm.draft.basis).toBe('')
    w.vm.draft.basis='本人根据主管机关实际文书核实';w.vm.reviewing=true
    api.getTaxpayerIdentities.mockResolvedValue([{...pending,superseded_by_id:10},{...pending,id:10,basis:w.vm.draft.basis,confirmation_status:'confirmed',confirmed_at:'2026-01-01T00:00:00'}])
    await w.vm.submit()
    expect(api.confirmTaxpayerIdentity).toHaveBeenCalledWith('11',8,{basis:'本人根据主管机关实际文书核实'},expect.objectContaining({_boundLedgerGrant:'workspace_admin'}))
    expect(w.vm.notice).toContain('已重新读取并核实')
    w.unmount()
  })
  it('成员仍能读，不能开变更/确认/更正入口',async()=>{
    const {w}=await page('member')
    expect(w.text()).toContain('小规模纳税人')
    expect(w.vm.writable).toBe(false)
    w.vm.edit('correction',old)
    expect(w.vm.draft).toBeNull()
    expect(api.correctTaxpayerIdentity).not.toHaveBeenCalled()
    w.unmount()
  })
  it('同UID重新启用导致旧历史草案不可发送；没有权威历史不显示空账',async()=>{
    const {w,store}=await page()
    w.vm.edit('correction',old);w.vm.draft.taxpayer_type='general';w.vm.draft.effective_date='2026-01-02';w.vm.draft.basis='历史依据';w.vm.reviewing=true
    store.setAccounts([{...account,lifecycle_revision:3}]);await w.vm.submit()
    expect(api.correctTaxpayerIdentity).not.toHaveBeenCalled()
    w.unmount()
    api.getTaxpayerIdentities.mockRejectedValue(new Error('测试读取失败'))
    const second=await page();expect(second.w.vm.verified).toBe(false);expect(second.w.text()).toContain('身份历史尚未核实');second.w.unmount()
  })
})

const fullIdentity={...old,effective_period:'2025-02',confirmed_at:'2025-02-01T00:00:00',is_initial:true}
const absent=(row,key)=>Object.fromEntries(Object.entries(row).filter(([field])=>field!==key))
describe('税务响应契约：身份记录真实可读后才允许更正',()=>{
  it('正常身份与合法缺生效日待核历史均能显示',async()=>{
    api.getTaxpayerIdentities.mockResolvedValue([fullIdentity,{...fullIdentity,id:9,
      effective_date:null,effective_period:'',basis:'',confirmation_status:'unconfirmed',confirmed_at:null,is_initial:false}])
    const {w}=await page()
    expect(w.vm.verified).toBe(true)
    expect(w.vm.rows.map(row=>row.id)).toEqual([8,9])
    expect(w.text()).toContain('待核')
    w.unmount()
  })
  it.each([
    ['缺原单编号',[absent(fullIdentity,'id')]],
    ['重复原单编号',[fullIdentity,{...fullIdentity,taxpayer_type:'general'}]],
    ['缺更正关系',[absent(fullIdentity,'superseded_by_id')]],
    ['无效确认状态',[{...fullIdentity,confirmation_status:'true'}]],
    ...['taxpayer_type','effective_date','effective_period','basis','confirmation_status','confirmed_at','is_initial']
      .map(key=>['缺真实字段 '+key,[absent(fullIdentity,key)]]),
  ])('%s不是已核实身份清单',async(_label,answer)=>{
    api.getTaxpayerIdentities.mockResolvedValue(answer)
    const {w}=await page()
    try{
      expect(w.vm.verified).toBe(false)
      expect(w.vm.rows).toEqual([])
      w.vm.edit('correction',answer[0])
      expect(w.vm.draft).toBeNull()
      expect(api.correctTaxpayerIdentity).not.toHaveBeenCalled()
      expect(w.text()).toContain('身份历史尚未核实')
    }finally{w.unmount()}
  })
})

it.each([
  ['缺身份状态域',{values:{account_setup_taxpayer_type:['small_scale','general']},labels:{}}],
  ['空身份状态域',{...identityEnums,values:{...identityEnums.values,taxpayer_identity_confirmation_status:[]}}],
  ['只有另一合法状态',{...identityEnums,values:{...identityEnums.values,taxpayer_identity_confirmation_status:['unconfirmed']}}],
])('真实枚举%s时，不能使用旧确认状态列表',async(_label,source)=>{
  commonApi.getEnums.mockResolvedValue(source)
  const {w}=await page()
  try{
    expect(w.vm.verified).toBe(false)
    expect(w.vm.rows).toEqual([])
    expect(api.correctTaxpayerIdentity).not.toHaveBeenCalled()
  }finally{w.unmount()}
})
