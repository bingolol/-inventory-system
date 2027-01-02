import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {ElMessageBox} from 'element-plus'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import orders from '../../src/api/orders'
import attempts from '../../src/api/businessAttempts'
import invoices from '../../src/api/invoices'
import commonApi from '../../src/api/common'
import View from '../../src/components/ReturnOrderDialog.vue'
vi.mock('../../src/api/orders',()=>({default:{getSale:vi.fn(),getPurchase:vi.fn()}}))
vi.mock('../../src/api/invoices',()=>({default:{getInvoice:vi.fn()}}))
vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn()}}))
vi.mock('../../src/api/businessAttempts',()=>({default:{readAttempt:vi.fn(),prepareAttempt:vi.fn(),executeAttempt:vi.fn(),finishAttempt:vi.fn()}}))
const book={id:11,ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin'}
const doc={id:12,order_no:'合成原单',customer_name:'合成客户',status:'completed',items:[{id:5,product_id:2,product_name:'合成商品',quantity:3}]}
const a={attempt_id:'test-reserved',entry:'sale_return',state:'reserved',scope_state:'current',requires_reauthorization:false,review_fingerprint:'test-fingerprint',
  review:{order_id:12,return_date:'2026-06-10',items:[{product_id:2,quantity:1}],has_reason:true,reason:'真实合成退货'}}
const result={...a,state:'committed',receipt:{return_id:41,order_id:12,return_no:'RET-FIXTURE',return_date:'2026-06-10',total_with_tax:'100',move_id:51,
  current:{posting_status:'posted',posting_status_label:'已过账',order_no:doc.order_no}}}
async function page(orderType='sale'){
 const pinia=createPinia();setActivePinia(pinia);const store=useAccountStore();store.bindInstance('fixture');store.setAccounts([book]);store.setCurrentAccount(11)
 const auth=useAuthStore();auth.username='合成用户';auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
 const w=mount(View,{props:{visible:true,orderType,orderId:12},global:{plugins:[pinia],stubs:{FlowGuidance:true,RouterLink:{template:'<span><slot/></span>'},
  'el-dialog':{template:'<div><slot/><slot name="footer"/></div>'},'el-alert':{props:['title'],template:'<p>{{title}}</p>'},'el-table':true,'el-table-column':true,'el-form':true,
  'el-form-item':true,'el-input':true,'el-input-number':true,'el-date-picker':true,'el-button':true,'el-empty':true}}})
 await flushPromises();return {w,store}
}
beforeEach(()=>{localStorage.clear();vi.resetAllMocks();orders.getSale.mockResolvedValue(doc);attempts.readAttempt.mockResolvedValue({attempt:null});commonApi.getEnums.mockResolvedValue({values:{invoice_link_order_types:['sale_order','purchase_order','expense','fixed_asset'],invoice_review_status:['not_required','pending','confirmed']},labels:{}})})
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
 it.each(['membership_changed','membership_unverified'])('%s：旧退货不执行，只经本次确认放弃未记原次',async(scope_state)=>{
  const stale={...a,scope_state,requires_reauthorization:true,can_discard_not_recorded:true,review_fingerprint:'current-review'}
  attempts.readAttempt.mockResolvedValueOnce({attempt:stale})
  const {w}=await page();const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  try{
   expect(w.vm.unknown).toBe(false)
   await w.vm.retry();await w.vm.prepare()
   expect(attempts.executeAttempt).not.toHaveBeenCalled();expect(attempts.prepareAttempt).not.toHaveBeenCalled()
   attempts.finishAttempt.mockResolvedValue({resolved:true})
   await w.vm.finish('discard_not_recorded')
   expect(attempts.finishAttempt).toHaveBeenCalledWith('sale_return',a.attempt_id,'discard_not_recorded',
     expect.objectContaining({_boundLedgerGrant:'workspace_admin'}),
     {reconfirm_original:true,review_fingerprint:'current-review'})
   expect(attempts.executeAttempt).not.toHaveBeenCalled()
  }finally{confirm.mockRestore();w.unmount()}
 })

 const actualRed={id:801,invoice_no:'真实合成红票',is_red_invoice:true,change_type:'return',
   booked_date:null,review_status:'confirmed',related_original_invoice_id:800}
 const actualBlue={id:800,is_red_invoice:false,related_order_type:'sale_order',related_order_id:12}
 async function setupRed(w){
   w.vm.date='2026-06-20';w.vm.reason='真实合成退货';w.vm.itemGroups[0].selected=1
   w.vm.redId=actualRed.id;await flushPromises()
   expect(w.vm.canSubmit).toBe(false)
 }
 it('权威sale_order原单和正确未入账红票可进入同一真实退货意图',async()=>{
   invoices.getInvoice.mockResolvedValueOnce(actualRed).mockResolvedValueOnce(actualBlue)
   const {w}=await page();const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
   try{
     await setupRed(w);await w.vm.readRed()
     expect(w.vm.redVerified).toEqual(actualRed);expect(w.vm.canSubmit).toBe(true)
     expect(invoices.getInvoice.mock.calls.map(([id])=>id)).toEqual([801,800])
     for(const [,scope] of invoices.getInvoice.mock.calls)expect(scope._boundLedgerUid).toBe(book.ledger_uid)
     attempts.prepareAttempt.mockResolvedValue({created:false,attempt:a})
     attempts.readAttempt.mockResolvedValue({attempt:a})
     await w.vm.prepare()
     expect(attempts.prepareAttempt).toHaveBeenCalledWith('sale_return',expect.objectContaining({
       order_id:12,return_date:'2026-06-20',red_invoice_id:801,items:[{product_id:2,quantity:1}],
     }),expect.objectContaining({_boundLedgerUid:book.ledger_uid}))
     expect(attempts.executeAttempt).not.toHaveBeenCalled()
   }finally{confirm.mockRestore();w.unmount()}
 })
 it.each([
   ['明确历史null',null,['not_required','pending','confirmed'],true],
   ['正常未需复核','not_required',['not_required','pending','confirmed'],true],
   ['待复核','pending',['not_required','pending','confirmed'],false],
   ['缺复核字段',undefined,['not_required','pending','confirmed'],false],
   ['实际未下发已确认','confirmed',['not_required','pending'],false],
   ['未来新状态','on_hold',['not_required','pending','confirmed','on_hold'],false],
 ])('%s按真实词汇与可退货状态核定，不自行补默认值',async(_label,status,values,allowed)=>{
   commonApi.getEnums.mockResolvedValue({values:{invoice_link_order_types:['sale_order'],invoice_review_status:values},labels:{}})
   invoices.getInvoice.mockResolvedValueOnce({...actualRed,review_status:status}).mockResolvedValueOnce(actualBlue)
   const {w}=await page()
   try{
     await setupRed(w);await w.vm.readRed()
     expect(w.vm.canSubmit).toBe(allowed)
     expect(w.vm.redVerified?.id??null).toBe(allowed?actualRed.id:null)
     expect(invoices.getInvoice.mock.calls.map(([id])=>id)).toEqual(allowed?[801,800]:[801])
     expect(attempts.prepareAttempt).not.toHaveBeenCalled()
     expect(attempts.executeAttempt).not.toHaveBeenCalled()
   }finally{w.unmount()}
 })
 it('复核域缺失时不能读成有效红票，真实重新下发后可恢复同一原件',async()=>{
   commonApi.getEnums.mockResolvedValue({values:{invoice_link_order_types:['sale_order']},labels:{}})
   const {w}=await page()
   try{
     await setupRed(w);await w.vm.readRed()
     expect(w.vm.redVerified).toBeNull()
     expect(invoices.getInvoice).not.toHaveBeenCalled()
     expect(w.vm.canSubmit).toBe(false)
     commonApi.getEnums.mockResolvedValue({values:{invoice_link_order_types:['sale_order'],invoice_review_status:['not_required','pending','confirmed']},labels:{}})
     invoices.getInvoice.mockResolvedValueOnce(actualRed).mockResolvedValueOnce(actualBlue)
     await w.vm.readRed()
     expect(w.vm.redVerified).toEqual(actualRed)
     expect(w.vm.canSubmit).toBe(true)
     expect(attempts.prepareAttempt).not.toHaveBeenCalled()
   }finally{w.unmount()}
 })
 it.each(['wrong-order','legacy-kind','foreign-ledger','missing-enum'])('%s不能成为原次可提交红票',async(kind)=>{
   if(kind==='missing-enum'){
     commonApi.getEnums.mockResolvedValue({values:{invoice_link_order_types:['purchase_order','expense']},labels:{}})
   }else{
     invoices.getInvoice.mockResolvedValueOnce(actualRed)
     if(kind==='wrong-order')invoices.getInvoice.mockResolvedValueOnce({...actualBlue,related_order_id:13})
     if(kind==='legacy-kind')invoices.getInvoice.mockResolvedValueOnce({...actualBlue,related_order_type:'sale'})
     if(kind==='foreign-ledger')invoices.getInvoice.mockRejectedValueOnce({response:{status:404,data:{error:{code:'INVOICE_NOT_FOUND',message:'发票不存在'}}}})
   }
   const {w}=await page()
   try{
     await setupRed(w);await w.vm.readRed()
     expect(w.vm.redVerified).toBeNull();expect(w.vm.canSubmit).toBe(false)
     expect(w.vm.error).toBeTruthy()
     await w.vm.prepare()
     expect(attempts.prepareAttempt).not.toHaveBeenCalled()
     expect(attempts.executeAttempt).not.toHaveBeenCalled()
     if(kind==='missing-enum')expect(invoices.getInvoice).not.toHaveBeenCalled()
   }finally{w.unmount()}
 })

})


describe('人工核对的两条真实原单详情响应',()=>{
 it.each(['sale','purchase'])('%s：只读实际所选分支的真实原单与明细',async(kind)=>{
  const original={...doc,supplier_name:'合成供应商',business_date:'2026-06-10T00:00:00'}
  const requested=kind==='sale'?orders.getSale:orders.getPurchase
  const other=kind==='sale'?orders.getPurchase:orders.getSale
  requested.mockResolvedValueOnce(original)
  const {w}=await page(kind)
  try{
   expect(requested).toHaveBeenCalledWith(12,expect.objectContaining({_boundLedgerUid:book.ledger_uid}))
   expect(other).not.toHaveBeenCalled()
   expect(w.vm.ready).toBe(true)
   expect(w.text()).toContain(original.order_no)
   expect(w.text()).toContain(kind==='sale'?original.customer_name:original.supplier_name)
   expect(w.text()).toContain('2026-06-10')
   expect(w.vm.itemGroups).toEqual([{product_id:2,name:'合成商品',quantities:[3],selected:null}])
   expect(attempts.prepareAttempt).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
 it.each([
  ['sale',{...doc,id:999}],['purchase',{...doc,id:999}],
  ['sale',{...doc,items:undefined}],['purchase',{...doc,items:undefined}],
  ['sale',{...doc,items:[{...doc.items[0],quantity:undefined}]}],
  ['purchase',{...doc,items:[{...doc.items[0],product_id:undefined}]}],
 ])('%s：错原单/缺真实明细字段不能形成退货事实',async(kind,mutant)=>{
  const requested=kind==='sale'?orders.getSale:orders.getPurchase
  requested.mockResolvedValueOnce(mutant)
  const {w}=await page(kind)
  try{
   expect(requested).toHaveBeenCalledTimes(1)
   expect(w.vm.ready).toBe(false)
   expect(w.vm.error).toBeTruthy()
   w.vm.date='2026-06-10';w.vm.reason='核实实际退货'
   expect(w.vm.canSubmit).toBe(false)
   await w.vm.prepare()
   expect(attempts.prepareAttempt).not.toHaveBeenCalled()
   expect(attempts.executeAttempt).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
})

describe('actual return red source status proof',()=>{
 it.each(['booked_date','review_status'])('missing %s must not authorize a red return before same original read',async(key)=>{
   const red={id:801,is_red_invoice:true,change_type:'return',booked_date:null,review_status:'confirmed',related_original_invoice_id:800}
   delete red[key]
   invoices.getInvoice.mockResolvedValueOnce(red).mockResolvedValueOnce({id:800,is_red_invoice:false,related_order_type:'sale_order',related_order_id:12})
   const {w}=await page()
   try{
     w.vm.date='2026-06-20';w.vm.reason='实际合成红票退货';w.vm.itemGroups[0].selected=1
     w.vm.redId=801;await flushPromises()
     await w.vm.readRed()
     expect(w.vm.redVerified).toBeNull();expect(w.vm.canSubmit).toBe(false)
     expect(invoices.getInvoice).toHaveBeenCalledTimes(1)
     await w.vm.prepare()
     expect(attempts.prepareAttempt).not.toHaveBeenCalled()
     expect(attempts.executeAttempt).not.toHaveBeenCalled()
   }finally{w.unmount()}
 })
})
