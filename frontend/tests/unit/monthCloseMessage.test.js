import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import {setActivePinia,createPinia} from 'pinia'
import {fixtureLedger} from './ledgerScopeFixture'
vi.mock('vue-router',()=>({useRouter:()=>({push:vi.fn()})}))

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
    // 月结页带只读预检面板：执行后要刷新预检，mock 必须提供该调用
    monthClosePreview:vi.fn().mockImplementation(async period=>({
      period,account_id:11,can_close:true, blockers: [],
      closed_state: { closed: false, label: '未月结', note: '' },
      qualification: { note: '' },
      bank_reconciliation: { state: 'not_started', all_confirmed: false, blocking: false, items: [], note: '' },
      pending_items: { items: [], total: 0, by_source: {}, amount_unknown_count: 0, coverage_gaps: [], note: '' },
    })),
  },
}))

import financeApi from '../../src/api/finance'

beforeEach(() => {
  localStorage.clear();fixtureLedger()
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
          'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
          'el-collapse': { template: '<div><slot /></div>' },
          'el-collapse-item': { template: '<div><slot /></div>' },
          PageHeader: { template: '<div><slot name="actions" /></div>' },
          StatCards: true,
        },
      },
    })

    await flushPromises()
    await wrapper.vm.handleMonthClose(false)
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
