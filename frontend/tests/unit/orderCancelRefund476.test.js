import { testBinding, createLedgerPinia } from '../support/ledger-pinia'
import { useAccountStore } from '../../src/stores/account'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import OrderListView from '../../src/components/OrderListView.vue'
import ordersApi from '../../src/api/orders'
import invoicesApi from '../../src/api/invoices'
import partnersApi from '../../src/api/partners'
import productsApi from '../../src/api/products'
import apiClient from '../../src/api/index'
import axios from 'axios'
import { registerIcons } from '../../src/plugins/element-icons'

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import commonApi from '../../src/api/common'

function orderRow(overrides = {}) {
  return {
    id: 1,
    order_no: 'XS2026-01-01-10:00-1',
    customer_id: 3,
    customer_name: '虚构客户',
    items: [],
    total_price: '113.00',
    payment_status: 'paid',
    status: 'completed',
    business_date: '2026-01-01',
    notes: '',
    ...overrides,
  }
}

// 下拉菜单替身：默认插槽与下拉插槽都直接渲染，避免 jsdom 里等 popper 动画
const dropdownStubs = {
  'el-dropdown': { template: '<div><slot /><slot name="dropdown" /></div>' },
  'el-dropdown-menu': { template: '<div><slot /></div>' },
  'el-dropdown-item': { template: '<button class="dropdown-item"><slot /></button>' },
}

function button(root, label) {
  const target = root.findAll('button').find(el => el.text().replace(/\s/g, '') === label)
  expect(target, '缺少操作按钮 ' + label).toBeTruthy()
  return target
}

function mountOrderList(rows, orderType = 'sale') {
  const api = {
    getList: vi.fn().mockResolvedValue({ items: rows, total: rows.length, summary: {} }),
    update: vi.fn().mockResolvedValue({ success: true }),
    delete: vi.fn(),
    cancel: vi.fn().mockResolvedValue({ success: true }),
    confirmSuspension: vi.fn(),
  }
  const wrapper = mount(OrderListView, {
    props: { title: '销售记录', orderType, api },
    global: {
      plugins: [createLedgerPinia(), ElementPlus, { install: registerIcons }],
      stubs: {
        // These child dialogs have independent tests; the cancellation
        // confirmation and real checkbox/table/buttons below stay mounted.
        OrderFormDialog: true, NoInvoiceOrderDialog: true,
        ReturnOrderDialog: true, RecordAttachmentButton: true, ...dropdownStubs,
        'el-dialog': {
          props: ['modelValue'],
          template: '<div v-if="modelValue" class="delete-dialog"><slot /><slot name="footer" /></div>',
        },
        'el-popconfirm': { template: '<span @click="$emit(\'confirm\')"><slot name="reference" /></span>' },
      },
    },
  })
  return { wrapper, api }
}

let healthRequest
beforeEach(() => {
  vi.clearAllMocks()
  // No mounted order-page unit case should reach the real instance health
  // endpoint. Reject accidental network access immediately and fail the
  // test in teardown rather than letting an 8s HTTP timeout mask behavior.
  healthRequest = vi.spyOn(axios, 'get').mockRejectedValue(new Error('Unexpected real HTTP from order unit test'))
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
})

afterEach(() => {
  try {
    expect(healthRequest).not.toHaveBeenCalled()
  } finally {
    vi.restoreAllMocks()
  }
})

describe('订单的可用操作', () => {
  it.each([
    ['cancelSale', '/sales/11/cancel'],
    ['cancelPurchase', '/purchases/11/cancel'],
  ])('撤销方法 %s 仅通过查询参数传递退款声明', async (method, path) => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ success: true })
    await ordersApi[method](11, {})
    await ordersApi[method](11, { cash_handling: 'refund' })
    expect(post.mock.calls).toEqual([
      [path, null, { params: {} }],
      [path, null, { params: { cash_handling: 'refund' } }],
    ])
  })

  it.each(['completed', 'cancelled', 'suspended'])('状态 %s 不提供编辑或恢复入口', async status => {
    const { wrapper } = mountOrderList([orderRow({ status })])
    await flushPromises()

    const row = wrapper.get('.el-table__row')
    expect(row.text()).not.toContain('编辑')
    expect(row.text()).not.toContain('恢复')
    if (status === 'cancelled') expect(row.findAll('td').at(-1).find('button').exists()).toBe(false)
    wrapper.unmount()
  })
  it.each([
    ['sale', '收款'],
    ['purchase', '付款'],
  ])('已完成的 %s 只有明确确认实际退款才冲销关联资金', async (orderType, cashLabel) => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 7 })], orderType)
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('XS2026-01-01-10:00-1')
    expect(dialog.text()).toContain('保留原单')
    expect(dialog.text()).toContain(cashLabel)
    expect(dialog.text()).toContain('已实际退回')
    const checkbox = dialog.get('input[type="checkbox"]')
    expect(checkbox.element.checked).toBe(false)
    await checkbox.setValue(true)
    await button(dialog, '删除此单').trigger('click')
    await flushPromises()
    expect(api.cancel).toHaveBeenCalledWith(7, { cash_handling: 'refund' }, testBinding)
    expect(api.update).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    expect(api.getList).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('未选实际退款时默认不冲销资金，月结阻断原样提示，不报成功', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 8 })])
    api.cancel.mockRejectedValueOnce({ response: { status: 409, data: {
      error: { message: '2026-01 已月结，禁止取消', code: 'PERIOD_LOCKED', action: 'none' },
    } } })
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    await button(wrapper.get('.delete-dialog'), '删除此单').trigger('click')
    await flushPromises()
    expect(api.cancel).toHaveBeenCalledWith(8, {}, testBinding)
    expect(ElMessage.error).toHaveBeenCalledWith('2026-01 已月结，禁止取消')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(api.getList).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('点保留单据不提交，重开弹窗不能沿用上次勾选的退款声明', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 9 })])
    await flushPromises()
    const open = button(wrapper.get('.el-table__row'), '删除')
    await open.trigger('click')
    await wrapper.get('.delete-dialog input[type="checkbox"]').setValue(true)
    expect(wrapper.get('.delete-dialog input[type="checkbox"]').element.checked).toBe(true)
    await button(wrapper, '保留单据').trigger('click')
    expect(wrapper.find('.delete-dialog').exists()).toBe(false)
    await open.trigger('click')
    expect(wrapper.get('.delete-dialog input[type="checkbox"]').element.checked).toBe(false)
    expect(api.cancel).not.toHaveBeenCalled()
    expect(api.update).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('草稿确认只提交完成状态，不混入其他变更', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 21, status: 'pending', can_edit: true })])
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '确认入账').trigger('click')
    await flushPromises()
    expect(api.update).toHaveBeenCalledWith(21, { status: 'completed' })
    expect(api.cancel).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('挂起单确认期间切账会废弃原窗口，不能撤销旧账单据', async () => {
    const { wrapper, api } = mountOrderList([
      orderRow({ id: 3, status: 'suspended', payment_status: 'unpaid' }),
    ])
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('这张挂起单不再入账')
    expect(dialog.find('input[type="checkbox"]').exists()).toBe(false)
    const submit = button(dialog, '删除此单')
    useAccountStore(wrapper.vm.$pinia).setCurrentAccount(2)
    await submit.trigger('click')
    await flushPromises()
    expect(wrapper.find('.delete-dialog').exists()).toBe(false)
    expect(api.cancel).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('仅系统认定的空白草稿可以编辑和直接删除', async () => {
    const { wrapper, api } = mountOrderList([
      orderRow({ id: 1, status: 'pending', can_edit: true, payment_status: 'unpaid' }),
      orderRow({ id: 2, status: 'pending', can_edit: false }),
      orderRow({ id: 3, status: 'suspended', payment_status: 'unpaid' }),
    ], 'purchase')
    await flushPromises()
    const [draft, linked, suspended] = wrapper.findAll('.el-table__row')
    expect(draft.text()).toContain('编辑')
    expect(linked.text()).not.toContain('编辑')
    expect(suspended.text()).toContain('到期确认')
    await button(draft, '删除').trigger('click')
    await flushPromises()
    await button(wrapper.findAll('.el-table__row')[2], '删除').trigger('click')
    expect(api.cancel).not.toHaveBeenCalled()
    await button(wrapper.get('.delete-dialog'), '删除此单').trigger('click')
    await flushPromises()
    await button(wrapper.findAll('.el-table__row')[1], '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('付款')
    await dialog.get('input[type="checkbox"]').setValue(true)
    await button(dialog, '删除此单').trigger('click')
    await flushPromises()
    expect(api.delete).toHaveBeenCalledTimes(1)
    expect(api.delete).toHaveBeenCalledWith(1)
    expect(api.cancel.mock.calls).toEqual([[3, {}, testBinding], [2, { cash_handling: 'refund' }, testBinding]])
    wrapper.unmount()
  })
})


describe('销售编辑只接受当前明确选中的原单', () => {
  const draft = id => orderRow({
    id, order_no: 'XS-合成-' + id, customer_name: '合成客户' + id,
    status: 'pending', can_edit: true, payment_status: 'unpaid',
    customer_locked: false, line_lock_reason: null, requires_tax_rate: false,
    items: [{product_id: id + 10, product_name: '合成商品' + id,
      quantity: 1, gross_unit_price: '113.00', unit_price: '100.00'}],
  })
  const deferred = () => {
    let resolve
    const promise = new Promise(r => { resolve = r })
    return {promise, resolve}
  }
  const readOptions = () => {
    vi.spyOn(productsApi, 'getProducts').mockResolvedValue({items:[],total:0})
    vi.spyOn(partnersApi, 'getCustomers').mockResolvedValue({items:[],total:0})
  }

  it('同一账先选甲再选乙，甲晚到不得覆盖乙，更不得误写甲', async () => {
    const a = draft(31), b = draft(32), first = deferred(), second = deferred()
    readOptions()
    const get = vi.spyOn(ordersApi, 'getSaleForEdit')
      .mockImplementation(id => id===a.id ? first.promise : second.promise)
    const {wrapper, api} = mountOrderList([a,b])
    try {
      await flushPromises()
      const state = wrapper.vm.$.setupState
      const rows = wrapper.findAll('.el-table__row')
      await button(rows[0], '编辑').trigger('click')
      await button(rows[1], '编辑').trigger('click')
      expect(get.mock.calls).toEqual([[a.id,testBinding],[b.id,testBinding]])
      second.resolve(b)
      await flushPromises()
      expect(state.orderForm.editDialogVisible.value).toBe(true)
      expect(state.orderForm.editForm.value.id).toBe(b.id)
      expect(state.orderForm.editForm.value.customer_name).toBe(b.customer_name)
      expect(state.orderForm.editForm.value.items[0].product_id).toBe(b.items[0].product_id)
      first.resolve(a)
      await flushPromises()
      expect(state.orderForm.editForm.value.id).toBe(b.id)
      expect(state.orderForm.editForm.value.customer_name).toBe(b.customer_name)
      expect(state.orderForm.editForm.value.items[0].product_id).toBe(b.items[0].product_id)
      expect(api.update).not.toHaveBeenCalled()
      state.orderForm.editForm.value.notes='仅编辑实际选中的乙单'
      await state.handleEditSave()
      expect(api.update.mock.calls).toEqual([[b.id,{notes:'仅编辑实际选中的乙单'},testBinding]])
      expect(api.cancel).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })

  it('新选择若返回错单或读取失败，不能用上次编辑窗口写旧原单；重读实际乙单才能恢复', async () => {
    const a=draft(31),b=draft(32)
    readOptions()
    const get=vi.spyOn(ordersApi,'getSaleForEdit').mockResolvedValueOnce(a)
      .mockResolvedValueOnce(a).mockRejectedValueOnce(Error('合成读取失败')).mockResolvedValueOnce(b)
    const {wrapper,api}=mountOrderList([a,b])
    try{
      await flushPromises()
      const state=wrapper.vm.$.setupState
      await state.showEdit(a)
      expect(state.orderForm.editForm.value.id).toBe(a.id)
      expect(state.orderForm.editDialogVisible.value).toBe(true)
      await state.showEdit(b)
      expect(state.orderForm.editDialogVisible.value).toBe(false)
      await state.handleEditSave()
      expect(api.update).not.toHaveBeenCalled()
      await state.showEdit(b)
      expect(state.orderForm.editDialogVisible.value).toBe(false)
      await state.handleEditSave()
      expect(api.update).not.toHaveBeenCalled()
      await state.showEdit(b)
      expect(get.mock.calls).toEqual([[a.id,testBinding],[b.id,testBinding],[b.id,testBinding],[b.id,testBinding]])
      expect(state.orderForm.editForm.value.id).toBe(b.id)
      expect(state.orderForm.editDialogVisible.value).toBe(true)
      expect(api.update).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })

  it('切到账套乙后晚到甲账原单不重开，不产生提交',async()=>{
    const a=draft(31),pending=deferred()
    readOptions()
    const get=vi.spyOn(ordersApi,'getSaleForEdit').mockReturnValue(pending.promise)
    const {wrapper,api}=mountOrderList([a])
    try{
      await flushPromises()
      const state=wrapper.vm.$.setupState
      const reading=state.showEdit(a)
      expect(get).toHaveBeenCalledWith(a.id,testBinding)
      useAccountStore(wrapper.vm.$pinia).setCurrentAccount(2)
      pending.resolve(a)
      await reading
      await flushPromises()
      expect(state.orderForm.editDialogVisible.value).toBe(false)
      await state.handleEditSave()
      expect(api.update).not.toHaveBeenCalled()
      expect(api.cancel).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
})

describe('编辑原单读取的真实字段边界',()=>{
  const actual=()=>orderRow({id:31,status:'pending',can_edit:true,customer_locked:false,
    line_lock_reason:null,requires_tax_rate:false,items:[{product_id:9,product_name:'合成商品',
      quantity:1,gross_unit_price:'113.00',unit_price:'100.00'}]})
  it.each([
    ['缺客户名',row=>delete row.customer_name],
    ['缺备注',row=>delete row.notes],
    ['非法锁标记',row=>{row.line_lock_reason=true}],
    ['缺商品',row=>delete row.items[0].product_id],
    ['缺商品名',row=>delete row.items[0].product_name],
    ['空数量',row=>{row.items[0].quantity=null}],
    ['缺含税价格',row=>delete row.items[0].gross_unit_price],
    ['空净价',row=>{row.items[0].unit_price=null}],
  ])('%s不得打开、缺来源不得提交；明示null的历史含税价格保持合法可见',async(_label,mutate)=>{
    const good=actual(),bad=actual();mutate(bad)
    vi.spyOn(productsApi,'getProducts').mockResolvedValue({items:[],total:0})
    vi.spyOn(partnersApi,'getCustomers').mockResolvedValue({items:[],total:0})
    vi.spyOn(ordersApi,'getSaleForEdit').mockResolvedValueOnce(bad).mockResolvedValueOnce(
      {...good,items:[{...good.items[0],gross_unit_price:null}]})
    const {wrapper,api}=mountOrderList([good])
    try{
      await flushPromises()
      const state=wrapper.vm.$.setupState
      await state.showEdit(good)
      expect(state.orderForm.editDialogVisible.value).toBe(false)
      await state.handleEditSave()
      expect(api.update).not.toHaveBeenCalled()
      await state.showEdit(good)
      await flushPromises()
      expect(state.orderForm.editDialogVisible.value).toBe(true)
      expect(state.orderForm.editForm.value.items[0].gross_unit_price).toBeNull()
      expect(state.orderForm.editForm.value.items[0].unit_price).toBe(100)
      expect(api.update).not.toHaveBeenCalled()
    }finally{await flushPromises();wrapper.unmount();await flushPromises()}
  })
})

describe('蓝票创建只用真实原票及订单回执',()=>{
  async function setup(type, mutate, {switchLedger=false,wrongReadback=false}={}){
    const sale=type==='sale',id=51,invoiceId=71,number='合成票'+type
    const order=orderRow({id,has_invoice:true,source_type:'invoice'})
    const invoice={id:invoiceId,invoice_no:number,direction:sale?'out':'in',is_red_invoice:false,
      related_order_type:sale?'sale_order':'purchase_order',related_order_id:id}
    const receipt={success:true,operation:'create',entity_type:'invoice',entity_id:invoiceId,data:{...invoice},
      ...(sale?{sale_order_id:id}:{})}
    mutate(receipt)
    vi.spyOn(productsApi,'getProducts').mockResolvedValue({items:[],total:0})
    vi.spyOn(partnersApi,'getCustomers').mockResolvedValue({items:[{id:3,name:'合成客户'}],total:1})
    vi.spyOn(partnersApi,'getSuppliers').mockResolvedValue({items:[{id:3,name:'合成客户'}],total:1})
    vi.spyOn(apiClient,'post').mockImplementation(async(path,body)=>{
      if(path!=='/invoices/derive-amounts')throw Error('意外post '+path)
      return {results:[{amount_without_tax:100,tax_amount:1,amount_with_tax:101}]}
    })
    const post=vi.spyOn(invoicesApi,'quickCreateInvoice').mockResolvedValue(receipt)
    const get=vi.spyOn(apiClient,'get').mockImplementation(async path=>{
      if(path===`/${sale?'sales':'purchases'}/${id}`)return order
      throw Error('意外get '+path)
    })
    let resolve
    const original=vi.spyOn(invoicesApi,'getInvoice').mockImplementation(()=>switchLedger?
      new Promise(r=>{resolve=r}):Promise.resolve(wrongReadback?{...invoice,related_order_id:99}:invoice))
    vi.spyOn(ElMessage,'warning').mockImplementation(()=>{})
    const {wrapper}=mountOrderList([],type)
    try{
      await flushPromises()
      const state=wrapper.vm.$.setupState
      state.showCreate()
      await flushPromises()
      state.orderForm.form.value={invoice_no:number,customer_name:'合成客户',supplier_id:3,
        tax_rate:0.01,items:[{product_id:9,quantity:1,unit_price:100}],
        purpose:'resale',payment_method:'company',business_date:'2026-03-10'}
      const scope=state.authority.capture()
      const pending=sale?state._createSaleViaInvoice(false,scope):state._createPurchase(false,scope)
      if(switchLedger){
        await flushPromises()
        expect(original).toHaveBeenCalledWith(invoiceId,testBinding)
        useAccountStore(wrapper.vm.$pinia).setCurrentAccount('2')
        resolve(invoice)
      }
      await pending
      await flushPromises()
      expect(post).toHaveBeenCalledTimes(1)
      expect(post.mock.calls[0][0]).toMatchObject({invoice_no:number,direction:invoice.direction})
      return {success:state.orderForm.operationFeedback.value.show,post,get,original}
    }finally{await flushPromises();wrapper.unmount();await flushPromises()}
  }
  it.each(['sale','purchase'])('%s 明确有效回执，真实原票关系及订单读回才成功',async type=>{
    const result=await setup(type,()=>{})
    expect(result.original).toHaveBeenCalledWith(71,testBinding)
    expect(result.get).toHaveBeenCalledWith(type==='sale'?'/sales/51':'/purchases/51',testBinding)
    expect(result.success).toBe(true)
  })
  it.each(['sale','purchase'].flatMap(type => [
    ['失败',r=>{r.success=false}],['缺成功',r=>delete r.success],['错动作',r=>{r.operation='update'}],
    ['错票ID',r=>{r.entity_id=72}],['缺票ID',r=>delete r.data.id],
    ['错票号',r=>{r.data.invoice_no='别的发票'}],['红票',r=>{r.data.is_red_invoice=true}],
  ].map(([label,mutate])=>[type,label,mutate])))('%s %s回执不声称成功',async(type,_label,mutate)=>{
    const result=await setup(type,mutate)
    expect(result.success).toBe(false)
    expect(result.get).not.toHaveBeenCalled()
  })
  it.each(['sale','purchase'])('%s 回执关系与真实原票不一致不能读取/绑定错订单',async type=>{
    const result=await setup(type,()=>{},{wrongReadback:true})
    expect(result.original).toHaveBeenCalledWith(71,testBinding)
    expect(result.success).toBe(false)
    expect(result.get).not.toHaveBeenCalled()
  })
  it.each(['sale','purchase'])('%s 读取原票期间切账，迟到原票不能成功/关联',async type=>{
    const result=await setup(type,()=>{},{switchLedger:true})
    expect(result.success).toBe(false)
    expect(result.get).not.toHaveBeenCalled()
  })
})
