import { describe, it, expect, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import InvoiceList from '../../src/components/invoices/InvoiceList.vue'

beforeEach(() => {
  setActivePinia(createPinia())
})

function createWrapper(props = {}) {
  return mount(InvoiceList, {
    props: {
      invoices: [],
      loading: false,
      ...props
    },
    global: {
      plugins: [ElementPlus],
      stubs: {
        'el-table-column': true,
        'el-empty': { props: ['description'], template: '<div class="el-empty-stub">{{ description }}<slot /></div>' },
        ActionColumn: { template: '<div class="action-column"><slot /></div>' }
      }
    }
  })
}

describe('InvoiceList', () => {
  it('空数据时渲染空状态插槽', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('暂无发票记录')
  })

  it('读取失败时显示错误与重试，不显示暂无发票记录', async () => {
    const wrapper = createWrapper({ status: 'error' })
    expect(wrapper.text()).toContain('发票列表读取失败')
    expect(wrapper.text()).not.toContain('暂无发票记录')

    await wrapper.find('[data-testid="invoice-list-retry"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
  })

  it('筛选合计显示后端 summary 的全量数字，不再对当前页求和（#180）', () => {
    const wrapper = createWrapper({
      // 本页只有 2 行（超过一页的场景）：本页之和 300/39/339 绝不能出现在合计里
      invoices: [
        { amount_without_tax: 100, tax_amount: 13, amount_with_tax: 113 },
        { amount_without_tax: 200, tax_amount: 26, amount_with_tax: 226 }
      ],
      summary: { amount_without_tax: 12345.67, tax_amount: 1604.94, amount_with_tax: 13950.61 }
    })
    const text = wrapper.find('.inv-total').text()
    expect(text).toContain('12,345.67')
    expect(text).toContain('1,604.94')
    expect(text).toContain('13,950.61')
    expect(text).not.toContain('300.00')
    expect(text).not.toContain('339.00')
  })

  it('后端没给 summary 时显示占位符，不回退成本页之和（#180）', () => {
    const wrapper = createWrapper({
      invoices: [
        { amount_without_tax: 100, tax_amount: 13, amount_with_tax: 113 },
        { amount_without_tax: 200, tax_amount: 26, amount_with_tax: 226 }
      ],
      summary: null
    })
    const text = wrapper.find('.inv-total').text()
    expect(text).toContain('—')
    expect(text).not.toContain('300.00')
  })

  it('整票税率可空时显示多税率', () => {
    const wrapper = createWrapper()
    expect(wrapper.vm.taxRateText({ tax_rate: null })).toBe('多税率')
    expect(wrapper.vm.taxRateText({ tax_rate: 0.13 })).toBe('13%')
  })

  it('认证状态文本映射正确', () => {
    const wrapper = createWrapper()
    expect(wrapper.vm.certificationText('pending')).toBe('未认证')
    expect(wrapper.vm.certificationText('certified')).toBe('已认证')
    expect(wrapper.vm.certificationText('n_a')).toBe('无需认证')
  })

  it('操作按钮按行状态生成：未认证进项专票显示认证', () => {
    const wrapper = createWrapper()
    const actions = wrapper.vm.buildActions({
      can_edit: true,
      pdf_path: '/x.pdf',
      id: 17,
      image_url: '/x.jpg',
      direction: 'in',
      invoice_type: 'special',
      certification_status: 'pending',
      is_reversed: false,
      is_red_invoice: false,
      items: [{ id: 1 }]
    })
    const visible = actions.filter(a => a.show !== false)
    const keys = visible.map(a => a.key)
    expect(keys).toContain('preview')
    expect(keys).toContain('image')
    expect(keys).toContain('edit')
    expect(keys).toContain('red')
    expect(keys).not.toContain('reverse')
    expect(keys).toContain('certify')
    expect(keys).not.toContain('uncertify')
  })

  it.each([false, undefined])('未明确允许编辑的蓝票隐藏编辑，保留认证和开红票（%s）', can_edit => {
    const wrapper = createWrapper()
    const actions = wrapper.vm.buildActions({
      can_edit, direction: 'in', invoice_type: 'special', certification_status: 'pending',
      is_red_invoice: false, items: [{ id: 1 }],
    })
    const keys = actions.filter(action => action.show !== false).map(action => action.key)
    expect(keys).not.toContain('edit')
    expect(keys).toContain('certify')
    expect(keys).toContain('red')
  })

  it('已冲红的进项专票保留预览，不能认证或再次开红票', () => {
    const wrapper = createWrapper()
    const actions = wrapper.vm.buildActions({
      can_edit: false, direction: 'in', invoice_type: 'special', certification_status: 'pending',
      is_reversed: true, is_red_invoice: false, pdf_path: '/a.pdf', items: [{ id: 1 }],
    })
    expect(actions.filter(action => action.show !== false).map(action => action.key)).toEqual(['preview'])
  })

  it('红冲状态按累计结果展示，草稿单独标记', () => {
    const wrapper = createWrapper()
    expect(wrapper.vm.redStatusText({ red_status: 'partial' })).toBe('部分红冲')
    expect(wrapper.vm.redStatusText({ red_status: 'full' })).toBe('全部红冲')
    expect(wrapper.vm.redStatusText({ red_status: 'draft' })).toBe('红票草稿')
    expect(wrapper.vm.redStatusText({ red_status: 'effective' })).toBe('红票已入账')
    expect(wrapper.vm.redStatusText({ red_status: 'none' })).toBe('')
  })

  it('红字发票行显示原票，不显示编辑和开红票', () => {
    const wrapper = createWrapper()
    const actions = wrapper.vm.buildActions({
      direction: 'out',
      invoice_type: 'ordinary',
      certification_status: 'n_a',
      is_reversed: false,
      is_red_invoice: true,
      related_original_invoice_id: 9,
      related_order_id: 3,
      items: [{ id: 1 }]
    })
    const visible = actions.filter(a => a.show !== false)
    const keys = visible.map(a => a.key)
    expect(keys).toContain('original')
    expect(keys).not.toContain('edit')
    expect(keys).not.toContain('red')
    expect(keys).not.toContain('reverse')
  })

  it('已认证进项专票不能反复认证或直接重置状态', () => {
    const wrapper = createWrapper()
    const actions = wrapper.vm.buildActions({
      direction: 'in',
      invoice_type: 'special',
      certification_status: 'certified',
      is_reversed: false
    })
    const visible = actions.filter(a => a.show !== false)
    const keys = visible.map(a => a.key)
    expect(keys).not.toContain('uncertify')
    expect(keys).not.toContain('certify')
  })
})
