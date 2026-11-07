import { beforeEach, describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import TaxPaymentDifferenceBlock from '../../src/components/TaxPaymentDifferenceBlock.vue'
import {
  declaredSourceText, displayOrUnknown, registeredSourceText,
} from '../../src/utils/taxPayment'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'
import api from '../../src/api'

vi.mock('../../src/api', () => ({ default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() } }))

// 差异区块（#289）：三口径并列只展示；缺申报快照显示「未知」不当作 0；
// 登记行双日期并存、待核标记可见。
const stubs = {
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-tag': { template: '<span class="stub-tag"><slot /></span>' },
}

beforeEach(() => {
  api.get.mockReset()
  api.post.mockReset()
  api.patch.mockReset()
})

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
    const wrapper = mount(TaxPaymentDifferenceBlock, {
      global: { plugins: [createPinia()], directives: { loading: () => {} }, stubs },
    })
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
    const wrapper = mount(TaxPaymentDifferenceBlock, {
      global: { plugins: [createPinia()], directives: { loading: () => {} }, stubs },
    })
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('未知')
    expect(text).toContain('缺申报快照（未知，不当作 0）')
    wrapper.unmount()
  })

  it('加载失败时不渲染差异行，不当作没有差异', async () => {
    api.get.mockRejectedValue(new Error('连接失败'))
    const wrapper = mount(TaxPaymentDifferenceBlock, {
      global: { plugins: [createPinia()], directives: { loading: () => {} }, stubs },
    })
    await flushPromises()
    expect(wrapper.text()).not.toContain('企业所得税')
    expect(wrapper.text()).not.toContain('87.84')
    wrapper.unmount()
  })

  it('读取成功后向父级回传未匹配计数', async () => {
    api.get.mockResolvedValue(DIFFERENCES)
    const wrapper = mount(TaxPaymentDifferenceBlock, {
      global: { plugins: [createPinia()], directives: { loading: () => {} }, stubs },
    })
    await flushPromises()
    expect(wrapper.emitted('loaded')[0][0]).toEqual({ rows: 2, unmatched: 2 })
    wrapper.unmount()
  })
})
