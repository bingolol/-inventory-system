import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * 银行流水「确认性质并生成凭证」（recognize）的界面消费判据。
 *
 * 三条分开钉：①入口只对「手动录入、未冲红、无来源关联」的流水出现；
 * ②提交只送业务性质与依据说明，金额/日期/账户/方向不由界面拼（取流水真相源）；
 * ③对话框明示「关联已有流水，仅生成凭证」，性质按流水方向预选、可改选，
 *   改错方向由后端拒绝。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn(), createBankAccount: vi.fn(), updateBankAccount: vi.fn(), deleteBankAccount: vi.fn() }
}))
vi.mock('../../src/api/bankTransactions', () => ({
  default: { getBankTransactions: vi.fn(), reverseBankTransaction: vi.fn(), recognizeBankTransaction: vi.fn(async () => ({})) }
}))
vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(async () => ({ items: [] })),
    getPersonalAdvanceTotals: vi.fn(async () => ({
      total_amount: 0, paid_amount: 0, remaining_amount: 0,
      pending_repayment_amount: 0, remaining_after_pending: 0,
    })),
    getUnallocatedRepayments: vi.fn(async () => []),
    createUnallocatedRepayment: vi.fn(async () => ({})),
    reverseUnallocatedRepayment: vi.fn(async () => ({})),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    reversePersonalAdvanceRepayment: vi.fn(),
  }
}))

import bankAccountsApi from '../../src/api/bankAccounts'
import bankTxApi from '../../src/api/bankTransactions'
import BankAccounts from '../../src/views/BankAccounts.vue'

// ActionColumn 的 show 条件必须真解析，否则「入口该不该出现」这条判据恒真
const ActionColumnSpy = {
  props: ['actions'],
  emits: ['click'],
  template: `<div class="action-spy"><button
    v-for="a in actions.filter(x => typeof x.show === 'function' ? x.show() : x.show !== false)"
    :key="a.key" :data-key="a.key" @click="$emit('click', a.key)">{{ a.label }}</button></div>`
}

const stubs = {
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  ActionColumn: ActionColumnSpy,
  StatCards: { template: '<div class="stat-cards-spy" />' },
  'el-card': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-dialog': { template: '<div class="dialog-spy"><slot /><slot name="footer" /></div>' },
  'el-drawer': { template: '<div><slot /></div>' },
  'el-form': { template: '<form><slot /></form>', methods: { validate: () => Promise.resolve(true) } },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-input-number': true,
  'el-radio-group': { template: '<div class="radio-group"><slot /></div>' },
  'el-radio': { template: '<label class="radio"><slot /></label>' },
  'el-button': { template: '<button><slot /></button>' },
  'el-table': { template: '<div class="table-spy"><slot /></div>', props: ['data'] },
  'el-table-column': { template: '<div />', props: ['prop', 'label'] },
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true,
  Plus: true,
}

function mountWith(component) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:c(.*)*', component }] })
  return mount(component, {
    global: { plugins: [createLedgerPinia(), router], stubs, directives: { loading: {} } }
  })
}

const authoritativeFixture = (status, allowed=[]) => ({
  status, source_refs: [], voucher_id:null, original_transaction_id:null,
  reversal_transaction_id:null, repayment_allocation_status:null,
  actions:Object.fromEntries(['recognize_interest','recognize_fee','create_unallocated_repayment','reverse','classify','revoke_classification']
    .map(key=>[key,{allowed:allowed.includes(key),reason_code:allowed.includes(key)?null:'BANK_TRANSACTION_ALREADY_LINKED',source_ref:null,period:null}]))
})
const TX_ROWS = [
  { id: 17, transaction_type: 'outflow', amount: '22.80', balance_after: '27419.38', reference_no: 'REF-A', description: '手动支出', source_authority: authoritativeFixture('unclaimed',['recognize_fee','reverse']), transaction_date: '2026-11-06T00:00:00', related_entity_type: null, related_entity_id: null, is_reversed: false },
  { id: 18, transaction_type: 'inflow', amount: '4.34', balance_after: '27373.72', reference_no: '', description: '手动收入', source_authority: authoritativeFixture('unclaimed',['recognize_interest','reverse']), transaction_date: '2026-09-21T00:00:00', related_entity_type: null, related_entity_id: null, is_reversed: false },
  { id: 19, transaction_type: 'outflow', amount: '50.00', balance_after: '27369.38', reference_no: '', description: '已挂付款单', source_authority: authoritativeFixture('linked_document'), transaction_date: '2026-11-07T00:00:00', related_entity_type: 'payment', related_entity_id: 9, is_reversed: false },
  { id: 20, transaction_type: 'outflow', amount: '150.00', balance_after: '27219.38', reference_no: '', description: '已冲红', source_authority: authoritativeFixture('reversed'), transaction_date: '2026-11-08T00:00:00', related_entity_type: null, related_entity_id: null, is_reversed: true },
]

beforeEach(() => {
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({
    items: [{ id: 1, bank_name: '虚构农行', account_number: '22478401040025143', balance: 27419.38 }]
  })
  bankTxApi.getBankTransactions.mockResolvedValue({
    total: TX_ROWS.length, items: TX_ROWS,
    summary: { inflow_total: '4.34', outflow_total: '222.80' },
  })
})

describe('银行流水页：确认性质入口', () => {
  it('只对手动录入、未冲红、无来源关联的流水出现，已关联/已冲红不出现', async () => {
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const rows = wrapper.find('table.tbl').findAll('.action-spy')
    expect(rows.length).toBe(4)
    expect(rows[0].find('[data-key="recognize"]').exists()).toBe(true)
    expect(rows[1].find('[data-key="recognize"]').exists()).toBe(true)
    expect(rows[2].find('[data-key="recognize"]').exists()).toBe(false)
    expect(rows[3].find('[data-key="recognize"]').exists()).toBe(false)
  })

  it('对话框明示「关联已有流水，仅生成凭证」；支出流水提交只送性质与依据说明', async () => {
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    await wrapper.find('table.tbl').findAll('.action-spy')[0].find('[data-key="recognize"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('关联已有流水，仅生成凭证')
    expect(wrapper.text()).toContain('不可改写')

    await wrapper.find('[data-testid="submit-recognize-voucher"]').trigger('click')
    await flushPromises()
    expect(bankTxApi.recognizeBankTransaction).toHaveBeenCalledTimes(1)
    const [txId, payload] = bankTxApi.recognizeBankTransaction.mock.calls[0]
    expect(txId).toBe(17)
    expect(Object.keys(payload).sort()).toEqual(['basis', 'entry_type', 'note'])
    expect(payload.entry_type).toBe('bank_fee')
    expect(payload).not.toHaveProperty('amount')
    expect(payload).not.toHaveProperty('transaction_date')
    expect(payload).not.toHaveProperty('bank_account_id')
  })

  it('流入流水默认预选利息收入，性质不由界面拼金额日期', async () => {
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    await wrapper.find('table.tbl').findAll('.action-spy')[1].find('[data-key="recognize"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="submit-recognize-voucher"]').trigger('click')
    await flushPromises()
    const [, payload] = bankTxApi.recognizeBankTransaction.mock.calls[0]
    expect(payload.entry_type).toBe('interest_income')
    expect(Object.keys(payload).sort()).toEqual(['basis', 'entry_type', 'note'])
  })
})
