import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import BankReconcile from '../../src/views/BankReconcile.vue'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'

vi.mock('../../src/api/bankReconcile', () => ({
  default: { getReconciliation: vi.fn(), getBankStatement:vi.fn(), reconcileBank: vi.fn() },
}))
vi.mock('../../src/api/bankAccounts', () => ({default:{getBankAccounts:vi.fn()}}))
vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import bankApi from '../../src/api/bankReconcile'
import bankAccountsApi from '../../src/api/bankAccounts'
import commonApi from '../../src/api/common'

let page
const bank1={id:1,bank_name:'合成银行甲',account_number:'0001',balance:0}
const bank2={id:2,bank_name:'合成银行乙',account_number:'0002',balance:0}
const statement=(id,bank)=>({id,bank_account_id:bank,period_start:'2026-03-01',period_end:'2026-03-31',
  opening_balance:0,closing_balance:id,basis_source_detail:'已核过的测试原件 #' + id,basis_confirmed:true})
const evidence=(bank,ids,overrides={})=>({exists:false,bank_account_id:bank,statement_imported:ids.length>0,
  statement_ids:ids,eligible_statement_ids:ids,statement_candidates:ids.map(statement_id=>({statement_id,eligible:true})),
  statement_id:null,legacy_pending:false,book_balance_scope:'bank_account',
  can_reconcile:ids.length>0,can_confirm:false,can_generate:false,requires_statement_selection:ids.length>1,
  ...overrides,
})

beforeEach(() => {
  localStorage.clear()
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockReset().mockResolvedValue({items:[bank1]})
  bankApi.getBankStatement.mockReset().mockImplementation(async id=>statement(id,1))
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
})

afterEach(() => page?.unmount())

async function open(getResponse) {
  bankApi.getReconciliation.mockImplementation(getResponse)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/bank', component: BankReconcile }],
  })
  const pinia=createPinia()
  setActivePinia(pinia)
  const store=useAccountStore()
  store.instanceId='synthetic-instance'
  store.setAccounts([{id:1,ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1}])
  store.setCurrentAccount('1')
  useAuthStore().username='synthetic-admin'
  await router.push('/bank?period=2026-03')
  await router.isReady()
  page = mount(BankReconcile, { global: { plugins: [pinia, router, ElementPlus] } })
  await flushPromises()
  return router
}

function runButton() {
  return page.findAll('button').find(button => button.text() === '执行对账')
}

it('separates an imported statement from a generated and confirmed reconciliation', async () => {
  const responses = {
    '2026-03': evidence(1,[6]),
    '2026-04': evidence(1,[7],{ exists:true, id:7, statement_id:7, items:[], status:'confirmed',
      can_reconcile:false, book_balance:2, statement_balance:3, adjusted_book:2, adjusted_statement:3 }),
  }
  const router = await open(async period => responses[period])
  expect(page.text()).toContain('已导入')
  expect(page.text()).not.toContain('调节表摘要')
  expect(runButton().element.disabled).toBe(false)

  await router.push('/bank?period=2026-04')
  await flushPromises()
  expect(page.text()).toContain('调节表摘要')
  expect(page.text()).toContain('所选银行账户账载余额')
  expect(runButton().element.disabled).toBe(true)
  expect(bankApi.reconcileBank).not.toHaveBeenCalled()
})

it('shows unimported only on a successful empty response, not a read failure', async () => {
  const router = await open(async period => {
    if (period === '2026-04') throw new Error('test request failed')
    return evidence(1,[])
  })
  expect(page.text()).toContain('未导入')
  expect(page.find('[data-testid="reconcile-load-error"]').exists()).toBe(false)
  await router.push('/bank?period=2026-04')
  await flushPromises()
  expect(page.text()).not.toContain('未导入')
  expect(page.find('[data-testid="reconcile-load-error"]').exists()).toBe(true)
  expect(runButton().element.disabled).toBe(true)
})

it('two banks and two eligible originals require explicit choices, post binds exact identifiers',async()=>{
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:[bank1,bank2]})
  bankApi.getBankStatement.mockImplementation(async id=>statement(id,2))
  await open(async(_period,bank,selected)=>evidence(bank,[102,103],{can_reconcile:Boolean(selected)}))
  expect(bankApi.getReconciliation).not.toHaveBeenCalled()
  expect(runButton().element.disabled).toBe(true)
  page.vm.$.setupState.selectedBankId=2
  await flushPromises()
  expect(page.find('[data-testid="reconcile-choose-statement"]').exists()).toBe(true)
  expect(page.text()).toContain('已核过的测试原件 #102')
  expect(page.text()).toContain('已核过的测试原件 #103')
  expect(runButton().element.disabled).toBe(true)
  page.vm.$.setupState.selectedStatementId=103
  await flushPromises()
  expect(runButton().element.disabled).toBe(false)
  bankApi.reconcileBank.mockResolvedValueOnce({id:77})
  await runButton().trigger('click')
  await flushPromises()
  expect(bankApi.reconcileBank).toHaveBeenCalledTimes(1)
  expect(bankApi.reconcileBank.mock.calls[0].slice(0,3)).toEqual(['2026-03',2,103])
  expect(bankApi.getReconciliation.mock.calls.at(-1).slice(0,3)).toEqual(['2026-03',2,103])
})

it('legacy total or absent backend capability remains read-only, never guesses the first statement',async()=>{
  await open(async()=>({exists:true,bank_account_id:1,statement_ids:[100],statement_imported:true,
    id:9,book_balance_scope:'ledger_bank_deposits',book_balance:300,statement_balance:100,status:'draft'}))
  expect(page.text()).toContain('已核过的测试原件 #100')
  expect(page.find('[data-testid="reconcile-authority-pending"]').exists()).toBe(true)
  expect(runButton().element.disabled).toBe(true)
  expect(page.text()).not.toContain('¥300.00')
})

it('successful write with failed GET leaves only pending read, manual reread cannot post again',async()=>{
  let committed=false,fail=false
  await open(async(_period,_bank,selected)=>{
    if(fail)throw new Error('真实读反馈待刷新')
    return committed ? evidence(1,[7],{exists:true,id:55,statement_id:7,items:[],status:'draft',
      book_balance:7,statement_balance:7,adjusted_book:7,adjusted_statement:7,balanced:true}) : evidence(1,[7])
  })
  bankApi.reconcileBank.mockImplementationOnce(async()=>{committed=true;fail=true;return {id:55}})
  await runButton().trigger('click')
  await flushPromises()
  expect(bankApi.reconcileBank).toHaveBeenCalledTimes(1)
  expect(page.find('[data-testid="reconcile-load-error"]').exists()).toBe(true)
  expect(page.text()).not.toContain('调节表摘要')
  expect(runButton().element.disabled).toBe(true)
  fail=false
  await page.find('[data-testid="reconcile-load-error"] button').trigger('click')
  await flushPromises()
  expect(page.text()).toContain('调节表摘要')
  expect(page.text()).toContain('已保留原件 #7')
  expect(bankApi.reconcileBank).toHaveBeenCalledTimes(1)
})
