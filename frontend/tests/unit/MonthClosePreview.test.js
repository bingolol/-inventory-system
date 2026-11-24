import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

// 状态词走 /api/enums（唯一真相源），测试注入同一份值集与标签
const BANK_STATE_LABELS = {
  no_accounts: '无适用银行账户',
  not_started: '未对账',
  unconfirmed: '有调节表未确认',
  confirmed: '已对账',
  unavailable: '读取失败',
}
const enumsState = {
  enums: {
    values: { bank_reconciliation_state: Object.keys(BANK_STATE_LABELS) },
    labels: { bank_reconciliation_state: BANK_STATE_LABELS },
  },
  status: 'success',
  error: null,
  loadedAccountId: '1',
}

// 月结预检面板：状态词与金额口径必须直说，不能被合并成"已完成"
const routerPush = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))

vi.mock('../../src/api/finance', () => ({
  default: { monthClosePreview: vi.fn() },
}))

import financeApi from '../../src/api/finance'
import MonthClosePreview from '../../src/components/MonthClosePreview.vue'
import { useEnumsStore } from '../../src/stores/enums'

function basePreview(overrides = {}) {
  return {
    period: '2026-06',
    account_id: 1,
    readonly: true,
    can_close: true,
    blockers: [],
    closed_state: { period: '2026-06', closed: false, label: '未月结', note: '本属期尚未月结', source: 'x' },
    qualification: { status: 'confirmed', note: '资格已确认，delta 可在月结执行时过账' },
    projected_income_tax: { profit: 0, target: 0, posted: 0, delta: 0, postable: true, note: '' },
    projected_pnl_carry: { items: [], total_revenue: 0, total_expense: 0, net_profit: 0, year_end: false, year_end_transfer: null, already_closed: false },
    unclosed_projects: null,
    bank_reconciliation: {
      state: 'not_started', all_confirmed: false, blocking: false,
      unconfirmed_count: 0, started_count: 0, account_count: 1,
      items: [{ bank_account_id: 1, bank_name: '农业银行', account_number: '6222001', status: null, confirmed: false, state: 'not_started' }],
      note: '1 个银行账户本属期未建立调节表：银行对账未开始',
    },
    pending_items: {
      items: [], total: 0, by_source: {}, amount_known_total: null,
      amount_unknown_count: 0, coverage_gaps: ['无票费用与暂估日期目前只记在备注里'],
      note: '清单只含已结构化、可回查的待核项；未列出的资料不等于已核清。',
    },
    sources: [],
    ...overrides,
  }
}

let pinia

function render() {
  return mount(MonthClosePreview, {
    props: { period: '2026-06' },
    global: {
      plugins: [pinia],
      stubs: {
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
        'el-collapse': { template: '<div><slot /></div>' },
        'el-collapse-item': { template: '<div><slot /></div>' },
      },
    },
  })
}

beforeEach(() => {
  pinia = createPinia()
  setActivePinia(pinia)
  useEnumsStore().$patch(enumsState)
  routerPush.mockReset()
  financeApi.monthClosePreview.mockReset()
})

describe('月结预检面板', () => {
  it('没有调节表时显示"未对账"，不出现"已对账"或"全部已确认"', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview())
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('未对账')
    expect(text).not.toContain('已对账')
    expect(text).not.toContain('全部已确认')
    // 展示状态与执行权限分开：未对账但可执行，两句话同时出现
    expect(text).toContain('可执行')
    wrapper.unmount()
  })

  it('调节表已确认时显示"已对账"', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview({
      bank_reconciliation: {
        state: 'confirmed', all_confirmed: true, blocking: false,
        unconfirmed_count: 0, started_count: 1, account_count: 1,
        items: [{ bank_account_id: 1, bank_name: '农业银行', account_number: '6222001', status: 'confirmed', confirmed: true, state: 'confirmed' }],
        note: '1 个银行账户的调节表均已确认',
      },
    }))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('已对账')
    expect(text).not.toContain('未对账')
    wrapper.unmount()
  })

  it('金额未知的待核项显示"金额未知"，不显示 ¥0', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview({
      pending_items: {
        items: [
          { source_type: 'invoice_intake', subject: '资料 #1 · 水电费.jpg', period: null, amount: null,
            impact: '原件待处理：尚未入账、未关联发票；不影响任何已入账凭证金额', route: '/intake', detail: {} },
          { source_type: 'personal_advance_repayment', subject: '待分配偿还 #2', period: null, amount: 10000,
            impact: '已入账的偿还款尚未指定冲哪张垫付单：垫付台账未还合计不变，不得再次付款', route: '/personal-advances', detail: {} },
        ],
        total: 2, by_source: { invoice_intake: 1, personal_advance_repayment: 1 },
        amount_known_total: 10000, amount_unknown_count: 1,
        coverage_gaps: [], note: '未列出的资料不等于已核清。',
      },
    }))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('金额未知')
    expect(text).not.toContain('¥0.00')
    expect(text).toContain('¥10000.00')
    expect(text).toContain('其中 1 项金额未知，未按 0 计。')
    wrapper.unmount()
  })

  it('旧请求晚到不会覆盖新期间的读数（防串期）', async () => {
    let resolveOld
    const oldPromise = new Promise((resolve) => { resolveOld = resolve })
    financeApi.monthClosePreview
      .mockImplementationOnce(() => oldPromise)
      .mockResolvedValueOnce(basePreview({
        period: '2026-07',
        closed_state: { period: '2026-07', closed: true, label: '已月结', note: '已月结', source: 'x' },
      }))

    const wrapper = render()
    await flushPromises()

    // 切换期间触发第二次请求，并让它先返回
    await wrapper.setProps({ period: '2026-07' })
    await flushPromises()
    expect(wrapper.text()).toContain('已月结')

    // 旧请求（2026-06）现在才返回，必须被丢弃
    resolveOld(basePreview({ period: '2026-06' }))
    await flushPromises()
    expect(wrapper.text()).toContain('已月结')
    expect(wrapper.text()).not.toContain('未月结')
    wrapper.unmount()
  })

  it('预检读取失败时明确报错，不显示成"没有问题"', async () => {
    financeApi.monthClosePreview.mockRejectedValue(new Error('网络不可用'))
    const wrapper = render()
    await flushPromises()

    expect(wrapper.text()).toContain('网络不可用')
    expect(wrapper.text()).toContain('不能当作')
    expect(wrapper.text()).not.toContain('可执行')
    wrapper.unmount()
  })
})
