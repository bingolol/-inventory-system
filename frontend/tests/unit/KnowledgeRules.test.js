import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import KnowledgeRules from '../../src/views/KnowledgeRules.vue'
import { useEnumsStore } from '../../src/stores/enums'
import {
  getKnowledgeCoverage, getKnowledgeGaps, listKnowledgeRules,
} from '../../src/api/knowledge'

vi.mock('../../src/api/knowledge', () => ({
  getKnowledgeRule: vi.fn(),
  listKnowledgeRules: vi.fn(),
  getKnowledgeCoverage: vi.fn(),
  getKnowledgeGaps: vi.fn(),
}))

const summary = {
  total: 7, active: 6, gaps: 1, pending: 0, pending_rules: 1,
  pending_targets: 1, missing: 0, conflicts: 0,
}

const coverage = {
  reports: {
    balance_sheet: {
      total: 2, active: 1, gaps: 1, pending: 0, missing: 0, conflicts: 0,
      items: [
        {
          target_type: 'report_line', target_key: 'balance_sheet:39',
          label: 'balance_sheet 第39行 其他应付款', status: 'active',
          rule_id: 'ACC-BS-039', version: 1, rule_ids: ['ACC-BS-039'],
          pending_rule_ids: [], gap_reason: '',
        },
        {
          target_type: 'report_line', target_key: 'balance_sheet:2',
          label: 'balance_sheet 第2行 短期投资', status: 'waived',
          rule_id: null, version: null, rule_ids: [], pending_rule_ids: [],
          gap_reason: '模板无取数键，暂不建规则',
        },
      ],
    },
    income_statement: {
      total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
      items: [{
        target_type: 'report_line', target_key: 'income_statement:1',
        label: 'income_statement 第1行 营业收入', status: 'active',
        rule_id: 'ACC-IS-001', version: 1, rule_ids: ['ACC-IS-001'],
        pending_rule_ids: [], gap_reason: '',
      }],
    },
    cash_flow_statement: {
      total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
      items: [{
        target_type: 'report_line', target_key: 'cash_flow_statement:1',
        label: 'cash_flow_statement 第1行 销售收到的现金', status: 'active',
        rule_id: 'ACC-CF-001', version: 1, rule_ids: ['ACC-CF-001'],
        pending_rule_ids: [], gap_reason: '',
      }],
    },
  },
  accounts: {
    total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
    items: [{
      target_type: 'account', target_key: '2241', label: '2241 其他应付款',
      status: 'active', rule_id: 'ACC-GL-2241', version: 1,
      rule_ids: ['ACC-GL-2241'], pending_rule_ids: [], gap_reason: '',
    }],
  },
  taxes: {
    total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
    items: [{
      target_type: 'tax_type', target_key: 'cit', label: 'cit',
      status: 'active', rule_id: 'TAX-CIT-002', version: 1,
      rule_ids: ['TAX-CIT-002'], pending_rule_ids: ['TAX-CIT-001'],
      gap_reason: '',
    }],
  },
  business_scenes: {
    total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
    items: [{
      target_type: 'business_scene', target_key: 'small_scale', label: 'small_scale',
      status: 'active', rule_id: 'TAX-VAT-001', version: 1,
      rule_ids: ['TAX-VAT-001'], pending_rule_ids: [], gap_reason: '',
    }],
  },
  transaction_scenes: {
    total: 1, active: 1, gaps: 0, pending: 0, missing: 0, conflicts: 0,
    items: [{
      target_type: 'transaction_scene', target_key: 'personal_advance',
      label: 'personal_advance 个人垫付', status: 'active',
      rule_id: 'ACC-TS-009', version: 1, rule_ids: ['ACC-TS-009'],
      pending_rule_ids: [], gap_reason: '',
    }],
  },
  summary,
}

const gapItem = {
  target_type: 'report_line', target_key: 'balance_sheet:2',
  label: 'balance_sheet 第2行 短期投资', status: 'waived',
  rule_id: null, version: null, pending_rule_ids: [],
  gap_reason: '模板无取数键，暂不建规则',
}

const gaps = {
  items: [gapItem],
  total: 1,
  summary,
  pending_rule_items: [{
    target_type: 'tax_type', target_key: 'cit', label: 'cit',
    rule_id: 'TAX-CIT-002', pending_rule_ids: ['TAX-CIT-001'], pending_count: 1,
  }],
}

const primarySource = {
  source_type: 'regulation', title: '《小企业会计准则》（财会〔2011〕17号）',
  document_no: '财会〔2011〕17号', url: 'https://example.invalid/17',
  publish_date: '2011-11-07', review_date: '2026-10-27',
  excerpt: '附录 会小企01表 第39行', is_primary: true,
}

const rule = {
  rule_id: 'ACC-BS-039', version: 1, domain: 'accounting', scope: 'global',
  title: '会小企01表第39行 其他应付款',
  body: '其他应付款取 2241 贷方余额，核算员工垫付、非经营性应付款等。',
  conditions: {}, effective_from: '2013-01-01', effective_to: null,
  effective_period: '2013-01-01 至 今', status: 'active',
  verification_status: 'verified', verification_note: '',
  examples: [], common_errors: ['把收入挂其他应付款'],
  learning_card: {
    definition: '其他应付款取 2241 贷方余额。',
    judge_points: '员工垫付等非经营性款项才放这里。',
    common_errors: ['把收入挂其他应付款。'],
    impact: '影响资产负债表第39行和流动负债合计。',
  },
  sources: [primarySource],
  primary_source: primarySource,
  links: [{ target_type: 'report_line', target_key: 'balance_sheet:39' }],
  gap_reason: '',
}

const targetTypeLabels = {
  report_line: '报表行', account: '科目', tax_type: '税种',
  business_scene: '业务场景', transaction_scene: '交易场景',
}

function render() {
  const pinia = createPinia()
  const enumsStore = useEnumsStore(pinia)
  enumsStore.enums = {
    values: {
      knowledge_target_type: Object.keys(targetTypeLabels),
      knowledge_tax_type: ['cit'],
    },
    labels: {
      knowledge_target_type: targetTypeLabels,
      knowledge_tax_type: { cit: '企业所得税' },
    },
  }
  enumsStore.status = 'success'
  return mount(KnowledgeRules, { global: { plugins: [ElementPlus, pinia] } })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.removeItem('currentAccountId')
  getKnowledgeCoverage.mockResolvedValue(coverage)
  getKnowledgeGaps.mockResolvedValue(gaps)
  listKnowledgeRules.mockResolvedValue({ items: [rule], total: 1, gaps: [] })
})

describe('规则库页面', () => {
  it('覆盖计数和缺口清单与 API 返回一致', async () => {
    const wrapper = render()
    await flushPromises()

    expect(wrapper.get('[data-testid="kr-count-active"]').text()).toContain('6')
    expect(wrapper.get('[data-testid="kr-count-gaps"]').text()).toContain('1')
    expect(wrapper.get('[data-testid="kr-count-pending"]').text()).toContain('0')
    expect(wrapper.get('[data-testid="kr-count-missing"]').text()).toContain('0')
    expect(wrapper.get('[data-testid="kr-count-conflicts"]').text()).toContain('0')
    expect(wrapper.get('[data-testid="kr-coverage-table"]').text()).toContain('资产负债表')
    expect(wrapper.get('[data-testid="kr-coverage-table"]').text()).toContain('业务场景')
    expect(wrapper.get('[data-testid="kr-coverage-table"]').text()).toContain('交易场景')

    const gapList = wrapper.get('[data-testid="kr-gap-list"]')
    expect(gapList.text()).toContain('缺口清单（1）')
    expect(gapList.text()).toContain('模板无取数键，暂不建规则')
    expect(gapList.text()).toContain('暂不建规则')
    expect(wrapper.get('[data-testid="kr-pending-rules"]').text()).toContain('TAX-CIT-001')
    wrapper.unmount()
  })

  it('显示全库学习卡计数和空卡清单', async () => {
    listKnowledgeRules.mockResolvedValue({
      items: [
        rule,
        { ...rule, rule_id: 'ACC-CF-004', title: '会小企03表第4行 支付的职工薪酬', learning_card: null },
      ],
      total: 2,
      gaps: [],
    })
    const wrapper = render()
    await flushPromises()

    const count = wrapper.get('[data-testid="kr-learning-card-count"]')
    expect(count.text()).toContain('学习卡 1 / 2')
    expect(count.text()).toContain('待补充 1 条')
    expect(count.text()).toContain('ACC-CF-004')
    wrapper.unmount()
  })

  it('规则表显示 rule_id、版本、生效期、来源、关联目标和状态', async () => {
    const wrapper = render()
    await flushPromises()

    const table = wrapper.get('[data-testid="kr-rules-table"]')
    expect(table.text()).toContain('ACC-BS-039')
    expect(table.text()).toContain('v1')
    expect(table.text()).toContain('2013-01-01 至 今')
    expect(table.text()).toContain('财会〔2011〕17号')
    expect(table.text()).toContain('资产负债表第39行')
    expect(table.text()).toContain('已覆盖')
    wrapper.unmount()
  })

  it('展开规则后按 rule_id 显示学习卡，不复制正文到 trace', async () => {
    const wrapper = render()
    await flushPromises()
    await wrapper.get('[data-testid="kr-rule-toggle"]').trigger('click')

    const detail = wrapper.get('[data-testid="rule-learning-card"]')
    expect(detail.text()).toContain('员工垫付等非经营性款项才放这里')
    expect(detail.text()).toContain('影响资产负债表第39行和流动负债合计')
    expect(wrapper.text()).toContain('规则库只读')
    wrapper.unmount()
  })

  it('按目标或关键词检索时传递过滤条件，并显示目标缺口', async () => {
    const wrapper = render()
    await flushPromises()
    listKnowledgeRules.mockResolvedValue({ items: [], total: 0, gaps: [gapItem] })

    wrapper.vm.targetValue = 'report_line:balance_sheet:2'
    wrapper.vm.keyword = '短期投资'
    await wrapper.vm.search()
    await flushPromises()

    expect(listKnowledgeRules).toHaveBeenLastCalledWith({
      target_type: 'report_line', target_key: 'balance_sheet:2', q: '短期投资',
    })
    expect(wrapper.get('[data-testid="kr-search-gaps"]').text())
      .toContain('模板无取数键，暂不建规则')
    expect(wrapper.text()).toContain('没有匹配规则')
    wrapper.unmount()
  })

  it('交易场景可筛选，目标显示中文场景名', async () => {
    const wrapper = render()
    await flushPromises()

    expect(wrapper.vm.targetGroups.map(group => group.type)).toContain('transaction_scene')
    expect(wrapper.vm.targetGroups.find(group => group.type === 'transaction_scene').label)
      .toBe('交易场景')
    const target = wrapper.vm.coverageTargets
      .find(item => item.value === 'transaction_scene:personal_advance')
    expect(target.display).toBe('交易场景 个人垫付')

    wrapper.vm.targetValue = 'transaction_scene:personal_advance'
    await wrapper.vm.search()
    await flushPromises()
    expect(listKnowledgeRules).toHaveBeenLastCalledWith({
      target_type: 'transaction_scene', target_key: 'personal_advance',
    })
    wrapper.unmount()
  })

  it('当前账本存在时按 account_id 查询，不把 ledger 覆盖规则混到另一本账', async () => {
    localStorage.setItem('currentAccountId', '7')
    const wrapper = render()
    await flushPromises()

    expect(getKnowledgeCoverage).toHaveBeenCalledWith({ account_id: 7 })
    expect(getKnowledgeGaps).toHaveBeenCalledWith({ account_id: 7 })
    expect(listKnowledgeRules).toHaveBeenCalledWith({ account_id: 7 })
    wrapper.unmount()
  })
})
