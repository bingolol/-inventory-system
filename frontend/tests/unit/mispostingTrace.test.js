import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import ReconciliationChecks from '../../src/components/ReconciliationChecks.vue'
import ReportTraceSources from '../../src/components/ReportTraceSources.vue'

const routerPush = vi.fn()
const routerResolve = vi.fn((loc) => ({
  href: `${loc.path}?tab=${loc.query?.tab || ''}&move_id=${loc.query?.move_id || ''}`,
}))
vi.mock('vue-router', () => ({
  useRouter: () => ({ push: routerPush, resolve: routerResolve }),
}))

function mountChecks(summary) {
  return mount(ReconciliationChecks, {
    props: { summary },
    global: {
      plugins: [createPinia()],
      stubs: {
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
      },
    },
  })
}

function businessRow(overrides = {}) {
  return {
    key: 'business_reconciliation',
    label: '业务核对',
    state: 'differences_found',
    state_label: '有差异',
    has_differences: true,
    has_pending: true,
    run: true,
    summary: { total: 1, differences: 1, pending: 0 },
    confirmed_errors: [],
    pending_classification: [],
    history_errors: [],
    history_resolved: [],
    ...overrides,
  }
}

function summaryWith(row, release = { ready: false, blocking_enabled: true, blockers: [] }) {
  return {
    check: 'reconciliation_summary',
    checks: [row],
    observation: null,
    release_conditions: release,
  }
}

const pendingHistoryItem = {
  key: 'inventory:inventory_gl_value:ledger:1',
  round: 1,
  category: 'inventory_gl_value',
  category_label: '总账存货',
  root_cause: 'inventory_gl_mismatch',
  root_cause_label: '存货应有数与总账不符',
  blocking_condition: 'unexplained_internal_difference',
  blocking_condition_label: '未解释的内部差异',
  first_anomaly_month: '2026-06',
  last_confirmed_month: '2026-06',
  last_confirmed_amount: '20.00',
  current_difference_amount: null,
  last_seen_month: '2026-07',
  lifecycle: 'unreviewed',
  unreviewed_reason: '7 月采购入库成本待核（采购单 PO-7 缺抵扣状态）',
  source_document: {
    kind: 'ledger', kind_label: '总账', id: 1, no: '总账',
    route: '/finance/books', route_label: '总账凭证',
  },
  handling_entry: {
    entries: [
      { label: '查看总账凭证', route: '/finance/books' },
      { label: '查看库存明细', route: '/inventory' },
    ],
  },
}

const resolvedItem = {
  key: 'inventory:inventory_gl_value:ledger:1',
  round: 1,
  category: 'inventory_gl_value',
  category_label: '总账存货',
  root_cause_label: '存货应有数与总账不符',
  cleared_in_month: '2026-07',
  corrected_in_month: '2026-07',
  resolution_evidence: {
    basis: 'object_evidence',
    evidence_identity: 'independent',
    outcome: 'matched',
    expected: '9900.00',
    actual: '9900.00',
    as_of: '2026-07-31',
    scope: '总账存货与库存应有数独立核对',
    conclusion: '已由正式冲红更正',
    object: { key: 'inventory:inventory_gl_value:ledger:1' },
    affected_months: ['2026-06', '2026-07'],
  },
  source_document: {
    kind: 'ledger', route: '/finance/books', route_label: '总账凭证', no: '总账',
  },
}

describe('错账追踪页面（#499）', () => {
  beforeEach(() => {
    routerPush.mockReset()
    routerResolve.mockClear()
  })

  it('历史错误分三行：上次确认金额、本期未知不写 0、月结已拦下与处理入口', async () => {
    const row = businessRow({
      history_errors: [pendingHistoryItem],
      history_resolved: [resolvedItem],
    })
    const wrapper = mountChecks(summaryWith(row))
    const items = wrapper.findAll('[data-testid="history-error-item"]')
    expect(items.length).toBe(1)
    const item = items[0]
    expect(item.find('[data-testid="history-last-confirmed"]').text())
      .toBe('上次确认：2026-06 差额 20.00 元')
    const current = item.find('[data-testid="history-current"]').text()
    expect(current).toBe('本期核对：2026-07 差额未知（7 月采购入库成本待核（采购单 PO-7 缺抵扣状态））')
    expect(current).not.toContain('0 元')
    expect(current).not.toContain('0.00')
    expect(item.find('[data-testid="history-month-end-blocked"]').text()).toBe('本次月结已拦下')
    expect(item.find('[data-testid="history-source-link"]').text()).toBe('查看原凭证')
    const labels = item.findAll('button').map(button => button.text())
    expect(labels).toContain('查看库存明细')
    expect(labels).not.toContain('查看总账凭证')
    expect(labels).toContain('重新核对')

    await item.find('[data-testid="history-recheck"]').trigger('click')
    expect(wrapper.emitted('refresh')).toBeTruthy()
    await item.find('[data-testid="history-source-link"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/finance/books')

    const resolved = wrapper.find('[data-testid="history-resolved-item"]')
    expect(resolved.find('[data-testid="resolved-cleared-month"]').text()).toBe('解除月份 2026-07')
    const evidence = resolved.find('[data-testid="resolved-evidence"]').text()
    expect(evidence).toContain('已由正式冲红更正')
    expect(evidence).toContain('同对象独立核对相符')
    expect(evidence).toContain('应有 9900.00')
    expect(evidence).toContain('实际 9900.00')
    expect(evidence).toContain('独立证据')
    const objects = resolved.find('[data-testid="resolved-objects"]').text()
    expect(objects).toContain('inventory:inventory_gl_value:ledger:1')
    expect(objects).toContain('影响月份 2026-06、2026-07')

    // 不添加“我知道了就放行”按钮
    const allButtonText = wrapper.findAll('button').map(button => button.text())
    expect(allButtonText.some(text => text.includes('放行') || text.includes('我知道了'))).toBe(false)
    wrapper.unmount()
  })

  it('本期已知差额按实际金额显示，试运行不显示已拦下', () => {
    const knownItem = {
      ...pendingHistoryItem,
      current_difference_amount: '202.00',
      lifecycle: 'carried_over',
      unreviewed_reason: null,
    }
    const wrapper = mountChecks(summaryWith(
      businessRow({ history_errors: [knownItem] }),
      { ready: false, blocking_enabled: false, blockers: [] },
    ))
    const item = wrapper.find('[data-testid="history-error-item"]')
    expect(item.find('[data-testid="history-current"]').text())
      .toBe('本期核对：2026-07 差额 202.00 元')
    expect(item.find('[data-testid="history-month-end-blocked"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('缺少来源时显示缺口，不显示假链接', () => {
    const gapItem = {
      ...pendingHistoryItem,
      source_document: null,
      handling_entry: null,
    }
    const wrapper = mountChecks(summaryWith(businessRow({
      history_errors: [gapItem],
      history_resolved: [{
        ...resolvedItem,
        source_document: { kind: 'ledger', kind_label: '总账', found: false },
      }],
    })))
    const item = wrapper.find('[data-testid="history-error-item"]')
    expect(item.find('[data-testid="history-source-link"]').exists()).toBe(false)
    expect(item.find('[data-testid="history-source-gap"]').text()).toContain('来源缺口')
    const resolved = wrapper.find('[data-testid="history-resolved-item"]')
    expect(resolved.find('[data-testid="resolved-source-link"]').exists()).toBe(false)
    expect(resolved.find('[data-testid="resolved-source-gap"]').text()).toContain('来源缺口')
    expect(wrapper.html()).not.toContain('href=')
    wrapper.unmount()
  })

  it('来源抽屉：真实凭证可打开，缺来源显示缺口且不生成链接', () => {
    const wrapper = mount(ReportTraceSources, {
      props: {
        enums: { labels: { source_ref_types: { account_move: '记账凭证' } } },
        sources: [
          {
            source_type: 'account_move', source_id: '12',
            display_ref: '记-12', period: '2026-06', amount: '202.00',
          },
          {
            source_type: 'account_move', source_id: '13',
            display_ref: '记-13', found: false, period: '2026-06', amount: '20.00',
          },
          {
            source_type: 'account_move', source_id: '',
            period: '2026-06', amount: null,
          },
        ],
      },
      global: { plugins: [createPinia()] },
    })
    const rows = wrapper.findAll('[data-testid="trace-source-row"]')
    expect(rows.length).toBe(3)
    const link = rows[0].find('a')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('/finance/books')
    expect(link.attributes('href')).toContain('move_id=12')
    expect(rows[0].find('[data-testid="trace-source-gap"]').exists()).toBe(false)

    expect(rows[1].find('a').exists()).toBe(false)
    expect(rows[1].find('[data-testid="trace-source-gap"]').text()).toContain('来源缺口：记-13')

    expect(rows[2].find('a').exists()).toBe(false)
    expect(rows[2].find('[data-testid="trace-source-gap"]').text())
      .toContain('来源缺口：无可读单号（需回查原表）')
    expect(rows[2].text()).toContain('—')
    wrapper.unmount()
  })
})
