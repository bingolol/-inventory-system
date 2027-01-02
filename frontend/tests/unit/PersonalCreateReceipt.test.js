/**
 * #368 全站收敛：读取失败不得渲染成「暂无数据」。
 *
 * 这批页面原先都是 `catch → 空数组/null` 加一个空态文案，读取失败时用户看到的是
 * 「暂无记录 / 暂无数据，请先设置期初余额」——把「没读到」说成了「确实没有」。
 *
 * 判据用两条互补的断言，避免被模板桩的渲染时序干扰：
 * 1. 资源的 status 必须是 error（状态机层面：失败没有被吞成成功）；
 * 2. 页面文本不得出现空态文案（渲染层面：用户看不到「暂无」）。
 * 空态只在「成功且确实为空」时才允许出现，同样用这两条反证。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { watch } from 'vue'
import {fixtureLedger} from './ledgerScopeFixture'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(),
    getPersonalAdvanceTotals: vi.fn(),
    getUnallocatedRepayments: vi.fn(),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
  },
}))
vi.mock('../../src/api/finance', () => ({
  default: {
    getOpeningBalances: vi.fn(),
    getBalanceSheet: vi.fn(),
    getIncomeStatement: vi.fn(),
    getFinancialSummary: vi.fn(),
    getCashFlowStatement: vi.fn(),
    getCashFlowTransactions: vi.fn(),
  },
}))
vi.mock('../../src/api/fixedAssets', () => ({
  default: { getFixedAssets: vi.fn(), createFixedAsset: vi.fn(), updateFixedAsset: vi.fn() },
}))
vi.mock('../../src/api/personal', () => ({
  default: {
    getPersonalTransactions: vi.fn(),
    createPersonalTransaction: vi.fn(), updatePersonalTransaction: vi.fn(),
    getPersonalSummary: vi.fn(),
    getPersonalCategorySummary: vi.fn(),
    getPersonalMonthlySummary: vi.fn(),
  },
}))
vi.mock('../../src/api/qualification', () => ({
  default: { listQualificationFacts: vi.fn(), resolveQualification: vi.fn() },
}))
vi.mock('../../src/api/expenses', () => ({
  default: { getExpenses: vi.fn(), getRecurringPlans: vi.fn(), getRecurringGaps: vi.fn() },
}))
vi.mock('../../src/api/intake', () => ({
  default: { listIntakes: vi.fn() },
  INTAKE_CHANGED_EVENT: 'intake-changed',
}))
vi.mock('../../src/api/projects', () => ({
  default: { getProjects: vi.fn(), getCollectableAdvances: vi.fn() },
}))
vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() },
}))
vi.mock('../../src/api/bankReconcile', () => ({
  default: { getReconciliation: vi.fn() },
}))
vi.mock('../../src/api/receipts', () => ({ default: { getReceipts: vi.fn() } }))
vi.mock('../../src/api/payments', () => ({ default: { getPayments: vi.fn() } }))
vi.mock('../../src/api/orders', () => ({ default: { getSales: vi.fn(), getPurchases: vi.fn() } }))
vi.mock('../../src/api/partners', () => ({ default: { getCustomers: vi.fn() } }))
// 图表在 happy-dom 里没有 canvas：不 mock 会在渲染期抛 getContext
vi.mock('vue-echarts', () => ({ default: { name: 'VChart', template: '<div class="chart-stub" />' } }))
vi.mock('echarts/core', () => ({ use: vi.fn() }))
vi.mock('echarts/charts', () => ({ BarChart: {}, LineChart: {} }))
vi.mock('echarts/components', () => ({
  GridComponent: {}, TooltipComponent: {}, LegendComponent: {},
}))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))

import PersonalAdvances from '../../src/views/PersonalAdvances.vue'
import Personal from '../../src/views/Personal.vue'
import FixedAssetsTab from '../../src/components/FixedAssetsTab.vue'
import OpeningBalanceTab from '../../src/components/OpeningBalanceTab.vue'
import BalanceSheet from '../../src/components/BalanceSheet.vue'
import IncomeStatement from '../../src/components/IncomeStatement.vue'
import FinancialSummary from '../../src/components/FinancialSummary.vue'
import CashFlow from '../../src/views/CashFlow.vue'
import advancesApi from '../../src/api/personalAdvances'
import financeApi from '../../src/api/finance'
import fixedAssetsApi from '../../src/api/fixedAssets'
import personalApi from '../../src/api/personal'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const stubs = {
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  StatCards: true,
  ActionColumn: true,
  AccountingTip: true,
  ReportFieldDrill: true,
  ImageUpload: true,
  DraftAttachmentPicker: true,
  RecordAttachmentButton: true,
  Plus: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-row': { template: '<div><slot /></div>' },
  'el-col': { template: '<div><slot /></div>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-pagination': true,
  'el-image': true,
  'el-upload': { template: '<div><slot /></div>' },
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio': { template: '<label><slot /></label>' },
  'el-radio-button': { template: '<label><slot /></label>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': true,
  'el-input-number': true,
  'el-date-picker': true,
  'el-button': { template: '<button><slot /></button>' },
  // 项目现成的表格桩：无数据时才渲染 #empty，有数据时逐行提供 row 作用域
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-empty': {
    props: ['description'],
    // 透传 attrs：data-testid 挂在 el-empty 上，桩丢掉它会让断言误判
    inheritAttrs: false,
    template: '<div class="el-empty" v-bind="$attrs">{{ description }}</div>',
  },
  'el-alert': {
    props: ['title'],
    inheritAttrs: false,
    template: '<div class="el-alert" v-bind="$attrs"><slot name="title" />{{ title }}<slot /></div>',
  },
  'el-tag': { template: '<span><slot /></span>' },
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
  'el-switch': true,
  'el-dropdown': { template: '<div><slot /></div>' },
  'el-dropdown-menu': { template: '<div><slot /></div>' },
  'el-dropdown-item': { template: '<div><slot /></div>' },
  vChart: { template: '<div />' },
}

async function mountPage(component, route = '/') {
  const pinia = createPinia()
  localStorage.clear();fixtureLedger(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push(route)
  const wrapper = mount(component, {
    global: { plugins: [pinia, router], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

/** 取组件里的取数资源状态（各页面命名不同，逐个列出） */
function statusOf(wrapper, name) {
  return wrapper.vm.$.setupState[name]?.status?.value
}

const FAILURE = new Error('500 Internal Server Error')

beforeEach(() => {
  vi.clearAllMocks()
  advancesApi.getPersonalAdvanceTotals.mockResolvedValue({
    total_amount: 0, paid_amount: 0, remaining_amount: 0,
    pending_repayment_amount: 0, remaining_after_pending: 0,
  })
  advancesApi.getUnallocatedRepayments.mockResolvedValue([])
  // 个人页的图表 computed 会对返回值直接 .map：形状必须是数组，给 {} 会在渲染期抛
  // 「data.map is not a function」，把整个测试文件带成未处理异常
  personalApi.getPersonalSummary.mockResolvedValue({})
  personalApi.getPersonalCategorySummary.mockResolvedValue([])
  personalApi.getPersonalMonthlySummary.mockResolvedValue([])
})


import { useAccountStore } from '../../src/stores/account'
import uploadApi from '../../src/api/upload'
vi.mock('../../src/api/upload',()=>({default:{bindImage:vi.fn(),listImages:vi.fn(),fetchImage:vi.fn()}}))
vi.mock('../../src/api/common',()=>{
  const getEnums=vi.fn(async()=>({values:{},labels:{}}))
  return {default:{getEnums},getEnums}
})

const personalPayload={type:'expense',amount:'88.00',category:'餐饮',description:'合成个人消费',date:'2026-06-15'}
const personalReceipt={id:7,account_id:11,type:'expense',amount:'88.00',category:'餐饮',
  description:'合成个人消费',date:'2026-06-15T00:00:00',created_at:'2026-06-15T00:00:00',image_url:''}
const descriptor={id:'personal-draft-1',filename:'私人原图.png',mime_type:'image/png',image_url:'/api/attachments/images/personal-draft-1'}
async function mountPersonalReceipt(){
  personalApi.getPersonalTransactions.mockResolvedValue({items:[],total:0})
  uploadApi.bindImage.mockResolvedValue(descriptor)
  uploadApi.listImages.mockResolvedValue({items:[descriptor]})
  const wrapper=await mountPage(Personal,'/personal')
  const state=wrapper.vm.$.setupState
  const scope=state.attachmentScope.capture()
  state.personalDraftAttachment={id:descriptor.id,businessType:'personal',scopeKey:scope.key}
  return {wrapper,state,scope,create:()=>state.createPersonalWithAttachment(personalPayload,scope.api)}
}
describe('具名个人流水创建真实附件回执',()=>{
  it('真实原件和当前账号匹配才使用POST的正ID绑定私人草稿',async()=>{
    const {wrapper,create,scope}=await mountPersonalReceipt()
    try{
      personalApi.createPersonalTransaction.mockResolvedValueOnce(personalReceipt)
      await create()
      expect(uploadApi.bindImage).toHaveBeenCalledTimes(1)
      expect(uploadApi.bindImage).toHaveBeenCalledWith(descriptor.id,{business_type:'personal',record_id:7},scope.api)
    }finally{wrapper.unmount()}
  })
  it.each([
    ['异账回执',{...personalReceipt,account_id:22}],
    ['错金额原件',{...personalReceipt,amount:'89.00'}],
    ['错所属日期',{...personalReceipt,date:'2026-06-16T00:00:00'}],
    ['错分类',{...personalReceipt,category:'交通'}],
  ])('%s不得绑到原件',async(_name,receipt)=>{
    const {wrapper,create}=await mountPersonalReceipt()
    try{
      personalApi.createPersonalTransaction.mockResolvedValueOnce(receipt)
      await create()
      expect(uploadApi.bindImage).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('同账迟到的旧次回执只绑旧草稿，不清除另一笔新草稿',async()=>{
    const {wrapper,state,scope,create}=await mountPersonalReceipt()
    try{
      let resolve
      personalApi.createPersonalTransaction.mockReturnValueOnce(new Promise(r=>{resolve=r}))
      const pending=create()
      const next={id:'new-personal-draft',businessType:'personal',scopeKey:scope.key}
      state.personalDraftAttachment=next
      resolve(personalReceipt)
      await pending
      expect(uploadApi.bindImage).toHaveBeenCalledTimes(1)
      expect(uploadApi.bindImage.mock.calls[0][0]).toBe(descriptor.id)
      expect(state.personalDraftAttachment).toEqual(next)
    }finally{wrapper.unmount()}
  })
  it('列表真实成功发布与await继续之间切账，原次不会访问空分页或覆盖新账',async()=>{
    const {wrapper,state}=await mountPersonalReceipt()
    let switched=false
    const stop=watch(()=>state.listResource.status.value, status=>{
      if(status==='success'&&!switched){switched=true;useAccountStore().setCurrentAccount(22)}
    },{flush:'sync'})
    try{
      personalApi.getPersonalTransactions.mockResolvedValueOnce({items:[],total:99}).mockResolvedValue({items:[],total:2})
      await state.loadData()
      await flushPromises()
      expect(switched).toBe(true)
      expect(state.pagination.total.value).toBe(2)
    }finally{stop();await flushPromises();wrapper.unmount()}
  })
  it('旧账创建响应迟到且切账，绝不跨账关联',async()=>{
    const {wrapper,create}=await mountPersonalReceipt()
    try{
      let resolve
      personalApi.createPersonalTransaction.mockReturnValueOnce(new Promise(r=>{resolve=r}))
      const pending=create()
      useAccountStore().setCurrentAccount(22)
      await flushPromises()
      resolve(personalReceipt)
      await pending
      await flushPromises()
      expect(uploadApi.bindImage).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
})
