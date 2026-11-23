import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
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
    const wrapper = mount(ReportRuleDetail, { props: { rule, detail }, global: { plugins: [createPinia()] } })
    expect(wrapper.text()).toContain('其他应付款列示个人垫付形成的负债')
    expect(wrapper.get('[data-testid="rule-why"]').text()).toContain('列示个人垫付')
    expect(wrapper.text()).toContain('把个人垫付记成公司银行付款')
    expect(wrapper.text()).toContain('2020-01-01 至 今')
    expect(wrapper.get('[data-testid="rule-sources"]').text()).toContain('小企业会计准则')
    expect(wrapper.get('[data-testid="rule-sources"]').find('a').attributes('href'))
      .toBe('https://example.invalid/48')
    expect(wrapper.get('[data-testid="rule-card-impact"]').text()).toContain('资产负债表第39行')
    expect(wrapper.get('[data-testid="rule-card-impact"]').text()).toContain('科目 2241')
    wrapper.unmount()
  })

  it('规则正文没有“为什么放这里”时显示规则未说明，不自由发挥', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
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
  global: { plugins: [createPinia()] },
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
  global: { plugins: [createPinia()] },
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

  it('规则有学习卡时显示定义、判断要点、常见错误和填错影响', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
      props: {
        rule,
        detail: {
          ...detail,
          learning_card: {
            definition: '其他应付款取 2241 贷方余额。',
            judge_points: '只有员工垫付等非经营性款项放这里。',
            common_errors: ['把收入挂其他应付款。'],
            impact: '影响资产负债表第39行和流动负债合计。',
          },
        },
      },
    })
    expect(wrapper.get('[data-testid="rule-learning-card"]').text()).not.toContain('待补充')
    expect(wrapper.get('[data-testid="rule-card-definition"]').text())
      .toContain('其他应付款取 2241 贷方余额')
    expect(wrapper.get('[data-testid="rule-card-judge-points"]').text())
      .toContain('员工垫付')
    expect(wrapper.get('[data-testid="rule-card-common-errors"]').text())
      .toContain('把收入挂其他应付款')
    expect(wrapper.get('[data-testid="rule-card-impact"]').text())
      .toContain('流动负债合计')
    wrapper.unmount()
  })

  it('学习卡缺字段显示待补充，填错影响仍按关联目标推导', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
      props: {
        rule,
        detail: { ...detail, learning_card: { definition: '只有定义。' } },
      },
    })
    expect(wrapper.get('[data-testid="rule-card-definition"]').text()).toContain('只有定义')
    expect(wrapper.get('[data-testid="rule-card-judge-points"]').text()).toContain('待补充')
    expect(wrapper.get('[data-testid="rule-card-common-errors"]').text()).toContain('待补充')
    expect(wrapper.get('[data-testid="rule-card-impact"]').text()).toContain('资产负债表第39行')
    expect(wrapper.get('[data-testid="rule-card-impact"]').text()).not.toContain('待补充')
    wrapper.unmount()
  })

  it('没有学习卡时前两项显示待补充，填错影响按关联目标推导', () => {
    const wrapper = mount(ReportRuleDetail, { props: { rule, detail }, global: { plugins: [createPinia()] } })
    expect(wrapper.get('[data-testid="rule-learning-card"]').text()).toContain('待补充')
    for (const field of ['definition', 'judge-points', 'common-errors']) {
      expect(wrapper.get(`[data-testid="rule-card-${field}"]`).text()).toContain('待补充')
    }
    expect(wrapper.get('[data-testid="rule-card-impact"]').text()).toContain('资产负债表第39行')
    wrapper.unmount()
  })
})

describe('本例判断', () => {
  it('可计算时显示依据和事实', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
      props: {
        rule,
        detail,
        judgement: {
          rule_id: 'ACC-GL-2241', status: 'applicable',
          basis: '本行金额与 2241 其他应付款贷方余额一致。',
          facts: [
            { label: '报表行金额', value: '200.00' },
            { label: '2241 贷方余额', value: '200.00' },
          ],
        },
      },
    })
    const block = wrapper.get('[data-testid="rule-case-judgement"]')
    expect(block.text()).toContain('本例判断')
    expect(block.get('[data-testid="rule-case-basis"]').text())
      .toContain('本行金额与 2241 其他应付款贷方余额一致')
    expect(block.get('[data-testid="rule-case-facts"]').text()).toContain('报表行金额：200.00')
    expect(block.get('[data-testid="rule-case-facts"]').text()).toContain('2241 贷方余额：200.00')
    expect(block.text()).not.toContain('需人工判断')
    wrapper.unmount()
  })

  it('缺事实时显示需人工判断和原因，不列事实', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
      props: {
        rule,
        detail,
        judgement: {
          rule_id: 'ACC-GL-2241', status: 'manual',
          basis: '缺少款项性质事实，需人工判断。', facts: [],
        },
      },
    })
    const block = wrapper.get('[data-testid="rule-case-judgement"]')
    expect(block.text()).toContain('本例判断')
    expect(block.get('[data-testid="rule-case-manual"]').text()).toContain('需人工判断')
    expect(block.get('[data-testid="rule-case-manual"]').text()).toContain('缺少款项性质事实')
    expect(block.find('[data-testid="rule-case-facts"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('未接入本例判断时显示需人工判断和原因', () => {
    const wrapper = mount(ReportRuleDetail, {
  global: { plugins: [createPinia()] },
      props: {
        rule,
        detail,
        judgement: {
          rule_id: 'ACC-GL-2241', status: 'unknown',
          basis: '该规则未接入本例判断（首期只覆盖 5 条样例行），需人工判断。', facts: [],
        },
      },
    })
    const block = wrapper.get('[data-testid="rule-case-judgement"]')
    expect(block.get('[data-testid="rule-case-manual"]').text()).toContain('需人工判断')
    expect(block.get('[data-testid="rule-case-manual"]').text()).toContain('未接入本例判断')
    wrapper.unmount()
  })

  it('没有本例判断时不显示区块', () => {
    const wrapper = mount(ReportRuleDetail, { props: { rule, detail }, global: { plugins: [createPinia()] } })
    expect(wrapper.find('[data-testid="rule-case-judgement"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
