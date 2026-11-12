import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

// 月结详情的 ElMessage 第二参数曾被误传为 6000（EP 2.9 第二参数是 appContext），
// 会抛 TypeError 被错误映射成网络失败。这里锁死调用形状：只传 options 对象。

const messageMock = vi.fn()
messageMock.success = vi.fn()
messageMock.warning = vi.fn()
messageMock.error = vi.fn()
messageMock.info = vi.fn()

vi.mock('element-plus', () => ({
  ElMessage: messageMock,
  ElMessageBox: { confirm: vi.fn().mockResolvedValue('confirm') },
}))

vi.mock('../../src/api/finance', () => ({
  default: {
    monthClose: vi.fn().mockResolvedValue({ curr_vat: 100, target_income_tax: 20, depreciation_count: 3 }),
  },
}))

import financeApi from '../../src/api/finance'

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('月结详情提示', () => {
  it('成功提示调用形状为 options 对象，不再把 6000 当第二参数', async () => {
    const MonthClose = (await import('../../src/views/MonthClose.vue')).default
    const wrapper = mount(MonthClose, {
      global: {
        stubs: {
          'el-card': { template: '<div><slot name="header" /><slot /></div>' },
          'el-date-picker': true,
          PageHeader: { template: '<div><slot name="actions" /></div>' },
          StatCards: true,
        },
      },
    })

    await wrapper.find('el-button').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
    expect(messageMock.info).not.toHaveBeenCalled()
    expect(messageMock.error).not.toHaveBeenCalled()

    // 详情提示只调一次，且只有一个参数（options）
    expect(messageMock).toHaveBeenCalledTimes(1)
    const call = messageMock.mock.calls[0]
    expect(call).toHaveLength(1)
    expect(call[0]).toMatchObject({ type: 'info', duration: 6000 })
    expect(call[0].message).toContain('月结详情')

    wrapper.unmount()
  })
})
