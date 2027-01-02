import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
/**
 * #472 期初亏损：未分配利润输入允许负数，其余余额字段仍不得为负。
 *
 * 银行 90、实收资本 100、未分配利润 −10 在页面上必须判定为平衡，
 * 并把负数原样提交给后端（记借方 4104），不能被输入框下限截成 0。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import { useAccountStore } from '../../src/stores/account'
import { createRouter, createMemoryHistory } from 'vue-router'
import { nextTick } from 'vue'

vi.mock('../../src/api/bankAccounts', () => ({default:{getBankAccounts:vi.fn()}}))

vi.mock('../../src/api/finance', () => ({
  default: {
    getOpeningBalances: vi.fn(),
    createOpeningBalance: vi.fn(),
    updateOpeningBalance: vi.fn(),
    deleteOpeningBalance: vi.fn(),
    getOpeningBalanceById: vi.fn(),
  },
}))

import OpeningBalanceTab from '../../src/components/OpeningBalanceTab.vue'
import financeApi from '../../src/api/finance'
import bankAccountsApi from '../../src/api/bankAccounts'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const NumberInputStub = {
  name: 'ElInputNumber',
  props: ['modelValue', 'precision', 'min'],
  emits: ['update:modelValue'],
  template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', Number($event.target.value))" />',
}

const stubs = {
  FlowGuidance: { template: '<div><slot /></div>' },
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-form': {
    template: '<form><slot /></form>',
    methods: { validate: () => Promise.resolve(true), clearValidate: () => {} },
  },
  'el-date-picker': true,
  'el-input-number': NumberInputStub,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-empty': { props: ['description'], template: '<div>{{ description }}</div>' },
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
  'el-dialog': {
    props: ['modelValue', 'title'],
    template: '<div v-if="modelValue" class="stub-dialog"><h3 class="dialog-title">{{ title }}</h3><slot /><slot name="footer" /></div>',
  },
  'el-alert': {
    props: ['title', 'description'],
    template: '<div class="stub-alert"><strong>{{ title }}</strong><span>{{ description }}</span><slot /></div>',
  },
}

async function mountPage() {
  const pinia = createLedgerPinia()
  setActivePinia(pinia)
  const acct=useAccountStore();setTestAccounts(acct, [{id:1,ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1}]);acct.setCurrentAccount(1)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push('/')
  const wrapper = mount(OpeningBalanceTab, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

function fieldBlock(wrapper, label) {
  const block = wrapper.findAll('.ob-field').find(item => item.text().includes(label))
  expect(block, `找不到字段：${label}`).toBeTruthy()
  return block
}

beforeEach(() => {
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{id:1,account_id:1,bank_name:'已明确的合成银行',account_number:'0001'}]})
  financeApi.getOpeningBalances.mockResolvedValue([])
  financeApi.createOpeningBalance.mockResolvedValue({})
})

describe('#472 期初亏损：未分配利润允许负数', () => {
  it('未分配利润输入框不设 0 下限，其余余额字段下限仍为 0', async () => {
    const wrapper = await mountPage()
    const retained = fieldBlock(wrapper, '未分配利润').findComponent(NumberInputStub)
    expect(retained.props('min')).toBe(-Infinity)
    for (const label of ['银行存款', '实收资本', '库存价值', '应付账款']) {
      const input = fieldBlock(wrapper, label).findComponent(NumberInputStub)
      expect(input.props('min'), label).toBe(0)
    }
    wrapper.unmount()
  })

  it('更正弹窗里未分配利润同样允许负数，其余余额字段下限仍为 0', async () => {
    financeApi.getOpeningBalances.mockResolvedValue([{
      id: 5, date: '2026-01-01', cash_balance: 0, bank_balance: '90.00',
      accounts_receivable: 0, inventory_value: 0, fixed_assets_original: 0,
      accumulated_depreciation: 0, intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '100.00', retained_earnings: '-10.00', journal_move_id: 88,
    }])
    const wrapper = await mountPage()
    const button = wrapper.findAll('.stub-row button').find(b => b.text() === '更正')
    expect(button, '找不到历史记录的更正入口').toBeTruthy()
    await button.trigger('click')
    await flushPromises()

    const correctionFields = wrapper.findAll('.ob-correction-form .ob-field')
    expect(correctionFields.length).toBeGreaterThan(0)
    const retained = correctionFields.find(item => item.text().includes('未分配利润'))
    expect(retained, '更正弹窗找不到未分配利润字段').toBeTruthy()
    expect(retained.findComponent(NumberInputStub).props('min')).toBe(-Infinity)
    for (const label of ['银行存款', '实收资本', '库存价值', '应付账款']) {
      const block = correctionFields.find(item => item.text().includes(label))
      expect(block.findComponent(NumberInputStub).props('min'), label).toBe(0)
    }
    expect(wrapper.vm.$.setupState.correctionForm.retained_earnings).toBe(-10)
    wrapper.unmount()
  })

  it('银行 90、实收资本 100、未分配利润 −10 判定平衡并原样提交负数', async () => {
    const wrapper = await mountPage()
    const state = wrapper.vm.$.setupState
    state.form.bank_balance = 90
    state.formBankItems = [{bank_account_id:1,amount:90}]
    state.form.paid_in_capital = 100
    state.form.retained_earnings = -10
    await nextTick()
    expect(state.isBalanced).toBe(true)

    await state.handleSave()
    await flushPromises()
    expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
    expect(financeApi.createOpeningBalance.mock.calls[0][0]).toMatchObject({
      bank_balance: 90, paid_in_capital: 100, retained_earnings: -10, force: false,
    })
    wrapper.unmount()
  })
})
