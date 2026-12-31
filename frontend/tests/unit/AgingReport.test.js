import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import AgingReport from '../../src/views/AgingReport.vue'

vi.mock('../../src/api/finance', () => {
  const getPartnerReceivable = vi.fn()
  return { default: { getPartnerReceivable }, getPartnerReceivable }
})
vi.mock('../../src/api/partners', () => {
  const getCustomers = vi.fn()
  const getSuppliers = vi.fn()
  return { default: { getCustomers, getSuppliers }, getCustomers, getSuppliers }
})
vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  const getReconciliations = vi.fn()
  const getReconciliationDetail = vi.fn()
  return {
    default: { getEnums, getReconciliations, getReconciliationDetail },
    getEnums,
    getReconciliations,
    getReconciliationDetail
  }
})

import commonApi, { getReconciliations, getReconciliationDetail } from '../../src/api/common'
import { getCustomers, getSuppliers } from '../../src/api/partners'

// 简易表格桩：真正渲染列插槽，才能断言详情里付款状态单元格的中文文案
const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /></div>'
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label', 'prop'],
  template: '<div class="el-table-column-stub" :data-label="label"><span v-for="row in tableData()" :key="row.id" class="cell"><slot :row="row">{{ row[prop] }}</slot></span></div>'
}

const stubs = {
  FilterBar: { template: '<div><slot /><slot name="extra-actions" /></div>' },
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-button': { template: '<button><slot /></button>' },
  'el-tabs': { template: '<div><slot /></div>' },
  'el-tab-pane': { template: '<div><slot /></div>' },
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-empty': true,
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio': true,
  'el-date-picker': true,
  'el-drawer': { props: ['modelValue', 'title'], template: '<div class="drawer-stub" v-if="modelValue"><slot /></div>' }
}

async function mountReport() {
  const wrapper = mount(AgingReport, {
    global: { plugins: [createLedgerPinia()], stubs, directives: { loading: {} } }
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  getReconciliations.mockResolvedValue({
    summary: {
      partner_count: 1, total_opening: '0', total_current: '100',
      total_paid: '0', total_closing: '100', total_invoice: '100'
    },
    items: [{
      id: 1, partner_id: 7, partner_name: '客户A', opening_balance: '0',
      current_amount: '100', paid_amount: '0', closing_balance: '100',
      invoice_amount: '100', order_count: 1, unpaid_orders: 1
    }]
  })
  getReconciliationDetail.mockResolvedValue({
    partner_name: '客户A',
    opening_balance: '0',
    current_amount: '100',
    closing_balance: '100',
    items: [{
      date: '2026-10-01', description: '销售单', amount: '100', payment_status: 'unpaid'
    }, {
      date: '2026-10-02', description: '发票', amount: '100', payment_status: 'invoice'
    }]
  })
  getCustomers.mockResolvedValue({ items: [] })
  getSuppliers.mockResolvedValue({ items: [] })
  commonApi.getEnums.mockResolvedValue({
    values: { payment_status: ['paid', 'unpaid'] },
    labels: { payment_status: { paid: '已支付', unpaid: '未支付' } }
  })
})

describe('往来管理对账明细付款状态', () => {
  it('付款状态显示中文而不是枚举原文', async () => {
    const wrapper = await mountReport()
    expect(commonApi.getEnums).toHaveBeenCalled()

    const detailButton = wrapper.findAll('button').find(button => button.text() === '明细')
    expect(detailButton).toBeTruthy()
    await detailButton.trigger('click')
    await flushPromises()

    const drawer = wrapper.find('.drawer-stub')
    expect(drawer.exists()).toBe(true)
    expect(drawer.text()).toContain('未支付')
    expect(drawer.text()).not.toContain('unpaid')
    const statusCells = wrapper.findAll('[data-label="状态"]')
    const statusText = statusCells.map(cell => cell.text()).join(' ')
    expect(statusText).toContain('发票')
    expect(statusText).not.toContain('invoice')
    wrapper.unmount()
  })
})
