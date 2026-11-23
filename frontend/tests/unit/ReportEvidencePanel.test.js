import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import ReportEvidencePanel from '../../src/components/ReportEvidencePanel.vue'

vi.mock('../../src/api/reportVersions', () => ({
  attachReportEvidence: vi.fn(), reviewReportEvidence: vi.fn(), declareReportSubmission: vi.fn(),
  recordReportArchive: vi.fn(), downloadReportEvidence: vi.fn(), previewVersionExport: vi.fn(),
  exportVersion: vi.fn(),
}))
// 组件经 enums store 间接引到 api/common.js，后者用 ...exportApi 展开默认导出；
// 只给具名导出会让 default 变 undefined 并抛错，所以默认导出也要给（空对象即可）。
vi.mock('../../src/api/export', () => ({ downloadBlob: vi.fn(), default: {} }))
vi.mock('../../src/utils/errorHandler', () => ({ handleError: () => ({ message: '资料处理失败' }) }))

const version = {
  id: 3, stale: false, evidence: [], confirmed_income_tax_paid: null,
  submission_status: 'user_declared', income_tax_submission_status: 'no_evidence',
  payment_status: 'no_evidence', payment_note: '仅列已核对缴款。',
  external_status_text: '资料已收到 / 外部状态待确认',
  posting_note: '本期存在应缴税款，显示待入账，不手工置位。',
  archive_note: '归档记录是人工登记的外部存储证据，不改变申报、缴款或入账状态。',
  status_chain: [
    { key: 'exported', label: '已导出', state: 'exported', detail: { count: 1, files: [{ filename: '报表.xls' }] } },
    { key: 'submitted', label: '已申报', state: 'declared', detail: { declarations: [{ submitted_on: '2026-10-23', submission_kind: 'financial_report' }] } },
    { key: 'receipt', label: '有回执', state: 'none', detail: {} },
    { key: 'paid', label: '已缴款', state: 'none', detail: {} },
    { key: 'posted', label: '已入账', state: 'pending', detail: { due: [{ amount: '100.00', tax_type: 'vat' }] } },
    { key: 'archived', label: '已归档', state: 'archived_with_difference', detail: { latest: { archived_on: '2026-10-25', storage_location: '归档盘/A' } } },
  ],
  archive_records: [{ evidence_id: 9, archived_on: '2026-10-25', storage_location: '归档盘/A', verification_result: 'mismatch', note: '缺页' }],
}

describe('报表证据面板六态', () => {
  it('六态独立显示，用户声明不说已受理，并显示 A14 待确认文案', () => {
    const wrapper = mount(ReportEvidencePanel, { props: { version }, global: { plugins: [createPinia()], stubs: {
      'el-button': { template: '<button><slot /></button>' }, 'el-input': true, 'el-table': true,
      'el-table-column': true, ReportEvidenceComparisons: true, ReportEvidenceReview: true,
    } } })
    expect(wrapper.get('[data-testid="status-exported"]').text()).toContain('已导出')
    expect(wrapper.get('[data-testid="status-submitted"]').text()).toContain('用户声明已报送，待外部确认')
    expect(wrapper.get('[data-testid="status-submitted"]').text()).not.toContain('已受理')
    expect(wrapper.get('[data-testid="status-receipt"]').text()).toContain('无回执')
    expect(wrapper.get('[data-testid="status-paid"]').text()).toContain('暂无缴款证明')
    expect(wrapper.get('[data-testid="status-posted"]').text()).toContain('待入账')
    expect(wrapper.get('[data-testid="status-posted"]').text()).toContain('应缴 100.00 元')
    expect(wrapper.get('[data-testid="status-archived"]').text()).toContain('有差异')
    expect(wrapper.get('[data-testid="external-status-text"]').text()).toBe('资料已收到 / 外部状态待确认')
    expect(wrapper.get('[data-testid="archive-records"]').text()).toContain('归档盘/A')
    expect(wrapper.text()).toContain('保存归档记录')
    wrapper.unmount()
  })
})
