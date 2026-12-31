import { createLedgerPinia } from '../support/ledger-pinia'
import { beforeEach, describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia } from 'pinia'
import TaxPaymentDifferenceBlock from '../../src/components/TaxPaymentDifferenceBlock.vue'
import {
  declaredSourceText, displayOrUnknown, registeredSourceText,
} from '../../src/utils/taxPayment'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'
import api from '../../src/api'
import { useEnumsStore } from '../../src/stores/enums'

vi.mock('../../src/api', () => ({ default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() } }))

// 差异区块（#289）：三口径并列只展示；缺申报快照显示「未知」不当作 0；
// 登记行双日期并存、待核标记可见。
const stubs = {
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-tag': { template: '<span class="stub-tag"><slot /></span>' },
  'el-button': { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
}

beforeEach(() => {
  api.get.mockReset()
  api.post.mockReset()
  api.patch.mockReset()
})

// 税种标签唯一出处 /api/enums 的 payment_tax_type 域（#374）：测试注入同一份值集与标签，
// 与后端 enums.PaymentTaxType 一致（income_tax 是缴款域取值，cit 属知识域，不混用）
const TAX_TYPE_LABELS = {
  vat: '增值税', surcharge: '附加税', income_tax: '企业所得税', iit: '个人所得税',
}

function mountWithEnums(component, options = {}) {
  const pinia = createLedgerPinia()
  setActivePinia(pinia)
  useEnumsStore(pinia).$patch({
    enums: {
      values: { payment_tax_type: Object.keys(TAX_TYPE_LABELS) },
      labels: { payment_tax_type: TAX_TYPE_LABELS },
    },
    status: 'success',
    error: null,
  })
  return mount(component, {
    ...options,
    global: { plugins: [pinia], directives: { loading: () => {} }, stubs, ...(options.global || {}) },
  })
}

const DIFFERENCES = {
  rows: [
    {
      tax_type: 'income_tax', tax_type_label: '企业所得税', period: '2025',
      declared_amount: '87.84', paid_amount: '0.00', registered_amount: '87.76',
      total_paid_amount: '87.76', difference: '0.08',
      status: 'unmatched', status_label: '申报与实缴未匹配',
      declared_source: { snapshot_id: 3, basis: '申报快照', declared_date: '2026-05-20' },
      paid_source: [],
      registered_source: [{
        registration_id: 7, amount: '87.76',
        tax_office_query_date: '2026-05-20', personal_payment_date: '2026-05-19',
        payer_name: '陈洪亮', verification_status: 'pending', date_relation_status: 'pending',
      }],
    },
    {
      tax_type: 'iit', tax_type_label: '个人所得税', period: '2026-06',
      declared_amount: null, paid_amount: '0.00', registered_amount: '50.00',
      total_paid_amount: '50.00', difference: null,
      status: 'payment_without_declaration', status_label: '有缴款无申报快照',
      declared_source: null, paid_source: [],
      registered_source: [{ registration_id: 8, amount: '50.00', tax_office_query_date: null, personal_payment_date: null, payer_name: null, verification_status: 'verified' }],
    },
  ],
  counts: { rows: 2, matched: 0, unmatched: 1, declared_unpaid: 0, payment_without_declaration: 1 },
  notes: ['差额 = 申报 −（正式缴款 + 未转付款登记）', '只展示差额来源，不自动补税、退税或抵减下期。'],
}

describe('差异文案工具', () => {
  it('缺申报快照与缺差额显示「未知」，不当作 0', () => {
    expect(displayOrUnknown(null)).toBe('未知')
    expect(declaredSourceText(null)).toBe('缺申报快照（未知，不当作 0）')
  })

  it('申报来源带快照号、依据与申报日；缺申报日标待核', () => {
    expect(declaredSourceText({ snapshot_id: 3, basis: '申报快照', declared_date: '2026-05-20' }))
      .toBe('快照#3（申报快照，申报日 2026-05-20）')
    expect(declaredSourceText({ snapshot_id: 4, basis: '申报快照', declared_date: null }))
      .toBe('快照#4（申报快照，申报日期待核）')
  })

  it('登记来源双日期并存、待核标记跟随 verification_status', () => {
    expect(registeredSourceText([{
      registration_id: 7, amount: '87.76',
      tax_office_query_date: '2026-05-20', personal_payment_date: '2026-05-19',
      payer_name: '陈洪亮', verification_status: 'pending',
    }])).toBe('登记#7 87.76（税务查询 2026-05-20、个人付款 2026-05-19）（待核）')
    expect(registeredSourceText([])).toBe('无登记行')
  })

  it('字段齐全但日期关系待核的登记行，来源文案仍明确提示（#292）', () => {
    expect(registeredSourceText([{
      registration_id: 9, amount: '375.42',
      tax_office_query_date: '2026-10-23', personal_payment_date: '2026-10-26',
      payer_name: '陈洪亮', verification_status: 'verified', date_relation_status: 'pending',
    }])).toBe('登记#9 375.42（税务查询 2026-10-23、个人付款 2026-10-26）（日期关系待核）')
    expect(registeredSourceText([{
      registration_id: 9, amount: '375.42',
      tax_office_query_date: '2026-10-23', personal_payment_date: '2026-10-26',
      payer_name: '陈洪亮', verification_status: 'verified', date_relation_status: 'confirmed',
    }])).toBe('登记#9 375.42（税务查询 2026-10-23、个人付款 2026-10-26）')
  })
})

describe('差异区块组件', () => {
  it('三口径并列展示，87.84 vs 87.76 差 0.08 可见，双日期与待核可见', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('企业所得税')
    expect(text).toContain('2025')
    expect(text).toContain('87.84')
    expect(text).toContain('87.76')
    expect(text).toContain('0.08')
    expect(text).toContain('申报与实缴未匹配')
    // 登记行双日期并存，各自保留
    expect(text).toContain('税务查询 2026-05-20')
    expect(text).toContain('个人付款 2026-05-19')
    expect(text).toContain('待核')
    expect(text).toContain('日期关系待核')
    expect(text).toContain('不自动补税')
    wrapper.unmount()
  })

  it('缺申报快照时申报与差额显示「未知」，不当作 0', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('未知')
    expect(text).toContain('缺申报快照（未知，不当作 0）')
    wrapper.unmount()
  })

  it('加载失败时不渲染差异行，不当作没有差异', async () => {
    api.get.mockRejectedValue(new Error('连接失败'))
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    expect(wrapper.text()).not.toContain('企业所得税')
    expect(wrapper.text()).not.toContain('87.84')
    wrapper.unmount()
  })

  it('读取成功后向父级回传未匹配计数', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    expect(wrapper.emitted('loaded')[0][0]).toEqual({ rows: 2, unmatched: 2 })
    wrapper.unmount()
  })

  it('222105 借方余额以「性质待核」警示区展示，构成与快照缺口可见（#296）', async () => {
    api.get.mockResolvedValue({
      ...DIFFERENCES,
      income_tax_debit_balance: {
        account_code: '222105', account_name: '应交所得税',
        debit_balance: '30.00', accrued_net: '0.00', paid_net: '30.00', other_net: '0.00',
        entries: [{
          payment_id: 12, tax_period: '2025', payment_date: '2026-10-23',
          amount: '30.00', declaration_snapshot_id: null,
        }],
        status: 'pending_verify', status_label: '性质待核',
        note: '借方余额=缴款已入账而计提未核实（或计提不足）形成的差额；性质是本期预缴、多缴还是错记待核，确认前不当作可退税。',
      },
    })
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('222105 应交所得税')
    expect(text).toContain('借方余额')
    expect(text).toContain('性质待核')
    expect(text).toContain('不当作可退税')
    expect(text).toContain('缴款记录#12')
    expect(text).toContain('属期 2025')
    expect(text).toContain('缴款日 2026-10-23')
    expect(text).toContain('申报快照缺（待核）')
    expect(text).toContain('账面已计提')
    wrapper.unmount()
  })

  it('无借方余额（balanced 或未返回）时不渲染警示区（#296）', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = mountWithEnums(TaxPaymentDifferenceBlock)
    await flushPromises()
    expect(wrapper.find('[data-testid="income-tax-debit-balance"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('期间聚焦（T2.4 待办直达透传 period/tax）', () => {
  const mountBlock = props => mountWithEnums(TaxPaymentDifferenceBlock, { props })

  it('period/tax 聚焦对应属期，其余属期隐藏；计数仍按全部属期回传', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = await mountBlock({ period: '2026-06', tax: 'iit' })
    await flushPromises()
    const text = wrapper.find('[data-testid="tax-payment-differences"]').text()
    expect(text).toContain('已聚焦 个人所得税 2026-06')
    expect(text).toContain('其余属期已隐藏')
    expect(text).toContain('未知')                          // 聚焦行缺申报快照仍显示「未知」
    expect(text).not.toContain('企业所得税')                // 其余属期被隐藏
    expect(wrapper.emitted('loaded')[0][0]).toEqual({ rows: 2, unmatched: 2 })  // 计数不随聚焦变化
    wrapper.unmount()
  })

  it('聚焦参数没有对应差异行时回退显示全部，不装作没有数据', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = await mountBlock({ period: '2099-01', tax: 'vat' })
    await flushPromises()
    const text = wrapper.find('[data-testid="tax-payment-differences"]').text()
    expect(text).toContain('没有找到 增值税 2099-01')
    expect(text).toContain('以下显示全部属期')
    expect(text).toContain('企业所得税')                    // 全部属期可见
    expect(text).toContain('个人所得税')
    wrapper.unmount()
  })

  it('无聚焦参数时不显示聚焦提示；带聚焦进入后可点「显示全部属期」撤销', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = await mountBlock({})
    await flushPromises()
    expect(wrapper.find('[data-testid="paydiff-focus"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('企业所得税')

    await wrapper.setProps({ period: '2025', tax: 'income_tax' })
    await flushPromises()
    const focus = wrapper.find('[data-testid="paydiff-focus"]')
    expect(focus.exists()).toBe(true)
    expect(wrapper.text()).toContain('已聚焦 企业所得税 2025')

    await focus.find('button').trigger('click')
    expect(wrapper.emitted('clear-focus')).toBeTruthy()
    wrapper.unmount()
  })
})
