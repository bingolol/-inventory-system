import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { fixtureLedger } from './ledgerScopeFixture'
import { createRouter, createMemoryHistory } from 'vue-router'
import Expenses from '../../src/views/Expenses.vue'

vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn(), createExpense: vi.fn(), reverseExpense: vi.fn() }
}))
vi.mock('../../src/api/finance', () => ({
  default: { getIncomeStatement: vi.fn().mockResolvedValue({ total_operating_expenses: '100.00' }) }
}))
vi.mock('../../src/api/payments', () => ({
  default: { createPayment: vi.fn() }
}))
vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() }
}))
vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  return { default: { getEnums }, getEnums }
})

import { ElMessage, ElMessageBox } from 'element-plus'
import expensesApi from '../../src/api/expenses'
import commonApi from '../../src/api/common'

// 简易表格桩：把行的默认插槽真正渲染出来，才能断言付款状态单元格的中文文案
const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /><slot name="empty" v-if="!data.length" /></div>'
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label', 'prop'],
  template: '<div class="el-table-column-stub" :data-label="label"><span v-for="row in tableData()" :key="row.id" class="cell"><slot :row="row">{{ row[prop] }}</slot></span></div>'
}

const stubs = {
  StatCards: true,
  RecurringExpenseGaps: true,
  DraftAttachmentPicker: true,
  RecordAttachmentButton: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /><slot name="extra-actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  ActionColumn: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true
}

function createWrapper() {
  const { pinia } = fixtureLedger()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/expense-outlay', component: Expenses }]
  })
  return { pinia, router }
}

async function mountExpenses() {
  const { pinia, router } = createWrapper()
  await router.push('/expense-outlay')
  return mount(Expenses, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } }
  })
}

function paymentStatusCell(wrapper) {
  return wrapper.findAll('.el-table-column-stub')
    .find(column => column.attributes('data-label') === '付款状态')
}

const expense = payment_status => ({
  id: 1,
  expense_date: '2026-10-01',
  category: '房租',
  functional_category: '管理费用',
  amount: '100.00',
  payment_status,
  has_active_payment: payment_status !== 'unpaid',
  description: '深链样例'
})

beforeEach(() => {
  vi.restoreAllMocks()
  vi.clearAllMocks()
  expensesApi.getExpenses.mockResolvedValue({ items: [], total: 0 })
  commonApi.getEnums.mockResolvedValue({
    values: { payment_status: ['paid', 'unpaid'] },
    labels: { payment_status: { paid: '已支付', unpaid: '未支付' } }
  })
})

describe('费用页冲红状态', () => {
  it('已冲红费用行显示已冲红标记，与筛选合计口径一致', async () => {
    expensesApi.getExpenses.mockResolvedValue({
      total: 1,
      items: [{ ...expense('unpaid'), is_reversed: true }]
    })
    const wrapper = await mountExpenses()
    await flushPromises()

    const statusCell = wrapper.findAll('.el-table-column-stub')
      .find(column => column.attributes('data-label') === '状态')
    expect(statusCell?.text()).toContain('已冲红')
    wrapper.unmount()
  })
})

describe('费用页付款状态', () => {
  it('直接打开页面就加载枚举并把未支付显示为中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('unpaid')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(commonApi.getEnums).toHaveBeenCalled()
    expect(paymentStatusCell(wrapper)?.text()).toContain('未支付')
    expect(wrapper.text()).not.toContain('unpaid')
    wrapper.unmount()
  })

  it('直接打开页面把已支付显示为中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('paid')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('已支付')
    expect(wrapper.text()).not.toMatch(/\bpaid\b/)
    wrapper.unmount()
  })

  it('直接打开页面把部分支付显示为中文', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: { payment_status: ['paid', 'partial', 'unpaid'] },
      labels: { payment_status: { paid: '已支付', partial: '部分支付', unpaid: '未支付' } }
    })
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('partial')] })
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('部分支付')
    expect(wrapper.text()).not.toMatch(/\bpartial\b/)
    wrapper.unmount()
  })

  it('枚举未返回时不显示 unpaid，返回后再显示中文', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('unpaid')] })
    const pendingEnums = {}
    commonApi.getEnums.mockReturnValue(new Promise(resolve => { pendingEnums.resolve = resolve }))
    const wrapper = await mountExpenses()
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toBe('-')
    expect(wrapper.text()).not.toContain('unpaid')

    pendingEnums.resolve({
      values: { payment_status: ['paid', 'unpaid'] },
      labels: { payment_status: { paid: '已支付', unpaid: '未支付' } }
    })
    await flushPromises()

    expect(paymentStatusCell(wrapper)?.text()).toContain('未支付')
    wrapper.unmount()
  })
})

const ReverseActionStub = {
  name: 'ActionColumn',
  props: ['actions'],
  emits: ['click'],
  template: '<button class="reverse-action-stub" @click="$emit(\'click\', \'reverse\')">冲红</button>'
}

async function mountExpensesWithReverseAction() {
  const { pinia, router } = createWrapper()
  await router.push('/expense-outlay')
  return mount(Expenses, {
    global: {
      plugins: [pinia, router],
      stubs: { ...stubs, ActionColumn: ReverseActionStub },
      directives: { loading: {} }
    }
  })
}

describe('费用页冲红提示仍需处理的资金', () => {
  it('费用只允许付款或冲红，已冲红的原单只读', async () => {
    expensesApi.getExpenses.mockResolvedValue({
      total: 2,
      items: [expense('unpaid'), { ...expense('unpaid'), id: 2, is_reversed: true }]
    })
    const wrapper = await mountExpensesWithReverseAction()
    await flushPromises()
    const actions = wrapper.findAllComponents(ReverseActionStub)
    expect(actions).toHaveLength(1)
    expect(actions[0].props('actions').map(action => action.key)).toEqual(['pay', 'reverse'])
    wrapper.unmount()
  })

  it('部分付款尚未退回，取消时不发送删除请求', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('partial')] })
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const wrapper = await mountExpensesWithReverseAction()
    await flushPromises()
    await wrapper.find('.reverse-action-stub').trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
    expect(expensesApi.reverseExpense).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('确认退款后整笔冲销，个人直接垫付不当作银行退款', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
    const success = vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
    for (const [method, mode] of [['company', 'refund'], ['private_advance', 'reject']]) {
      expensesApi.getExpenses.mockResolvedValue({
        total: 1, items: [{ ...expense('paid'), payment_method: method, has_active_payment: method === 'company' }]
      })
      expensesApi.reverseExpense.mockResolvedValue({
        data: { is_reversed: true, reversed_payment_ids: mode === 'refund' ? [1, 2] : [] }
      })
      const wrapper = await mountExpensesWithReverseAction()
      await flushPromises()
      await wrapper.find('.reverse-action-stub').trigger('click')
      await flushPromises()
      expect(expensesApi.reverseExpense).toHaveBeenLastCalledWith(1, mode)
      wrapper.unmount()
    }
    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
    expect(success).toHaveBeenCalledWith('费用已冲红，已一并冲销 2 笔付款')
  })

  it('已付费用冲红成功后用警告显示仍需处理的付款，不静默吞掉', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('paid')] })
    expensesApi.reverseExpense.mockResolvedValue({
      data: {
        expense_id: 1,
        is_reversed: true,
        pending_funds: '100.00',
        pending_payments: [{ id: 9, amount: '100.00', date: '2026-10-05' }],
        pending_summary: '付款 #9（2026-10-05，100.00 元，处理入口：资金流水页 → 付款记录 → 冲销，或助手 reverse_payment）'
      }
    })
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const successSpy = vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
    const wrapper = await mountExpensesWithReverseAction()
    await flushPromises()

    await wrapper.find('.reverse-action-stub').trigger('click')
    await flushPromises()

    expect(expensesApi.reverseExpense).toHaveBeenCalledWith(1, 'refund')
    expect(warningSpy).toHaveBeenCalledTimes(1)
    expect(successSpy).not.toHaveBeenCalled()
    const payload = warningSpy.mock.calls[0][0]
    const text = typeof payload === 'string' ? payload : payload.message
    expect(text).toContain('100.00')
    expect(text).toContain('仍需处理')
    expect(text).toContain('付款 #9')
    expect(text).toContain('冲红对应付款')
    wrapper.unmount()
  })

  it('未付款费用冲红保持普通成功提示，不误报待处理资金', async () => {
    expensesApi.getExpenses.mockResolvedValue({ total: 1, items: [expense('unpaid')] })
    expensesApi.reverseExpense.mockResolvedValue({
      data: { expense_id: 1, is_reversed: true }
    })
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const successSpy = vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
    const wrapper = await mountExpensesWithReverseAction()
    await flushPromises()

    await wrapper.find('.reverse-action-stub').trigger('click')
    await flushPromises()

    expect(expensesApi.reverseExpense).toHaveBeenCalledWith(1, 'reject')
    expect(warningSpy).not.toHaveBeenCalled()
    expect(successSpy).toHaveBeenCalledWith('费用已冲红')
    wrapper.unmount()
  })
})

const actualExpensePayload={category:'房租',functional_category:'管理费用',amount:'321.00',
  expense_date:'2026-09-10',payment_method:'company',description:'虚构费用'}
const receiptFor=(data)=>({success:true,operation:'create',entity_type:'expense',entity_id:7,
  data:{id:7,account_id:11,request_id:data.request_id}})
const pendingExpense=()=>Object.keys(localStorage).find(key=>key.startsWith('pending-expense:'))
async function openExpenseReceipt(){
  localStorage.clear()
  const wrapper=await mountExpenses();await flushPromises()
  const state=wrapper.vm.$.setupState
  await state.openCreateDialog();await flushPromises()
  expect(state.dialogVisible).toBe(true)
  const scope=state.expenseAuthority.capture()
  return {wrapper,state,scope,create:()=>state.createExpenseWithAttachment(actualExpensePayload,scope.api,scope)}
}
describe('具名费用创建真实回执',()=>{
  it.each([
    ['失败回执',(r)=>({...r,success:false})],
    ['非正ID',(r)=>({...r,entity_id:-1,data:{...r.data,id:-1}})],
    ['回执ID不一致',(r)=>({...r,data:{...r.data,id:9}})],
    ['异账回执',(r)=>({...r,data:{...r.data,account_id:22}})],
  ])('%s不得清除原次待核编号',async(_name,change)=>{
    const {wrapper,create}=await openExpenseReceipt()
    try{
      expensesApi.createExpense.mockImplementationOnce(async data=>change(receiptFor(data)))
      let rejected=false
      try{await create()}catch(e){rejected=true;expect(e.message).toContain('费用回执待核')}
      const key=pendingExpense()
      expect(rejected).toBe(true)
      expect(key).toBeTruthy()
      expect(localStorage.getItem(key)).toBe(expensesApi.createExpense.mock.calls[0][0].request_id)
    }finally{wrapper.unmount()}
  })
  it('真实同原次回执结束等待，不重复保存', async()=>{
    const {wrapper,create}=await openExpenseReceipt()
    try{
      expensesApi.createExpense.mockImplementationOnce(async data=>receiptFor(data))
      const result=await create()
      expect(result.entity_id).toBe(7)
      expect(expensesApi.createExpense).toHaveBeenCalledTimes(1)
      expect(pendingExpense()).toBeUndefined()
    }finally{wrapper.unmount()}
  })
  it('疑似重复仅按同一请求编号及人工确认的精确原单重试',async()=>{
    const {wrapper,create}=await openExpenseReceipt()
    try{
      expensesApi.createExpense.mockRejectedValueOnce({response:{data:{error:{
        code:'EXPENSE_DUPLICATE_SUSPECTED',data:{expense_id:77,window_seconds:60}
      }}}})
      vi.spyOn(ElMessageBox,'confirm').mockResolvedValueOnce('confirm')
      expensesApi.createExpense.mockImplementationOnce(async data=>receiptFor(data))
      await create()
      const [first,second]=expensesApi.createExpense.mock.calls
      expect(first[0].request_id).toBe(second[0].request_id)
      expect(second[0].confirm_duplicate_expense_id).toBe(77)
      expect(second[1]).toEqual(first[1])
      expect(pendingExpense()).toBeUndefined()
    }finally{wrapper.unmount()}
  })
  it('疑似重复确认迟到且切换账套不能提交旧次',async()=>{
    const {wrapper,state,create}=await openExpenseReceipt()
    try{
      expensesApi.createExpense.mockRejectedValueOnce({response:{data:{error:{
        code:'EXPENSE_DUPLICATE_SUSPECTED',data:{expense_id:77}
      }}}})
      let confirm
      const wait=new Promise(resolve=>{confirm=resolve})
      vi.spyOn(ElMessageBox,'confirm').mockReturnValueOnce(wait)
      const result=create().catch(error=>error)
      await flushPromises()
      state.accountStore.setCurrentAccount(22)
      confirm('confirm')
      expect((await result).cancelled).toBe(true)
      expect(expensesApi.createExpense).toHaveBeenCalledTimes(1)
      expect(pendingExpense()).toBeTruthy()
    }finally{wrapper.unmount()}
  })
})
