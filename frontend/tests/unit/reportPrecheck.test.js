import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ReportPrecheckPanel from '../../src/components/ReportPrecheckPanel.vue'

const precheck = {
  prior_source: 'saved_version',
  prior_source_label: '同属期前一保存版本',
  prior_period_start: '2026-01-01',
  prior_period_end: '2026-03-31',
  missing_periods: [
    { period_start: '2026-04-01', period_end: '2026-06-30', label: '2026年第2季度' },
  ],
  counts: { passed: 2, pending: 1, must_fix: 1, explainable: 1, total: 5 },
  checks: [
    {
      check_code: 'cumulative_bridge', statement: 'income_statement', line_code: 'IS-1',
      name: '一、营业收入', level: 'passed',
      level_label: '已通过', period_amount: '2123.89', prior_amount: '7128.72',
      cumulative_amount: '34011.03', expected_value: '9252.61', difference: '0.00',
      message: '本期 + 上期累计 = 本年累计，衔接相符', warning_id: null,
    },
    {
      check_code: 'cumulative_bridge', statement: 'income_statement', line_code: 'IS-14',
      name: '管理费用', level: 'must_fix',
      level_label: '阻止定稿', period_amount: '2123.89', prior_amount: '0.00',
      cumulative_amount: '26882.31', expected_value: '2123.89', difference: '24758.42',
      message: '上期来源缺少期间：2026年第2季度', warning_id: 7,
    },
    {
      check_code: 'cumulative_bridge', statement: 'income_statement', line_code: 'IS-21',
      name: '二、营业利润', level: 'pending',
      level_label: '待确认', period_amount: null, prior_amount: null,
      cumulative_amount: null, expected_value: null, difference: null,
      message: '上期累计金额未知，不能按 0 判断累计衔接', warning_id: 8,
    },
    {
      check_code: 'unallocated_profit_bridge', statement: 'balance_sheet', line_code: 'BS-51',
      name: '未分配利润', level: 'must_fix', level_label: '阻止定稿',
      period_amount: null, prior_amount: null, cumulative_amount: null,
      expected_value: '34011.03', difference: '5.00', warning_id: 10,
      message: '资产负债表第51行期末 − 年初与利润表第32行相差 5.00',
      sources: [
        { line_code: 'BS-51', column_label: '期末', amount: '34016.03', role: '期末未分配利润' },
        { line_code: 'IS-32', column_label: '本年累计', amount: '34011.03', role: '本年累计净利润' },
      ],
    },
  ],
  income_tax_bridge: {
    columns: [
      { key: 'book_expense', label: '利润表第31行 所得税费用（本年累计）', amount: '381.81', source: 'IS-31 cumulative_amount', note: '按权责发生制计入当期损益' },
      { key: 'declared_due', label: '申报表第32行 本期应补（退）所得税额', amount: '375.42', source: 'IncomeTaxDeclaration#1', note: '按累计税基计算' },
      { key: 'paid', label: '已缴所得税', amount: '6.39', source: 'Payment#1', note: '实际缴款' },
    ],
    differences: [
      { key: 'expense_vs_due', label: '所得税费用累计 − 申报第32行应补（退）', amount: '6.39', explanation: '已预缴与计提时点差异', equals_check: false },
    ],
    notes: ['四个金额口径不同，不能直接断言相等。'],
  },
}

function render(data = precheck) {
  return mount(ReportPrecheckPanel, {
    props: { precheck: data, loading: false },
    global: { stubs: { 'el-button': { template: '<button><slot /></button>' } } },
  })
}

describe('报表累计衔接预检面板', () => {
  it('显示四类计数、上期来源和缺失期间', () => {
    const wrapper = render()
    expect(wrapper.get('[data-testid="precheck-count-passed"]').text()).toContain('2')
    expect(wrapper.get('[data-testid="precheck-count-pending"]').text()).toContain('1')
    expect(wrapper.get('[data-testid="precheck-count-must_fix"]').text()).toContain('1')
    expect(wrapper.get('[data-testid="precheck-count-explainable"]').text()).toContain('1')
    expect(wrapper.get('[data-testid="precheck-prior-source"]').text())
      .toContain('同属期前一保存版本')
    expect(wrapper.text()).toContain('2026年第2季度')
    expect(wrapper.text()).toContain('2026-01-01 至 2026-03-31')
    wrapper.unmount()
  })

  it('默认只显示未通过明细，可切换显示已通过并显示警告编号', () => {
    const wrapper = render()
    expect(wrapper.find('[data-line-code="IS-14"]').text()).toContain('阻止定稿')
    expect(wrapper.find('[data-line-code="IS-14"]').text()).toContain('24,758.42')
    expect(wrapper.find('[data-line-code="IS-14"]').text()).toContain('警告 #7')
    expect(wrapper.find('[data-line-code="IS-1"]').exists()).toBe(false)

    return wrapper.find('input[type="checkbox"]').setValue(false).then(() => {
      expect(wrapper.find('[data-line-code="IS-1"]').exists()).toBe(true)
      expect(wrapper.find('[data-line-code="IS-1"]').text()).toContain('已通过')
      wrapper.unmount()
    })
  })

  it('显示未分配利润跨表来源和所得税四列桥，不显示相等结论', () => {
    const wrapper = render()
    const row = wrapper.find('[data-line-code="BS-51"]')
    expect(row.text()).toContain('未分配利润跨表')
    expect(row.text()).toContain('IS-32')
    expect(row.text()).toContain('本年累计净利润')
    const bridge = wrapper.get('[data-testid="income-tax-bridge"]')
    expect(bridge.text()).toContain('381.81')
    expect(bridge.text()).toContain('375.42')
    expect(bridge.text()).toContain('6.39')
    expect(bridge.text()).toContain('不做直接相等校验')
    expect(bridge.text()).toContain('不能直接断言相等')
    wrapper.unmount()
  })

  it('点击刷新预检只发出刷新事件，不自己写库', async () => {
    const wrapper = render()
    const button = wrapper.findAll('button').find(item => item.text() === '刷新预检')
    await button.trigger('click')
    expect(wrapper.emitted('refresh')).toHaveLength(1)
    wrapper.unmount()
  })

  it('年报跳过原因和空结果不显示为通过计数', () => {
    const wrapper = render({
      prior_source: null, prior_source_label: null, prior_period_start: null,
      prior_period_end: null, missing_periods: [],
      counts: { passed: 0, pending: 0, must_fix: 0, explainable: 0, total: 0 },
      checks: [], skip_reason: '年报只有本年累计和上年金额，不适用本检查',
    })
    expect(wrapper.text()).toContain('年报只有本年累计和上年金额')
    expect(wrapper.text()).not.toContain('没有符合当前筛选的预检行')
    wrapper.unmount()
  })
})
