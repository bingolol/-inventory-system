import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'

vi.mock('../../src/api/taxDeclaration', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    getPendingDeclarations: vi.fn(),
    getDeclarations: vi.fn(),
    declareSurcharge: vi.fn(),
  }
})
vi.mock('../../src/composables/useAccountAwareData', () => ({
  useAccountAwareData: (load) => load(),
}))

import SurchargeDeclaration from '../../src/views/SurchargeDeclaration.vue'
import { getDeclarations, getPendingDeclarations } from '../../src/api/taxDeclaration'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const stubs = {
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div><span>{{ label }}</span><slot /></div>' },
  AccountingTip: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div class="stub-dialog"><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-input': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-input-number': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value === \'\' ? null : Number($event.target.value))" />',
  },
  'el-date-picker': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-tag': { template: '<span class="stub-tag"><slot /></span>' },
  'el-empty': true,
}

describe('附加税未申报空态', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getPendingDeclarations.mockResolvedValue([{
      period: '2026-Q2',
      status: 'vat_declared',
      period_start: '2026-04-01',
      period_end: '2026-06-30',
      surcharge_declared: false,
    }])
    getDeclarations.mockResolvedValue([])
  })

  it('真实 _l1 响应经 API 适配后展示建议数、附加税与真实 0', async () => {
    getPendingDeclarations.mockResolvedValue([{
      period: '2026-Q2', status: 'surcharge_declared',
      period_start: '2026-04-01', period_end: '2026-06-30', surcharge_declared: true,
    }])
    getDeclarations.mockResolvedValue([{
      period: '2026-Q2', vat_payable_l1: '30.00', declared_vat_l1: null,
      total_revenue_l1: '1000.00', surcharge_declared: true,
      urban_construction_tax_l1: '2.00', education_surcharge_l1: '0.00',
      local_education_surcharge_l1: '0.00', surcharge_total: '2.00',
      surcharge_declared_at: null, surcharge_verification_status: 'pending',
      surcharge_source_evidence: '', surcharge_notes: '',
      vat_declared_at: null, vat_source_evidence: '', vat_verification_status: 'pending',
    }])
    const wrapper = mount(SurchargeDeclaration, {
      global: { plugins: [createPinia()], stubs, directives: { loading: {} } },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('30.00')
    expect(wrapper.text()).toContain('2.00')
    expect(wrapper.text()).toContain('缺证待核')
    wrapper.unmount()
  })

  it('缺证金额显示 —，录入表单保持空白而不是预填 0', async () => {
    const wrapper = mount(SurchargeDeclaration, {
      global: { plugins: [createPinia()], stubs, directives: { loading: {} } },
    })
    await flushPromises()

    const cells = wrapper.findAll('.stub-row .stub-cell')
    // 列序：所属期间 / 申报表版本 / 日期范围 / 状态 / 增值税 / 城建税 / 教育费附加 / 地方教育附加 / 合计 / 申报日期 / 操作
    expect(cells[5].text()).toBe('—')
    expect(cells[6].text()).toBe('—')
    expect(cells[7].text()).toBe('—')
    expect(cells[8].text()).toBe('—')

    const entryButton = wrapper.findAll('button').find(button => button.text() === '录入附加税')
    expect(entryButton).toBeTruthy()
    await entryButton.trigger('click')
    const surchargeDialog = wrapper.findAll('.stub-dialog').find(dialog => dialog.text().includes('城建税'))
    expect(surchargeDialog).toBeTruthy()
    const amountInputs = surchargeDialog.findAll('input[type="number"]')
    expect(amountInputs).toHaveLength(3)
    expect(amountInputs.map(input => input.element.value)).toEqual(['', '', ''])
  })
})
