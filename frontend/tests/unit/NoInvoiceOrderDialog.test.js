import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { ElMessageBox } from 'element-plus'

const fetchNoInvoiceAttempt = vi.fn()
const reserveNoInvoiceAttempt = vi.fn()
const executeNoInvoiceAttempt = vi.fn()
const resolveNoInvoiceAttempt = vi.fn()

vi.mock('../../src/api/orders', () => ({
  default: {
    fetchNoInvoiceAttempt: (...args) => fetchNoInvoiceAttempt(...args),
    reserveNoInvoiceAttempt: (...args) => reserveNoInvoiceAttempt(...args),
    executeNoInvoiceAttempt: (...args) => executeNoInvoiceAttempt(...args),
    resolveNoInvoiceAttempt: (...args) => resolveNoInvoiceAttempt(...args),
  },
}))

import NoInvoiceOrderDialog from '../../src/components/NoInvoiceOrderDialog.vue'
import { useEnumsStore } from '../../src/stores/enums'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'

import {
  createIdempotencyKey,
  buildNoInvoiceSalePayload,
  buildNoInvoicePurchasePayload,
  sourceTypeLabel,
} from '../../src/utils/noInvoiceOrder'

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  useEnumsStore().enums = { values: {
    payment_status: ['unpaid', 'pending', 'partial', 'paid'],
    no_invoice_sale_initial_payment_statuses: ['unpaid', 'pending'],
    payment_method: ['company', 'private_advance'],
    purchase_purpose: ['resale'],
  }, labels: {
    payment_status: {unpaid: '未支付', paid: '已支付'},
    payment_method: {company: '公司', private_advance: '个人垫付'},
    purchase_purpose: {resale: '购入转售'},
  } }
  sessionStorage.clear()
  const accounts = useAccountStore()
  accounts.instanceId = 'instance-test-a'
  accounts.setAccounts([{ id: 1, ledger_uid: 'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin' }, { id: 2, ledger_uid: 'b'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin' }])
  accounts.setCurrentAccount('1')
  const auth=useAuthStore();auth.username='test-admin';auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000
  fetchNoInvoiceAttempt.mockReset().mockResolvedValue({ attempt: null })
  reserveNoInvoiceAttempt.mockReset()
  executeNoInvoiceAttempt.mockReset()
  resolveNoInvoiceAttempt.mockReset().mockResolvedValue({ resolved: true })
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
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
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

const reserve = (attemptId = 'reserved-1') => ({ attempt_id: attemptId, state: 'reserved',scope_state:'current',requires_reauthorization:false, review: {
  business_date: '2026-06-05', partner_id: 9, items: [{ product_id: 7, quantity: 1, gross_unit_price: 174 }],
} })
const receipt = (attemptId = 'reserved-1', receiptFields = {}) => ({ attempt_id: attemptId, state: 'committed',scope_state:'current',requires_reauthorization:false, receipt: {
  order_no: 'XS2026-01', order_id: 42, total_price: 452, tax_amount: 4.48,
  original_facts_available: true, current: {
    order_status: 'completed', posting_status: 'posted', posting_status_label: '当前凭证已过账',
  }, ...receiptFields,
} })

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
  it('销售只用专用枚举；公司采购仅未付款，个人垫付采购仅实际全额付清', async () => {
    const sale = mountDialog()
    const purchase = mountDialog({ orderType: 'purchase' })
    await flushPromises()
    const options = wrapper => wrapper.findAll('[data-option]').map(node => node.attributes('data-option'))
    expect(options(sale).filter(value => ['unpaid', 'pending', 'partial', 'paid'].includes(value))).toEqual(['unpaid', 'pending'])
    const paymentValues=wrapper=>options(wrapper).filter(value=>['unpaid','pending','partial','paid'].includes(value))
    expect(paymentValues(purchase)).toEqual(['unpaid'])
    purchase.vm.form.payment_method='private_advance'
    await flushPromises()
    expect(paymentValues(purchase)).toEqual(['paid'])
    expect(sale.text()).toContain('明确选择收款账户')
  })

  it.each(['paid', 'partial'])('销售不提交也不偷偷改写旧状态 %s', async (status) => {
    const wrapper = mountDialog()
    await flushPromises()
    fillSaleRow(wrapper)
    wrapper.vm.form.payment_status = status
    await wrapper.vm.submit()
    expect(reserveNoInvoiceAttempt).not.toHaveBeenCalled()
    expect(wrapper.vm.form.payment_status).toBe(status)
  })
})

describe('服务端控制的无票原次', () => {
  it('首次先持久保留；重入页面只查原单不自动写，手动核对同一次', async () => {
    const a = mountDialog()
    await flushPromises()
    fillSaleRow(a)
    reserveNoInvoiceAttempt.mockResolvedValueOnce({ created: true, attempt: reserve() })
    executeNoInvoiceAttempt.mockRejectedValueOnce(new Error('模拟丢回执'))
    fetchNoInvoiceAttempt.mockResolvedValue({ attempt: reserve() })
    await a.vm.submit()
    expect(reserveNoInvoiceAttempt).toHaveBeenCalledTimes(1)
    expect(executeNoInvoiceAttempt.mock.calls[0].slice(0, 2)).toEqual(['sale', 'reserved-1'])
    expect(a.get('[data-testid="no-invoice-recovery"]').exists()).toBe(true)
    expect(a.find('form').exists()).toBe(false)
    expect(sessionStorage.length).toBe(0)
    a.unmount()

    const b = mountDialog()
    await flushPromises()
    expect(b.get('[data-testid="no-invoice-recovery"]').exists()).toBe(true)
    expect(executeNoInvoiceAttempt).toHaveBeenCalledTimes(1)
    executeNoInvoiceAttempt.mockResolvedValueOnce({ replay: true, attempt: receipt() })
    await b.vm.retryOriginal()
    expect(executeNoInvoiceAttempt.mock.calls[1].slice(0,3)).toEqual(executeNoInvoiceAttempt.mock.calls[0].slice(0,3))
    expect(executeNoInvoiceAttempt.mock.calls[0][3]).toBeUndefined()
    expect(executeNoInvoiceAttempt.mock.calls[1][3]).toEqual({})
    expect(b.text()).toContain('沿用原单')
    expect(b.text()).toContain('4.48')
  })

  const privateAdvanceAttempt = (fields = {}) => ({
    ...reserve('private-advance-original'),
    scope_state:'session_changed', requires_reauthorization:true, review_fingerprint:'verified-original',
    review:{ business_date:'2026-08-01', partner_id:9, payment_method:'private_advance',
      purpose:'resale', payment_status:'paid', advancer_name:'测试甲', advance_date:'2026-08-06',
      items:[{product_id:7,quantity:2,unit_price:'66.00'}], ...fields },
  })

  it('恢复垫付采购时先逐条核对原实际垫付人、实际日期与供应商已全额收款；旧批准不可继承', async () => {
    fetchNoInvoiceAttempt.mockResolvedValueOnce({attempt:privateAdvanceAttempt()})
    const wrapper=mountDialog({orderType:'purchase',partners:[{id:9,name:'独立供应商'}],products:[{id:7,name:'合成墨盒'}]})
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockRejectedValueOnce('cancel')
    try {
      await flushPromises()
      const recovery=wrapper.get('[data-testid="no-invoice-recovery"]')
      for(const detail of ['原业务日期：2026-08-01','实际垫付人：测试甲','实际垫付日期：2026-08-06','供应商实际收款状态：已全额付清供应商']){
        expect(recovery.text()).toContain(detail)
      }
      expect(wrapper.find('form').exists()).toBe(false)
      expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()
      await wrapper.vm.retryOriginal()
      expect(confirm).toHaveBeenCalledTimes(1)
      const message=confirm.mock.calls[0][0]
      for(const detail of ['原业务日期：2026-08-01','实际垫付人：测试甲','实际垫付日期：2026-08-06','供应商实际收款状态：已全额付清供应商']){
        expect(message).toContain(detail)
      }
      expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()

      confirm.mockResolvedValueOnce('confirm')
      executeNoInvoiceAttempt.mockResolvedValueOnce({replay:true,attempt:receipt('private-advance-original')})
      await wrapper.vm.retryOriginal()
      expect(executeNoInvoiceAttempt).toHaveBeenCalledWith('purchase','private-advance-original',
        expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}),
        {reconfirm_original:true,review_fingerprint:'verified-original'})
      expect(reserveNoInvoiceAttempt).not.toHaveBeenCalled()
    }finally{confirm.mockRestore();wrapper.unmount()}
  })

  it.each([{advancer_name:null},{advance_date:null},{payment_status:'unpaid'}])('缺真实垫付事实时不凭空填写，不弹确认，不执行 %j',async(fields)=>{
    fetchNoInvoiceAttempt.mockResolvedValueOnce({attempt:privateAdvanceAttempt(fields)})
    const wrapper=mountDialog({orderType:'purchase'})
    const confirm=vi.spyOn(ElMessageBox,'confirm')
    try{
      await flushPromises()
      const summary=wrapper.get('[data-testid="no-invoice-recovery"]').text()
      if(fields.advancer_name===null)expect(summary).toContain('实际垫付人：未核实')
      if(fields.advance_date===null)expect(summary).toContain('实际垫付日期：未核实')
      if(fields.payment_status==='unpaid')expect(summary).not.toContain('供应商实际收款状态：已全额付清供应商')
      await wrapper.vm.retryOriginal()
      expect(wrapper.text()).toContain('旧原次实际垫付事实未核实')
      expect(confirm).not.toHaveBeenCalled()
      expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()
      expect(reserveNoInvoiceAttempt).not.toHaveBeenCalled()
    }finally{confirm.mockRestore();wrapper.unmount()}
  })

  it('另一标签已经保留的表单不自动执行', async () => {
    const a = mountDialog()
    await flushPromises()
    fillSaleRow(a)
    reserveNoInvoiceAttempt.mockResolvedValueOnce({ created: false, attempt: reserve('other-tab') })
    await a.vm.submit()
    expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()
    expect(a.get('[data-testid="no-invoice-recovery"]').exists()).toBe(true)
  })

  it('购销各绑正确账套代际；切账不暴露上一个还在等待的摘要', async () => {
    let claimOld
    fetchNoInvoiceAttempt.mockImplementationOnce(() => new Promise(r => { claimOld = r }))
    const a = mountDialog({ orderType: 'purchase' })
    const store = useAccountStore()
    store.setCurrentAccount('2')
    await flushPromises()
    claimOld({ attempt: reserve('already-from-previous') })
    await flushPromises()
    expect(a.find('[data-testid="no-invoice-recovery"]').exists()).toBe(false)
    expect(fetchNoInvoiceAttempt.mock.calls.at(-1)[1]).toMatchObject({
      _boundAccountId: '2', _boundLedgerUid: 'b'.repeat(32), _boundLedgerGrant:'workspace_admin',_boundLedgerRevision:1,
    })
    a.vm.form.partner_id = 9
    fillSaleRow(a)
    reserveNoInvoiceAttempt.mockResolvedValueOnce({ created: true, attempt: reserve('genuine-purchase') })
    executeNoInvoiceAttempt.mockResolvedValueOnce({ replay: false, attempt: receipt('genuine-purchase', {
      order_no: 'CG-01', inventory_account_code: '1403', tax_amount: 0,
    }) })
    await a.vm.submit()
    expect(reserveNoInvoiceAttempt.mock.calls[0][0]).toBe('purchase')
    expect(reserveNoInvoiceAttempt.mock.calls[0][1].items[0]).toHaveProperty('unit_price')
    expect(a.text()).toContain('1403')
  })

  it('已过账待确认不能重录；只有明确确认后才能另建', async () => {
    fetchNoInvoiceAttempt.mockResolvedValueOnce({ attempt: receipt() })
    const a = mountDialog()
    await flushPromises()
    await a.vm.submit()
    expect(reserveNoInvoiceAttempt).not.toHaveBeenCalled()
    expect(a.find('form').exists()).toBe(false)
    await a.findAll('button').find(x => x.text() === '已核对原单，另记一笔').trigger('click')
    await flushPromises()
    expect(resolveNoInvoiceAttempt.mock.calls[0].slice(0, 3)).toEqual(['sale', 'reserved-1', 'acknowledge_recorded'])
    expect(a.find('form').exists()).toBe(true)
  })

  it('原次已冲红显示当前状态、首次金额不改变；确认前只能查看原单', async () => {
    fetchNoInvoiceAttempt.mockResolvedValueOnce({ attempt: receipt('cancelled', { current: {
      order_status: 'cancelled', posting_status: 'reversed', posting_status_label: '当前原凭证已冲红',
    }}) })
    const a = mountDialog()
    await flushPromises()
    expect(a.text()).toContain('沿用原单')
    expect(a.text()).toContain('当前原凭证已冲红')
    expect(a.text()).toContain('历史成功回执不代表本单现在仍然入账')
    expect(a.text()).toContain('452.00')
    expect(a.find('form').exists()).toBe(false)
    expect(a.findAll('button').some(b=>b.text()==='已核对原单，另记一笔')).toBe(true)
    expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()
  })

  it('历史回执金额缺失或凭证链状态待核时不显示零额、不允许另记', async () => {
    fetchNoInvoiceAttempt.mockResolvedValueOnce({ attempt: receipt('legacy', {
      original_facts_available: false, total_price: null, tax_amount: null,
      current: { order_status: 'completed', posting_status: 'needs_review', posting_status_label: '当前凭证链待核对' },
    }) })
    const a = mountDialog()
    await flushPromises()
    expect(a.text()).toContain('首次成功回执待人工核对')
    expect(a.text()).not.toContain('¥0.00')
    expect(a.find('form').exists()).toBe(false)
    expect(a.findAll('button').some(b=>b.text()==='已核对原单，另记一笔')).toBe(false)
    expect(resolveNoInvoiceAttempt).not.toHaveBeenCalled()
  })

  it('不读取旧标签的业务正文，只阻止重录并要求人工回查', async () => {
    const slot = 'inventory:no-invoice-attempt:v1:' + JSON.stringify(['instance-test-a', '1', 'sale', 'test-admin'])
    sessionStorage.setItem(slot, JSON.stringify({ evidence: '不能显示这个旧凭据', idempotency_key: 'unstable-key' }))
    const a = mountDialog()
    await flushPromises()
    expect(a.find('form').exists()).toBe(false)
    expect(a.text()).not.toContain('不能显示这个旧凭据')
    await a.vm.submit()
    expect(reserveNoInvoiceAttempt).not.toHaveBeenCalled()
    expect(executeNoInvoiceAttempt).not.toHaveBeenCalled()
  })
})

describe('账套税率输入', () => {
  it('小规模不显示税率，一般纳税人必填，身份未知不猜默认值', async () => {
    const accounts = useAccountStore()
    accounts.setAccounts([{ id: 1, ledger_uid: 'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin', taxpayer_type: 'small_scale' }])
    const wrapper = mountDialog()
    await flushPromises()
    expect(wrapper.vm.showTaxRate).toBe(false)
    accounts.setAccounts([{ id: 1, ledger_uid: 'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin', taxpayer_type: 'general' }])
    expect(wrapper.vm.showTaxRate).toBe(true)
    expect(wrapper.vm.taxRateRequired).toBe(true)
    expect(wrapper.vm.form.tax_rate).toBeNull()
    accounts.setAccounts([])
    expect(wrapper.vm.showTaxRate).toBe(true)
    expect(wrapper.vm.taxRateRequired).toBe(false)
  })
})
