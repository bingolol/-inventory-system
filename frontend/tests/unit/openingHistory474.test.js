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
    createOpeningBalance: vi.fn(),
    previewOpeningCorrection: vi.fn(),
  },
}))

import { ElMessageBox } from 'element-plus'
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
    template: '<div class="stub-alert"><strong>{{ title }}</strong><span>{{ description }}</span><slot /></div>',
  },
  'el-popconfirm': { template: '<div><slot name="reference" /></div>' },
}

const ROW = {
  id: 12,
  date: '2026-01-01',
  cash_balance: 0,
  bank_balance: '100.00',
  accounts_receivable: 0,
  inventory_value: 0,
  fixed_assets_original: 0,
  accumulated_depreciation: 0,
  intangible_assets_original: 0,
  accumulated_amortization: 0,
  accounts_payable: 0,
  tax_payable: 0,
  long_term_borrowings: 0,
  paid_in_capital: '100.00',
  retained_earnings: 0,
  journal_move_id: 88,
  created_at: '2026-01-01T09:30:00',
  updated_at: '2026-01-01T09:30:00',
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

function rowButtons(wrapper) {
  return wrapper.findAll('.stub-row button')
}

beforeEach(() => {
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({items:[{id:1,account_id:1,bank_name:'已明确的合成银行',account_number:'0001'}]})
  ElMessageBox.alert.mockResolvedValue('confirm')
})

describe('#474 期初历史只读与可追溯更正入口', () => {
  it('历史记录只提供查看和更正，不再出现无法完成的编辑/删除操作', async () => {
    const wrapper = await mountTab()
    const labels = rowButtons(wrapper).map(b => b.text())
    expect(labels).toContain('查看')
    expect(labels).toContain('更正')
    expect(labels).not.toContain('编辑')
    expect(labels).not.toContain('删除')
    expect(wrapper.text()).not.toContain('删除这条期初')
    wrapper.unmount()
  })

  it('查看：只读展示期初记录与原凭证链接', async () => {
    const wrapper = await mountTab()
    await rowButtons(wrapper).find(b => b.text() === '查看').trigger('click')
    const dialog = wrapper.find('.stub-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('#12')
    expect(dialog.text()).toContain('2026-01-01')
    expect(dialog.text()).toContain('100.00')
    expect(dialog.text()).toContain('期初记录只读')
    const link = dialog.find('[data-testid="opening-original-voucher"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toContain('#88')
    expect(link.attributes('href')).toContain('/finance/books?tab=journal&move_id=88')
    wrapper.unmount()
  })

  it('更正入口：只读说明 + 原记录与原凭证可追溯，更正须先预览再确认', async () => {
    const wrapper = await mountTab()
    await rowButtons(wrapper).find(b => b.text() === '更正').trigger('click')
    const dialog = wrapper.find('.stub-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('期初更正')
    expect(dialog.text()).toContain('不能直接编辑、删除或重建')
    expect(dialog.text()).toContain('保留原记录和原凭证')
    expect(dialog.text()).toContain('#12')
    expect(dialog.find('[data-testid="opening-original-voucher"]').exists()).toBe(true)
    expect(dialog.text()).toContain('办理更正时请引用记录编号')
    const labels = dialog.findAll('button').map(b => b.text())
    expect(labels).toContain('预览更正影响')
    expect(labels).toContain('确认更正')
    expect(labels).not.toContain('确认重建')
    const confirmBtn = dialog.find('[data-testid="opening-correction-confirm-btn"]')
    expect(confirmBtn.attributes('disabled')).toBeDefined()
    expect(financeApi.createOpeningBalance).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('没有原凭证的历史记录明确标未找到，不发假链接', async () => {
    const wrapper = await mountTab([{ ...ROW, journal_move_id: null }])
    await rowButtons(wrapper).find(b => b.text() === '查看').trigger('click')
    const dialog = wrapper.find('.stub-dialog')
    expect(dialog.find('[data-testid="opening-original-voucher"]').exists()).toBe(false)
    expect(dialog.find('[data-testid="opening-original-voucher-missing"]').text()).toContain('未找到对应凭证')
    wrapper.unmount()
  })

  it('已有期初时保存不弹重建确认、不发 force=true，只指向更正入口', async () => {
    const wrapper = await mountTab()
    financeApi.createOpeningBalance.mockRejectedValueOnce({
      response: { data: { error: { code: 'OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED', message: '遮蔽原期初' } } },
    })
    const state = wrapper.vm.$.setupState
    state.form.bank_balance = 200
    state.formBankItems = [{bank_account_id:1,amount:200}]
    state.form.paid_in_capital = 200
    state.form.date = '2026-01-02'
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '保存期初').trigger('click')
    await flushPromises()

    expect(financeApi.createOpeningBalance).toHaveBeenCalledTimes(1)
    expect(financeApi.createOpeningBalance).toHaveBeenCalledWith(expect.objectContaining({ force: false }), expect.any(Object))
    expect(financeApi.createOpeningBalance.mock.calls.some(c => c[0]?.force === true)).toBe(false)
    expect(ElMessageBox.confirm).not.toHaveBeenCalled()
    expect(ElMessageBox.alert).toHaveBeenCalledTimes(1)
    const [message, title] = ElMessageBox.alert.mock.calls[0]
    expect(title).toBe('期初不能直接重建')
    expect(message).toContain('不直接重建')
    expect(message).toContain('更正')
    wrapper.unmount()
  })
})
