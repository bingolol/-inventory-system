import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'

vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(async () => ({ items: [] })),
    getPersonalAdvanceTotals: vi.fn(async () => ({
      total_amount: 0, paid_amount: 0, remaining_amount: 0,
      pending_repayment_amount: 0, remaining_after_pending: 0,
    })),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    reversePersonalAdvanceRepayment: vi.fn(),
    getUnallocatedRepayments: vi.fn(async () => []),
    createUnallocatedRepayment: vi.fn(),
    reverseUnallocatedRepayment: vi.fn(),
  },
}))

import PersonalAdvances from '../../src/views/PersonalAdvances.vue'

const stubs = {
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div><span>{{ label }}</span><slot /></div>' },
  ActionColumn: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': {
    props: ['modelValue'],
    emits: ['update:modelValue', 'change'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value); $emit(\'change\', $event.target.value)"><slot /></select>',
  },
  'el-option': { props: ['label', 'value'], template: '<option :value="value">{{ label }}</option>' },
  'el-input': { template: '<input />' },
  'el-button': { template: '<button><slot /></button>' },
  'el-table': true,
  'el-table-column': true,
  'el-drawer': { template: '<div><slot /></div>' },
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true,
}

async function mountView() {
  const wrapper = mount(PersonalAdvances, {
    global: {
      plugins: [createPinia()],
      stubs,
      directives: { loading: {} },
    },
  })
  await flushPromises()
  return wrapper
}

describe('PersonalAdvances 6711 税收滞纳金入口', () => {
  it('借方科目下拉包含 6711，并显示业务性质字段', async () => {
    const wrapper = await mountView()
    const addButton = wrapper.findAll('button').find(button => button.text().includes('新增垫付'))
    expect(addButton).toBeTruthy()
    await addButton.trigger('click')
    await nextTick()

    const debitSelect = wrapper.findAll('select')
      .find(select => select.text().includes('6601 管理费用（默认）'))
    expect(debitSelect).toBeTruthy()
    expect(debitSelect.text()).toContain('6711 营业外支出—税收滞纳金')

    await debitSelect.setValue('6711')
    await nextTick()

    expect(wrapper.text()).toContain('业务性质')
    expect(wrapper.text()).toContain('税收滞纳金')
  })
})
