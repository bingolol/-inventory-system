import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {ElMessageBox} from 'element-plus'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import orders from '../../src/api/orders'
import attempts from '../../src/api/businessAttempts'
import View from '../../src/components/ReturnOrderDialog.vue'
vi.mock('../../src/api/orders',()=>({default:{getSale:vi.fn(),getPurchase:vi.fn()}}))
vi.mock('../../src/api/businessAttempts',()=>({default:{readAttempt:vi.fn(),prepareAttempt:vi.fn(),executeAttempt:vi.fn(),finishAttempt:vi.fn()}}))
const book={id:11,ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin'}
const doc={id:12,order_no:'合成原单',customer_name:'合成客户',status:'completed',items:[{id:5,product_id:2,product_name:'合成商品',quantity:3}]}
const a={attempt_id:'test-reserved',entry:'sale_return',state:'reserved',scope_state:'current',requires_reauthorization:false,review_fingerprint:'test-fingerprint',
  review:{order_id:12,return_date:'2026-06-10',items:[{product_id:2,quantity:1}],has_reason:true,reason:'真实合成退货'}}
const result={...a,state:'committed',receipt:{return_id:41,order_id:12,return_no:'RET-FIXTURE',return_date:'2026-06-10',total_with_tax:'100',move_id:51,
  current:{posting_status:'posted',posting_status_label:'已过账',order_no:doc.order_no}}}
async function page(){
 const pinia=createPinia();setActivePinia(pinia);const store=useAccountStore();store.bindInstance('fixture');store.setAccounts([book]);store.setCurrentAccount(11)
 const auth=useAuthStore();auth.username='合成用户';auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
 const w=mount(View,{props:{visible:true,orderType:'sale',orderId:12},global:{plugins:[pinia],stubs:{FlowGuidance:true,RouterLink:{template:'<span><slot/></span>'},
  'el-dialog':{template:'<div><slot/><slot name="footer"/></div>'},'el-alert':{props:['title'],template:'<p>{{title}}</p>'},'el-table':true,'el-table-column':true,'el-form':true,
  'el-form-item':true,'el-input':true,'el-input-number':true,'el-date-picker':true,'el-button':true,'el-empty':true}}})
 await flushPromises();return {w,store}
}
beforeEach(()=>{localStorage.clear();vi.resetAllMocks();orders.getSale.mockResolvedValue(doc);attempts.readAttempt.mockResolvedValue({attempt:null})})
describe('真实退货复用服务端持久原次',()=>{
 it('用户明确退货后另一个窗口抢占，不自动执行；旧会话重核后沿原次身份及原指纹',async()=>{
  const {w}=await page();const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  try{
   w.vm.date='2026-06-10';w.vm.reason='真实合成退货';w.vm.itemGroups[0].selected=1
   const reserved={...a,scope_state:'session_changed',requires_reauthorization:true}
   attempts.prepareAttempt.mockResolvedValue({created:false,attempt:reserved});attempts.readAttempt.mockResolvedValue({attempt:reserved})
   await w.vm.prepare()
   expect(attempts.prepareAttempt.mock.calls[0][1]).toEqual({order_id:12,return_date:'2026-06-10',reason:'真实合成退货',items:[{product_id:2,quantity:1}]})
   expect(attempts.executeAttempt).not.toHaveBeenCalled()
   attempts.executeAttempt.mockResolvedValue({attempt:result});attempts.readAttempt.mockResolvedValue({attempt:result})
   await w.vm.retry()
   expect(attempts.executeAttempt).toHaveBeenCalledWith('sale_return',a.attempt_id,expect.objectContaining({_boundLedgerGrant:'workspace_admin'}),{reconfirm_original:true,review_fingerprint:a.review_fingerprint})
   expect(w.vm.receipt.return_id).toBe(41)
   expect(w.emitted('saved')).toHaveLength(1)
  }finally{confirm.mockRestore();w.unmount()}
 })
 it('未知原次不显示或执行原事实，不另prepare；同账成员代际变化销毁旧scope',async()=>{
  attempts.readAttempt.mockResolvedValue({attempt:{...a,scope_state:'unknown'}})
  const {w,store}=await page();expect(w.vm.unknown).toBe(true)
  await w.vm.retry();await w.vm.prepare();await w.vm.finish('discard_not_recorded')
  expect(attempts.executeAttempt).not.toHaveBeenCalled();expect(attempts.prepareAttempt).not.toHaveBeenCalled();expect(attempts.finishAttempt).not.toHaveBeenCalled()
  store.setAccounts([{...book,membership_generation:'c'.repeat(32)}]);await flushPromises()
  expect(w.vm.scope).toBeNull();expect(w.emitted('update:visible').at(-1)).toEqual([false]);expect(attempts.executeAttempt).not.toHaveBeenCalled();w.unmount()
 })
})
