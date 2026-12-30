import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const createNoInvoiceSale = vi.fn()
const createNoInvoicePurchase = vi.fn()

vi.mock('../../src/api/orders', () => ({
  default: {
    createNoInvoiceSale: (...args) => createNoInvoiceSale(...args),
    createNoInvoicePurchase: (...args) => createNoInvoicePurchase(...args),
  },
  createNoInvoiceSale: (...args) => createNoInvoiceSale(...args),
  createNoInvoicePurchase: (...args) => createNoInvoicePurchase(...args),
}))

import NoInvoiceOrderDialog from '../../src/components/NoInvoiceOrderDialog.vue'
import { useEnumsStore } from '../../src/stores/enums'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'
import { noInvoiceAttemptScope } from '../../src/utils/noInvoiceAttempt'
import {
  createIdempotencyKey,
  buildNoInvoiceSalePayload,
  buildNoInvoicePurchasePayload,
  sourceTypeLabel,
} from '../../src/utils/noInvoiceOrder'

beforeEach(() => {
  setActivePinia(createPinia())
  useEnumsStore().enums = { values: {
    payment_status: ['unpaid', 'pending', 'partial', 'paid'],
    no_invoice_sale_initial_payment_statuses: ['unpaid', 'pending'],
  } }
  sessionStorage.clear()
  const accounts = useAccountStore()
  accounts.instanceId = 'instance-test-a'
  accounts.currentAccountId = '1'
  useAuthStore().username = 'test-admin'
  createNoInvoiceSale.mockReset()
  createNoInvoicePurchase.mockReset()
})

const stubs = {
  'el-dialog': {
    props: ['modelValue', 'title'],
    emits: ['update:modelValue'],
    template: '<div><h3 class="dialog-title">{{ title }}</h3><slot /><slot name="footer" /></div>',
  },
  'el-alert': { props: ['title'], template: '<div class="alert">{{ title }}<slot name="title" /><slot /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { props: ['label'], template: '<div class="form-item"><slot /></div>' },
  'el-select': { props: ['modelValue'], template: '<div class="select"><slot /></div>' },
  'el-option': { props: ['value'], template: '<div :data-option="value" />' },
  'el-input': { props: ['modelValue'], template: '<input :value="modelValue" />' },
  'el-input-number': { props: ['modelValue'], template: '<input />' },
  'el-date-picker': true,
  'el-table': { props: ['data'], template: '<div class="table"><slot /></div>' },
  'el-table-column': true,
  'el-button': { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-tooltip': { template: '<span><slot /></span>' },
}

function mountDialog(props = {}) {
  return mount(NoInvoiceOrderDialog, {
    props: { visible: true, orderType: 'sale', products: [], partners: [], ...props },
    global: { stubs },
  })
}

function fillSaleRow(wrapper, price = 226) {
  wrapper.vm.form.items = [{ product_id: 11, quantity: 2, price }]
}

function okResponse(overrides = {}) {
  return {
    success: true,
    entity_id: 5,
    data: {
      sale_id: 5,
      order_no: 'XS2026-01',
      source_type: 'no_invoice',
      total_price: 452,
      tax_amount: 4.48,
      payment_status: 'paid',
      idempotent_replay: false,
      ...overrides,
    },
  }
}

describe('createIdempotencyKey', () => {
  it('每次生成不同的键，且带可识别前缀', () => {
    const first = createIdempotencyKey()
    const second = createIdempotencyKey()
    expect(first).not.toBe(second)
    expect(first.startsWith('no-invoice-')).toBe(true)
  })
})

describe('无票销售请求体', () => {
  it('行单价字段名是 gross_unit_price（含税成交单价），不是 unit_price', () => {
    const payload = buildNoInvoiceSalePayload({
      form: { business_date: '2026-06-05', payment_status: 'paid', notes: '' },
      items: [{ product_id: 7, quantity: 3, gross_unit_price: 113 }],
      idempotencyKey: 'key-1',
    })
    expect(payload.items).toEqual([{ product_id: 7, quantity: 3, gross_unit_price: 113 }])
    expect(payload.items[0]).not.toHaveProperty('unit_price')
    expect(payload.idempotency_key).toBe('key-1')
  })

  it('散客不带 customer_id；小规模不传 tax_rate；evidence 为空时不发该键', () => {
    const payload = buildNoInvoiceSalePayload({
      form: { business_date: '2026-06-05', payment_status: 'unpaid', notes: '', tax_rate: null, evidence: '   ' },
      items: [{ product_id: 7, quantity: 1, gross_unit_price: 100 }],
      idempotencyKey: 'key-2',
    })
    expect(payload).not.toHaveProperty('customer_id')
    expect(payload).not.toHaveProperty('tax_rate')
    expect(payload).not.toHaveProperty('evidence')
  })

  it('一般纳税人显式税率原样上传，客户与凭据说明按填写值上传', () => {
    const payload = buildNoInvoiceSalePayload({
      form: { business_date: '2026-06-05', payment_status: 'paid', notes: '备注', tax_rate: 0.13, evidence: ' 收款截图 ', partner_id: 9 },
      items: [{ product_id: 7, quantity: 1, gross_unit_price: 113 }],
      idempotencyKey: 'key-3',
    })
    expect(payload.tax_rate).toBe(0.13)
    expect(payload.customer_id).toBe(9)
    expect(payload.evidence).toBe('收款截图')
    expect(payload.notes).toBe('备注')
  })
})

describe('无票采购请求体', () => {
  it('不含 invoice_no / tax_rate / tax_amount（无票没有票面）', () => {
    const payload = buildNoInvoicePurchasePayload({
      form: {
        business_date: '2026-06-01', payment_status: 'unpaid', payment_method: 'company',
        purpose: 'materials', notes: '', evidence: '手写收据', partner_id: 3,
      },
      items: [{ product_id: 21, quantity: 4, unit_price: 25 }],
      idempotencyKey: 'key-4',
    })
    expect(payload).not.toHaveProperty('invoice_no')
    expect(payload).not.toHaveProperty('tax_rate')
    expect(payload).not.toHaveProperty('tax_amount')
    expect(payload.supplier_id).toBe(3)
    expect(payload.purpose).toBe('materials')
    expect(payload.items).toEqual([{ product_id: 21, quantity: 4, unit_price: 25 }])
  })
})

describe('列表来源形态文案', () => {
  it('无票/有票/未标三态', () => {
    expect(sourceTypeLabel('no_invoice')).toBe('无票')
    expect(sourceTypeLabel('invoice')).toBe('有票')
    expect(sourceTypeLabel(null)).toBe('未标')
  })
})

describe('无票单据初始收款状态', () => {
  it('销售选项只取专用后端枚举，采购仍展示完整付款状态', () => {
    const sale = mountDialog()
    const purchase = mountDialog({ orderType: 'purchase' })
    const options = wrapper => wrapper.findAll('[data-option]').map(node => node.attributes('data-option'))
    expect(options(sale).filter(value => ['unpaid', 'pending', 'partial', 'paid'].includes(value))).toEqual(['unpaid', 'pending'])
    expect(options(purchase)).toEqual(['unpaid', 'pending', 'partial', 'paid'])
    expect(sale.text()).toContain('明确选择收款账户')
  })

  it.each(['paid', 'partial'])('销售不提交也不偷偷改写旧状态 %s', async (status) => {
    const wrapper = mountDialog()
    fillSaleRow(wrapper)
    wrapper.vm.form.payment_status = status
    await wrapper.vm.submit()
    expect(createNoInvoiceSale).not.toHaveBeenCalled()
    expect(wrapper.vm.form.payment_status).toBe(status)
  })
})

describe('NoInvoiceOrderDialog 幂等键', () => {
  it('提交失败后重试沿用同一个幂等键', async () => {
    createNoInvoiceSale.mockRejectedValueOnce(new Error('网络失败'))
    const wrapper = mountDialog()
    fillSaleRow(wrapper)
    const keyBefore = wrapper.vm.idempotencyKey

    await wrapper.vm.submit()
    expect(createNoInvoiceSale).toHaveBeenCalledTimes(1)
    expect(createNoInvoiceSale.mock.calls[0][0].idempotency_key).toBe(keyBefore)
    expect(wrapper.vm.idempotencyKey).toBe(keyBefore)

    await wrapper.vm.submit()
    expect(createNoInvoiceSale).toHaveBeenCalledTimes(1)
    createNoInvoiceSale.mockResolvedValueOnce(okResponse())
    await wrapper.vm.retryOriginal()
    expect(createNoInvoiceSale.mock.calls[1][0]).toEqual(createNoInvoiceSale.mock.calls[0][0])
    expect(createNoInvoiceSale.mock.calls[1][0].idempotency_key).toBe(keyBefore)
    expect(sessionStorage.length).toBe(0)
  })

  it('5xx 不清原次，重建界面后只能按同账号、实例、账本、入口核对', async () => {
    createNoInvoiceSale.mockRejectedValueOnce({ response: { status: 500, data: { error: { code: 'VALIDATION_ERROR' } } } })
    const initial = mountDialog()
    fillSaleRow(initial)
    await initial.vm.submit()
    const [original, bindings] = createNoInvoiceSale.mock.calls[0]
    initial.unmount()

    const restored = mountDialog()
    expect(restored.get('[data-testid="no-invoice-recovery"]').text()).toContain('明确结果')
    expect(restored.find('form').exists()).toBe(false)
    const accounts = useAccountStore()
    accounts.currentAccountId = '2'
    await restored.vm.$nextTick()
    expect(restored.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    await restored.vm.retryOriginal()
    expect(createNoInvoiceSale).toHaveBeenCalledTimes(1)
    accounts.currentAccountId = '1'
    accounts.instanceId = 'instance-test-b'
    await restored.vm.$nextTick()
    expect(restored.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    accounts.instanceId = 'instance-test-a'
    useAuthStore().username = 'another-user'
    await restored.vm.$nextTick()
    expect(restored.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    const purchase = mountDialog({ orderType: 'purchase' })
    expect(purchase.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    useAuthStore().username = 'test-admin'
    await restored.vm.$nextTick()
    expect(restored.find('[data-testid="no-invoice-recovery"]').exists()).toBe(true)
    expect(purchase.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    createNoInvoiceSale.mockResolvedValueOnce(okResponse({ idempotent_replay: true }))
    await restored.vm.retryOriginal()
    expect(createNoInvoiceSale.mock.calls[1]).toEqual([original, bindings])
    expect(bindings).toEqual({
      _boundInstanceId: 'instance-test-a', _boundAccountId: '1', _boundNoInvoiceUsername: 'test-admin',
    })
  })

  it('首次明确拒绝允许纠正；原次结果存不住时不能发写入请求', async () => {
    const wrapper = mountDialog()
    fillSaleRow(wrapper)
    createNoInvoiceSale.mockRejectedValueOnce({ response: {
      status: 422, data: { error: { code: 'VALIDATION_ERROR', message: '原请求未登记' } },
    } })
    await wrapper.vm.submit()
    expect(sessionStorage.length).toBe(0)
    expect(wrapper.find('form').exists()).toBe(true)
    const slot = noInvoiceAttemptScope('instance-test-a', '1', 'sale', 'test-admin').key
    sessionStorage.setItem(slot, 'broken persisted attempt')
    await wrapper.vm.submit()
    expect(createNoInvoiceSale).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('无法安全保存或恢复')
  })

  it('提交成功后换新键，避免下一次误用旧键建单', async () => {
    createNoInvoiceSale.mockResolvedValueOnce(okResponse())
    const wrapper = mountDialog()
    fillSaleRow(wrapper)
    const keyBefore = wrapper.vm.idempotencyKey

    await wrapper.vm.submit()
    expect(wrapper.vm.idempotencyKey).not.toBe(keyBefore)
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.findAll('button').map(button => button.text())).toEqual(['关闭'])
    await wrapper.vm.submit()
    expect(createNoInvoiceSale).toHaveBeenCalledTimes(1)

    await wrapper.setProps({ visible: false })
    await wrapper.setProps({ visible: true })
    expect(wrapper.find('form').exists()).toBe(true)
    expect(wrapper.vm.form.items[0].product_id).toBeNull()
  })

  it('幂等命中时提示沿用原单，且不换键（该单本来就已存在）', async () => {
    createNoInvoiceSale.mockResolvedValueOnce(okResponse({ idempotent_replay: true }))
    const wrapper = mountDialog()
    fillSaleRow(wrapper)
    const keyBefore = wrapper.vm.idempotencyKey

    await wrapper.vm.submit()
    expect(wrapper.vm.idempotencyKey).toBe(keyBefore)
    expect(wrapper.text()).toContain('沿用原单')
  })

  it('销售提交按含税成交单价组装请求体并展示系统分离的销项税', async () => {
    createNoInvoiceSale.mockResolvedValueOnce(okResponse())
    const wrapper = mountDialog()
    fillSaleRow(wrapper, 226)

    await wrapper.vm.submit()
    const payload = createNoInvoiceSale.mock.calls[0][0]
    expect(payload.items[0].gross_unit_price).toBe(226)
    expect(payload).not.toHaveProperty('invoice_no')
    expect(wrapper.text()).toContain('销项税')
    expect(wrapper.text()).toContain('4.48')
  })

  it('无票采购走采购入口，请求体不含票面字段', async () => {
    createNoInvoicePurchase.mockResolvedValueOnce({
      success: true,
      data: {
        purchase_id: 8, order_no: 'CG2026-01', source_type: 'no_invoice',
        inventory_account_code: '1403', total_price: 100, tax_amount: 0,
        payment_status: 'unpaid', idempotent_replay: false,
      },
    })
    const wrapper = mountDialog({ orderType: 'purchase', partners: [{ id: 3, name: '供应商A' }] })
    wrapper.vm.form.partner_id = 3
    wrapper.vm.form.items = [{ product_id: 21, quantity: 4, price: 25 }]

    await wrapper.vm.submit()
    expect(createNoInvoicePurchase).toHaveBeenCalledTimes(1)
    const payload = createNoInvoicePurchase.mock.calls[0][0]
    expect(payload).not.toHaveProperty('invoice_no')
    expect(payload).not.toHaveProperty('tax_rate')
    expect(payload.items[0].unit_price).toBe(25)
    expect(wrapper.text()).toContain('1403')
    expect(wrapper.find('form').exists()).toBe(false)
    await wrapper.vm.submit()
    expect(createNoInvoicePurchase).toHaveBeenCalledTimes(1)
  })

  it('小规模账本不显示税率输入（后端按政策征收率分离）', async () => {
    const accountStore = useAccountStore()
    accountStore.currentAccountId = '1'
    accountStore.setAccounts([{ id: 1, taxpayer_type: 'small_scale' }])
    const wrapper = mountDialog()
    await wrapper.vm.$nextTick()
    expect(wrapper.vm.showTaxRate).toBe(false)
  })

  it('一般纳税人显示税率下拉且必填，默认空不猜值', async () => {
    const accountStore = useAccountStore()
    accountStore.currentAccountId = '1'
    accountStore.setAccounts([{ id: 1, taxpayer_type: 'general' }])
    const wrapper = mountDialog()
    await wrapper.vm.$nextTick()
    expect(wrapper.vm.showTaxRate).toBe(true)
    expect(wrapper.vm.taxRateRequired).toBe(true)
    expect(wrapper.vm.form.tax_rate).toBeNull()
  })

  it('账本身份取不到时显示税率下拉但默认空、不强制必填', () => {
    const wrapper = mountDialog()
    expect(wrapper.vm.showTaxRate).toBe(true)
    expect(wrapper.vm.taxRateRequired).toBe(false)
    expect(wrapper.vm.form.tax_rate).toBeNull()
  })
})
