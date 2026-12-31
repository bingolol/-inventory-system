import { testBinding, createLedgerPinia } from '../support/ledger-pinia'
import { useAccountStore } from '../../src/stores/account'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import OrderListView from '../../src/components/OrderListView.vue'
import ordersApi from '../../src/api/orders'
import apiClient from '../../src/api/index'

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import commonApi from '../../src/api/common'

function orderRow(overrides = {}) {
  return {
    id: 1,
    order_no: 'XS2026-01-01-10:00-1',
    customer_id: 3,
    customer_name: '虚构客户',
    items: [],
    total_price: '113.00',
    payment_status: 'paid',
    status: 'completed',
    business_date: '2026-01-01',
    notes: '',
    ...overrides,
  }
}

// 下拉菜单替身：默认插槽与下拉插槽都直接渲染，避免 jsdom 里等 popper 动画
const dropdownStubs = {
  'el-dropdown': { template: '<div><slot /><slot name="dropdown" /></div>' },
  'el-dropdown-menu': { template: '<div><slot /></div>' },
  'el-dropdown-item': { template: '<button class="dropdown-item"><slot /></button>' },
}

function button(root, label) {
  const target = root.findAll('button').find(el => el.text().replace(/\s/g, '') === label)
  expect(target, '缺少操作按钮 ' + label).toBeTruthy()
  return target
}

function mountOrderList(rows, orderType = 'sale') {
  const api = {
    getList: vi.fn().mockResolvedValue({ items: rows, total: rows.length, summary: {} }),
    update: vi.fn().mockResolvedValue({ success: true }),
    delete: vi.fn(),
    cancel: vi.fn().mockResolvedValue({ success: true }),
    confirmSuspension: vi.fn(),
  }
  const wrapper = mount(OrderListView, {
    props: { title: '销售记录', orderType, api },
    global: {
      plugins: [createLedgerPinia(), ElementPlus],
      stubs: {
        OrderFormDialog: true, NoInvoiceOrderDialog: true, ...dropdownStubs,
        'el-dialog': {
          props: ['modelValue'],
          template: '<div v-if="modelValue" class="delete-dialog"><slot /><slot name="footer" /></div>',
        },
        'el-popconfirm': { template: '<span @click="$emit(\'confirm\')"><slot name="reference" /></span>' },
      },
    },
  })
  return { wrapper, api }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('订单的可用操作', () => {
  it.each([
    ['cancelSale', '/sales/11/cancel'],
    ['cancelPurchase', '/purchases/11/cancel'],
  ])('撤销方法 %s 仅通过查询参数传递退款声明', async (method, path) => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ success: true })
    await ordersApi[method](11, {})
    await ordersApi[method](11, { cash_handling: 'refund' })
    expect(post.mock.calls).toEqual([
      [path, null, { params: {} }],
      [path, null, { params: { cash_handling: 'refund' } }],
    ])
  })

  it.each(['completed', 'cancelled', 'suspended'])('状态 %s 不提供编辑或恢复入口', async status => {
    const { wrapper } = mountOrderList([orderRow({ status })])
    await flushPromises()

    const row = wrapper.get('.el-table__row')
    expect(row.text()).not.toContain('编辑')
    expect(row.text()).not.toContain('恢复')
    if (status === 'cancelled') expect(row.findAll('td').at(-1).find('button').exists()).toBe(false)
    wrapper.unmount()
  })
  it.each([
    ['sale', '收款'],
    ['purchase', '付款'],
  ])('已完成的 %s 只有明确确认实际退款才冲销关联资金', async (orderType, cashLabel) => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 7 })], orderType)
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('XS2026-01-01-10:00-1')
    expect(dialog.text()).toContain('保留原单')
    expect(dialog.text()).toContain(cashLabel)
    expect(dialog.text()).toContain('已实际退回')
    const checkbox = dialog.get('input[type="checkbox"]')
    expect(checkbox.element.checked).toBe(false)
    await checkbox.setValue(true)
    await button(dialog, '删除此单').trigger('click')
    await flushPromises()
    expect(api.cancel).toHaveBeenCalledWith(7, { cash_handling: 'refund' }, testBinding)
    expect(api.update).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    expect(api.getList).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('未选实际退款时默认不冲销资金，月结阻断原样提示，不报成功', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 8 })])
    api.cancel.mockRejectedValueOnce({ response: { status: 409, data: {
      error: { message: '2026-01 已月结，禁止取消', code: 'PERIOD_LOCKED', action: 'none' },
    } } })
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    await button(wrapper.get('.delete-dialog'), '删除此单').trigger('click')
    await flushPromises()
    expect(api.cancel).toHaveBeenCalledWith(8, {}, testBinding)
    expect(ElMessage.error).toHaveBeenCalledWith('2026-01 已月结，禁止取消')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(api.getList).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('点保留单据不提交，重开弹窗不能沿用上次勾选的退款声明', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 9 })])
    await flushPromises()
    const open = button(wrapper.get('.el-table__row'), '删除')
    await open.trigger('click')
    await wrapper.get('.delete-dialog input[type="checkbox"]').setValue(true)
    await button(wrapper, '保留单据').trigger('click')
    await open.trigger('click')
    expect(wrapper.get('.delete-dialog input[type="checkbox"]').element.checked).toBe(false)
    expect(api.cancel).not.toHaveBeenCalled()
    expect(api.update).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('草稿确认只提交完成状态，不混入其他变更', async () => {
    const { wrapper, api } = mountOrderList([orderRow({ id: 21, status: 'pending', can_edit: true })])
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '确认入账').trigger('click')
    await flushPromises()
    expect(api.update).toHaveBeenCalledWith(21, { status: 'completed' })
    expect(api.cancel).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('挂起单确认期间切账会废弃原窗口，不能撤销旧账单据', async () => {
    const { wrapper, api } = mountOrderList([
      orderRow({ id: 3, status: 'suspended', payment_status: 'unpaid' }),
    ])
    await flushPromises()
    await button(wrapper.get('.el-table__row'), '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('这张挂起单不再入账')
    expect(dialog.find('input[type="checkbox"]').exists()).toBe(false)
    const submit = button(dialog, '删除此单')
    useAccountStore(wrapper.vm.$pinia).setCurrentAccount(2)
    await submit.trigger('click')
    await flushPromises()
    expect(wrapper.find('.delete-dialog').exists()).toBe(false)
    expect(api.cancel).not.toHaveBeenCalled()
    expect(api.delete).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('仅系统认定的空白草稿可以编辑和直接删除', async () => {
    const { wrapper, api } = mountOrderList([
      orderRow({ id: 1, status: 'pending', can_edit: true, payment_status: 'unpaid' }),
      orderRow({ id: 2, status: 'pending', can_edit: false }),
      orderRow({ id: 3, status: 'suspended', payment_status: 'unpaid' }),
    ], 'purchase')
    await flushPromises()
    const [draft, linked, suspended] = wrapper.findAll('.el-table__row')
    expect(draft.text()).toContain('编辑')
    expect(linked.text()).not.toContain('编辑')
    expect(suspended.text()).toContain('到期确认')
    await button(draft, '删除').trigger('click')
    await flushPromises()
    await button(wrapper.findAll('.el-table__row')[2], '删除').trigger('click')
    expect(api.cancel).not.toHaveBeenCalled()
    await button(wrapper.get('.delete-dialog'), '删除此单').trigger('click')
    await flushPromises()
    await button(wrapper.findAll('.el-table__row')[1], '删除').trigger('click')
    const dialog = wrapper.get('.delete-dialog')
    expect(dialog.text()).toContain('付款')
    await dialog.get('input[type="checkbox"]').setValue(true)
    await button(dialog, '删除此单').trigger('click')
    await flushPromises()
    expect(api.delete).toHaveBeenCalledTimes(1)
    expect(api.delete).toHaveBeenCalledWith(1)
    expect(api.cancel.mock.calls).toEqual([[3, {}, testBinding], [2, { cash_handling: 'refund' }, testBinding]])
    wrapper.unmount()
  })
})
