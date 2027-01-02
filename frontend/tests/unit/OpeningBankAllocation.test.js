import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import {beforeEach,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {setActivePinia} from 'pinia'
import {createRouter,createMemoryHistory} from 'vue-router'
import ElementPlus,{ElMessageBox,ElMessage} from 'element-plus'
import OpeningBalanceTab from '../../src/components/OpeningBalanceTab.vue'
import {bankAllocationReview} from '../../src/utils/openingBankAllocation'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
vi.mock('../../src/api/finance',()=>({default:{
  getOpeningBalances:vi.fn(),getOpeningBalanceById:vi.fn(),createOpeningBalance:vi.fn(),
  previewOpeningCorrection:vi.fn(),bindOpeningBankAllocations:vi.fn(),
}}))
vi.mock('../../src/api/bankAccounts',()=>({default:{getBankAccounts:vi.fn()}}))
import financeApi from '../../src/api/finance'
import bankAccountsApi from '../../src/api/bankAccounts'
const banks=[{id:8,account_id:5,bank_name:'甲银行',account_number:'0008'},{id:9,account_id:5,bank_name:'乙银行',account_number:'0009'}]
const base={id:35,account_id:5,bank_allocation_evidence_status:'known',date:'2026-01-01',bank_balance:'300.00',paid_in_capital:'300.00',
  cash_balance:0,accounts_receivable:0,inventory_value:0,fixed_assets_original:0,accumulated_depreciation:0,
  intangible_assets_original:0,accumulated_amortization:0,accounts_payable:0,tax_payable:0,long_term_borrowings:0,retained_earnings:0,
  journal_move_id:100,bank_allocation_status:'pending',bank_items:[],can_bind:true}
const allocations=[{bank_account_id:8,amount:100},{bank_account_id:9,amount:200}]
const bound={...base,bank_allocation_status:'allocated',can_bind:false,bank_items:[
  {allocation_id:1,bank_account_id:8,amount:'100.00'},{allocation_id:2,bank_account_id:9,amount:'200.00'}
]}
beforeEach(()=>{
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:banks})
  financeApi.getOpeningBalances.mockResolvedValue([base])
  financeApi.getOpeningBalanceById.mockResolvedValue(bound)
})
async function open(){
  const pinia=createLedgerPinia();setActivePinia(pinia)
  const account=useAccountStore();account.instanceId='isolated-real';setTestAccounts(account, [{id:5,ledger_uid:'c'.repeat(32),lifecycle_state:'active',lifecycle_revision:1}]);account.setCurrentAccount('5')
  useAuthStore().username='synthetic-admin'
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/:p(.*)*',component:{template:'<div/>'}}]})
  await router.push('/')
  const w=mount(OpeningBalanceTab,{global:{plugins:[pinia,router,ElementPlus]}})
  await flushPromises()
  return w
}
it('分钱精确：真实两户、禁止重复或猜首户、无银行允许用户确认只保存总额',()=>{
  const options={readReady:true,allowPending:true}
  expect(bankAllocationReview('0.30',[{bank_account_id:8,amount:'0.10'},{bank_account_id:9,amount:'0.20'}],banks,options).payload)
    .toEqual([{bank_account_id:8,amount:'0.10'},{bank_account_id:9,amount:'0.20'}])
  for(const bad of [[{bank_account_id:8,amount:100},{bank_account_id:8,amount:200}],
    [{bank_account_id:10,amount:300}],[{bank_account_id:8,amount:299.99}],[]]){
    expect(bankAllocationReview(300,bad,banks,options).valid).toBe(false)
  }
  expect(bankAllocationReview(300,[],[],options).valid).toBe(false)
  expect(bankAllocationReview(300,[],[],{...options,pendingConfirmed:true}).valid).toBe(true)
  expect(bankAllocationReview(300,[],[],{...options,pendingConfirmed:true,readReady:false}).valid).toBe(false)
})
it('真实授权pending才有明确分户入口，确认只请求bind一次，GET仍为同原凭证和两户金额',async()=>{
  const w=await open()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  const success=vi.spyOn(ElMessage,'success')
  await w.get('[data-testid="opening-bind-banks"]').trigger('click')
  await flushPromises()
  w.vm.$.setupState.bindBankItems=allocations
  await flushPromises()
  financeApi.bindOpeningBankAllocations.mockImplementationOnce(async()=>{
    financeApi.getOpeningBalances.mockResolvedValue([bound])
    return {opening_id:35,opening_reversed:false,idempotent_replay:false,bank_allocation_status:'allocated',bank_items:bound.bank_items}
  })
  await w.get('[data-testid="opening-bind-confirm"]').trigger('click')
  await flushPromises()
  expect(bankAccountsApi.getBankAccounts).toHaveBeenCalledWith(expect.objectContaining({_boundAccountId:'5',_boundLedgerUid:'c'.repeat(32)}))
  expect(confirm).toHaveBeenCalledTimes(1)
  expect(financeApi.bindOpeningBankAllocations).toHaveBeenCalledTimes(1)
  expect(financeApi.bindOpeningBankAllocations.mock.calls[0].slice(0,2)).toEqual([35,{bank_items:[{bank_account_id:8,amount:'100.00'},{bank_account_id:9,amount:'200.00'}]}])
  expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
  expect(financeApi.getOpeningBalanceById.mock.calls[0][0]).toBe(35)
  expect(w.text()).toContain('已明确分户')
  expect(w.find('[data-testid="opening-bind-banks"]').exists()).toBe(false)
  expect(w.vm.$.setupState.openingNeedsReview).toBe(false)
  expect(success).toHaveBeenCalledWith('已明确分户，原期初仍只生效一次')
  success.mockRestore();confirm.mockRestore();w.unmount()
})
it('历史未知和后端拒绝绑定不再提供写按钮；已明确分户也不能再绑',async()=>{
  financeApi.getOpeningBalances.mockResolvedValue([
    {...base,bank_allocation_evidence_status:'unknown',bank_allocation_status:null,can_bind:false},
    {...base,id:36,can_bind:false,bind_reason_code:'PERIOD_CLOSED'},
    {...bound,id:37},
  ])
  const w=await open()
  expect(w.text()).toContain('历史分户待核')
  expect(w.text()).toContain('已明确分户')
  expect(w.findAll('[data-testid="opening-bind-banks"]')).toHaveLength(0)
  expect(financeApi.bindOpeningBankAllocations).not.toHaveBeenCalled()
  w.unmount()
})

async function submitBinding(w,history,detail,receipt=null){
  financeApi.bindOpeningBankAllocations.mockImplementationOnce(async()=>{
    financeApi.getOpeningBalances.mockResolvedValue(history)
    return receipt ?? {opening_id:35,opening_reversed:false,idempotent_replay:false,bank_allocation_status:'allocated',bank_items:bound.bank_items}
  })
  financeApi.getOpeningBalanceById.mockImplementationOnce(()=>detail)
  await w.get('[data-testid="opening-bind-banks"]').trigger('click')
  await flushPromises()
  w.vm.$.setupState.bindBankItems=allocations
  await flushPromises()
  await w.get('[data-testid="opening-bind-confirm"]').trigger('click')
  await flushPromises()
}
it.each([
  ['明细券错',bound,{...bound,journal_move_id:101}],
  ['历史券错',{...bound,journal_move_id:101},bound],
  ['历史及明细同一错误券',{...bound,journal_move_id:101},{...bound,journal_move_id:101}],
  ['明细原券缺失',bound,{...bound,journal_move_id:null}],
])('已提交分户但%s：不得显示原期初仅生效一次，必须待核',async(_name,history,detail)=>{
  const w=await open()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  const success=vi.spyOn(ElMessage,'success')
  try{
    await submitBinding(w,[history],detail)
    expect(financeApi.bindOpeningBankAllocations).toHaveBeenCalledTimes(1)
    expect(financeApi.getOpeningBalanceById).toHaveBeenCalledTimes(1)
    expect(w.vm.$.setupState.openingNeedsReview).toBe(true)
    expect(w.find('[data-testid="opening-result-pending"]').exists()).toBe(true)
    expect(success).not.toHaveBeenCalledWith('已明确分户，原期初仍只生效一次')
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
  }finally{success.mockRestore();confirm.mockRestore();w.unmount()}
})
it('分户读回切账后旧异券结果不得污染当前账',async()=>{
  const w=await open()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  const success=vi.spyOn(ElMessage,'success')
  let resolveDetail
  const detail=new Promise(resolve=>{resolveDetail=resolve})
  try{
    await submitBinding(w,[bound],detail)
    expect(financeApi.getOpeningBalanceById).toHaveBeenCalledTimes(1)
    const account=useAccountStore()
    setTestAccounts(account,[
      {id:5,ledger_uid:'c'.repeat(32)},{id:6,ledger_uid:'d'.repeat(32)},
    ])
    financeApi.getOpeningBalances.mockResolvedValue([{...base,id:36,account_id:6,journal_move_id:200}])
    bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{...banks[0],account_id:6}]})
    account.setCurrentAccount('6')
    await flushPromises()
    resolveDetail({...bound,journal_move_id:999})
    await flushPromises()
    expect(w.vm.$.setupState.openingNeedsReview).toBe(false)
    expect(w.find('[data-testid="opening-result-pending"]').exists()).toBe(false)
    expect(success).not.toHaveBeenCalledWith('已明确分户，原期初仍只生效一次')
    expect(w.vm.$.setupState.historyList[0].journal_move_id).toBe(200)
    expect(financeApi.bindOpeningBankAllocations).toHaveBeenCalledTimes(1)
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
  }finally{success.mockRestore();confirm.mockRestore();w.unmount()}
})

it('待分户原券ID缺失，即使历史can_bind为真也不提交',async()=>{
  financeApi.getOpeningBalances.mockResolvedValue([{...base,journal_move_id:null}])
  const w=await open()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  try{
    await w.get('[data-testid="opening-bind-banks"]').trigger('click')
    await flushPromises()
    w.vm.$.setupState.bindBankItems=allocations
    await flushPromises()
    expect(w.get('[data-testid="opening-bind-confirm"]').attributes('disabled')).toBeDefined()
    await w.get('[data-testid="opening-bind-confirm"]').trigger('click')
    expect(confirm).not.toHaveBeenCalled()
    expect(financeApi.bindOpeningBankAllocations).not.toHaveBeenCalled()
  }finally{confirm.mockRestore();w.unmount()}
})

it.each([
  ['读回同异账',{...bound,account_id:6},null],
  ['读回原其他金额改变',{...bound,accounts_receivable:1},null],
  ['绑定回执已冲红',bound,{opening_id:35,opening_reversed:true,bank_allocation_status:'allocated',bank_items:bound.bank_items,idempotent_replay:false}],
  ['实际回执金额错',bound,{opening_id:35,opening_reversed:false,bank_allocation_status:'allocated',bank_items:[],idempotent_replay:false}],
])('分户回执证据%s应待核，不宣称成功',async(_name,row,receipt)=>{
  const w=await open()
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  const success=vi.spyOn(ElMessage,'success')
  try{
    await submitBinding(w,[row],row,receipt)
    expect(financeApi.bindOpeningBankAllocations).toHaveBeenCalledTimes(1)
    expect(w.vm.$.setupState.openingNeedsReview).toBe(true)
    expect(success).not.toHaveBeenCalledWith('已明确分户，原期初仍只生效一次')
  }finally{success.mockRestore();confirm.mockRestore();w.unmount()}
})
it('银行候选异账，即使列表成功也不得用于本账期初分户',async()=>{
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{id:8,account_id:6,bank_name:'异账银行',account_number:'0008'}]})
  const w=await open()
  try{
    expect(w.vm.$.setupState.bankStatus).toBe('error')
    expect(w.vm.$.setupState.bankAccounts).toEqual([])
    expect(financeApi.bindOpeningBankAllocations).not.toHaveBeenCalled()
  }finally{w.unmount()}
})
