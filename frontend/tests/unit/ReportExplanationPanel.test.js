import { describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import ReportExplanationPanel from '../../src/components/ReportExplanationPanel.vue'

vi.mock('../../src/api/common', () => ({ default: {
  getEnums: vi.fn().mockResolvedValue({
    values: { report_explanation_status: ['draft', 'confirmed', 'archived'] },
    labels: { report_explanation_status: { draft: '草稿', confirmed: '已确认', archived: '已归档' } },
  }),
} }))

vi.mock('../../src/api/reportFill', () => ({
  archiveReportExplanation: vi.fn(),
  confirmReportExplanation: vi.fn(),
  updateReportExplanation: vi.fn(),
}))

const targetOnlyDraft = {
  id: 9,
  title: '资产负债表第36行 应交税费（期末）数字解释',
  target_key: 'balance_sheet:BS-36',
  warning_id: null,
  status: 'draft',
  revision: 1,
  body_plain: '报表金额 150.00 元；未解释余额 0.00 元。',
  created_at: '2026-10-29T10:00:00',
  confirmed_at: null,
}

const incomeDraft = {
  ...targetOnlyDraft,
  id: 10,
  title: '利润表第15行 管理费用（本年累计）数字解释',
  target_key: 'income_statement:IS-15',
}

describe('说明草稿页', () => {
  it('显示来自数字下钻的 target-only 草稿、定位和可确认操作', async () => {
    const wrapper = mount(ReportExplanationPanel, {
      props: { explanations: [targetOnlyDraft, incomeDraft], warnings: [] },
      global: { plugins: [ElementPlus, createPinia()] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('说明草稿')
    expect(wrapper.text()).toContain('资产负债表 · BS-36')
    expect(wrapper.text()).toContain('利润表 · IS-15')
    expect(wrapper.text()).not.toContain('balance_sheet:BS-36')
    expect(wrapper.text()).not.toContain('income_statement:IS-15')
    expect(wrapper.text()).toContain('应交税费')
    expect(wrapper.text()).toContain('草稿')
    expect(wrapper.text()).toContain('确认')
    expect(wrapper.text()).toContain('归档')
    expect(wrapper.find('[data-testid="report-explanation-panel"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('没有草稿时提示可从警告工作台或数字下钻生成', () => {
    const wrapper = mount(ReportExplanationPanel, {
      props: { explanations: [], warnings: [] },
      global: { plugins: [ElementPlus, createPinia()] },
    })
    expect(wrapper.text()).toContain('可在警告工作台或数字下钻中生成')
    wrapper.unmount()
  })
})
