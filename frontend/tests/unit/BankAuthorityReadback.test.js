import { createLedgerPinia } from '../support/ledger-pinia'

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
vi.mock('../../src/api/bankAccounts', () => ({
  default: {getBankAccounts:vi.fn(),createBankAccount:vi.fn(),updateBankAccount:vi.fn(),deleteBankAccount:vi.fn()}
}))
vi.mock('../../src/api/bankTransactions', ()=>({
  default:{getBankTransactions:vi.fn(),reverseBankTransaction:vi.fn(),recognizeBankTransaction:vi.fn()}
}))
vi.mock('../../src/api/personalAdvances',()=>({default:{createUnallocatedRepayment:vi.fn()}}))
vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn(async()=>({values:{},labels:{}}))}}))
import bankAccountsApi from '../../src/api/bankAccounts'
import bankTxApi from '../../src/api/bankTransactions'
import BankAccounts from '../../src/views/BankAccounts.vue'
const cap = allowed => ({allowed,reason_code:allowed?null:'BANK_TRANSACTION_ALREADY_LINKED',source_ref:null,period:null})
function authority(status, overrides={}, sources=[], voucher=null){
  return {status, source_refs:sources,voucher_id:voucher,original_transaction_id:null,
    reversal_transaction_id:null,repayment_allocation_status:null,actions:Object.fromEntries([
      'recognize_interest','recognize_fee','create_unallocated_repayment','reverse','classify','revoke_classification'
    ].map(key=>[key,cap(Boolean(overrides[key]))]))}
}
const row=(id,source_authority,overrides={})=>({id, transaction_type:'inflow', amount:'200.00', balance_after:'200.00',
  description:'独立测试流水', transaction_date:'2026-08-01T00:00:00', reference_no:'QA-ONLY',
  related_entity_type:null, is_reversed:false, source_authority, ...overrides})
const stubSlots={template:'<div><slot/><slot name="footer"/></div>'}
const stubs={
  FormField:stubSlots,FormGroup:stubSlots,FlowGuidance:stubSlots,'el-dialog':stubSlots,'el-form':stubSlots,
  'el-select':stubSlots,'el-option':stubSlots,'el-input':stubSlots,'el-input-number':stubSlots,
  'el-radio-group':stubSlots,'el-radio':stubSlots,'el-button':{template:'<button><slot/></button>'},
  StatCards:{props:['items'],template:'<div class="balancecards"><span v-for="card in items">{{card.label}}={{card.value}};</span></div>'},
  ActionColumn:{props:['actions'],emits:['click'],template:'<div class="action-spy"><button v-for="a in actions.filter(x=>x.show!==false)" :data-key="a.key" :disabled="a.disabled===true" @click="$emit(\'click\',a.key)">{{a.label}}</button></div>'}
}
async function mountPage(){
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/:p(.*)*',component:BankAccounts}]})
  const w=mount(BankAccounts,{global:{plugins:[createLedgerPinia(),router],stubs,directives:{loading:{}}}})
  await flushPromises()
  return w
}
const listBalance=v=>({total:1,items:[{id:1,bank_name:'独立测试银行',account_number:'FAKE',balance:v}]})
const txPage=(rows,inflow='200.00',outflow='0.00')=>({total:rows.length,items:rows,summary:{inflow_total:inflow,outflow_total:outflow}})
beforeEach(()=>{
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockReset().mockResolvedValue(listBalance('200.00'))
  bankTxApi.getBankTransactions.mockReset()
  bankTxApi.reverseBankTransaction.mockReset().mockResolvedValue({status:'reversed'})
})
describe('T3银行页面按照后端归属并共同刷新当前余额',()=>{
  it('linked_document 即使旧related字段缺失也只能去确实存在的原单，不显示危险按钮',async()=>{
    bankTxApi.getBankTransactions.mockResolvedValue(txPage([
      row(1,authority('linked_document',{},[{entity_type:'receipt',entity_id:9}],22))
    ]))
    const w=await mountPage()
    const actions=w.find('table.tbl').find('.action-spy')
    for(const key of ['reverse','recognize','repayment'])expect(actions.find('[data-key="'+key+'"]').exists()).toBe(false)
    expect(w.text()).toContain('收款单 #9')
    expect(w.text()).toContain('去原单')
  })
  it('冲红成功后账户余额和全量合计一起更新，不留旧200',async()=>{
    bankAccountsApi.getBankAccounts.mockResolvedValueOnce(listBalance('200.00')).mockResolvedValueOnce(listBalance('0.00'))
    bankTxApi.getBankTransactions.mockResolvedValueOnce(txPage([
      row(1,authority('unclaimed',{reverse:true}))
    ])).mockResolvedValueOnce(txPage([row(1,authority('reversed'))],'200.00','200.00'))
    const w=await mountPage()
    expect(w.find('.balancecards').text()).toContain('独立测试银行=200.00')
    await w.find('table.tbl [data-key="reverse"]').trigger('click')
    await flushPromises()
    expect(bankTxApi.reverseBankTransaction).toHaveBeenCalledTimes(1)
    expect(bankAccountsApi.getBankAccounts).toHaveBeenCalledTimes(2)
    expect(w.find('.balancecards').text()).toContain('独立测试银行=0.00')
    expect(w.find('.balancecards').text()).toContain('累计支出=200.00')
    expect(w.find('table.tbl [data-key="reverse"]').exists()).toBe(false)
  })
  it('写成功但账户重读失败：明示待刷新，旧余额不可用；点击重新读取不重复冲红',async()=>{
    bankAccountsApi.getBankAccounts.mockResolvedValueOnce(listBalance('200.00'))
      .mockRejectedValueOnce(new Error('账户取数异常')).mockResolvedValueOnce(listBalance('0.00'))
    bankTxApi.getBankTransactions.mockResolvedValueOnce(txPage([row(1,authority('unclaimed',{reverse:true}))]))
      .mockResolvedValue(txPage([row(1,authority('reversed'))],'200.00','200.00'))
    const w=await mountPage()
    await w.find('table.tbl [data-key="reverse"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('待刷新')
    expect(w.find('.balancecards').exists()?w.find('.balancecards').text():'').not.toContain('独立测试银行=200.00')
    expect(w.find('table.tbl [data-key="reverse"]').exists()).toBe(false)
    await w.find('[data-testid="bank-tx-load-error"] button').trigger('click')
    await flushPromises()
    expect(bankTxApi.reverseBankTransaction).toHaveBeenCalledTimes(1)
    expect(w.find('.balancecards').text()).toContain('独立测试银行=0.00')
  })
})
