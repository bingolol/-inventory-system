import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import { useAccountStore } from '../../src/stores/account'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn(), success: vi.fn() },
  ElMessageBox: { alert: vi.fn(), confirm: vi.fn() },
}))
vi.mock('../../src/api/bankAccounts', () => ({default:{getBankAccounts:vi.fn()}}))

vi.mock('../../src/api/finance', () => ({
  default: {
    getOpeningBalances: vi.fn(),
    getOpeningBalanceById:vi.fn(),
    createOpeningBalance: vi.fn(),
    previewOpeningCorrection: vi.fn(),
  },
}))

import { ElMessage, ElMessageBox } from 'element-plus'
import financeApi from '../../src/api/finance'
import bankAccountsApi from '../../src/api/bankAccounts'
import OpeningBalanceTab from '../../src/components/OpeningBalanceTab.vue'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

const STUBS = {
  FlowGuidance: { props: ['title'], template: '<div class="flow-guidance">{{ title }}<slot /></div>' },
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-form': {
    template: '<form><slot /></form>',
    methods: { validate: () => Promise.resolve(true), clearValidate: () => {} },
  },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-date-picker': {
    props: ['modelValue'], emits: ['update:modelValue'],
    template: '<input class="date-picker" :value="modelValue" />',
  },
  'el-input-number': {
    props: ['modelValue'], emits: ['update:modelValue'],
    template: '<input class="number-input" type="number" :value="modelValue" />',
  },
  'el-button': {
    props: ['disabled', 'loading'], emits: ['click'],
    template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
  },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-empty': { props: ['description'], template: '<div class="el-empty">{{ description }}</div>' },
  'el-dialog': {
    props: ['modelValue', 'title'],
    template: '<div v-if="modelValue" class="stub-dialog"><h3 class="dialog-title">{{ title }}</h3><slot /><slot name="footer" /></div>',
  },
  'el-alert': {
    props: ['title', 'description'],
    template: '<div class="stub-alert"><strong>{{ title }}</strong><span class="stub-alert-desc">{{ description }}</span><slot /></div>',
  },
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
}

const ROW = {
  id: 12,
  account_id:1,
  bank_allocation_evidence_status:'known',
  date: '2026-01-01',
  cash_balance: 0,
  bank_balance: '100.00',
  bank_allocation_status:'allocated',
  bank_items:[{allocation_id:1,bank_account_id:1,amount:'100.00'}],
  can_bind:false,
  accounts_receivable: 0,
  inventory_value: '300.00',
  fixed_assets_original: 0,
  accumulated_depreciation: 0,
  intangible_assets_original: 0,
  accumulated_amortization: 0,
  accounts_payable: 0,
  tax_payable: 0,
  long_term_borrowings: 0,
  paid_in_capital: '400.00',
  retained_earnings: 0,
  journal_move_id: 88,
  created_at: '2026-01-01T09:30:00',
  updated_at: '2026-01-01T09:30:00',
}

const PREVIEW_OK = {
  date: '2026-07-01',
  review:{account_id:1,ledger_uid:'a'.repeat(32),expected_current_ids:[12],
    expected_preview_fingerprint:'auto:opening-preview:'+'b'.repeat(64)},
  action: 'replace',
  can_apply: true,
  requires_confirm: true,
  balanced: true,
  has_existing: true,
  total_assets: '800.00',
  total_liabilities: '0.00',
  total_equity: '800.00',
  existing_openings: [{
    id: 12, date: '2026-01-01', bank_balance: '100.00', inventory_value: '300.00',
    total_assets: '400.00', total_liabilities: '0.00', total_equity: '400.00',
  }],
  before: {
    opening_bank_balance: '100.00', opening_inventory_value: '300.00',
    opening_total_assets: '400.00', opening_total_liabilities: '0.00',
    opening_total_equity: '400.00', bank_accounts_total: '100.00',
    inventory_quantity: '10.00', inventory_stock_value: '300.00',
    ledger_1002: '100.00', ledger_1405: '300.00',
  },
  after: {
    date: '2026-07-01', bank_balance: '200.00', inventory_value: '600.00',
    total_assets: '800.00', total_liabilities: '0.00', total_equity: '800.00',
    bank_accounts_total: '200.00', bank_pending_amount:'0.00',
    bank_items:[{bank_account_id:1,amount:'200.00'}],inventory_quantity: '20.00',
    inventory_stock_value: '600.00', ledger_1002: '200.00', ledger_1405: '600.00',
  },
  changes: {
    bank_balance: '100.00', inventory_value: '300.00', inventory_quantity: '10.00',
    inventory_stock_value: '300.00', total_assets: '400.00',
    total_liabilities: '0.00', total_equity: '400.00',
  },
  impact: null,
  impact_summary: null,
  blocked_reasons: [],
  check_failures: [],
  affected_periods: ['2026-01', '2026-02', '2026-03', '2026-04', '2026-05', '2026-06', '2026-07'],
  items: [],
}

const PREVIEW_BLOCKED = {
  ...PREVIEW_OK,
  action: 'blocked',
  can_apply: false,
  review:null,
  impact: {
    outbound_stock_moves: 1,
    inbound_or_cost_stock_moves: 0,
    business_moves: 1,
    business_move_types: [{ source_type: 'sale_invoice', label: '销售发票', count: 1 }],
    bank_transactions: 0,
    closed_periods: [],
    impact_summary: '后续出库 1 笔；已过账业务凭证 1 张（销售发票 1 张）',
  },
  impact_summary: '后续出库 1 笔；已过账业务凭证 1 张（销售发票 1 张）',
  blocked_reasons: [{
    kind: 'impact',
    code: 'OPENING_BALANCE_REBUILD_BLOCKED',
    message: '旧期初已影响后续业务，不能自动替换：后续出库 1 笔；已过账业务凭证 1 张（销售发票 1 张）',
  }],
}

async function mountTab(rows = [ROW]) {
  financeApi.getOpeningBalances.mockResolvedValue(rows)
  const pinia = createLedgerPinia()
  setActivePinia(pinia)
  const acct=useAccountStore();setTestAccounts(acct, [{id:1,ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1}]);acct.setCurrentAccount(1)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/finance/books', component: { template: '<div />' } },
    ],
  })
  await router.push('/')
  const wrapper = mount(OpeningBalanceTab, {
    global: { plugins: [pinia, router], stubs: STUBS, directives: { loading: {} } },
  })
  await flushPromises()
  return wrapper
}

async function openCorrectionDialog(wrapper) {
  await wrapper.findAll('.stub-row button').find(b => b.text() === '更正').trigger('click')
  await flushPromises()
  return wrapper.find('.stub-dialog')
}

function fillJulyCorrection(wrapper) {
  const state = wrapper.vm.$.setupState
  state.correctionForm.date = '2026-07-01'
  state.correctionForm.bank_balance = 200
  state.correctionBankItems = [{bank_account_id:1,amount:200}]
  state.correctionForm.inventory_value = 600
  state.correctionForm.paid_in_capital = 800
}

beforeEach(() => {
  vi.clearAllMocks()
  // A malformed receipt now blocks before detail GET; discard any unused one-shot response.
  financeApi.getOpeningBalanceById.mockReset()
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{id:1,account_id:1,bank_name:'已明确的合成银行',account_number:'0001'}]})
  ElMessageBox.alert.mockResolvedValue('confirm')
  ElMessageBox.confirm.mockResolvedValue('confirm')
  financeApi.createOpeningBalance.mockResolvedValue({})
  financeApi.previewOpeningCorrection.mockResolvedValue(PREVIEW_OK)
})

describe('#478 期初更正：预览、确认、阻断与审计入口', () => {
  it('更正对话框预填原记录值，预览调用后端并展示更正前后对照', async () => {
    const wrapper = await mountTab()
    const dialog = await openCorrectionDialog(wrapper)
    const state = wrapper.vm.$.setupState
    expect(dialog.find('.dialog-title').text()).toBe('期初更正')
    expect(state.correctionForm.date).toBe('2026-01-01')
    expect(state.correctionForm.bank_balance).toBe(100)
    expect(state.correctionForm.inventory_value).toBe(300)
    expect(state.correctionForm.paid_in_capital).toBe(400)

    fillJulyCorrection(wrapper)
    await flushPromises()
    await dialog.find('[data-testid="opening-correction-preview-btn"]').trigger('click')
    await flushPromises()

    expect(financeApi.previewOpeningCorrection).toHaveBeenCalledTimes(1)
    const sent = financeApi.previewOpeningCorrection.mock.calls[0][0]
    expect(sent.date).toBe('2026-07-01')
    expect(sent.bank_balance).toBe(200)
    expect(sent.inventory_value).toBe(600)
    expect(sent.paid_in_capital).toBe(800)
    expect(sent.force).toBeUndefined()

    const preview = dialog.find('[data-testid="opening-correction-preview"]')
    expect(preview.exists()).toBe(true)
    expect(preview.find('[data-testid="opening-correction-applyable"]').text()).toContain('可以更正')
    const table = preview.find('[data-testid="opening-preview-table"]').text()
    expect(table).toContain('2026-01-01')
    expect(table).toContain('2026-07-01')
    expect(table).toContain('100.00')
    expect(table).toContain('200.00')
    expect(table).toContain('300.00')
    expect(table).toContain('600.00')
    expect(table).toContain('400.00')
    expect(table).toContain('800.00')
    expect(table).toContain('+¥100.00')
    expect(preview.find('[data-testid="opening-preview-periods"]').text()).toContain('2026-01 至 2026-07')
    expect(dialog.find('[data-testid="opening-correction-confirm-btn"]').attributes('disabled')).toBeUndefined()
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('预览不可执行时展示影响范围，确认更正保持禁用且不提交', async () => {
    financeApi.previewOpeningCorrection.mockResolvedValue(PREVIEW_BLOCKED)
    const wrapper = await mountTab()
    const dialog = await openCorrectionDialog(wrapper)
    fillJulyCorrection(wrapper);await flushPromises()
    await dialog.find('[data-testid="opening-correction-preview-btn"]').trigger('click')
    await flushPromises()

    const blocked = dialog.find('[data-testid="opening-correction-blocked"]')
    expect(blocked.exists()).toBe(true)
    expect(blocked.text()).toContain('不能自动更正')
    expect(blocked.text()).toContain('后续出库 1 笔')
    expect(blocked.text()).toContain('已过账业务凭证 1 张')
    expect(blocked.text()).toContain('本次未改动库存、资金和凭证')
    expect(dialog.find('[data-testid="opening-correction-confirm-btn"]').attributes('disabled')).toBeDefined()
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('预览后修改表单会使原预览失效，确认更正重新禁用', async () => {
    const wrapper = await mountTab()
    const dialog = await openCorrectionDialog(wrapper)
    fillJulyCorrection(wrapper)
    await flushPromises()
    await dialog.find('[data-testid="opening-correction-preview-btn"]').trigger('click')
    await flushPromises()
    expect(dialog.find('[data-testid="opening-correction-confirm-btn"]').attributes('disabled')).toBeUndefined()

    wrapper.vm.$.setupState.correctionForm.bank_balance = 300
    await flushPromises()
    expect(dialog.find('[data-testid="opening-correction-preview"]').exists()).toBe(false)
    expect(dialog.find('[data-testid="opening-correction-confirm-btn"]').attributes('disabled')).toBeDefined()
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('确认更正需二次确认，确认后调用创建接口 force=true 并刷新历史', async () => {
    const wrapper = await mountTab()
    const dialog = await openCorrectionDialog(wrapper)
    fillJulyCorrection(wrapper)
    await flushPromises()
    await dialog.find('[data-testid="opening-correction-preview-btn"]').trigger('click')
    await flushPromises()
    financeApi.getOpeningBalances.mockClear()
    const actual={...ROW,id:13,date:'2026-07-01',bank_balance:'200.00',inventory_value:'600.00',
      paid_in_capital:'800.00',journal_move_id:89,bank_items:[{allocation_id:2,bank_account_id:1,amount:'200.00'}]}
    financeApi.createOpeningBalance.mockResolvedValueOnce({success:true,operation:'create',entity_type:'opening_balance',entity_id:13,data:{...actual,existing_fact_readback:false}})
    financeApi.getOpeningBalances.mockResolvedValue([actual])
    financeApi.getOpeningBalanceById.mockResolvedValueOnce(actual)

    await dialog.find('[data-testid="opening-correction-confirm-btn"]').trigger('click')
    await flushPromises()

    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
    const [confirmText, confirmTitle] = ElMessageBox.confirm.mock.calls[0]
    expect(confirmTitle).toBe('确认更正期初')
    expect(confirmText).toContain('#12')
    expect(confirmText).toContain('保留为历史')
    expect(confirmText).toContain('只生效一次')
    expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
    expect(financeApi.createOpeningBalance).toHaveBeenCalledWith(expect.objectContaining({
      date: '2026-07-01', bank_balance: 200, inventory_value: 600, paid_in_capital: 800, force: true,
      expected_current_ids:[12],expected_preview_fingerprint:PREVIEW_OK.review.expected_preview_fingerprint,
    }), expect.any(Object))
    expect(ElMessage.success).toHaveBeenCalledWith('期初更正成功')
    expect(wrapper.find('.stub-dialog').exists()).toBe(false)
    expect(financeApi.getOpeningBalances).toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each([
    ['返回目标日与请求不一致', {...PREVIEW_OK,date:'2026-08-01',after:{...PREVIEW_OK.after,date:'2026-08-01'}}],
    ['返回明细目标日与请求不一致', {...PREVIEW_OK,after:{...PREVIEW_OK.after,date:'2026-08-01'}}],
    ['同一账套返回另一个原期初版本', {...PREVIEW_OK,existing_openings:[{...PREVIEW_OK.existing_openings[0],id:99}]}],
    ['异账真实UID', {...PREVIEW_OK,review:{...PREVIEW_OK.review,ledger_uid:'d'.repeat(32)}}],
    ['缺真实指纹', {...PREVIEW_OK,review:{...PREVIEW_OK.review,expected_preview_fingerprint:null}}],
    ['期初目标金额不符', {...PREVIEW_OK,after:{...PREVIEW_OK.after,bank_balance:'201.00'}}],
  ])('%s：预览不得成为确认写单的依据',async(_why,result)=>{
    financeApi.previewOpeningCorrection.mockResolvedValue(result)
    const wrapper=await mountTab()
    try{
      const dialog=await openCorrectionDialog(wrapper)
      fillJulyCorrection(wrapper)
      await flushPromises()
      await dialog.get('[data-testid="opening-correction-preview-btn"]').trigger('click')
      await flushPromises()
      expect(financeApi.previewOpeningCorrection).toHaveBeenCalledTimes(1)
      expect(financeApi.previewOpeningCorrection.mock.calls[0][0].date).toBe('2026-07-01')
      const confirm=dialog.get('[data-testid="opening-correction-confirm-btn"]')
      expect(confirm.attributes('disabled')).toBeDefined()
      await confirm.trigger('click')
      await flushPromises()
      expect(ElMessageBox.confirm).not.toHaveBeenCalled()
      expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('确认后服务端发现活动原件已变：关闭旧预览，不自动重提也不宣称成功',async()=>{
    const wrapper=await mountTab()
    try{
      const dialog=await openCorrectionDialog(wrapper)
      fillJulyCorrection(wrapper)
      await flushPromises()
      await dialog.get('[data-testid="opening-correction-preview-btn"]').trigger('click')
      await flushPromises()
      financeApi.createOpeningBalance.mockRejectedValueOnce({response:{data:{error:{
        code:'OPENING_BALANCE_PREVIEW_STALE',message:'原期初已经变化，请重新核对'}}}})
      financeApi.getOpeningBalances.mockResolvedValue([{...ROW,id:99}])
      await dialog.get('[data-testid="opening-correction-confirm-btn"]').trigger('click')
      await flushPromises()
      expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
      expect(financeApi.createOpeningBalance.mock.calls[0][0].expected_current_ids).toEqual([12])
      expect(ElMessage.success).not.toHaveBeenCalledWith('期初更正成功')
      expect(wrapper.find('.stub-dialog').exists()).toBe(false)
      expect(wrapper.vm.$.setupState.correctionPreview).toBeNull()
    }finally{wrapper.unmount()}
  })

  it('精确同事实读回不宣称再次完成历史更正',async()=>{
    const wrapper=await mountTab()
    try{
      const dialog=await openCorrectionDialog(wrapper)
      fillJulyCorrection(wrapper)
      await flushPromises()
      await dialog.get('[data-testid="opening-correction-preview-btn"]').trigger('click')
      await flushPromises()
      const actual={...ROW,id:13,date:'2026-07-01',bank_balance:'200.00',inventory_value:'600.00',
        paid_in_capital:'800.00',journal_move_id:89,bank_items:[{allocation_id:2,bank_account_id:1,amount:'200.00'}]}
      financeApi.createOpeningBalance.mockResolvedValueOnce({success:true,operation:'create',entity_type:'opening_balance',entity_id:13,data:{...actual,existing_fact_readback:true}})
      financeApi.getOpeningBalances.mockResolvedValue([actual])
      financeApi.getOpeningBalanceById.mockResolvedValueOnce(actual)
      await dialog.get('[data-testid="opening-correction-confirm-btn"]').trigger('click')
      await flushPromises()
      expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
      expect(financeApi.getOpeningBalanceById).toHaveBeenCalledWith(13,expect.any(Object))
      expect(ElMessage.success).toHaveBeenCalledWith('已核对现有同事实期初，未重复登记')
      expect(ElMessage.success).not.toHaveBeenCalledWith('期初更正成功')
    }finally{wrapper.unmount()}
  })

  const createdRow={...ROW,id:13,account_id:1,date:'2026-07-01',bank_balance:'200.00',
    inventory_value:'600.00',paid_in_capital:'800.00',journal_move_id:89,
    bank_allocation_evidence_status:'known',bank_items:[{allocation_id:2,bank_account_id:1,amount:'200.00'}]}
  const creationReply={success:true,operation:'create',entity_type:'opening_balance',entity_id:13,
    summary:'期初余额创建成功',ai_hint:'已创建',changes:{},
    data:{...createdRow,existing_fact_readback:false}}
  it.each([
    ['读回中其他金额变更',creationReply,{...createdRow,accounts_receivable:1},{...createdRow,accounts_receivable:1}],
    ['两份读回同一错误券',creationReply,{...createdRow,journal_move_id:90},{...createdRow,journal_move_id:90}],
    ['两份读回同一异账记录',creationReply,{...createdRow,account_id:2},{...createdRow,account_id:2}],
    ['回执身份错误',{...creationReply,entity_type:'sale_order'},createdRow,createdRow],
    ['回执缺真实行',{entity_id:13},createdRow,createdRow],
  ])('期初登记证据%s：不能显示已更正',async(_name,reply,list,detail)=>{
    const wrapper=await mountTab()
    try{
      const dialog=await openCorrectionDialog(wrapper)
      fillJulyCorrection(wrapper);await flushPromises()
      await dialog.get('[data-testid="opening-correction-preview-btn"]').trigger('click');await flushPromises()
      financeApi.createOpeningBalance.mockResolvedValueOnce(reply)
      financeApi.getOpeningBalances.mockResolvedValue([list])
      financeApi.getOpeningBalanceById.mockResolvedValueOnce(detail)
      await dialog.get('[data-testid="opening-correction-confirm-btn"]').trigger('click');await flushPromises()
      expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
      expect(wrapper.vm.$.setupState.openingNeedsReview).toBe(true)
      expect(ElMessage.success).not.toHaveBeenCalledWith('期初更正成功')
    }finally{wrapper.unmount()}
  })
  it('错误预览金额与目标资产合计不符，不得提供确认操作',async()=>{
    financeApi.previewOpeningCorrection.mockResolvedValue({...PREVIEW_OK,after:{...PREVIEW_OK.after,total_assets:'900.00'}})
    const wrapper=await mountTab()
    try{
      const dialog=await openCorrectionDialog(wrapper)
      fillJulyCorrection(wrapper);await flushPromises()
      await dialog.get('[data-testid="opening-correction-preview-btn"]').trigger('click');await flushPromises()
      expect(financeApi.previewOpeningCorrection).toHaveBeenCalledTimes(1)
      expect(dialog.get('[data-testid="opening-correction-confirm-btn"]').attributes('disabled')).toBeDefined()
      expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
  it('期初登记证据普通新建回执data.id不符不得报保存成功',async()=>{
    const wrapper=await mountTab([])
    try{
      const state=wrapper.vm.$.setupState
      state.form.bank_balance=200;state.form.paid_in_capital=200;state.form.date='2026-07-01'
      state.formBankItems=[{bank_account_id:1,amount:200}];await flushPromises()
      const row={...createdRow,inventory_value:0,paid_in_capital:200}
      financeApi.createOpeningBalance.mockResolvedValueOnce({...creationReply,data:{...row,id:99,existing_fact_readback:false}})
      financeApi.getOpeningBalances.mockResolvedValue([row])
      financeApi.getOpeningBalanceById.mockResolvedValueOnce(row)
      await wrapper.findAll('button').find(b=>b.text()==='保存期初').trigger('click');await flushPromises()
      expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
      expect(wrapper.vm.$.setupState.openingNeedsReview).toBe(true)
      expect(ElMessage.success).not.toHaveBeenCalledWith('保存成功')
    }finally{wrapper.unmount()}
  })

  it('普通新建完整原回执及历史/明细逐项一致，真实负未分配利润亦保存成功',async()=>{
    const wrapper=await mountTab([])
    try{
      const state=wrapper.vm.$.setupState
      state.form.bank_balance=200;state.form.paid_in_capital=210;state.form.retained_earnings=-10
      state.form.date='2026-07-01';state.formBankItems=[{bank_account_id:1,amount:200}];await flushPromises()
      const row={...createdRow,inventory_value:0,paid_in_capital:210,retained_earnings:-10}
      financeApi.createOpeningBalance.mockResolvedValueOnce({...creationReply,data:{...row,existing_fact_readback:false}})
      financeApi.getOpeningBalances.mockResolvedValue([row]);financeApi.getOpeningBalanceById.mockResolvedValueOnce(row)
      await wrapper.findAll('button').find(b=>b.text()==='保存期初').trigger('click');await flushPromises()
      expect(financeApi.createOpeningBalance).toHaveBeenCalledWith(expect.objectContaining({
        force:false,retained_earnings:-10,date:'2026-07-01'}),expect.objectContaining({_boundAccountId:'1',_boundLedgerUid:'a'.repeat(32)}))
      expect(financeApi.getOpeningBalanceById).toHaveBeenCalledWith(13,expect.objectContaining({_boundAccountId:'1'}))
      expect(wrapper.vm.$.setupState.openingNeedsReview).toBe(false)
      expect(ElMessage.success).toHaveBeenCalledWith('保存成功')
    }finally{wrapper.unmount()}
  })

  it('二次确认取消时不调用创建接口', async () => {
    ElMessageBox.confirm.mockRejectedValue('cancel')
    const wrapper = await mountTab()
    const dialog = await openCorrectionDialog(wrapper)
    fillJulyCorrection(wrapper)
    await flushPromises()
    await dialog.find('[data-testid="opening-correction-preview-btn"]').trigger('click')
    await flushPromises()
    await dialog.find('[data-testid="opening-correction-confirm-btn"]').trigger('click')
    await flushPromises()

    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    expect(wrapper.find('.stub-dialog').exists()).toBe(true)
    wrapper.unmount()
  })

  it('保存期初遇旧期初已影响后续业务时提示影响范围并指向更正入口', async () => {
    const wrapper = await mountTab()
    financeApi.createOpeningBalance.mockRejectedValueOnce({
      response: {
        data: {
          error: {
            code: 'OPENING_BALANCE_REBUILD_BLOCKED',
            message: '旧期初 #12（2026-01-01）已影响后续业务，不能自动替换：后续出库 1 笔；已过账业务凭证 1 张（销售发票 1 张）。本次未改动库存、资金和凭证；请先处理相关业务或走期初更正流程',
          },
        },
      },
    })
    const state = wrapper.vm.$.setupState
    state.form.bank_balance = 200
    state.formBankItems = [{bank_account_id:1,amount:200}]
    state.form.paid_in_capital = 200
    state.form.date = '2026-07-01'
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '保存期初').trigger('click')
    await flushPromises()

    expect(ElMessageBox.alert).toHaveBeenCalledTimes(1)
    const [message, title] = ElMessageBox.alert.mock.calls[0]
    expect(title).toBe('旧期初已影响后续业务，不能自动替换')
    expect(message).toContain('后续出库 1 笔')
    expect(message).toContain('已过账业务凭证 1 张')
    expect(message).toContain('更正')
    expect(financeApi.createOpeningBalance).toHaveBeenCalledWith(expect.objectContaining({ force: false }), expect.any(Object))
    expect(financeApi.createOpeningBalance.mock.calls.some(c => c[0]?.force === true)).toBe(false)
    wrapper.unmount()
  })
})
