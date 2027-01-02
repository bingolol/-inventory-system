import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import {nextTick} from 'vue'

// 周期费用漏录提示：金额未知不显示 0；估计金额要说明不是实付；读取失败不能当"没有漏录"
const { routerPush, messageMock, confirmMock } = vi.hoisted(() => {
  const routerPush = vi.fn()
  const messageMock = vi.fn()
  messageMock.success = vi.fn()
  messageMock.error = vi.fn()
  return { routerPush, messageMock, confirmMock:vi.fn() }
})

vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))
vi.mock('element-plus', () => ({ ElMessage: messageMock, ElMessageBox:{confirm:confirmMock} }))
vi.mock('../../src/api/expenses', () => ({
  default: {
    getRecurringGaps: vi.fn(),
    markRecurringPeriod: vi.fn().mockResolvedValue({ state: 'not_applicable' }),
    getRecurringPlans:vi.fn(),getExpenses:vi.fn(),linkPlanExpense:vi.fn(),unlinkPlanPeriod:vi.fn(),
  },
}))

import expensesApi from '../../src/api/expenses'
import RecurringExpenseGaps from '../../src/components/RecurringExpenseGaps.vue'

function payload(items, extra = {}) {
  return {
    period: '2026-06',
    items,
    total: items.length,
    pending_count: items.filter(i => i.state === 'pending').length,
    review_required_count: 0,
    coverage_note: '只检查用户已登记的周期费用计划；没有计划就不猜该有什么支出。',
    ...extra,
  }
}

const firstBook={id:11,name:'合成账甲',ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'}
const secondBook={...firstBook,id:12,name:'合成账乙',ledger_uid:'b'.repeat(32)}
function render() {
  const pinia=createPinia();setActivePinia(pinia)
  const account=useAccountStore();account.bindInstance('fixture-instance');account.setAccounts([firstBook,secondBook]);account.setCurrentAccount(11)
  const auth=useAuthStore();auth.username='合成用户';auth.accessToken='isolated-unit';auth.expiresAt=Date.now()+3600000
  return mount(RecurringExpenseGaps, {
    props: { period: '2026-06' },
    global: {
      plugins:[pinia],stubs: {
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
      },
    },
  })
}

beforeEach(() => {
  localStorage.clear()
  routerPush.mockReset()
  confirmMock.mockReset()
  expensesApi.getRecurringPlans.mockReset()
  expensesApi.getExpenses.mockReset()
  expensesApi.linkPlanExpense.mockReset()
  expensesApi.unlinkPlanPeriod.mockReset()
  messageMock.success.mockReset()
  expensesApi.getRecurringGaps.mockReset()
  expensesApi.markRecurringPeriod.mockReset()
  expensesApi.markRecurringPeriod.mockResolvedValue({ state: 'not_applicable' })
})

describe('周期费用漏录提示', () => {
  it('金额未知显示"金额未知"，不显示 ¥0', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 1, category: '水电', functional_category: '管理费用',
      amount_kind: 'unknown', amount_kind_label: '金额未知', amount: null,
      state: 'pending', state_label: '未处理',
      impact: '计划金额未知：只提示该月应有这笔费用，金额以实际发生为准，不按 0 计',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('金额未知')
    expect(text).not.toContain('¥0.00')
    wrapper.unmount()
  })

  it('估计金额明确说明不是实付', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 2, category: '水电', functional_category: '管理费用',
      amount_kind: 'estimated', amount_kind_label: '估计金额', amount: 120,
      state: 'pending', state_label: '未处理',
      impact: '计划为估计金额（约 120.0 元）：仅供提醒，不是实付；实际金额以真实费用与付款事实为准',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('估计金额')
    expect(text).toContain('不是实付')
    wrapper.unmount()
  })

  it('已落实的计划不再出现在待处理清单', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([
      { plan_id: 3, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
        amount: 1300, state: 'expense_linked', state_label: '已落实费用',
        impact: '本属期已有该类别费用，不缺漏', route: '/expenses', expense_id: 9, link_source:'auto', voucher:null },
    ]))
    const wrapper = render()
    await flushPromises()

    const lists = wrapper.findAll('.rg-list')
    expect(lists).toHaveLength(1)
    expect(lists[0].findAll('.rg-item')).toHaveLength(1)
    expect(lists[0].text()).toContain('已有同期费用单')
    expect(lists[0].find('[data-testid="link-expense"]').exists()).toBe(false)
    expect(wrapper.find('.rg-hint').exists()).toBe(false)
    wrapper.unmount()
  })

  it('读取失败明确报错，不显示成"没有漏录"', async () => {
    expensesApi.getRecurringGaps.mockRejectedValue(new Error('网络不可用'))
    const wrapper = render()
    await flushPromises()

    expect(wrapper.text()).toContain('网络不可用')
    expect(wrapper.text()).toContain('不能当作')
    expect(wrapper.text()).not.toContain('均已落实')
    wrapper.unmount()
  })

  it('标记本月不适用后重新读取', async () => {
    expensesApi.getRecurringGaps.mockResolvedValue(payload([{
      plan_id: 4, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
      amount: 1300, state: 'pending', state_label: '未处理',
      impact: '计划为已确认金额 1300.0 元：本属期未见该类别费用，可能漏录',
      route: '/expenses', expense_id: null,
    }]))
    const wrapper = render()
    await flushPromises()

    const target = wrapper.findAll('button').find(b => b.text().includes('本月不适用'))
    expect(target).toBeTruthy()
    await target.trigger('click')
    await flushPromises()

    expect(expensesApi.markRecurringPeriod).toHaveBeenCalledWith(
      expect.objectContaining({ plan_id: 4, period: '2026-06', state: 'not_applicable' }),
      expect.objectContaining({_boundLedgerUid:firstBook.ledger_uid,_boundAccountId:'11'}))
    expect(expensesApi.getRecurringGaps).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('旧期间响应晚到不覆盖新期间（防串期）', async () => {
    let resolveOld
    const oldPromise = new Promise((resolve) => { resolveOld = resolve })
    expensesApi.getRecurringGaps
      .mockImplementationOnce(() => oldPromise)
      .mockResolvedValueOnce(payload([], {period:'2026-07'}))

    const wrapper = render()
    await flushPromises()
    await wrapper.setProps({ period: '2026-07' })
    await flushPromises()

    resolveOld(payload([{
      plan_id: 5, category: '房租', amount_kind: 'confirmed', amount_kind_label: '已确认金额',
      amount: 1300, state: 'pending', state_label: '未处理',
      impact: '旧期间的漏录', route: '/expenses', expense_id: null,
    }]))
    await flushPromises()

    expect(wrapper.text()).not.toContain('旧期间的漏录')
    wrapper.unmount()
  })
})


const realPending={plan_id:17, category:'合成漏录水电', functional_category:'管理费用',
  amount_kind:'unknown',amount_kind_label:'金额未知',amount:null,state:'pending',
  state_label:'未处理',expense_id:null,impact:'真实计划金额未知，不按0计',route:'/expenses'}

describe('真实漏录读回不能用等待/未知冒充已结清',()=>{
  it('首次HTTP挂起不显示已落实，实际响应空才显示空', async()=>{
    let complete
    expensesApi.getRecurringGaps.mockReturnValueOnce(new Promise(resolve=>{complete=resolve}))
    const w=render()
    await flushPromises()
    expect(w.text()).not.toContain('均已落实')
    expect(w.text()).toContain('正在读取')
    complete(payload([]))
    await flushPromises()
    expect(w.text()).toContain('均已落实')
    w.unmount()
  })
  it.each([
    null,
    {period:'2026-06',total:0,pending_count:0,coverage_note:'真实说明'},
    payload([], {period:'2026-07'}),
    payload([], {pending_count:1}),
    payload([{...realPending,state:'unknown_state'}]),
    payload([{...realPending,amount:undefined}]),
  ])('未知形状或异属期必须失败且可重读恢复 %s', async(raw)=>{
    expensesApi.getRecurringGaps.mockResolvedValueOnce(raw).mockResolvedValueOnce(payload([realPending]))
    const w=render()
    await flushPromises()
    expect(w.text()).toContain('不能当作')
    expect(w.text()).not.toContain('均已落实')
    expect(w.findAll('.rg-item')).toHaveLength(0)
    expect(expensesApi.markRecurringPeriod).not.toHaveBeenCalled()
    await w.vm.refresh()
    await flushPromises()
    expect(w.text()).toContain('合成漏录水电')
    expect(w.text()).toContain('真实计划金额未知')
    expect(w.text()).not.toContain('¥0.00')
    w.unmount()
  })
  it('重读期间清空旧动作，失败不恢复已完成或旧列表', async()=>{
    let complete
    expensesApi.getRecurringGaps.mockResolvedValueOnce(payload([realPending]))
      .mockReturnValueOnce(new Promise((resolve,reject)=>{complete={resolve,reject}}))
    const w=render()
    await flushPromises()
    expect(w.text()).toContain('合成漏录水电')
    const pendingRead=w.vm.refresh()
    await nextTick()
    expect(w.text()).not.toContain('合成漏录水电')
    expect(w.text()).not.toContain('均已落实')
    expect(w.text()).not.toContain('本月不适用')
    complete.reject(new Error('真实网络断开'))
    await pendingRead;await flushPromises()
    expect(w.text()).toContain('不能当作')
    expect(w.text()).not.toContain('均已落实')
    w.unmount()
  })
  it('同属期换实际账套只显示新账真实结果，旧账响应迟到不能发布', async()=>{
    let oldResolve
    const old=new Promise(resolve=>{oldResolve=resolve})
    expensesApi.getRecurringGaps.mockReturnValueOnce(old).mockResolvedValueOnce(payload([{
      ...realPending,plan_id:18,category:'合成乙账漏录'}]))
    const w=render()
    await flushPromises()
    useAccountStore().setCurrentAccount(12)
    await flushPromises()
    expect(expensesApi.getRecurringGaps).toHaveBeenCalledTimes(2)
    expect(w.text()).toContain('合成乙账漏录')
    oldResolve(payload([realPending]));await flushPromises()
    expect(w.text()).not.toContain('合成漏录水电')
    expect(w.text()).toContain('合成乙账漏录')
    expect(expensesApi.markRecurringPeriod).not.toHaveBeenCalled()
    w.unmount()
  })
})


describe('周期费用原账与原属期的实际动作绑定',()=>{
  const linkedRow={...realPending,plan_id:23,category:'合成原账已关联',
    amount_kind:'confirmed',amount_kind_label:'已确认金额',amount:120,
    state:'expense_linked',link_source:'explicit',voucher:{id:78,name:'合成原凭证'},
    linked_by:'合成操作人',linked_at:'2026-06-15T00:00:00',cancellable:true}
  it('待人工确认时换账不发送旧撤销；新账是真实空表',async()=>{
    let accept
    confirmMock.mockReturnValueOnce(new Promise(resolve=>{accept=resolve}))
    expensesApi.getRecurringGaps.mockResolvedValueOnce(payload([linkedRow])).mockResolvedValueOnce(payload([]))
    const w=render();await flushPromises()
    const revoke=w.find('[data-testid="unlink-expense"]')
    expect(revoke.exists()).toBe(true)
    await revoke.trigger('click')
    expect(confirmMock).toHaveBeenCalledTimes(1)
    useAccountStore().setCurrentAccount(12);await flushPromises()
    accept('confirm');await flushPromises()
    expect(expensesApi.unlinkPlanPeriod).not.toHaveBeenCalled()
    expect(w.text()).toContain('均已落实')
    expect(w.text()).not.toContain('合成原账已关联')
    w.unmount()
  })
  it('实际合法撤销准确带原账原属期，等待读回而不编造旧关联',async()=>{
    confirmMock.mockResolvedValueOnce('confirm')
    const reopened = {...realPending,plan_id:linkedRow.plan_id,category:linkedRow.category,
      amount:120,amount_kind:'confirmed',amount_kind_label:'已确认金额',impact:'原跨期关联已撤销，本属期待核'}
    expensesApi.getRecurringGaps.mockResolvedValueOnce(payload([linkedRow])).mockResolvedValueOnce(payload([reopened]))
    expensesApi.unlinkPlanPeriod.mockResolvedValueOnce({already_cancelled:false})
    const w=render();await flushPromises()
    await w.find('[data-testid="unlink-expense"]').trigger('click');await flushPromises()
    expect(expensesApi.unlinkPlanPeriod).toHaveBeenCalledWith({plan_id:23,period:'2026-06',notes:''},
      expect.objectContaining({_boundAccountId:'11',_boundLedgerUid:firstBook.ledger_uid}))
    expect(w.text()).toContain('合成原账已关联')
    expect(w.text()).toContain('原跨期关联已撤销，本属期待核')
    expect(w.find('[data-testid="unlink-expense"]').exists()).toBe(false)
    expect(w.find('[data-testid="link-expense"]').exists()).toBe(true)
    w.unmount()
  })
  it('关联原计划读取迟到时切账，不在新账取费用或提交旧关联',async()=>{
    let read
    expensesApi.getRecurringPlans.mockReturnValueOnce(new Promise(resolve=>{read=resolve}))
    expensesApi.getRecurringGaps.mockResolvedValueOnce(payload([realPending])).mockResolvedValueOnce(payload([]))
    const w=render();await flushPromises()
    await w.find('[data-testid="link-expense"]').trigger('click')
    expect(expensesApi.getRecurringPlans).toHaveBeenCalledWith(
      expect.objectContaining({_boundAccountId:'11',_boundLedgerUid:firstBook.ledger_uid}))
    useAccountStore().setCurrentAccount(12);await flushPromises()
    read([{id:17,category:'水电',period_start:'2026-06',period_end:'2026-06'}]);await flushPromises()
    expect(expensesApi.getExpenses).not.toHaveBeenCalled()
    expect(expensesApi.linkPlanExpense).not.toHaveBeenCalled()
    expect(w.text()).not.toContain('合成漏录水电')
    w.unmount()
  })
})


describe('已人工审查的周期缺漏响应字段漂移防线',()=>{
  const explicit={...realPending,plan_id:23,category:'合成明确关联',amount:120,
    amount_kind:'confirmed',amount_kind_label:'已确认金额',state:'expense_linked',
    expense_id:81,link_source:'explicit',voucher:{id:78,name:'合成原凭证编号'},
    linked_by:'合成关联人',linked_at:'2026-06-15T00:00:00',cancellable:true,impact:'合成原费用明确关联'}
  // Rename one genuine field (instead of an unrelated arbitrary malformed
  // object); each variant must fail the actual component decoder safely.
  function rename(row,key) {
    const copy={...row}
    copy['qa_wrong_'+key]=copy[key]
    delete copy[key]
    return copy
  }
  const drifts=[
    ...['period','items','total','pending_count','coverage_note'].map(key =>
      ['envelope.'+key,rename(payload([realPending]),key)]),
    ...['plan_id','category','amount_kind_label','amount','state','impact'].map(key =>
      ['pending.'+key,payload([rename(realPending,key)])]),
    ...['link_source','voucher','cancellable'].map(key =>
      ['explicit.'+key,payload([rename(explicit,key)])]),
    ...['id','name'].map(key =>
      ['voucher.'+key,payload([{...explicit,voucher:rename(explicit.voucher,key)}])]),
  ]
  it.each(drifts)('真实字段改名 %s 不得被当作空计划或可操作事实',async(_field,bad)=>{
    expensesApi.getRecurringGaps.mockResolvedValueOnce(bad).mockResolvedValueOnce(payload([realPending]))
    const w=render()
    try{
      await flushPromises()
      expect(w.text()).toContain('不能当作')
      expect(w.text()).not.toContain('均已落实')
      expect(w.findAll('.rg-item')).toHaveLength(0)
      expect(w.find('[data-testid="link-expense"]').exists()).toBe(false)
      expect(w.find('[data-testid="unlink-expense"]').exists()).toBe(false)
      expect(expensesApi.markRecurringPeriod).not.toHaveBeenCalled()
      expect(expensesApi.unlinkPlanPeriod).not.toHaveBeenCalled()
      await w.vm.refresh();await flushPromises()
      expect(w.text()).toContain('合成漏录水电')
    }finally{w.unmount()}
  })
  it('实际明确关联的证据字段逐项被呈现，点击凭证使用原真实ID',async()=>{
    expensesApi.getRecurringGaps.mockResolvedValueOnce(payload([explicit]))
    const w=render()
    try{
      await flushPromises()
      for(const evidence of ['合成明确关联','已关联费用','¥120.00','合成原凭证编号',
        '合成关联人','2026-06-15','合成原费用明确关联'])expect(w.text()).toContain(evidence)
      expect(w.find('[data-testid="unlink-expense"]').exists()).toBe(true)
      await w.get('[data-testid="voucher-link"]').trigger('click')
      expect(routerPush).toHaveBeenCalledWith({path:'/finance/books',query:{tab:'journal',move_id:78}})
    }finally{w.unmount()}
  })
})
