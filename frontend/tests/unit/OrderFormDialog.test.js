import { describe, it, expect, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import OrderFormDialog from '../../src/components/OrderFormDialog.vue'

beforeEach(() => {
  setActivePinia(createPinia())
})

const baseForm = {
  supplier_id: null,
  customer_name: '',
  items: [],
  tax_rate: 0.03,
  has_invoice: false,
  payment_method: 'company',
  payment_status: 'unpaid',
  business_date: '2026-01-15',
  notes: ''
}

const stubs = {
  'el-dialog': {
    name: 'DialogStub',
    props: ['modelValue', 'title'],
    emits: ['update:modelValue'],
    template: '<div><h3 class="dialog-title">{{ title }}</h3><slot /><slot name="footer" /></div>'
  },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': {
    name: 'FormItemStub',
    props: ['label'],
    template: '<div class="form-item"><span class="form-label">{{ label }}</span><slot /></div>'
  },
  'el-select': {
    name: 'SelectStub',
    props: ['modelValue', 'placeholder'],
    emits: ['update:modelValue', 'change'],
    template: '<div class="select-stub" :data-placeholder="placeholder"><slot /></div>'
  },
  'el-option': true,
  'el-switch': true,
  'el-input': true,
  'el-button': { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-alert': { template: '<div><slot /></div>' },
  'el-date-picker': true,
  'el-input-number': true,
  ImageUpload: true,
  OrderItemEditor: true,
  Warning: true
}

function createWrapper(props = {}, extraStubs = {}) {
  return mount(OrderFormDialog, {
    props: {
      visible: true,
      isEdit: false,
      form: { ...baseForm },
      products: [],
      partners: [],
      orderTotal: 0,
      onProductChange: () => {},
      titleName: '采购',
      partnerLabel: '供应商',
      partnerMode: 'select',
      showDate: false,
      showTaxRate: false,
      showPaymentMethod: false,
      hidePaymentStatus: true,
      ...props
    },
    global: { stubs: { ...stubs, ...extraStubs } }
  })
}

describe('OrderFormDialog', () => {
  it('renders 新建采购单 for purchase + !isEdit', () => {
    const wrapper = createWrapper({ titleName: '采购' })
    expect(wrapper.get('.dialog-title').text()).toBe('新建采购单')
  })

  it('renders 新建销售单 for sale + !isEdit', () => {
    const wrapper = createWrapper({ titleName: '销售' })
    expect(wrapper.get('.dialog-title').text()).toBe('新建销售单')
  })

  it('renders 编辑采购单 for purchase + isEdit', () => {
    const wrapper = createWrapper({ titleName: '采购', isEdit: true })
    expect(wrapper.get('.dialog-title').text()).toBe('编辑采购单')
  })

  it('uses select mode placeholder for supplier', () => {
    const wrapper = createWrapper({ partnerMode: 'select', partnerLabel: '供应商' })
    expect(wrapper.get('.select-stub').attributes('data-placeholder')).toBe('选择供应商')
  })

  it('uses createable mode placeholder for customer', () => {
    const wrapper = createWrapper({ partnerMode: 'createable', partnerLabel: '客户' })
    expect(wrapper.get('.select-stub').attributes('data-placeholder')).toBe('选择或输入客户名(可空=散客)')
  })

  it('shows date field when showDate=true and not editing', () => {
    const wrapper = createWrapper({ showDate: true })
    expect(wrapper.text()).toContain('日期')
  })

  it('hides date field when showDate=false', () => {
    const wrapper = createWrapper({ showDate: false })
    expect(wrapper.text()).not.toContain('日期')
  })

  it('hides date field when editing even if showDate=true', () => {
    const wrapper = createWrapper({ showDate: true, isEdit: true })
    expect(wrapper.text()).not.toContain('日期')
  })

  it('shows payment method when showPaymentMethod=true', () => {
    const wrapper = createWrapper({ showPaymentMethod: true })
    expect(wrapper.text()).toContain('支付方式')
  })

  it('hides payment method when showPaymentMethod=false', () => {
    const wrapper = createWrapper({ showPaymentMethod: false })
    expect(wrapper.text()).not.toContain('支付方式')
  })

  it('emits save when the primary button is clicked', async () => {
    const wrapper = createWrapper({ confirmText: '确认' })
    const save = wrapper.findAll('button').find(button => button.text() === '确认')
    expect(save).toBeTruthy()
    await save.trigger('click')
    expect(wrapper.emitted('save')).toHaveLength(1)
  })

  it('emits update:visible=false when cancel is clicked', async () => {
    const wrapper = createWrapper()
    const cancel = wrapper.findAll('button').find(button => button.text() === '取消')
    expect(cancel).toBeTruthy()
    await cancel.trigger('click')
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
  })

  it('emits partner-change when the createable partner select changes', async () => {
    const wrapper = createWrapper({ partnerMode: 'createable', partnerLabel: '客户' })
    const select = wrapper.getComponent({ name: 'SelectStub' })
    select.vm.$emit('change', '客户A')
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('partner-change')).toEqual([['客户A']])
  })

  // GT-D09：采购创建弹窗必须有字段级规则，而不是只靠全局 toast
  it('purchase create declares field-level rules for supplier/date/invoice', () => {
    const wrapper = createWrapper({
      orderType: 'purchase',
      partnerField: 'supplier_id',
      showDate: true,
      showTaxRate: true,
      showInvoiceFields: true
    })
    const rules = wrapper.vm.rules
    expect(rules.supplier_id[0].required).toBe(true)
    expect(rules.business_date[0].required).toBe(true)
    expect(rules.invoice_no[0].required).toBe(true)
    expect(rules.invoice_type[0].required).toBe(true)
    expect(rules.tax_rate[0].required).toBe(true)
  })

  it('validate returns false when the form reports invalid fields', async () => {
    const wrapper = createWrapper({}, {
      'el-form': {
        props: ['model', 'rules'],
        template: '<form><slot /></form>',
        methods: { validate: () => Promise.reject(new Error('invalid')) }
      }
    })
    expect(await wrapper.vm.validate()).toBe(false)
  })

  it('validate returns true when the form passes', async () => {
    const wrapper = createWrapper({}, {
      'el-form': {
        props: ['model', 'rules'],
        template: '<form><slot /></form>',
        methods: { validate: () => Promise.resolve(true) }
      }
    })
    expect(await wrapper.vm.validate()).toBe(true)
  })

  // GT-D09 的字段级错误渲染由 e2e（tests/e2e/purchases.spec.js）覆盖：
  // Element Plus 的 AsyncValidator 在 vitest/jsdom 下会停在 is-validating，
  // 单测只能断言 rules 契约，断言不到真实错误文案。
})
