import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ReportRuleDetail from '../../src/components/ReportRuleDetail.vue'

const rule = {
  id: 'ACC-GL-2241', title: '其他应付款列示', status: 'active',
  effective_period: '2020-01-01 至 今', gap_reason: '', targets: [],
}
const detail = {
  rule_id: 'ACC-GL-2241', title: '其他应付款列示',
  body: '其他应付款列示个人垫付形成的负债。',
  common_errors: ['把个人垫付记成公司银行付款'],
  effective_period: '2020-01-01 至 今',
  sources: [{
    title: '小企业会计准则', document_no: '§48',
    url: 'https://example.invalid/48', publish_date: '2011-10-18',
    excerpt: '其他应付款核算应付未付的款项。',
  }],
  links: [
    { target_type: 'report_line', target_key: 'balance_sheet:39' },
    { target_type: 'account', target_key: '2241' },
  ],
  status: 'active', verification_status: 'verified', gap_reason: '',
}

describe('规则详情', () => {
  it('显示定义、为什么放这里、常见错误、生效期、来源链接和填错影响', () => {
    const wrapper = mount(ReportRuleDetail, { props: { rule, detail } })
    expect(wrapper.text()).toContain('其他应付款列示个人垫付形成的负债')
    expect(wrapper.get('[data-testid="rule-why"]').text()).toContain('列示个人垫付')
    expect(wrapper.text()).toContain('把个人垫付记成公司银行付款')
    expect(wrapper.text()).toContain('2020-01-01 至 今')
    expect(wrapper.get('[data-testid="rule-sources"]').text()).toContain('小企业会计准则')
    expect(wrapper.get('[data-testid="rule-sources"]').find('a').attributes('href'))
      .toBe('https://example.invalid/48')
    expect(wrapper.get('[data-testid="rule-impact"]').text()).toContain('资产负债表第39行')
    expect(wrapper.get('[data-testid="rule-impact"]').text()).toContain('科目 2241')
    wrapper.unmount()
  })

  it('规则正文没有“为什么放这里”时显示规则未说明，不自由发挥', () => {
    const wrapper = mount(ReportRuleDetail, {
      props: {
        rule,
        detail: {
          ...detail, body: '本科目核算应付未付的款项。', common_errors: [],
          sources: [],
        },
      },
    })
    expect(wrapper.get('[data-testid="rule-why"]').text()).toContain('规则未说明')
    expect(wrapper.text()).toContain('规则未补充常见错误')
    expect(wrapper.text()).toContain('规则未提供来源')
    wrapper.unmount()
  })

  it('规则缺失显示规则待补充和 gap_reason', () => {
    const wrapper = mount(ReportRuleDetail, {
      props: {
        rule: { id: 'RULE-PENDING', title: '规则待补充', status: 'missing',
          gap_reason: '个人垫付规则待补充' },
        detail: null,
      },
    })
    expect(wrapper.get('[data-testid="rule-gap"]').text())
      .toContain('规则待补充：个人垫付规则待补充')
    wrapper.unmount()
  })

  it('待核实规则显示 gap_reason，不显示为已核实', () => {
    const wrapper = mount(ReportRuleDetail, {
      props: {
        rule,
        detail: {
          ...detail, status: 'gap', verification_status: 'pending',
          gap_reason: '目标期末没有生效规则版本',
        },
      },
    })
    expect(wrapper.get('[data-testid="rule-gap"]').text())
      .toContain('目标期末没有生效规则版本')
    wrapper.unmount()
  })
})
