import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { ElMessageBox } from 'element-plus'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'
import { useEnumsStore } from '../../src/stores/enums'
import NoInvoiceOrderDialog from '../../src/components/NoInvoiceOrderDialog.vue'

const { fetch, reserve, execute, resolve } = vi.hoisted(() => ({
  fetch: vi.fn(), reserve: vi.fn(), execute: vi.fn(), resolve: vi.fn(),
}))
vi.mock('../../src/api/orders', () => ({
  default: { fetchNoInvoiceAttempt: fetch, reserveNoInvoiceAttempt: reserve,
    executeNoInvoiceAttempt: execute, resolveNoInvoiceAttempt: resolve },
}))

const stale = {
  attempt_id: 'old-original', scope_state: 'lifecycle_changed', state: 'reserved',
  requires_reauthorization: true, can_discard_not_recorded: true, review_fingerprint: 'fresh-review',
  review: { business_date: '2026-08-02', payment_status: 'unpaid', partner_id: 9,
    items: [{product_id:7,quantity:1,gross_unit_price:100}] },
}
const stubs = {
  'el-dialog': { template: '<div><slot/><slot name="footer"/></div>' },
  'el-alert': { props:['title'], template: '<div>{{title}}<slot name="title"/><slot/></div>' },
  'el-form': { template: '<form><slot/></form>' },
  'el-button': { props:['disabled'], emits:['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' },
  'el-popconfirm': { emits:['confirm'], template: '<div><slot name="reference"/><button class="confirm-release" @click="$emit(\'confirm\')">确认放弃</button></div>' },
  'el-form-item': true,'el-select':true,'el-option':true,'el-input':true,'el-input-number':true,
  'el-date-picker':true,'el-table':true,'el-table-column':true,'el-icon':true,'el-tooltip':true,
}
let confirm
beforeEach(() => {
  sessionStorage.clear()
  setActivePinia(createPinia())
  const accounts=useAccountStore()
  accounts.instanceId='instance-test-a'
  accounts.setAccounts([{id:1,ledger_uid:'a'.repeat(32),lifecycle_state:'active',
    lifecycle_revision:3,membership_generation:'workspace_admin',taxpayer_type:'small_scale'}])
  accounts.setCurrentAccount('1')
  const auth=useAuthStore()
  auth.username='test-admin';auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
  useEnumsStore().enums={values:{payment_status:['unpaid','pending','partial','paid'],
    no_invoice_sale_initial_payment_statuses:['unpaid','pending']}}
  fetch.mockReset().mockResolvedValue({attempt:null})
  reserve.mockReset();execute.mockReset();resolve.mockReset().mockResolvedValue({resolved:true})
  confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
})
afterEach(()=>vi.restoreAllMocks())

async function page(attempt){
  fetch.mockResolvedValueOnce({attempt})
  const wrapper=mount(NoInvoiceOrderDialog,{
    props:{visible:true,orderType:'sale',products:[{id:7,name:'合成维修服务'}],partners:[{id:9,name:'合成客户'}]},
    global:{stubs},
  })
  await flushPromises()
  return wrapper
}
function button(wrapper, label){
  return wrapper.findAll('button').find(element=>element.text()===label)
}

const lostAuthorityCases=[
  ['lifecycle_changed','账套停启前的原次不能继续执行','旧执行批准已失效'],
  ['membership_changed','成员授权已重新授予或变化','旧执行批准已失效'],
  ['membership_unverified','原次缺少原成员授权证据','不能继续执行旧原次'],
]

describe('生命周期或成员授权失效后的无票原次实际界面控制',()=>{
  it.each(lostAuthorityCases)('%s：只放弃经核实未入账原次',async(scope_state,heading,reason)=>{
    const w=await page({...stale,scope_state})
    expect(w.text()).toContain(heading)
    expect(w.text()).toContain('系统已核对未入账')
    expect(w.text()).toContain('合成维修服务')
    expect(button(w,'核对原次或重试原单')).toBeUndefined()
    expect(w.find('form').exists()).toBe(false)
    await w.vm.retryOriginal();await w.vm.submit()
    expect(reserve).not.toHaveBeenCalled();expect(execute).not.toHaveBeenCalled()
    expect(button(w,'放弃未入账原次').attributes('disabled')).toBeUndefined()
    await w.get('.confirm-release').trigger('click');await flushPromises()
    expect(confirm).toHaveBeenCalledOnce()
    expect(confirm.mock.calls[0][0]).toContain(reason)
    expect(confirm.mock.calls[0][0]).toContain('合成维修服务 × 1，原单价 100')
    expect(resolve).toHaveBeenCalledOnce()
    expect(resolve.mock.calls[0].slice(0,3)).toEqual(['sale','old-original','discard_not_recorded'])
    expect(resolve.mock.calls[0][4]).toEqual({reconfirm_original:true,review_fingerprint:'fresh-review'})
    expect(w.find('form').exists()).toBe(true)
    expect(execute).not.toHaveBeenCalled()
    w.unmount()
  })

  it.each(lostAuthorityCases)('%s：取消复核仍保留原次；有证据不能放弃',async(scope_state)=>{
    const w=await page({...stale,scope_state})
    confirm.mockRejectedValueOnce('cancel')
    await w.get('.confirm-release').trigger('click');await flushPromises()
    expect(resolve).not.toHaveBeenCalled()
    expect(w.find('form').exists()).toBe(false)
    w.unmount()
    const alt=await page({...stale,scope_state,state:'needs_review',can_discard_not_recorded:false})
    expect(button(alt,'放弃未入账原次').attributes('disabled')).toBeDefined()
    await alt.get('.confirm-release').trigger('click');await flushPromises()
    await alt.vm.retryOriginal()
    expect(resolve).not.toHaveBeenCalled();expect(execute).not.toHaveBeenCalled()
    alt.unmount()
  })

  it.each(lostAuthorityCases)('%s：已入账只展示已核实原单并重新确认',async(scope_state)=>{
    const w=await page({...stale,scope_state,state:'committed',can_discard_not_recorded:false,review:null,
      receipt:{order_id:5,order_no:'XS-合成-5',total_price:100,tax_amount:0.99,
        original_facts_available:true,current:{order_status:'completed',posting_status:'posted'}}})
    expect(w.text()).toContain('XS-合成-5')
    expect(button(w,'放弃未入账原次')).toBeUndefined()
    await button(w,'已核对原单，另记一笔').trigger('click');await flushPromises()
    expect(resolve.mock.calls[0].slice(0,3)).toEqual(['sale','old-original','acknowledge_recorded'])
    expect(resolve.mock.calls[0][4]).toEqual({reconfirm_original:true,review_fingerprint:'fresh-review'})
    expect(execute).not.toHaveBeenCalled()
    w.unmount()
  })
})
