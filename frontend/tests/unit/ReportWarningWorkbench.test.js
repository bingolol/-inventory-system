import { describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import ReportWarningWorkbench from '../../src/components/ReportWarningWorkbench.vue'

const warning = {
  id: 36,
  status: 'open',
  category: 'must_fix',
  row_code: 'IS-0',
  field_label: '联想Q7显示器',
  column_code: 'end_amount',
  unit: '元',
  period_start: '2026-01-01',
  period_end: '2026-12-31',
  source: 'internal_check',
  source_text: '缺少折旧流水：2026-07、2026-08；请审阅资产并通过正式计提入口处理',
  source_url: '',
  source_date: '',
  check_code: 'missing_depreciation',
  current_value: null,
  expected_value: null,
  decision: null,
  decision_revision: 0,
  suggested_category: 'must_fix',
  suggestion_reason: '系统建议',
  source_links: [],
}

describe('警告工作台中文定位与下钻', () => {
  it('检查码显示中文，下钻参数带 warning_id', async () => {
    const wrapper = mount(ReportWarningWorkbench, {
      props: {
        warnings: [warning],
        report: { report_type: 'annual', period_start: '2026-01-01', period_end: '2026-12-31', rows: [] },
      },
      global: { plugins: [ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('折旧缺期')
    expect(wrapper.text()).not.toContain('missing_depreciation')

    const drill = wrapper.findAll('button').find(button => button.text() === '下钻')
    expect(drill).toBeTruthy()
    await drill.trigger('click')
    const payload = wrapper.emitted('open-trace')[0][0]
    expect(payload.warning_id).toBe(36)
    expect(payload.line).toBe('IS-0')
    wrapper.unmount()
  })
})
