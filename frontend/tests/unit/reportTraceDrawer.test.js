import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ReportTraceDrawer from '../../src/components/ReportTraceDrawer.vue'
import ReportRuleDetail from '../../src/components/ReportRuleDetail.vue'
import { createReportExplanation, getReportTrace } from '../../src/api/reportFill'
import { getKnowledgeRule } from '../../src/api/knowledge'

vi.mock('../../src/api/reportFill', () => ({
  getReportTrace: vi.fn(),
  getReportVersionTrace: vi.fn(),
  createReportExplanation: vi.fn(),
}))
vi.mock('../../src/api/knowledge', () => ({ getKnowledgeRule: vi.fn() }))
vi.mock('../../src/utils/errorHandler', () => ({
  handleError: (_error, options) => ({ message: options?.defaultMsg || '处理失败' }),
}))

const trace = {
  amount: '200.00',
  unit: '元',
  period: '2026-07-01~2026-09-30',
  statement: 'balance_sheet',
  statement_label: '资产负债表（会小企01表）',
  line: { code: 'BS-39', label: '其他应付款', row: 39 },
  column: 'end_amount',
  formula: '其他应付款 200.00',
  components: [{
    label: '其他应付款', amount: '200.00', period: '2026-09-10', account_code: '2241',
    rule_ids: ['ACC-GL-2241'], tax_rule_ids: [], gap_reason: '',
    sources: [{
      source_type: 'account_move', source_id: '1', verification: 'system_query',
      amount: '200.00', period: '2026-09-10', note: '房租付款',
    }],
  }],
  unexplained_balance: '0.00',
  unknowns: [],
  rules: [
    { id: 'ACC-GL-2241', title: '其他应付款列示', status: 'active',
      gap_reason: '', targets: [{ target_type: 'account', target_key: '2241' }] },
    { id: 'RULE-PENDING', title: '规则待补充', status: 'missing', gap_reason: '历史规则待补充' },
  ],
  tax_rule_ids: [],
  source_summary: '其他应付款 200.00（房租付款）',
  source_links: [{
    source_type: 'account_move', source_id: '1', role: 'evidence', amount: '200.00',
    period: '2026-09-10', verification: 'system_query', note: '行级凭证',
  }],
  anchor_key: 'quarterly:2026-07-01:2026-09-30',
  explanation_drafts: [],
}

const params = {
  anchor_key: 'quarterly:2026-07-01:2026-09-30',
  statement: 'balance_sheet',
  line: 'BS-39',
  column: 'end_amount',
}

const stubs = {
  teleport: true,
  'el-drawer': {
    props: ['modelValue', 'title'],
    template: '<div class="drawer-stub"><slot /></div>',
  },
  'el-button': {
    emits: ['click'],
    template: '<button @click="$emit(\'click\')"><slot /></button>',
  },
  'el-collapse': { props: ['modelValue'], template: '<div><slot /></div>' },
  'el-collapse-item': {
    props: ['name', 'title'],
    template: '<section><h4>{{ title }}</h4><slot /></section>',
  },
  'el-table': { template: '<div><slot /></div>' },
  'el-table-column': { template: '<div />' },
  'el-alert': { props: ['title'], template: '<div>{{ title }}<slot /></div>' },
}

function render() {
  return mount(ReportTraceDrawer, {
    props: { modelValue: true, params },
    global: { stubs },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.setItem('currentAccountId', '1')
  getReportTrace.mockResolvedValue(trace)
  createReportExplanation.mockResolvedValue({ id: 9, status: 'draft' })
  getKnowledgeRule.mockResolvedValue({
    rule_id: 'ACC-GL-2241', title: '其他应付款列示',
    body: '其他应付款列示个人垫付形成的负债。',
    common_errors: ['把个人垫付记成公司银行付款'],
    effective_period: '2020-01-01 至 今',
    verification_status: 'verified', status: 'active',
    sources: [{ title: '小企业会计准则', document_no: '§48', url: '', excerpt: '' }],
    links: [{ target_type: 'account', target_key: '2241' }],
  })
})

describe('数字下钻抽屉：摘要、展开与说明草稿', () => {
  it('默认只展示金额、一行来源和 coverage，明细折叠', async () => {
    const wrapper = render()
    await flushPromises()
    expect(wrapper.vm.trace.amount).toBe('200.00')
    expect(wrapper.vm.sourceSummary).toBe('其他应付款 200.00（房租付款）')
    expect(wrapper.vm.expandedPanels).toEqual([])
    expect(wrapper.text()).toContain('来源摘要')
    expect(wrapper.text()).toContain('来源完整')
    expect(wrapper.text()).toContain('复制到说明草稿')
    wrapper.unmount()
  })

  it('复制到说明草稿提交 target-only 草稿并带规则与来源', async () => {
    const wrapper = render()
    await flushPromises()
    await wrapper.get('[data-testid="trace-copy-draft"]').trigger('click')
    await flushPromises()

    expect(createReportExplanation).toHaveBeenCalledTimes(1)
    const payload = createReportExplanation.mock.calls[0][0]
    expect(payload.target_key).toBe('balance_sheet:BS-39')
    expect(payload.anchor_key).toBe('quarterly:2026-07-01:2026-09-30')
    expect(payload.rule_ids).toEqual(['ACC-GL-2241'])
    expect(payload.source_refs.some(ref => ref.note.includes('房租付款'))).toBe(true)
    expect(payload.body_plain).toContain('未解释余额：0.00 元（全部已解释）')
    expect(wrapper.emitted('saved')).toBeTruthy()
    wrapper.unmount()
  })

  it('展开后按 rule_id 读取规则正文，不复制到 trace 数据里', async () => {
    const wrapper = render()
    await flushPromises()
    await wrapper.vm.onDetailChange(['detail'])
    await flushPromises()

    const ids = getKnowledgeRule.mock.calls.map(call => call[0])
    expect(ids).toContain('ACC-GL-2241')
    expect(ids).not.toContain('RULE-PENDING')
    expect(getKnowledgeRule).toHaveBeenCalledWith('ACC-GL-2241', {
      as_of: '2026-09-30', account_id: 1,
    })
    expect(wrapper.vm.ruleDetails['ACC-GL-2241'].body).toContain('列示个人垫付')
    const detail = wrapper.findComponent(ReportRuleDetail)
    expect(detail.exists()).toBe(true)
    expect(wrapper.text()).toContain('其他应付款列示个人垫付形成的负债')
    wrapper.unmount()
  })
})
