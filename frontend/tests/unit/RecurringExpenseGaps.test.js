import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// 周期费用漏录提示：金额未知不显示 0；估计金额要说明不是实付；读取失败不能当"没有漏录"
const { routerPush, messageMock } = vi.hoisted(() => {
  const routerPush = vi.fn()
  const messageMock = vi.fn()
  messageMock.success = vi.fn()
  messageMock.error = vi.fn()
  return { routerPush, messageMock }
})

vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))
vi.mock('element-plus', () => ({ ElMessage: messageMock }))
vi.mock('../../src/api/expenses', () => ({
  default: {
    getRecurringGaps: vi.fn(),
    markRecurringPeriod: vi.fn().mockResolvedValue({ state: 'not_applicable' }),
  },
}))

import expensesApi from '../../src/api/expenses'
import RecurringExpenseGaps from '../../src/components/RecurringExpenseGaps.vue'

function payload(items, extra = {}) {
  return {
    period: '2026-06',
    items,
    total: items.length,
    pending_count: items.filter(i => i.state === 'pending').length,
    coverage_note: '只检查用户已登记的周期费用计划；没有计划就不猜该有什么支出。',
    ...extra,
  }
}

function render() {
  return mount(RecurringExpenseGaps, {
    props: { period: '2026-06' },
    global: {
      stubs: {
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
      },
    },
  })
}

beforeEach(() => {
  routerPush.mockReset()
  messageMock.success.mockReset()
  expensesApi.getRecurringGaps.mockReset()
  expensesApi.markRecurringPeriod.mockReset()
  expensesApi.markRecurringPeriod.mockResolvedValue({ state: 'not_applicable' })
})

describe('周期费用漏录提示', () => {
  it('金额未知显示"金额未知"，不显示 ¥0', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 1, category: '水电', functional_category: '管理费用',
      amount_kind: 'unknown', amount_kind_label: '金额未知', amount: null,
      state: 'pending', state_label: '未处理',
      impact: '计划金额未知：只提示该月应有这笔费用，金额以实际发生为准，不按 0 计',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('金额未知')
    expect(text).not.toContain('¥0.00')
    wrapper.unmount()
  })

  it('估计金额明确说明不是实付', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 2, category: '水电', functional_category: '管理费用',
      amount_kind: 'estimated', amount_kind_label: '估计金额', amount: 120,
      state: 'pending', state_label: '未处理',
      impact: '计划为估计金额（约 120.0 元）：仅供提醒，不是实付；实际金额以真实费用与付款事实为准',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('估计金额')
    expect(text).toContain('不是实付')
    wrapper.unmount()
  })

  it('已落实的计划不再出现在待处理清单', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([
      { plan_id: 3, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
        amount: 1300, state: 'expense_linked', state_label: '已落实费用',
        impact: '本属期已有该类别费用，不缺漏', route: '/expenses', expense_id: 9 },
    ]))
    const wrapper = render()
    await flushPromises()

    const lists = wrapper.findAll('.rg-list')
    expect(lists).toHaveLength(1)
    expect(lists[0].findAll('.rg-item')).toHaveLength(1)
    expect(lists[0].text()).toContain('已有同期费用单')
    expect(lists[0].find('[data-testid="link-expense"]').exists()).toBe(false)
    expect(wrapper.find('.rg-hint').exists()).toBe(false)
    wrapper.unmount()
  })

  it('读取失败明确报错，不显示成"没有漏录"', async () => {
    expensesApi.getRecurringGaps.mockRejectedValue(new Error('网络不可用'))
    const wrapper = render()
    await flushPromises()

    expect(wrapper.text()).toContain('网络不可用')
    expect(wrapper.text()).toContain('不能当作')
    expect(wrapper.text()).not.toContain('均已落实')
    wrapper.unmount()
  })

  it('标记本月不适用后重新读取', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 4, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
      amount: 1300, state: 'pending', state_label: '未处理',
      impact: '计划为已确认金额 1300.0 元：本属期未见该类别费用，可能漏录',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const target = wrapper.findAll('button').find(b => b.text().includes('本月不适用'))
    expect(target).toBeTruthy()
    await target.trigger('click')
    await flushPromises()

    expect(expensesApi.markRecurringPeriod).toHaveBeenCalledWith(
      expect.objectContaining({ plan_id: 4, period: '2026-06', state: 'not_applicable' }))
    expect(expensesApi.getRecurringGaps).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('旧期间响应晚到不覆盖新期间（防串期）', async () => {
    let resolveOld
    const oldPromise = new Promise((resolve) => { resolveOld = resolve })
    expensesApi.getRecurringGaps
      .mockImplementationOnce(() => oldPromise)
      .mockResolvedValueOnce(payload([]))

    const wrapper = render()
    await flushPromises()
    await wrapper.setProps({ period: '2026-07' })
    await flushPromises()

    resolveOld(payload([{
      plan_id: 5, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
      amount: 1300, state: 'pending', state_label: '未处理',
      impact: '旧期间的漏录', route: '/expenses', expense_id: null,
    }]))
    await flushPromises()

    expect(wrapper.text()).not.toContain('旧期间的漏录')
    wrapper.unmount()
  })
})
