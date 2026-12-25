/**
 * #472 期初亏损：未分配利润输入允许负数，其余余额字段仍不得为负。
 *
 * 银行 90、实收资本 100、未分配利润 −10 在页面上必须判定为平衡，
 * 并把负数原样提交给后端（记借方 4104），不能被输入框下限截成 0。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { nextTick } from 'vue'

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
}

async function mountPage() {
  const pinia = createPinia()
  setActivePinia(pinia)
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

  it('银行 90、实收资本 100、未分配利润 −10 判定平衡并原样提交负数', async () => {
    const wrapper = await mountPage()
    const state = wrapper.vm.$.setupState
    state.form.bank_balance = 90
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
