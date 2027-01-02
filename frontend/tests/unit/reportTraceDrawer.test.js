import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createLedgerPinia,testBinding } from '../support/ledger-pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import ReportTraceDrawer from '../../src/components/ReportTraceDrawer.vue'
import zeroUnknownTrace from './fixtures/reportTraceZeroUnknown.json'
import actualTraceWire from './fixtures/reportTraceNamedWire.json'
import ReportRuleDetail from '../../src/components/ReportRuleDetail.vue'
import { createReportExplanation, getReportTrace, getReportVersionTrace } from '../../src/api/reportFill'
import { getKnowledgeRule } from '../../src/api/knowledge'
import commonApi from '../../src/api/common'
import { useAccountStore } from '../../src/stores/account'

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
  coverage_status: 'complete', status: 'complete',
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
  version_id:null,
  explanation_drafts: [],
  warnings: [], baseline_diff: null,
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
  values: { source_ref_types: ['account_move', 'bank_entry', 'invoice'],
    report_verification: ['confirmed','user_stated','system_query','unverified'] },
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
    global: { stubs, plugins: [createLedgerPinia(), createTestRouter()] },
  })
}

function renderWith(customParams) {
  return mount(ReportTraceDrawer, {
    props: { modelValue: true, params: customParams },
    global: { stubs, plugins: [createLedgerPinia(), createTestRouter()] },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.setItem('currentAccountId', '1')
  commonApi.getEnums.mockResolvedValue(sourceRefEnums)
  getReportTrace.mockResolvedValue(trace)
  createReportExplanation.mockImplementation(async payload=>({id:9,account_id:1,status:'draft',
    anchor_key:payload.anchor_key,target_key:payload.target_key,version_id:payload.version_id??null,warning_id:payload.warning_id??null}))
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
    getReportTrace.mockResolvedValueOnce({...trace,statement:'income_statement',line:{code:'IS-0',row:0,label:'缺折旧'},
      anchor_key:'annual:2026-01-01:2026-12-31',period:'2026-01-01~2026-12-31',
      synthetic_warning:true,amount:null,components:[],status:'unknown',coverage_status:'unknown',
      difference:{amount:null,reason:'内部校验'},unexplained_balance:null,
      unknowns:[{code:'synthetic_warning',item:'缺折旧',message:'不是报表金额',amount:null}],
      source_links:[],comparison:{available:false,reason:'非报表行',component_changes:[],historical:[],readonly:true,note:'只读'},
      warnings:[{id:36,status:'open',field_label:'缺折旧',source_text:'缺真实折旧记录',current_value:null,expected_value:null}]})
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
    }),testBinding)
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
      ...trace, unexplained_balance: '-5.50', coverage_status: 'partial', status: 'partial',
      difference: { amount: '-5.50', reason: '与已保存快照存在差额' },
    })
    const partial = render()
    await flushPromises()
    expect(partial.get('[data-testid="trace-unexplained"]').text()).toContain('有未解释差额')
    expect(partial.get('[data-testid="trace-amount-difference"]').text()).toContain('-5.50 元')
    expect(partial.get('[data-testid="trace-amount-difference"]').text()).toContain('与已保存快照存在差额')
    partial.unmount()

    getReportTrace.mockResolvedValueOnce({
      ...trace, amount: null, unexplained_balance: null, coverage_status: 'unknown', status: 'unknown', components: [],
      difference: { amount: null, reason: null },
    })
    const unknown = render()
    await flushPromises()
    expect(unknown.get('[data-testid="trace-at-a-glance"]').text()).toContain('待确认')
    expect(unknown.get('[data-testid="trace-unexplained"]').text()).toContain('来源待核对')
    expect(unknown.find('[data-testid="trace-amount-difference"]').exists()).toBe(false)
    unknown.unmount()
  })

  it('实际零金额零差额但来源未知的下钻，保存草稿不得宣称全部已解释', async () => {
    // 原件：合成账本真实 GET /api/report-trace（BS-4，2026 三季度）。
    expect(zeroUnknownTrace.coverage_status).toBe('unknown')
    expect(zeroUnknownTrace.status).toBe('unknown')
    expect(zeroUnknownTrace.unexplained_balance).toBe('0.00')
    expect(zeroUnknownTrace.components).toEqual([])
    getReportTrace.mockResolvedValue(zeroUnknownTrace)
    const wrapper = renderWith({ ...params, line: 'BS-4' })
    try {
      await flushPromises()
      expect(getReportTrace).toHaveBeenCalledWith(expect.objectContaining({ line: 'BS-4' }),testBinding)
      expect(wrapper.get('[data-testid="trace-unexplained"]').text()).toContain('来源待核对')
      await wrapper.get('[data-testid="trace-copy-draft"]').trigger('click')
      await flushPromises()
      expect(createReportExplanation).toHaveBeenCalledTimes(1)
      const payload = createReportExplanation.mock.calls[0][0]
      expect(payload.target_key).toBe('balance_sheet:BS-4')
      for (const body of [payload.body_plain, payload.body_markdown]) {
        expect(body).toContain('未解释余额：0.00 元（来源未知，不能视为已解释）')
        expect(body).not.toContain('全部已解释')
        expect(body).toContain('空白或0不代表已经核对')
      }
    } finally {
      wrapper.unmount()
    }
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
    expect(createReportExplanation.mock.calls[0][1]).toEqual(testBinding)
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
      column: 'period_amount',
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
    const wrapper = renderWith({...params,statement:'income_statement',line:'IS-1',column:'period_amount'})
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
            invoice_type: 'special', direction:'out', counterparty_name: '南山有限公司',
            counterparty_role: 'buyer', issue_date: '2026-09-10',
          }],
        },
        {
          label: '进项原材料', amount: '50.00', period: '2026-09-12', account_code: '1403',
          rule_ids: [], tax_rule_ids: [], gap_reason: '',
          sources: [{
            source_type: 'invoice', source_id: '10', display_ref: 'INV-IN',
            amount: '50.00', note: '钢材 × 4', invoice_no: 'INV-IN',
            invoice_type: 'ordinary', direction:'in', counterparty_name: '北山制造厂',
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
      column: 'period_amount',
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
    const wrapper = renderWith({...params,statement:'income_statement',line:'IS-14',column:'period_amount'})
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


const deferredTrace = () => {
  let resolve, reject
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
const nextParams = { ...params, line: 'BS-40' }
const nextTrace = { ...trace, amount: '300.00', line: { code: 'BS-40', label: '当前行', row: 40 } }

describe('数字下钻请求归属', () => {
  it('同账旧行晚到不覆盖当前行，保存草稿只使用当前行', async () => {
    const old = deferredTrace(), current = deferredTrace()
    getReportTrace.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise).mockResolvedValue(nextTrace)
    const wrapper = render()
    await wrapper.setProps({ params: nextParams })
    current.resolve(nextTrace)
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    old.resolve(trace)
    await flushPromises()
    const displayedCode = wrapper.vm.trace.line.code
    await wrapper.get('[data-testid="trace-copy-draft"]').trigger('click')
    await flushPromises()
    expect(createReportExplanation).toHaveBeenCalledTimes(1)
    expect(createReportExplanation.mock.calls[0][0].target_key).toBe('balance_sheet:BS-40')
    expect(displayedCode).toBe('BS-40')
    wrapper.unmount()
  })

  it('旧行读取失败不会结束当前行的加载或覆盖当前成功状态', async () => {
    const old = deferredTrace(), current = deferredTrace()
    getReportTrace.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const wrapper = render()
    await wrapper.setProps({ params: nextParams })
    old.reject(new Error('旧读取失败'))
    await flushPromises()
    expect(wrapper.vm.loading).toBe(true)
    expect(wrapper.vm.error).toBe('')
    current.resolve(nextTrace)
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    expect(wrapper.vm.loading).toBe(false)
    expect(wrapper.vm.error).toBe('')
    wrapper.unmount()
  })

  it('切账清空旧行并丢弃进行中的旧响应，不自动将旧参数用于新账', async () => {
    const old = deferredTrace()
    getReportTrace.mockReturnValueOnce(old.promise)
    const wrapper = render()
    useAccountStore(wrapper.vm.$pinia).currentAccountId = '2'
    await flushPromises()
    old.resolve(trace)
    await flushPromises()
    expect(wrapper.vm.trace).toBeNull()
    expect(wrapper.vm.loading).toBe(false)
    expect(wrapper.find('[data-testid="trace-copy-draft"]').exists()).toBe(false)
    expect(getReportTrace).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('旧版本下钻晚到不覆盖当前实时行', async () => {
    const old = deferredTrace()
    getReportVersionTrace.mockReturnValueOnce(old.promise)
    getReportTrace.mockResolvedValueOnce(nextTrace)
    const wrapper = renderWith({ ...params, version_id: 7 })
    await wrapper.setProps({ params: nextParams })
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    old.resolve(trace)
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    wrapper.unmount()
  })

  it('复制完成前切换下钻目标，不把旧保存回执发布给新行或触发重载', async () => {
    const saved = deferredTrace()
    createReportExplanation.mockReturnValueOnce(saved.promise)
    getReportTrace.mockResolvedValueOnce(trace).mockResolvedValueOnce(nextTrace)
    const wrapper = render()
    await flushPromises()
    await wrapper.get('[data-testid="trace-copy-draft"]').trigger('click')
    expect(createReportExplanation.mock.calls[0][0].target_key).toBe('balance_sheet:BS-39')
    await wrapper.setProps({ params: nextParams })
    await flushPromises()
    saved.resolve({ id: 12, status: 'draft' })
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    expect(wrapper.emitted('saved')).toBeUndefined()
    expect(getReportTrace).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('关闭时清空已读行；重新打开才读取实际目标', async () => {
    getReportTrace.mockResolvedValueOnce(trace).mockResolvedValueOnce(nextTrace)
    const wrapper = render()
    await flushPromises()
    await wrapper.setProps({ modelValue: false })
    expect(wrapper.vm.trace).toBeNull()
    expect(wrapper.find('[data-testid="trace-copy-draft"]').exists()).toBe(false)
    await wrapper.setProps({ params: nextParams })
    expect(getReportTrace).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    expect(wrapper.vm.trace.line.code).toBe('BS-40')
    expect(getReportTrace).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('卸载后不发布迟到的响应', async () => {
    const old = deferredTrace()
    getReportTrace.mockReturnValueOnce(old.promise)
    const wrapper = render()
    const vm = wrapper.vm
    wrapper.unmount()
    old.resolve(trace)
    await flushPromises()
    expect(vm.trace).toBeNull()
  })
})

it.each([
  ['id',undefined],['account_id',2],['anchor_key','monthly:2026-09-01:2026-09-30'],
  ['version_id',8],['target_key','balance_sheet:BS-40'],['warning_id',9],['status','confirmed'],
])('复制后错误草稿回执字段%s不能宣称已保存或刷新当前说明',async(field,value)=>{
  createReportExplanation.mockResolvedValueOnce({id:12,account_id:1,anchor_key:params.anchor_key,
    version_id:null,target_key:'balance_sheet:BS-39',warning_id:null,status:'draft',[field]:value})
  const wrapper=render()
  try{
    await flushPromises()
    await wrapper.get('[data-testid="trace-copy-draft"]').trigger('click')
    await flushPromises()
    expect(createReportExplanation).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('saved')).toBeUndefined()
    expect(getReportTrace).toHaveBeenCalledTimes(1)
    expect(wrapper.vm.error).toContain('保存回执与当前账本或说明目标不一致')
  }finally{wrapper.unmount()}
})

describe('真实下钻回包必须归属当前目标',()=>{
  it('同一次实时请求却返回另一行，不能显示金额或复制其他行草稿',async()=>{
    getReportTrace.mockResolvedValueOnce({...trace,version_id:null,line:{code:'BS-40',row:40,label:'不是选择的行'}})
    const w=render()
    try{
      await flushPromises()
      expect(w.vm.trace).toBeNull()
      expect(w.find('[data-testid="trace-copy-draft"]').exists()).toBe(false)
      await w.vm.$.setupState.copyToDraft()
      expect(createReportExplanation).not.toHaveBeenCalled()
    }finally{w.unmount()}
  })
  it('固定版本请求却返回另一版本，不能把另一份原件当当前行',async()=>{
    getReportVersionTrace.mockResolvedValueOnce({...trace,version_id:8})
    const w=renderWith({...params,version_id:7})
    try{
      await flushPromises()
      expect(w.vm.trace).toBeNull()
      expect(w.find('[data-testid="trace-copy-draft"]').exists()).toBe(false)
      await w.vm.$.setupState.copyToDraft()
      expect(createReportExplanation).not.toHaveBeenCalled()
    }finally{w.unmount()}
  })
})


it.each([
  ['statement','income_statement'],['column','start_amount'],
  ['anchor_key','monthly:2026-09-01:2026-09-30'],['version_id',9],
])('实时下钻回包错%s不能展示，并可重选正确原件',async(field,value)=>{
  getReportTrace.mockResolvedValueOnce({...trace,[field]:value})
  const w=render()
  try{
    await flushPromises()
    expect(w.vm.trace).toBeNull()
    expect(w.vm.error).toContain('所选期间、版本或行列不一致')
    getReportTrace.mockResolvedValueOnce(trace)
    await w.vm.$.setupState.load();await flushPromises()
    expect(w.vm.trace.line.code).toBe('BS-39')
    expect(getReportTrace).toHaveBeenLastCalledWith(expect.objectContaining(params),testBinding)
  }finally{w.unmount()}
})
it('同一真实账套、固定版本及行列的响应正常发布并可生成该版本草稿',async()=>{
  getReportVersionTrace.mockResolvedValue({...trace,version_id:7,components:[],snapshot_sources:[],
    status:'unknown',coverage_status:'unknown',difference:{amount:null,reason:'原版本未固化组成项'},unexplained_balance:null,
    unknowns:[{code:'historical_components_unavailable',item:'其他应付款',message:'原版本组成项待核',amount:null}],
    comparison:{...trace.comparison,component_changes:[],attribution_status:'pending',unexplained_change:null}})
  const w=renderWith({...params,version_id:7})
  try{
    await flushPromises()
    expect(w.vm.trace.version_id).toBe(7)
    expect(getReportVersionTrace).toHaveBeenCalledWith(7,expect.objectContaining({statement:params.statement,line:params.line,column:params.column}),testBinding)
    await w.vm.$.setupState.copyToDraft();await flushPromises()
    expect(createReportExplanation).toHaveBeenCalledWith(expect.objectContaining({version_id:7,target_key:'balance_sheet:BS-39'}),testBinding)
    expect(w.emitted('saved')).toBeTruthy()
  }finally{w.unmount()}
})

describe('严格下钻回读事实，不把缺值当作已核对',()=>{
 const savedTrace={...trace,version_id:7,coverage_status:'unknown',status:'unknown',components:[],
   difference:{amount:null,reason:'原版本未固化完整组成项'},unexplained_balance:null,
   unknowns:[{code:'historical_components_unavailable',item:'其他应付款',amount:null,message:'未固化完整逐笔组成'}],
   snapshot_sources:[{source_type:'account_move',source_id:'1',amount:null,
     source_basis:'saved_snapshot',display_ref_basis:'current_locator_only',display_ref:'记-真实合成原券'}],
   comparison:{...trace.comparison,component_changes:[],attribution_status:'pending',unexplained_change:null}}
 const without=(row,key)=>{const copy={...row};delete copy[key];return copy}
 it.each([
    ['缺覆盖字段',without(trace,'coverage_status')],
    ['覆盖互相矛盾',{...trace,status:'unknown'}],
    ['假零差额',{...trace,unexplained_balance:false}],
    ['缺未知项',without(trace,'unknowns')],
    ['缺警告',without(trace,'warnings')],
    ['缺构成来源',{...trace,components:[without(trace.components[0],'sources')]}],
    ['比较金额类型错误',{...trace,comparison:{...trace.comparison,change_amount:false}}],
    ['缺历史比较行',{...trace,comparison:without(trace.comparison,'historical')}],
    ['缺可计算规则真实事实值',{...trace,rules:[{...trace.rules[0],case_judgement:{
      ...trace.rules[0].case_judgement,status:'applicable',facts:[{label:'当前实际账簿金额'}]}}]}],
 ])('%s不得发布或复制说明；实际合法回读才恢复',async(_name,invalid)=>{
    getReportTrace.mockResolvedValueOnce(invalid)
    const w=render()
    try{
      await flushPromises()
      expect(w.vm.trace).toBeNull()
      expect(w.find('[data-testid="trace-at-a-glance"]').exists()).toBe(false)
      expect(w.find('[data-testid="trace-copy-draft"]').exists()).toBe(false)
      await w.vm.$.setupState.copyToDraft()
      expect(createReportExplanation).not.toHaveBeenCalled()
      getReportTrace.mockResolvedValueOnce(trace)
      await w.vm.$.setupState.load();await flushPromises()
      expect(w.vm.trace.line.code).toBe('BS-39')
      expect(w.get('[data-testid="trace-unexplained"]').text()).toContain('组成项已对上')
    }finally{w.unmount()}
 })
 it('保存版本缺快照来源字段不能把未知误作空；实际null贡献按历史未知展示',async()=>{
    getReportVersionTrace.mockResolvedValueOnce(without(savedTrace,'snapshot_sources'))
    const w=renderWith({...params,version_id:7})
    try{
      await flushPromises();expect(w.vm.trace).toBeNull()
      await w.vm.$.setupState.copyToDraft();expect(createReportExplanation).not.toHaveBeenCalled()
      getReportVersionTrace.mockResolvedValueOnce(savedTrace)
      await w.vm.$.setupState.load();await flushPromises()
      expect(w.vm.trace.version_id).toBe(7)
      expect(w.get('[data-testid="trace-snapshot-sources"]').text()).toContain('记-真实合成原券')
      expect(w.get('[data-testid="trace-unexplained"]').text()).toContain('来源待核对')
      expect(w.vm.trace.snapshot_sources[0].amount).toBeNull()
    }finally{w.unmount()}
 })
 it('组件缺真实验证字段只能形成未验证草稿来源，不擅自认可system_query',async()=>{
    const source=without(trace.components[0].sources[0],'verification')
    const actual={...trace,source_links:[],components:[{...trace.components[0],sources:[source]}]}
    getReportTrace.mockResolvedValue(actual)
    const w=render()
    try{
      await flushPromises();expect(w.vm.trace.line.code).toBe('BS-39')
      await w.vm.$.setupState.copyToDraft()
      const ref=createReportExplanation.mock.calls[0][0].source_refs.find(row=>row.source_id==='1')
      expect(ref.verification).toBe('unverified')
    }finally{w.unmount()}
 })
})

// Raw synthetic HTTP envelopes from test_report_trace_named_wire.py, retained
// verbatim to verify the real child components against actual source variants.
it.each(Object.entries(actualTraceWire))('真实下钻HTTP原始回包 %s 经组件严格边界并保原事实',async(kind,raw)=>{
  const request={anchor_key:raw.anchor_key,statement:raw.statement,line:raw.line.code,column:raw.column,
    ...(raw.version_id===null?{}:{version_id:raw.version_id}),
    ...(raw.synthetic_warning?{warning_id:raw.warnings[0].id}:{})}
  const api=raw.version_id===null?getReportTrace:getReportVersionTrace
  api.mockResolvedValueOnce(raw)
  const w=renderWith(request)
  try{
    await flushPromises()
    expect(w.vm.error).toBe('')
    expect(w.vm.trace).toEqual(raw)
    expect(w.get('[data-testid="trace-report-period"]').text()).toContain(raw.period.replace('~',' 至 '))
    expect(w.vm.trace.unexplained_balance).toBe(raw.unexplained_balance)
    if(kind==='live'){
      expect(w.text()).toContain('组成项已对上')
      expect(w.text()).toContain('200.00')
    }else if(kind==='saved'){
      expect(w.text()).toContain('来源待核对')
      expect(w.get('[data-testid="trace-comparison-historical"]').text()).toContain('92.87')
    }else if(kind==='warning'){
      expect(w.text()).toContain('待确认')
      expect(w.text()).toContain(raw.warnings[0].source_text)
    }else if(kind==='prior'){
      expect(w.text()).toContain(raw.comparison.reason)
    }else if(kind==='invoice_live'){
      const block=w.get('[data-testid="trace-invoice-list"]')
      expect(block.text()).toContain('发票清单（2 张）')
      for(const part of raw.components)for(const ref of part.sources.filter(source=>source.source_type==='invoice')){
        expect(block.text()).toContain(ref.counterparty_name)
        expect(block.text()).toContain(ref.note)
        expect(block.text()).toContain(ref.amount)
        expect(block.text()).toContain(ref.issue_date)
      }
      expect(w.text()).toContain(raw.baseline_diff.reason)
    }else if(kind==='invoice_saved'){
      const links=w.get('[data-testid="trace-row-source-links"]')
      expect(links.text()).toContain('INV-212-0')
      expect(links.text()).toContain('INV-212-1')
      expect(w.find('[data-testid="trace-invoice-list"]').exists()).toBe(false)
      expect(w.text()).toContain('来源待核对')
    }else if(kind==='historical_baseline'){
      expect(w.text()).toContain('基准决定 #'+raw.baseline_diff.baseline_decision_id)
      expect(w.text()).toContain(raw.baseline_diff.reason)
      expect(w.text()).toContain('来源待核对')
    }else if(kind==='conflicting_rules'){
      expect(w.text()).toContain('规则有待核对')
      expect(w.text()).toContain(raw.rules[0].gap_reason)
    }
    expect(createReportExplanation).not.toHaveBeenCalled()
  }finally{w.unmount()}
})

it('实际HTTP冲突规则是待核证据，不请求不存在的RULE-CONFLICT知识原件或提交伪规则引用',async()=>{
 const raw=actualTraceWire.conflicting_rules
 const request={anchor_key:raw.anchor_key,statement:raw.statement,line:raw.line.code,column:raw.column}
 getReportTrace.mockResolvedValue(raw)
 const w=renderWith(request)
 try{
   await flushPromises()
   expect(w.vm.trace.amount).toBe('201.00')
   await w.vm.$.setupState.onDetailChange(['detail']);await flushPromises()
   expect(getKnowledgeRule.mock.calls.some(([id])=>id==='RULE-CONFLICT')).toBe(false)
   expect(w.text()).toContain(raw.rules[0].gap_reason)
   await w.vm.$.setupState.copyToDraft()
   const payload=createReportExplanation.mock.calls[0][0]
   expect(payload.rule_ids).not.toContain('RULE-CONFLICT')
   expect(payload.body_plain).toContain(raw.rules[0].gap_reason)
   expect(payload.body_markdown).toContain(raw.rules[0].gap_reason)
 }finally{w.unmount()}
})

it.each(['baseline','invoice','conflict'])('真实附加分支 %s 缺关键身份/事实不能成功发布或复制',async(kind)=>{
 const raw=kind==='conflict'?actualTraceWire.conflicting_rules:actualTraceWire.invoice_live
 const bad=JSON.parse(JSON.stringify(raw))
 if(kind==='baseline')delete bad.baseline_diff.baseline_decision_id
 if(kind==='invoice')delete bad.components[0].sources[0].counterparty_role
 if(kind==='conflict')delete bad.rules[0].gap_reason
 const request={anchor_key:raw.anchor_key,statement:raw.statement,line:raw.line.code,column:raw.column}
 getReportTrace.mockResolvedValueOnce(bad)
 const w=renderWith(request)
 try{
   await flushPromises();expect(w.vm.trace).toBeNull()
   await w.vm.$.setupState.copyToDraft();expect(createReportExplanation).not.toHaveBeenCalled()
   getReportTrace.mockResolvedValueOnce(raw)
   await w.vm.$.setupState.load();await flushPromises()
   expect(w.vm.trace).toEqual(raw)
 }finally{w.unmount()}
})

it.each(['missing-domain','unknown-verification'])('来源核验值 %s 必须以真实下发词表为准',async(kind)=>{
  if(kind==='missing-domain'){
    const values={...sourceRefEnums.values};delete values.report_verification
    commonApi.getEnums.mockResolvedValue({...sourceRefEnums,values})
  }else{
    const a=actualTraceWire.live
    getReportTrace.mockResolvedValueOnce({...a,components:a.components.map(part=>({...part,
      sources:part.sources.map(source=>({...source,verification:'invalid-wire-verification'}))}))})
  }
  const w=render()
  try{
    await flushPromises()
    expect(w.vm.trace).toBeNull()
    await w.vm.$.setupState.copyToDraft();expect(createReportExplanation).not.toHaveBeenCalled()
  }finally{w.unmount()}
})
