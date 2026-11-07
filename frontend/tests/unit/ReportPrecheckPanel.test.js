import { it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import ReportPrecheckPanel from '../../src/components/ReportPrecheckPanel.vue'

// 预检面板的申报与缴款未匹配提示：有未匹配属期才出现区块；只展示不推定。
const stubs = {
  'el-button': { template: '<button><slot /></button>' },
}

const BASE_PRECHECK = {
  report_type: 'annual',
  period_start: '2026-01-01',
  period_end: '2026-12-31',
  anchor_key: 'annual:2026-01-01:2026-12-31',
  counts: { passed: 1, pending: 0, must_fix: 0, explainable: 0, total: 1 },
  checks: [],
}

const MISMATCH = {
  has_mismatch: true,
  rows_count: 1,
  columns: [
    { key: 'declared', label: '申报快照应缴合计（窗口内各属期）', amount: '87.84', source: '申报快照 #3', note: 'declared_amount_for 口径' },
    { key: 'paid', label: '正式缴款合计', amount: '0.00', source: '窗口内无正式缴款记录', note: 'tax_paid_amount 口径' },
    { key: 'registered', label: '缴款登记合计（未转付款）', amount: '87.76', source: '缴款登记 #7', note: '登记≠过账' },
  ],
  differences: [
    { key: 'income_tax:2026', label: '企业所得税 2026：申报 − 实缴合计', amount: '0.08', explanation: '原因确认前只展示。' },
  ],
  notes: ['小企业资产负债表「应交税费」项目可以反映未交或多交税费；具体差异需结合事实判断，本提示不改报表数字。'],
}

function mountPanel(precheck) {
  return mount(ReportPrecheckPanel, {
    props: { precheck, loading: false },
    global: { stubs, directives: { loading: () => {} } },
  })
}

it('有未匹配属期时显示提示区块：三口径并列、差额与应交税费说明可见', () => {
  const wrapper = mountPanel({ ...BASE_PRECHECK, tax_payment_mismatch: MISMATCH })
  const section = wrapper.find('[data-testid="tax-payment-mismatch"]')
  expect(section.exists()).toBe(true)
  const text = section.text()
  expect(text).toContain('申报与缴款未匹配提示')
  expect(text).toContain('87.84')
  expect(text).toContain('87.76')
  expect(text).toContain('0.08')
  expect(text).toContain('应交税费')
  expect(text).toContain('不改报表数字')
  wrapper.unmount()
})

it('没有未匹配属期时不显示区块，不制造噪音', () => {
  const wrapper = mountPanel({
    ...BASE_PRECHECK,
    tax_payment_mismatch: { ...MISMATCH, has_mismatch: false, differences: [] },
  })
  expect(wrapper.find('[data-testid="tax-payment-mismatch"]').exists()).toBe(false)
  wrapper.unmount()
})
