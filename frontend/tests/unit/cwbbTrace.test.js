import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import CWBBXQYKJZZ from '../../src/components/CWBBXQYKJZZ.vue'
import financeApi from '../../src/api/finance'

vi.mock('../../src/api/finance', () => ({
  default: { getCWBBXQYKJZZ: vi.fn() },
}))

const payload = {
  report_type: 'quarterly',
  period_start: '2026-07-01',
  period_end: '2026-09-30',
  balance_sheet: [
    { line_no: 4, name: '应收账款', end_amount: 0, start_amount: 0 },
  ],
  income_statement: [
    { line_no: 1, name: '一、营业收入', period_amount: 1000, cumulative_amount: 1000, prior_amount: 0 },
  ],
  cash_flow_statement: [
    { line_no: 1, name: '销售产成品、商品、提供劳务收到的现金', period_amount: 1000, cumulative_amount: 1000, prior_amount: 0 },
  ],
}

const ReportTraceDrawerStub = {
  name: 'ReportTraceDrawer',
  props: ['modelValue', 'params'],
  template: '<div class="drawer-stub" />',
}

function render() {
  return mount(CWBBXQYKJZZ, {
    global: {
      plugins: [createPinia(), ElementPlus],
      stubs: {
        ReportVersionPanel: true,
        TaxTemplatePreview: true,
        ReportTraceDrawer: ReportTraceDrawerStub,
      },
    },
  })
}

beforeEach(() => {
  financeApi.getCWBBXQYKJZZ.mockReset().mockResolvedValue(payload)
})

describe('报表页金额下钻入口', () => {
  it('底稿只走单路径取数，不再请求或渲染第二对账路径', async () => {
    const wrapper = render()
    await flushPromises()

    expect(financeApi.getCWBBXQYKJZZ).toHaveBeenCalledWith('monthly', expect.any(String))
    expect(wrapper.find('.cwbb-reconcile').exists()).toBe(false)
    wrapper.unmount()
  })

  it('表格视图金额是按钮，零金额行也可打开抽屉并带行次/列/锚点', async () => {
    const wrapper = render()
    await flushPromises()
    wrapper.vm.viewMode = 'table'
    await flushPromises()

    const buttons = wrapper.findAll('.cwbb-amount-link')
    expect(buttons.length).toBeGreaterThanOrEqual(3)
    expect(buttons[0].element.tagName).toBe('BUTTON')
    expect(buttons[0].attributes('aria-label')).toContain('应收账款')

    await buttons[0].trigger('click')
    const drawer = wrapper.findComponent(ReportTraceDrawerStub)
    expect(drawer.props('modelValue')).toBe(true)
    expect(drawer.props('params')).toMatchObject({
      anchor_key: 'quarterly:2026-07-01:2026-09-30',
      statement: 'balance_sheet',
      line: 'BS-4',
      column: 'end_amount',
    })
    wrapper.unmount()
  })

  it('利润表和现金流量表的金额也能打开同一个抽屉', async () => {
    const wrapper = render()
    await flushPromises()
    wrapper.vm.viewMode = 'table'
    await flushPromises()

    const incomeButton = wrapper.findAll('.cwbb-amount-link').find(button =>
      button.attributes('aria-label')?.includes('营业收入'))
    await incomeButton.trigger('click')
    const drawer = wrapper.findComponent(ReportTraceDrawerStub)
    expect(drawer.props('params')).toMatchObject({
      statement: 'income_statement', line: 'IS-1', column: 'period_amount',
    })

    const cashButton = wrapper.findAll('.cwbb-amount-link').find(button =>
      button.attributes('aria-label')?.includes('销售产成品'))
    await cashButton.trigger('click')
    expect(drawer.props('params')).toMatchObject({
      statement: 'cash_flow_statement', line: 'CF-1', column: 'period_amount',
    })
    wrapper.unmount()
  })
})
