import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createPinia } from 'pinia'
import IntakeInbox from '../../src/views/IntakeInbox.vue'

vi.mock('../../src/api/intake', () => ({
  default: {
    listIntakes: vi.fn(),
    updateIntakeNotes: vi.fn(),
  },
}))

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import intakeApi from '../../src/api/intake'
import commonApi from '../../src/api/common'

function intakeRow(overrides = {}) {
  return {
    id: 7,
    account_id: 1,
    source: 'upload',
    status: 'linked',
    invoice_no: 'NOTE-LINK-0001',
    direction: 'in',
    invoice_type: 'ordinary',
    counterparty_name: '虚构供应商',
    issue_date: '2026-09-20',
    amount_with_tax: '101.00',
    notes: '关联前旧提示',
    invoice_id: 3,
    file_path: null,
    original_filename: '设备发票.pdf',
    extraction: null,
    missing_fields: [],
    ...overrides,
  }
}

function mountPage(rows) {
  intakeApi.listIntakes.mockResolvedValue({ items: rows, total: rows.length })
  return mount(IntakeInbox, {
    global: {
      plugins: [createPinia(), ElementPlus],
      stubs: { IntakeBusiness: true, IntakeExtraction: true },
    },
  })
}

function findButton(wrapper, text) {
  return wrapper.findAll('button').find(button => button.text().includes(text))
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
  intakeApi.updateIntakeNotes.mockResolvedValue(intakeRow({ notes: '已更正' }))
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('资料收件更正备注', () => {
  it('已关联收件提交备注和原因后调用更正接口并刷新列表', async () => {
    const wrapper = mountPage([intakeRow()])
    await flushPromises()

    const entry = wrapper.get('[data-testid="intake-note-btn"]')
    expect(entry.text()).toContain('更正备注')
    expect(entry.attributes('disabled')).toBeUndefined()

    await entry.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('关联前旧提示')

    await wrapper.get('textarea[placeholder="可清空；保存后以此内容为准"]').setValue('已关联设备发票，旧提示作废')
    await wrapper.get('textarea[placeholder="说明为什么更正，例如：关联后旧提示已不适用"]').setValue('关联后旧提示容易误导')
    await findButton(wrapper, '保存更正').trigger('click')
    await flushPromises()

    expect(intakeApi.updateIntakeNotes).toHaveBeenCalledWith(7, {
      notes: '已关联设备发票，旧提示作废',
      reason: '关联后旧提示容易误导',
    })
    expect(intakeApi.listIntakes).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('更正原因为空白时不提交并提示补充原因', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const wrapper = mountPage([intakeRow()])
    await flushPromises()

    await wrapper.get('[data-testid="intake-note-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('textarea[placeholder="说明为什么更正，例如：关联后旧提示已不适用"]').setValue('   ')
    await findButton(wrapper, '保存更正').trigger('click')
    await flushPromises()

    expect(intakeApi.updateIntakeNotes).not.toHaveBeenCalled()
    expect(warning).toHaveBeenCalledWith('请填写更正原因')
    wrapper.unmount()
  })

  it('已入账收件不提供可用的更正入口', async () => {
    const wrapper = mountPage([intakeRow({ status: 'posted', invoice_id: 9 })])
    await flushPromises()

    const entry = wrapper.get('[data-testid="intake-note-btn"]')
    expect(entry.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
