import { beforeEach, describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { fixtureLedger } from './ledgerScopeFixture'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'
import advancesApi from '../../src/api/personalAdvances'

vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(async () => ({ items: [], total: 0 })),
    getPersonalAdvanceTotals: vi.fn(async () => ({
      total_amount: 0, paid_amount: 0, remaining_amount: 0,
      pending_repayment_amount: 0, remaining_after_pending: 0,
    })),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    reversePersonalAdvanceRepayment: vi.fn(),
    getUnallocatedRepayments: vi.fn(async () => []),
    createUnallocatedRepayment: vi.fn(),
    reverseUnallocatedRepayment: vi.fn(),
  },
}))

import PersonalAdvances from '../../src/views/PersonalAdvances.vue'

const stubs = {
  StatCards: { props: ['items'], template: '<div data-testid="totals-cards"><span v-for="item in items" :key="item.label">{{item.label}}:{{item.value}}</span></div>' },
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div><span>{{ label }}</span><slot /></div>' },
  ActionColumn: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': {
    props: ['modelValue'],
    emits: ['update:modelValue', 'change'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value); $emit(\'change\', $event.target.value)"><slot /></select>',
  },
  'el-option': { props: ['label', 'value'], template: '<option :value="value">{{ label }}</option>' },
  'el-input': { template: '<input />' },
  'el-button': { template: '<button><slot /></button>' },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-drawer': { template: '<div><slot /></div>' },
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true,
}


const totalsA = { total_amount: '1234.00', paid_amount: '200.00', remaining_amount: '1034.00', pending_repayment_amount: '75.00', remaining_after_pending: '959.00' }
const totalsB = { total_amount: '24.00', paid_amount: '0.00', remaining_amount: '24.00', pending_repayment_amount: '0.00', remaining_after_pending: '24.00' }
const rowA = { id: 91, account_id: 11, advance_id: null, amount: '75.00', repayment_date: '2026-06-12T00:00:00',
  bank_account_id: 8, bank_transaction_id: 19, description: '甲账真实偿还', allocation_status: 'pending',
  is_reversed: false, reversed_at: null, created_at: '2026-06-12T00:00:00', warnings: [] }
const deferred = () => { let resolve, reject; const promise = new Promise((ok, fail) => { resolve = ok; reject = fail }); return { promise, resolve, reject } }
function page() {
  const { pinia, store } = fixtureLedger()
  const wrapper = mount(PersonalAdvances, { global: { plugins: [pinia], stubs, directives: { loading: {} } } })
  return { wrapper, store }
}
const setup = wrapper => wrapper.vm.$.setupState
const metric = wrapper => wrapper.get('[data-testid="totals-cards"]').text()
beforeEach(() => {
  localStorage.clear(); vi.resetAllMocks()
  advancesApi.getPersonalAdvances.mockResolvedValue({ items: [], total: 0 })
  advancesApi.getPersonalAdvanceTotals.mockResolvedValue(totalsA)
  advancesApi.getUnallocatedRepayments.mockResolvedValue([rowA])
})
describe('个人垫付汇总与待分配原件取数', () => {
  it('首屏请求进行中不将未知资金显示为零', async () => {
    const old = deferred()
    advancesApi.getPersonalAdvanceTotals.mockReturnValueOnce(old.promise)
    const { wrapper } = page(); await flushPromises()
    expect(metric(wrapper)).toContain('取数中')
    expect(metric(wrapper)).not.toContain('总垫付:0.00')
    old.resolve(totalsA); await flushPromises()
    expect(metric(wrapper)).toContain('1,234.00')
    wrapper.unmount()
  })
  it('之前成功后再次失败不能呈旧账余额或假空待分配；重试恢复真实值', async () => {
    const { wrapper } = page(); await flushPromises()
    expect(metric(wrapper)).toContain('1,234.00')
    expect(wrapper.text()).toContain('甲账真实偿还')
    advancesApi.getPersonalAdvanceTotals.mockRejectedValueOnce(new Error('502'))
    advancesApi.getUnallocatedRepayments.mockRejectedValueOnce(new Error('503'))
    await setup(wrapper).loadList(); await flushPromises()
    expect(metric(wrapper)).not.toContain('1,234.00')
    expect(metric(wrapper)).toContain('取数失败')
    expect(wrapper.text()).not.toContain('甲账真实偿还')
    expect(wrapper.text()).toContain('待分配偿还读取失败')
    advancesApi.getPersonalAdvanceTotals.mockResolvedValueOnce(totalsB)
    advancesApi.getUnallocatedRepayments.mockResolvedValueOnce([])
    await setup(wrapper).loadList(); await flushPromises()
    expect(metric(wrapper)).toContain('24.00')
    expect(wrapper.text()).not.toContain('待分配偿还读取失败')
    wrapper.unmount()
  })
  it('切账后旧甲账总额、待分配原件不得发布', async () => {
    const oldTotals = deferred(), oldRows = deferred()
    advancesApi.getPersonalAdvanceTotals.mockReturnValueOnce(oldTotals.promise).mockResolvedValue(totalsB)
    advancesApi.getUnallocatedRepayments.mockReturnValueOnce(oldRows.promise).mockResolvedValue([])
    const { wrapper, store } = page(); await flushPromises()
    store.setCurrentAccount(22); await flushPromises()
    oldTotals.resolve(totalsA); oldRows.resolve([rowA]); await flushPromises()
    expect(metric(wrapper)).toContain('24.00')
    expect(metric(wrapper)).not.toContain('1,234.00')
    expect(wrapper.text()).not.toContain('甲账真实偿还')
    wrapper.unmount()
  })
  it('同账新一代合法零、空清单不能被旧失败或旧非零待分配覆盖', async () => {
    const old = deferred()
    advancesApi.getUnallocatedRepayments.mockReturnValueOnce(old.promise).mockResolvedValue([])
    const { wrapper } = page(); await flushPromises()
    advancesApi.getPersonalAdvanceTotals.mockResolvedValueOnce({ total_amount: 0, paid_amount: 0,
      remaining_amount: 0, pending_repayment_amount: 0, remaining_after_pending: 0 })
    await setup(wrapper).loadList(); await flushPromises()
    expect(metric(wrapper)).toContain('总垫付:0.00')
    old.resolve([rowA]); await flushPromises()
    expect(wrapper.text()).not.toContain('甲账真实偿还')
    expect(wrapper.text()).not.toContain('待分配偿还读取失败')
    wrapper.unmount()
  })
  it('响应缺金额字段或待分配不是数组，必须失败而非伪造空与零', async () => {
    const { wrapper } = page(); await flushPromises()
    const broken = { ...totalsA }; delete broken.pending_repayment_amount
    advancesApi.getPersonalAdvanceTotals.mockResolvedValueOnce(broken)
    advancesApi.getUnallocatedRepayments.mockResolvedValueOnce(null)
    await setup(wrapper).loadList(); await flushPromises()
    expect(metric(wrapper)).toContain('取数失败')
    expect(metric(wrapper)).not.toContain('1,234.00')
    expect(wrapper.text()).toContain('待分配偿还读取失败')
    expect(wrapper.text()).not.toContain('甲账真实偿还')
    wrapper.unmount()
  })

})

describe('具名垫付完整事实与原件范围', () => {
  it('汇总确认五项真实数值，非数字或null不能冒充已核实余额', async () => {
    const {wrapper}=page()
    try {
      await flushPromises()
      expect(metric(wrapper)).toContain('1,234.00')
      for (const value of [true, null, {}, '']) {
        advancesApi.getPersonalAdvanceTotals.mockResolvedValueOnce({...totalsA,paid_amount:value})
        await setup(wrapper).loadList(); await flushPromises()
        expect(setup(wrapper).totalsResource.status.value).toBe('error')
        expect(metric(wrapper)).not.toContain('1,234.00')
      }
    } finally { wrapper.unmount() }
  })
  const invalidRows=[
    ['错账',{...rowA,account_id:22}],
    ['缺金额',Object.fromEntries(Object.entries(rowA).filter(([key])=>key!=='amount'))],
    ['缺银行原件',{...rowA,bank_transaction_id:null}],
    ['缺日期',Object.fromEntries(Object.entries(rowA).filter(([key])=>key!=='repayment_date'))],
    ['缺警告数组',Object.fromEntries(Object.entries(rowA).filter(([key])=>key!=='warnings'))],
    ['已冲红',{...rowA,is_reversed:true}],
    ['已分完',{...rowA,allocation_status:'allocated'}],
  ]
  it.each(invalidRows)('待分配行%s不以已核实数据发布', async (_name,row)=>{
    advancesApi.getUnallocatedRepayments.mockResolvedValueOnce([row])
    const {wrapper}=page()
    try{
      await flushPromises()
      const state=setup(wrapper)
      expect(state.unallocatedResource.status.value).toBe('error')
      expect(state.unallocated).toEqual([])
      expect(wrapper.text()).toContain('待分配偿还读取失败')
    }finally{wrapper.unmount()}
  })
  it('切账后旧待分配行的迟到确认不发出红冲', async()=>{
    const {wrapper,store}=page()
    try{
      await flushPromises()
      const old=setup(wrapper).unallocated[0]
      advancesApi.reverseUnallocatedRepayment.mockResolvedValueOnce({success:true})
      advancesApi.getUnallocatedRepayments.mockResolvedValue([])
      advancesApi.getPersonalAdvanceTotals.mockResolvedValue(totalsB)
      store.setCurrentAccount(22);await flushPromises()
      await setup(wrapper).handleReverseUnallocated(old)
      expect(advancesApi.reverseUnallocatedRepayment).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('同账刷新发现待分配行已消失，迟到旧确认不发出红冲',async()=>{
    const {wrapper}=page()
    try{
      await flushPromises()
      const state=setup(wrapper),old=state.unallocated[0]
      advancesApi.getUnallocatedRepayments.mockResolvedValueOnce([])
      await state.loadList();await flushPromises()
      await state.handleReverseUnallocated(old)
      expect(advancesApi.reverseUnallocatedRepayment).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('当前真实待分配行才可红冲，保持同账唯一原件', async()=>{
    const {wrapper}=page()
    try{
      await flushPromises()
      const state=setup(wrapper)
      expect(state.unallocated[0].id).toBe(rowA.id)
      advancesApi.reverseUnallocatedRepayment.mockResolvedValueOnce({success:true})
      await state.handleReverseUnallocated(state.unallocated[0])
      expect(advancesApi.reverseUnallocatedRepayment).toHaveBeenCalledTimes(1)
      expect(advancesApi.reverseUnallocatedRepayment.mock.calls[0][0]).toBe(rowA.id)
      expect(advancesApi.reverseUnallocatedRepayment.mock.calls[0][1]).toEqual(expect.objectContaining({
        _boundAccountId:'11',_boundLedgerUid:'a'.repeat(32)
      }))
    }finally{wrapper.unmount()}
  })
})
