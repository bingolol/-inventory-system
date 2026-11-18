import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import PeriodEndTax from '../../src/views/PeriodEndTax.vue'

vi.mock('../../src/views/TaxReport.vue', () => ({ default: { template: '<div class="stub-view" />' } }))
vi.mock('../../src/views/SurchargeDeclaration.vue', () => ({ default: { template: '<div class="stub-view" />' } }))
vi.mock('../../src/views/MonthClose.vue', () => ({ default: { template: '<div class="stub-view" />' } }))
vi.mock('../../src/views/TaxGuide.vue', () => ({
  default: {
    props: ['focusPeriod'],
    template: '<div class="stub-view" data-testid="stub-guide" :data-focus-period="focusPeriod" />',
  },
}))
vi.mock('../../src/views/HistoricalTaxEvidence.vue', () => ({ default: { template: '<div class="stub-view" />' } }))

// 用可断言 props 的替身截获透传，不真的挂载缴款差异区块
vi.mock('../../src/components/TaxPaymentDifferenceBlock.vue', () => ({
  default: {
    props: ['period', 'tax'],
    emits: ['clear-focus'],
    template: '<div class="stub-diff" data-testid="stub-diff" :data-period="period" :data-tax="tax" />',
  },
}))

const stubs = {
  'el-card': { template: '<div><slot name="header" /><slot /></div>' },
  'el-tabs': { template: '<div><slot /></div>' },
  'el-tab-pane': { props: ['label', 'name', 'lazy'], template: '<div class="stub-pane" :data-pane="name"><slot /></div>' },
}

let currentRouter

async function render(path) {
  currentRouter = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
  await currentRouter.push(path)
  await currentRouter.isReady()
  return mount(PeriodEndTax, { global: { plugins: [currentRouter], stubs } })
}

describe('期末税务页读期间参数（T2.4）', () => {
  it('待办直达 ?tab=paydiff&period=2025&tax=income_tax 透传给缴款差异区块', async () => {
    const wrapper = await render('/period-end-tax?tab=paydiff&period=2025&tax=income_tax')
    const diff = wrapper.find('[data-testid="stub-diff"]')
    expect(diff.attributes('data-period')).toBe('2025')
    expect(diff.attributes('data-tax')).toBe('income_tax')
    wrapper.unmount()
  })

  it('无参数进入时不聚焦（空串透传），子组件显示全部属期', async () => {
    const wrapper = await render('/period-end-tax?tab=paydiff')
    const diff = wrapper.find('[data-testid="stub-diff"]')
    expect(diff.attributes('data-period')).toBe('')
    expect(diff.attributes('data-tax')).toBe('')
    wrapper.unmount()
  })

  it('tab 白名单外取值回退默认税务报表，聚焦参数仍照常透传', async () => {
    const wrapper = await render('/period-end-tax?tab=bogus&period=2025&tax=income_tax')
    expect(wrapper.vm.activeTab).toBe('tax')
    const diff = wrapper.find('[data-testid="stub-diff"]')
    expect(diff.attributes('data-period')).toBe('2025')
    expect(diff.attributes('data-tax')).toBe('income_tax')
    wrapper.unmount()
  })

  it('待办直达 period 透传给办税引导子组件（T2.4 遗留）', async () => {
    const wrapper = await render('/period-end-tax?tab=guide&period=2026-09')
    expect(wrapper.find('[data-testid="stub-guide"]').attributes('data-focus-period')).toBe('2026-09')
    wrapper.unmount()
  })

  it('无 period 时引导收到空串，回退现有 guidePeriod/fallback 行为', async () => {
    const wrapper = await render('/period-end-tax?tab=guide')
    expect(wrapper.find('[data-testid="stub-guide"]').attributes('data-focus-period')).toBe('')
    wrapper.unmount()
  })

  it('clear-focus 从 query 摘除 period/tax，其余参数保留，聚焦随即清空', async () => {
    const wrapper = await render('/period-end-tax?tab=paydiff&period=2025&tax=income_tax&from=todo')
    const diff = wrapper.findComponent('.stub-diff')
    expect(diff.exists()).toBe(true)

    diff.vm.$emit('clear-focus')
    await flushPromises()

    const query = currentRouter.currentRoute.value.query
    expect(query.period).toBeUndefined()
    expect(query.tax).toBeUndefined()
    expect(query.tab).toBe('paydiff')       // 其余参数保留
    expect(query.from).toBe('todo')
    expect(wrapper.find('[data-testid="stub-diff"]').attributes('data-period')).toBe('')
    wrapper.unmount()
  })
})
