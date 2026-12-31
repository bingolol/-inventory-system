import { createLedgerPinia } from '../support/ledger-pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import IntakeBusiness from '../../src/components/IntakeBusiness.vue'
import { useEnumsStore } from '../../src/stores/enums'

vi.mock('../../src/api/intake', () => ({
  default: {
    getBusiness: vi.fn(),
    saveBusinessFacts: vi.fn(),
    previewBusiness: vi.fn(),
    executeBusiness: vi.fn(),
  },
}))
vi.mock('../../src/api/partners', () => ({ default: { getSuppliers: vi.fn(), getCustomers: vi.fn() } }))
vi.mock('../../src/api/products', () => ({ default: { getProducts: vi.fn() } }))
vi.mock('../../src/api/bankAccounts', () => ({ default: { getBankAccounts: vi.fn() } }))
vi.mock('../../src/api/common', () => ({ default: { getEnums: vi.fn() } }))
vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn(), success: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))

import intakeApi from '../../src/api/intake'
import partnersApi from '../../src/api/partners'
import productsApi from '../../src/api/products'
import bankAccountsApi from '../../src/api/bankAccounts'
import { ElMessage, ElMessageBox } from 'element-plus'

// /api/enums 的真实形状（值由 backend/enums.py 派生，这里只按接口契约给）
const ENUMS = {
  values: {
    intake_settlement_by_business_kind: {
      purchase: ['unpaid', 'company', 'personal'],
      sale: ['unpaid', 'company'],
      fixed_asset: ['unpaid', 'company', 'personal'],
      expense: ['unpaid', 'company', 'personal'],
    },
    intake_excluded_expense_categories: ['工资', '税金及附加', '所得税'],
    expense_categories: [],
    expense_functional_categories: [],
  },
  labels: { intake_settlement: { unpaid: '尚未收付款', company: '公司账户收付款', personal: '个人垫付' } },
}

const FIELD_LABELS = {
  business_kind: '业务类型', settlement: '收付款方式', advancer_name: '垫付人姓名',
  bank_account_id: '公司银行账户', description: '业务说明',
}

const STUBS = {
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { props: ['label'], template: '<div class="fi"><span class="fi-label">{{ label }}</span><slot /></div>' },
  'el-select': {
    props: ['modelValue', 'placeholder', 'clearable', 'filterable'],
    emits: ['update:modelValue'],
    template: '<select class="sel" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><slot /></select>',
  },
  'el-option': { props: ['label', 'value'], template: '<option :value="value">{{ label }}</option>' },
  'el-input': { props: ['modelValue', 'placeholder', 'type'], template: '<input :value="modelValue" />' },
  'el-button': { props: ['disabled', 'loading'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
  'el-alert': { template: '<div class="stub-alert" role="alert"><slot name="title" /><slot /></div>' },
}

function businessRecord(facts) {
  return {
    intake_id: 7, revision: 1, facts, history: [], status: 'draft',
    preview_token: null, preview: null, result: null, last_error: null,
    missing_fields: [], field_labels: FIELD_LABELS,
  }
}

async function mountWith(facts, recordOverrides) {
  intakeApi.getBusiness.mockResolvedValue({ ...businessRecord(facts), ...recordOverrides })
  productsApi.getProducts.mockResolvedValue({ items: [], total: 0 })
  partnersApi.getSuppliers.mockResolvedValue({ items: [], total: 0 })
  partnersApi.getCustomers.mockResolvedValue({ items: [], total: 0 })
  bankAccountsApi.getBankAccounts.mockResolvedValue({ items: [], total: 0 })
  const wrapper = mount(IntakeBusiness, {
    props: { intake: { id: 7, status: 'pending', direction: 'out', amount_with_tax: '113.00', tax_amount: '13.00' } },
    global: { plugins: [pinia], stubs: STUBS, directives: { loading: { mounted() {} } } },
  })
  await flushPromises()
  return wrapper
}

function settlementSelect(wrapper) {
  return wrapper.get('#business-settlement')
}

let pinia

beforeEach(() => {
  vi.clearAllMocks()
  pinia = createLedgerPinia()
  setActivePinia(pinia)
  const store = useEnumsStore(pinia)
  store.enums = ENUMS
  store.status = 'success'
  store.loadedAccountId = '1'
})

describe('资料收件收付款方式按业务类型过滤（#184）', () => {
  it('销售事实的下拉没有"个人垫付"，只有尚未收付款和公司账户收付款', async () => {
    const wrapper = await mountWith({ business_kind: 'sale', purpose: 'service', settlement: 'company' })

    const labels = settlementSelect(wrapper).findAll('option').map(option => option.text())
    expect(labels).toEqual(['尚未收付款', '公司账户收付款'])
    expect(labels).not.toContain('个人垫付')
  })

  it('采购事实仍然可以选择"个人垫付"', async () => {
    const wrapper = await mountWith({ business_kind: 'purchase', purpose: 'materials', settlement: 'personal', advancer_name: '虚构垫付人' })

    const labels = settlementSelect(wrapper).findAll('option').map(option => option.text())
    expect(labels).toContain('个人垫付')
    expect(wrapper.text()).toContain('垫付人姓名')
  })

  it('业务类型从采购改成销售时，已选的个人垫付立即清空，不再提交非法组合', async () => {
    const wrapper = await mountWith({ business_kind: 'purchase', purpose: 'materials', settlement: 'personal', advancer_name: '虚构垫付人' })
    expect(wrapper.vm.form.settlement).toBe('personal')

    wrapper.vm.form.business_kind = 'sale'
    await wrapper.vm.$nextTick()

    expect(wrapper.vm.form.settlement).toBe('')
    expect(wrapper.text()).not.toContain('垫付人姓名')
  })
})

describe('确认执行入账的结果未知状态机（T2.7）', () => {
  const PREVIEW_FACTS = { business_kind: 'sale', purpose: 'service', settlement: 'company', amount_with_tax: 113, tax_amount: 13 }

  async function mountPreviewed() {
    return mountWith(PREVIEW_FACTS, {
      status: 'previewed',
      preview_token: 'token-1',
      preview: { business_date: '2026-01-05', invoice_date: null, vouchers: [], inventory_changes: [] },
    })
  }

  async function clickExecute(wrapper) {
    const button = wrapper.findAll('button').find(button => button.text().includes('确认执行入账'))
    await button.trigger('click')
    await flushPromises()
  }

  it('网络失败：出现「结果待核对」警示，不弹失败提示、不自动重试、不改状态', async () => {
    ElMessageBox.confirm.mockResolvedValue()
    intakeApi.executeBusiness.mockRejectedValue({ message: 'Network Error', config: { url: '/api/intakes/7/business/execute' } })
    const wrapper = await mountPreviewed()

    await clickExecute(wrapper)

    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(intakeApi.executeBusiness).toHaveBeenCalledTimes(1)   // 入账不可逆，绝不自动重试
    expect(wrapper.find('[data-testid="result-unknown"]').exists()).toBe(true)
    const text = wrapper.text()
    expect(text).toContain('结果待核对')
    expect(text).toContain('可能已入账，也可能没有')
    expect(text).toContain('预演已就绪，尚未入账')               // 记录状态未被改动
    expect(ElMessage.error).not.toHaveBeenCalled()               // 不当作失败诱导重试
    wrapper.unmount()
  })

  it('结果待核对时点「重新读取」刷新真实状态，警示随之撤销', async () => {
    ElMessageBox.confirm.mockResolvedValue()
    intakeApi.executeBusiness.mockRejectedValue({ message: 'Network Error', config: {} })
    const wrapper = await mountPreviewed()
    await clickExecute(wrapper)
    expect(wrapper.find('[data-testid="result-unknown"]').exists()).toBe(true)

    const rereadButton = wrapper.find('[data-testid="result-unknown"] button')
    await rereadButton.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="result-unknown"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('预演已就绪，尚未入账')      // 重新读取拿到的真实状态
    wrapper.unmount()
  })

  it('4xx 有明确业务原因：照旧走 handleError，不进入结果待核对', async () => {
    ElMessageBox.confirm.mockResolvedValue()
    intakeApi.executeBusiness.mockRejectedValue({
      response: { status: 422, data: { error: { code: 'PREVIEW_TOKEN_INVALID', message: '预演令牌已失效，请重新预演', action: 'none', action_data: {}, data: {}, ai_instruction: '' } } },
    })
    const wrapper = await mountPreviewed()

    await clickExecute(wrapper)

    expect(intakeApi.executeBusiness).toHaveBeenCalledTimes(1)
    expect(ElMessage.error).toHaveBeenCalledWith('预演令牌已失效，请重新预演')
    expect(wrapper.find('[data-testid="result-unknown"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
