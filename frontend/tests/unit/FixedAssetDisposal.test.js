import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest'
import {ElMessage} from 'element-plus'
import {mount,flushPromises} from '@vue/test-utils'
import {setActivePinia} from 'pinia'
import {createRouter,createMemoryHistory} from 'vue-router'
import {nextTick} from 'vue'
import {useAccountStore} from '../../src/stores/account'
import fixed from '../../src/api/fixedAssets'
import banks from '../../src/api/bankAccounts'
import lines from '../../src/api/bankTransactions'
import finance from '../../src/api/finance'
import View from '../../src/components/FixedAssetsTab.vue'
vi.mock('../../src/api/fixedAssets',()=>({default:{getFixedAssets:vi.fn(),createFixedAsset:vi.fn(),updateFixedAsset:vi.fn(),disposeFixedAsset:vi.fn()}}))
vi.mock('../../src/api/bankAccounts',()=>({default:{getBankAccounts:vi.fn()}}))
vi.mock('../../src/api/bankTransactions',()=>({default:{getBankTransactions:vi.fn()}}))
vi.mock('../../src/api/finance',()=>({default:{getJournalMove:vi.fn()}}))
const acct={id:11,ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active'}
const original={id:12,account_id:11,name:'合成设备',asset_code:'FA-FIXTURE',status:'在用',original_value:450}
const bank={id:9,account_id:11,bank_name:'合成银行',account_number:'9000'}
const row={...original,status:'报废'}
const transfer={id:30,account_id:11,bank_account_id:9,related_entity_type:'fixed_asset_disposal',related_entity_id:12,transaction_type:'inflow',amount:'100',transaction_date:'2026-06-10T00:00:00',is_reversed:false,source_authority:{status:'linked_document',source_refs:[{entity_type:'fixed_asset_disposal',entity_id:12}],voucher_id:93}}
async function page(){
 const pinia=createLedgerPinia();setActivePinia(pinia);const store=useAccountStore();setTestAccounts(store, [acct]);store.setCurrentAccount(11)
 const router=createRouter({history:createMemoryHistory(),routes:[{path:'/',component:{template:'<div/>'}}]})
 await router.push('/')
 const w=mount(View,{global:{plugins:[pinia,router],directives:{loading:{}},stubs:{'el-dialog':{template:'<div><slot/><slot name="footer"/></div>'},'el-alert':true,'el-checkbox':true,'el-card':{template:'<div><slot/><slot name="header"/></div>'},'el-table':true,'el-table-column':true,'el-tag':true,'el-empty':true,'el-select':true,'el-option':true,'el-pagination':true,'el-input-number':true,'el-date-picker':true,'el-icon':true,'el-button':true,'el-input':true,'el-form':true,'el-form-item':true,'el-radio-group':true,'el-radio-button':true,'el-tooltip':true,'el-divider':true,'FlowGuidance':true,'FilterBar':true,'AccountingTip':true}}})
 await flushPromises();return{w,store}
}
let succeeded,warned,failed
beforeEach(()=>{
 localStorage.clear();vi.resetAllMocks()
 succeeded=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
 warned=vi.spyOn(ElMessage,'warning').mockImplementation(()=>{})
 failed=vi.spyOn(ElMessage,'error').mockImplementation(()=>{})
 fixed.getFixedAssets.mockImplementation(async params=>params?.status==='报废'?{total:1,items:[row]}:{total:1,items:[original]})
 fixed.disposeFixedAsset.mockResolvedValue({message:'固定资产已处置',asset_id:12,voucher_id:93,bank_transaction_id:30,replayed:false})
 finance.getJournalMove.mockResolvedValue({id:93,source_model:'fixed_asset_disposal',source_id:12,state:'posted',date:'2026-06-10',is_reversal:false})
 banks.getBankAccounts.mockResolvedValue({total:1,items:[bank]})
 lines.getBankTransactions.mockResolvedValue({total:1,items:[transfer]})
})
afterEach(()=>vi.restoreAllMocks())
const without=(value,key)=>Object.fromEntries(Object.entries(value).filter(([field])=>field!==key))
async function submitPositive(w){
 await w.vm.showDispose(original)
 w.vm.disposeForm.disposal_price=100;w.vm.disposeForm.disposal_date='2026-06-10';w.vm.disposeForm.bank_account_id=9
 await nextTick();w.vm.disposeForm.received_confirmed=true;await nextTick();await w.vm.confirmDispose()
}
describe('固定资产处置真实到账',()=>{
 it('正价没有默认银行；日期与银行实际确认完整才提交并读回两套原单',async()=>{
  const {w}=await page();await w.vm.showDispose(original)
  expect(w.vm.disposeForm.disposal_date).toBe('');expect(w.vm.disposeForm.bank_account_id).toBeNull()
  w.vm.disposeForm.disposal_price=100;w.vm.disposeForm.disposal_date='2026-06-10';await nextTick()
  await w.vm.confirmDispose();expect(fixed.disposeFixedAsset).not.toHaveBeenCalled()
  w.vm.disposeForm.bank_account_id=9;await nextTick()
  await w.vm.confirmDispose();expect(fixed.disposeFixedAsset).not.toHaveBeenCalled()
  w.vm.disposeForm.received_confirmed=true;await nextTick();await w.vm.confirmDispose()
  expect(fixed.disposeFixedAsset).toHaveBeenCalledWith(12,100,'2026-06-10',9,expect.objectContaining({_boundLedgerRevision:1}))
  expect(fixed.getFixedAssets).toHaveBeenCalledWith({page:1,page_size:1000,status:'报废'},expect.anything())
  expect(finance.getJournalMove).toHaveBeenCalledWith(93,expect.anything())
  expect(lines.getBankTransactions).toHaveBeenCalledWith(9,{page:1,page_size:1000},expect.anything())
  expect(w.vm.disposeDialogVisible).toBe(false)
  expect(succeeded).toHaveBeenCalledWith('已核实资产处置状态与本次银行流水')
  expect(warned).not.toHaveBeenCalled();w.unmount()
 })
 it('明确零价报废无需银行，不能把bank作为默认值',async()=>{
  banks.getBankAccounts.mockRejectedValue(new Error('无银行'))
  fixed.disposeFixedAsset.mockResolvedValue({message:'固定资产已处置',asset_id:12,voucher_id:93,bank_transaction_id:null,replayed:false})
  const {w}=await page();await w.vm.showDispose(original)
  w.vm.disposeForm.disposal_price=0;w.vm.disposeForm.disposal_date='2026-06-10';await nextTick()
  await w.vm.confirmDispose()
  expect(fixed.disposeFixedAsset).toHaveBeenCalledWith(12,0,'2026-06-10',null,expect.anything())
  expect(lines.getBankTransactions).not.toHaveBeenCalled()
  expect(succeeded).toHaveBeenCalledWith('已核实资产零价报废状态');w.unmount()
 })
 it('取消或同账复启后均拒绝发送旧处置草案',async()=>{
  const {w,store}=await page();await w.vm.showDispose(original)
  w.vm.disposeForm.disposal_price=100;w.vm.disposeForm.disposal_date='2026-06-10';w.vm.disposeForm.bank_account_id=9
  await nextTick();w.vm.disposeForm.received_confirmed=true;await nextTick()
  w.vm.disposeDialogVisible=false;await nextTick();await w.vm.confirmDispose()
  expect(fixed.disposeFixedAsset).not.toHaveBeenCalled()
  await w.vm.showDispose(original)
  w.vm.disposeForm.disposal_price=100;w.vm.disposeForm.disposal_date='2026-06-10';w.vm.disposeForm.bank_account_id=9
  await nextTick();w.vm.disposeForm.received_confirmed=true;await nextTick()
  setTestAccounts(store, [{...acct,lifecycle_revision:3}]);await nextTick();await w.vm.confirmDispose()
  expect(fixed.disposeFixedAsset).not.toHaveBeenCalled()
  w.unmount()
 })
})

describe('处置读取契约：形状/身份漂移不得当真',()=>{
 it.each([
  ...['id','account_id','bank_name','account_number'].map(field=>['缺银行字段 '+field,{items:[without(bank,field)],total:1}]),
  ['异账银行',{items:[{...bank,account_id:99}],total:1}],
  ['重复银行',{items:[bank,bank],total:2}],
  ['空银行尾号',{items:[{...bank,account_number:''}],total:1}],
  ['缺实际信封',{invalid_items:[bank],total:1}],
  ['未完整列表',{items:[bank],total:2}],
 ])('%s 不得提交正价处置',async(_label,response)=>{
  const {w}=await page()
  try{
   banks.getBankAccounts.mockResolvedValue(response)
   await submitPositive(w)
   expect(w.vm.disposeBanksVerified).toBe(false)
   expect(w.vm.disposeBanks).toEqual([])
   expect(w.vm.disposeReady).toBe(false)
   expect(fixed.disposeFixedAsset).not.toHaveBeenCalled()
   expect(succeeded).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
 it.each([
  ...['id','account_id','status'].map(field=>['缺资产字段 '+field,{items:[without(row,field)],total:1}]),
  ['原资产仍在用',{items:[original],total:1}],
  ['异账资产',{items:[{...row,account_id:99}],total:1}],
  ['回读信封错',{not_items:[row],total:1}],
 ])('%s 不得报已核实处置',async(_label,response)=>{
  const {w}=await page()
  try{
   fixed.getFixedAssets.mockImplementation(async params=>params?.status==='报废'?response:{total:1,items:[original]})
   await submitPositive(w)
   expect(fixed.disposeFixedAsset).toHaveBeenCalledTimes(1)
   expect(succeeded).not.toHaveBeenCalled()
   expect(warned.mock.calls.length+failed.mock.calls.length).toBeGreaterThan(0)
  }finally{w.unmount()}
 })
 it.each([
  ...['id','account_id','bank_account_id','related_entity_type','related_entity_id','transaction_type','is_reversed',
   'transaction_date','amount','source_authority'].map(field=>['缺流水字段 '+field,{items:[without(transfer,field)],total:1}]),
  ...['status','source_refs','voucher_id'].map(field=>['缺权威来源字段 '+field,
    {items:[{...transfer,source_authority:without(transfer.source_authority,field)}],total:1}]),
  ['外账流水',{items:[{...transfer,account_id:99}],total:1}],
  ['来源未核',{items:[{...transfer,source_authority:{...transfer.source_authority,status:'unknown'}}],total:1}],
  ['错原业务',{items:[{...transfer,source_authority:{...transfer.source_authority,
     source_refs:[{entity_type:'fixed_asset_disposal',entity_id:88}]}}],total:1}],
  ['错原凭证',{items:[{...transfer,source_authority:{...transfer.source_authority,voucher_id:999}}],total:1}],
  ['错流水编号',{items:[{...transfer,id:999}],total:1}],
  ['错到账金额',{items:[{...transfer,amount:'101'}],total:1}],
  ['重复流水',{items:[transfer,transfer],total:2}],
 ])('%s 不得报到账已核实',async(_label,response)=>{
  const {w}=await page()
  try{
   lines.getBankTransactions.mockResolvedValue(response)
   await submitPositive(w)
   expect(fixed.disposeFixedAsset).toHaveBeenCalledTimes(1)
   expect(succeeded).not.toHaveBeenCalled()
   expect(warned.mock.calls.length+failed.mock.calls.length).toBeGreaterThan(0)
  }finally{w.unmount()}
 })
})
