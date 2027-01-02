import { testBinding } from '../support/ledger-pinia'
import { createLedgerPinia } from '../support/ledger-pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createRouter, createMemoryHistory } from 'vue-router'
import { defineComponent, h } from 'vue'
import Invoices from '../../src/views/Invoices.vue'
import FixedAssetsTab from '../../src/components/FixedAssetsTab.vue'
import BankReconcile from '../../src/views/BankReconcile.vue'
import Inventory from '../../src/views/Inventory.vue'
import InventoryGoods from '../../src/views/InventoryGoods.vue'
import FinancialReports from '../../src/views/FinancialReports.vue'
import ReportVersionPanel from '../../src/components/ReportVersionPanel.vue'
import actualVersionWire from './fixtures/reportVersionDetailActual.json'

vi.mock('../../src/api/invoices', () => ({
  default: {
    getInvoices: vi.fn(),
    getTaxReport: vi.fn(),
    getInvoice: vi.fn(),
    createInvoice: vi.fn(),
    updateInvoice: vi.fn(),
    certifyInvoice: vi.fn(),
    quickCreateInvoice: vi.fn(),
  },
}))

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

vi.mock('../../src/api/fixedAssets', () => ({
  default: {
    getFixedAssets: vi.fn(),
    createFixedAsset: vi.fn(),
    updateFixedAsset: vi.fn(),
    disposeFixedAsset: vi.fn(),
    depreciateFixedAsset: vi.fn(),
    batchDepreciateFixedAssets: vi.fn(),
  },
}))

vi.mock('../../src/api/bankAccounts', () => ({default:{getBankAccounts:vi.fn()}}))

vi.mock('../../src/api/bankReconcile', () => ({
  default: {
    getReconciliation: vi.fn(),
    getBankStatement: vi.fn(),
    importBankStatement: vi.fn(),
    reconcileBank: vi.fn(),
    generateReconciliationEntry: vi.fn(),
    confirmReconciliation: vi.fn(),
    createBankEntry: vi.fn(),
  },
}))

vi.mock('../../src/api/products', () => ({
  default: {
    getProducts: vi.fn(),
    getCategories: vi.fn(),
    getInventory: vi.fn(),
    adjustInventory: vi.fn(),
  },
}))

vi.mock('../../src/api/reportVersions', () => ({
  listReportVersions: vi.fn(),
  getReportVersion: vi.fn(),
  saveReportVersion: vi.fn(),
}))

import invoicesApi from '../../src/api/invoices'
import commonApi from '../../src/api/common'
import fixedAssetsApi from '../../src/api/fixedAssets'
import bankReconcileApi from '../../src/api/bankReconcile'
import bankAccountsApi from '../../src/api/bankAccounts'
import productsApi from '../../src/api/products'
import { listReportVersions, getReportVersion, saveReportVersion } from '../../src/api/reportVersions'

// 透传/定位目标的替身：把收到的 prop 暴露成 data 属性，便于断言透传值
function propCaptureStub(testid, propName, attrName) {
  return defineComponent({
    props: { [propName]: { type: Number, default: null } },
    setup(props) {
      return () => h('div', { 'data-testid': testid, [attrName]: String(props[propName] ?? '') })
    },
  })
}

const InventoryStub = propCaptureStub('inventory-stub', 'focusProductId', 'data-focus-product-id')

function invoiceRow(overrides = {}) {
  return {
    id: 1,
    invoice_no: 'INV-A-0001',
    direction: 'in',
    invoice_type: 'special',
    tax_rate: 0.03,
    certification_status: 'pending',
    counterparty_name: '虚构供应商',
    issue_date: '2025-10-20',
    amount_without_tax: '100.00',
    tax_amount: '3.00',
    amount_with_tax: '103.00',
    is_red_invoice: false,
    items: [],
    ...overrides,
  }
}

function assetRow(overrides = {}) {
  return {
    id: 1,
    asset_code: 'FA-001',
    name: '办公电脑',
    category: '电子设备',
    original_value: '5000.00',
    salvage_rate: 0.05,
    useful_life: 36,
    depreciation_method: '年限平均法',
    start_date: '2025-09-01',
    accumulated_depreciation: '100.00',
    status: '在用',
    can_edit: true,
    ...overrides,
  }
}

function orderRow(overrides = {}) {
  return {
    id: 1,
    order_no: 'PO-2510-0001',
    supplier_id: 3,
    supplier_name: '虚构供应商',
    items: [],
    total_price: '103.00',
    has_invoice: true,
    source_type: 'invoice',
    payment_method: 'company',
    payment_status: 'unpaid',
    status: 'pending',
    business_date: '2025-10-20',
    notes: '',
    ...overrides,
  }
}

async function mountWithRoute(component, { query = {}, stubs = {}, props = {}, routePath = '/todo-locate' } = {}) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: routePath, component }],
  })
  router.push({ path: routePath, query })
  await router.isReady()
  return mount(component, {
    props,
    global: {
      plugins: [createLedgerPinia(), ElementPlus, router],
      stubs,
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('发票待办定位（?invoice_no=&direction=in）', () => {
  it('direction 进筛选参数，命中的发票行加 row-focus 高亮', async () => {
    invoicesApi.getInvoices.mockResolvedValue({
      items: [
        invoiceRow({ id: 2, invoice_no: 'INV-B-0002' }),
        invoiceRow({ id: 1, invoice_no: 'INV-A-0001' }),
      ],
      total: 2,
      summary: { amount_without_tax: '203.00', tax_amount: '6.00', amount_with_tax: '209.00' },
    })
    invoicesApi.getTaxReport.mockResolvedValue({ output_tax_l1: '0', input_tax_l1: '0', tax_payable: '0' })

    const wrapper = await mountWithRoute(Invoices, {
      query: { invoice_no: 'INV-A-0001', direction: 'in' },
      stubs: { InvoiceFormDialog: true, RedInvoiceDialog: true },
    })
    await flushPromises()

    expect(invoicesApi.getInvoices).toHaveBeenCalledWith(expect.objectContaining({ direction: 'in' }), testBinding)
    const focusRows = wrapper.findAll('tr').filter(tr => tr.classes().includes('row-focus'))
    expect(focusRows).toHaveLength(1)
    expect(focusRows[0].text()).toContain('INV-A-0001')
    expect(focusRows[0].text()).not.toContain('INV-B-0002')
    wrapper.unmount()
  })

  it('发票号不在当前列表时出 warning，不静默', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    invoicesApi.getInvoices.mockResolvedValue({
      items: [invoiceRow()],
      total: 1,
      summary: { amount_without_tax: '100.00', tax_amount: '3.00', amount_with_tax: '103.00' },
    })
    invoicesApi.getTaxReport.mockResolvedValue({ output_tax_l1: '0', input_tax_l1: '0', tax_payable: '0' })

    const wrapper = await mountWithRoute(Invoices, {
      query: { invoice_no: 'INV-GONE-999', direction: 'in' },
      stubs: { InvoiceFormDialog: true, RedInvoiceDialog: true },
    })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('INV-GONE-999'))
    expect(wrapper.findAll('.row-focus')).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('固定资产待办定位（?asset=&period=）', () => {
  it('处置和已冲红资产只读，编辑资产资料不能覆盖入账字段', async () => {
    fixedAssetsApi.getFixedAssets.mockResolvedValue({
      items: [assetRow(), assetRow({ id: 2, status: '报废', can_edit: false }), assetRow({ id: 3, status: '已冲红', can_edit: false })],
      total: 3,
    })
    const wrapper = await mountWithRoute(FixedAssetsTab, {
      query: { asset: '1' },
      stubs: { AccountingTip: true },
    })
    await flushPromises()
    const rows = wrapper.findAll('.el-table__row')
    expect(rows).toHaveLength(3)
    expect(rows[1].text()).not.toMatch(/处置|编辑|计提折旧/)
    expect(rows[2].text()).not.toMatch(/处置|编辑|计提折旧/)
    await rows[0].findAll('button').find(btn => btn.text() === '编辑').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('.el-dialog')
    expect(dialog.text()).not.toContain('付款方式')
    for (const field of ['原值', '开始折旧日', '累计折旧', '状态']) {
      const block = dialog.findAll('.fa-field').find(item => item.get('.fa-label').text() === field)
      expect(block.get('input').element.disabled).toBe(true)
    }
    await dialog.get('input[placeholder="如 办公电脑"]').setValue('电脑设备')
    await dialog.findAll('button').find(btn => btn.text().replace(/\s/g, '') === '保存').trigger('click')
    await flushPromises()
    expect(fixedAssetsApi.updateFixedAsset).toHaveBeenCalledWith(1, {
      asset_code: 'FA-001', name: '电脑设备', category: '电子设备',
      salvage_rate: 0.05, useful_life: 36, depreciation_method: '年限平均法',
    })
    wrapper.unmount()
  })

  it('period 预选折旧期间，命中的资产行加 row-focus 高亮', async () => {
    fixedAssetsApi.getFixedAssets.mockResolvedValue({
      items: [
        assetRow({ id: 1, name: '办公电脑' }),
        assetRow({ id: 5, asset_code: 'FA-005', name: '目标货架' }),
      ],
      total: 2,
      summary: { original_value_total: '10000.00', accumulated_depreciation_total: '200.00' },
    })

    const wrapper = await mountWithRoute(FixedAssetsTab, {
      query: { asset: '5', period: '2025-10' },
      stubs: { AccountingTip: true },
    })
    await flushPromises()

    expect(fixedAssetsApi.getFixedAssets).toHaveBeenCalled()
    const focusRows = wrapper.findAll('tr').filter(tr => tr.classes().includes('row-focus'))
    expect(focusRows).toHaveLength(1)
    expect(focusRows[0].text()).toContain('目标货架')
    const periodInput = wrapper.find('.el-date-editor input')
    expect(periodInput.element.value).toBe('2025-10')
    wrapper.unmount()
  })

  it('资产不在当前列表时出 warning，不静默', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    fixedAssetsApi.getFixedAssets.mockResolvedValue({
      items: [assetRow()],
      summary: { original_value_total: '5000.00', accumulated_depreciation_total: '100.00' },
    })

    const wrapper = await mountWithRoute(FixedAssetsTab, {
      query: { asset: '999', period: '2025-10' },
      stubs: { AccountingTip: true },
    })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('#999'))
    expect(wrapper.findAll('.row-focus')).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('银行对账待办定位（?period=&line=|&item=）', () => {
  beforeEach(() => {
    bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{id:8,bank_name:'真实夹具银行',account_number:'0008'}]})
    bankReconcileApi.getBankStatement.mockResolvedValue({id:33,bank_account_id:8,period_start:'2025-10-01',
      period_end:'2025-10-31',opening_balance:0,closing_balance:1000,basis_confirmed:true,basis_source_detail:'独立合成原件'})
  })
  function reconciliationPayload(items) {
    return {
      exists: true,
      statement_imported: true,
      statement_ids: [33],
      bank_account_id: 8,
      eligible_statement_ids:[33],
      statement_candidates:[{statement_id:33,eligible:true}],
      statement_id:33,
      requires_statement_selection:false,
      legacy_pending:false,
      can_reconcile:true, can_generate:true, can_confirm:false,
      book_balance_scope: 'bank_account',
      id: 9,
      period: '2025-10',
      status: 'pending',
      balanced: false,
      statement_balance: '1000.00',
      book_balance: '900.00',
      adjusted_statement: '1100.00',
      adjusted_book: '1000.00',
      items,
    }
  }

  function reconItem(overrides = {}) {
    return {
      id: 21,
      item_type: 'bank_fee',
      amount: '30.00',
      direction: 'out',
      resolved: false,
      notes: '手续费未入账',
      ...overrides,
    }
  }

  it('line 参数在页顶出提示条，item 命中的调节项目行加 row-focus 高亮', async () => {
    bankReconcileApi.getReconciliation.mockResolvedValue(
      reconciliationPayload([reconItem(), reconItem({ id: 22, notes: '利息未入账' })]),
    )

    const wrapper = await mountWithRoute(BankReconcile, {
      query: { period: '2025-10', line: '33', item: '22' },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('待核对的原始流水 #33 属于 2025-10 对账单')
    expect(bankReconcileApi.getReconciliation).toHaveBeenCalledWith('2025-10',8,33,expect.any(Object))
    const focusRows = wrapper.findAll('tr').filter(tr => tr.classes().includes('row-focus'))
    expect(focusRows).toHaveLength(1)
    expect(focusRows[0].text()).toContain('利息未入账')
    wrapper.unmount()
  })

  it('item 不在当前对账结果时出 warning，不静默', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    bankReconcileApi.getReconciliation.mockResolvedValue(reconciliationPayload([reconItem()]))

    const wrapper = await mountWithRoute(BankReconcile, {
      query: { period: '2025-10', item: '999' },
    })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('#999'))
    expect(wrapper.findAll('.row-focus')).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('库存明细待办定位（?tab=inventory&product=）', () => {
  function inventoryRow(overrides = {}) {
    return {
      product_id: 1,
      product_sku: 'SKU-001',
      product_name: '普通商品',
      product_category: '杂货',
      product_unit: '件',
      quantity: 10,
      min_stock: 2,
      is_alert: false,
      purchase_price: '5.00',
      sale_price: '8.00',
      total_value: '50.00',
      ...overrides,
    }
  }

  it('product 透传给库存明细组件且随 query 变化', async () => {
    const wrapper = await mountWithRoute(InventoryGoods, {
      query: { tab: 'inventory', product: '5' },
      routePath: '/inventory-goods',
      stubs: { Products: true, Inventory: InventoryStub },
    })
    await flushPromises()

    const stub = wrapper.find('[data-testid="inventory-stub"]')
    expect(stub.exists()).toBe(true)
    expect(stub.attributes('data-focus-product-id')).toBe('5')
    expect(wrapper.find('.el-tabs__item.is-active').text()).toContain('库存明细')
    wrapper.unmount()
  })

  it('product 命中的库存行加 row-focus 高亮', async () => {
    productsApi.getInventory.mockResolvedValue({
      items: [
        inventoryRow({ product_id: 1 }),
        inventoryRow({ product_id: 5, product_sku: 'SKU-005', product_name: '目标商品' }),
      ],
      total: 2,
    })
    productsApi.getCategories.mockResolvedValue([])

    const wrapper = await mountWithRoute(Inventory, {
      props: { focusProductId: 5 },
      stubs: {},
    })
    await flushPromises()

    const focusRows = wrapper.findAll('tr').filter(tr => tr.classes().includes('row-focus'))
    expect(focusRows).toHaveLength(1)
    expect(focusRows[0].text()).toContain('目标商品')
    wrapper.unmount()
  })

  it('商品不在当前库存列表时出 warning，不静默', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    productsApi.getInventory.mockResolvedValue({ items: [inventoryRow()], total: 1 })
    productsApi.getCategories.mockResolvedValue([])

    const wrapper = await mountWithRoute(Inventory, {
      props: { focusProductId: 999 },
      stubs: {},
    })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('#999'))
    expect(wrapper.findAll('.row-focus')).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('财务报表待办定位（?tab=&version=）', () => {
  it('tab=cwbb-xqykjzz 命中白名单时激活对应页签', async () => {
    const wrapper = await mountWithRoute(FinancialReports, {
      query: { tab: 'cwbb-xqykjzz' },
      stubs: {
        BalanceSheet: true,
        IncomeStatement: true,
        OpeningBalanceTab: true,
        CWBBXQYKJZZ: true,
      },
    })
    await flushPromises()

    expect(wrapper.find('.el-tabs__item.is-active').text()).toContain('小企业会计准则报表')
    wrapper.unmount()
  })

  it('非法 tab 不改页，回落默认页签', async () => {
    const wrapper = await mountWithRoute(FinancialReports, {
      query: { tab: 'bogus-tab' },
      stubs: {
        BalanceSheet: true,
        IncomeStatement: true,
        OpeningBalanceTab: true,
        CWBBXQYKJZZ: true,
      },
    })
    await flushPromises()

    expect(wrapper.find('.el-tabs__item.is-active').text()).toContain('利润表')
    wrapper.unmount()
  })

  it('version 命中版本列表时自动选中并读取详情', async () => {
    listReportVersions.mockResolvedValue({
      items: [
        { id: 5, period_start: '2025-09-01', period_end: '2025-09-30', stale: false },
        { id: 6, period_start: '2025-10-01', period_end: '2025-10-31', stale: false },
      ],
    })
    getReportVersion.mockResolvedValue({
      ...actualVersionWire.empty,
      id: 5,
      account_id: 1,
      period_start: '2025-09-01',
      period_end: '2025-09-30',
      stale: false,
      basis_note: '小企业会计准则口径',
      differences: [],
      status_chain: actualVersionWire.empty.status_chain,
    })

    const wrapper = await mountWithRoute(ReportVersionPanel, {
      query: { version: '5' },
      routePath: '/financial-reports',
      props: { reportType: 'monthly', date: '2025-09-30', fingerprint: 'fp-1' },
      stubs: { ReportEvidencePanel: true },
    })
    await flushPromises()

    expect(listReportVersions).toHaveBeenCalled()
    expect(getReportVersion).toHaveBeenCalledWith(5, testBinding)
    expect(wrapper.find('[data-testid="report-version-detail"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('版本5')
    wrapper.unmount()
  })

  it('version 不在版本列表时出 warning 且不读详情', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    listReportVersions.mockResolvedValue({
      items: [{ id: 6, period_start: '2025-10-01', period_end: '2025-10-31', stale: false }],
    })

    const wrapper = await mountWithRoute(ReportVersionPanel, {
      query: { version: '999' },
      routePath: '/financial-reports',
      props: { reportType: 'monthly', date: '2025-09-30', fingerprint: 'fp-1' },
      stubs: { ReportEvidencePanel: true },
    })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('#999'))
    expect(getReportVersion).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="report-version-detail"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('固定版本读回与选择必须是同一原件',()=>{
  const actual={...actualVersionWire.empty,id:5,account_id:1,period_start:'2025-09-01',period_end:'2025-09-30',stale:false,
    basis_note:'真实原版本',differences:[],status_chain:actualVersionWire.empty.status_chain}
  async function openVersion(){
    listReportVersions.mockResolvedValue({items:[actual]})
    return mountWithRoute(ReportVersionPanel,{query:{version:'5'},routePath:'/financial-reports',
      props:{reportType:'monthly',date:'2025-09-30',fingerprint:'fp-1'},stubs:{ReportEvidencePanel:true}})
  }
  it('首次读取错版本不得发布详情，重新读取同ID恢复',async()=>{
    getReportVersion.mockResolvedValue({...actual,id:6,basis_note:'另一原件'})
    const w=await openVersion()
    try{
      await flushPromises()
      expect(getReportVersion).toHaveBeenCalledWith(5,testBinding)
      expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
      expect(w.find('[role="alert"]').exists()).toBe(true)
      getReportVersion.mockResolvedValueOnce(actual)
      await w.vm.$.setupState.readSelected();await flushPromises()
      expect(w.get('[data-testid="report-version-detail"]').text()).toContain('真实原版本')
      expect(w.text()).not.toContain('另一原件')
    }finally{w.unmount()}
  })
  it('资料刷新错版本不替代所选原件，合法刷新同ID保留新证据',async()=>{
    getReportVersion.mockResolvedValue(actual)
    const w=await openVersion()
    try{
      await flushPromises()
      expect(w.get('[data-testid="report-version-detail"]').text()).toContain('真实原版本')
      getReportVersion.mockResolvedValueOnce({...actual,id:6,basis_note:'另一原件'})
      await w.vm.$.setupState.refreshDetail();await flushPromises()
      expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
      expect(w.find('[role="alert"]').exists()).toBe(true)
      getReportVersion.mockResolvedValueOnce({...actual,basis_note:'真实同版本新证据'})
      await w.vm.$.setupState.readSelected();await flushPromises()
      expect(w.get('[data-testid="report-version-detail"]').text()).toContain('真实同版本新证据')
    }finally{w.unmount()}
  })
})

describe('实际报表版本列表选择器四键合同',()=>{
  const rows=[
    {id:12,period_start:'2026-07-01',period_end:'2026-09-30',stale:false},
    {id:11,period_start:'2026-07-01',period_end:'2026-09-30',stale:true},
  ]
  async function selector(items){
    listReportVersions.mockResolvedValueOnce({items})
    const w=await mountWithRoute(ReportVersionPanel,{routePath:'/financial-reports',
      props:{reportType:'quarterly',date:'2026-09-30',fingerprint:'synthetic-fingerprint'},
      stubs:{ReportEvidencePanel:true,
        'el-select':{template:'<div><slot/></div>'},
        'el-option':{props:['label','value'],template:'<span data-testid="version-option" :data-value="value">{{label}}</span>'},
      }})
    await flushPromises()
    expect(listReportVersions).toHaveBeenCalledWith(testBinding)
    expect(getReportVersion).not.toHaveBeenCalled()
    return w
  }
  function assertOptions(w){
    expect(w.findAll('[data-testid="version-option"]').map(x=>[x.attributes('data-value'),x.text()]))
      .toEqual([['12','版本12 · 2026-07-01至2026-09-30'],['11','版本11 · 2026-07-01至2026-09-30 · 已过期']])
  }
  it('真实父组件模板区分真实新旧版本ID、属期及过期事实',async()=>{
    const w=await selector(rows)
    try{assertOptions(w)}finally{w.unmount()}
  })
  // These are contract-test counterexamples, not a claim that the production
  // component rejects malformed list responses: the actual HTTP field proof
  // above and expected rendered contract fail on each removed field.
  it.each(['id','period_start','period_end','stale'])('真实模板合同检测旧版本缺%s',async(field)=>{
    const bad={...rows[1]};delete bad[field]
    const w=await selector([rows[0],bad])
    try{expect(()=>assertOptions(w)).toThrow()}finally{w.unmount()}
  })
})

describe('固定版本详情实际账本与最新读回',()=>{
  const actual={...actualVersionWire.empty,id:5,account_id:1,report_type:'monthly',date:'2025-09-30',period_start:'2025-09-01',period_end:'2025-09-30',stale:false,basis_note:'当前原件',differences:[],status_chain:actualVersionWire.empty.status_chain}
  async function open(){
    listReportVersions.mockResolvedValue({items:[actual]})
    getReportVersion.mockResolvedValue(actual)
    const w=await mountWithRoute(ReportVersionPanel,{query:{version:'5'},routePath:'/financial-reports',
      props:{reportType:'monthly',date:'2025-09-30',fingerprint:'fp-1'},stubs:{ReportEvidencePanel:true}})
    await flushPromises()
    return w
  }
  it('相同数字版本ID但异账详情不能发布',async()=>{
    const w=await open()
    try{
      getReportVersion.mockResolvedValueOnce({...actual,account_id:2,basis_note:'其他账套原件'})
      await w.vm.$.setupState.readSelected();await flushPromises()
      expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
      expect(w.text()).not.toContain('其他账套原件')
    }finally{w.unmount()}
  })
  it('同一版本并发刷新，后一次真实证据不能被先一次旧证据替换',async()=>{
    const w=await open()
    try{
      let resolve
      getReportVersion.mockReturnValueOnce(new Promise(r=>{resolve=r}))
      const waiting=w.vm.$.setupState.refreshDetail()
      getReportVersion.mockResolvedValueOnce({...actual,basis_note:'最新证据'})
      await w.vm.$.setupState.refreshDetail();await flushPromises()
      resolve({...actual,basis_note:'过期证据'});await waiting;await flushPromises()
      expect(w.get('[data-testid="report-version-detail"]').text()).toContain('最新证据')
      expect(w.text()).not.toContain('过期证据')
    }finally{w.unmount()}
  })
  it('保存回读相同数字版本ID但异账不能发布成功详情',async()=>{
    const w=await open()
    try{
      w.vm.$.setupState.basisNote='明确核算依据'
      saveReportVersion.mockResolvedValueOnce({...actual,id:7,basis_note:'明确核算依据'})
      getReportVersion.mockResolvedValueOnce({...actual,id:7,account_id:2,basis_note:'错误账套'})
      await w.vm.$.setupState.save();await flushPromises()
      expect(saveReportVersion).toHaveBeenCalledWith({report_type:'monthly',date:'2025-09-30',basis_note:'明确核算依据',expected_fingerprint:'fp-1'},testBinding)
      expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
      expect(w.text()).not.toContain('错误账套')
      expect(w.text()).toContain('实际版本待核')
    }finally{w.unmount()}
  })
})
