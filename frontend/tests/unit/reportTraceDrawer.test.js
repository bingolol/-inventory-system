import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import ReportTraceDrawer from '../../src/components/ReportTraceDrawer.vue'
import ReportRuleDetail from '../../src/components/ReportRuleDetail.vue'
import { createReportExplanation, getReportTrace } from '../../src/api/reportFill'
import { getKnowledgeRule } from '../../src/api/knowledge'
import commonApi from '../../src/api/common'

vi.mock('../../src/api/reportFill', () => ({
  getReportTrace: vi.fn(),
  getReportVersionTrace: vi.fn(),
  createReportExplanation: vi.fn(),
}))
vi.mock('../../src/api/knowledge', () => ({ getKnowledgeRule: vi.fn() }))
vi.mock('../../src/api/common', () => ({ default: { getEnums: vi.fn() } }))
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
  difference: { amount: '0.00', reason: null },
  unexplained_balance: '0.00',
  unknowns: [],
  rules: [
    { id: 'ACC-GL-2241', title: '其他应付款列示', status: 'active',
      gap_reason: '', targets: [{ target_type: 'account', target_key: '2241' }],
      case_judgement: {
        rule_id: 'ACC-GL-2241', status: 'unknown',
        basis: '该规则未接入本例判断（首期只覆盖 5 条样例行），需人工判断。', facts: [],
      } },
    { id: 'RULE-PENDING', title: '规则待补充', status: 'missing', gap_reason: '历史规则待补充' },
  ],
  tax_rule_ids: [],
  source_summary: '其他应付款 200.00（房租付款）',
  source_links: [{
    source_type: 'account_move', source_id: '1', role: 'evidence', amount: '200.00',
    period: '2026-09-10', verification: 'system_query', note: '行级凭证',
  }, {
    source_type: 'account_move', source_id: '2', role: 'amount', amount: '50.00',
    period: '2026-09-11', verification: 'system_query', note: '',
  }],
  anchor_key: 'quarterly:2026-07-01:2026-09-30',
  explanation_drafts: [],
  comparison: {
    available: true,
    basis: 'year_start',
    basis_label: '期末 vs 年初',
    current_label: '期末',
    prior_label: '年初',
    prior_period: '2026-01-01',
    current_amount: '200.00',
    prior_amount: '150.00',
    change_amount: '50.00',
    change_direction: 'increase',
    prior_source: 'report_snapshot',
    prior_source_label: '报表年初列',
    prior_version_id: null,
    component_changes: [{
      label: '其他应付款', account_code: '2241',
      current_amount: '200.00', prior_amount: '150.00', change_amount: '50.00',
    }],
    unexplained_change: '0.00',
    attribution_status: 'available',
    attribution_note: '组成项变化与总额变化一致。',
    historical: [{
      evidence_id: 3, line_no: 51, column: 'end_amount',
      external_amount: '92.87', saved_amount: '100.00', current_amount: '100.00',
      difference: '-7.13', current_difference: '-7.13',
    }],
    historical_note: '历史报表原件只用于衔接核对；external 与 saved/current 的差异是历史衔接差异，'
      + '不进入本期利润，不自动改账。',
    readonly: true,
    note: '变化解释只读：不改变金额，也不自动生成结论。',
  },
}

const params = {
  anchor_key: 'quarterly:2026-07-01:2026-09-30',
  statement: 'balance_sheet',
  line: 'BS-39',
  column: 'end_amount',
}

// /api/enums 下发的来源类型词汇与标签（唯一入口在 backend/enums.py）
const sourceRefEnums = {
  values: { source_ref_types: ['account_move', 'bank_entry', 'invoice'] },
  labels: {
    source_ref_types: { account_move: '凭证', bank_entry: '银行流水', invoice: '发票' },
    invoice_type: { special: '专用发票', ordinary: '普通发票' },
  },
}

// 表格按行渲染，断言才打在真实界面上（与 Expenses/ProjectCost 用例同一 stub）
const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /><slot name="empty" v-if="!data.length" /></div>',
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label', 'prop'],
  template: '<div class="el-table-column-stub" :data-label="label">'
    + '<span v-for="(row, index) in tableData()" :key="index" class="cell">'
    + '<slot :row="row">{{ row[prop] }}</slot></span></div>',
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
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-alert': { props: ['title'], template: '<div>{{ title }}<slot /></div>' },
}

const createTestRouter = () => createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/finance/books', component: { template: '<div />' } },
  ],
})

function render() {
  return mount(ReportTraceDrawer, {
    props: { modelValue: true, params },
    global: { stubs, plugins: [createPinia(), createTestRouter()] },
  })
}

function renderWith(customParams) {
  return mount(ReportTraceDrawer, {
    props: { modelValue: true, params: customParams },
    global: { stubs, plugins: [createPinia(), createTestRouter()] },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.setItem('currentAccountId', '1')
  commonApi.getEnums.mockResolvedValue(sourceRefEnums)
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
    learning_card: {
      definition: '其他应付款取 2241 贷方余额。',
      judge_points: '员工垫付等非经营性款项才放这里。',
      common_errors: ['把收入挂其他应付款。'],
      impact: '影响资产负债表第39行和流动负债合计。',
    },
  })
})

describe('数字下钻抽屉：摘要、展开与说明草稿', () => {
  it('警告下钻把 warning_id 传给接口', async () => {
    const wrapper = renderWith({
      ...params,
      statement: 'income_statement',
      line: 'IS-0',
      anchor_key: 'annual:2026-01-01:2026-12-31',
      warning_id: 36,
    })
    await flushPromises()
    expect(getReportTrace).toHaveBeenCalledWith(expect.objectContaining({
      warning_id: 36, line: 'IS-0', statement: 'income_statement',
    }))
    wrapper.unmount()
  })

  it('默认只展示金额、一行来源和 coverage，明细折叠', async () => {
    const wrapper = render()
    await flushPromises()
    expect(wrapper.vm.trace.amount).toBe('200.00')
    expect(wrapper.vm.sourceSummary).toBe('其他应付款 200.00（房租付款）')
    expect(wrapper.vm.expandedPanels).toEqual([])
    expect(wrapper.text()).toContain('来源摘要')
    expect(wrapper.get('[data-testid="trace-unexplained"]').text()).toContain('组成项已对上')
    expect(wrapper.find('[data-testid="trace-amount-difference"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="trace-rule-review"]').text()).toBe('规则有待核对')
    expect(wrapper.get('[data-testid="trace-report-period"]').text()).toContain('2026-07-01 至 2026-09-30')
    expect(wrapper.get('[data-testid="component-source-period"]').text()).toContain('2026-09-10')
    expect(wrapper.text()).toContain('复制到说明草稿')
    wrapper.unmount()
  })

  it('明确负差额保留原因，金额和来源未知时不误报为零或对上', async () => {
    getReportTrace.mockResolvedValueOnce({
      ...trace, unexplained_balance: '-5.50', coverage_status: 'partial',
      difference: { amount: '-5.50', reason: '与已保存快照存在差额' },
    })
    const partial = render()
    await flushPromises()
    expect(partial.get('[data-testid="trace-unexplained"]').text()).toContain('有未解释差额')
    expect(partial.get('[data-testid="trace-amount-difference"]').text()).toContain('-5.50 元')
    expect(partial.get('[data-testid="trace-amount-difference"]').text()).toContain('与已保存快照存在差额')
    partial.unmount()

    getReportTrace.mockResolvedValueOnce({
      ...trace, amount: null, unexplained_balance: null, coverage_status: 'unknown', components: [],
      difference: { amount: null, reason: null },
    })
    const unknown = render()
    await flushPromises()
    expect(unknown.get('[data-testid="trace-at-a-glance"]').text()).toContain('待确认')
    expect(unknown.get('[data-testid="trace-unexplained"]').text()).toContain('来源待核对')
    expect(unknown.find('[data-testid="trace-amount-difference"]').exists()).toBe(false)
    unknown.unmount()
  })

  it('复制到说明草稿提交 target-only 草稿并带规则、来源与变化解释', async () => {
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
    expect(payload.body_plain).toContain('变化解释：')
    expect(payload.body_plain).toContain('期末 200.00 元，年初 150.00 元，变化 50.00 元')
    expect(wrapper.emitted('saved')).toBeTruthy()
    wrapper.unmount()
  })

  it('默认摘要显示变化，变化区块展开组成项变化与历史三列对照', async () => {
    const wrapper = render()
    await flushPromises()

    expect(wrapper.get('[data-testid="trace-comparison-summary"]').text())
      .toContain('期末比年初增加 50.00 元（年初来源：报表年初列）')
    expect(wrapper.get('[data-testid="trace-comparison"]').text()).toContain('组成项变化')
    expect(wrapper.get('[data-testid="trace-comparison-changes"]').text()).toContain('其他应付款')
    expect(wrapper.get('[data-testid="trace-comparison-changes"]').text()).toContain('50.00')
    expect(wrapper.get('[data-testid="trace-comparison-historical"]').text()).toContain('92.87')
    expect(wrapper.get('[data-testid="trace-comparison-historical-note"]').text())
      .toContain('不进入本期利润')
    wrapper.unmount()
  })

  it('没有组成项时变化区块显示归因待补充', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      comparison: {
        ...trace.comparison,
        component_changes: [],
        attribution_status: 'pending',
        attribution_note: '变化归因待补充：本行没有逐笔组成项，无法说明变化由哪些业务造成。',
        unexplained_change: null,
      },
    })
    const wrapper = render()
    await flushPromises()

    expect(wrapper.get('[data-testid="trace-comparison-pending"]').text())
      .toContain('变化归因待补充')
    expect(wrapper.get('[data-testid="trace-comparison-summary"]').text())
      .toContain('变化归因待补充')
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
    expect(wrapper.text()).toContain('员工垫付等非经营性款项才放这里')
    expect(wrapper.text()).toContain('影响资产负债表第39行和流动负债合计')
    wrapper.unmount()
  })

  it('规则详情显示 trace 返回的本例判断，未接入规则显示需人工判断', async () => {
    const wrapper = render()
    await flushPromises()
    await wrapper.vm.onDetailChange(['detail'])
    await flushPromises()

    const block = wrapper.get('[data-testid="rule-case-judgement"]')
    expect(block.text()).toContain('本例判断')
    expect(block.get('[data-testid="rule-case-manual"]').text())
      .toContain('该规则未接入本例判断')
    const summary = wrapper.get('[data-testid="trace-case-judgements"]')
    expect(summary.text()).toContain('本例判断')
    expect(summary.text()).toContain('需人工判断：该规则未接入本例判断')
    wrapper.unmount()
  })

  it('规则详情显示可计算的依据与事实', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      rules: [{
        id: 'ACC-BS-039', title: '其他应付款列示', status: 'active',
        gap_reason: '', targets: [{ target_type: 'report_line', target_key: 'balance_sheet:39' }],
        case_judgement: {
          rule_id: 'ACC-BS-039', status: 'applicable',
          basis: '本行金额与 2241 其他应付款贷方余额一致。',
          facts: [
            { label: '报表行金额', value: '200.00' },
            { label: '2241 贷方余额', value: '200.00' },
          ],
        },
      }],
    })
    const wrapper = render()
    await flushPromises()
    await wrapper.vm.onDetailChange(['detail'])
    await flushPromises()

    const block = wrapper.get('[data-testid="rule-case-judgement"]')
    expect(block.get('[data-testid="rule-case-basis"]').text())
      .toContain('本行金额与 2241 其他应付款贷方余额一致')
    expect(block.get('[data-testid="rule-case-facts"]').text()).toContain('报表行金额：200.00')
    expect(block.text()).not.toContain('需人工判断')
    expect(wrapper.get('[data-testid="trace-case-judgements"]').text())
      .toContain('已按可计算事实核对')
    wrapper.unmount()
  })

  it('来源名称取 /api/enums 下发的标签，界面不显示后端内部编码', async () => {
    const wrapper = render()
    await flushPromises()

    expect(wrapper.text()).toContain('凭证')
    expect(wrapper.text()).not.toContain('account_move')
    wrapper.unmount()
  })

  it('营业收入行落到发票清单：只显示抬头/内容/金额/专普票/开票日期五项票面事实', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      statement: 'income_statement',
      line: { code: 'IS-1', label: '营业收入', row: 1 },
      components: [{
        label: '南山有限公司', amount: '101.00', period: '2026-09-10', account_code: '6001',
        rule_ids: [], tax_rule_ids: [], gap_reason: '',
        sources: [{
          source_type: 'invoice', source_id: '7', display_ref: 'INV-237-1',
          amount: '101.00', period: '2026-09-10', note: '虚构备件 × 1',
          invoice_no: 'INV-237-1', invoice_type: 'special', direction: 'out',
          counterparty_name: '南山有限公司', counterparty_role: 'buyer',
          issue_date: '2026-09-10',
        }],
      }],
      source_links: [],
    })
    const wrapper = render()
    await flushPromises()

    const block = wrapper.get('[data-testid="trace-invoice-list"]')
    const headers = block.findAll('.el-table-column-stub').map(node => node.attributes('data-label'))
    expect(headers).toEqual(['抬头（开给谁）', '发票内容', '金额', '专票/普票', '开票日期'])
    expect(block.text()).toContain('南山有限公司')
    expect(block.text()).toContain('虚构备件 × 1')
    expect(block.text()).toContain('101.00')
    expect(block.text()).toContain('专用发票')
    expect(block.text()).toContain('2026-09-10')
    // 主键与票种编码都不该出现在界面上
    expect(block.text()).not.toContain('special')
    expect(wrapper.text()).not.toContain('#7')
    wrapper.unmount()
  })

  it('只有凭证来源时显示凭证字号，不显示数据库主键', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      source_links: [{
        source_type: 'account_move', source_id: '12', role: 'amount', amount: '200.00',
        period: '2026-09-10', verification: 'system_query', note: '记-2026-09-0012',
      }],
    })
    const wrapper = render()
    await flushPromises()

    const block = wrapper.get('[data-testid="trace-row-source-links"]')
    expect(block.text()).toContain('记-2026-09-0012')
    expect(block.text()).not.toContain('#12')
    expect(block.get('a').attributes('href')).toBe('/finance/books?tab=journal&move_id=12')
    wrapper.unmount()
  })

  it('同一套五列表在销项与进项下各显正确列名，方向值不露英文', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      components: [
        {
          label: '营业收入销项', amount: '101.00', period: '2026-09-10', account_code: '6001',
          rule_ids: [], tax_rule_ids: [], gap_reason: '',
          sources: [{
            source_type: 'invoice', source_id: '9', display_ref: 'INV-OUT',
            amount: '101.00', note: '虚构备件 × 1', invoice_no: 'INV-OUT',
            invoice_type: 'special', counterparty_name: '南山有限公司',
            counterparty_role: 'buyer', issue_date: '2026-09-10',
          }],
        },
        {
          label: '进项原材料', amount: '50.00', period: '2026-09-12', account_code: '1403',
          rule_ids: [], tax_rule_ids: [], gap_reason: '',
          sources: [{
            source_type: 'invoice', source_id: '10', display_ref: 'INV-IN',
            amount: '50.00', note: '钢材 × 4', invoice_no: 'INV-IN',
            invoice_type: 'ordinary', counterparty_name: '北山制造厂',
            counterparty_role: 'seller', issue_date: '2026-09-12',
          }],
        },
      ],
      source_links: [],
    })
    const wrapper = render()
    await flushPromises()

    const block = wrapper.get('[data-testid="trace-invoice-list"]')
    expect(block.text()).toContain('发票清单（2 张）')
    const tables = block.findAll('.el-table-stub')
    expect(tables).toHaveLength(2)
    const headersOf = table => table.findAll('.el-table-column-stub')
      .map(node => node.attributes('data-label'))
    expect(headersOf(tables[0]))
      .toEqual(['抬头（开给谁）', '发票内容', '金额', '专票/普票', '开票日期'])
    expect(headersOf(tables[1]))
      .toEqual(['对方（销售方）', '发票内容', '金额', '专票/普票', '开票日期'])
    expect(block.text()).toContain('北山制造厂')
    expect(block.text()).toContain('普通发票')
    expect(block.text()).not.toContain('buyer')
    expect(block.text()).not.toContain('seller')
    wrapper.unmount()
  })

  it('仅可读的凭证名没有有效编号时不冒充可点击链接', async () => {
    getReportTrace.mockResolvedValue({
      ...trace, source_links: [
        { source_type: 'account_move', source_id: null, display_ref: '旧快照凭证' },
        { source_type: 'account_move', source_id: '-1', display_ref: '未关联凭证' },
      ],
    })
    const wrapper = render()
    await flushPromises()
    const sources = wrapper.get('[data-testid="trace-row-source-links"]')
    expect(sources.text()).toContain('旧快照凭证')
    expect(sources.text()).toContain('未关联凭证')
    expect(sources.findAll('a')).toHaveLength(0)
    wrapper.unmount()
  })

  it('管理费用行展开到后端费用类别（房租/水电），前端不写类别清单', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      statement: 'income_statement',
      line: { code: 'IS-14', label: '管理费用', row: 14 },
      components: [
        {
          label: '房租', amount: '800.00', period: '2026-09-30', account_code: '6602',
          rule_ids: [], tax_rule_ids: [], gap_reason: '',
          sources: [{
            source_type: 'account_move', source_id: '21', amount: '800.00',
            period: '2026-09-30', note: '记-2026-09-0021',
          }],
        },
        {
          label: '水电', amount: '120.00', period: '2026-09-28', account_code: '6602',
          rule_ids: [], tax_rule_ids: [], gap_reason: '',
          sources: [{
            source_type: 'account_move', source_id: '22', amount: '120.00',
            period: '2026-09-28', note: '记-2026-09-0022',
          }],
        },
      ],
      source_links: [],
    })
    const wrapper = render()
    await flushPromises()

    expect(wrapper.find('[data-testid="trace-invoice-list"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('房租')
    expect(wrapper.text()).toContain('水电')
    expect(wrapper.text()).toContain('记-2026-09-0021')
    expect(wrapper.text()).not.toContain('#21')
    wrapper.unmount()
  })

  it('取不到可读单号时落显式缺口，不退化成主键', async () => {
    getReportTrace.mockResolvedValue({
      ...trace,
      source_links: [{
        source_type: 'expense', source_id: '88', role: 'amount', amount: '10.00',
        period: null, verification: 'system_query', note: '',
      }],
    })
    const wrapper = render()
    await flushPromises()

    const block = wrapper.get('[data-testid="trace-row-source-links"]')
    expect(block.text()).toContain('无可读单号（需回查原表）')
    expect(block.text()).not.toContain('#88')
    wrapper.unmount()
  })
})
