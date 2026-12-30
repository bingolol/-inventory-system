import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import {useEnumsStore} from '../../src/stores/enums'
import api from '../../src/api/accounts'
import Component from '../../src/components/TaxpayerIdentityHistory.vue'
import {elTableStub,elTableColumnStub} from '../support/elTableStub'
vi.mock('../../src/api/accounts',()=>({default:{
  getTaxpayerIdentities:vi.fn(),updateAccount:vi.fn(),confirmTaxpayerIdentity:vi.fn(),correctTaxpayerIdentity:vi.fn(),
}}))
const old={id:8,taxpayer_type:'small_scale',effective_date:'2025-02-01',basis:'已确认原通知',confirmation_status:'confirmed',superseded_by_id:null}
const account={id:11,name:'假账',ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin',taxpayer_type:'small_scale'}
const stubs={'el-dialog':{template:'<div><slot/></div>'},'el-alert':{props:['title'],template:'<div>{{title}}</div>'},
  'el-button':{props:['disabled'],template:'<button :disabled="disabled"><slot/></button>'},'el-table':elTableStub,'el-table-column':elTableColumnStub,
  'el-empty':{props:['description'],template:'<div>{{description}}</div>'},'el-form':{template:'<form><slot/></form>'},'el-form-item':{template:'<div><slot/></div>'},
  'el-date-picker':true,'el-radio-group':{template:'<div><slot/></div>'},'el-radio':true,'el-input':true}
async function page(role='admin'){
  const pinia=createPinia();setActivePinia(pinia)
  const store=useAccountStore();store.setAccounts([account]);store.setCurrentAccount(11)
  const auth=useAuthStore();auth.role=role
  const enums=useEnumsStore();enums.enums={values:{account_setup_taxpayer_type:['small_scale','general']},labels:{taxpayer_type:{small_scale:'小规模纳税人',general:'一般纳税人'}}};enums.status='success'
  const w=mount(Component,{global:{plugins:[pinia],stubs,directives:{loading:{}}}})
  await flushPromises();return{w,store,auth}
}
beforeEach(()=>{localStorage.clear();vi.resetAllMocks();api.getTaxpayerIdentities.mockResolvedValue([old])})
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
    api.getTaxpayerIdentities.mockResolvedValue([old,{id:9,taxpayer_type:'general',effective_date:'2026-01-01',basis:'主管机关实际通知',confirmation_status:'confirmed'}])
    await w.vm.submit()
    expect(api.updateAccount).toHaveBeenCalledWith('11',{name:'假账',taxpayer_type:'general',effective_date:'2026-01-01',basis:'主管机关实际通知'},account.ledger_uid,expect.objectContaining({_boundLedgerRevision:1}))
    expect(w.vm.notice).toContain('已重新读取并核实')
    expect(w.emitted('changed')).toHaveLength(1)
    w.unmount()
  })
  it('旧推断不能直接确认；新真实依据产生新已确认版本，保留旧待核原文',async()=>{
    const pending={...old,confirmation_status:'unconfirmed',basis:'变更前身份推断'}
    api.getTaxpayerIdentities.mockResolvedValue([pending])
    const {w}=await page()
    w.vm.edit('confirm',pending);await w.vm.$nextTick()
    expect(w.vm.ready).toBeFalsy();expect(w.vm.draft.basis).toBe('')
    w.vm.draft.basis='本人根据主管机关实际文书核实';w.vm.reviewing=true
    api.getTaxpayerIdentities.mockResolvedValue([{...pending,superseded_by_id:10},{...pending,id:10,basis:w.vm.draft.basis,confirmation_status:'confirmed'}])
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
