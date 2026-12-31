import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * 待分配偿还凭证的界面消费判据（#304）。
 *
 * 两条分开钉：①入口只对「未关联业务单据的支出流水」出现；②提交只送流水ID与说明，
 * 金额日期不由界面拼；③垫付页的待分配额直接消费后端字段，不在前端重算。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn(), createBankAccount: vi.fn(), updateBankAccount: vi.fn(), deleteBankAccount: vi.fn() }
}))
vi.mock('../../src/api/bankTransactions', () => ({
  default: { getBankTransactions: vi.fn(), reverseBankTransaction: vi.fn() }
}))
vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(async () => ({ items: [], total: 0 })),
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
import advancesApi from '../../src/api/personalAdvances'
import BankAccounts from '../../src/views/BankAccounts.vue'
import PersonalAdvances from '../../src/views/PersonalAdvances.vue'

const StatCardsSpy = {
  props: ['items'],
  template: '<div class="stat-cards-spy"><span v-for="(it, i) in items" :key="i" class="card">{{ it.label }}={{ it.value }}</span></div>'
}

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
  StatCards: StatCardsSpy,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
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
  { id: 17, transaction_type: 'outflow', amount: '10000.00', balance_after: '27419.38', reference_no: '', description: '转给垫付人', source_authority: authoritativeFixture('unclaimed',['create_unallocated_repayment','reverse']), transaction_date: '2026-11-06T00:00:00', related_entity_type: null, related_entity_id: null },
  { id: 18, transaction_type: 'outflow', amount: '50.00', balance_after: '27369.38', reference_no: '', description: '已挂付款单', source_authority: authoritativeFixture('linked_document'), transaction_date: '2026-11-07T00:00:00', related_entity_type: 'payment', related_entity_id: 9 },
  { id: 19, transaction_type: 'inflow', amount: '4.34', balance_after: '27373.72', reference_no: '', description: '利息', source_authority: authoritativeFixture('unclaimed',['recognize_interest','reverse']), transaction_date: '2026-09-21T00:00:00', related_entity_type: null, related_entity_id: null },
]

beforeEach(() => {
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({
    items: [{ id: 1, bank_name: '虚构农行', account_number: '22478401040025143', balance: 27419.38 }]
  })
  bankTxApi.getBankTransactions.mockResolvedValue({
    total: TX_ROWS.length, items: TX_ROWS,
    summary: { inflow_total: '4.34', outflow_total: '10050.00' },
  })
})

describe('银行流水页：待分配偿还入口', () => {
  it('只对未关联业务单据的支出流水出现，收入与已关联流水不出现', async () => {
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const rows = wrapper.find('table.tbl').findAll('.action-spy')
    expect(rows.length).toBe(3)
    expect(rows[0].find('[data-key="repayment"]').exists()).toBe(true)
    expect(rows[1].find('[data-key="repayment"]').exists()).toBe(false)
    expect(rows[2].find('[data-key="repayment"]').exists()).toBe(false)
  })

  it('提交只送流水ID与说明，金额日期不由界面拼', async () => {
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    await wrapper.find('table.tbl').findAll('.action-spy')[0].find('[data-key="repayment"]').trigger('click')
    await flushPromises()
    // 对话框展示的事实取自流水，不是可编辑输入
    expect(wrapper.text()).toContain('10,000.00')
    expect(wrapper.text()).toContain('不会新建银行支出')
    await wrapper.find('[data-testid="submit-unallocated-repayment"]').trigger('click')
    await flushPromises()
    expect(advancesApi.createUnallocatedRepayment).toHaveBeenCalledTimes(1)
    const payload = advancesApi.createUnallocatedRepayment.mock.calls[0][0]
    expect(payload.bank_transaction_id).toBe(17)
    expect(Object.keys(payload).sort()).toEqual(['bank_transaction_id', 'description'])
  })
})

describe('个人垫付页：待分配偿还款消费后端字段', () => {
  it('卡片直接显示后端给的待分配额与扣除后净额，不在前端重算', async () => {
    // 刻意让 remaining_after_pending ≠ remaining_amount − pending：
    // 界面若自己减就会显示 2000.00，消费后端字段才显示 32257.25
    advancesApi.getPersonalAdvanceTotals.mockResolvedValue({
      total_amount: 42257.25, paid_amount: 0, remaining_amount: 12000,
      pending_repayment_amount: 10000, remaining_after_pending: 32257.25,
    })
    const wrapper = mountWith(PersonalAdvances)
    await flushPromises()
    const text = wrapper.find('.stat-cards-spy').text()
    expect(text).toContain('待分配偿还款=10,000.00')
    expect(text).toContain('扣除待分配后未还=32,257.25')
    expect(text).not.toContain('扣除待分配后未还=2,000.00')
  })

  it('待分配清单来自后端接口，不由垫付列表推导', async () => {
    advancesApi.getUnallocatedRepayments.mockResolvedValue([
      { id: 5, advance_id: null, amount: '10000.00', repayment_date: '2026-11-06T00:00:00', bank_transaction_id: 17, description: '回单待核', is_reversed: false },
    ])
    const wrapper = mountWith(PersonalAdvances)
    await flushPromises()
    expect(advancesApi.getUnallocatedRepayments).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('待分配偿还')
  })
})