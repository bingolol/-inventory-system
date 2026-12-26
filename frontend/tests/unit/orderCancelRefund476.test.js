import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { createPinia } from 'pinia'
import OrderListView from '../../src/components/OrderListView.vue'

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

function mountOrderList(rows) {
  const api = {
    getList: vi.fn().mockResolvedValue({ items: rows, total: rows.length, summary: {} }),
    update: vi.fn().mockResolvedValue({ success: true }),
    delete: vi.fn(),
    confirmSuspension: vi.fn(),
  }
  const wrapper = mount(OrderListView, {
    props: { title: '销售记录', orderType: 'sale', api },
    global: {
      plugins: [createPinia(), ElementPlus],
      stubs: { OrderFormDialog: true, NoInvoiceOrderDialog: true, ...dropdownStubs },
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

describe('#476 网页取消「已实际退款」入口', () => {
  it('已完成订单提供「取消(已实际退款)」，确认后带 cash_handling=refund 调更新接口', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
    const { wrapper, api } = mountOrderList([orderRow({ id: 7 })])
    await flushPromises()

    const refundItem = wrapper.findAll('.dropdown-item').find(b => b.text() === '取消(已实际退款)')
    expect(refundItem, '已完成订单缺少「取消(已实际退款)」入口').toBeTruthy()
    await refundItem.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(confirm.mock.calls[0][1]).toBe('确认已实际退款并取消')
    expect(confirm.mock.calls[0][0]).toContain('收款')
    expect(confirm.mock.calls[0][0]).toContain('已实际退回')
    expect(api.update).toHaveBeenCalledWith(7, { status: 'cancelled', cash_handling: 'refund' })
    wrapper.unmount()
  })

  it('默认「取消(退回库存)」不带 cash_handling，仍走拒绝口径', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
    const { wrapper, api } = mountOrderList([orderRow({ id: 8 })])
    await flushPromises()

    const cancelItem = wrapper.findAll('.dropdown-item').find(b => b.text() === '取消(退回库存)')
    expect(cancelItem).toBeTruthy()
    await cancelItem.trigger('click')
    await flushPromises()

    expect(confirm).not.toHaveBeenCalled()
    expect(api.update).toHaveBeenCalledWith(8, { status: 'cancelled' })
    wrapper.unmount()
  })

  it('确认框点「返回核对」时不调更新接口，保留原状态', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const { wrapper, api } = mountOrderList([orderRow({ id: 9 })])
    await flushPromises()

    const refundItem = wrapper.findAll('.dropdown-item').find(b => b.text() === '取消(已实际退款)')
    await refundItem.trigger('click')
    await flushPromises()

    expect(api.update).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('待处理订单同样提供「取消(已实际退款)」入口，采购侧提示文案指向付款', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
    const api = {
      getList: vi.fn().mockResolvedValue({
        items: [orderRow({ id: 11, order_no: 'CG2026-01-01-10:00-1', status: 'pending', supplier_id: 2, supplier_name: '虚构供应商' })],
        total: 1,
        summary: {},
      }),
      update: vi.fn().mockResolvedValue({ success: true }),
      delete: vi.fn(),
      confirmSuspension: vi.fn(),
    }
    const wrapper = mount(OrderListView, {
      props: { title: '采购记录', orderType: 'purchase', api },
      global: {
        plugins: [createPinia(), ElementPlus],
        stubs: { OrderFormDialog: true, NoInvoiceOrderDialog: true, ...dropdownStubs },
      },
    })
    await flushPromises()

    const refundItem = wrapper.findAll('.dropdown-item').find(b => b.text() === '取消(已实际退款)')
    expect(refundItem, '待处理订单缺少「取消(已实际退款)」入口').toBeTruthy()
    await refundItem.trigger('click')
    await flushPromises()

    expect(confirm.mock.calls[0][0]).toContain('付款')
    expect(api.update).toHaveBeenCalledWith(11, { status: 'cancelled', cash_handling: 'refund' })
    wrapper.unmount()
  })
})
