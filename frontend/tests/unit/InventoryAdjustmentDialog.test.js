import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {ElMessage,ElMessageBox} from 'element-plus'
import {fixtureLedger} from './ledgerScopeFixture'
import attempts from '../../src/api/businessAttempts'
import products from '../../src/api/products'
import commonApi from '../../src/api/common'
import InventoryAdjustmentDialog from '../../src/components/InventoryAdjustmentDialog.vue'

vi.mock('../../src/api/businessAttempts',()=>({default:{readAttempt:vi.fn(),prepareAttempt:vi.fn(),executeAttempt:vi.fn(),finishAttempt:vi.fn()}}))
vi.mock('../../src/api/products',()=>({default:{readAdjustment:vi.fn(),approveAdjustment:vi.fn(),reverseAdjustment:vi.fn()}}))
vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn()}}))

const original={adjustment_id:31,stock_move_id:41,product_id:11,adjust_date:'2026-06-16',delta:'-1',direction:'loss',
 amount:'60.00',target_quantity:'3',transition_voucher_id:51,approval_voucher_id:null,approval_date:null,original_facts_available:true}
const current={quantity:'3',total_value:'180.00',average_cost:'60.00',reversed:false,posting_status:'posted',
 approval_voucher_id:null,approval_date:null}
const actual=()=>({found:true,original_receipt:{...original},current:{...current}})
const row={product_id:original.product_id,product_name:'合成商品',quantity:3}
const committed=()=>({entry:'inventory_adjust',attempt_id:'synthetic-adjustment-31',scope_state:'current',state:'committed',
 requires_reauthorization:false,receipt:{original_receipt:{...original},current:{...current}},original_facts_available:true})
async function page(){
 const {pinia,store}=fixtureLedger()
 const wrapper=mount(InventoryAdjustmentDialog,{props:{visible:true,row},global:{plugins:[pinia],stubs:{
  FlowGuidance:true,RouterLink:{template:'<span><slot/></span>'},
  'el-dialog':{template:'<div><slot/><slot name="footer"/></div>'},'el-alert':{props:['title'],template:'<p>{{title}}</p>'},
  'el-form':true,'el-form-item':true,'el-input':true,'el-input-number':true,'el-date-picker':true,
  'el-select':true,'el-option':true,'el-button':true,'el-empty':true,'el-divider':true,
 }}})
 await flushPromises()
 return {wrapper,store}
}
beforeEach(()=>{
 localStorage.clear();vi.resetAllMocks()
 attempts.readAttempt.mockResolvedValue({attempt:null})
 commonApi.getEnums.mockResolvedValue({values:{inventory_dispositions_by_direction:{gain:['gain'],loss:['management','compensation','abnormal']},gain_account_codes:['6601','6301']},labels:{}})
 products.readAdjustment.mockImplementation(()=>Promise.resolve(actual()))
})
const noWrites=()=>{
 expect(products.approveAdjustment).not.toHaveBeenCalled()
 expect(products.reverseAdjustment).not.toHaveBeenCalled()
 expect(attempts.finishAttempt).not.toHaveBeenCalled()
 expect(attempts.prepareAttempt).not.toHaveBeenCalled()
 expect(attempts.executeAttempt).not.toHaveBeenCalled()
}

describe('盘点原单及当前物理凭证事实',()=>{
 it.each(['missing-date','missing-amount','missing-posting','bad-approval-id','wrong-product','wrong-adjustment'])(
  '%s 不得发布为已核原单或开放审批、冲回',async kind=>{
   const detail=actual()
   if(kind==='missing-date')delete detail.original_receipt.adjust_date
   if(kind==='missing-amount')delete detail.original_receipt.amount
   if(kind==='missing-posting')delete detail.current.posting_status
   if(kind==='bad-approval-id')detail.current.approval_voucher_id='51'
   if(kind==='wrong-product')detail.original_receipt.product_id=12
   if(kind==='wrong-adjustment')detail.original_receipt.adjustment_id=32
   products.readAdjustment.mockResolvedValueOnce(detail)
   const {wrapper:w}=await page()
   try{
    w.vm.lookupId=31;await w.vm.lookup()
    expect(products.readAdjustment).toHaveBeenCalledWith(11,31,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
    expect(w.vm.detail).toBeNull()
    expect(w.vm.error).toBeTruthy()
    w.vm.approveDate='2026-06-16';w.vm.disposition='management';w.vm.reverseReason='合成真实冲回'
    expect(w.vm.canApprove).toBeFalsy();expect(w.vm.canReverse).toBeFalsy()
    await w.vm.approve();await w.vm.reverse();noWrites()
    expect(w.emitted('saved')).toBeUndefined()
   }finally{w.unmount()}
  })
 it('服务器原次已存在但实际凭证链待核：保留原事实只读，拒审批、冲回和清理原次',async()=>{
  attempts.readAttempt.mockResolvedValueOnce({attempt:committed()})
  products.readAdjustment.mockResolvedValueOnce({...actual(),current:{...current,posting_status:'needs_review'}})
  const {wrapper:w}=await page()
  try{
   expect(w.vm.detail.original_receipt).toEqual(original)
   expect(w.vm.detail.current.posting_status).toBe('needs_review')
   expect(w.text()).toContain('原盘点库存及凭证链待核')
   expect(w.vm.unknown).toBe(true)
   w.vm.approveDate='2026-06-16';w.vm.disposition='management';w.vm.reverseReason='合成真实冲回'
   expect(w.vm.canApprove).toBeFalsy();expect(w.vm.canReverse).toBeFalsy()
   await w.vm.approve();await w.vm.reverse();await w.vm.finish('acknowledge_recorded')
   noWrites();expect(w.emitted('saved')).toBeUndefined()
  }finally{w.unmount()}
 })
 it('完整真实原单可明确审批及冲回，逐次以实际GET原凭证和当前状态确认',async()=>{
  const {wrapper:w}=await page()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
  try{
   w.vm.lookupId=31;await w.vm.lookup()
   expect(w.vm.detail.original_receipt).toEqual(original)
   w.vm.approveDate='2026-06-16';w.vm.disposition='management'
   expect(w.vm.canApprove).toBe(true)
   products.approveAdjustment.mockResolvedValue({move_id:52})
   products.readAdjustment.mockResolvedValueOnce({...actual(),current:{...current,approval_voucher_id:52,approval_date:'2026-06-16'}})
   await w.vm.approve()
   expect(products.approveAdjustment).toHaveBeenCalledWith(11,{adj_id:31,disposition:'management',approve_date:'2026-06-16'},expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
   expect(w.vm.detail.current.approval_voucher_id).toBe(52)
   expect(w.vm.detail.original_receipt).toEqual(original)
   w.vm.reverseReason='明确合成实际原单冲回'
   expect(w.vm.canReverse).toBe(true)
   products.reverseAdjustment.mockResolvedValue({success:true})
   products.readAdjustment.mockResolvedValueOnce({...actual(),current:{...current,quantity:'4',total_value:'240.00',posting_status:'reversed',reversed:true}})
   await w.vm.reverse()
   expect(products.reverseAdjustment).toHaveBeenCalledWith(11,31,'明确合成实际原单冲回',expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
   expect(w.vm.detail.current.posting_status).toBe('reversed')
   expect(w.vm.detail.original_receipt).toEqual(original)
   expect(w.vm.canReverse).toBeFalsy()
   expect(w.emitted('saved')).toHaveLength(2)
   expect(success).toHaveBeenCalledTimes(2)
  }finally{confirm.mockRestore();success.mockRestore();w.unmount()}
 })
 it('依法保留历史未知实盘总量null，不把它补成0或伪称新原次',async()=>{
  products.readAdjustment.mockResolvedValueOnce({...actual(),original_receipt:{...original,target_quantity:null,original_facts_available:false}})
  const {wrapper:w}=await page()
  try{
   w.vm.lookupId=31;await w.vm.lookup()
   expect(w.vm.detail.original_receipt.target_quantity).toBeNull()
   expect(w.text()).toContain('原目标数 待核')
   noWrites()
  }finally{w.unmount()}
 })
 it('读盘点期间切账，旧实数和原凭证不得回填至新账',async()=>{
  let resolve
  products.readAdjustment.mockReturnValueOnce(new Promise(r=>{resolve=r}))
  const {wrapper:w,store}=await page()
  try{
   w.vm.lookupId=31;const reading=w.vm.lookup()
   store.setCurrentAccount(22)
   resolve(actual());await reading
   expect(w.vm.detail).toBeNull()
   expect(w.vm.canApprove).toBeFalsy()
   expect(w.vm.canReverse).toBeFalsy()
   noWrites()
  }finally{w.unmount()}
 })
})
