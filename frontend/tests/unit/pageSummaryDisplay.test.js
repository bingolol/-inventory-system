import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * #180 页面级回归：合计卡显示后端 summary，不显示"本页之和"。
 *
 * 三处视图的列表都刻意构造成「超过一页」：后端 total 大于本页行数，
 * 页面若按已加载行算合计就会显示另一个数字。缺值一律显示占位符「—」，
 * 不得回退成本页之和（G-40 不允许把缺值洗成 0）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn(), createBankAccount: vi.fn(), updateBankAccount: vi.fn(), deleteBankAccount: vi.fn() }
}))
vi.mock('../../src/api/bankTransactions', () => ({
  default: { getBankTransactions: vi.fn(), reverseBankTransaction: vi.fn() }
}))
vi.mock('../../src/api/fixedAssets', () => ({
  default: { getFixedAssets: vi.fn(), createFixedAsset: vi.fn(), updateFixedAsset: vi.fn(), disposeFixedAsset: vi.fn(), depreciateFixedAsset: vi.fn(), batchDepreciateFixedAsset: vi.fn() }
}))
vi.mock('../../src/api/invoices', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    default: { getTaxReport: vi.fn(), getTaxReportMonthly: vi.fn() },
  }
})

import bankAccountsApi from '../../src/api/bankAccounts'
import bankTxApi from '../../src/api/bankTransactions'
import fixedAssetsApi from '../../src/api/fixedAssets'
import invoicesApi from '../../src/api/invoices'

import BankAccounts from '../../src/views/BankAccounts.vue'
import FixedAssetsTab from '../../src/components/FixedAssetsTab.vue'
import VATReportSection from '../../src/components/VATReportSection.vue'

const StatCardsSpy = {
  props: ['items'],
  template: '<div class="stat-cards-spy"><span v-for="(it, i) in items" :key="i" class="card">{{ it.label }}={{ it.value }}/{{ it.subtitle }}</span></div>'
}

const baseStubs = {
  AccountingTip: true,
  FilterBar: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  ActionColumn: true,
  StatCards: StatCardsSpy,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /></div>' },
  'el-form': { template: '<form><slot /></form>', methods: { validate: () => Promise.resolve(true) } },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': { template: '<div><slot /></div>', props: ['data'] },
  'el-table-column': { template: '<div />', props: ['prop', 'label'] },
  'el-empty': true,
  'el-pagination': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true,
  'el-input-number': true,
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio-button': { template: '<button><slot /></button>' },
  Plus: true
}

function mountWith(component) {
  const pinia = createLedgerPinia()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:c(.*)*', component }]
  })
  return mount(component, {
    global: { plugins: [pinia, router], stubs: baseStubs, directives: { loading: {} } }
  })
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('BankAccounts.vue 流水合计（#180）', () => {
  it('累计收入/支出显示后端全账户合计，不是本页流水之和', async () => {
    bankAccountsApi.getBankAccounts.mockResolvedValue({
      items: [{ id: 7, bank_name: '判据银行', account_number: '62271', balance: 500 }]
    })
    // 后端说共 21 条，本页只回 1 条流出 6.00：按页算会得出「流入 0 / 流出 6」
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 21,
      items: [{ id: 1, transaction_type: 'outflow', amount: '6.00', balance: '494.00', description: 'd', transaction_date: '2026-01-01T00:00:00' }],
      summary: { inflow_total: '544.00', outflow_total: '360.00' }
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const text = wrapper.find('.stat-cards-spy').text()
    expect(text).toContain('累计收入=544.00')
    expect(text).toContain('累计支出=360.00')
    expect(text).not.toContain('=6.00')
    // 列表被截断时页面要说清楚：合计按全部流水算
    expect(wrapper.text()).toContain('上方合计按全部流水计算')
  })

  it('后端没给 summary 时显示占位符，不回退本页之和', async () => {
    bankAccountsApi.getBankAccounts.mockResolvedValue({
      items: [{ id: 7, bank_name: '判据银行', account_number: '62271', balance: 500 }]
    })
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 21,
      items: [{ id: 1, transaction_type: 'outflow', amount: '6.00', balance: '494.00', description: 'd', transaction_date: '2026-01-01T00:00:00' }]
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const text = wrapper.find('.stat-cards-spy').text()
    expect(text).toContain('累计收入=—')
    expect(text).toContain('累计支出=—')
    expect(text).not.toContain('6.00')
  })
})

describe('FixedAssetsTab.vue 原值/折旧合计（#180）', () => {
  it('三张卡显示后端整个筛选集的合计，不是本页 20 条之和', async () => {
    // 本页 2 条 ×1000 = 2000；后端全量 21 条 = 21000，折旧 1000
    fixedAssetsApi.getFixedAssets.mockResolvedValue({
      total: 21,
      items: [
        { id: 1, asset_code: 'A1', name: '判据资产1', category: '电子设备', original_value: '1000.00', accumulated_depreciation: '0.00', net_value: '1000.00', status: '在用', start_date: '2026-01-01', useful_life: 12, salvage_rate: '0.05' },
        { id: 2, asset_code: 'A2', name: '判据资产2', category: '电子设备', original_value: '1000.00', accumulated_depreciation: '0.00', net_value: '1000.00', status: '在用', start_date: '2026-01-01', useful_life: 12, salvage_rate: '0.05' }
      ],
      summary: { original_value_total: '21000.00', accumulated_depreciation_total: '1000.00' }
    })
    const wrapper = mountWith(FixedAssetsTab)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('资产原值¥21,000.00')
    expect(text).toContain('累计折旧¥1,000.00')
    expect(text).toContain('资产净值¥20,000.00')
    // 本页两行相加是 ¥2,000.00，出现即回归
    expect(text).not.toContain('资产原值¥2,000.00')
  })

  it('后端没给 summary 时三张卡显示占位符，不算成本页之和', async () => {
    fixedAssetsApi.getFixedAssets.mockResolvedValue({
      total: 21,
      items: [{ id: 1, asset_code: 'A1', name: '判据资产1', category: '电子设备', original_value: '1000.00', accumulated_depreciation: '0.00', net_value: '1000.00', status: '在用', start_date: '2026-01-01', useful_life: 12, salvage_rate: '0.05' }]
    })
    const wrapper = mountWith(FixedAssetsTab)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('资产原值—')
    expect(text).toContain('资产净值—')
    expect(text).not.toContain('1,000.00')
  })
})

describe('VATReportSection.vue 涉及发票卡片（#180）', () => {
  it('销项/进项张数与不含税合计取后端 invoice_summary，口径同申报表', async () => {
    invoicesApi.getTaxReport.mockResolvedValue({
      taxpayer_type: 'general',
      output_total: '233.31',
      output_tax_l1: '0.00',
      input_total: '275.73',
      input_tax_l1: '0.00',
      tax_payable: '0.00',
      carry_forward_l1: '0.00',
      invoice_list: [
        { id: 1, direction: 'out', amount_without_tax: '11.11' },
        { id: 2, direction: 'in', amount_without_tax: '13.13' }
      ],
      invoice_summary: {
        out_count: 21, out_amount_without_tax: '233.31',
        in_count: 21, in_amount_without_tax: '275.73'
      }
    })
    const wrapper = mountWith(VATReportSection)
    await flushPromises()
    // 卡片里 label/count/amount 是三个 span，text() 会夹换行，归一化后再断言
    const text = wrapper.text().replace(/\s+/g, '')
    expect(text).toContain('销项发票21张')
    expect(text).toContain('不含税233.31')
    expect(text).toContain('进项发票21张')
    // 旧写法按 invoice_list 算：销项只有 1 张 / 11.11
    expect(text).not.toContain('销项发票1张')
    expect(text).toContain('涉及发票（后端按属期全部发票聚合）')
  })

  it('后端没给 invoice_summary 时显示占位符，不回退到已加载发票之和', async () => {
    invoicesApi.getTaxReport.mockResolvedValue({
      taxpayer_type: 'general',
      output_total: '233.31', output_tax_l1: '0.00', input_total: '0.00', input_tax_l1: '0.00',
      tax_payable: '0.00', carry_forward_l1: '0.00',
      invoice_list: [{ id: 1, direction: 'out', amount_without_tax: '11.11' }]
    })
    const wrapper = mountWith(VATReportSection)
    await flushPromises()
    const text = wrapper.text().replace(/\s+/g, '')
    expect(text).toContain('销项发票—张')
    expect(text).not.toContain('不含税11.11')
  })
})

vi.mock('../../src/api/accounts', () => ({
  default: { getTaxpayerIdentities: vi.fn().mockResolvedValue([
    { effective_date: '2025-01-01', superseded_by_id: null },
  ]) },
}))
