import { describe, expect, it } from 'vitest'
import {
  buildTraceDraftPayload, buildTraceParams, componentTaxText, extractRuleWhy,
  fillSourceText, reportTraceAmount, reportTraceTitle, ruleImpactText, sourceRefLabel,
  traceComparisonLines, traceComparisonSummary, traceSourceSummary, unexplainedBalanceText,
} from '../../src/utils/reportFill'

const sampleTrace = {
  amount: '200.00',
  unit: '元',
  period: '2026-09-01~2026-09-30',
  statement: 'balance_sheet',
  statement_label: '资产负债表（会小企01表）',
  line: { code: 'BS-39', label: '其他应付款', row: 39 },
  column: 'end_amount',
  formula: '其他应付款 200.00',
  components: [{
    label: '其他应付款', amount: '200.00', period: '2026-09-10', account_code: '2241',
    rule_ids: ['ACC-GL-2241', 'TAX-VAT-TEST'], tax_rule_ids: ['TAX-VAT-TEST'],
    gap_reason: '',
    sources: [{
      source_type: 'account_move', source_id: '1', verification: 'system_query',
      amount: '200.00', period: '2026-09-10', note: '房租付款',
    }],
  }],
  unexplained_balance: '0.00',
  coverage_status: 'complete', status: 'complete',
  unknowns: [],
  rules: [
    { id: 'ACC-GL-2241', title: '其他应付款列示', status: 'active', gap_reason: '',
      targets: [{ target_type: 'account', target_key: '2241' }] },
    { id: 'TAX-VAT-TEST', title: '增值税规则', status: 'active', gap_reason: '',
      targets: [{ target_type: 'tax_type', target_key: 'vat' }] },
    { id: 'RULE-PENDING', title: '规则待补充', status: 'missing', gap_reason: '历史规则待补充' },
  ],
  tax_rule_ids: ['TAX-VAT-TEST'],
  source_summary: '其他应付款 200.00（房租付款）',
  source_links: [{
    id: 1, source_type: 'account_move', source_id: '1', role: 'evidence',
    amount: '200.00', period: '2026-09-10', verification: 'system_query', note: '行级凭证',
  }],
  anchor_key: 'quarterly:2026-07-01:2026-09-30',
  version_id: 5,
  explanation_drafts: [],
  comparison: {
    available: true,
    basis: 'year_start',
    basis_label: '期末 vs 年初',
    current_label: '期末',
    prior_label: '年初',
    current_period: '2026-07-01~2026-09-30',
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
    component_change_total: '50.00',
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

describe('报表页数字下钻工具', () => {
  it('点击报表单元格时带表名、行次、列和锚点', () => {
    const params = buildTraceParams('balance_sheet', { line_no: 4 }, 'end_amount',
      'quarterly:2026-07-01:2026-09-30')
    expect(params).toEqual({
      anchor_key: 'quarterly:2026-07-01:2026-09-30',
      statement: 'balance_sheet',
      line: 'BS-4',
      column: 'end_amount',
    })
  })

  it('抽屉标题显示表名、行次、列和期间', () => {
    const title = reportTraceTitle({
      statement: 'income_statement',
      line: { row: 1, label: '一、营业收入', code: 'IS-1' },
      column: 'period_amount',
      period: '2026-07-01~2026-09-30',
    })
    expect(title).toBe('利润表（会小企02表） · 第1行 一、营业收入 · 本期 · 2026-07-01~2026-09-30')
    expect(reportTraceTitle(null)).toBe('数字下钻')
  })

  it('照填清单无行级来源时显示来源说明，不写成 0', () => {
    expect(fillSourceText({
      value_status: 'known', source_summary: '报表汇总，无逐笔来源', source_links: [],
    })).toBe('报表汇总，无逐笔来源')
    expect(fillSourceText({
      value_status: 'known', source_summary: '凭证收入（2026-09-10）',
      source_links: [{ source_type: 'account_move', source_id: 1 }],
    })).toBe('凭证收入（2026-09-10）')
    expect(fillSourceText({
      value_status: 'pending', source_summary: '待确认', source_links: [],
    })).toBe('待确认')
  })

  it('没有组成项时金额不显示成 0', () => {
    expect(reportTraceAmount({
      amount: '0.00', coverage_status: 'unknown', components: [],
    })).toBe('待确认')
    expect(reportTraceAmount({
      amount: '0.00', coverage_status: 'complete', components: [{ amount: '0.00' }],
    })).toBe('0.00')
    expect(reportTraceAmount(null)).toBe('待确认')
  })
})

describe('数字解释与说明草稿工具', () => {
  it('摘要优先使用后端一行来源；没有组成项时不把空白当 0', () => {
    expect(traceSourceSummary(sampleTrace)).toBe('其他应付款 200.00（房租付款）')
    expect(traceSourceSummary({ components: [], source_links: [] })).toBe('无逐笔来源')
    expect(traceSourceSummary({
      source_links: [{ source_type: 'account_move', note: '行级来源' }],
    })).toBe('行级来源：行级来源')
  })

  it('未解释余额单列，未知不显示为 0', () => {
    expect(unexplainedBalanceText({ unexplained_balance: null })).toContain('待确认')
    expect(unexplainedBalanceText(sampleTrace)).toContain('全部已解释')
    // 旧字段名、缺覆盖事实、空组成项、部分覆盖或矛盾的两个状态，均不等于已解释。
    for (const trace of [
      { unexplained_balance: '0.00' },
      { ...sampleTrace, coverage: 'complete', coverage_status: undefined, status: undefined },
      { ...sampleTrace, coverage_status: 'unknown', status: 'unknown', components: [] },
      { ...sampleTrace, coverage_status: undefined, status: 'unknown' },
      { ...sampleTrace, coverage_status: 'complete', status: 'unknown' },
      { ...sampleTrace, coverage_status: 'unknown', status: 'complete' },
      { ...sampleTrace, coverage_status: 'partial', status: 'partial' },
      { ...sampleTrace, components: [] },
    ]) {
      expect(unexplainedBalanceText(trace)).toContain('来源未知，不能视为已解释')
      expect(unexplainedBalanceText(trace)).not.toContain('全部已解释')
    }
    expect(unexplainedBalanceText({ ...sampleTrace, coverage_status: undefined })).toContain('全部已解释')
    expect(unexplainedBalanceText({ ...sampleTrace, status: undefined })).toContain('全部已解释')
    expect(unexplainedBalanceText({ unexplained_balance: '12.34' }))
      .toContain('单列，不并入组成项合计')
  })

  it('“为什么放这里”只取规则正文中的列示/计入语句，没有就返回空由页面显示规则未说明', () => {
    expect(extractRuleWhy('其他应付款列示个人垫付形成的负债。')).toContain('列示个人垫付')
    expect(extractRuleWhy('本科目核算应付未付的款项。')).toBe('')
    expect(extractRuleWhy('')).toBe('')
  })

  it('“填错影响”只按规则 links 的目标推导，不编造', () => {
    // 知识规则税种标签来自 /api/enums 的 knowledge_tax_type；最小 fixture，
    // 不复制生产标签表——只证明取值器接到 enums，不证明文案本身。
    const enums = { labels: { knowledge_tax_type: { vat: '增值税' } } }
    const text = ruleImpactText([
      { target_type: 'report_line', target_key: 'balance_sheet:39' },
      { target_type: 'account', target_key: '2241' },
      { target_type: 'tax_type', target_key: 'vat' },
    ], enums)
    expect(text).toContain('资产负债表第39行')
    expect(text).toContain('科目 2241')
    expect(text).toContain('税种 增值税')
    expect(ruleImpactText([])).toBe('规则未关联目标，无法推导填错影响')
  })

  it('税种规则缺失时显示口径待核实，不推定', () => {
    expect(componentTaxText({ tax_rule_ids: ['TAX-VAT-TEST'] }, sampleTrace))
      .toContain('已引用税种规则')
    expect(componentTaxText({}, { tax_rule_ids: ['TAX-VAT-TEST'] }))
      .toContain('本行税种规则')
    expect(componentTaxText({}, { tax_rule_ids: [] })).toContain('口径待核实')
  })

  it('复制到说明草稿生成 target-only 草稿并带 rule_ids/来源链接', () => {
    const payload = buildTraceDraftPayload(sampleTrace)
    expect(payload.target_key).toBe('balance_sheet:BS-39')
    expect(payload.anchor_key).toBe('quarterly:2026-07-01:2026-09-30')
    expect(payload.version_id).toBe(5)
    expect(payload.rule_ids).toEqual(['ACC-GL-2241', 'TAX-VAT-TEST'])
    expect(payload.body_plain).toContain('报表金额：200.00 元')
    expect(payload.body_plain).toContain('未解释余额：0.00 元（全部已解释）')
    expect(payload.body_plain).toContain('ACC-GL-2241')
    expect(payload.body_plain).not.toContain('RULE-PENDING')
    expect(payload.body_plain).toContain('变化解释：')
    expect(payload.body_plain).toContain('期末 200.00 元，年初 150.00 元，变化 50.00 元')
    expect(payload.body_plain).toContain('历史衔接差异，不进入本期利润')
    expect(payload.source_refs.some(ref =>
      ref.source_type === 'account_move' && ref.note.includes('房租付款'))).toBe(true)
    expect(payload.source_refs.some(ref =>
      ref.source_type === 'report_version' && ref.source_id === '5')).toBe(true)
  })

  it('变化摘要说明增减、上期来源和归因待补充', () => {
    expect(traceComparisonSummary(sampleTrace))
      .toBe('期末比年初增加 50.00 元（年初来源：报表年初列）；组成项变化 1 项')
    expect(traceComparisonSummary({
      comparison: {
        available: true, current_label: '本期', prior_label: '上期',
        change_amount: '0.00', change_direction: 'unchanged',
        prior_source_label: '实时重算', attribution_status: 'pending',
        component_changes: [],
      },
    })).toBe('本期与上期持平（上期来源：实时重算）；变化归因待补充')
    expect(traceComparisonSummary({
      comparison: { available: false, reason: '上年列不与本期/上期比较' },
    })).toBe('上年列不与本期/上期比较')
  })

  it('变化解释写进说明草稿时单列组成项变化与历史三列差异', () => {
    const lines = traceComparisonLines(sampleTrace)
    const text = lines.join('\n')
    expect(text).toContain('组成项变化：其他应付款 150.00 元 → 200.00 元（变化 50.00 元）')
    expect(text).toContain('未解释变化：0.00 元')
    expect(text).toContain('external 92.87 元')
    expect(text).toContain('历史衔接差异，不进入本期利润')
  })

  it('没有组成项和规则时，草稿写明规则待补充与无逐笔组成项', () => {
    const trace = {
      amount: '0.00', unit: '元', period: '2026-09-01~2026-09-30',
      statement: 'balance_sheet', statement_label: '资产负债表（会小企01表）',
      line: { code: 'BS-5', label: '预付账款', row: 5 }, column: 'end_amount',
      components: [], unexplained_balance: '0.00', unknowns: [],
      rules: [{ id: 'RULE-PENDING', status: 'missing', gap_reason: '该行规则待补充' }],
      anchor_key: 'monthly:2026-09-01:2026-09-30',
    }
    const payload = buildTraceDraftPayload(trace)
    expect(payload.target_key).toBe('balance_sheet:BS-5')
    expect(payload.rule_ids).toEqual([])
    expect(payload.body_plain).toContain('规则待补充：该行规则待补充')
    expect(payload.body_plain).toContain('无逐笔组成项（不能当作 0）')
    expect(payload.body_plain).toContain('来源未知，不能视为已解释')
    expect(payload.body_markdown).not.toContain('全部已解释')
    expect(payload.version_id).toBeUndefined()
  })
})

describe('说明草稿来源类型', () => {
  const enums = { labels: { source_ref_types: { bank_entry: '银行流水' } } }
  const cashFlowTrace = {
    amount: '300.00', unit: '元', period: '2026-09-01~2026-09-30',
    statement: 'cash_flow_statement', statement_label: '现金流量表（会小企03表）',
    line: { code: 'CF-1', label: '销售产成品收到的现金', row: 1 },
    column: 'period_amount', components: [{
      label: '销售产成品收到的现金', amount: '300.00', sources: [{
        source_type: 'bank_entry', source_id: '1', period: '2026-09-12',
      }],
    }], unexplained_balance: '0.00', unknowns: [], rules: [],
    anchor_key: 'quarterly:2026-07-01:2026-09-30',
  }

  it('来源类型原样透传后端取值，不再在前端改名', () => {
    const payload = buildTraceDraftPayload(cashFlowTrace, { enums })
    expect(payload.source_refs[0].source_type).toBe('bank_entry')
    expect(payload.source_refs[0].source_id).toBe('1')
    expect(payload.body_plain).toContain('银行流水')
  })

  it('组成项没有备注时显示枚举下发的中文名，不露内部编码', () => {
    expect(traceSourceSummary(cashFlowTrace, enums)).toContain('银行流水')
    expect(traceSourceSummary(cashFlowTrace, enums)).not.toContain('bank_entry')
  })

  it('词汇表外的写法与未下发的枚举都只剩中性的「来源」', () => {
    expect(sourceRefLabel('bank_txn', enums)).toBe('来源')
    expect(sourceRefLabel('bank_entry', null)).toBe('来源')
  })
})
